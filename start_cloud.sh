#!/bin/sh
set -e

# Forward optional residential proxy to the POT server if configured
if [ -n "${YTDLP_PROXY:-}" ]; then
  export HTTP_PROXY="${YTDLP_PROXY}"
  export HTTPS_PROXY="${YTDLP_PROXY}"
fi

# Start lightweight Rust bgutil-pot server on localhost:4416 (for YouTube PO tokens)
if command -v bgutil-pot >/dev/null 2>&1; then
  echo "[start] Starting bgutil-pot server on 127.0.0.1:4416"
  (
    while true; do
      bgutil-pot server --host 127.0.0.1 --port 4416 || true
      echo "[bgutil-pot] exited, restarting in 3s..." >&2
      sleep 3
    done
  ) &
  # Give it a moment to bind (never block uvicorn startup if anything goes wrong)
  i=0
  while [ "$i" -lt 10 ]; do
    if curl -fsS http://127.0.0.1:4416/ping >/dev/null 2>&1; then
      echo "[start] bgutil-pot server ready"
      break
    fi
    i=$((i + 1))
    sleep 0.3
  done
fi

exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8765}" --log-level info
