"""Analyst main loop. Usage (from the desk dir, e.g. /workspace/fomo-desk):
  ./run/with_analyst_env.sh once            # process Scanner's waiting mints once
  ./run/with_analyst_env.sh loop [secs]     # poll (prefer ./start_analyst.sh)
  ./run/with_analyst_env.sh dry-run --from-bus
  ./run/with_analyst_env.sh dry-run <mint> [pool]
  # or, after the run script has sourced secrets/analyst.env:
  python3 -m analyst.analyst ...

Read-only analysis: no trading actions. dry-run never publishes or acks.
A 429 after retries is NOT a nightly reject (deviates from literal 'no data = red'):
the mint is left un-acked to retry later.
"""
import json
import logging
import os
import signal
import sys
import time
from . import config as C
from .redact import RedactFormatter, redact, redact_obj
from .layers import Context, run_layer
from .score import compute_score, passes, eval_chase_cap
from .state import State
from .social import get_social
from .desk import Desk, load_threshold, load_chase_cap
from . import executor_fields as XF
from . import sources as S
from . import site_export as SITE

C.LOG_DIR.mkdir(parents=True, exist_ok=True)
log = logging.getLogger("analyst")
if not log.handlers:
    h = logging.FileHandler(C.ANALYST_LOG)
    h.setFormatter(RedactFormatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(h)
    log.setLevel(logging.INFO)

STOP_FILE = C.DESK_DIR / "run" / "analyst.stop"
LOOP_PIDFILE = C.DESK_DIR / "run" / "analyst.loop.pid"
_stop = False


def _handle_stop(signum, frame):
    global _stop
    _stop = True


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError, ValueError):
        return False


def acquire_loop_pid():
    """Idempotent: refuse to start a second loop. Returns True if we own the pidfile."""
    LOOP_PIDFILE.parent.mkdir(parents=True, exist_ok=True)
    if LOOP_PIDFILE.exists():
        try:
            old = int(LOOP_PIDFILE.read_text().strip().splitlines()[0])
        except ValueError:
            old = 0
        if old and old != os.getpid() and _pid_alive(old):
            log.info(json.dumps({"event": "already_running", "pid": old}))
            print(f"analyst loop already running (pid {old})", file=sys.stderr)
            return False
    LOOP_PIDFILE.write_text(str(os.getpid()) + "\n")
    return True


def release_loop_pid():
    try:
        if LOOP_PIDFILE.exists() and LOOP_PIDFILE.read_text().strip().splitlines()[0] == str(os.getpid()):
            LOOP_PIDFILE.unlink()
    except OSError:
        pass


def _fresh_ratio(ctx):
    try:
        hs, excl = ctx.holders()
    except S.SourceError:
        return None
    owners = []
    for h in sorted(hs, key=lambda h: h["amount"], reverse=True):
        if h["owner"] not in excl and h["owner"] not in owners:
            owners.append(h["owner"])
    owners = owners[: C.FRESH_TOP_N]
    if not owners:
        return None
    fresh = known = 0
    for o in owners:
        try:
            cnt, _ = ctx.wallet_profile(o)
        except S.RateLimited:
            raise
        except S.SourceError:
            continue
        known += 1
        fresh += cnt < C.FRESH_SIG_LIMIT
    return fresh / known if known else None


def _curve_fill_s(details):
    if not details:
        return None
    a, b = details.get("curveCreatedAt"), details.get("graduatedAt")
    if a and b:
        return (b - a) / (1000.0 if b > 1e11 else 1.0)
    return None


def rate_limited(layers):
    return any((r.get("data") or {}).get("rate_limited") for r in layers)


