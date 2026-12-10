#!/usr/bin/env python3
"""Black-box acceptance & regression tests for M1 (pi/fall_guard.py, pi/fall_detector.py, pi/benchmark_fall.py)."""

import inspect
import json
import subprocess
import sys
import threading
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PI_DIR = ROOT / 'pi'
if str(PI_DIR) not in sys.path:
    sys.path.insert(0, str(PI_DIR))


def _ensure_stub_modules():
    """Install lightweight stubs only when optional Pi hardware/CV libraries are absent locally."""
    if 'cv2' not in sys.modules:
        try:
            import cv2  # noqa: F401
        except ImportError:
            cv2_stub = types.ModuleType('cv2')
            cv2_stub.CAP_PROP_FOURCC = 6
            cv2_stub.CAP_PROP_BUFFERSIZE = 38
            cv2_stub.CAP_PROP_FRAME_WIDTH = 3
            cv2_stub.CAP_PROP_FRAME_HEIGHT = 4
            cv2_stub.FONT_HERSHEY_SIMPLEX = 0
            cv2_stub.INTER_AREA = 3
            cv2_stub.IMWRITE_JPEG_QUALITY = 1
            cv2_stub.VideoWriter_fourcc = lambda *args: 0
            cv2_stub.VideoCapture = lambda *args, **kwargs: None
            cv2_stub.rectangle = lambda *args, **kwargs: None
            cv2_stub.putText = lambda *args, **kwargs: None
            cv2_stub.resize = lambda img, *args, **kwargs: img
            cv2_stub.imencode = lambda *args, **kwargs: (False, b'')
            sys.modules['cv2'] = cv2_stub

    if 'ultralytics' not in sys.modules:
        try:
            import ultralytics  # noqa: F401
        except ImportError:
            ultra_stub = types.ModuleType('ultralytics')

            class _DummyYOLO:
                def __init__(self, *args, **kwargs):
                    self.names = {0: 'head', 1: 'helmet'}

                def predict(self, *args, **kwargs):
                    return []

            ultra_stub.YOLO = _DummyYOLO
            sys.modules['ultralytics'] = ultra_stub


_ensure_stub_modules()

import fall_guard  # noqa: E402


class FakePortHandler:
    def __init__(self, port):
        self.port = port
        self.opened = False
        self.baud = None

    def openPort(self):
        self.opened = True
        return True

    def setBaudRate(self, baud):
        self.baud = baud
        return True

    def closePort(self):
        self.opened = False


class FakeSmsSts:
    def __init__(self, port_handler):
        self.port_handler = port_handler
        self.writes = []
        self.fail_ids = set()
        self.fail_writes_remaining = 0
        self.positions = {1: 2048, 2: 2048}

    def ReadPos(self, servo_id):
        return self.positions.get(servo_id, 2048), fall_guard.COMM_SUCCESS, 0

    def WritePosEx(self, servo_id, pos, speed, acc):
        self.writes.append((servo_id, pos, speed, acc))
        if self.fail_writes_remaining > 0:
            self.fail_writes_remaining -= 1
            return 1, 1
        if servo_id in self.fail_ids:
            return 1, 1
        self.positions[servo_id] = pos
        return fall_guard.COMM_SUCCESS, 0


