#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PI_REMOTE="$ROOT_DIR/pi_remote.mjs"
FALL_MODEL_LOCAL="${FALL_MODEL_LOCAL:-/Users/marco/Downloads/results/best.pt}"
WORKER_URL="${WORKER_URL:-https://fallguard-relay.marcoattck.workers.dev}"
ROOM="${ROOM:-default}"
DETECTOR_MODE="${DETECTOR_MODE:-auto}"
SKIP_START=0

for arg in "$@"; do
  case "$arg" in
    --skip-start)
      SKIP_START=1
      ;;
    --help|-h)
      echo "Usage: $0 [--skip-start]"
      echo "Env overrides: FALL_MODEL_LOCAL, WORKER_URL, ROOM, DETECTOR_MODE"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

for f in \
  "$PI_REMOTE" \
  "$ROOT_DIR/pi/fall_guard.py" \
  "$ROOT_DIR/pi/fall_detector.py" \
  "$ROOT_DIR/pi/benchmark_fall.py" \
  "$ROOT_DIR/pi/start_fallguard.sh" \
  "$ROOT_DIR/pi/local_relay.py" \
  "$ROOT_DIR/pi/launch_local_fallguard.sh" \
  "$FALL_MODEL_LOCAL"
do
  if [ ! -f "$f" ]; then
    echo "Missing required file: $f" >&2
    exit 1
  fi
done

echo "[1/5] Stopping any running fall_guard.py or yolotracker.py on Pi..."
node "$PI_REMOTE" --timeout 60 "pkill -f 'fall_guard\.py|yolotracker\.py' || true; sleep 2; pkill -9 -f 'fall_guard\.py|yolotracker\.py' 2>/dev/null || true; sleep 1; fuser -v /dev/video0 /dev/ttyUSB0 2>&1 || true; ps aux | grep -E 'fall_guard|yolotracker' | grep -v grep || echo 'PI_CLEAN_STOP'"

echo "[2/5] Uploading Pi Python modules & startup script..."
node "$PI_REMOTE" --timeout 120 --upload "$ROOT_DIR/pi/fall_guard.py" "/home/group4/gimbal/fall_guard.py"
node "$PI_REMOTE" --timeout 120 --upload "$ROOT_DIR/pi/fall_detector.py" "/home/group4/gimbal/fall_detector.py"
node "$PI_REMOTE" --timeout 120 --upload "$ROOT_DIR/pi/benchmark_fall.py" "/home/group4/gimbal/benchmark_fall.py"
node "$PI_REMOTE" --timeout 120 --upload "$ROOT_DIR/pi/start_fallguard.sh" "/home/group4/gimbal/start_fallguard.sh"
node "$PI_REMOTE" --timeout 120 --upload "$ROOT_DIR/pi/local_relay.py" "/home/group4/gimbal/local_relay.py"
node "$PI_REMOTE" --timeout 120 --upload "$ROOT_DIR/pi/launch_local_fallguard.sh" "/home/group4/gimbal/launch_local_fallguard.sh"
node "$PI_REMOTE" --timeout 30 "chmod +x /home/group4/gimbal/start_fallguard.sh /home/group4/gimbal/launch_local_fallguard.sh"

echo "[3/5] Uploading user-trained fall model to /home/group4/gimbal/fall_best.pt (preserving best.pt & best_ncnn_model)..."
node "$PI_REMOTE" --timeout 1800 --upload "$FALL_MODEL_LOCAL" "/home/group4/gimbal/fall_best.pt"

echo "[4/5] Exporting NCNN models (imgsz=320) on Pi if needed..."
EXPORT_CMD='cd /home/group4/gimbal && if [ ! -f /home/group4/gimbal/fall_best_ncnn_model/model.ncnn.bin ] || [ /home/group4/gimbal/fall_best.pt -nt /home/group4/gimbal/fall_best_ncnn_model ]; then /home/group4/gimbal/.venv/bin/python -c "from ultralytics import YOLO; YOLO(\"/home/group4/gimbal/fall_best.pt\").export(format=\"ncnn\", imgsz=320)"; fi && if [ ! -f /home/group4/gimbal/yolo11n-pose_ncnn_model/model.ncnn.bin ]; then /home/group4/gimbal/.venv/bin/python -c "from ultralytics import YOLO; YOLO(\"yolo11n-pose.pt\").export(format=\"ncnn\", imgsz=320)"; fi && ls -ld /home/group4/gimbal/best_ncnn_model /home/group4/gimbal/fall_best_ncnn_model /home/group4/gimbal/yolo11n-pose_ncnn_model'
node "$PI_REMOTE" --timeout 300 "$EXPORT_CMD"

if [ "$SKIP_START" -eq 1 ]; then
  echo "[5/5] --skip-start specified; leaving fall_guard.py stopped."
  exit 0
fi

echo "[5/5] Starting fall_guard.py via /home/group4/gimbal/start_fallguard.sh..."
node "$PI_REMOTE" --timeout 90 "WORKER_URL='${WORKER_URL}' ROOM='${ROOM}' DETECTOR_MODE='${DETECTOR_MODE}' bash /home/group4/gimbal/start_fallguard.sh"

echo "Deploy complete."
