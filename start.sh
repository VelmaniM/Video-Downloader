#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

if [ ! -d ".venv" ]; then
  echo "Error: Python virtual environment (.venv) not found in $DIR"
  exit 1
fi

PORT="${PORT:-8765}"
HOST="127.0.0.1"

echo "Starting OmniDL on http://${HOST}:${PORT} ..."
echo "Downloads folder: ${DIR}/downloads"
echo "Press Ctrl+C to stop."

# Open browser after a short delay when running interactively
if [ -t 1 ] && command -v open >/dev/null 2>&1; then
  (sleep 1.2 && open "http://${HOST}:${PORT}") &
fi

exec ".venv/bin/python" -m uvicorn app.main:app --host "$HOST" --port "$PORT" --log-level info
