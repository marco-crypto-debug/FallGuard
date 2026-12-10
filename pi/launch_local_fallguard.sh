#!/usr/bin/env bash
set -euo pipefail

GIMBAL_DIR="/home/group4/gimbal"
PYTHON_BIN="${GIMBAL_DIR}/.venv/bin/python"
LOCAL_URL="http://127.0.0.1:8787"

cleanup() {
  pkill -f 'fall_guard\.py' 2>/dev/null || true
  pkill -f 'local_relay\.py' 2>/dev/null || true
}
trap cleanup EXIT INT TERM

cleanup
sleep 1

cd "$GIMBAL_DIR"
"$PYTHON_BIN" -u "${GIMBAL_DIR}/local_relay.py" > "${GIMBAL_DIR}/local_relay.log" 2>&1 &

for _ in $(seq 1 30); do
  if curl -fsS "${LOCAL_URL}/api/health" >/dev/null 2>&1; then
    break
  fi
  sleep 0.3
done

"$PYTHON_BIN" -u "${GIMBAL_DIR}/fall_guard.py" \
  --model "${GIMBAL_DIR}/best_ncnn_model" \
  --pose-model "${GIMBAL_DIR}/yolo11n-pose_ncnn_model" \
  --fall-model "${GIMBAL_DIR}/fall_best_ncnn_model" \
  --detector-mode auto \
  --worker-url "$LOCAL_URL" \
  --room default \
  > "${GIMBAL_DIR}/fall_guard.log" 2>&1 &

sleep 2

BROWSER="$(command -v chromium-browser || command -v chromium || true)"
if [ -n "$BROWSER" ]; then
  "$BROWSER" --app="${LOCAL_URL}" --user-data-dir=/tmp/fallguard_local_profile --window-size=1280,820 --autoplay-policy=no-user-gesture-required
else
  xdg-open "${LOCAL_URL}"
  wait
fi
