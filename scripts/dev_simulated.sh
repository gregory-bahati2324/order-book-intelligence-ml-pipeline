#!/usr/bin/env bash
# Run the whole stack against the SIMULATED exchange (synthetic data; clearly labelled in the UI).
# Needs: backend venv (pip install -r backend/requirements.txt) and `npm install` in frontend/.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PYTHON:-$ROOT/.venv/bin/python}"
DATA="${OBIS_DATA_DIR:-$ROOT/backend/data-sim}"
mkdir -p "$DATA"
trap 'kill 0' EXIT
cd "$ROOT/backend"
"$PY" -m tools.fake_exchange --port 9001 &
sleep 1.5
OBIS_DATA_DIR="$DATA" OBIS_DATA_SOURCE=simulated \
OBIS_REST_BASE_URL=http://127.0.0.1:9001 OBIS_WS_BASE_URL=ws://127.0.0.1:9001 \
OBIS_STORAGE_MIN_FREE_BYTES=0 "$PY" -m app &
cd "$ROOT/frontend"
echo "Open http://127.0.0.1:5173  (simulated feed)"
npx vite --host 127.0.0.1 --port 5173
