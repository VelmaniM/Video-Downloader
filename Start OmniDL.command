#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if curl -sf "http://127.0.0.1:8765/api/health" >/dev/null 2>&1; then
  echo "OmniDL is already running — opening browser..."
  open "http://127.0.0.1:8765"
  exit 0
fi

exec "$APP_DIR/start.sh"
