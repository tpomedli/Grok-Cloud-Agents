#!/bin/bash
# Idempotent: starts whatever is NOT running: the Risk guard, the Risk clicker, and the local desk bridge.
# Safe to call from the 5-min heartbeat routine. Exit 0 if everything is up afterwards, 1 otherwise.
RISK="$(cd "$(dirname "$0")" && pwd)"
DESK="$(dirname "$RISK")"
alive() { # $1 pidfile  $2 key
  [ -f "$1" ] || return 1
  local pid; pid=$(awk -F= -v k="$2" '$1==k{print $2}' "$1")
  [ -n "${pid:-}" ] && kill -0 "$pid" 2>/dev/null
}
start() { # $1 name  $2 supervisor script  $3 pidfile  $4 key  $5 stopfile  $6 child-key
  if alive "$3" "$4"; then echo "$1: already running ($(tr '\n' ' ' < "$3"))"; return 0; fi
  rm -f "$5"
  nohup setsid "$2" </dev/null >>"$RISK/supervisor.log" 2>&1 &
  for i in $(seq 1 24); do
    if [ -f "$3" ] && grep -q "$6=[0-9]" "$3"; then echo "$1: started ($(tr '\n' ' ' < "$3"))"; return 0; fi
    sleep 0.25
  done
  echo "$1: FAILED to start, see $RISK/supervisor.log" >&2; return 1
}
rc=0
start guard   "$RISK/supervise_risk.sh"    "$RISK/risk_guard.pid"   supervisor "$RISK/risk.stop"    risk_guard   || rc=1
if curl -s -m 2 -o /dev/null http://127.0.0.1:8787/api/state; then echo "bridge: up"; else "$DESK/start_bridge.sh" || rc=1; fi
start clicker "$RISK/supervise_clicker.sh" "$RISK/risk_clicker.pid" supervisor "$RISK/clicker.stop" risk_clicker || rc=1
# OPTIONAL Helius on-chain price feed (paper, prototype, not read by the guard): skipped when the key file is missing;
# a failure here never changes the exit code (the guard/clicker/bridge are what matter).
HKEY="${HELIUS_KEY_FILE:-/home/box/.fomo-secrets/helius.env}"
if [ -r "$HKEY" ] && [ -x "$DESK/venv-risk/bin/python" ]; then
  start helius "$RISK/supervise_helius.sh" "$RISK/helius_feed.pid" supervisor "$RISK/helius.stop" helius_feed || echo "helius: optional feed not running (see $RISK/helius_feed.log)"
else
  echo "helius: skipped (no key file at $HKEY)"
fi
exit $rc
