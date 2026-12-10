#!/usr/bin/env bash
set -euo pipefail

GIMBAL_DIR="/home/group4/gimbal"
PYTHON_BIN="${GIMBAL_DIR}/.venv/bin/python"
LOG_FILE="${GIMBAL_DIR}/fall_guard.log"
WORKER_URL="${WORKER_URL:-https://fallguard-relay.marcoattck.workers.dev}"
ROOM="${ROOM:-default}"
DETECTOR_MODE="${DETECTOR_MODE:-auto}"

if [ ! -x "$PYTHON_BIN" ]; then
  echo "Python venv not found: $PYTHON_BIN" >&2
  exit 1
fi

echo "[start_fallguard] Stopping existing fall_guard.py / yolotracker.py..."
pkill -f 'fall_guard\.py|yolotracker\.py' 2>/dev/null || true
for _ in 1 2 3 4 5; do
  if ! pgrep -f 'fall_guard\.py|yolotracker\.py' >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
if pgrep -f 'fall_guard\.py|yolotracker\.py' >/dev/null 2>&1; then
  pkill -9 -f 'fall_guard\.py|yolotracker\.py' 2>/dev/null || true
  sleep 1
fi

rm -f "${GIMBAL_DIR}"/*.part.* 2>/dev/null || true
cd "$GIMBAL_DIR"

echo "[start_fallguard] Launching fall_guard.py (room=${ROOM}, mode=${DETECTOR_MODE})..."
nohup "$PYTHON_BIN" -u "${GIMBAL_DIR}/fall_guard.py" \
  --model "${GIMBAL_DIR}/best_ncnn_model" \
  --fall-model "${GIMBAL_DIR}/fall_best_ncnn_model" \
  --pose-model "${GIMBAL_DIR}/yolo11n-pose_ncnn_model" \
  --baud 115200 \
  --pan-dir -1 \
  --tilt-dir -1 \
  --detector-mode "$DETECTOR_MODE" \
  --worker-url "$WORKER_URL" \
  --room "$ROOM" \
  > "$LOG_FILE" 2>&1 < /dev/null &

PID=$!
sleep 5

if ! kill -0 "$PID" 2>/dev/null; then
  echo "[start_fallguard] ERROR: fall_guard.py exited early! Log:" >&2
  tail -n 20 "$LOG_FILE" >&2 || true
  exit 1
fi

echo "FALLGUARD_PID=${PID}"
echo "=== DEVICES ==="
fuser -v /dev/video0 /dev/ttyUSB0 2>&1 || true
echo "=== LOG TAIL ==="
tail -n 12 "$LOG_FILE" || true
