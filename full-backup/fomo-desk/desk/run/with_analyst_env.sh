#!/bin/bash
# Source secrets/analyst.env (never echo it) then exec the Analyst module.
set +x
set -euo pipefail
DESK="$(cd "$(dirname "$0")/.." && pwd)"
ENVFILE="$DESK/secrets/analyst.env"
if [ -f "$ENVFILE" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$ENVFILE"
  set +a
fi
cd "$DESK"
export PYTHONUNBUFFERED=1
exec python3 -m analyst.analyst "$@"
