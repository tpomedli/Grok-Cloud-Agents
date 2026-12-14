#!/bin/bash
# Local desk bridge: http://127.0.0.1:8787/ (desk UI + /api/state, /api/buy, /api/sell -> desk.db, paper only)
DESK="$(cd "$(dirname "$0")" && pwd)"
PIDFILE="$DESK/run/bridge.pid"
if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then echo "bridge already running pid=$(cat "$PIDFILE")"; exit 0; fi
cd "$DESK"
nohup setsid python3 "$DESK/desk_bridge.py" </dev/null >>"$DESK/logs/bridge.log" 2>&1 &
echo $! > "$PIDFILE"; sleep 0.5; echo "bridge pid=$(cat "$PIDFILE") http://127.0.0.1:8787/"
