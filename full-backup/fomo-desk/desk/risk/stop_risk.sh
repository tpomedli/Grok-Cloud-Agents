#!/bin/bash
# WARNING: stopping Risk leaves open positions UNGUARDED (and queued Risk sells unclicked).
RISK="$(cd "$(dirname "$0")" && pwd)"
touch "$RISK/risk.stop" "$RISK/clicker.stop" "$RISK/helius.stop"
for f in risk_guard.pid risk_clicker.pid helius_feed.pid; do
  SUP=$(awk -F= '/^supervisor=/{print $2}' "$RISK/$f" 2>/dev/null)
  [ -n "${SUP:-}" ] && kill "$SUP" 2>/dev/null && echo "stop requested: $f supervisor=$SUP"
done
