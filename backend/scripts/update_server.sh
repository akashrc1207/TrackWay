#!/usr/bin/env bash
# Run ON THE SERVER (as root / with sudo) after new backend code has been
# copied in. deploy_to_server.bat does both. Safe to run again.
#   sudo bash scripts/update_server.sh
set -euo pipefail
cd "$(dirname "$0")/.."
BACKEND="$(pwd)"
SERVICE="${TRACKWAY_SERVICE:-trackway.service}"
OWNER="$(stat -c %U "$BACKEND")"
if [ "$(id -u)" -ne 0 ]; then echo "Please run with sudo"; exit 1; fi
as_owner() { sudo -u "$OWNER" -H "$@"; }

echo "== TrackWay backend update in $BACKEND"

# 1. Find the Python the web service uses (from the systemd unit), else venv.
PY=""
GUNI="$(systemctl show -p ExecStart "$SERVICE" 2>/dev/null | grep -o '/[^ ;]*gunicorn' | head -1 || true)"
if [ -n "$GUNI" ] && [ -x "$(dirname "$GUNI")/python" ]; then PY="$(dirname "$GUNI")/python"; fi
if [ -z "$PY" ] && [ -x venv/bin/python ]; then PY="$BACKEND/venv/bin/python"; fi
if [ -z "$PY" ]; then PY="$(command -v python3)"; fi
echo "$PY" > scripts/.python_path
chown "$OWNER": scripts/.python_path
echo "== Using Python: $PY"

# 2. Dependencies (only installs what is missing; never downgrades Django)
as_owner "$PY" -m pip install -q -r requirements.txt || echo "!! pip install reported a problem (continuing; check above)"

# 3. Database + static files
as_owner "$PY" manage.py migrate --noinput
as_owner "$PY" manage.py collectstatic --noinput >/dev/null
as_owner "$PY" manage.py check

# 3b. Shared live-tracking cache used by ALL gunicorn workers (settings.CACHES).
#     Emptied on every deploy; it only holds short-lived tracking state.
CACHE_DIR="${TRACKWAY_CACHE_DIR:-$BACKEND/.trackway_cache}"
RUN_AS="$(systemctl show -p User --value "$SERVICE" 2>/dev/null || true)"
[ -z "$RUN_AS" ] && RUN_AS="$OWNER"
rm -rf "$CACHE_DIR"
mkdir -p "$CACHE_DIR"
chown "$RUN_AS": "$CACHE_DIR"
chmod 770 "$CACHE_DIR"
echo "== Shared cache: $CACHE_DIR (owner $RUN_AS)"

# 4. Check the TensorFlow retraining path (changes nothing)
if ! as_owner "$PY" manage.py eta_model selftest; then
  echo "!! WARNING: TensorFlow selftest failed. The app still runs (it falls back"
  echo "!! to the original model), but weekly retraining will not work until fixed."
fi

# 5. Weekly retraining job in cron (idempotent)
chmod +x scripts/weekly_retrain.sh
( crontab -u "$OWNER" -l 2>/dev/null | grep -v 'weekly_retrain.sh' || true
  echo "30 20 * * 6 $BACKEND/scripts/weekly_retrain.sh" ) | crontab -u "$OWNER" -
echo "== Cron for $OWNER: $(crontab -u "$OWNER" -l | grep weekly_retrain.sh)"

# 6. Restart the web service and smoke-test it
systemctl restart "$SERVICE"
sleep 4
systemctl is-active --quiet "$SERVICE" && echo "== $SERVICE is running" || {
  echo "!! $SERVICE failed to start:"; journalctl -u "$SERVICE" -n 40 --no-pager; exit 1; }
for url in http://127.0.0.1/api/routes/ http://127.0.0.1:8000/api/routes/; do
  if curl -fsS -m 10 "$url" >/dev/null 2>&1; then echo "== API responds at $url"; break; fi
done
as_owner "$PY" manage.py eta_model status || true
WORKERS="$(systemctl show -p ExecStart "$SERVICE" 2>/dev/null | grep -oE '(--workers[= ]|-w ?)[0-9]+' | grep -oE '[0-9]+$' || true)"
echo "== gunicorn workers: ${WORKERS:-default (1, or set in a gunicorn config file)}"
echo "== Update finished"
