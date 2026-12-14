#!/bin/bash
# Supervisor: run scanner.py, relaunch 10s after any exit (crash or clean).
# Stop with /workspace/fomo-desk/stop_scanner.sh (sends TERM here; we do not restart).
DESK="$(cd "$(dirname "$0")/.." && pwd)"
cd "$DESK"
export PYTHONUNBUFFERED=1
export FOMO_SCANNER_DAEMON=1
mkdir -p "$DESK/run" "$DESK/logs"
CHILD=""

term() {
  if [ -n "${CHILD:-}" ] && kill -0 "$CHILD" 2>/dev/null; then
    kill "$CHILD" 2>/dev/null || true
    wait "$CHILD" 2>/dev/null || true
  fi
  rm -f "$DESK/run/scanner.pid" "$DESK/run/scanner.stop"
  exit 0
}
trap term TERM INT HUP

write_pids() {
  printf 'supervisor=%s\nscanner=%s\n' "$$" "${CHILD:-}" > "$DESK/run/scanner.pid"
}

write_pids
while true; do
  if [ -f "$DESK/run/scanner.stop" ]; then
    rm -f "$DESK/run/scanner.stop" "$DESK/run/scanner.pid"
    exit 0
  fi
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: starting scanner.py (supervisor=$$)" >> "$DESK/logs/scanner.log"
  python3 "$DESK/scanner.py" run >> "$DESK/logs/scanner.log" 2>&1 &
  CHILD=$!
  write_pids
  wait "$CHILD"
  code=$?
  CHILD=""
  write_pids
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: scanner exited $code, restarting in 10s" >> "$DESK/logs/scanner.log"
  if [ -f "$DESK/run/scanner.stop" ]; then
    rm -f "$DESK/run/scanner.stop" "$DESK/run/scanner.pid"
    exit 0
  fi
  sleep 10
done
