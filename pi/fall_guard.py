#!/usr/bin/env python3
import argparse
import http.client
import json
import math
import signal
import ssl
import sys
import threading
import time
import urllib.parse
from pathlib import Path

try:
    import cv2
except Exception:
    cv2 = None

try:
    from ultralytics import YOLO
except Exception:
    YOLO = None

try:
    from scservo_sdk import COMM_SUCCESS, PortHandler, sms_sts
except Exception:
    COMM_SUCCESS = 0
    PortHandler = None
    sms_sts = None

try:
    from pi.fall_detector import FallDetector, associate_face_to_body, resolve_pose_model_path
except Exception:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from fall_detector import FallDetector, associate_face_to_body, resolve_pose_model_path


class CameraReader:
    def __init__(self, index=0, width=640, height=480):
        self.index = index
        self.width = width
        self.height = height
        self.cap = None
        self.frame = None
        self.frame_ts = 0.0
        self.ok = False
        self.running = True
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _open(self):
        if cv2 is None:
            return None
        cap = cv2.VideoCapture(self.index)
        if not cap.isOpened():
            cap.release()
            return None
        try:
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            pass
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        return cap

    def _loop(self):
        while self.running:
            if self.cap is None or not self.cap.isOpened():
                self.cap = self._open()
                with self.lock:
                    self.ok = self.cap is not None
                if self.cap is None:
                    time.sleep(1.0)
                    continue
            ret, frame = self.cap.read()
            if not ret or frame is None:
                with self.lock:
                    self.ok = False
                self.cap.release()
                self.cap = None
                time.sleep(0.3)
                continue
            with self.lock:
                self.frame = frame
                self.frame_ts = time.time()
                self.ok = True

    def get_latest(self):
        with self.lock:
            if self.frame is None:
                return None, 0.0, self.ok
            return self.frame.copy(), self.frame_ts, self.ok

    def close(self):
        self.running = False
        if self.cap is not None:
            try:
                self.cap.release()
            except Exception:
                pass


class GimbalController:
    PAN_ID = 1
    TILT_ID = 2
    CENTER = 2048
    PAN_MIN, PAN_MAX = 1024, 3072
    TILT_MIN, TILT_MAX = 1400, 2600

    def __init__(self, port='/dev/ttyUSB0', baud=115200, pan_dir=-1, tilt_dir=-1, deadzone=0.10):
        self.pan = self.CENTER
        self.tilt = self.CENTER
        self.pan_dir = 1 if pan_dir >= 0 else -1
        self.tilt_dir = 1 if tilt_dir >= 0 else -1
        self.deadzone = float(deadzone)
        self.ok = False
        self.lock = threading.RLock()
        self.port_handler = None
        self.packet_handler = None
        self.ema_x = None
        self.ema_y = None
        self.prev_err_x = 0.0
        self.prev_err_y = 0.0
        self.manual_override_until = 0.0
        self._last_err_log = 0.0

        if PortHandler is None or sms_sts is None:
            print('[gimbal] scservo_sdk not available, running without servo control', flush=True)
            return

        try:
            self.port_handler = PortHandler(port)
            if self.port_handler.openPort() and self.port_handler.setBaudRate(baud):
                self.packet_handler = sms_sts(self.port_handler)
                self.ok = True
                self._read_initial_positions()
                ok_center = False
                for attempt in range(3):
                    ok_center = self.center(manual=False)
                    if ok_center:
                        break
                    time.sleep(0.08)
                print(
                    f'[gimbal] connected on {port} @ {baud} '
                    f'(pan_dir={self.pan_dir}, tilt_dir={self.tilt_dir}, center_ok={ok_center}, '
                    f'pan={self.pan}, tilt={self.tilt})',
                    flush=True,
                )
            else:
                print(f'[gimbal] failed to open {port}', flush=True)
        except Exception as e:
            print(f'[gimbal] init error: {e}', flush=True)

    def _log_throttled(self, msg):
        now = time.time()
        if now - self._last_err_log > 3.0:
            self._last_err_log = now
            print(msg, flush=True)

    def _read_servo_pos(self, servo_id):
        if self.packet_handler is None or not hasattr(self.packet_handler, 'ReadPos'):
            return None
        try:
            res = self.packet_handler.ReadPos(servo_id)
            if isinstance(res, tuple):
                if len(res) >= 3:
                    pos, comm_result, err = res[0], res[1], res[2]
                    if comm_result == COMM_SUCCESS and err == 0:
                        return int(pos)
                elif len(res) == 2:
                    pos, comm_result = res[0], res[1]
                    if comm_result == COMM_SUCCESS:
                        return int(pos)
            elif isinstance(res, (int, float)):
                return int(res)
        except Exception as e:
            self._log_throttled(f'[gimbal] ReadPos {servo_id} error: {e}')
        return None

    def _read_initial_positions(self):
        with self.lock:
            p = self._read_servo_pos(self.PAN_ID)
            t = self._read_servo_pos(self.TILT_ID)
            if p is not None:
                self.pan = max(self.PAN_MIN, min(self.PAN_MAX, p))
            if t is not None:
                self.tilt = max(self.TILT_MIN, min(self.TILT_MAX, t))

    def _write_servo(self, servo_id, pos, speed, acc):
        if self.packet_handler is None:
            return False
        res = self.packet_handler.WritePosEx(servo_id, pos, speed, acc)
        if isinstance(res, tuple) and len(res) >= 2:
            comm_result, err = res[0], res[1]
            if comm_result != COMM_SUCCESS or err != 0:
                self._log_throttled(f'[gimbal] servo {servo_id} comm={comm_result} err={err}')
                return False
        elif isinstance(res, int) and res != COMM_SUCCESS:
            self._log_throttled(f'[gimbal] servo {servo_id} comm={res}')
            return False
        return True

    def move(self, pan, tilt, speed=1500, acc=80):
        pan = max(self.PAN_MIN, min(self.PAN_MAX, int(round(pan))))
        tilt = max(self.TILT_MIN, min(self.TILT_MAX, int(round(tilt))))
        with self.lock:
            if not self.ok or self.packet_handler is None:
                return False
            if abs(pan - self.pan) < 4 and abs(tilt - self.tilt) < 4:
                return True
            try:
                ok1 = self._write_servo(self.PAN_ID, pan, speed, acc)
                ok2 = self._write_servo(self.TILT_ID, tilt, speed, acc)
                if ok1:
                    self.pan = pan
                if ok2:
                    self.tilt = tilt
                return bool(ok1 and ok2)
            except Exception as e:
                self._log_throttled(f'[gimbal] write error: {e}')
                return False

    def center(self, manual=True):
        with self.lock:
            if manual:
                self.manual_override_until = time.time() + 3.0
            self.ema_x = None
            self.ema_y = None
            self.prev_err_x = 0.0
            self.prev_err_y = 0.0
            if not self.ok or self.packet_handler is None:
                return False
            try:
                ok1 = self._write_servo(self.PAN_ID, self.CENTER, 1200, 60)
                ok2 = self._write_servo(self.TILT_ID, self.CENTER, 1200, 60)
                if ok1:
                    self.pan = self.CENTER
                if ok2:
                    self.tilt = self.CENTER
                return bool(ok1 and ok2)
            except Exception as e:
                self._log_throttled(f'[gimbal] center error: {e}')
                return False

    def nudge_delta(self, dpan=0, dtilt=0, manual=True):
        with self.lock:
            if manual:
                self.manual_override_until = time.time() + 2.0
            if not self.ok or self.packet_handler is None:
                return False
            target_pan = max(self.PAN_MIN, min(self.PAN_MAX, self.pan + int(dpan)))
            target_tilt = max(self.TILT_MIN, min(self.TILT_MAX, self.tilt + int(dtilt)))
            if int(dpan) == 0 and int(dtilt) == 0:
                return True
            return self.move(target_pan, target_tilt)

    def nudge(self, dpan=0, dtilt=0, manual=True):
        return self.nudge_delta(dpan=dpan, dtilt=dtilt, manual=manual)

    def reset_filter(self):
        with self.lock:
            self.ema_x = None
            self.ema_y = None
            self.prev_err_x = 0.0
            self.prev_err_y = 0.0

    def track(self, cx, cy, width, height):
        if width <= 0 or height <= 0:
            return False
        with self.lock:
            if time.time() < self.manual_override_until:
                return False

            alpha = 0.35
            if self.ema_x is None:
                self.ema_x = float(cx)
                self.ema_y = float(cy)
            else:
                self.ema_x = alpha * float(cx) + (1.0 - alpha) * self.ema_x
                self.ema_y = alpha * float(cy) + (1.0 - alpha) * self.ema_y

            err_x = (self.ema_x - width * 0.5) / (width * 0.5)
            err_y = (self.ema_y - height * 0.5) / (height * 0.5)

            d_err_x = err_x - self.prev_err_x
            d_err_y = err_y - self.prev_err_y
            self.prev_err_x = err_x
            self.prev_err_y = err_y

            dpan = 0
            dtilt = 0
            if abs(err_x) > self.deadzone:
                raw_pan = self.pan_dir * (err_x * 55.0 + d_err_x * 12.0)
                dpan = int(max(-45, min(45, round(raw_pan))))
            if abs(err_y) > self.deadzone:
                raw_tilt = self.tilt_dir * (err_y * 40.0 + d_err_y * 10.0)
                dtilt = int(max(-35, min(35, round(raw_tilt))))

            if abs(dpan) < 4:
                dpan = 0
            if abs(dtilt) < 4:
                dtilt = 0

            if dpan != 0 or dtilt != 0:
                return self.move(self.pan + dpan, self.tilt + dtilt, speed=1500, acc=80)
            return True

    def close(self):
        with self.lock:
            if self.port_handler is not None:
                try:
                    self.port_handler.closePort()
                except Exception:
                    pass
            self.ok = False