def analyze(candidate, desk, state, dry_run=False, now_s=None):
    mint = candidate["mint"]
    if not dry_run and state.rejected_tonight(mint):
        log.info(json.dumps({"mint": mint, "decision": "skip", "reason": "rejected tonight"}))
        desk.ack(candidate)
        return None
    ctx = Context(candidate)
    layers = []
    for n in range(1, 9):
        # L7 (wallet graph) is the heavy RPC path. If an earlier layer already
        # failed on real data, skip it so a later 429 cannot block the reject.
        if n >= 7 and any((not r["ok"]) and not (r.get("data") or {}).get("rate_limited") for r in layers):
            layers.append({"layer": n, "name": {7: "bundles_insiders", 8: "delegations"}[n],
                           "ok": False, "detail": "skipped: earlier layer already red",
                           "data": {"skipped": True}, "push": False})
            continue
        r = run_layer(n, ctx, now_s).to_dict()
        layers.append(r)
        if not dry_run and not (r.get("data") or {}).get("rate_limited"):
            desk.emit_layer(mint, r)
        if r.get("push") and not dry_run and not (r.get("data") or {}).get("rate_limited"):
            desk.push("analyst_layer", f"Analyst {mint[:6]}…: layer {n} {r['detail']}", {"mint": mint, "layer": n})
    green = sum(1 for r in layers if r["ok"])
    all_green = green == 8
    l7 = layers[6]["data"]
    # 429 is retry-later only when it is why we lack a decision. A definitive red
    # (e.g. L4 concentration, L5 unlocked) still rejects tonight.
    definitive_red = any(
        (not r["ok"]) and not (r.get("data") or {}).get("rate_limited") for r in layers)

    pair = None
    try:
        pair = ctx.dex_pair()
    except S.SourceError:
        pass
    details = ctx.details()
    # Hard gate after the 8 layers (not folded into L6) so 8/8 still means the
    # layers passed. Social never overrides it. Missing h1 is not a reject.
    h1 = (pair.get("priceChange") or {}).get("h1") if pair else None
    chase_ok, chase_reason = eval_chase_cap(h1, load_chase_cap(desk))
    transient = rate_limited(layers) and not definitive_red and chase_ok

    social_obj, social_note = (None, "skipped: layers not green")
    if transient:
        social_note = "skipped: rate limited, will retry"
    elif not chase_ok:
        social_note = "skipped: chase cap"
    elif not dry_run:
        social_obj, social_note = get_social(mint, state, all_green)
    social = social_obj["value"] if social_obj else None

    sc = None
    if pair:
        d = details or {}
        try:
            fresh = None if transient else _fresh_ratio(ctx)
        except S.RateLimited:
            fresh = None
            transient = not definitive_red
        sc = compute_score(
            volume_h1=pair.get("volume", {}).get("h1"), price_change_h1=pair.get("priceChange", {}).get("h1"),
            unique_buys=d.get("uniqueBuys"), unique_sells=d.get("uniqueSells"),
            buys_h1=pair.get("txns", {}).get("h1", {}).get("buys"),
            unique_buys_5m=d.get("uniqueBuys5m"), unique_sells_5m=d.get("uniqueSells5m"),
            buys_m5=pair.get("txns", {}).get("m5", {}).get("buys"),
            sells_m5=pair.get("txns", {}).get("m5", {}).get("sells"),
            bundled_count=l7.get("bundled_count", 0), curve_fill_s=_curve_fill_s(details),
            fresh_ratio=fresh, social=social)
    threshold = load_threshold(desk)
    ok = bool(sc) and passes(sc["score"], threshold, all_green) and not transient and chase_ok
    first_red = next((f"L{r['layer']} {r['detail']}" for r in layers
                      if (not r["ok"]) and not (r.get("data") or {}).get("rate_limited")
                      and not (r.get("data") or {}).get("skipped")), None)
    if transient:
        reason = "rate limited: will retry (not a nightly reject)"
    elif ok:
        reason = "pass"
    else:
        reason = first_red or chase_reason or ("no threshold in settings" if threshold is None
                               else "no market data" if not sc else "score below threshold")
    extra = XF.gather(ctx, candidate, layers, desk)
    decision = redact_obj({
        "bot": "analyst", "ts": time.time(), "mint": mint, "pool": candidate.get("pool"), "symbol": candidate.get("symbol"),
        "coin_url": extra.get("coin_url") or desk.coin_url(mint), "layers": layers, "green": green, "all_green": all_green,
        "score": sc, "threshold": threshold, "pass": ok, "reason": reason,
        "social_note": social_note, "size_multiplier": 0.5 if social_obj and social_obj["shill_ring"] else 1.0,
        "source_errors": ctx.errors, "dry_run": dry_run, "retry_later": transient,
        "social": (social_obj or {}).get("detail"),
        "price_usd": extra["price_usd"], "price_ts": extra["price_ts"],
        "liquidity_usd": extra["liquidity_usd"], "scanner_liq_usd": extra["scanner_liq_usd"],
        "creator": extra["creator"], "creator_balance": extra["creator_balance"],
        "creator_balance_ts": extra["creator_balance_ts"], "token_warnings": extra["token_warnings"],
    })
    log.info(json.dumps({k: decision[k] for k in ("mint", "pass", "reason", "green", "threshold", "dry_run", "retry_later")}
                        | {"score": sc and sc["score"], "layers": [(r["layer"], r["ok"], r["detail"]) for r in layers]}))
    if dry_run:
        return decision
    if transient:
        # Deviation from literal 'no data = red': do not reject, publish, or ack.
        return decision
    if social_obj and social_obj["shill_ring"]:
        desk.push("shill_ring", f"Analyst {mint[:6]}…: shill ring -> half size", {"mint": mint})
    if not ok:
        state.reject(mint, reason)  # never re-check tonight
    desk.publish_brain(decision)
    desk.ack(candidate)
    SITE.export_decision(decision)  # private Netlify outputs; never raises
    return decision


