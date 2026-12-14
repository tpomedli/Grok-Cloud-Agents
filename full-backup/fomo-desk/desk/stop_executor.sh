#!/bin/bash
DESK="$(cd "$(dirname "$0")" && pwd)"
PIDFILE="$DESK/run/executor.pid"
mkdir -p "$DESK/run"
touch "$DESK/run/executor.stop"
if [ ! -f "$PIDFILE" ]; then
  echo "no $PIDFILE; nothing to stop"
  rm -f "$DESK/run/executor.stop"
  exit 0
fi
SUP=$(awk -F= '/^supervisor=/{print $2}' "$PIDFILE")
CH=$(awk -F= '/^executor=/{print $2}' "$PIDFILE")
if [ -n "${SUP:-}" ] && kill -0 "$SUP" 2>/dev/null; then
  kill -TERM "$SUP" 2>/dev/null || true
  for i in 1 2 3 4 5 6 7 8 9 10; do
    kill -0 "$SUP" 2>/dev/null || break
    sleep 0.5
  done
  kill -KILL "$SUP" 2>/dev/null || true
  # process group (setsid session)
  kill -TERM -- -"$SUP" 2>/dev/null || true
fi
if [ -n "${CH:-}" ] && kill -0 "$CH" 2>/dev/null; then
  kill -TERM "$CH" 2>/dev/null || true
  sleep 0.5
  kill -KILL "$CH" 2>/dev/null || true
fi
rm -f "$PIDFILE" "$DESK/run/executor.stop"
echo "stopped"
