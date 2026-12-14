#!/bin/bash
set +x
set -euo pipefail
DESK="$(cd "$(dirname "$0")" && pwd)"
PIDFILE="$DESK/run/analyst.pid"
mkdir -p "$DESK/run" "$DESK/logs"

if [ -f "$PIDFILE" ]; then
  SUP=$(awk -F= '/^supervisor=/{print $2}' "$PIDFILE")
  if [ -n "${SUP:-}" ] && kill -0 "$SUP" 2>/dev/null; then
    echo "analyst already running:" >&2
    cat "$PIDFILE" >&2
    exit 1
  fi
fi
if [ -f "$DESK/run/analyst.loop.pid" ]; then
  LP=$(tr -dc '0-9' < "$DESK/run/analyst.loop.pid" || true)
  if [ -n "${LP:-}" ] && kill -0 "$LP" 2>/dev/null; then
    echo "analyst loop already running: pid $LP" >&2
    exit 1
  fi
fi
rm -f "$DESK/run/analyst.stop"
# nohup + setsid: survives the launching shell/agent exiting and box sleep/wake.
nohup setsid "$DESK/run/supervise_analyst.sh" </dev/null >>"$DESK/logs/analyst.supervisor.log" 2>&1 &
for i in 1 2 3 4 5 6 7 8 9 10; do
  if [ -f "$PIDFILE" ]; then
    SUP=$(awk -F= '/^supervisor=/{print $2}' "$PIDFILE")
    if [ -n "${SUP:-}" ] && kill -0 "$SUP" 2>/dev/null; then
      cat "$PIDFILE"
      exit 0
    fi
  fi
  sleep 0.2
done
echo "failed to start analyst supervisor; see $DESK/logs/analyst.supervisor.log" >&2
exit 1
