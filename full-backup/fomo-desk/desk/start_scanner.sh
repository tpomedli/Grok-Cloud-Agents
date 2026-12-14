#!/bin/bash
set -euo pipefail
DESK="$(cd "$(dirname "$0")" && pwd)"
PIDFILE="$DESK/run/scanner.pid"
mkdir -p "$DESK/run" "$DESK/logs"

if [ -f "$PIDFILE" ]; then
  SUP=$(awk -F= '/^supervisor=/{print $2}' "$PIDFILE")
  if [ -n "${SUP:-}" ] && kill -0 "$SUP" 2>/dev/null; then
    echo "scanner already running:" >&2
    cat "$PIDFILE" >&2
    exit 1
  fi
fi
rm -f "$DESK/run/scanner.stop"
# New session so this survives the launching shell/agent exiting.
setsid "$DESK/run/supervise_scanner.sh" </dev/null >>"$DESK/logs/supervisor.log" 2>&1 &
# Wait until the pid file has a live supervisor.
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
echo "failed to start supervisor; see $DESK/logs/supervisor.log" >&2
exit 1