class TestGimbalController(unittest.TestCase):
    def setUp(self):
        self._orig_port_handler = fall_guard.PortHandler
        self._orig_sms_sts = fall_guard.sms_sts
        self._orig_comm_success = fall_guard.COMM_SUCCESS
        fall_guard.COMM_SUCCESS = 0
        fall_guard.PortHandler = FakePortHandler
        fall_guard.sms_sts = FakeSmsSts

    def tearDown(self):
        fall_guard.PortHandler = self._orig_port_handler
        fall_guard.sms_sts = self._orig_sms_sts
        fall_guard.COMM_SUCCESS = self._orig_comm_success

    def test_defaults_baud_and_directions(self):
        sig = inspect.signature(fall_guard.GimbalController.__init__)
        self.assertEqual(sig.parameters['baud'].default, 115200)
        self.assertEqual(sig.parameters['pan_dir'].default, -1)
        self.assertEqual(sig.parameters['tilt_dir'].default, -1)

        g = fall_guard.GimbalController()
        self.assertEqual(g.port_handler.baud, 115200)
        self.assertEqual(g.pan_dir, -1)
        self.assertEqual(g.tilt_dir, -1)
        self.assertTrue(g.ok)

    def test_startup_reads_pos_and_retries_center_on_transient_failure(self):
        class RetryFakeSms(FakeSmsSts):
            read_calls = []

            def __init__(self, ph):
                super().__init__(ph)
                self.positions = {1: 1800, 2: 2200}
                # Fail first 2 WritePosEx calls (attempt 1), succeed on retry
                self.fail_writes_remaining = 2

            def ReadPos(self, servo_id):
                self.read_calls.append(servo_id)
                return super().ReadPos(servo_id)

        fall_guard.sms_sts = RetryFakeSms
        g = fall_guard.GimbalController()
        self.assertIn(1, RetryFakeSms.read_calls)
        self.assertIn(2, RetryFakeSms.read_calls)
        self.assertEqual(g.pan, g.CENTER)
        self.assertEqual(g.tilt, g.CENTER)
        self.assertGreaterEqual(len(g.packet_handler.writes), 4)

    def test_move_does_not_update_position_when_write_servo_fails(self):
        g = fall_guard.GimbalController()
        g.pan = 2048
        g.tilt = 2048
        g.packet_handler.fail_ids.add(g.PAN_ID)
        ok = g.move(2200, 2150)
        self.assertFalse(ok)
        self.assertEqual(g.pan, 2048, 'pan must not update if PAN servo write failed')
        # Tilt should either remain 2048 or only update independently, never leave pan drifted
        g.packet_handler.fail_ids.clear()
        g.packet_handler.fail_ids.add(g.TILT_ID)
        prev_tilt = g.tilt
        ok2 = g.move(2200, 2300)
        self.assertFalse(ok2)
        self.assertEqual(g.tilt, prev_tilt, 'tilt must not update if TILT servo write failed')

    def test_center_manual_bypasses_deadband_and_sets_override(self):
        g = fall_guard.GimbalController()
        g.pan = g.CENTER
        g.tilt = g.CENTER
        g.ema_x = 123.0
        g.ema_y = 234.0
        g.prev_err_x = 0.5
        g.prev_err_y = -0.5
        writes_before = len(g.packet_handler.writes)

        ok = g.center(manual=True)
        self.assertTrue(ok)
        self.assertEqual(
            len(g.packet_handler.writes) - writes_before,
            2,
            'center(manual=True) must write both servos even when already at CENTER',
        )
        self.assertGreater(g.manual_override_until, time.time() + 1.0)
        self.assertIsNone(g.ema_x)
        self.assertIsNone(g.ema_y)
        self.assertEqual(g.prev_err_x, 0.0)
        self.assertEqual(g.prev_err_y, 0.0)

        g.packet_handler.fail_ids.add(g.PAN_ID)
        self.assertFalse(g.center(manual=True))

    def test_nudge_delta_clamping_and_override(self):
        g = fall_guard.GimbalController()
        self.assertTrue(hasattr(g, 'nudge_delta'), 'GimbalController must expose atomic nudge_delta')
        ok = g.nudge_delta(dpan=100, dtilt=90, manual=True)
        self.assertTrue(ok)
        self.assertEqual(g.pan, 2148)
        self.assertEqual(g.tilt, 2138)
        self.assertGreater(g.manual_override_until, time.time() + 0.5)

        # Clamping check
        ok_clamp = g.nudge_delta(dpan=5000, dtilt=-5000, manual=True)
        self.assertTrue(ok_clamp)
        self.assertEqual(g.pan, g.PAN_MAX)
        self.assertEqual(g.tilt, g.TILT_MIN)

        # Failure return check
        g.packet_handler.fail_ids.add(g.TILT_ID)
        prev_tilt = g.tilt
        ok_fail = g.nudge_delta(dpan=0, dtilt=50, manual=True)
        self.assertFalse(ok_fail)
        self.assertEqual(g.tilt, prev_tilt)

    def test_track_directions_and_manual_override(self):
        g = fall_guard.GimbalController()
        # Subject to right (err_x > 0) and below center (err_y > 0)
        # With pan_dir=-1, tilt_dir=-1: pan decreases, tilt decreases
        g.track(cx=560, cy=400, width=640, height=480)
        self.assertLess(g.pan, g.CENTER)
        self.assertLess(g.tilt, g.CENTER)

        # Manual override suppresses automatic tracking
        g.center(manual=True)
        pan_after_center, tilt_after_center = g.pan, g.tilt
        g.track(cx=40, cy=40, width=640, height=480)
        self.assertEqual(g.pan, pan_after_center)
        self.assertEqual(g.tilt, tilt_after_center)

    def test_thread_safety_concurrent_operations(self):
        g = fall_guard.GimbalController()
        errors = []

        def worker(idx):
            try:
                for i in range(60):
                    if idx % 3 == 0:
                        g.nudge_delta(10 if i % 2 == 0 else -10, 10 if i % 2 == 0 else -10, manual=(i % 10 == 0))
                    elif idx % 3 == 1:
                        g.manual_override_until = 0.0
                        g.track(120 + (i % 400), 100 + (i % 280), 640, 480)
                    else:
                        if i % 15 == 0:
                            g.center(manual=False)
                        else:
                            g.reset_filter()
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertGreaterEqual(g.pan, g.PAN_MIN)
        self.assertLessEqual(g.pan, g.PAN_MAX)
        self.assertGreaterEqual(g.tilt, g.TILT_MIN)
        self.assertLessEqual(g.tilt, g.TILT_MAX)


class _FakeArgs:
    worker_url = 'http://127.0.0.1:9'
    room = 'test'
    model = 'best.pt'
    pose_model = 'yolo11n-pose.pt'
    camera = 0
    serial = '/dev/ttyUSB0'
    baud = 115200
    conf = 0.45
    grace = 0.0
    imgsz = 320
    pan_dir = -1
    tilt_dir = -1
    deadzone = 0.10
    zone = 'Test Zone'


