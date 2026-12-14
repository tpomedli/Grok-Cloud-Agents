#!/bin/bash
set -euo pipefail
DESK="$(cd "$(dirname "$0")" && pwd)"
PIDFILE="$DESK/run/executor.pid"
mkdir -p "$DESK/run" "$DESK/logs"

if [ -f "$PIDFILE" ]; then
  SUP=$(awk -F= '/^supervisor=/{print $2}' "$PIDFILE")
  if [ -n "${SUP:-}" ] && kill -0 "$SUP" 2>/dev/null; then
    echo "executor already running:" >&2
    cat "$PIDFILE" >&2
    exit 1
  fi
fi
rm -f "$DESK/run/executor.stop"
# nohup + setsid: survives the launching shell/agent exiting and box sleep/wake.
nohup setsid "$DESK/run/supervise_executor.sh" </dev/null >>"$DESK/logs/executor.supervisor.log" 2>&1 &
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
echo "failed to start executor supervisor; see $DESK/logs/executor.supervisor.log" >&2
exit 1