class RelayClient:
    USER_AGENT = 'Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'

    def __init__(self, base_url, room='default'):
        self.base_url = base_url.rstrip('/')
        self.room = room
        self.q = urllib.parse.urlencode({'room': room})
        parsed = urllib.parse.urlparse(self.base_url)
        self.scheme = parsed.scheme or 'https'
        self.host = parsed.hostname
        self.port = parsed.port or (443 if self.scheme == 'https' else 80)
        self.base_path = parsed.path.rstrip('/')
        self._local = threading.local()
        self._ssl_ctx = ssl.create_default_context() if self.scheme == 'https' else None

    def _get_conn(self, timeout):
        conn = getattr(self._local, 'conn', None)
        if conn is None:
            if self.scheme == 'https':
                conn = http.client.HTTPSConnection(self.host, self.port, timeout=timeout, context=self._ssl_ctx)
            else:
                conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
            self._local.conn = conn
        else:
            if conn.sock is not None:
                try:
                    conn.sock.settimeout(timeout)
                except Exception:
                    pass
        return conn

    def _reset_conn(self):
        conn = getattr(self._local, 'conn', None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    def _request(self, path, body, content_type, timeout=3.5):
        full_path = f'{self.base_path}{path}?{self.q}'
        headers = {
            'Content-Type': content_type,
            'Content-Length': str(len(body)),
            'X-Room': self.room,
            'User-Agent': self.USER_AGENT,
            'Connection': 'keep-alive',
        }
        last_err = None
        for _ in range(2):
            try:
                conn = self._get_conn(timeout)
                conn.request('POST', full_path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                if resp.status >= 400:
                    raise RuntimeError(f'HTTP {resp.status}: {raw[:120]!r}')
                return raw
            except Exception as e:
                last_err = e
                self._reset_conn()
        raise last_err

    def post_json(self, path, payload, timeout=3.5):
        data = json.dumps(payload).encode('utf-8')
        raw = self._request(path, data, 'application/json', timeout=timeout)
        text = raw.decode('utf-8', errors='replace')
        return json.loads(text) if text else {}

    def post_frame(self, jpeg_bytes, timeout=2.5):
        self._request('/api/pi/frame', jpeg_bytes, 'image/jpeg', timeout=timeout)


def resolve_model_path(model_arg):
    return resolve_pose_model_path(model_arg)


def _box_center(bbox):
    return ((bbox[0] + bbox[2]) * 0.5, (bbox[1] + bbox[3]) * 0.5)


def _box_iou(a, b):
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    return inter / max(area_a + area_b - inter, 1e-6)


class PersonLockTracker:
    """
    Zero-dependency persistent single-person lock-on tracker (N1, N2, N3).
    Associates face/head detections with whole-body boxes via IoU + normalized
    centroid distance, never jumping to newcomers while locked, and maintaining
    body-box continuity when the locked person's face is temporarily occluded.
    """

    def __init__(self, reacquire_timeout_sec=2.8):
        self.reacquire_timeout_sec = float(reacquire_timeout_sec)
        self._next_id = 0
        self.target_locked = False
        self.locked_target_id = None
        self.locked_face_box = None
        self.locked_body_box = None
        self.last_face_seen_ts = 0.0
        self.last_body_seen_ts = 0.0

    def reset_lock(self):
        self.target_locked = False
        self.locked_target_id = None
        self.locked_face_box = None
        self.locked_body_box = None
        self.last_face_seen_ts = 0.0
        self.last_body_seen_ts = 0.0

    @staticmethod
    def select_centre_candidate(head_dets, width, height):
        if not head_dets:
            return None
        cx0, cy0 = width * 0.5, height * 0.5
        return min(
            head_dets,
            key=lambda d: (
                math.hypot(d['center'][0] - cx0, d['center'][1] - cy0),
                -(max(1.0, d.get('area', 1.0)) * max(0.01, d.get('conf', 0.5))),
            ),
        )

    @staticmethod
    def _match_box(prev_box, candidates, width, height, iou_thresh=0.12, dist_thresh=0.26):
        if prev_box is None or not candidates:
            return None
        pcx, pcy = _box_center(prev_box)
        p_area = max(1.0, (prev_box[2] - prev_box[0]) * (prev_box[3] - prev_box[1]))
        diag = max(math.hypot(width, height), 1.0)
        best = None
        best_score = -1e9
        for cand in candidates:
            bb = cand['bbox']
            iou = _box_iou(prev_box, bb)
            ccx, ccy = _box_center(bb)
            norm_dist = math.hypot(ccx - pcx, ccy - pcy) / diag
            c_area = max(1.0, (bb[2] - bb[0]) * (bb[3] - bb[1]))
            size_sim = min(p_area, c_area) / max(p_area, c_area)
            if iou >= iou_thresh or norm_dist <= dist_thresh:
                score = iou * 3.0 - norm_dist * 4.0 + size_sim * 0.4 + float(cand.get('conf', 0.5)) * 0.1
                if score > best_score:
                    best_score = score
                    best = cand
        return best

    def match_locked_face(self, head_dets, width, height):
        if not self.target_locked or self.locked_face_box is None:
            return None
        return self._match_box(self.locked_face_box, head_dets, width, height, iou_thresh=0.10, dist_thresh=0.14)

    def update(self, head_dets, body_candidates, width, height, tracking_enabled, now=None):
        now = time.time() if now is None else float(now)
        centre_candidate = self.select_centre_candidate(head_dets, width, height)

        if not tracking_enabled:
            self.reset_lock()
            cand_body = (
                associate_face_to_body(centre_candidate['bbox'], body_candidates, width, height)
                if centre_candidate is not None
                else None
            )
            return {
                'centre_candidate': centre_candidate,
                'locked_face': None,
                'locked_body': cand_body,
                'track_target': None,
                'locked_target_id': None,
                'target_locked': False,
                'newly_locked': False,
            }

        newly_locked = False
        matched_face = None
        matched_body = None

        if not self.target_locked:
            if centre_candidate is not None:
                self._next_id += 1
                self.locked_target_id = self._next_id
                self.target_locked = True
                self.locked_face_box = list(centre_candidate['bbox'])
                self.last_face_seen_ts = now
                matched_face = centre_candidate
                matched_body = associate_face_to_body(matched_face['bbox'], body_candidates, width, height)
                if matched_body is not None:
                    self.locked_body_box = list(matched_body['bbox'])
                    self.last_body_seen_ts = now
                newly_locked = True
        else:
            matched_face = self.match_locked_face(head_dets, width, height)
            if matched_face is not None:
                self.locked_face_box = list(matched_face['bbox'])
                self.last_face_seen_ts = now
                matched_body = associate_face_to_body(matched_face['bbox'], body_candidates, width, height)
                if matched_body is None and self.locked_body_box is not None:
                    matched_body = self._match_box(
                        self.locked_body_box, body_candidates, width, height, iou_thresh=0.12, dist_thresh=0.28
                    )
                if matched_body is not None:
                    self.locked_body_box = list(matched_body['bbox'])
                    self.last_body_seen_ts = now
            else:
                # Face temporarily invisible (e.g. turned away or lying down): follow locked body
                if self.locked_body_box is not None:
                    matched_body = self._match_box(
                        self.locked_body_box, body_candidates, width, height, iou_thresh=0.10, dist_thresh=0.30
                    )
                elif self.locked_face_box is not None:
                    matched_body = associate_face_to_body(self.locked_face_box, body_candidates, width, height)

                if matched_body is not None:
                    self.locked_body_box = list(matched_body['bbox'])
                    self.last_body_seen_ts = now
                    # Re-bind face if a face re-appears inside this locked body box
                    best_rebind = None
                    best_rebind_score = -1e9
                    for hd in head_dets:
                        if associate_face_to_body(hd['bbox'], [matched_body], width, height) is not None:
                            bx1, by1, bx2, by2 = matched_body['bbox']
                            bw = max(1.0, bx2 - bx1)
                            bh = max(1.0, by2 - by1)
                            anchor_x = (bx1 + bx2) * 0.5
                            anchor_y = (by1 + by2) * 0.5 if bw > bh * 1.05 else (by1 + bh * 0.25)
                            dist = math.hypot(hd['center'][0] - anchor_x, hd['center'][1] - anchor_y)
                            sc = -dist + float(hd.get('conf', 0.5)) * 10.0
                            if sc > best_rebind_score:
                                best_rebind_score = sc
                                best_rebind = hd
                    if best_rebind is not None:
                        matched_face = best_rebind
                        self.locked_face_box = list(best_rebind['bbox'])
                        self.last_face_seen_ts = now
                else:
                    face_expired = (now - self.last_face_seen_ts) > self.reacquire_timeout_sec
                    body_expired = (self.locked_body_box is None) or (
                        (now - self.last_body_seen_ts) > self.reacquire_timeout_sec
                    )
                    if face_expired and body_expired:
                        self.reset_lock()

        track_target = None
        if matched_face is not None:
            track_target = matched_face['center']
        elif matched_body is not None:
            track_target = _box_center(matched_body['bbox'])

        return {
            'centre_candidate': centre_candidate,
            'locked_face': matched_face,
            'locked_body': matched_body,
            'track_target': track_target,
            'locked_target_id': self.locked_target_id,
            'target_locked': self.target_locked,
            'newly_locked': newly_locked,
        }


class FallGuardApp:
    RISK_LABELS = {'fall', 'falling', 'pre_fall', 'fallen', 'risk'}
    RISK_STREAK_TRIGGER = 2
    POSTURE_ZH = {
        'fall': '跌倒',
        'falling': '正在跌倒（預警）',
        'pre_fall': '跌倒前兆（預警）',
        'standing': '站立',
        'walking': '行走',
        'sitting': '坐姿',
        'bending': '彎腰',
        'tracking': '追蹤中',
        'none': '無目標',
    }

    def __init__(self, args, load_models=True):
        self.args = args
        self.running = True
        self.lock = threading.Lock()
        self.relay = RelayClient(args.worker_url, args.room)
        self.gimbal = GimbalController(
            args.serial,
            args.baud,
            pan_dir=args.pan_dir,
            tilt_dir=args.tilt_dir,
            deadzone=args.deadzone,
        )

        self.model_path, self.model_name = resolve_model_path(args.model)
        self.model = None
        if load_models and YOLO is not None:
            try:
                self.model = YOLO(self.model_path, task='detect')
                print(f'[yolo] loaded {self.model_path} (imgsz={args.imgsz}) classes={self.model.names}', flush=True)
            except Exception as e:
                print(f'[yolo] failed to load {self.model_path}: {e}', flush=True)

        pose_model_arg = getattr(args, 'pose_model', '~/gimbal/yolo11n-pose.pt')
        fall_model_arg = getattr(args, 'fall_model', '~/gimbal/fall_best.pt')
        detector_mode_arg = getattr(args, 'detector_mode', 'auto')
        self.fall_detector = FallDetector(
            model_path=pose_model_arg,
            fall_model_path=fall_model_arg,
            detector_mode=detector_mode_arg,
            imgsz=args.imgsz,
            conf=max(float(args.conf), 0.55),
            risk_streak_threshold=self.RISK_STREAK_TRIGGER,
            safe_streak_threshold=8,
            load_model=load_models,
        )

        self.fall_detection_enabled = False
        self.sensitivity = self.fall_detector.sensitivity
        self.status = 'standby'
        self.posture = 'none'
        self.confidence = 0.0
        self.fall_reason = ''
        self.inference_ms = 0.0
        self.grace_total = float(args.grace)
        self.grace_remaining = 0.0
        self.grace_started_at = 0.0
        self.simulated = False
        self.alert_active = False
        self.alert_id = None
        self.tracking_enabled = True
        self.stream_enabled = True
        self.viewer_active = False
        self.fps = 0.0
        self.detections = []
        self.camera_ok = False
        self.risk_streak = 0
        self.safe_streak = 0
        self.last_cmd_ack = None
        self.stream_fps = 0.0

        self._last_head_center = None
        self.person_tracker = PersonLockTracker(reacquire_timeout_sec=2.8)
        self.locked_target_id = None
        self.target_locked = False
        self._track_epoch = 0
        self.latest_jpeg = None
        self.latest_jpeg_ts = 0.0

    @staticmethod
    def _ascii_posture_label(posture, raw_cls=''):
        p_low = str(posture or '').lower()
        if p_low == 'pre_fall':
            return 'PRE-FALL'
        if p_low == 'falling':
            return 'FALLING'
        if p_low == 'fall':
            return 'Fall Detected'
        raw = str(raw_cls or '').strip()
        if raw and raw.isascii() and raw.lower() not in {'person', ''}:
            return raw
        mapping = {
            'fall': 'Fall Detected',
            'falling': 'FALLING',
            'pre_fall': 'PRE-FALL',
            'sitting': 'Sitting',
            'walking': 'Walking',
            'standing': 'Standing',
            'bending': 'Bending',
            'tracking': 'Tracking',
            'none': 'None',
        }
        return mapping.get(p_low, 'Unknown')

    def _select_primary_head(self, head_dets, width, height):
        return PersonLockTracker.select_centre_candidate(head_dets, width, height)

    def _build_alert_payload(self, now, detail_suffix='緩衝倒數結束未取消'):
        posture_zh = self.POSTURE_ZH.get(self.posture, self.posture)
        reason_txt = f'（{self.fall_reason}）' if self.fall_reason else ''
        is_onset = self.posture in {'pre_fall', 'falling'}
        title = '偵測到人員開始跌倒（預警警報）' if is_onset else '緊急跌倒警報已觸發'
        return {
            'type': 'alert',
            'alert_id': self.alert_id,
            'posture': self.posture,
            'confidence': round(float(self.confidence), 3),
            'fall_reason': self.fall_reason,
            'title': title,
            'detail': f'偵測到{posture_zh}{reason_txt}（信心度 {int(self.confidence * 100)}%），{detail_suffix}',
            'level': 'danger',
            'ts': int(now * 1000),
        }

    def handle_command(self, cmd):
        ctype = cmd.get('type', '')
        ok = True
        trigger_alert_payload = None
        with self.lock:
            if ctype == 'cancel_alert':
                self.status = 'monitoring' if self.fall_detection_enabled else 'standby'
                self.grace_remaining = 0.0
                self.grace_started_at = 0.0
                self.alert_active = False
                self.alert_id = None
                if self.simulated:
                    self.posture = 'none'
                    self.confidence = 0.0
                self.simulated = False
                self.fall_reason = ''
                self.risk_streak = 0
                self.safe_streak = 0
                self.fall_detector.reset()
            elif ctype == 'ack_alert':
                self.alert_active = False
                self.status = 'monitoring' if self.fall_detection_enabled else 'standby'
                self.grace_remaining = 0.0
                if self.simulated:
                    self.posture = 'none'
                    self.confidence = 0.0
                self.simulated = False
                self.fall_reason = ''
                self.risk_streak = 0
                self.safe_streak = 0
                self.fall_detector.reset()
            elif ctype == 'center_gimbal':
                ok = bool(self.gimbal.center(manual=True))
                self._last_head_center = None
            elif ctype == 'nudge_gimbal':
                try:
                    raw_dpan = cmd.get('dpan', 0)
                    raw_dtilt = cmd.get('dtilt', 0)
                    if (
                        raw_dpan is None
                        or raw_dtilt is None
                        or isinstance(raw_dpan, bool)
                        or isinstance(raw_dtilt, bool)
                    ):
                        raise ValueError('invalid nudge delta')
                    dpan = float(raw_dpan)
                    dtilt = float(raw_dtilt)
                    if not (math.isfinite(dpan) and math.isfinite(dtilt)):
                        raise ValueError('non-finite nudge delta')
                    ok = bool(self.gimbal.nudge_delta(int(round(dpan)), int(round(dtilt)), manual=True))
                except (TypeError, ValueError):
                    ok = False
            elif ctype == 'reselect_target':
                self._track_epoch += 1
                self.person_tracker.reset_lock()
                self.locked_target_id = None
                self.target_locked = False
                self.gimbal.reset_filter()
                self.fall_detector.reset()
                self.risk_streak = 0
                self.safe_streak = 0
                self._last_head_center = None
                print('[cmd] 已重置鎖定目標（待重新鎖定畫面中心人員）', flush=True)
            elif ctype == 'toggle_tracking':
                self._track_epoch += 1
                self.tracking_enabled = bool(cmd.get('enabled', True))
                self.person_tracker.reset_lock()
                self.locked_target_id = None
                self.target_locked = False
                self.gimbal.reset_filter()
                if not self.tracking_enabled:
                    self._last_head_center = None
            elif ctype == 'toggle_detection':
                enabled = bool(cmd.get('enabled', False))
                self.fall_detection_enabled = enabled
                self.risk_streak = 0
                self.safe_streak = 0
                self.fall_detector.reset()
                if enabled:
                    if self.status == 'standby':
                        self.status = 'monitoring'
                else:
                    self.status = 'standby'
                    self.grace_remaining = 0.0
                    self.grace_started_at = 0.0
                    self.alert_active = False
                    self.alert_id = None
                    self.simulated = False
                    self.posture = 'none'
                    self.confidence = 0.0
                    self.fall_reason = ''
                    self.inference_ms = 0.0
            elif ctype == 'set_stream':
                self.stream_enabled = bool(cmd.get('enabled', True))
            elif ctype == 'set_grace':
                try:
                    raw_sec = cmd.get('seconds', 0)
                    if raw_sec is None or isinstance(raw_sec, bool):
                        raise ValueError('invalid grace seconds')
                    sec = float(raw_sec)
                    if not math.isfinite(sec):
                        raise ValueError('non-finite grace seconds')
                    self.grace_total = max(0.0, min(30.0, sec))
                except (TypeError, ValueError):
                    ok = False
            elif ctype == 'set_sensitivity':
                try:
                    raw_level = cmd.get('level', cmd.get('sensitivity', ''))
                    if not isinstance(raw_level, str):
                        raise ValueError('invalid sensitivity level')
                    self.sensitivity = self.fall_detector.set_sensitivity(raw_level)
                except (TypeError, ValueError):
                    ok = False
            elif ctype == 'simulate_fall':
                now = time.time()
                self.fall_detection_enabled = True
                self.simulated = True
                self.posture = 'fall'
                self.confidence = 0.96
                self.fall_reason = '模擬跌倒測試'
                if self.grace_total <= 0.0:
                    self.status = 'alert'
                    self.alert_active = True
                    self.alert_id = f'alert-{int(now * 1000)}'
                    self.grace_started_at = now
                    self.grace_remaining = 0.0
                    trigger_alert_payload = self._build_alert_payload(now, detail_suffix='模擬測試立即觸發警報')
                else:
                    self.status = 'grace'
                    self.alert_active = False
                    self.alert_id = None
                    self.grace_started_at = now
                    self.grace_remaining = self.grace_total
            else:
                ok = False

            self.last_cmd_ack = {
                'id': cmd.get('id'),
                'type': ctype,
                'ok': bool(ok),
                'ts': time.time(),
                'tracking_enabled': self.tracking_enabled,
                'fall_detection_enabled': self.fall_detection_enabled,
                'stream_enabled': self.stream_enabled,
                'sensitivity': self.sensitivity,
                'locked_target_id': self.locked_target_id,
                'target_locked': self.target_locked,
                'pan': self.gimbal.pan,
                'tilt': self.gimbal.tilt,
            }
        if trigger_alert_payload:
            try:
                self.relay.post_json('/api/pi/alert', trigger_alert_payload)
            except Exception as e:
                print(f'[relay] alert push error: {e}', flush=True)
        print(f'[cmd] handled {ctype} ok={ok}', flush=True)
        return ok

    def update_state_machine(self, posture, confidence, fall_reason=''):
        now = time.time()
        trigger_alert_payload = None

        with self.lock:
            if not self.simulated:
                if self.status != 'alert':
                    self.posture = posture
                    self.confidence = confidence
                    self.fall_reason = fall_reason
                conf_floor = float(self.fall_detector.conf)
                is_risk = (
                    self.fall_detection_enabled
                    and posture.lower() in self.RISK_LABELS
                    and confidence >= conf_floor
                )
            else:
                is_risk = True

            if not self.fall_detection_enabled and not self.simulated:
                self.status = 'standby'
                self.grace_remaining = 0.0
                self.risk_streak = 0
                self.safe_streak = 0
                return

            if self.status == 'standby':
                self.status = 'monitoring'

            streak_trigger = max(1, int(getattr(self.fall_detector, 'risk_streak_threshold', self.RISK_STREAK_TRIGGER)))
            if self.status == 'monitoring':
                if is_risk:
                    self.risk_streak += 1
                    self.safe_streak = 0
                    if self.risk_streak >= streak_trigger:
                        if self.grace_total <= 0.0:
                            self.status = 'alert'
                            self.alert_active = True
                            self.alert_id = f'alert-{int(now * 1000)}'
                            self.grace_started_at = now
                            self.grace_remaining = 0.0
                            trigger_alert_payload = self._build_alert_payload(now, detail_suffix='立即發送即時警報')
                        else:
                            self.status = 'grace'
                            self.grace_started_at = now
                            self.grace_remaining = self.grace_total
                else:
                    self.risk_streak = 0
                    self.safe_streak += 1

            elif self.status == 'grace':
                elapsed = now - self.grace_started_at
                self.grace_remaining = max(0.0, self.grace_total - elapsed)
                if not self.simulated and not is_risk:
                    self.safe_streak += 1
                    if self.safe_streak >= 8:
                        self.status = 'monitoring'
                        self.grace_remaining = 0.0
                        self.risk_streak = 0
                        return
                else:
                    self.safe_streak = 0

                if self.status == 'grace' and self.grace_remaining <= 0.0:
                    self.status = 'alert'
                    self.alert_active = True
                    self.alert_id = f'alert-{int(now * 1000)}'
                    trigger_alert_payload = self._build_alert_payload(now, detail_suffix='緩衝倒數結束未取消')

        if trigger_alert_payload:
            try:
                self.relay.post_json('/api/pi/alert', trigger_alert_payload)
            except Exception as e:
                print(f'[relay] alert push error: {e}', flush=True)

    def _build_telemetry_payload(self):
        with self.lock:
            return {
                'device': 'HKUAI (Raspberry Pi)',
                'zone': self.args.zone,
                'status': self.status,
                'posture': self.posture,
                'confidence': round(float(self.confidence), 3),
                'grace_remaining': round(float(self.grace_remaining), 1),
                'grace_total': round(float(self.grace_total), 1),
                'alert_active': self.alert_active,
                'alert_id': self.alert_id,
                'tracking_enabled': self.tracking_enabled,
                'fall_detection_enabled': self.fall_detection_enabled,
                'stream_enabled': self.stream_enabled,
                'sensitivity': self.sensitivity,
                'locked_target_id': self.locked_target_id,
                'target_locked': self.target_locked,
                'pan': self.gimbal.pan,
                'tilt': self.gimbal.tilt,
                'fps': round(float(self.fps), 1),
                'stream_fps': round(float(self.stream_fps), 1),
                'detections': self.detections,
                'camera_ok': self.camera_ok,
                'servo_ok': self.gimbal.ok,
                'model': self.model_name,
                'fall_detector_model': self.fall_detector.model_name,
                'fall_reason': self.fall_reason,
                'inference_ms': round(float(self.inference_ms), 2),
                'last_cmd_ack': self.last_cmd_ack,
            }

    def telemetry_loop(self):
        while self.running:
            payload = self._build_telemetry_payload()
            try:
                res = self.relay.post_json('/api/pi/telemetry', payload)
                with self.lock:
                    self.viewer_active = bool(res.get('viewer_active', False))
                cmds = res.get('commands', [])
                if cmds:
                    for cmd in cmds:
                        self.handle_command(cmd)
                    # Push updated state back immediately so website gets instant ACK
                    try:
                        self.relay.post_json('/api/pi/telemetry', self._build_telemetry_payload())
                    except Exception as e:
                        print(f'[relay] ack push error: {e}', flush=True)
            except Exception as e:
                print(f'[relay] telemetry error: {e}', flush=True)
            with self.lock:
                active = self.viewer_active or self.status in ('grace', 'alert')
            time.sleep(0.5 if active else 1.5)

    def frame_upload_loop(self):
        last_sent_ts = 0.0
        sent_count = 0
        fps_t0 = time.time()
        while self.running:
            with self.lock:
                should_send = self.viewer_active and self.stream_enabled
                jpeg = self.latest_jpeg
                ts = self.latest_jpeg_ts
            if should_send and jpeg is not None and ts > last_sent_ts:
                t0 = time.time()
                try:
                    self.relay.post_frame(jpeg)
                    last_sent_ts = ts
                    sent_count += 1
                    dt_fps = time.time() - fps_t0
                    if dt_fps >= 1.5:
                        with self.lock:
                            self.stream_fps = sent_count / dt_fps
                        sent_count = 0
                        fps_t0 = time.time()
                except Exception as e:
                    print(f'[relay] frame push error: {e}', flush=True)
                    time.sleep(0.15)
                    continue
                elapsed = time.time() - t0
                if elapsed < 0.18:
                    time.sleep(0.18 - elapsed)
            else:
                with self.lock:
                    if not should_send:
                        self.stream_fps = 0.0
                time.sleep(0.12)

    def process_detections(self, head_dets, body_candidates, width, height, timestamp=None, body_infer_ms=0.0, frame=None):
        fts = time.time() if timestamp is None else float(timestamp)
        with self.lock:
            tracking_on = self.tracking_enabled
            detect_on = self.fall_detection_enabled
            epoch = self._track_epoch

        lock_res = self.person_tracker.update(
            head_dets,
            body_candidates,
            width,
            height,
            tracking_enabled=tracking_on,
            now=fts,
        )

        with self.lock:
            stale_lock = (not self.tracking_enabled) or (self._track_epoch != epoch)
            if stale_lock:
                self.person_tracker.reset_lock()
                self.locked_target_id = None
                self.target_locked = False
                self._last_head_center = None
                lock_res = {
                    'centre_candidate': lock_res.get('centre_candidate'),
                    'locked_face': None,
                    'locked_body': None,
                    'track_target': None,
                    'locked_target_id': None,
                    'target_locked': False,
                    'newly_locked': False,
                }
                tracking_on = self.tracking_enabled

        if lock_res['newly_locked']:
            self.gimbal.reset_filter()
            self.fall_detector.reset()

        locked_face = lock_res['locked_face']
        locked_body = lock_res['locked_body']
        track_target = lock_res['track_target']
        locked_face_bbox = locked_face['bbox'] if locked_face is not None else None

        best_posture = 'tracking' if track_target is not None else 'none'
        if locked_face is not None:
            best_conf = round(float(locked_face.get('conf', 0.0)), 3)
        elif locked_body is not None:
            best_conf = round(float(locked_body.get('conf', 0.0)), 3)
        else:
            best_conf = 0.0
        fall_reason = ''
        infer_ms = 0.0
        body_ascii_label = ''

        if detect_on:
            if self.fall_detector.model_loaded or body_candidates:
                eval_res = self.fall_detector.evaluate_locked_body(
                    locked_body,
                    width,
                    height,
                    head_bbox=locked_face_bbox,
                    timestamp=fts,
                    inference_ms=body_infer_ms,
                )
                best_posture = eval_res.posture
                best_conf = eval_res.confidence
                fall_reason = eval_res.fall_reason
                infer_ms = eval_res.inference_ms
                if eval_res.is_risk_frame and locked_body is not None and frame is not None:
                    pose_ok, pose_note = self.fall_detector.verify_fall_with_pose(
                        frame, locked_body['bbox'], width, height, fts, posture=best_posture
                    )
                    if not pose_ok:
                        with self.fall_detector._lock:
                            self.fall_detector.risk_streak = 0
                        best_posture = 'sitting'
                        fall_reason = pose_note or '骨架驗證否決誤報'
                    elif pose_note:
                        fall_reason = f'{fall_reason}（{pose_note}）' if fall_reason else pose_note
                if locked_body is not None:
                    raw_cls = locked_body.get('raw_cls', '')
                    body_ascii_label = self._ascii_posture_label(best_posture, raw_cls)
            else:
                fall_reason = '姿態模型未載入'

        if track_target is not None:
            self._last_head_center = track_target

        dets_out = []
        for d in head_dets:
            dets_out.append({
                'cls': d['cls'],
                'conf': round(float(d['conf']), 3),
                'bbox': [int(round(v)) for v in d['bbox']],
            })
        if locked_body is not None:
            dets_out.append({
                'cls': best_posture if detect_on else 'body',
                'conf': round(float(locked_body.get('conf', best_conf)), 3),
                'bbox': [int(round(v)) for v in locked_body['bbox']],
            })

        with self.lock:
            if self.tracking_enabled and self._track_epoch == epoch:
                self.locked_target_id = lock_res['locked_target_id']
                self.target_locked = bool(lock_res['target_locked'])
            else:
                self.person_tracker.reset_lock()
                self.locked_target_id = None
                self.target_locked = False
                track_target = None
            self.inference_ms = round(float(infer_ms), 2)
            self.detections = dets_out[:8]

        self.update_state_machine(best_posture, best_conf, fall_reason=fall_reason)

        with self.lock:
            should_track = self.tracking_enabled and self._track_epoch == epoch and track_target is not None
        if should_track:
            self.gimbal.track(track_target[0], track_target[1], width, height)
        else:
            self.gimbal.reset_filter()

        return {
            'lock_res': lock_res,
            'best_posture': best_posture,
            'best_conf': best_conf,
            'fall_reason': fall_reason,
            'body_ascii_label': body_ascii_label,
            'tracking_on': tracking_on,
            'detect_on': detect_on,
        }

    def run(self):
        if cv2 is None:
            raise RuntimeError('OpenCV (cv2) is required to run camera loop')

        t_tel = threading.Thread(target=self.telemetry_loop, daemon=True)
        t_frm = threading.Thread(target=self.frame_upload_loop, daemon=True)
        t_tel.start()
        t_frm.start()

        cam = CameraReader(self.args.camera, width=640, height=480)
        last_frame_ts = 0.0
        frame_count = 0
        fps_t0 = time.time()

        try:
            while self.running:
                frame, fts, cam_ok = cam.get_latest()
                with self.lock:
                    self.camera_ok = cam_ok
                if frame is None or fts == last_frame_ts:
                    if not cam_ok:
                        self.update_state_machine('none', 0.0, '')
                    time.sleep(0.02)
                    continue
                last_frame_ts = fts

                h, w = frame.shape[:2]
                head_dets = []

                # N1: Always run head/face model for preview & lock-on even when tracking is OFF
                if self.model is not None:
                    try:
                        results = self.model.predict(
                            frame,
                            imgsz=self.args.imgsz,
                            conf=self.args.conf,
                            verbose=False,
                        )
                        if results:
                            r = results[0]
                            names = r.names or {}
                            for box in r.boxes:
                                cls_id = int(box.cls[0])
                                conf = float(box.conf[0])
                                label = str(names.get(cls_id, cls_id))
                                x1, y1, x2, y2 = [int(v) for v in box.xyxy[0].tolist()]
                                area = max(1, (x2 - x1) * (y2 - y1))
                                cx, cy = (x1 + x2) * 0.5, (y1 + y2) * 0.5
                                head_dets.append({
                                    'cls': label,
                                    'conf': conf,
                                    'bbox': [x1, y1, x2, y2],
                                    'center': (cx, cy),
                                    'area': area,
                                })
                    except Exception as e:
                        print(f'[yolo] infer error: {e}', flush=True)

                with self.lock:
                    detect_on = self.fall_detection_enabled
                    tracking_on = self.tracking_enabled

                # N3: Run whole-body detection when fall detection is ON, OR when tracking is ON
                # and the locked face is temporarily missing (face-invisible fall continuity).
                face_missing_while_locked = (
                    tracking_on
                    and self.person_tracker.target_locked
                    and self.person_tracker.match_locked_face(head_dets, w, h) is None
                )
                body_candidates = []
                body_infer_ms = 0.0
                if self.fall_detector.model_loaded and (detect_on or face_missing_while_locked):
                    body_candidates, body_infer_ms = self.fall_detector.detect_body_candidates(frame)

                proc = self.process_detections(
                    head_dets,
                    body_candidates,
                    w,
                    h,
                    timestamp=fts,
                    body_infer_ms=body_infer_ms,
                    frame=frame,
                )
                lock_res = proc['lock_res']
                best_posture = proc['best_posture']
                body_ascii_label = proc['body_ascii_label']

                with self.lock:
                    need_stream = self.viewer_active and self.stream_enabled
                    st = self.status
                    gr = self.grace_remaining
                    cur_fps = self.fps
                    lock_id = self.locked_target_id

                if need_stream:
                    YELLOW = (0, 255, 255)
                    GREEN = (0, 255, 0)
                    centre_cand = lock_res['centre_candidate']
                    locked_face = lock_res['locked_face']
                    locked_body = lock_res['locked_body']

                    if not tracking_on:
                        # N1: All faces YELLOW, centre-closest candidate GREEN
                        for d in head_dets:
                            x1, y1, x2, y2 = [int(v) for v in d['bbox']]
                            is_cand = d is centre_cand
                            color = GREEN if is_cand else YELLOW
                            lbl = f"CANDIDATE {d['conf']:.2f}" if is_cand else f"face {d['conf']:.2f}"
                            cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
                            cv2.putText(
                                frame,
                                lbl,
                                (x1, max(20, y1 - 8)),
                                cv2.FONT_HERSHEY_SIMPLEX,
                                0.55,
                                color,
                                2,
                            )
                    else:
                        # N2: Other faces YELLOW, locked face GREEN, locked body GREEN
                        for d in head_dets:
                            if d is locked_face:
                                continue
                            x1, y1, x2, y2 = [int(v) for v in d['bbox']]
                            cv2.rectangle(frame, (x1, y1), (x2, y2), YELLOW, 2)
                            cv2.putText(
                                frame,
                                f"face {d['conf']:.2f}",
                                (x1, max(20, y1 - 8)),
                                cv2.FONT_HERSHEY_SIMPLEX,
                                0.50,
                                YELLOW,
                                2,
                            )
                        if locked_face is not None:
                            x1, y1, x2, y2 = [int(v) for v in locked_face['bbox']]
                            lbl = f"LOCKED #{lock_id} {locked_face['conf']:.2f}"
                            cv2.rectangle(frame, (x1, y1), (x2, y2), GREEN, 2)
                            cv2.putText(
                                frame,
                                lbl,
                                (x1, max(20, y1 - 8)),
                                cv2.FONT_HERSHEY_SIMPLEX,
                                0.58,
                                GREEN,
                                2,
                            )

                    if locked_body is not None and (tracking_on or detect_on):
                        bx1, by1, bx2, by2 = [int(round(v)) for v in locked_body['bbox']]
                        if detect_on and body_ascii_label:
                            blbl = f"LOCKED BODY: {body_ascii_label}"
                        elif lock_id is not None:
                            blbl = f"LOCKED BODY #{lock_id}"
                        else:
                            blbl = "CANDIDATE BODY"
                        cv2.rectangle(frame, (bx1, by1), (bx2, by2), GREEN, 2)
                        cv2.putText(
                            frame,
                            blbl,
                            (bx1, max(44, by1 - 8)),
                            cv2.FONT_HERSHEY_SIMPLEX,
                            0.55,
                            GREEN,
                            2,
                        )

                    banner_posture = self._ascii_posture_label(best_posture)
                    if st == 'standby':
                        lock_txt = f'LOCK #{lock_id}' if (tracking_on and lock_id) else ('PREVIEW' if not tracking_on else 'SEARCHING')
                        banner = f'FallGuard | {lock_txt} | Detect OFF | FPS: {cur_fps:.1f}'
                        bg_col = (55, 65, 81)
                    elif st == 'monitoring':
                        banner = f'FallGuard | LOCK #{lock_id or "-"} | {banner_posture} | FPS: {cur_fps:.1f}'
                        bg_col = (24, 96, 56)
                    elif st == 'grace':
                        banner = f'GRACE COUNTDOWN: {gr:.1f}s | {banner_posture}'
                        bg_col = (0, 140, 235)
                    else:
                        banner = 'EMERGENCY FALL ALERT ACTIVE'
                        bg_col = (20, 20, 215)
                    cv2.rectangle(frame, (0, 0), (w, 32), bg_col, -1)
                    cv2.putText(frame, banner, (10, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.56, (255, 255, 255), 2)

                    if w > 320:
                        new_h = int(h * (320.0 / w))
                        out_frame = cv2.resize(frame, (320, new_h), interpolation=cv2.INTER_AREA)
                    else:
                        out_frame = frame

                    ok_enc, buf = cv2.imencode('.jpg', out_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 45])
                    if ok_enc:
                        with self.lock:
                            self.latest_jpeg = buf.tobytes()
                            self.latest_jpeg_ts = time.time()

                frame_count += 1
                dt = time.time() - fps_t0
                if dt >= 1.0:
                    with self.lock:
                        self.fps = frame_count / dt
                    frame_count = 0
                    fps_t0 = time.time()
        finally:
            cam.close()
            self.gimbal.close()


def main():
    parser = argparse.ArgumentParser(description='FallGuard Raspberry Pi Edge Agent')
    parser.add_argument('--worker-url', default='https://fallguard-relay.marcoattck.workers.dev')
    parser.add_argument('--room', default='default')
    parser.add_argument('--model', default='~/gimbal/best.pt')
    parser.add_argument('--fall-model', default='~/gimbal/fall_best.pt')
    parser.add_argument('--pose-model', default='~/gimbal/yolo11n-pose.pt')
    parser.add_argument('--detector-mode', default='auto', choices=['auto', 'custom', 'pose', 'hybrid'])
    parser.add_argument('--camera', type=int, default=0)
    parser.add_argument('--serial', default='/dev/ttyUSB0')
    parser.add_argument('--baud', type=int, default=115200)
    parser.add_argument('--conf', type=float, default=0.45)
    parser.add_argument('--grace', type=float, default=0.0)
    parser.add_argument('--imgsz', type=int, default=320)
    parser.add_argument('--pan-dir', type=int, default=-1)
    parser.add_argument('--tilt-dir', type=int, default=-1)
    parser.add_argument('--deadzone', type=float, default=0.10)
    parser.add_argument('--zone', default='客廳與玄關通道')
    args = parser.parse_args()

    app = FallGuardApp(args)

    def _stop(signum, frame):
        app.running = False

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    print(
        f'[fallguard] starting -> {args.worker_url} '
        f'(room={args.room}, imgsz={args.imgsz}, head={app.model_name}, pose={app.fall_detector.model_name})',
        flush=True,
    )
    app.run()


if __name__ == '__main__':
    main()
