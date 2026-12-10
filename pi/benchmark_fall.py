#!/usr/bin/env python3
"""
FallGuard R3 Fall Detection Evaluation & Ablation Benchmark.

Supports two clearly separated modes:
  1. `--synthetic`: Deterministic sequence ablation comparing:
       - A_head_heuristic (`best_ncnn_model` head-bbox heuristic)
       - B_pose_bbox_only (`yolo11n-pose` single-frame w/h aspect ratio)
       - C_fallguard_pose_temporal (`yolo11n-pose` biomechanical + temporal)
       - D_user_fall_model_temporal (`fall_best` custom YOLO label adapter + temporal)
     across all 7 scenarios (`standing`, `walking`, `sitting`, `bending`,
     `fall_side`, `fall_forward`, `fall_collapse`).
  2. `--video-dir <dir>` / `--live-camera`: Real Raspberry Pi 5 inference
     benchmark running `best_ncnn_model`, `yolo11n-pose_ncnn_model`, and
     `fall_best_ncnn_model` on real video clips/frames or live camera frames
     to measure true `mean` & `P95` ms/frame, effective FPS, and detection/FPR rates.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import cv2
except Exception:
    cv2 = None

try:
    from ultralytics import YOLO
except Exception:
    YOLO = None

try:
    from pi.fall_detector import FallDetector, resolve_fall_model_path, resolve_pose_model_path
except Exception:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from fall_detector import FallDetector, resolve_fall_model_path, resolve_pose_model_path


FRAME_W = 640.0
FRAME_H = 480.0
FPS = 15.0


def _make_keypoints_from_pose(
    cx: float,
    head_y: float,
    shoulder_y: float,
    hip_y: float,
    knee_y: float,
    ankle_y: float,
    shoulder_dx: float = 0.0,
    hip_dx: float = 0.0,
    knee_dx: float = 0.0,
    ankle_dx: float = 0.0,
    shoulder_w: float = 44.0,
    hip_w: float = 34.0,
    lower_conf: float = 0.90,
) -> Tuple[List[List[float]], List[float]]:
    """Construct COCO-17 keypoints and enclosing person bbox."""
    hx = cx + shoulder_dx * 1.15
    sx = cx + shoulder_dx
    px = cx + hip_dx
    kx = cx + knee_dx
    ax = cx + ankle_dx

    kps = [
        [hx, head_y, 0.95],  # 0 nose
        [hx - 6, head_y - 4, 0.92],  # 1 l_eye
        [hx + 6, head_y - 4, 0.92],  # 2 r_eye
        [hx - 12, head_y, 0.88],  # 3 l_ear
        [hx + 12, head_y, 0.88],  # 4 r_ear
        [sx - shoulder_w * 0.5, shoulder_y, 0.92],  # 5 l_shoulder
        [sx + shoulder_w * 0.5, shoulder_y, 0.92],  # 6 r_shoulder
        [sx - shoulder_w * 0.65, (shoulder_y + hip_y) * 0.5, 0.85],  # 7 l_elbow
        [sx + shoulder_w * 0.65, (shoulder_y + hip_y) * 0.5, 0.85],  # 8 r_elbow
        [sx - shoulder_w * 0.70, hip_y - 5, 0.80],  # 9 l_wrist
        [sx + shoulder_w * 0.70, hip_y - 5, 0.80],  # 10 r_wrist
        [px - hip_w * 0.5, hip_y, lower_conf],  # 11 l_hip
        [px + hip_w * 0.5, hip_y, lower_conf],  # 12 r_hip
        [kx - hip_w * 0.45, knee_y, lower_conf],  # 13 l_knee
        [kx + hip_w * 0.45, knee_y, lower_conf],  # 14 r_knee
        [ax - hip_w * 0.40, ankle_y, lower_conf],  # 15 l_ankle
        [ax + hip_w * 0.40, ankle_y, lower_conf],  # 16 r_ankle
    ]

    valid_xs = [p[0] for p in kps if p[2] >= 0.30]
    valid_ys = [p[1] for p in kps if p[2] >= 0.30]
    if not valid_xs:
        valid_xs = [cx - 30, cx + 30]
        valid_ys = [head_y - 15, shoulder_y + 20]
    pad_x = 18.0
    pad_y = 18.0
    bbox = [
        max(0.0, min(valid_xs) - pad_x),
        max(0.0, min(valid_ys) - pad_y),
        min(FRAME_W, max(valid_xs) + pad_x),
        min(FRAME_H, max(valid_ys) + pad_y),
    ]
    return kps, bbox


def _head_bbox_from_kps(kps: Sequence[Sequence[float]]) -> List[float]:
    nx, ny = kps[0][0], kps[0][1]
    return [max(0.0, nx - 22.0), max(0.0, ny - 22.0), min(FRAME_W, nx + 22.0), min(FRAME_H, ny + 22.0)]


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * max(0.0, min(1.0, t))


def generate_synthetic_dataset() -> List[Dict[str, Any]]:
    """
    Generate deterministic synthetic sequences across all 7 scenarios
    (2 variants per scenario = 14 sequences total), including both pose
    keypoints and custom YOLO detection adapter annotations.
    """
    dataset: List[Dict[str, Any]] = []

    def add_seq(name: str, scenario: str, is_fall: bool, frames: List[Dict[str, Any]], impact_frame: Optional[int] = None):
        dataset.append({
            'id': name,
            'scenario': scenario,
            'label': 1 if is_fall else 0,
            'impact_frame': impact_frame,
            'frames': frames,
        })

    # 1. Standing (2 variants)
    for idx, (cx, scale) in enumerate([(320.0, 1.0), (260.0, 0.88)]):
        frames = []
        for f in range(30):
            sway = 4.0 * math.sin(f * 0.35)
            kps, bbox = _make_keypoints_from_pose(
                cx + sway,
                head_y=115.0,
                shoulder_y=160.0,
                hip_y=265.0 * scale + (1 - scale) * 140,
                knee_y=350.0 * scale + (1 - scale) * 140,
                ankle_y=430.0 * scale + (1 - scale) * 140,
            )
            frames.append({
                'timestamp': f / FPS,
                'head_bbox': _head_bbox_from_kps(kps),
                'persons': [{'bbox': bbox, 'conf': 0.92, 'keypoints': kps}],
                'custom_detections': [{'cls': 'Walking', 'conf': 0.88, 'bbox': bbox}],
            })
        add_seq(f'standing_{idx + 1}', 'standing', False, frames)

    # 2. Walking (2 variants)
    for idx, direction in enumerate([1.0, -1.0]):
        frames = []
        for f in range(30):
            cx = 320.0 + direction * ((f - 15) * 9.0)
            bob = 5.0 * abs(math.sin(f * 0.6))
            stride = 16.0 * math.sin(f * 0.6)
            kps, bbox = _make_keypoints_from_pose(
                cx,
                head_y=118.0 + bob,
                shoulder_y=162.0 + bob,
                hip_y=268.0 + bob,
                knee_y=352.0,
                ankle_y=432.0,
                knee_dx=stride * 0.5,
                ankle_dx=stride,
            )
            frames.append({
                'timestamp': f / FPS,
                'head_bbox': _head_bbox_from_kps(kps),
                'persons': [{'bbox': bbox, 'conf': 0.91, 'keypoints': kps}],
                'custom_detections': [{'cls': 'Walking', 'conf': 0.91, 'bbox': bbox}],
            })
        add_seq(f'walking_{idx + 1}', 'walking', False, frames)

    # 3. Sitting (classic FP trap)
    for idx, (head_target_y, hip_y) in enumerate([(225.0, 335.0), (245.0, 355.0)]):
        frames = []
        for f in range(35):
            t = min(1.0, max(0.0, (f - 6) / 14.0))
            hy = _lerp(120.0, head_target_y, t)
            sy = _lerp(165.0, head_target_y + 42.0, t)
            py = _lerp(268.0, hip_y, t)
            ky = _lerp(352.0, hip_y + 18.0, t)
            ay = _lerp(432.0, 428.0, t)
            kps, bbox = _make_keypoints_from_pose(
                320.0,
                head_y=hy,
                shoulder_y=sy,
                hip_y=py,
                knee_y=ky,
                ankle_y=ay,
                knee_dx=35.0 * t,
                ankle_dx=32.0 * t,
                shoulder_w=52.0,
                hip_w=46.0,
            )
            bbox[0] = max(0.0, bbox[0] - 18.0 * t)
            bbox[2] = min(FRAME_W, bbox[2] + 18.0 * t)
            c_cls = 'Sitting' if t >= 0.4 else 'Walking'
            frames.append({
                'timestamp': f / FPS,
                'head_bbox': _head_bbox_from_kps(kps),
                'persons': [{'bbox': bbox, 'conf': 0.90, 'keypoints': kps}],
                'custom_detections': [{'cls': c_cls, 'conf': 0.87, 'bbox': bbox}],
            })
        add_seq(f'sitting_{idx + 1}', 'sitting', False, frames)

    # 4. Bending (temporal trap: brief 2-frame spike at peak bend)
    for idx, peak_angle_dx in enumerate([48.0, 56.0]):
        frames = []
        for f in range(35):
            if 10 <= f <= 20:
                t = math.sin(math.pi * (f - 10) / 10.0)
            else:
                t = 0.0
            kps, bbox = _make_keypoints_from_pose(
                320.0,
                head_y=_lerp(118.0, 218.0, t),
                shoulder_y=_lerp(162.0, 226.0, t),
                hip_y=_lerp(268.0, 276.0, t),
                knee_y=354.0,
                ankle_y=432.0,
                shoulder_dx=peak_angle_dx * t,
                hip_dx=-10.0 * t,
            )
            # Simulate sub-threshold (<0.35) transient noise at peak bend
            c_cls = 'Fall Detected' if f in (14, 15) else 'Walking'
            c_conf = 0.28 if f in (14, 15) else 0.82
            frames.append({
                'timestamp': f / FPS,
                'head_bbox': _head_bbox_from_kps(kps),
                'persons': [{'bbox': bbox, 'conf': 0.89, 'keypoints': kps}],
                'custom_detections': [{'cls': c_cls, 'conf': c_conf, 'bbox': bbox}],
            })
        add_seq(f'bending_{idx + 1}', 'bending', False, frames)

    # 5. Fall Side (including 1 lower-body occluded variant)
    for idx, lower_conf in enumerate([0.88, 0.15]):
        frames = []
        for f in range(35):
            t = min(1.0, max(0.0, (f - 7) / 7.0))
            kps, bbox = _make_keypoints_from_pose(
                320.0,
                head_y=_lerp(118.0, 392.0, t),
                shoulder_y=_lerp(162.0, 394.0, t),
                hip_y=_lerp(268.0, 402.0, t),
                knee_y=_lerp(352.0, 412.0, t),
                ankle_y=_lerp(432.0, 420.0, t),
                shoulder_dx=_lerp(0.0, -95.0, t),
                hip_dx=_lerp(0.0, -15.0, t),
                knee_dx=_lerp(0.0, 55.0, t),
                ankle_dx=_lerp(0.0, 120.0, t),
                lower_conf=lower_conf,
            )
            if lower_conf < 0.30 and t > 0.7:
                bbox = [180.0, 360.0, 345.0, 435.0]
            c_cls = 'Fall Detected' if t >= 0.7 else 'Walking'
            frames.append({
                'timestamp': f / FPS,
                'head_bbox': _head_bbox_from_kps(kps),
                'persons': [{'bbox': bbox, 'conf': 0.88, 'keypoints': kps}],
                'custom_detections': [{'cls': c_cls, 'conf': 0.89, 'bbox': bbox}],
            })
        add_seq(f'fall_side_{idx + 1}', 'fall_side', True, frames, impact_frame=14)

    # 6. Fall Forward (foreshortened fall toward camera)
    for idx, final_wh in enumerate([0.92, 1.04]):
        frames = []
        for f in range(35):
            t = min(1.0, max(0.0, (f - 7) / 7.0))
            hy = _lerp(118.0, 378.0, t)
            sy = _lerp(162.0, 374.0, t)
            py = _lerp(268.0, 392.0, t)
            ky = _lerp(352.0, 412.0, t)
            ay = _lerp(432.0, 428.0, t)
            kps, bbox = _make_keypoints_from_pose(
                320.0,
                head_y=hy,
                shoulder_y=sy,
                hip_y=py,
                knee_y=ky,
                ankle_y=ay,
                shoulder_dx=8.0 * t,
                hip_dx=0.0,
                shoulder_w=54.0,
            )
            if t > 0.65:
                bh = 98.0
                bw = bh * final_wh
                bbox = [320.0 - bw * 0.5, 345.0, 320.0 + bw * 0.5, 345.0 + bh]
            c_cls = 'Fall Detected' if t >= 0.7 else 'Walking'
            frames.append({
                'timestamp': f / FPS,
                'head_bbox': _head_bbox_from_kps(kps),
                'persons': [{'bbox': bbox, 'conf': 0.87, 'keypoints': kps}],
                'custom_detections': [{'cls': c_cls, 'conf': 0.86, 'bbox': bbox}],
            })
        add_seq(f'fall_forward_{idx + 1}', 'fall_forward', True, frames, impact_frame=14)

    # 7. Fall Collapse
    for idx, offset_x in enumerate([0.0, 28.0]):
        frames = []
        for f in range(35):
            t = min(1.0, max(0.0, (f - 8) / 6.0))
            kps, bbox = _make_keypoints_from_pose(
                320.0 + offset_x,
                head_y=_lerp(116.0, 372.0, t),
                shoulder_y=_lerp(160.0, 382.0, t),
                hip_y=_lerp(268.0, 405.0, t),
                knee_y=_lerp(352.0, 418.0, t),
                ankle_y=_lerp(432.0, 428.0, t),
                shoulder_dx=_lerp(0.0, -45.0, t),
                hip_dx=10.0 * t,
                knee_dx=35.0 * t,
                ankle_dx=55.0 * t,
            )
            c_cls = 'Fall Detected' if t >= 0.7 else 'Walking'
            frames.append({
                'timestamp': f / FPS,
                'head_bbox': _head_bbox_from_kps(kps),
                'persons': [{'bbox': bbox, 'conf': 0.88, 'keypoints': kps}],
                'custom_detections': [{'cls': c_cls, 'conf': 0.88, 'bbox': bbox}],
            })
        add_seq(f'fall_collapse_{idx + 1}', 'fall_collapse', True, frames, impact_frame=14)

    # 8. N7 Pre-Fall Onset (early collapse BEFORE ground impact at frame 16; custom YOLO still reports 'Walking' mid-drop)
    for idx, shoulder_target_dx in enumerate([-75.0, -15.0]):
        frames = []
        impact_f = 16
        for f in range(28):
            # Upright 0..6, mid-collapse descent 7..15, ground impact 16..27
            t = min(1.0, max(0.0, (f - 6) / float(impact_f - 6)))
            kps, bbox = _make_keypoints_from_pose(
                320.0,
                head_y=_lerp(116.0, 388.0, t),
                shoulder_y=_lerp(160.0, 392.0, t),
                hip_y=_lerp(268.0, 405.0, t),
                knee_y=_lerp(352.0, 416.0, t),
                ankle_y=_lerp(432.0, 426.0, t),
                shoulder_dx=_lerp(0.0, shoulder_target_dx, t),
                hip_dx=_lerp(0.0, 12.0, t),
                knee_dx=_lerp(0.0, 40.0, t),
                ankle_dx=_lerp(0.0, 80.0, t),
            )
            c_cls = 'Fall Detected' if f >= impact_f else 'Walking'
            frames.append({
                'timestamp': f / FPS,
                'head_bbox': _head_bbox_from_kps(kps),
                'persons': [{'bbox': bbox, 'conf': 0.90, 'keypoints': kps}],
                'custom_detections': [{'cls': c_cls, 'conf': 0.87, 'bbox': bbox}],
            })
        add_seq(f'pre_fall_onset_{idx + 1}', 'pre_fall_onset', True, frames, impact_frame=impact_f)

    return dataset


def eval_baseline_head_heuristic(seq: Sequence[Dict[str, Any]]) -> Tuple[bool, List[float], int]:
    """Baseline A: head bbox y position + vertical drop heuristic."""
    latencies: List[float] = []
    streak = 0
    prev_hy: Optional[float] = None
    prev_ts: Optional[float] = None
    detected = False
    first_frame = -1

    for idx, item in enumerate(seq):
        t0 = time.perf_counter()
        hb = item.get('head_bbox')
        ts = float(item.get('timestamp', 0.0))
        is_risk = False
        if hb and len(hb) == 4:
            hy_norm = ((hb[1] + hb[3]) * 0.5) / FRAME_H
            vel = 0.0
            if prev_hy is not None and prev_ts is not None and ts > prev_ts:
                vel = (hy_norm - prev_hy) / (ts - prev_ts)
            prev_hy = hy_norm
            prev_ts = ts
            if hy_norm >= 0.48 or vel >= 0.40:
                is_risk = True
        if is_risk:
            streak += 1
            if streak >= 3 and not detected:
                detected = True
                first_frame = idx
        else:
            streak = 0
        latencies.append((time.perf_counter() - t0) * 1000.0)
    return detected, latencies, first_frame


def eval_baseline_pose_bbox_only(seq: Sequence[Dict[str, Any]]) -> Tuple[bool, List[float], int]:
    """Baseline B: single-frame pose person bbox aspect ratio w/h >= 1.15 only."""
    latencies: List[float] = []
    detected = False
    first_frame = -1
    for idx, item in enumerate(seq):
        t0 = time.perf_counter()
        persons = item.get('persons') or []
        for p in persons:
            bb = p.get('bbox')
            if bb and len(bb) == 4:
                bw = max(1.0, bb[2] - bb[0])
                bh = max(1.0, bb[3] - bb[1])
                if (bw / bh) >= 1.15:
                    if not detected:
                        first_frame = idx
                    detected = True
                    break
        latencies.append((time.perf_counter() - t0) * 1000.0)
    return detected, latencies, first_frame


def eval_integrated_fallguard(seq: Sequence[Dict[str, Any]]) -> Tuple[bool, List[float], int]:
    """Integrated C: FallDetector pose biomechanical + predictive onset + immediate trigger."""
    det = FallDetector(conf=0.35, risk_streak_threshold=1, load_model=False)
    latencies: List[float] = []
    detected = False
    first_frame = -1
    for idx, item in enumerate(seq):
        t0 = time.perf_counter()
        res = det.evaluate_keypoints(
            item.get('persons') or [],
            FRAME_W,
            FRAME_H,
            head_bbox=item.get('head_bbox'),
            timestamp=item.get('timestamp'),
        )
        latencies.append((time.perf_counter() - t0) * 1000.0)
        if res.is_fall_confirmed and not detected:
            detected = True
            first_frame = idx
    return detected, latencies, first_frame


def eval_user_fall_model_temporal(seq: Sequence[Dict[str, Any]]) -> Tuple[bool, List[float], int]:
    """Integrated D: Custom YOLO fall-model label adapter + predictive kinematic onset."""
    det = FallDetector(conf=0.35, risk_streak_threshold=1, load_model=False)
    latencies: List[float] = []
    detected = False
    first_frame = -1
    for idx, item in enumerate(seq):
        t0 = time.perf_counter()
        res = det.evaluate_custom_detections(
            item.get('custom_detections') or [],
            FRAME_W,
            FRAME_H,
            head_bbox=item.get('head_bbox'),
            timestamp=item.get('timestamp'),
        )
        latencies.append((time.perf_counter() - t0) * 1000.0)
        if res.is_fall_confirmed and not detected:
            detected = True
            first_frame = idx
    return detected, latencies, first_frame


def compute_metrics(y_true: List[int], y_pred: List[int], latencies_ms: List[float]) -> Dict[str, Any]:
    tp = sum(1 for yt, yp in zip(y_true, y_pred) if yt == 1 and yp == 1)
    tn = sum(1 for yt, yp in zip(y_true, y_pred) if yt == 0 and yp == 0)
    fp = sum(1 for yt, yp in zip(y_true, y_pred) if yt == 0 and yp == 1)
    fn = sum(1 for yt, yp in zip(y_true, y_pred) if yt == 1 and yp == 0)

    total = max(1, len(y_true))
    acc = (tp + tn) / total
    prec = tp / max(1, tp + fp) if (tp + fp) > 0 else 0.0
    rec = tp / max(1, tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
    fpr = fp / max(1, fp + tn) if (fp + tn) > 0 else 0.0
    fnr = fn / max(1, fn + tp) if (fn + tp) > 0 else 0.0

    sorted_lat = sorted(latencies_ms) if latencies_ms else [0.0]
    mean_ms = statistics.mean(sorted_lat)
    p95_idx = min(len(sorted_lat) - 1, int(math.ceil(0.95 * len(sorted_lat))) - 1)
    p95_ms = sorted_lat[p95_idx]
    eff_fps = 1000.0 / mean_ms if mean_ms > 0 else 0.0

    return {
        'samples': len(y_true),
        'tp': tp,
        'tn': tn,
        'fp': fp,
        'fn': fn,
        'accuracy': round(acc, 4),
        'precision': round(prec, 4),
        'recall': round(rec, 4),
        'f1': round(f1, 4),
        'fpr': round(fpr, 4),
        'fnr': round(fnr, 4),
        'mean_ms': round(mean_ms, 3),
        'p95_ms': round(p95_ms, 3),
        'fps': round(eff_fps, 1),
    }


def run_synthetic_benchmark() -> Dict[str, Any]:
    dataset = generate_synthetic_dataset()
    models = {
        'A_head_heuristic': eval_baseline_head_heuristic,
        'B_pose_bbox_only': eval_baseline_pose_bbox_only,
        'C_fallguard_pose_temporal': eval_integrated_fallguard,
        'D_user_fall_model_temporal': eval_user_fall_model_temporal,
    }

    y_true = [d['label'] for d in dataset]
    results: Dict[str, Any] = {'mode': 'synthetic', 'scenarios': len(dataset), 'models': {}}

    for name, fn in models.items():
        y_pred: List[int] = []
        all_lat: List[float] = []
        per_case: List[Dict[str, Any]] = []
        lead_frames_all: List[int] = []
        pre_fall_leads: List[int] = []
        for item in dataset:
            pred, lats, first_frame = fn(item['frames'])
            y_pred.append(1 if pred else 0)
            all_lat.extend(lats)
            impact_f = item.get('impact_frame')
            lead = (impact_f - first_frame) if (pred and impact_f is not None and first_frame >= 0) else None
            if lead is not None:
                lead_frames_all.append(lead)
                if item['scenario'] == 'pre_fall_onset':
                    pre_fall_leads.append(lead)
            per_case.append({
                'id': item['id'],
                'scenario': item['scenario'],
                'expected_fall': bool(item['label']),
                'predicted_fall': bool(pred),
                'correct': bool(pred) == bool(item['label']),
                'first_confirm_frame': first_frame,
                'impact_frame': impact_f,
                'onset_lead_frames': lead,
            })
        metrics = compute_metrics(y_true, y_pred, all_lat)
        metrics['avg_onset_lead_frames'] = round(statistics.mean(lead_frames_all), 2) if lead_frames_all else 0.0
        metrics['pre_fall_lead_frames'] = round(statistics.mean(pre_fall_leads), 2) if pre_fall_leads else 0.0
        metrics['early_onset_rate'] = round(
            sum(1 for l in pre_fall_leads if l > 0) / max(1, len([d for d in dataset if d['scenario'] == 'pre_fall_onset'])),
            4,
        )
        metrics['cases'] = per_case
        results['models'][name] = metrics

    return results


def _iter_video_frames(path: Path, max_frames: int = 120):
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        return
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 15.0
        if fps <= 1.0 or fps > 120.0:
            fps = 15.0
        idx = 0
        while idx < max_frames:
            ret, frame = cap.read()
            if not ret or frame is None:
                break
            yield frame, idx / fps
            idx += 1
    finally:
        cap.release()


def _lat_stats(lats: List[float]) -> Dict[str, float]:
    s = sorted(lats) if lats else [0.0]
    mean_ms = statistics.mean(s)
    p95_ms = s[min(len(s) - 1, int(math.ceil(0.95 * len(s))) - 1)]
    return {
        'mean_ms': round(mean_ms, 2),
        'p95_ms': round(p95_ms, 2),
        'fps': round(1000.0 / mean_ms if mean_ms > 0 else 0.0, 1),
    }


def run_real_benchmark(
    mode: str,
    head_model_arg: str,
    pose_model_arg: str,
    fall_model_arg: str,
    imgsz: int,
    conf: float,
    video_dir: Optional[str] = None,
    camera_index: int = 0,
    num_frames: int = 60,
) -> Dict[str, Any]:
    if cv2 is None or YOLO is None:
        raise RuntimeError('cv2 and ultralytics are required for --video-dir / --live-camera modes')

    head_path, head_name = resolve_pose_model_path(head_model_arg)
    head_model = YOLO(head_path, task='detect')

    pose_detector = FallDetector(
        model_path=pose_model_arg,
        fall_model_path=fall_model_arg,
        detector_mode='pose',
        imgsz=imgsz,
        conf=min(conf, 0.40),
        load_model=True,
    )
    custom_detector = FallDetector(
        model_path=pose_model_arg,
        fall_model_path=fall_model_arg,
        detector_mode='custom',
        imgsz=imgsz,
        conf=min(conf, 0.40),
        load_model=True,
    )

    if not pose_detector.pose_model_loaded and not custom_detector.custom_model_loaded:
        raise RuntimeError('Neither pose model nor custom fall model could be loaded')

    head_lat: List[float] = []
    pose_lat: List[float] = []
    custom_lat: List[float] = []

    if mode == 'live-camera':
        cap = cv2.VideoCapture(camera_index)
        if not cap.isOpened():
            raise RuntimeError(f'Cannot open camera {camera_index}')
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
        pose_postures: Dict[str, int] = {}
        custom_postures: Dict[str, int] = {}
        pose_confirmed = 0
        custom_confirmed = 0
        frames_processed = 0
        try:
            for i in range(num_frames):
                ret, frame = cap.read()
                if not ret or frame is None:
                    continue
                frames_processed += 1
                ts = i / 15.0

                t0 = time.perf_counter()
                h_res = head_model.predict(frame, imgsz=imgsz, conf=conf, verbose=False)
                head_lat.append((time.perf_counter() - t0) * 1000.0)
                head_bbox = None
                if h_res and len(h_res[0].boxes) > 0:
                    head_bbox = [float(v) for v in h_res[0].boxes.xyxy[0].tolist()]

                if pose_detector.pose_model_loaded:
                    t1 = time.perf_counter()
                    p_res = pose_detector.detect_frame(frame, head_bbox=head_bbox, timestamp=ts)
                    pose_lat.append((time.perf_counter() - t1) * 1000.0)
                    pose_postures[p_res.posture] = pose_postures.get(p_res.posture, 0) + 1
                    if p_res.is_fall_confirmed:
                        pose_confirmed += 1

                if custom_detector.custom_model_loaded:
                    t2 = time.perf_counter()
                    c_res = custom_detector.detect_frame(frame, head_bbox=head_bbox, timestamp=ts)
                    custom_lat.append((time.perf_counter() - t2) * 1000.0)
                    custom_postures[c_res.posture] = custom_postures.get(c_res.posture, 0) + 1
                    if c_res.is_fall_confirmed:
                        custom_confirmed += 1
        finally:
            cap.release()

        return {
            'mode': 'live-camera',
            'frames_processed': frames_processed,
            'head_tracking': {'model': head_name, **_lat_stats(head_lat)},
            'pose_temporal': {
                'model': pose_detector.model_name_pose if pose_detector.pose_model_loaded else 'unavailable',
                'loaded': pose_detector.pose_model_loaded,
                'posture_counts': pose_postures,
                'confirmed_fall_frames': pose_confirmed,
                **_lat_stats(pose_lat),
            },
            'user_fall_model': {
                'model': custom_detector.custom_model_name if custom_detector.custom_model_loaded else 'unavailable',
                'loaded': custom_detector.custom_model_loaded,
                'posture_counts': custom_postures,
                'confirmed_fall_frames': custom_confirmed,
                **_lat_stats(custom_lat),
            },
        }

    # video-dir mode
    vdir = Path(video_dir or '.')
    video_files = sorted(
        [p for p in vdir.rglob('*') if p.suffix.lower() in {'.mp4', '.avi', '.mov', '.mkv'}]
    )
    if not video_files:
        raise RuntimeError(f'No video files found in {vdir}')

    y_true: List[int] = []
    y_pred_a: List[int] = []
    y_pred_b: List[int] = []
    y_pred_c: List[int] = []
    y_pred_d: List[int] = []
    cases = []

    for vf in video_files:
        expected = 1 if 'fall' in vf.stem.lower() or 'fall' in vf.parent.name.lower() else 0
        pose_detector.reset()
        custom_detector.reset()
        pred_a = False
        pred_b = False
        pred_c = False
        pred_d = False
        a_streak = 0
        prev_hy = None
        prev_ts = None

        for frame, ts in _iter_video_frames(vf):
            fh = frame.shape[0]
            t0 = time.perf_counter()
            h_res = head_model.predict(frame, imgsz=imgsz, conf=conf, verbose=False)
            head_lat.append((time.perf_counter() - t0) * 1000.0)
            head_bbox = None
            if h_res and len(h_res[0].boxes) > 0:
                head_bbox = [float(v) for v in h_res[0].boxes.xyxy[0].tolist()]
                hy_norm = ((head_bbox[1] + head_bbox[3]) * 0.5) / max(fh, 1)
                vel = (hy_norm - prev_hy) / max(ts - prev_ts, 1e-3) if (prev_hy is not None and prev_ts is not None and ts > prev_ts) else 0.0
                prev_hy, prev_ts = hy_norm, ts
                if hy_norm >= 0.48 or vel >= 0.40:
                    a_streak += 1
                    if a_streak >= 3:
                        pred_a = True
                else:
                    a_streak = 0

            if pose_detector.pose_model_loaded:
                t1 = time.perf_counter()
                p_res = pose_detector.detect_frame(frame, head_bbox=head_bbox, timestamp=ts)
                pose_lat.append((time.perf_counter() - t1) * 1000.0)
                if p_res.is_fall_confirmed:
                    pred_c = True
                if p_res.person_bbox:
                    bw = max(1, p_res.person_bbox[2] - p_res.person_bbox[0])
                    bh = max(1, p_res.person_bbox[3] - p_res.person_bbox[1])
                    if (bw / bh) >= 1.15:
                        pred_b = True

            if custom_detector.custom_model_loaded:
                t2 = time.perf_counter()
                c_res = custom_detector.detect_frame(frame, head_bbox=head_bbox, timestamp=ts)
                custom_lat.append((time.perf_counter() - t2) * 1000.0)
                if c_res.is_fall_confirmed:
                    pred_d = True

        y_true.append(expected)
        y_pred_a.append(1 if pred_a else 0)
        y_pred_b.append(1 if pred_b else 0)
        y_pred_c.append(1 if pred_c else 0)
        y_pred_d.append(1 if pred_d else 0)
        cases.append({
            'file': vf.name,
            'expected_fall': bool(expected),
            'head_heuristic': pred_a,
            'pose_bbox_only': pred_b,
            'fallguard_pose_temporal': pred_c,
            'user_fall_model': pred_d,
        })

    models_out: Dict[str, Any] = {
        'head_heuristic': compute_metrics(y_true, y_pred_a, head_lat),
    }
    if pose_detector.pose_model_loaded:
        models_out['pose_bbox_only'] = compute_metrics(y_true, y_pred_b, pose_lat)
        models_out['fallguard_pose_temporal'] = compute_metrics(y_true, y_pred_c, pose_lat)
    if custom_detector.custom_model_loaded:
        models_out['user_fall_model'] = compute_metrics(y_true, y_pred_d, custom_lat)

    return {
        'mode': 'video-dir',
        'head_model': head_name,
        'pose_model': pose_detector.model_name_pose if pose_detector.pose_model_loaded else 'unavailable',
        'fall_model': custom_detector.custom_model_name if custom_detector.custom_model_loaded else 'unavailable',
        'videos': len(video_files),
        'models': models_out,
        'cases': cases,
    }


def print_markdown_report(report: Dict[str, Any]):
    mode = report.get('mode')
    print(f'\n# FallGuard R3 Fall Detection Benchmark ({mode})\n')
    if mode == 'live-camera':
        print(f"Frames processed: {report.get('frames_processed')}\n")
        print('| Pipeline | Model | Loaded | Mean (ms) | P95 (ms) | FPS | Confirmed Fall Frames |')
        print('| --- | --- | --- | ---: | ---: | ---: | ---: |')
        ht = report['head_tracking']
        print(f"| head_tracking | `{ht['model']}` | True | {ht['mean_ms']:.2f} | {ht['p95_ms']:.2f} | {ht['fps']:.1f} | - |")
        for key in ('pose_temporal', 'user_fall_model'):
            m = report[key]
            print(
                f"| {key} | `{m['model']}` | {m['loaded']} | {m['mean_ms']:.2f} | {m['p95_ms']:.2f} | {m['fps']:.1f} | {m['confirmed_fall_frames']} |"
            )
        return

    models = report.get('models', {})
    print('| Model | Accuracy | Precision | Recall | F1 | FPR | FNR | Lead (frames) | Early Onset | Mean (ms) | P95 (ms) | FPS |')
    print('| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |')
    for name, m in models.items():
        lead = m.get('pre_fall_lead_frames', m.get('avg_onset_lead_frames', 0.0))
        early = m.get('early_onset_rate', 0.0)
        print(
            f"| {name} | {m['accuracy']*100:.1f}% | {m['precision']*100:.1f}% | "
            f"{m['recall']*100:.1f}% | {m['f1']*100:.1f}% | {m['fpr']*100:.1f}% | "
            f"{m['fnr']*100:.1f}% | {lead:.1f} | {early*100:.1f}% | {m['mean_ms']:.3f} | {m['p95_ms']:.3f} | {m['fps']:.1f} |"
        )


def main():
    parser = argparse.ArgumentParser(description='FallGuard R3 Fall Detection Evaluation Benchmark')
    parser.add_argument('--synthetic', action='store_true', help='Run deterministic synthetic ablation benchmark')
    parser.add_argument('--video-dir', type=str, default=None, help='Run real NCNN inference benchmark on video dir')
    parser.add_argument('--live-camera', action='store_true', help='Run real NCNN inference latency benchmark on live camera')
    parser.add_argument('--model', default='~/gimbal/best.pt', help='Head/helmet tracking model path')
    parser.add_argument('--pose-model', default='~/gimbal/yolo11n-pose.pt', help='Pose model path')
    parser.add_argument('--fall-model', default='~/gimbal/fall_best.pt', help='Custom trained YOLO fall model path')
    parser.add_argument('--imgsz', type=int, default=320)
    parser.add_argument('--conf', type=float, default=0.45)
    parser.add_argument('--camera', type=int, default=0)
    parser.add_argument('--frames', type=int, default=60)
    parser.add_argument('--out', type=str, default=None, help='Optional JSON output path')
    args = parser.parse_args()

    if args.live_camera:
        report = run_real_benchmark(
            'live-camera',
            args.model,
            args.pose_model,
            args.fall_model,
            args.imgsz,
            args.conf,
            camera_index=args.camera,
            num_frames=args.frames,
        )
    elif args.video_dir:
        report = run_real_benchmark(
            'video-dir',
            args.model,
            args.pose_model,
            args.fall_model,
            args.imgsz,
            args.conf,
            video_dir=args.video_dir,
        )
    else:
        report = run_synthetic_benchmark()

    print_markdown_report(report)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print(f'\nSaved JSON report to {out_path}')


if __name__ == '__main__':
    main()
