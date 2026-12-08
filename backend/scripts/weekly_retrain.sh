#!/usr/bin/env bash
# Weekly ETA model retraining (Linux server).
# Installed into cron automatically by scripts/update_server.sh:
#   30 20 * * 6  <backend>/scripts/weekly_retrain.sh
# (Saturday 20:30 UTC = Sunday 02:00 IST, when no buses are running)
set -euo pipefail
cd "$(dirname "$0")/.."
PY=""
if [ -f scripts/.python_path ]; then PY="$(cat scripts/.python_path)"; fi
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
  if [ -x venv/bin/python ]; then PY=venv/bin/python; else PY=python3; fi
fi
mkdir -p logs
{
  echo "===== $(date -u +%Y-%m-%dT%H:%M:%SZ) weekly retrain ====="
  nice -n 10 "$PY" manage.py retrain_eta_model
} >> logs/retrain.log 2>&1
