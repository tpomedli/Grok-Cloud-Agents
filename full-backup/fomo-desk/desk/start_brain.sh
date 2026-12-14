#!/bin/bash
set -euo pipefail
DESK="$(cd "$(dirname "$0")" && pwd)"
PIDFILE="$DESK/run/brain.pid"
mkdir -p "$DESK/run" "$DESK/logs"

if [ -f "$PIDFILE" ]; then
  SUP=$(awk -F= '/^supervisor=/{print $2}' "$PIDFILE")
  if [ -n "${SUP:-}" ] && kill -0 "$SUP" 2>/dev/null; then
    echo "brain already running:" >&2
    cat "$PIDFILE" >&2
    exit 1
  fi
fi
rm -f "$DESK/run/brain.stop"
# nohup + setsid: survives the launching shell/agent exiting and box sleep/wake.
nohup setsid "$DESK/run/supervise_brain.sh" </dev/null >>"$DESK/logs/brain.supervisor.log" 2>&1 &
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
echo "failed to start brain supervisor; see $DESK/logs/brain.supervisor.log" >&2
exit 1