class TestFallGuardApp(unittest.TestCase):
    def setUp(self):
        self._orig_port_handler = fall_guard.PortHandler
        self._orig_sms_sts = fall_guard.sms_sts
        self._orig_comm_success = fall_guard.COMM_SUCCESS
        fall_guard.COMM_SUCCESS = 0
        fall_guard.PortHandler = FakePortHandler
        fall_guard.sms_sts = FakeSmsSts

    def tearDown(self):
        fall_guard.PortHandler = self._orig_port_handler
        fall_guard.sms_sts = self._orig_sms_sts
        fall_guard.COMM_SUCCESS = self._orig_comm_success

    def _make_app(self):
        app = fall_guard.FallGuardApp(_FakeArgs())
        app.relay.posted = []

        def fake_post_json(path, payload, timeout=3.5):
            app.relay.posted.append((path, payload))
            return {'ok': True}

        app.relay.post_json = fake_post_json
        return app

    def test_honest_command_ack_reflects_hardware_result(self):
        app = self._make_app()
        app.handle_command({'id': 'cmd-ok', 'type': 'center_gimbal'})
        self.assertIsNotNone(app.last_cmd_ack)
        self.assertTrue(app.last_cmd_ack['ok'])

        app.gimbal.packet_handler.fail_ids.add(app.gimbal.PAN_ID)
        app.handle_command({'id': 'cmd-fail-center', 'type': 'center_gimbal'})
        self.assertFalse(app.last_cmd_ack['ok'])

        app.handle_command({'id': 'cmd-fail-nudge', 'type': 'nudge_gimbal', 'dpan': 80, 'dtilt': 0})
        self.assertFalse(app.last_cmd_ack['ok'])

    def test_standby_never_alerts_and_reports_tracking_or_none(self):
        app = self._make_app()
        self.assertFalse(app.fall_detection_enabled)
        self.assertEqual(app.status, 'standby')

        # Even if fall posture is fed in standby, status stays standby and no alert fires
        for _ in range(5):
            app.update_state_machine('fall', 0.99)
        self.assertEqual(app.status, 'standby')
        self.assertFalse(app.alert_active)
        self.assertEqual(app.relay.posted, [])

        # Standby posture semantics: NEVER raw 'head'/'helmet'
        app.update_state_machine('tracking', 0.85)
        t1 = app._build_telemetry_payload()
        self.assertEqual(t1['posture'], 'tracking')
        self.assertNotIn(t1['posture'], ('head', 'helmet'))

        app.update_state_machine('none', 0.0)
        t2 = app._build_telemetry_payload()
        self.assertEqual(t2['posture'], 'none')

    def test_state_machine_risk_streak_recovery_and_alert_id(self):
        app = self._make_app()
        self.assertEqual(app.grace_total, 0.0)
        app.handle_command({'id': 'on', 'type': 'toggle_detection', 'enabled': True})
        self.assertEqual(app.status, 'monitoring')

        # Balanced sensitivity: 2 consecutive frames trigger alert
        for _ in range(2):
            app.update_state_machine('falling', 0.85, '急墜預警')
        self.assertEqual(app.status, 'alert')
        self.assertTrue(app.alert_active)
        self.assertIsNotNone(app.alert_id)
        self.assertTrue(str(app.alert_id).startswith('alert-'))
        alert_posts = [p for p in app.relay.posted if p[0] == '/api/pi/alert']
        self.assertEqual(len(alert_posts), 1)
        self.assertEqual(alert_posts[0][1].get('alert_id'), app.alert_id)

        # Cancel resets
        app.handle_command({'id': 'cancel', 'type': 'cancel_alert'})
        self.assertFalse(app.alert_active)
        self.assertIsNone(app.alert_id)
        self.assertEqual(app.status, 'monitoring')

        # Optional set_grace > 0 enables grace countdown + safe_streak >= 8 recovery
        app.handle_command({'id': 'grace-on', 'type': 'set_grace', 'seconds': 0.25})
        self.assertAlmostEqual(app.grace_total, 0.25, places=2)
        for _ in range(2):
            app.update_state_machine('fall', 0.90)
        self.assertEqual(app.status, 'grace')

        for i in range(7):
            app.update_state_machine('standing', 0.90)
            self.assertEqual(app.status, 'grace', f'Should stay in grace on safe frame {i + 1}')
        app.update_state_machine('standing', 0.90)
        self.assertEqual(app.status, 'monitoring')

        # Enter grace again and expire -> alert with alert_id posted to /api/pi/alert
        app.handle_command({'id': 'grace-short', 'type': 'set_grace', 'seconds': 0.08})
        for _ in range(2):
            app.update_state_machine('fall', 0.92)
        self.assertEqual(app.status, 'grace')
        time.sleep(0.12)
        app.update_state_machine('fall', 0.92)

        self.assertEqual(app.status, 'alert')
        self.assertTrue(app.alert_active)
        self.assertIsNotNone(app.alert_id)
        alert_posts2 = [p for p in app.relay.posted if p[0] == '/api/pi/alert']
        self.assertEqual(len(alert_posts2), 2)
        self.assertEqual(alert_posts2[1][1].get('alert_id'), app.alert_id)

        # set_grace(0) returns to immediate alert mode
        app.handle_command({'id': 'grace-zero', 'type': 'set_grace', 'seconds': 0})
        self.assertEqual(app.grace_total, 0.0)

    def test_single_person_target_continuity(self):
        app = self._make_app()
        dets = [
            {'cls': 'head', 'conf': 0.95, 'bbox': [500, 100, 560, 160], 'center': (530.0, 130.0), 'area': 3600},
            {'cls': 'helmet', 'conf': 0.72, 'bbox': [140, 180, 200, 240], 'center': (170.0, 210.0), 'area': 3600},
        ]
        app._last_head_center = (165.0, 205.0)
        chosen = app._select_primary_head(dets, 640, 480)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen['cls'], 'helmet')
        self.assertLess(abs(chosen['center'][0] - 170.0), 1.0)

    def test_custom_yolo_fall_labels_and_temporal_confirmation(self):
        """Follow-up N7 contract: custom YOLO {0:'Fall Detected', 1:'Sitting', 2:'Walking'} + immediate onset."""
        from fall_detector import map_custom_fall_label

        self.assertEqual(map_custom_fall_label('Fall Detected'), 'fall')
        self.assertEqual(map_custom_fall_label('fall detected'), 'fall')
        self.assertEqual(map_custom_fall_label('Sitting'), 'sitting')
        self.assertEqual(map_custom_fall_label('Walking'), 'walking')

        app = self._make_app()
        self.assertEqual(app.grace_total, 0.0)
        app.handle_command({'id': 'on', 'type': 'toggle_detection', 'enabled': True})
        self.assertEqual(app.status, 'monitoring')

        def step_custom(label, conf, ts, bbox=None):
            res = app.fall_detector.evaluate_custom_detections(
                [{'cls': label, 'conf': conf, 'bbox': bbox or [220, 120, 320, 380]}],
                640,
                480,
                timestamp=ts,
            )
            app.update_state_machine(res.posture, res.confidence, res.fall_reason)
            return res

        # 'Sitting' or 'Walking' stays safe (risk_streak = 0)
        step_custom('Sitting', 0.91, 0.1, [240, 210, 340, 410])
        self.assertEqual(app.risk_streak, 0)
        step_custom('Walking', 0.89, 0.2, [250, 120, 340, 390])
        self.assertEqual(app.risk_streak, 0)
        self.assertEqual(app.status, 'monitoring')

        # Low-conf (<0.55) does not alert; requires conf >= 0.55 for 2 frames
        res_low = step_custom('Fall Detected', 0.45, 0.3, [140, 290, 380, 410])
        self.assertFalse(res_low.is_risk_frame)
        self.assertEqual(app.status, 'monitoring')
        for k in range(2):
            res_hi = step_custom('Fall Detected', 0.85, 0.35 + k * 0.05, [140, 290, 380, 410])
        self.assertTrue(res_hi.is_risk_frame)
        self.assertTrue(res_hi.is_fall_confirmed)
        self.assertEqual(res_hi.risk_streak, 2)
        self.assertEqual(app.status, 'alert')
        self.assertTrue(app.alert_active)

        app.handle_command({'id': 'cancel1', 'type': 'cancel_alert'})
        self.assertEqual(app.status, 'monitoring')

        # Optional set_grace > 0 enables grace countdown and safe_streak >= 8 recovery
        app.handle_command({'id': 'grace-on', 'type': 'set_grace', 'seconds': 0.5})
        for k in range(2):
            step_custom('fall detected', 0.87, 0.4 + k * 0.05, [140, 290, 380, 410])
        self.assertEqual(app.status, 'grace')

        for i in range(4):
            step_custom('Sitting', 0.90, 0.5 + i * 0.1, [240, 210, 340, 410])
            self.assertEqual(app.status, 'grace')
        for i in range(3):
            step_custom('Walking', 0.90, 0.9 + i * 0.1, [250, 120, 340, 390])
            self.assertEqual(app.status, 'grace')
        step_custom('Walking', 0.90, 1.2, [250, 120, 340, 390])
        self.assertEqual(app.status, 'monitoring')

    def test_n7_default_grace_zero_and_predictive_kinematic_onset(self):
        """N7: default grace=0.0, predictive pre_fall/falling onset during collapse, 0% FPR on slow sit/walk."""
        # CLI --grace default must be 0.0
        src = (PI_DIR / 'fall_guard.py').read_text(encoding='utf-8')
        self.assertRegex(src, r"--grace.*default=0(?:\.0)?")

        # 1. Controlled slow sitting & walking must have 0% FPR
        app = self._make_app()
        app.handle_command({'id': 'on', 'type': 'toggle_detection', 'enabled': True})
        slow_sit_boxes = [
            ('Walking', [270, 90, 350, 390], 0.0),
            ('Walking', [270, 105, 350, 392], 0.2),
            ('Sitting', [268, 130, 354, 395], 0.4),
            ('Sitting', [266, 155, 358, 398], 0.6),
            ('Sitting', [265, 175, 360, 400], 0.8),
            ('Sitting', [265, 185, 360, 400], 1.0),
        ]
        for lbl, bb, ts in slow_sit_boxes:
            res = app.fall_detector.evaluate_custom_detections(
                [{'cls': lbl, 'conf': 0.90, 'bbox': bb}], 640, 480, timestamp=ts
            )
            app.update_state_machine(res.posture, res.confidence, res.fall_reason)
            self.assertNotIn(res.posture, ('pre_fall', 'falling', 'fall'))
        self.assertEqual(app.status, 'monitoring')
        self.assertFalse(app.alert_active)

        # 2. Rapid collapse even while YOLO reports 'Walking' triggers predictive pre_fall/falling after 2 frames
        app2 = self._make_app()
        app2.handle_command({'id': 'on2', 'type': 'toggle_detection', 'enabled': True})
        collapse_boxes = [
            ('Walking', [275, 80, 355, 380], 0.00),
            ('Walking', [270, 110, 365, 390], 0.08),
            ('Walking', [255, 195, 395, 405], 0.16),
            ('Walking', [235, 255, 425, 415], 0.24),
            ('Walking', [220, 275, 445, 420], 0.32),
        ]
        triggered = False
        for lbl, bb, ts in collapse_boxes:
            res = app2.fall_detector.evaluate_custom_detections(
                [{'cls': lbl, 'conf': 0.88, 'bbox': bb}], 640, 480, timestamp=ts
            )
            app2.update_state_machine(res.posture, res.confidence, res.fall_reason)
            if res.posture in ('pre_fall', 'falling', 'fall') and res.is_fall_confirmed:
                triggered = True
                break
        self.assertTrue(triggered, 'Predictive kinematic onset must fire pre_fall/falling after 2 frames')
        self.assertEqual(app2.status, 'alert')
        self.assertTrue(app2.alert_active)
        self.assertTrue(any(p[0] == '/api/pi/alert' for p in app2.relay.posted))

    def test_head_tracking_preserved_alongside_fall_detector(self):
        """best_ncnn_model drives head/helmet tracking while fall detector drives fall_detector_model."""
        app = self._make_app()
        t_standby = app._build_telemetry_payload()
        self.assertIn('model', t_standby)
        self.assertIn('fall_detector_model', t_standby)
        self.assertTrue(bool(t_standby['fall_detector_model']))
        # In standby, tracking_enabled remains True and fall_detection_enabled is False
        self.assertTrue(t_standby['tracking_enabled'])
        self.assertFalse(t_standby['fall_detection_enabled'])

    @staticmethod
    def _make_fake_yolo_result(names, items):
        class _Arr:
            def __init__(self, vals):
                self._vals = vals

            def __getitem__(self, idx):
                return self._vals[idx]

            def tolist(self):
                return list(self._vals)

        class _Box:
            def __init__(self, cls_id, conf, xyxy):
                self.cls = [cls_id]
                self.conf = [conf]
                self.xyxy = [_Arr(xyxy)]

        class _Boxes(list):
            @property
            def xyxy(self):
                return _Arr([b.xyxy[0].tolist() for b in self])

            @property
            def conf(self):
                return _Arr([b.conf[0] for b in self])

        class _Res:
            def __init__(self, n, boxes):
                self.names = n
                self.boxes = _Boxes(boxes)
                self.keypoints = None

        boxes = [_Box(cls_id, conf, xyxy) for (cls_id, conf, xyxy) in items]
        return [_Res(names, boxes)]

    def _run_app_frames(self, app, frame_steps):
        """
        Drive FallGuardApp.run() through synthetic frames with mocked CameraReader,
        cv2 drawing spies, and no-op relay/threads.
        Each item in frame_steps is a callable (step_idx, app) -> (head_items, custom_items)
        or a tuple (head_items, custom_items).
        """
        import numpy as np

        draw_calls = {'rect': [], 'text': []}
        orig_cam_cls = fall_guard.CameraReader
        orig_rect = fall_guard.cv2.rectangle
        orig_text = fall_guard.cv2.putText
        orig_imencode = fall_guard.cv2.imencode
        orig_thread = fall_guard.threading.Thread

        class _FakeCam:
            def __init__(self, *args, **kwargs):
                self.idx = 0
                self.ts = 1000.0

            def get_latest(self):
                if self.idx >= len(frame_steps):
                    app.running = False
                    return None, self.ts, True
                step = frame_steps[self.idx]
                if callable(step):
                    head_items, custom_items = step(self.idx, app)
                else:
                    head_items, custom_items = step
                app._test_head_items = head_items
                app._test_custom_items = custom_items
                self.idx += 1
                self.ts += 0.1
                return np.zeros((480, 640, 3), dtype=np.uint8), self.ts, True

            def close(self):
                pass

        class _NoopThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                pass

        class _HeadModel:
            names = {0: 'head', 1: 'helmet'}

            def predict(self, *args, **kwargs):
                return TestFallGuardApp._make_fake_yolo_result(self.names, app._test_head_items)

        class _CustomFallModel:
            names = {0: 'Fall Detected', 1: 'Sitting', 2: 'Walking'}

            def predict(self, *args, **kwargs):
                return TestFallGuardApp._make_fake_yolo_result(self.names, app._test_custom_items)

        app.model = _HeadModel()
        app.fall_detector.custom_model = _CustomFallModel()
        app.fall_detector.custom_model_loaded = True
        app.fall_detector.model_loaded = True
        if hasattr(app.fall_detector, 'detector_mode'):
            app.fall_detector.detector_mode = 'custom'
        if hasattr(app.fall_detector, 'active_mode'):
            app.fall_detector.active_mode = 'custom'
        app.viewer_active = True
        app.stream_enabled = True
        app.relay.post_frame = lambda *a, **kw: None

        def spy_rect(img, pt1, pt2, color, thickness=1):
            draw_calls['rect'].append({'pt1': tuple(pt1), 'pt2': tuple(pt2), 'color': tuple(color)})

        def spy_text(img, text, org, font, scale, color, thickness=1):
            draw_calls['text'].append({'text': str(text), 'org': tuple(org), 'color': tuple(color)})

        fall_guard.CameraReader = _FakeCam
        fall_guard.cv2.rectangle = spy_rect
        fall_guard.cv2.putText = spy_text
        fall_guard.cv2.imencode = lambda *a, **kw: (True, np.array([1, 2, 3], dtype=np.uint8))
        fall_guard.threading.Thread = _NoopThread
        try:
            app.run()
        finally:
            fall_guard.CameraReader = orig_cam_cls
            fall_guard.cv2.rectangle = orig_rect
            fall_guard.cv2.putText = orig_text
            fall_guard.cv2.imencode = orig_imencode
            fall_guard.threading.Thread = orig_thread

        return draw_calls

    def test_n1_pre_tracking_preview_colors_no_gimbal_motion(self):
        app = self._make_app()
        app.tracking_enabled = False
        writes_before = len(app.gimbal.packet_handler.writes)

        # Two faces: far-left vs centre-closest (320, 240)
        far_face = (0, 0.92, [60, 180, 140, 260])
        centre_face = (0, 0.80, [295, 210, 345, 260])
        draws = self._run_app_frames(app, [([far_face, centre_face], [])])

        # Gimbal must NOT move when tracking_enabled == False
        self.assertEqual(len(app.gimbal.packet_handler.writes), writes_before)

        # YELLOW (0, 255, 255) on other faces, GREEN (0, 255, 0) on centre-closest candidate face
        yellow_boxes = [d for d in draws['rect'] if d['color'] == (0, 255, 255)]
        green_boxes = [d for d in draws['rect'] if d['color'] == (0, 255, 0)]
        self.assertTrue(
            any(b['pt1'] == (60, 180) and b['pt2'] == (140, 260) for b in yellow_boxes),
            f'Expected YELLOW box on non-candidate face, got {yellow_boxes}',
        )
        self.assertTrue(
            any(b['pt1'] == (295, 210) and b['pt2'] == (345, 260) for b in green_boxes),
            f'Expected GREEN box on centre-closest candidate face, got {green_boxes}',
        )
        self.assertTrue(
            any('CANDIDATE' in t['text'] and t['color'] == (0, 255, 0) for t in draws['text']),
            f'Expected GREEN CANDIDATE label, got {draws["text"]}',
        )

    def test_n2_persistent_lock_and_reselect_target(self):
        app = self._make_app()
        app.tracking_enabled = True
        app.gimbal.manual_override_until = 0.0

        snapshots = []

        def step_fn(idx, a):
            if idx == 0:
                # Target A near centre, Target B larger off-centre
                return ([
                    (0, 0.82, [290, 210, 340, 260]),  # A (centre-closest)
                    (0, 0.96, [40, 120, 150, 230]),   # B (larger, higher conf, off-centre)
                ], [])
            elif idx in (1, 2):
                snapshots.append((a.locked_target_id, a.target_locked, a.gimbal.pan))
                # A moves slightly left; B moves right into dead-centre and is larger!
                return ([
                    (0, 0.80, [230, 210, 280, 260]),  # A moved left (cx=255)
                    (0, 0.98, [290, 195, 360, 275]),  # B is now right at centre (cx=325)
                ], [])
            elif idx in (3, 4):
                snapshots.append((a.locked_target_id, a.target_locked, a.gimbal.pan))
                # Transient occlusion: no faces for 2 frames (< 2.5s timeout)
                return ([], [])
            elif idx == 5:
                snapshots.append((a.locked_target_id, a.target_locked, a.gimbal.pan))
                # Re-acquire A after brief occlusion, then issue reselect_target before step 6
                return ([
                    (0, 0.82, [235, 210, 285, 260]),  # A
                    (0, 0.98, [295, 200, 365, 280]),  # B at centre
                ], [])
            else:
                if idx == 6:
                    a.handle_command({'id': 'rs1', 'type': 'reselect_target'})
                snapshots.append((a.locked_target_id, a.target_locked, a.gimbal.pan))
                return ([
                    (0, 0.82, [100, 210, 150, 260]),  # A off-centre
                    (0, 0.95, [295, 200, 365, 280]),  # B centre-closest
                ], [])

        self._run_app_frames(app, [step_fn] * 8)

        # Initial lock acquired onto A
        id1 = snapshots[0][0]
        self.assertIsNotNone(id1)
        self.assertTrue(snapshots[0][1])

        # Lock did NOT jump to B in steps 1-2 even though B was larger & closer to centre
        self.assertEqual(snapshots[1][0], id1)
        # During transient occlusion (steps 3-4), lock held (`target_locked == True`, same id)
        self.assertEqual(snapshots[3][0], id1)
        self.assertTrue(snapshots[3][1])
        # After reselect_target (step 6+), locked_target_id incremented
        self.assertGreater(app.locked_target_id, id1)
        self.assertTrue(app.target_locked)

    def test_n3_locked_only_fall_isolation_and_face_invisible_body_continuity(self):
        app = self._make_app()
        app.tracking_enabled = True
        app.gimbal.manual_override_until = 0.0
        app.grace_total = 0.15
        app.handle_command({'id': 'det-on', 'type': 'toggle_detection', 'enabled': True})

        # Phase 1: Lock onto Person A (near centre, Walking). Person B (right) falls ('Fall Detected') for 5 frames.
        phase1_steps = []
        for i in range(5):
            ax1 = 290 if i == 0 else 220
            phase1_steps.append((
                [
                    (0, 0.88, [ax1, 140, ax1 + 50, 190]),  # Person A face
                    (0, 0.88, [480, 140, 530, 190]),      # Person B face
                ],
                [
                    (2, 0.92, [ax1 - 30, 130, ax1 + 80, 420]),  # Person A: Walking
                    (0, 0.95, [420, 300, 590, 430]),            # Person B: Fall Detected!
                ],
            ))
        self._run_app_frames(app, phase1_steps)
        self.assertEqual(app.status, 'monitoring', 'Fall by un-locked Person B must NOT trigger grace/alert')
        self.assertFalse(app.alert_active)

        # Phase 2: Locked Person A falls and their face disappears (only Person B face visible),
        # body continuity must keep tracking Person A and trigger grace -> alert!
        app.running = True
        phase2_steps = []
        for i in range(8):
            def _make_step(idx):
                def _step(step_i, a):
                    if idx >= 4:
                        time.sleep(0.06)  # allow 0.15s grace timer to expire after 4-frame streak
                    return (
                        [(0, 0.88, [480, 140, 530, 190])],  # Only Person B face visible; A's face disappeared!
                        [
                            (0, 0.94, [150, 290, 340, 420]),  # Locked Person A fallen body (overlapping A's previous body)
                            (2, 0.91, [450, 130, 560, 420]),  # Person B walking
                        ],
                    )
                return _step
            phase2_steps.append(_make_step(i))

        self._run_app_frames(app, phase2_steps)
        self.assertEqual(app.status, 'alert', 'Locked Person A fall with invisible face must trigger alert via body continuity')
        self.assertTrue(app.alert_active)
        self.assertIsNotNone(app.alert_id)


