#!/bin/bash
# Supervisor for the OPTIONAL Helius price feed (paper mode). Sources the key file into the child's env only:
# the key is never echoed, logged or written anywhere. Stop with risk/stop_risk.sh (or touch helius.stop + kill supervisor).
RISK="$(cd "$(dirname "$0")" && pwd)"
DESK="$(dirname "$RISK")"
KEYFILE="${HELIUS_KEY_FILE:-/home/box/.fomo-secrets/helius.env}"
cd "$DESK"
export PYTHONUNBUFFERED=1
CHILD=""
term() {
  if [ -n "${CHILD:-}" ] && kill -0 "$CHILD" 2>/dev/null; then kill "$CHILD"; wait "$CHILD" 2>/dev/null; fi
  rm -f "$RISK/helius_feed.pid" "$RISK/helius.stop"; exit 0
}
trap term TERM INT HUP
write_pids() { printf 'supervisor=%s\nhelius_feed=%s\n' "$$" "${CHILD:-}" > "$RISK/helius_feed.pid"; }
write_pids
while true; do
  [ -f "$RISK/helius.stop" ] && { rm -f "$RISK/helius.stop" "$RISK/helius_feed.pid"; exit 0; }
  [ -r "$KEYFILE" ] || { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: key file missing, helius feed not started" >> "$RISK/helius_feed.log"; rm -f "$RISK/helius_feed.pid"; exit 0; }
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: starting helius_feed.py (supervisor=$$)" >> "$RISK/helius_feed.log"
  ( set -a; . "$KEYFILE"; set +a; exec "$DESK/venv-risk/bin/python" "$RISK/helius_feed.py" run >> "$RISK/helius_feed.out" 2>&1 ) &
  CHILD=$!; write_pids
  wait "$CHILD"; code=$?; CHILD=""; write_pids
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: helius_feed exited $code" >> "$RISK/helius_feed.log"
  [ "$code" = "3" ] && { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: Helius rejected the key; not restarting" >> "$RISK/helius_feed.log"; rm -f "$RISK/helius_feed.pid"; exit 0; }
  [ -f "$RISK/helius.stop" ] && { rm -f "$RISK/helius.stop" "$RISK/helius_feed.pid"; exit 0; }
  sleep 5
done
