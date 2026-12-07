#!/bin/bash
# Supervisor for the Risk clicker. Restarts 5s after a crash; exit code 3 (mode != paper) waits 60s.
RISK="$(cd "$(dirname "$0")" && pwd)"
DESK="$(dirname "$RISK")"
cd "$DESK"
export PYTHONUNBUFFERED=1
CHILD=""
term() {
  if [ -n "${CHILD:-}" ] && kill -0 "$CHILD" 2>/dev/null; then kill "$CHILD"; wait "$CHILD" 2>/dev/null; fi
  rm -f "$RISK/risk_clicker.pid" "$RISK/clicker.stop"; exit 0
}
trap term TERM INT HUP
write_pids() { printf 'supervisor=%s\nrisk_clicker=%s\n' "$$" "${CHILD:-}" > "$RISK/risk_clicker.pid"; }
write_pids
while true; do
  [ -f "$RISK/clicker.stop" ] && { rm -f "$RISK/clicker.stop" "$RISK/risk_clicker.pid"; exit 0; }
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: starting risk_clicker.py (supervisor=$$)" >> "$RISK/risk_clicker.log"
  "$DESK/venv-risk/bin/python" "$RISK/risk_clicker.py" run >> "$RISK/risk_clicker.out" 2>&1 &
  CHILD=$!; write_pids
  wait "$CHILD"; code=$?; CHILD=""; write_pids
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: risk_clicker exited $code" >> "$RISK/risk_clicker.log"
  [ -f "$RISK/clicker.stop" ] && { rm -f "$RISK/clicker.stop" "$RISK/risk_clicker.pid"; exit 0; }
  if [ "$code" = "3" ]; then sleep 60; else sleep 5; fi
done
