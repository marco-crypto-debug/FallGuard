#!/usr/bin/env python3
"""
FallGuard R3 Fall Detection Module.

Supports:
  1. User's custom trained YOLO fall-detection model (`fall_best_ncnn_model` /
     `fall_best.pt` with classes `{0: 'Fall Detected', 1: 'Sitting', 2: 'Walking'}`).
  2. Lightweight pose estimation (`yolo11n-pose_ncnn_model` / `.pt` fallback)
     with multi-feature biomechanical geometry and occlusion-aware weight
     renormalization.
  3. Detector modes: `auto` (prefers custom `fall_best` if available, else pose),
     `custom`, `pose`, and `hybrid`.
  4. Temporal hysteresis (`risk_streak >= 3`, `safe_streak >= 8`) across all
     detector modes, plus pure-keypoint / pure-detection evaluation APIs for
     unit tests and `benchmark_fall.py --synthetic`.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from ultralytics import YOLO
except Exception:
    YOLO = None


# COCO 17-keypoint indices
KP_NOSE = 0
KP_LEFT_EYE = 1
KP_RIGHT_EYE = 2
KP_LEFT_EAR = 3
KP_RIGHT_EAR = 4
KP_LEFT_SHOULDER = 5
KP_RIGHT_SHOULDER = 6
KP_LEFT_ELBOW = 7
KP_RIGHT_ELBOW = 8
KP_LEFT_WRIST = 9
KP_RIGHT_WRIST = 10
KP_LEFT_HIP = 11
KP_RIGHT_HIP = 12
KP_LEFT_KNEE = 13
KP_RIGHT_KNEE = 14
KP_LEFT_ANKLE = 15
KP_RIGHT_ANKLE = 16


def resolve_pose_model_path(model_arg: str) -> Tuple[str, str]:
    p = Path(model_arg).expanduser()
    if p.suffix == '.pt':
        ncnn_dir = p.with_name(f'{p.stem}_ncnn_model')
        if ncnn_dir.is_dir():
            return str(ncnn_dir), ncnn_dir.name
    return str(p), p.name


def resolve_fall_model_path(model_arg: str) -> Tuple[str, str]:
    return resolve_pose_model_path(model_arg)


def map_custom_fall_label(label: str) -> str:
    """Map custom YOLO fall-detection labels case-insensitively to canonical postures."""
    low = str(label or '').strip().lower()
    if 'fall' in low:
        return 'fall'
    if 'sit' in low:
        return 'sitting'
    if 'walk' in low:
        return 'walking'
    if 'stand' in low:
        return 'standing'
    if 'bend' in low:
        return 'bending'
    return 'standing'


def _clamp01(v: float) -> float:
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else float(v))


def _lin_score(val: float, low: float, high: float) -> float:
    if high <= low:
        return 1.0 if val >= high else 0.0
    return _clamp01((val - low) / (high - low))


def _bbox_center(bbox: Sequence[float]) -> Tuple[float, float]:
    return ((bbox[0] + bbox[2]) * 0.5, (bbox[1] + bbox[3]) * 0.5)


def _bbox_area(bbox: Sequence[float]) -> float:
    return max(0.0, bbox[2] - bbox[0]) * max(0.0, bbox[3] - bbox[1])


def _bbox_iou(a: Sequence[float], b: Sequence[float]) -> float:
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    union = _bbox_area(a) + _bbox_area(b) - inter
    return inter / max(union, 1e-6)


def associate_face_to_body(
    face_bbox: Optional[Sequence[float]],
    body_candidates: Sequence[Dict[str, Any]],
    frame_w: float,
    frame_h: float,
) -> Optional[Dict[str, Any]]:
    """
    Associate a face/head bbox with the matching whole-body detection box.
    Prefers body boxes whose upper ~70% region contains the face centre
    (or full box when horizontal), maximizing IoU and proximity.
    """
    if face_bbox is None or len(face_bbox) != 4 or not body_candidates:
        return None
    fx, fy = _bbox_center(face_bbox)
    diag = max(math.hypot(frame_w, frame_h), 1.0)
    best = None
    best_score = -1e9
    for cand in body_candidates:
        bb = cand.get('bbox')
        if not bb or len(bb) != 4:
            continue
        bx1, by1, bx2, by2 = [float(v) for v in bb]
        bw = max(1.0, bx2 - bx1)
        bh = max(1.0, by2 - by1)
        is_horiz = bw > bh * 1.05
        y_limit = (by2 + bh * 0.12) if is_horiz else (by1 + bh * 0.72)
        inside_upper = (
            (bx1 - bw * 0.12) <= fx <= (bx2 + bw * 0.12)
            and (by1 - bh * 0.12) <= fy <= y_limit
        )
        # Anchor point on body: upper-center when upright, box center when horizontal
        anchor_x = (bx1 + bx2) * 0.5
        anchor_y = (by1 + by2) * 0.5 if is_horiz else (by1 + bh * 0.25)
        dist = math.hypot(fx - anchor_x, fy - anchor_y) / diag
        iou = _bbox_iou(face_bbox, bb)
        if inside_upper or iou > 0.02 or dist < 0.28:
            score = (3.0 if inside_upper else 0.0) + iou * 2.5 - dist * 3.5 + float(cand.get('conf', 0.5)) * 0.2
            if score > best_score:
                best_score = score
                best = cand
    return best


@dataclass
class PoseCandidate:
    bbox: List[float]  # [x1, y1, x2, y2]
    conf: float
    keypoints: List[List[float]]  # 17 x [x, y, conf]


@dataclass
class FallEvalResult:
    posture: str = 'none'
    confidence: float = 0.0
    fall_reason: str = ''
    inference_ms: float = 0.0
    risk_streak: int = 0
    safe_streak: int = 0
    is_fall_confirmed: bool = False
    is_risk_frame: bool = False
    person_bbox: Optional[List[int]] = None
    person_center: Optional[Tuple[float, float]] = None
    features: Dict[str, float] = field(default_factory=dict)
    detections: List[Dict[str, Any]] = field(default_factory=list)


class FallDetector:
    """
    Unified Fall Detector supporting:
      - Custom trained YOLO fall detection (`fall_best_ncnn_model` / `fall_best.pt`)
      - Pose biomechanical + temporal detection (`yolo11n-pose_ncnn_model` / `.pt`)
      - Hybrid / Auto selection with consistent temporal hysteresis (`risk_streak >= 3`, `safe_streak >= 8`).
    """

    KP_CONF_MIN = 0.30
    RISK_STREAK_THRESHOLD = 2
    RISK_STREAK_TRIGGER = 2
    SAFE_STREAK_THRESHOLD = 7
    FALL_SCORE_THRESHOLD = 0.60
    ENABLE_PREDICTIVE_ALERT = True

    SENSITIVITY_PRESETS: Dict[str, Dict[str, Any]] = {
        'low': {
            'onset_vel_scale': 1.32,
            'fall_score_threshold': 0.68,
            'custom_conf': 0.65,
            'committed_head_y': 0.56,
            'committed_wh': 0.98,
            'risk_streak_threshold': 3,
        },
        'medium': {
            'onset_vel_scale': 1.12,
            'fall_score_threshold': 0.60,
            'custom_conf': 0.55,
            'committed_head_y': 0.52,
            'committed_wh': 0.88,
            'risk_streak_threshold': 2,
        },
        'high': {
            'onset_vel_scale': 0.90,
            'fall_score_threshold': 0.53,
            'custom_conf': 0.42,
            'committed_head_y': 0.47,
            'committed_wh': 0.78,
            'risk_streak_threshold': 1,
        },
    }

    def __init__(
        self,
        model_path: str = '~/gimbal/yolo11n-pose.pt',
        fall_model_path: str = '~/gimbal/fall_best.pt',
        detector_mode: str = 'auto',
        imgsz: int = 320,
        conf: float = 0.55,
        risk_streak_threshold: int = 2,
        safe_streak_threshold: int = 7,
        sensitivity: str = 'medium',
        load_model: bool = True,
    ):
        self.imgsz = int(imgsz)
        self.conf = float(conf)
        self._base_conf = float(conf)
        self.detector_mode = str(detector_mode or 'auto').lower()
        if self.detector_mode not in {'auto', 'custom', 'pose', 'hybrid'}:
            self.detector_mode = 'auto'

        self.risk_streak_threshold = max(1, int(risk_streak_threshold))
        self.safe_streak_threshold = max(1, int(safe_streak_threshold))
        self.fall_score_threshold = float(self.FALL_SCORE_THRESHOLD)
        self.onset_vel_scale = 1.12
        self.committed_head_y = 0.52
        self.committed_wh = 0.88
        self.sensitivity = 'medium'

        self.custom_model = None
        self.custom_model_path, self.custom_model_name = resolve_fall_model_path(fall_model_path)
        self.custom_model_loaded = False

        self.model = None  # pose model
        self.model_path, self.model_name_pose = resolve_pose_model_path(model_path)
        self.pose_model_loaded = False

        self.model_loaded = False
        self.model_name = 'unavailable'
        self.active_mode = 'unavailable'

        if not load_model:
            self.model_name = 'synthetic'
            self.active_mode = 'synthetic'
        elif YOLO is not None:
            want_custom = self.detector_mode in {'auto', 'custom', 'hybrid'}
            want_pose = self.detector_mode in {'auto', 'pose', 'hybrid'}

            if want_custom:
                cp = Path(self.custom_model_path)
                if cp.exists():
                    try:
                        self.custom_model = YOLO(self.custom_model_path, task='detect')
                        self.custom_model_loaded = True
                        print(
                            f'[fall-custom] loaded {self.custom_model_path} '
                            f'(imgsz={self.imgsz}) classes={self.custom_model.names}',
                            flush=True,
                        )
                    except Exception as e:
                        print(f'[fall-custom] failed to load {self.custom_model_path}: {e}', flush=True)
                else:
                    print(f'[fall-custom] model not found at {self.custom_model_path}', flush=True)

            # Load pose model as on-demand secondary verifier even in auto mode
            if want_pose:
                pp = Path(self.model_path)
                if pp.exists():
                    try:
                        self.model = YOLO(self.model_path, task='pose')
                        self.pose_model_loaded = True
                        print(f'[pose] loaded verifier {self.model_path} (imgsz={self.imgsz})', flush=True)
                    except Exception as e:
                        print(f'[pose] failed to load {self.model_path}: {e}', flush=True)
                else:
                    print(f'[pose] model not found at {self.model_path}', flush=True)

            if self.detector_mode == 'hybrid' and self.custom_model_loaded and self.pose_model_loaded:
                self.active_mode = 'hybrid'
                self.model_name = f'{self.custom_model_name}+{self.model_name_pose}'
                self.model_loaded = True
            elif self.custom_model_loaded and self.detector_mode in {'auto', 'custom', 'hybrid'}:
                self.active_mode = 'custom'
                self.model_name = self.custom_model_name
                self.model_loaded = True
            elif self.pose_model_loaded and self.detector_mode in {'auto', 'pose', 'hybrid'}:
                self.active_mode = 'pose'
                self.model_name = self.model_name_pose
                self.model_loaded = True
            else:
                self.active_mode = 'unavailable'
                self.model_name = 'unavailable'
                self.model_loaded = False

        # Temporal tracking & predictive trajectory buffer state
        self._lock = threading.RLock()
        self._history: deque = deque(maxlen=24)  # (timestamp, head_y_norm, height_norm, score)
        self._traj: deque = deque(maxlen=24)  # (ts, head_y_norm, body_cy_norm, body_h_norm, wh_ratio, body_cy_vy)
        self._baseline_standing_h: Optional[float] = None
        self.risk_streak = 0
        self.safe_streak = 0
        self._last_fall_ts: float = 0.0
        if sensitivity and str(sensitivity).strip().lower() != 'medium':
            self.set_sensitivity(sensitivity)

    def set_sensitivity(self, level: str) -> str:
        norm = str(level or 'medium').strip().lower()
        if norm not in self.SENSITIVITY_PRESETS:
            raise ValueError(f'Unsupported sensitivity: {level}')
        preset = self.SENSITIVITY_PRESETS[norm]
        with self._lock:
            self.sensitivity = norm
            self.onset_vel_scale = float(preset['onset_vel_scale'])
            self.fall_score_threshold = float(preset['fall_score_threshold'])
            self.committed_head_y = float(preset['committed_head_y'])
            self.committed_wh = float(preset['committed_wh'])
            self.risk_streak_threshold = max(1, int(preset['risk_streak_threshold']))
            self.conf = float(preset['custom_conf'])
        return self.sensitivity

    def reset(self):
        with self._lock:
            self._history.clear()
            self._traj.clear()
            self._ema_state = None
            self._baseline_standing_h = None
            self.risk_streak = 0
            self.safe_streak = 0
            self._last_fall_ts = 0.0

    def _update_and_check_onset(
        self,
        ts: float,
        head_y_norm: float,
        body_cy_norm: float,
        body_h_norm: float,
        wh_ratio: float,
        torso_angle_deg: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Update sliding trajectory buffer (~0.15s-0.80s) and evaluate predictive
        kinematic falling onset (velocity + downward acceleration + posture).
        Must be called under `self._lock`.
        """
        ema = getattr(self, '_ema_state', None)
        if ema is None:
            s_hy, s_bcy, s_bh, s_wh = head_y_norm, body_cy_norm, body_h_norm, wh_ratio
        else:
            alpha = 0.72
            s_hy = alpha * head_y_norm + (1.0 - alpha) * ema[0]
            s_bcy = alpha * body_cy_norm + (1.0 - alpha) * ema[1]
            s_bh = alpha * body_h_norm + (1.0 - alpha) * ema[2]
            s_wh = alpha * wh_ratio + (1.0 - alpha) * ema[3]
        self._ema_state = (s_hy, s_bcy, s_bh, s_wh)

        max_body_cy_vy = 0.0
        max_head_y_vy = 0.0
        max_height_drop_rate = 0.0
        max_wh_ratio_vel = 0.0
        max_body_cy_ay = 0.0

        # Prefer 0.14s..0.85s window; fall back to 0.06s..0.85s when buffer only has recent frames
        win_pts = [p for p in self._traj if 0.14 <= (ts - p[0]) <= 0.85]
        if not win_pts:
            win_pts = [p for p in self._traj if 0.06 <= (ts - p[0]) <= 0.85]

        for prev_ts, prev_hy, prev_bcy, prev_bh, prev_wh, prev_vy in win_pts:
            dt = ts - prev_ts
            if dt <= 0.0:
                continue
            bcy_vy = (s_bcy - prev_bcy) / dt
            hy_vy = (s_hy - prev_hy) / dt
            h_drop = (prev_bh - s_bh) / dt
            wh_vel = (s_wh - prev_wh) / dt
            if bcy_vy > max_body_cy_vy:
                max_body_cy_vy = bcy_vy
            if hy_vy > max_head_y_vy:
                max_head_y_vy = hy_vy
            if h_drop > max_height_drop_rate:
                max_height_drop_rate = h_drop
            if wh_vel > max_wh_ratio_vel:
                max_wh_ratio_vel = wh_vel
            if dt >= 0.10:
                ay = (bcy_vy - prev_vy) / dt
                if ay > max_body_cy_ay:
                    max_body_cy_ay = ay

        self._traj.append((ts, s_hy, s_bcy, s_bh, s_wh, max_body_cy_vy))

        scale = max(0.5, float(self.onset_vel_scale))
        commit_hy = float(self.committed_head_y)
        commit_wh = float(self.committed_wh)
        closeup_cropped = s_bh > 0.60 and s_hy < 0.55 and max_height_drop_rate < 0.30 * scale
        eff_wh = 0.0 if closeup_cropped else s_wh

        destabilized = (
            max_height_drop_rate >= 0.25 * scale
            or max_wh_ratio_vel >= 0.45 * scale
            or eff_wh >= commit_wh
            or (torso_angle_deg is not None and torso_angle_deg >= 32.0 * scale)
        )
        committed_drop = s_hy >= commit_hy or eff_wh >= commit_wh
        accel_onset = (
            max_body_cy_ay >= 1.25 * scale
            and max_body_cy_vy >= 0.28 * scale
            and destabilized
            and committed_drop
        )
        predictive_onset = (
            (max_body_cy_vy >= 0.35 * scale and destabilized and committed_drop)
            or accel_onset
            or (
                max_head_y_vy >= 0.42 * scale
                and max_body_cy_vy >= 0.32 * scale
                and (eff_wh >= commit_wh or (max_height_drop_rate >= 0.35 * scale and s_hy >= commit_hy + 0.01))
            )
        )

        vel_risk = _lin_score(max_body_cy_vy, 0.18 * scale, 0.72 * scale)
        head_vel_risk = _lin_score(max_head_y_vy, 0.24 * scale, 1.05 * scale)
        accel_risk = _lin_score(max_body_cy_ay, 0.60 * scale, 2.40 * scale)
        geom_risk = max(_lin_score(wh_ratio, 0.52, 1.15), _lin_score(head_y_norm, 0.38, 0.72))
        fall_risk_score = round(_clamp01(0.36 * vel_risk + 0.26 * head_vel_risk + 0.16 * accel_risk + 0.22 * geom_risk), 3)

        onset_posture = 'falling' if (wh_ratio >= 0.85 or (torso_angle_deg is not None and torso_angle_deg >= 45.0)) else 'pre_fall'
        onset_conf = round(_clamp01(max(0.65 + min(0.30, max(max_body_cy_vy, max_head_y_vy) * 0.25), fall_risk_score)), 3)

        return {
            'predictive_onset': bool(predictive_onset),
            'onset_posture': onset_posture,
            'onset_conf': onset_conf,
            'body_cy_vy': round(max_body_cy_vy, 3),
            'head_y_vy': round(max_head_y_vy, 3),
            'body_cy_ay': round(max_body_cy_ay, 3),
            'height_drop_rate': round(max_height_drop_rate, 3),
            'wh_ratio_vel': round(max_wh_ratio_vel, 3),
            'fall_risk_score': fall_risk_score,
        }

    @staticmethod
    def _valid_kp(kps: Sequence[Sequence[float]], idx: int, min_conf: float = 0.30) -> Optional[Tuple[float, float, float]]:
        if kps is None or idx >= len(kps):
            return None
        pt = kps[idx]
        if len(pt) < 2:
            return None
        c = float(pt[2]) if len(pt) >= 3 else 1.0
        if c < min_conf:
            return None
        x, y = float(pt[0]), float(pt[1])
        if x <= 0.0 and y <= 0.0:
            return None
        return (x, y, c)

    @classmethod
    def _avg_kps(
        cls, kps: Sequence[Sequence[float]], indices: Sequence[int], min_conf: float = 0.30
    ) -> Optional[Tuple[float, float]]:
        pts = []
        for idx in indices:
            p = cls._valid_kp(kps, idx, min_conf)
            if p is not None:
                pts.append(p)
        if not pts:
            return None
        return (
            sum(p[0] for p in pts) / len(pts),
            sum(p[1] for p in pts) / len(pts),
        )

    def _compute_features(
        self,
        cand: PoseCandidate,
        frame_w: float,
        frame_h: float,
        ts: float,
    ) -> Dict[str, Any]:
        x1, y1, x2, y2 = cand.bbox
        bbox_w = max(1.0, float(x2 - x1))
        bbox_h = max(1.0, float(y2 - y1))
        frame_w = max(1.0, float(frame_w))
        frame_h = max(1.0, float(frame_h))
        kps = cand.keypoints

        wh_ratio = bbox_w / bbox_h

        head_pt = self._avg_kps(kps, (KP_NOSE, KP_LEFT_EYE, KP_RIGHT_EYE, KP_LEFT_EAR, KP_RIGHT_EAR), self.KP_CONF_MIN)
        if head_pt is None:
            head_pt = ((x1 + x2) * 0.5, y1 + bbox_h * 0.12)
        head_x, head_y = head_pt
        head_y_norm = _clamp01(head_y / frame_h)

        mid_shoulder = self._avg_kps(kps, (KP_LEFT_SHOULDER, KP_RIGHT_SHOULDER), self.KP_CONF_MIN)
        mid_hip = self._avg_kps(kps, (KP_LEFT_HIP, KP_RIGHT_HIP), self.KP_CONF_MIN)
        mid_ankle = self._avg_kps(kps, (KP_LEFT_ANKLE, KP_RIGHT_ANKLE), self.KP_CONF_MIN)
        mid_knee = self._avg_kps(kps, (KP_LEFT_KNEE, KP_RIGHT_KNEE), self.KP_CONF_MIN)

        lower_body_visible = (mid_hip is not None) or (mid_knee is not None) or (mid_ankle is not None)

        torso_angle_deg: Optional[float] = None
        if mid_shoulder is not None and mid_hip is not None:
            dx = mid_hip[0] - mid_shoulder[0]
            dy = mid_hip[1] - mid_shoulder[1]
            if dy <= 0.0:
                torso_angle_deg = 90.0 + min(45.0, math.degrees(math.atan2(abs(dy), max(abs(dx), 1.0))))
            else:
                torso_angle_deg = math.degrees(math.atan2(abs(dx), max(dy, 1e-6)))
        elif mid_shoulder is not None and head_pt is not None:
            dx = mid_shoulder[0] - head_x
            dy = mid_shoulder[1] - head_y
            if dy <= 0.0:
                torso_angle_deg = 85.0
            else:
                torso_angle_deg = math.degrees(math.atan2(abs(dx), max(dy, 1e-6)))

        head_hip_dy_norm: Optional[float] = None
        if mid_hip is not None:
            head_hip_dy_norm = (mid_hip[1] - head_y) / max(bbox_w, bbox_h, 1.0)

        is_clearly_upright = (
            wh_ratio < 0.72
            and (torso_angle_deg is None or torso_angle_deg < 28.0)
            and bbox_h >= frame_h * 0.38
        )
        if is_clearly_upright:
            if self._baseline_standing_h is None:
                self._baseline_standing_h = bbox_h
            else:
                self._baseline_standing_h = 0.85 * self._baseline_standing_h + 0.15 * bbox_h

        ref_h = max(self._baseline_standing_h or 0.0, frame_h * 0.45)
        height_ratio = bbox_h / max(ref_h, 1.0)

        drop_vel = 0.0
        peak_recent_drop_vel = 0.0
        if self._history:
            for prev_ts, prev_head_y, _, _ in self._history:
                dt = ts - prev_ts
                if 0.12 <= dt <= 1.10:
                    vel = (head_y_norm - prev_head_y) / dt
                    if vel > peak_recent_drop_vel:
                        peak_recent_drop_vel = vel
            last_ts, last_head_y, _, _ = self._history[-1]
            dt_last = ts - last_ts
            if dt_last >= 0.02:
                drop_vel = max(0.0, (head_y_norm - last_head_y) / dt_last)
        effective_drop_vel = max(drop_vel * 0.5, peak_recent_drop_vel)

        s_wh = _lin_score(wh_ratio, 0.88, 1.38)
        s_angle: Optional[float] = None
        if torso_angle_deg is not None:
            s_angle = _lin_score(torso_angle_deg, 38.0, 76.0)

        if lower_body_visible:
            s_compress = _lin_score(1.0 - height_ratio, 0.30, 0.58)
        else:
            s_compress = _lin_score(1.0 - height_ratio, 0.40, 0.68)

        s_hh_dy: Optional[float] = None
        if head_hip_dy_norm is not None:
            s_hh_dy = _lin_score(0.24 - head_hip_dy_norm, 0.02, 0.18)

        s_head_low = _lin_score(head_y_norm, 0.52, 0.78)
        s_drop = _lin_score(effective_drop_vel, 0.28, 0.90)

        weighted_terms: List[Tuple[str, float, float]] = [
            ('wh_ratio', s_wh, 0.25),
            ('compress', s_compress, 0.22),
            ('head_low', s_head_low, 0.16),
            ('drop_vel', s_drop, 0.12),
        ]
        if s_angle is not None:
            weighted_terms.append(('torso_angle', s_angle, 0.22 if lower_body_visible else 0.18))
        if s_hh_dy is not None:
            weighted_terms.append(('head_hip_dy', s_hh_dy, 0.18))

        total_w = sum(w for _, _, w in weighted_terms)
        composite = sum(val * w for _, val, w in weighted_terms) / max(total_w, 1e-6)

        if (
            head_hip_dy_norm is not None
            and head_hip_dy_norm <= 0.17
            and height_ratio <= 0.55
            and head_y_norm >= 0.60
        ):
            composite = max(composite, 0.72)

        if wh_ratio >= 1.25 and (torso_angle_deg is None or torso_angle_deg >= 62.0):
            composite = max(composite, 0.78)

        is_sitting_posture = (
            torso_angle_deg is not None
            and torso_angle_deg < 30.0
            and wh_ratio < 0.98
            and (head_hip_dy_norm is None or head_hip_dy_norm > 0.17)
            and height_ratio > 0.50
        )
        if is_sitting_posture:
            composite = min(composite, 0.34)

        is_bending_posture = (
            torso_angle_deg is not None
            and 30.0 <= torso_angle_deg <= 68.0
            and wh_ratio < 1.05
            and height_ratio > 0.50
            and head_y_norm < 0.62
        )
        if is_bending_posture:
            composite = min(composite, 0.48)

        if not lower_body_visible and wh_ratio >= 1.15 and head_y_norm >= 0.55:
            composite = max(composite, 0.70)

        return {
            'composite': _clamp01(composite),
            'wh_ratio': round(wh_ratio, 3),
            'torso_angle_deg': round(torso_angle_deg, 1) if torso_angle_deg is not None else -1.0,
            'height_ratio': round(height_ratio, 3),
            'head_hip_dy_norm': round(head_hip_dy_norm, 3) if head_hip_dy_norm is not None else -1.0,
            'head_y_norm': round(head_y_norm, 3),
            'drop_vel': round(effective_drop_vel, 3),
            'lower_body_visible': 1.0 if lower_body_visible else 0.0,
            'is_sitting_posture': is_sitting_posture,
            'is_bending_posture': is_bending_posture,
            'head_y_norm_raw': head_y_norm,
            'height_ratio_raw': height_ratio,
            'torso_angle_raw': torso_angle_deg,
            'wh_ratio_raw': wh_ratio,
        }

    def _associate_person(
        self,
        candidates: List[PoseCandidate],
        head_bbox: Optional[Sequence[float]],
        frame_w: float,
        frame_h: float,
        ts: float,
    ) -> Optional[Tuple[PoseCandidate, Dict[str, Any]]]:
        if not candidates:
            return None

        scored: List[Tuple[PoseCandidate, Dict[str, Any]]] = [
            (c, self._compute_features(c, frame_w, frame_h, ts)) for c in candidates
        ]

        if head_bbox is not None and len(head_bbox) == 4:
            hx, hy = _bbox_center(head_bbox)
            diag = math.hypot(frame_w, frame_h)
            best_pair = None
            best_score = -1e9
            for cand, feat in scored:
                head_kp = self._avg_kps(
                    cand.keypoints, (KP_NOSE, KP_LEFT_EYE, KP_RIGHT_EYE, KP_LEFT_EAR, KP_RIGHT_EAR), self.KP_CONF_MIN
                )
                if head_kp is not None:
                    dist = math.hypot(head_kp[0] - hx, head_kp[1] - hy) / max(diag, 1.0)
                else:
                    cx, cy = _bbox_center(cand.bbox)
                    dist = math.hypot(cx - hx, cy - hy) / max(diag, 1.0)
                iou = _bbox_iou(cand.bbox, head_bbox)
                inside = (
                    cand.bbox[0] - 20 <= hx <= cand.bbox[2] + 20
                    and cand.bbox[1] - 20 <= hy <= cand.bbox[3] + 20
                )
                if inside or iou > 0.02 or dist < 0.25:
                    match_score = (2.0 if inside else 0.0) + iou * 3.0 - dist * 4.0 + cand.conf * 0.2
                    if match_score > best_score:
                        best_score = match_score
                        best_pair = (cand, feat)
            if best_pair is not None:
                return best_pair

        highest_risk = max(scored, key=lambda item: item[1]['composite'])
        if highest_risk[1]['composite'] >= self.fall_score_threshold:
            return highest_risk

        return max(scored, key=lambda item: _bbox_area(item[0].bbox) * max(item[0].conf, 0.1))

    def _classify_posture(self, feat: Dict[str, Any]) -> Tuple[str, float, str]:
        score = feat['composite']
        wh = feat['wh_ratio_raw']
        angle = feat['torso_angle_raw']
        hr = feat['height_ratio_raw']
        hh_dy = feat['head_hip_dy_norm']
        drop_vel = feat['drop_vel']

        if score >= self.fall_score_threshold:
            reasons = []
            if wh >= 1.15:
                reasons.append(f'寬高比={wh:.2f}')
            if angle is not None and angle >= 55.0:
                reasons.append(f'軀幹傾角={angle:.0f}°')
            if hr <= 0.58:
                reasons.append(f'高度壓縮={hr:.2f}')
            if hh_dy >= 0.0 and hh_dy <= 0.14:
                reasons.append(f'頭髖落差={hh_dy:.2f}')
            if drop_vel >= 0.35:
                reasons.append(f'急墜速度={drop_vel:.2f}')
            if not reasons:
                reasons.append(f'綜合評分={score:.2f}')
            return (
                'fall',
                round(_clamp01(0.50 + (score - self.fall_score_threshold) / max(1.0 - self.fall_score_threshold, 1e-3) * 0.48), 3),
                '、'.join(reasons),
            )

        if feat['is_bending_posture'] or (angle is not None and angle >= 30.0):
            conf = round(_clamp01(0.55 + (angle - 30.0) / 60.0 * 0.35), 3) if angle is not None else 0.60
            return 'bending', conf, f'彎腰傾角={angle:.0f}°' if angle is not None else '彎腰姿態'

        if feat['is_sitting_posture'] or (hr < 0.80 and (angle is None or angle < 30.0)):
            return 'sitting', 0.78, f'坐姿穩定(傾角={angle:.0f}°)' if angle is not None else '坐姿穩定'

        return 'standing', round(_clamp01(0.82 - score * 0.3), 3), '站立正常'

    def evaluate_custom_detections(
        self,
        detections: Sequence[Dict[str, Any]],
        frame_w: float,
        frame_h: float,
        head_bbox: Optional[Sequence[float]] = None,
        timestamp: Optional[float] = None,
        inference_ms: float = 0.0,
    ) -> FallEvalResult:
        """
        Evaluate detections from the user's custom YOLO fall-detection model
        (`Fall Detected`, `Sitting`, `Walking`) with head-association and
        temporal confirmation (`risk_streak >= 3`, `safe_streak >= 8`).
        """
        ts = float(timestamp) if timestamp is not None else time.time()
        valid: List[Dict[str, Any]] = []
        for d in detections or []:
            bb = d.get('bbox')
            if not bb or len(bb) != 4:
                continue
            raw_cls = str(d.get('cls', d.get('label', '')))
            posture = map_custom_fall_label(raw_cls)
            valid.append({
                'raw_cls': raw_cls,
                'posture': posture,
                'conf': float(d.get('conf', 0.0)),
                'bbox': [float(v) for v in bb],
            })

        with self._lock:
            if not valid:
                self.risk_streak = 0
                self.safe_streak += 1
                return FallEvalResult(
                    posture='none',
                    confidence=0.0,
                    fall_reason='未偵測到人員姿態',
                    inference_ms=round(float(inference_ms), 2),
                    risk_streak=self.risk_streak,
                    safe_streak=self.safe_streak,
                    is_fall_confirmed=False,
                    is_risk_frame=False,
                )

            selected = None
            if head_bbox is not None and len(head_bbox) == 4:
                hx, hy = _bbox_center(head_bbox)
                diag = max(math.hypot(frame_w, frame_h), 1.0)
                best_score = -1e9
                for d in valid:
                    bb = d['bbox']
                    cx, cy = _bbox_center(bb)
                    dist = math.hypot(cx - hx, cy - hy) / diag
                    iou = _bbox_iou(bb, head_bbox)
                    inside = bb[0] - 20 <= hx <= bb[2] + 20 and bb[1] - 20 <= hy <= bb[3] + 20
                    if inside or iou > 0.02 or dist < 0.30:
                        sc = (2.0 if inside else 0.0) + iou * 3.0 - dist * 4.0 + d['conf'] * 0.2
                        if sc > best_score:
                            best_score = sc
                            selected = d

            if selected is None:
                fall_cands = [d for d in valid if d['posture'] == 'fall']
                if fall_cands:
                    selected = max(fall_cands, key=lambda d: d['conf'])
                else:
                    selected = max(valid, key=lambda d: _bbox_area(d['bbox']) * max(d['conf'], 0.05))

            posture = selected['posture']
            conf = round(float(selected['conf']), 3)
            bb = selected['bbox']
            bw = max(1.0, bb[2] - bb[0])
            bh = max(1.0, bb[3] - bb[1])
            wh_ratio = bw / bh
            body_cy_norm = _clamp01(((bb[1] + bb[3]) * 0.5) / max(frame_h, 1.0))
            body_h_norm = _clamp01(bh / max(frame_h, 1.0))
            if head_bbox is not None and len(head_bbox) == 4:
                head_y_norm = _clamp01(((head_bbox[1] + head_bbox[3]) * 0.5) / max(frame_h, 1.0))
            else:
                head_y_norm = _clamp01((bb[1] + bh * 0.12) / max(frame_h, 1.0))

            traj_info = self._update_and_check_onset(
                ts, head_y_norm, body_cy_norm, body_h_norm, wh_ratio, torso_angle_deg=None
            )

            closeup_cropped = body_h_norm > 0.54 and head_y_norm < 0.54
            geom_fall_ok = (
                (not closeup_cropped and wh_ratio >= self.committed_wh)
                or (head_y_norm >= 0.56 and wh_ratio >= 0.82)
                or (traj_info['body_cy_vy'] >= 0.32 * self.onset_vel_scale and head_y_norm >= self.committed_head_y)
            )
            direct_fall = posture == 'fall' and conf >= self.conf and geom_fall_ok
            if direct_fall:
                is_risk = True
                reason = f"確認倒地 {selected['raw_cls']} ({conf:.2f}, wh={wh_ratio:.2f})"
            elif self.ENABLE_PREDICTIVE_ALERT and traj_info['predictive_onset']:
                is_risk = True
                posture = traj_info['onset_posture']
                conf = max(conf, traj_info['onset_conf'])
                reason = (
                    f"預測性跌倒前兆(下墜速度={traj_info['body_cy_vy']:.2f}/s、"
                    f"高度壓縮率={traj_info['height_drop_rate']:.2f}/s)"
                )
            else:
                is_risk = False
                if posture == 'fall' and not geom_fall_ok:
                    posture = 'sitting' if head_y_norm >= 0.40 else 'standing'
                    reason = f"幾何過濾非倒地姿態(wh={wh_ratio:.2f}, hy={head_y_norm:.2f})"
                elif posture == 'sitting':
                    reason = f"自訂模型判定坐姿 ({selected['raw_cls']})"
                elif posture == 'walking':
                    reason = f"自訂模型判定行走 ({selected['raw_cls']})"
                else:
                    reason = f"自訂模型判定安全 ({selected['raw_cls']})"

            if is_risk:
                self.risk_streak += 1
                self.safe_streak = 0
                self._last_fall_ts = ts
            else:
                self.risk_streak = 0
                self.safe_streak += 1

            confirmed = self.risk_streak >= self.risk_streak_threshold
            cx, cy = _bbox_center(selected['bbox'])

            out_dets = [
                {
                    'cls': d['posture'],
                    'raw_cls': d['raw_cls'],
                    'conf': round(d['conf'], 3),
                    'bbox': [int(round(v)) for v in d['bbox']],
                }
                for d in valid[:6]
            ]

            return FallEvalResult(
                posture=posture,
                confidence=conf,
                fall_reason=reason,
                inference_ms=round(float(inference_ms), 2),
                risk_streak=self.risk_streak,
                safe_streak=self.safe_streak,
                is_fall_confirmed=confirmed,
                is_risk_frame=is_risk,
                person_bbox=[int(round(v)) for v in selected['bbox']],
                person_center=(cx, cy),
                features={
                    'wh_ratio': round(wh_ratio, 3),
                    'head_y_norm': round(head_y_norm, 3),
                    'body_cy_vy': traj_info['body_cy_vy'],
                    'head_y_vy': traj_info['head_y_vy'],
                    'body_cy_ay': traj_info['body_cy_ay'],
                    'height_drop_rate': traj_info['height_drop_rate'],
                    'wh_ratio_vel': traj_info['wh_ratio_vel'],
                    'fall_risk_score': traj_info['fall_risk_score'],
                },
                detections=out_dets,
            )

    def evaluate_keypoints(
        self,
        persons: Sequence[Dict[str, Any]],
        frame_w: float,
        frame_h: float,
        head_bbox: Optional[Sequence[float]] = None,
        timestamp: Optional[float] = None,
        inference_ms: float = 0.0,
    ) -> FallEvalResult:
        """
        Evaluate a list of person pose dicts:
            {'bbox': [x1, y1, x2, y2], 'conf': float, 'keypoints': [[x, y, c], ...]}
        Updates temporal hysteresis state (`risk_streak`, `safe_streak`).
        """
        ts = float(timestamp) if timestamp is not None else time.time()
        candidates: List[PoseCandidate] = []
        for p in persons or []:
            bbox = p.get('bbox')
            if not bbox or len(bbox) != 4:
                continue
            candidates.append(
                PoseCandidate(
                    bbox=[float(v) for v in bbox],
                    conf=float(p.get('conf', 1.0)),
                    keypoints=p.get('keypoints') or [],
                )
            )

        with self._lock:
            selected = self._associate_person(candidates, head_bbox, frame_w, frame_h, ts)
            if selected is None:
                self.risk_streak = 0
                self.safe_streak += 1
                return FallEvalResult(
                    posture='none',
                    confidence=0.0,
                    fall_reason='未偵測到人體姿態',
                    inference_ms=round(float(inference_ms), 2),
                    risk_streak=self.risk_streak,
                    safe_streak=self.safe_streak,
                    is_fall_confirmed=False,
                    is_risk_frame=False,
                )

            cand, feat = selected
            bb = cand.bbox
            bw = max(1.0, bb[2] - bb[0])
            bh = max(1.0, bb[3] - bb[1])
            body_cy_norm = _clamp01(((bb[1] + bb[3]) * 0.5) / max(frame_h, 1.0))
            body_h_norm = _clamp01(bh / max(frame_h, 1.0))
            traj_info = self._update_and_check_onset(
                ts,
                feat['head_y_norm_raw'],
                body_cy_norm,
                body_h_norm,
                feat['wh_ratio_raw'],
                torso_angle_deg=feat['torso_angle_raw'],
            )

            posture, conf, reason = self._classify_posture(feat)
            torso_ang = feat['torso_angle_raw']
            scale = max(0.5, float(self.onset_vel_scale))
            pose_kinematic_onset = (
                torso_ang is not None
                and torso_ang >= 36.0 * scale
                and feat['drop_vel'] >= 0.25 * scale
                and (feat['head_y_norm_raw'] >= self.committed_head_y + 0.01 or feat['wh_ratio_raw'] >= self.committed_wh)
            )
            if self.ENABLE_PREDICTIVE_ALERT and posture != 'fall' and (traj_info['predictive_onset'] or pose_kinematic_onset):
                posture = traj_info['onset_posture']
                conf = max(conf, traj_info['onset_conf'])
                reason = (
                    f"預測性跌倒前兆(傾角={torso_ang:.0f}°、下墜速度={traj_info['body_cy_vy']:.2f}/s、加速度={traj_info['body_cy_ay']:.2f}/s²)"
                    if torso_ang is not None
                    else f"預測性跌倒前兆(下墜速度={traj_info['body_cy_vy']:.2f}/s、加速度={traj_info['body_cy_ay']:.2f}/s²)"
                )

            is_risk = (
                posture in {'fall', 'falling', 'pre_fall'}
                if self.ENABLE_PREDICTIVE_ALERT
                else posture == 'fall'
            )

            self._history.append((ts, feat['head_y_norm_raw'], feat['height_ratio_raw'], feat['composite']))

            if is_risk:
                self.risk_streak += 1
                self.safe_streak = 0
                self._last_fall_ts = ts
            else:
                self.risk_streak = 0
                self.safe_streak += 1

            confirmed = self.risk_streak >= self.risk_streak_threshold

            cx, cy = _bbox_center(cand.bbox)
            det_label = posture
            feat_out = {
                k: v
                for k, v in feat.items()
                if isinstance(v, (int, float)) and not k.endswith('_raw')
            }
            feat_out['body_cy_vy'] = traj_info['body_cy_vy']
            feat_out['head_y_vy'] = traj_info['head_y_vy']
            feat_out['body_cy_ay'] = traj_info['body_cy_ay']
            feat_out['height_drop_rate'] = traj_info['height_drop_rate']
            feat_out['wh_ratio_vel'] = traj_info['wh_ratio_vel']
            feat_out['fall_risk_score'] = traj_info['fall_risk_score']
            dets = [
                {
                    'cls': det_label,
                    'conf': round(conf, 3),
                    'bbox': [int(round(v)) for v in cand.bbox],
                }
            ]

            return FallEvalResult(
                posture=posture,
                confidence=conf,
                fall_reason=reason,
                inference_ms=round(float(inference_ms), 2),
                risk_streak=self.risk_streak,
                safe_streak=self.safe_streak,
                is_fall_confirmed=confirmed,
                is_risk_frame=is_risk,
                person_bbox=[int(round(v)) for v in cand.bbox],
                person_center=(cx, cy),
                features=feat_out,
                detections=dets,
            )

    def verify_fall_with_pose(
        self,
        frame: Any,
        target_bbox: Sequence[float],
        frame_w: float,
        frame_h: float,
        ts: float,
        posture: str = 'fall',
    ) -> Tuple[bool, str]:
        """Run on-demand yolo11n-pose verification when custom detector flags a fall or onset."""
        if frame is None or not self.pose_model_loaded or self.model is None:
            return True, ''
        persons, _ = self._run_pose_predict(frame)
        if not persons:
            return True, ''

        best_p = max(persons, key=lambda p: _bbox_iou(p['bbox'], target_bbox))
        if _bbox_iou(best_p['bbox'], target_bbox) < 0.10:
            return True, ''

        cand = PoseCandidate(
            bbox=[float(v) for v in best_p['bbox']],
            conf=float(best_p.get('conf', 0.5)),
            keypoints=best_p.get('keypoints') or [],
        )
        with self._lock:
            feat = self._compute_features(cand, frame_w, frame_h, ts)
        angle = feat['torso_angle_raw']
        wh = feat['wh_ratio_raw']
        is_onset = str(posture or '').lower() in {'pre_fall', 'falling'}

        if is_onset:
            if feat['is_sitting_posture'] or (angle is not None and angle < 22.0 and wh < 0.85):
                return (
                    False,
                    f"骨架否決前兆誤報(傾角={angle:.0f}°)" if angle is not None else '骨架否決前兆誤報(坐姿)',
                )
            return True, f"骨架確認失衡前兆(score={feat['composite']:.2f})"

        if feat['is_sitting_posture'] or (angle is not None and angle < 38.0 and wh < 0.98):
            return (
                False,
                f"骨架驗證否決誤報(傾角={angle:.0f}°)" if angle is not None else '骨架驗證否決誤報(坐姿)',
            )

        confirmed_by_pose = (
            feat['composite'] >= self.fall_score_threshold * 0.82
            or (angle is not None and angle >= 46.0)
            or (wh >= 1.02 and feat['head_y_norm_raw'] >= 0.52)
        )
        if not confirmed_by_pose:
            return False, f"骨架未達倒地標準(score={feat['composite']:.2f}, wh={wh:.2f})"
        return True, f"骨架交叉確認(score={feat['composite']:.2f})"

    def _run_custom_predict(self, frame: Any) -> Tuple[List[Dict[str, Any]], float]:
        t0 = time.perf_counter()
        dets: List[Dict[str, Any]] = []
        try:
            results = self.custom_model.predict(
                frame,
                imgsz=self.imgsz,
                conf=self.conf,
                verbose=False,
            )
            if results:
                r = results[0]
                names = r.names or {}
                for box in r.boxes:
                    cls_id = int(box.cls[0])
                    c = float(box.conf[0])
                    label = str(names.get(cls_id, cls_id))
                    bb = [float(v) for v in box.xyxy[0].tolist()]
                    dets.append({'cls': label, 'conf': c, 'bbox': bb})
        except Exception as e:
            print(f'[fall-custom] infer error: {e}', flush=True)
        return dets, (time.perf_counter() - t0) * 1000.0

    def _run_pose_predict(self, frame: Any) -> Tuple[List[Dict[str, Any]], float]:
        t0 = time.perf_counter()
        persons: List[Dict[str, Any]] = []
        try:
            results = self.model.predict(
                frame,
                imgsz=self.imgsz,
                conf=self.conf,
                verbose=False,
            )
            if results:
                r = results[0]
                boxes = getattr(r, 'boxes', None)
                kps_obj = getattr(r, 'keypoints', None)
                if boxes is not None and len(boxes) > 0:
                    xyxy_list = boxes.xyxy.tolist()
                    conf_list = boxes.conf.tolist()
                    kps_data = kps_obj.data.tolist() if kps_obj is not None and getattr(kps_obj, 'data', None) is not None else []
                    for i, bb in enumerate(xyxy_list):
                        persons.append({
                            'bbox': [float(v) for v in bb],
                            'conf': float(conf_list[i]) if i < len(conf_list) else 0.5,
                            'keypoints': kps_data[i] if i < len(kps_data) else [],
                        })
        except Exception as e:
            print(f'[pose] infer error: {e}', flush=True)
        return persons, (time.perf_counter() - t0) * 1000.0

    def detect_body_candidates(self, frame: Any) -> Tuple[List[Dict[str, Any]], float]:
        """
        Run active detector(s) (`custom`, `pose`, or `hybrid`) to obtain raw
        whole-body candidate boxes without mutating temporal streak state.
        """
        if frame is None or not self.model_loaded:
            return [], 0.0

        candidates: List[Dict[str, Any]] = []
        total_ms = 0.0

        if self.active_mode in {'custom', 'hybrid'} and self.custom_model is not None:
            c_dets, c_ms = self._run_custom_predict(frame)
            total_ms += c_ms
            for d in c_dets:
                raw_cls = str(d.get('cls', ''))
                candidates.append({
                    'bbox': [float(v) for v in d['bbox']],
                    'conf': float(d.get('conf', 0.0)),
                    'source': 'custom',
                    'raw_cls': raw_cls,
                    'cls': raw_cls,
                    'posture': map_custom_fall_label(raw_cls),
                    'keypoints': [],
                })

        if self.active_mode in {'pose', 'hybrid'} and self.model is not None:
            p_dets, p_ms = self._run_pose_predict(frame)
            total_ms += p_ms
            for p in p_dets:
                candidates.append({
                    'bbox': [float(v) for v in p['bbox']],
                    'conf': float(p.get('conf', 0.5)),
                    'source': 'pose',
                    'raw_cls': 'person',
                    'cls': 'person',
                    'posture': 'person',
                    'keypoints': p.get('keypoints') or [],
                })

        return candidates, total_ms

    def evaluate_locked_body(
        self,
        locked_body: Optional[Dict[str, Any]],
        frame_w: float,
        frame_h: float,
        head_bbox: Optional[Sequence[float]] = None,
        timestamp: Optional[float] = None,
        inference_ms: float = 0.0,
    ) -> FallEvalResult:
        """
        Evaluate ONLY the locked person's associated body candidate (N3 isolation).
        Other un-locked people in frame are never passed here.
        """
        if locked_body is None:
            with self._lock:
                self.risk_streak = 0
                self.safe_streak += 1
                return FallEvalResult(
                    posture='none',
                    confidence=0.0,
                    fall_reason='未偵測到鎖定人員姿態',
                    inference_ms=round(float(inference_ms), 2),
                    risk_streak=self.risk_streak,
                    safe_streak=self.safe_streak,
                    is_fall_confirmed=False,
                    is_risk_frame=False,
                )

        src = locked_body.get('source', 'pose')
        if src == 'custom' or ('keypoints' not in locked_body or not locked_body.get('keypoints')):
            if src == 'custom':
                return self.evaluate_custom_detections(
                    [{
                        'cls': locked_body.get('raw_cls', locked_body.get('cls', '')),
                        'conf': locked_body.get('conf', 0.0),
                        'bbox': locked_body['bbox'],
                    }],
                    frame_w,
                    frame_h,
                    head_bbox=head_bbox,
                    timestamp=timestamp,
                    inference_ms=inference_ms,
                )

        return self.evaluate_keypoints(
            [{
                'bbox': locked_body['bbox'],
                'conf': locked_body.get('conf', 1.0),
                'keypoints': locked_body.get('keypoints') or [],
            }],
            frame_w,
            frame_h,
            head_bbox=head_bbox,
            timestamp=timestamp,
            inference_ms=inference_ms,
        )

    def detect_frame(
        self,
        frame: Any,
        head_bbox: Optional[Sequence[float]] = None,
        timestamp: Optional[float] = None,
    ) -> FallEvalResult:
        """Run active fall detector (`custom`, `pose`, or `hybrid`) on an OpenCV BGR frame."""
        if frame is None:
            return self.evaluate_keypoints([], 640, 480, head_bbox=head_bbox, timestamp=timestamp)
        h, w = frame.shape[:2]
        if not self.model_loaded:
            return FallEvalResult(
                posture='none',
                confidence=0.0,
                fall_reason='跌倒模型未載入',
                inference_ms=0.0,
                risk_streak=self.risk_streak,
                safe_streak=self.safe_streak,
            )

        if self.active_mode == 'custom' and self.custom_model is not None:
            dets, infer_ms = self._run_custom_predict(frame)
            return self.evaluate_custom_detections(
                dets, w, h, head_bbox=head_bbox, timestamp=timestamp, inference_ms=infer_ms
            )

        if self.active_mode == 'hybrid' and self.custom_model is not None and self.model is not None:
            c_dets, c_ms = self._run_custom_predict(frame)
            # In hybrid mode, inspect custom detections statelessly first, then fuse with pose temporal state
            custom_fall = any(
                map_custom_fall_label(d['cls']) == 'fall' and d['conf'] >= self.conf
                for d in c_dets
            )
            persons, p_ms = self._run_pose_predict(frame)
            pose_res = self.evaluate_keypoints(
                persons, w, h, head_bbox=head_bbox, timestamp=timestamp, inference_ms=c_ms + p_ms
            )
            if custom_fall and not pose_res.is_risk_frame:
                with self._lock:
                    self.risk_streak += 1
                    self.safe_streak = 0
                    best_f = max(
                        (d for d in c_dets if map_custom_fall_label(d['cls']) == 'fall'),
                        key=lambda d: d['conf'],
                    )
                    cx, cy = _bbox_center(best_f['bbox'])
                    return FallEvalResult(
                        posture='fall',
                        confidence=round(float(best_f['conf']), 3),
                        fall_reason=f"混合模型判定 {best_f['cls']} ({best_f['conf']:.2f})",
                        inference_ms=round(c_ms + p_ms, 2),
                        risk_streak=self.risk_streak,
                        safe_streak=self.safe_streak,
                        is_fall_confirmed=self.risk_streak >= self.risk_streak_threshold,
                        is_risk_frame=True,
                        person_bbox=[int(round(v)) for v in best_f['bbox']],
                        person_center=(cx, cy),
                        detections=[{'cls': 'fall', 'conf': round(best_f['conf'], 3), 'bbox': [int(round(v)) for v in best_f['bbox']]}],
                    )
            return pose_res

        if self.model is not None:
            persons, infer_ms = self._run_pose_predict(frame)
            return self.evaluate_keypoints(
                persons, w, h, head_bbox=head_bbox, timestamp=timestamp, inference_ms=infer_ms
            )

        return FallEvalResult(
            posture='none',
            confidence=0.0,
            fall_reason='跌倒模型未載入',
            inference_ms=0.0,
            risk_streak=self.risk_streak,
            safe_streak=self.safe_streak,
        )

    @classmethod
    def classify_pose_sequence(
        cls,
        sequence: Sequence[Dict[str, Any]],
        frame_w: float = 640.0,
        frame_h: float = 480.0,
        fps: float = 15.0,
    ) -> Dict[str, Any]:
        """Pure-keypoint sequence classifier for deterministic testing & benchmarking."""
        det = cls(load_model=False)
        dt = 1.0 / max(fps, 1.0)
        confirmed = False
        first_confirm_idx = -1
        max_conf = 0.0
        last_res: Optional[FallEvalResult] = None
        frame_results: List[FallEvalResult] = []

        for idx, item in enumerate(sequence):
            ts = float(item.get('timestamp', idx * dt))
            head_bbox = item.get('head_bbox')
            if 'persons' in item:
                persons = item['persons']
            elif 'bbox' in item:
                persons = [item]
            else:
                persons = []
            res = det.evaluate_keypoints(persons, frame_w, frame_h, head_bbox=head_bbox, timestamp=ts)
            frame_results.append(res)
            last_res = res
            if res.is_fall_confirmed and not confirmed:
                confirmed = True
                first_confirm_idx = idx
            if res.posture in {'fall', 'falling', 'pre_fall'}:
                max_conf = max(max_conf, res.confidence)

        return {
            'fall_detected': confirmed,
            'first_confirm_frame': first_confirm_idx,
            'final_posture': last_res.posture if last_res else 'none',
            'max_fall_confidence': round(max_conf, 3),
            'fall_reason': last_res.fall_reason if last_res else '',
            'frames': frame_results,
        }

    @classmethod
    def classify_custom_sequence(
        cls,
        sequence: Sequence[Dict[str, Any]],
        frame_w: float = 640.0,
        frame_h: float = 480.0,
        fps: float = 15.0,
        conf: float = 0.35,
    ) -> Dict[str, Any]:
        """Pure-detection sequence classifier for custom YOLO model testing & benchmarking."""
        det = cls(conf=conf, load_model=False)
        dt = 1.0 / max(fps, 1.0)
        confirmed = False
        first_confirm_idx = -1
        max_conf = 0.0
        last_res: Optional[FallEvalResult] = None
        frame_results: List[FallEvalResult] = []

        for idx, item in enumerate(sequence):
            ts = float(item.get('timestamp', idx * dt))
            head_bbox = item.get('head_bbox')
            dets = item.get('detections') or []
            res = det.evaluate_custom_detections(dets, frame_w, frame_h, head_bbox=head_bbox, timestamp=ts)
            frame_results.append(res)
            last_res = res
            if res.is_fall_confirmed and not confirmed:
                confirmed = True
                first_confirm_idx = idx
            if res.posture in {'fall', 'falling', 'pre_fall'}:
                max_conf = max(max_conf, res.confidence)

        return {
            'fall_detected': confirmed,
            'first_confirm_frame': first_confirm_idx,
            'final_posture': last_res.posture if last_res else 'none',
            'max_fall_confidence': round(max_conf, 3),
            'fall_reason': last_res.fall_reason if last_res else '',
            'frames': frame_results,
        }
