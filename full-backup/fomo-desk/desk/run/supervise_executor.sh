#!/bin/bash
# Supervisor: run executor.py (PAPER ONLY), relaunch 10s after any exit; 60s after exit 3 (not paper).
# Stop with /workspace/fomo-desk/stop_executor.sh.
DESK="$(cd "$(dirname "$0")/.." && pwd)"
cd "$DESK"
export PYTHONUNBUFFERED=1
mkdir -p "$DESK/run" "$DESK/logs"
CHILD=""
term() {
  if [ -n "${CHILD:-}" ] && kill -0 "$CHILD" 2>/dev/null; then
    kill "$CHILD" 2>/dev/null || true
    wait "$CHILD" 2>/dev/null || true
  fi
  rm -f "$DESK/run/executor.pid" "$DESK/run/executor.stop"
  exit 0
}
trap term TERM INT HUP
write_pids() { printf 'supervisor=%s\nexecutor=%s\n' "$$" "${CHILD:-}" > "$DESK/run/executor.pid"; }
write_pids
while true; do
  if [ -f "$DESK/run/executor.stop" ]; then rm -f "$DESK/run/executor.stop" "$DESK/run/executor.pid"; exit 0; fi
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: starting executor.py run (supervisor=$$, paper only)" >> "$DESK/logs/executor.log"
  python3 "$DESK/executor.py" run >> "$DESK/logs/executor.log" 2>&1 &
  CHILD=$!
  write_pids
  wait "$CHILD"
  code=$?
  CHILD=""
  write_pids
  if [ -f "$DESK/run/executor.stop" ]; then rm -f "$DESK/run/executor.stop" "$DESK/run/executor.pid"; exit 0; fi
  if [ "$code" = "3" ]; then
    echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: executor refused (not paper mode), retry in 60s" >> "$DESK/logs/executor.log"
    sleep 60
  else
    echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: executor exited $code, restarting in 10s" >> "$DESK/logs/executor.log"
    sleep 10
  fi
done