class TestFallDetectorAndBenchmark(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import fall_detector  # noqa: E402
        cls.fall_detector = fall_detector

    def _make_pose_detector(self):
        cls = getattr(self.fall_detector, 'FallDetector', None)
        self.assertIsNotNone(cls, 'pi/fall_detector.py must expose FallDetector class')
        try:
            return cls(load_model=False)
        except TypeError:
            return cls()

    def _evaluate_sequence(self, detector, frames):
        """Drive detector through a sequence of (bbox_xyxy, keypoints_17x3, frame_wh) frames."""
        results = []
        for idx, (bbox, kpts, wh) in enumerate(frames):
            ts = idx * 0.1
            out = detector.evaluate_keypoints(
                persons=[{'bbox': bbox, 'conf': 0.95, 'keypoints': kpts}],
                frame_w=wh[0],
                frame_h=wh[1],
                timestamp=ts,
            )
            self.assertIsNotNone(out, 'Detector evaluation returned None')
            results.append(out)
        return results

    @staticmethod
    def _kpts_standing(cx=320, top_y=80, h=300, w=90):
        # COCO 17 keypoints: [x, y, conf]
        # 0:nose, 1:leye, 2:reye, 3:lear, 4:rear, 5:lsho, 6:rsho,
        # 7:lelb, 8:relb, 9:lwri, 10:rwri, 11:lhip, 12:rhip,
        # 13:lknee, 14:rknee, 15:lank, 16:rank
        k = [[cx, top_y, 0.9]] * 17
        sho_y = top_y + h * 0.18
        hip_y = top_y + h * 0.52
        knee_y = top_y + h * 0.76
        ank_y = top_y + h * 0.98
        k[0] = [cx, top_y + 10, 0.95]
        k[1] = [cx - 8, top_y + 6, 0.9]
        k[2] = [cx + 8, top_y + 6, 0.9]
        k[3] = [cx - 14, top_y + 10, 0.85]
        k[4] = [cx + 14, top_y + 10, 0.85]
        k[5] = [cx - w * 0.35, sho_y, 0.95]
        k[6] = [cx + w * 0.35, sho_y, 0.95]
        k[7] = [cx - w * 0.42, sho_y + 45, 0.9]
        k[8] = [cx + w * 0.42, sho_y + 45, 0.9]
        k[9] = [cx - w * 0.45, sho_y + 85, 0.85]
        k[10] = [cx + w * 0.45, sho_y + 85, 0.85]
        k[11] = [cx - w * 0.22, hip_y, 0.95]
        k[12] = [cx + w * 0.22, hip_y, 0.95]
        k[13] = [cx - w * 0.22, knee_y, 0.92]
        k[14] = [cx + w * 0.22, knee_y, 0.92]
        k[15] = [cx - w * 0.22, ank_y, 0.9]
        k[16] = [cx + w * 0.22, ank_y, 0.9]
        bbox = [cx - w / 2, top_y, cx + w / 2, top_y + h]
        return bbox, k, (640, 480)

    @staticmethod
    def _kpts_sitting(cx=320):
        # Upright torso, lower height, knees forward
        k = [[cx, 200, 0.9]] * 17
        k[0] = [cx, 195, 0.95]
        k[5] = [cx - 32, 235, 0.95]
        k[6] = [cx + 32, 235, 0.95]
        k[11] = [cx - 24, 325, 0.95]
        k[12] = [cx + 24, 325, 0.95]
        k[13] = [cx - 30, 355, 0.9]
        k[14] = [cx + 30, 355, 0.9]
        k[15] = [cx - 28, 430, 0.9]
        k[16] = [cx + 28, 430, 0.9]
        bbox = [cx - 55, 185, cx + 55, 440]
        return bbox, k, (640, 480)

    @staticmethod
    def _kpts_fall_side(cx=320, y=380):
        # Horizontal person across frame
        k = [[cx, y, 0.9]] * 17
        k[0] = [cx - 110, y - 5, 0.95]
        k[5] = [cx - 70, y - 15, 0.95]
        k[6] = [cx - 70, y + 15, 0.95]
        k[11] = [cx + 25, y - 12, 0.95]
        k[12] = [cx + 25, y + 12, 0.95]
        k[13] = [cx + 75, y - 10, 0.9]
        k[14] = [cx + 75, y + 10, 0.9]
        k[15] = [cx + 125, y - 10, 0.9]
        k[16] = [cx + 125, y + 10, 0.9]
        bbox = [cx - 130, y - 35, cx + 140, y + 40]
        return bbox, k, (640, 480)

    @staticmethod
    def _kpts_fall_forward(cx=320, y=365):
        # Foreshortened fall toward camera: bbox width ~ height (~125x110), head low, hips close to head
        k = [[cx, y, 0.9]] * 17
        k[0] = [cx, y + 25, 0.95]
        k[5] = [cx - 42, y + 5, 0.92]
        k[6] = [cx + 42, y + 5, 0.92]
        k[11] = [cx - 28, y - 20, 0.9]
        k[12] = [cx + 28, y - 20, 0.9]
        k[13] = [cx - 30, y - 35, 0.8]
        k[14] = [cx + 30, y - 35, 0.8]
        k[15] = [cx - 32, y - 48, 0.75]
        k[16] = [cx + 32, y - 48, 0.75]
        bbox = [cx - 65, y - 55, cx + 65, y + 50]
        return bbox, k, (640, 480)

    @staticmethod
    def _extract_posture(res):
        if isinstance(res, dict):
            return str(res.get('posture', '')).lower()
        return str(getattr(res, 'posture', '')).lower()

    def test_non_fall_sequences_do_not_trigger_sustained_fall(self):
        for seq_name, frames in [
            ('standing', [self._kpts_standing() for _ in range(12)]),
            ('sitting', [self._kpts_standing() for _ in range(4)] + [self._kpts_sitting() for _ in range(10)]),
        ]:
            det = self._make_pose_detector()
            outs = self._evaluate_sequence(det, frames)
            fall_count = sum(1 for o in outs if self._extract_posture(o) in ('fall', 'falling', 'pre_fall'))
            self.assertEqual(fall_count, 0, f'{seq_name} must produce 0 fall/pre_fall/falling frames')

        # Brief bending (< 1.5s) followed by recovery
        det = self._make_pose_detector()
        stand = self._kpts_standing()
        bend_bbox = [275, 190, 365, 390]
        bend_k = [list(pt) for pt in stand[1]]
        bend_k[0] = [320, 215, 0.9]
        bend_k[5] = [295, 225, 0.9]
        bend_k[6] = [345, 225, 0.9]
        bend = (bend_bbox, bend_k, (640, 480))
        frames = [stand] * 5 + [bend] * 2 + [stand] * 6
        outs = self._evaluate_sequence(det, frames)
        self.assertNotIn(self._extract_posture(outs[-1]), ('fall', 'falling', 'pre_fall'))

    def test_fall_sequences_trigger_fall(self):
        stand = self._kpts_standing()
        for name, fall_frame in [
            ('fall_side', self._kpts_fall_side()),
            ('fall_forward', self._kpts_fall_forward()),
            ('fall_collapse', self._kpts_fall_side(y=400)),
        ]:
            det = self._make_pose_detector()
            frames = [stand] * 4 + [fall_frame] * 6
            outs = self._evaluate_sequence(det, frames)
            postures = [self._extract_posture(o) for o in outs[-4:]]
            self.assertGreaterEqual(
                postures.count('fall'),
                3,
                f'{name} sequence must classify as fall (got {postures})',
            )

    def test_lower_body_occlusion_graceful_fallback(self):
        det = self._make_pose_detector()
        stand = self._kpts_standing()
        bbox, kpts, wh = self._kpts_fall_side(y=390)
        # Occlude hips, knees, ankles (indices 11..16) with conf < 0.30
        occ_kpts = [list(p) for p in kpts]
        for idx in range(11, 17):
            occ_kpts[idx] = [0.0, 0.0, 0.05]
        frames = [stand] * 3 + [(bbox, occ_kpts, wh)] * 6
        outs = self._evaluate_sequence(det, frames)
        postures = [self._extract_posture(o) for o in outs[-4:]]
        self.assertGreaterEqual(postures.count('fall'), 2)

    def test_synthetic_benchmark_cli_outputs_valid_metrics(self):
        import tempfile

        bench_script = PI_DIR / 'benchmark_fall.py'
        self.assertTrue(bench_script.exists(), 'pi/benchmark_fall.py must exist')
        with tempfile.TemporaryDirectory() as tmpdir:
            out_json = Path(tmpdir) / 'bench_report.json'
            proc = subprocess.run(
                [sys.executable, str(bench_script), '--synthetic', '--out', str(out_json)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, f'benchmark failed: {proc.stderr}\n{proc.stdout}')
            stdout = proc.stdout

            # Must contain Markdown summary table in stdout and valid JSON report in --out
            self.assertIn('|', stdout, 'Expected Markdown metrics table in stdout')
            self.assertTrue(out_json.exists(), 'Expected JSON output file via --out')
            json_obj = json.loads(out_json.read_text(encoding='utf-8'))

        self.assertIsInstance(json_obj, dict)
        models_data = json_obj.get('models') or json_obj.get('results') or json_obj
        keys_str = json.dumps(models_data)
        self.assertIn('head_heuristic', keys_str)
        self.assertIn('pose_bbox_only', keys_str)
        self.assertIn('fallguard_pose_temporal', keys_str)

        def _find_metrics(obj, substr):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if substr in str(k) and isinstance(v, dict):
                        return v
                    found = _find_metrics(v, substr)
                    if found is not None:
                        return found
            elif isinstance(obj, list):
                for item in obj:
                    if isinstance(item, dict) and substr in str(item.get('model', '')):
                        return item
                    found = _find_metrics(item, substr)
                    if found is not None:
                        return found
            return None

        m_a = _find_metrics(models_data, 'head_heuristic')
        m_b = _find_metrics(models_data, 'pose_bbox_only')
        m_c = _find_metrics(models_data, 'fallguard_pose_temporal')
        self.assertIsNotNone(m_a)
        self.assertIsNotNone(m_b)
        self.assertIsNotNone(m_c)

        for m in (m_a, m_b, m_c):
            for metric_name in ('accuracy', 'precision', 'recall', 'f1', 'fpr', 'fnr'):
                if metric_name == 'f1' and 'f1' not in m and 'f1_score' in m:
                    continue
                self.assertIn(metric_name, m, f'Missing metric {metric_name} in {m}')

        self.assertGreater(m_c['accuracy'], m_a['accuracy'])
        self.assertGreaterEqual(m_c['accuracy'], m_b['accuracy'])
        self.assertLessEqual(m_c['fpr'], m_a['fpr'])
        self.assertLessEqual(m_c['fpr'], m_b['fpr'])

        # N7: Synthetic benchmark must cover pre_fall_onset / early-onset lead-time metrics
        full_str = json.dumps(json_obj)
        self.assertIn('pre_fall', full_str.lower(), 'Expected pre_fall_onset scenario in synthetic benchmark report')
        self.assertTrue(
            'lead' in full_str.lower() or 'onset' in full_str.lower(),
            'Expected early-onset / lead-time metrics in synthetic benchmark report',
        )


if __name__ == '__main__':
    unittest.main(verbosity=2)
