"""Social gate: only on 8/8 green, once per coin, max 20/h, 120s timeout, None if off/missing.
Calls /workspace/fomo-desk/social.py (Analyst-owned shim over analyst/social_engine.py) as a subprocess:
`python social.py <mint>` -> last stdout line JSON {"social": 0..1|null, "shill_ring": bool, + extras
(plan, reason, factors, sample_post_ids, ...)}. Extras are passed through as obj["detail"]."""
import json
import os
import subprocess
import sys
from . import config as C


def get_social(mint, state, layers_green, runner=None):
    if not layers_green:
        return None, "skipped: layers not green"
    if C.SOCIAL_MODE == "off":
        return None, "off"
    if state.social_done(mint):
        return None, "skipped: already ran for coin"
    if state.social_count_last_hour() >= C.SOCIAL_MAX_PER_HOUR:
        return None, "skipped: 20/h cap"
    if runner is None and not os.path.exists(C.SOCIAL_SCRIPT):
        return None, "off: social.py missing"
    run = runner or _run
    try:
        out = run(mint)
    except subprocess.TimeoutExpired:
        state.record_social(mint, None)
        return None, "timeout"
    except Exception as e:  # social never blocks the pipeline
        state.record_social(mint, None)
        return None, f"error: {e}"
    val = out.get("social")
    val = None if val is None else max(0.0, min(1.0, float(val)))
    obj = {"value": val, "shill_ring": bool(out.get("shill_ring")), "detail": out}
    if out.get("plan") == "C":
        # Plan C = off / no credentials: don't burn the once-per-coin or 20/h budget.
        return obj, "off: plan C (%s)" % out.get("reason", "no credentials")
    state.record_social(mint, val)
    return obj, "ok" if val is not None else "null: %s" % out.get("reason", "?")


def _run(mint):
    p = subprocess.run([sys.executable, C.SOCIAL_SCRIPT, mint], capture_output=True, text=True,
                       timeout=C.SOCIAL_TIMEOUT_S)
    return json.loads(p.stdout.strip().splitlines()[-1])
