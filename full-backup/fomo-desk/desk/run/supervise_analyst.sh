#!/bin/bash
# Supervisor: run `python3 -m analyst.analyst loop`, relaunch 10s after any exit.
# Stop with /workspace/fomo-desk/stop_analyst.sh.
set +x
set -uo pipefail
DESK="$(cd "$(dirname "$0")/.." && pwd)"
cd "$DESK"
export PYTHONUNBUFFERED=1
ENVFILE="$DESK/secrets/analyst.env"
if [ -f "$ENVFILE" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$ENVFILE"
  set +a
fi
mkdir -p "$DESK/run" "$DESK/logs"
CHILD=""

term() {
  if [ -n "${CHILD:-}" ] && kill -0 "$CHILD" 2>/dev/null; then
    kill -TERM "$CHILD" 2>/dev/null || true
    wait "$CHILD" 2>/dev/null || true
  fi
  rm -f "$DESK/run/analyst.pid" "$DESK/run/analyst.stop"
  exit 0
}
trap term TERM INT HUP

write_pids() {
  printf 'supervisor=%s\nanalyst=%s\n' "$$" "${CHILD:-}" > "$DESK/run/analyst.pid"
}

write_pids
while true; do
  if [ -f "$DESK/run/analyst.stop" ]; then
    rm -f "$DESK/run/analyst.stop" "$DESK/run/analyst.pid"
    exit 0
  fi
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: starting analyst loop (supervisor=$$)" >> "$DESK/logs/analyst.supervisor.log"
  "$DESK/run/with_analyst_env.sh" loop >> "$DESK/logs/analyst.log" 2>> "$DESK/logs/analyst.supervisor.log" &
  CHILD=$!
  write_pids
  wait "$CHILD"
  code=$?
  CHILD=""
  write_pids
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) supervisor: analyst exited $code, restarting in 10s" >> "$DESK/logs/analyst.supervisor.log"
  if [ -f "$DESK/run/analyst.stop" ]; then
    rm -f "$DESK/run/analyst.stop" "$DESK/run/analyst.pid"
    exit 0
  fi
  sleep 10
done
