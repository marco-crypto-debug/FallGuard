#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKER_URL="${WORKER_URL:-https://fallguard-relay.marcoattck.workers.dev}"
WEB_URL="${WEB_URL:-https://hku-fallguard.pages.dev}"
ROOM="${ROOM:-default}"
DETECTOR_MODE="${DETECTOR_MODE:-auto}"

SKIP_DEPLOY=0
NO_OPEN=0

for arg in "$@"; do
  case "$arg" in
    --skip-deploy)
      SKIP_DEPLOY=1
      ;;
    --no-open)
      NO_OPEN=1
      ;;
    --help|-h)
      echo "Usage: $0 [--skip-deploy] [--no-open]"
      echo "Env overrides: WORKER_URL, WEB_URL, ROOM, DETECTOR_MODE"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

if [ "$SKIP_DEPLOY" -eq 0 ]; then
  echo "[1/4] Deploying Cloudflare Worker (fallguard-relay)..."
  npx --prefix "$ROOT_DIR/worker" wrangler deploy --config "$ROOT_DIR/worker/wrangler.toml"

  echo "[2/4] Deploying Cloudflare Pages Web Console (hku-fallguard.pages.dev)..."
  npx wrangler pages deploy "$ROOT_DIR/web" --project-name hku-fallguard --commit-dirty=true
else
  echo "[1/4] Skipping Cloudflare Worker deploy (--skip-deploy)"
  echo "[2/4] Skipping Cloudflare Web Console deploy (--skip-deploy)"
fi

echo "[3/4] Starting FallGuard agent on Raspberry Pi (HKUAI)..."
node "$ROOT_DIR/pi_remote.mjs" --timeout 90 "WORKER_URL='${WORKER_URL}' ROOM='${ROOM}' DETECTOR_MODE='${DETECTOR_MODE}' bash /home/group4/gimbal/start_fallguard.sh"

echo "[4/4] Verifying Relay health & Pi online telemetry..."
HEALTH_JSON="$(curl -fsS "${WORKER_URL}/api/health")"
echo "Relay Health: ${HEALTH_JSON}"

PI_ONLINE="false"
STATE_JSON=""
for attempt in 1 2 3 4 5 6 7 8 9 10; do
  STATE_JSON="$(curl -fsS "${WORKER_URL}/api/state?room=${ROOM}" || true)"
  if echo "$STATE_JSON" | grep -q '"pi_online":true'; then
    PI_ONLINE="true"
    break
  fi
  sleep 2
done

echo "=== Telemetry Summary ==="
python3 - "$STATE_JSON" <<'PYEOF'
import json, sys
raw = sys.argv[1]
if not raw:
    print("No state payload received.")
    sys.exit(1)
data = json.loads(raw)
t = data.get("telemetry", {})
summary = {
    "pi_online": data.get("pi_online"),
    "status": t.get("status"),
    "camera_ok": t.get("camera_ok"),
    "servo_ok": t.get("servo_ok"),
    "fps": t.get("fps"),
    "tracking_enabled": t.get("tracking_enabled"),
    "fall_detection_enabled": t.get("fall_detection_enabled"),
    "target_locked": t.get("target_locked"),
    "posture": t.get("posture"),
    "fall_detector_model": t.get("fall_detector_model"),
    "pan": t.get("pan"),
    "tilt": t.get("tilt"),
}
print(json.dumps(summary, ensure_ascii=False, indent=2))
PYEOF

echo ""
echo "Live Web Console: ${WEB_URL}/?room=${ROOM}"
echo "Live Relay API:   ${WORKER_URL}/api/state?room=${ROOM}"

if [ "$PI_ONLINE" != "true" ]; then
  echo "WARNING: pi_online is not true yet; check /home/group4/gimbal/fall_guard.log on Pi." >&2
  exit 1
fi

if [ "$NO_OPEN" -eq 0 ] && [ "$(uname -s)" = "Darwin" ] && command -v open >/dev/null 2>&1; then
  open "${WEB_URL}/?room=${ROOM}"
fi
