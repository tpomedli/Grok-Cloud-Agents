#!/bin/bash
set +x
DESK="$(cd "$(dirname "$0")" && pwd)"
PIDFILE="$DESK/run/analyst.pid"
mkdir -p "$DESK/run"
touch "$DESK/run/analyst.stop"
if [ ! -f "$PIDFILE" ]; then
  # still try the python-level pidfile
  if [ -f "$DESK/run/analyst.loop.pid" ]; then
    LP=$(tr -dc '0-9' < "$DESK/run/analyst.loop.pid" || true)
    if [ -n "${LP:-}" ] && kill -0 "$LP" 2>/dev/null; then
      kill -TERM "$LP" 2>/dev/null || true
      sleep 0.5
      kill -KILL "$LP" 2>/dev/null || true
    fi
    rm -f "$DESK/run/analyst.loop.pid"
  fi
  echo "no $PIDFILE; stopped any stray loop pid"
  rm -f "$DESK/run/analyst.stop"
  exit 0
fi
SUP=$(awk -F= '/^supervisor=/{print $2}' "$PIDFILE")
CH=$(awk -F= '/^analyst=/{print $2}' "$PIDFILE")
if [ -n "${SUP:-}" ] && kill -0 "$SUP" 2>/dev/null; then
  kill -TERM "$SUP" 2>/dev/null || true
  for i in 1 2 3 4 5 6 7 8 9 10; do
    kill -0 "$SUP" 2>/dev/null || break
    sleep 0.5
  done
  kill -KILL "$SUP" 2>/dev/null || true
  kill -TERM -- -"$SUP" 2>/dev/null || true
fi
if [ -n "${CH:-}" ] && kill -0 "$CH" 2>/dev/null; then
  kill -TERM "$CH" 2>/dev/null || true
  sleep 0.5
  kill -KILL "$CH" 2>/dev/null || true
fi
if [ -f "$DESK/run/analyst.loop.pid" ]; then
  LP=$(tr -dc '0-9' < "$DESK/run/analyst.loop.pid" || true)
  if [ -n "${LP:-}" ] && kill -0 "$LP" 2>/dev/null; then
    kill -TERM "$LP" 2>/dev/null || true
    sleep 0.5
    kill -KILL "$LP" 2>/dev/null || true
  fi
fi
rm -f "$PIDFILE" "$DESK/run/analyst.stop" "$DESK/run/analyst.loop.pid"
echo "stopped"
