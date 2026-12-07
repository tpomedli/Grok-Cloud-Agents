#!/bin/bash
# Supervisor: run risk_guard.py, relaunch 5s after any exit. Stop with risk/stop_risk.sh.
RISK="$(cd "$(dirname "$0")" && pwd)"
DESK="$(dirname "$RISK")"
cd "$DESK"
export PYTHONUNBUFFERED=1
CHILD=""
term() {
  if [ -n "${CHILD:-}" ] && kill -0 "$CHILD" 2>/dev/null; then kill "$CHILD"; wait "$CHILD" 2>/dev/null; fi
  rm -f "$RISK/risk_guard.pid" "$RISK/risk.stop"; exit 0
}
trap term TERM INT HUP
write_pids() { printf 'supervisor=%s\nrisk_guard=%s\n' "$$" "${CHILD:-}" > "$RISK/risk_guard.pid"; }
write_pids
while true; do
  [ -f "$RISK/risk.stop" ] && { rm -f "$RISK/risk.stop" "$RISK/risk_guard.pid"; exit 0; }
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: starting risk_guard.py (supervisor=$$)" >> "$RISK/risk_guard.log"
  python3 "$RISK/risk_guard.py" run >> "$RISK/risk_guard.out" 2>&1 &
  CHILD=$!; write_pids
  wait "$CHILD"; code=$?; CHILD=""; write_pids
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: risk_guard exited $code, restarting in 5s" >> "$RISK/risk_guard.log"
  [ -f "$RISK/risk.stop" ] && { rm -f "$RISK/risk.stop" "$RISK/risk_guard.pid"; exit 0; }
  sleep 5
done