def _candidate_from_bus(desk):
    cands = desk.candidates()
    if not cands:
        return None
    return cands[0]


def main(argv):
    desk, state = Desk(), State()
    cmd = argv[1] if len(argv) > 1 else "once"
    if cmd == "dry-run":
        args = argv[2:]
        cand = None
        if not args or args[0] in ("--from-bus", "from-bus"):
            cand = _candidate_from_bus(desk)
            if cand is None:
                print("no unacked bus.analyst candidates", file=sys.stderr)
                sys.exit(2)
            cand = dict(cand)
            cand.pop("_bus_id", None)  # never ack in dry-run; drop id so a bug can't ack
        else:
            mint = args[0]
            pairs = S.dexscreener_pairs(mint)
            pairs.sort(key=lambda p: (p.get("liquidity") or {}).get("usd") or 0, reverse=True)
            pool = args[1] if len(args) > 1 else (pairs[0]["pairAddress"] if pairs else None)
            p = next((x for x in pairs if x.get("pairAddress") == pool), {})
            cand = {"mint": mint, "pool": pool,
                    "scanner_liq_usd": (p.get("liquidity") or {}).get("usd"), "scanned_at": time.time()}
        decision = analyze(cand, desk, state, dry_run=True)
        text = redact(json.dumps(decision, indent=1))
        out = C.DESK_DIR / "analyst" / "dryrun_last.json"
        out.write_text(text)
        SITE.export_dryrun(decision)
        print(text)
        return
    if cmd not in ("once", "loop", "dry-run"):
        print("usage: python3 -m analyst.analyst once|loop [secs]|dry-run [--from-bus|<mint> [pool]]", file=sys.stderr)
        sys.exit(2)
    if cmd == "loop":
        if not acquire_loop_pid():
            sys.exit(0)
        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)
        cap = load_chase_cap()
        log.info(json.dumps({"event": "loop_start", "pid": os.getpid(),
                             "rpc_configured": bool(os.environ.get("SOLANA_RPC_URL") or os.environ.get("RPC_URL")),
                             "trust_l1_3": C.TRUST_SCANNER_L1_3,
                             "chase_cap_h1_pct": cap}))
        log.info(json.dumps({"event": "config_change", "key": "chase_cap_h1_pct", "value": cap,
                             "approved": "2026-11-28 04:18 CT",
                             "rule": "reject if DexScreener priceChange.h1 > cap; missing h1 is not a reject"}))
    try:
        interval = float(argv[2]) if cmd == "loop" and len(argv) > 2 else 15.0
        while not _stop:
            if STOP_FILE.exists():
                break
            for cand in desk.candidates():
                if _stop or STOP_FILE.exists():
                    break
                analyze(cand, desk, state)
            SITE.maybe_deploy()  # deploy only if content changed, throttled to 1/10min
            if cmd != "loop":
                break
            # sleep in short slices so SIGTERM / wake from box-sleep is noticed quickly
            end = time.time() + interval
            while not _stop and time.time() < end:
                if STOP_FILE.exists():
                    break
                time.sleep(min(1.0, end - time.time()))
    finally:
        if cmd == "loop":
            log.info(json.dumps({"event": "loop_stop", "pid": os.getpid()}))
            release_loop_pid()


if __name__ == "__main__":
    main(sys.argv)
