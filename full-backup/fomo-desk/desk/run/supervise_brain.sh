#!/bin/bash
# Supervisor: run brain.py in PAPER mode, relaunch 10s after any exit (crash or clean).
# Survives box sleep/wake: if the child or this supervisor is killed, start_brain.sh
# (or a heartbeat) can relaunch; a long stall is handled inside brain.py run_loop.
# Stop with /workspace/fomo-desk/stop_brain.sh.
DESK="$(cd "$(dirname "$0")/.." && pwd)"
cd "$DESK"
export PYTHONUNBUFFERED=1
export FOMO_MODE=PAPER
mkdir -p "$DESK/run" "$DESK/logs"
CHILD=""

term() {
  if [ -n "${CHILD:-}" ] && kill -0 "$CHILD" 2>/dev/null; then
    kill "$CHILD" 2>/dev/null || true
    wait "$CHILD" 2>/dev/null || true
  fi
  rm -f "$DESK/run/brain.pid" "$DESK/run/brain.stop"
  exit 0
}
trap term TERM INT HUP

write_pids() {
  printf 'supervisor=%s\nbrain=%s\n' "$$" "${CHILD:-}" > "$DESK/run/brain.pid"
}

write_pids
while true; do
  if [ -f "$DESK/run/brain.stop" ]; then
    rm -f "$DESK/run/brain.stop" "$DESK/run/brain.pid"
    exit 0
  fi
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: starting brain.py run (supervisor=$$ mode=PAPER)" >> "$DESK/logs/brain.log"
  python3 "$DESK/brain.py" run --mode PAPER >> "$DESK/logs/brain.log" 2>&1 &
  CHILD=$!
  write_pids
  wait "$CHILD"
  code=$?
  CHILD=""
  write_pids
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: brain exited $code, restarting in 10s" >> "$DESK/logs/brain.log"
  if [ -f "$DESK/run/brain.stop" ]; then
    rm -f "$DESK/run/brain.stop" "$DESK/run/brain.pid"
    exit 0
  fi
  sleep 10
done
