#!/usr/bin/env python3
"""Gate 2 Challenger regression tests for Pi concurrency & command input validation."""

import sys
import threading
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PI_DIR = ROOT / 'pi'
if str(PI_DIR) not in sys.path:
    sys.path.insert(0, str(PI_DIR))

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

import fall_detector  # noqa: E402
import fall_guard  # noqa: E402


def _make_app():
    class Args:
        worker_url = 'https://fallguard-relay.marcoattck.workers.dev'
        room = 'test-challenger'
        model = 'best.pt'
        fall_model = 'fall_best.pt'
        pose_model = 'yolo11n-pose.pt'
        detector_mode = 'auto'
        camera = 0
        serial = '/dev/ttyUSB0'
        baud = 115200
        conf = 0.45
        grace = 8.0
        imgsz = 320
        pan_dir = -1
        tilt_dir = -1
        deadzone = 0.10
        zone = '客廳'

    app = fall_guard.FallGuardApp(Args(), load_models=False)
    app.relay.post_json = lambda *a, **kw: {'ok': True}
    return app


class TestChallengerRegressions(unittest.TestCase):
    def test_fall_detector_concurrent_evaluate_and_reset_no_deque_mutation_error(self):
        """Regression: FallDetector._history iteration must not raise RuntimeError on concurrent reset()."""
        det = fall_detector.FallDetector(load_model=False)
        kps = [[310, 120, 0.9]] * 17
        kps[5] = [290, 180, 0.9]
        kps[6] = [330, 180, 0.9]
        kps[11] = [295, 290, 0.9]
        kps[12] = [325, 290, 0.9]
        person = [{'bbox': [260, 80, 380, 400], 'conf': 0.9, 'keypoints': kps}]
        for i in range(24):
            det.evaluate_keypoints(person, 640, 480, timestamp=float(i) * 0.1)

        errors = []
        stop = threading.Event()

        def eval_loop():
            try:
                i = 25
                while not stop.is_set():
                    det.evaluate_keypoints(person, 640, 480, timestamp=float(i) * 0.05)
                    i += 1
            except Exception as exc:
                errors.append(exc)
                stop.set()

        def reset_loop():
            try:
                while not stop.is_set():
                    det.reset()
            except Exception as exc:
                errors.append(exc)
                stop.set()

        t1 = threading.Thread(target=eval_loop)
        t2 = threading.Thread(target=reset_loop)
        t1.start()
        t2.start()
        t1.join(timeout=0.5)
        stop.set()
        t2.join(timeout=1.0)
        self.assertEqual(errors, [], f'Concurrent evaluate_keypoints/reset raised: {errors}')

    def test_toggle_tracking_false_not_clobbered_by_inflight_process_detections(self):
        """Regression: handle_command(toggle_tracking=False) mid-frame must not be clobbered by process_detections."""
        app = _make_app()
        orig_update = app.person_tracker.update

        def interleaved_update(*args, **kwargs):
            res = orig_update(*args, **kwargs)
            app.handle_command({'id': 'stop-track', 'type': 'toggle_tracking', 'enabled': False})
            return res

        app.person_tracker.update = interleaved_update
        head_dets = [{
            'cls': 'head',
            'conf': 0.9,
            'bbox': [290, 90, 350, 150],
            'center': (320.0, 120.0),
            'area': 3600,
        }]
        app.process_detections(head_dets, [], 640, 480, timestamp=1.0)
        self.assertFalse(app.tracking_enabled)
        self.assertFalse(app.target_locked)
        self.assertIsNone(app.locked_target_id)

    def test_handle_command_rejects_malformed_numeric_fields_gracefully(self):
        """Regression: malformed dpan/dtilt or seconds must return ok=False without crashing handle_command."""
        app = _make_app()
        app.gimbal.ok = True
        app.gimbal.packet_handler = types.SimpleNamespace(WritePosEx=lambda *a: (0, 0))
        bad_cmds = [
            {'id': 'bad-nudge-none', 'type': 'nudge_gimbal', 'dpan': None, 'dtilt': 'bad'},
            {'id': 'bad-grace-str', 'type': 'set_grace', 'seconds': 'not-a-number'},
            {'id': 'bad-grace-none', 'type': 'set_grace', 'seconds': None},
        ]
        for cmd in bad_cmds:
            ok = app.handle_command(cmd)
            self.assertFalse(ok)
            self.assertIsNotNone(app.last_cmd_ack)
            self.assertEqual(app.last_cmd_ack['id'], cmd['id'])
            self.assertFalse(app.last_cmd_ack['ok'])


if __name__ == '__main__':
    unittest.main()
