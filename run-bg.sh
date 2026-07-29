#!/usr/bin/env bash
# Start CacheGrab in the background (macOS / Linux).
set -euo pipefail
cd "$(dirname "$0")"
PORT="${CACHEGRAB_PORT:-9877}"
LOG="$(pwd)/cachegrab.log"
PID_FILE="$(pwd)/cachegrab.pid"

if command -v lsof >/dev/null 2>&1; then
  if lsof -tiTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
    lsof -tiTCP:"$PORT" -sTCP:LISTEN | xargs kill 2>/dev/null || true
    sleep 0.4
  fi
fi

nohup python3 server.py --host 127.0.0.1 --port "$PORT" --no-scan-on-start >>"$LOG" 2>&1 &
echo $! > "$PID_FILE"
sleep 0.8
if curl -sf "http://127.0.0.1:${PORT}/api/health" >/dev/null; then
  echo "CacheGrab live -> http://127.0.0.1:${PORT}/  (pid $(cat "$PID_FILE"))"
  if command -v open >/dev/null 2>&1; then
    open "http://127.0.0.1:${PORT}/" 2>/dev/null || true
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "http://127.0.0.1:${PORT}/" 2>/dev/null || true
  fi
else
  echo "Failed to start — see $LOG"
  tail -20 "$LOG" || true
  exit 1
fi
