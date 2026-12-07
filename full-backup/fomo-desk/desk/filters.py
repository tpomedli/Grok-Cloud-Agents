"""Layers 1-3 pre-Analyst filters. SCANNER-DRAFTED DEFAULTS - every threshold lives in the
settings table (see db.DEFAULT_SETTINGS) so Trevor can edit them without touching code.

Contract: layerN(candidate, cfg, conn) -> {"status", "reason", ...}
  status: 'pass' | 'fail' (RED -> reject for tonight) | 'wait' (not yet; retry next cycle, nothing stored)
          | 'error' (couldn't check, e.g. RPC down; retry next cycle, nothing stored)
          | 'pending' (rule unimplemented; never forwarded unless forward_pending=1)
candidate: mint, pool, dex, symbol, liquidity_usd, price_usd, pool_created_at, age_min, raw (DexScreener pair)
cfg: settings dict (text values)

run_layers() evaluates the CHEAP layers (L2, L3) first and only calls the L1 RPC for candidates that
pass both; skipped layers are recorded as status 'skipped'. Any red => overall 'fail'.
"""
import os
import requests

SPL_TOKEN = "<REDACTED>"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
_mint_cache = {}  # mint -> parsed account info (a revoked authority never comes back; safe within a run)


def _csv(cfg, key):
    return {x.strip() for x in cfg.get(key, "").split(",") if x.strip()}


def _f(cfg, key, default):
    try:
        return float(cfg.get(key, default))
    except (TypeError, ValueError):
        return float(default)


# ---------------------------------------------------------------- L1 token safety
def _get_mint_info(mint, cfg):
    if mint in _mint_cache:
        return _mint_cache[mint]
    url = os.environ.get("RPC_URL") or cfg.get("rpc_url") or "https://api.mainnet-beta.solana.com"
    body = {"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo", "params": [mint, {"encoding": "jsonParsed"}]}
    r = requests.post(url, json=body, timeout=_f(cfg, "l1_rpc_timeout_s", 10))
    r.raise_for_status()
    j = r.json()
    if "error" in j:
        raise RuntimeError(f"rpc error: {j['error']}")
    val = (j.get("result") or {}).get("value")
    _mint_cache[mint] = val
    return val


def layer1(c, cfg, conn=None):
    """Token safety: mint + freeze authority revoked; Token-2022 transfer-fee / permanent-delegate /
    transfer-hook extensions are RED (list = setting l1_red_extensions)."""
    try:
        val = _get_mint_info(c["mint"], cfg)
    except Exception as e:  # network, rate limit, bad json
        return {"status": "error", "reason": f"RPC getAccountInfo failed: {e}"}
    if not val:
        return {"status": "fail", "reason": "mint account not found on chain"}
    data = val.get("data") or {}
    parsed = data.get("parsed") if isinstance(data, dict) else None
    if not parsed or parsed.get("type") != "mint":
        return {"status": "fail", "reason": f"account is not a parsed token mint (owner {val.get('owner')})"}
    info = parsed.get("info", {})
    reds = []
    if cfg.get("l1_require_mint_revoked", "1") == "1" and info.get("mintAuthority"):
        reds.append(f"mint authority not revoked ({info['mintAuthority']})")
    if cfg.get("l1_require_freeze_revoked", "1") == "1" and info.get("freezeAuthority"):
        reds.append(f"freeze authority not revoked ({info['freezeAuthority']})")
    exts = [e.get("extension") for e in info.get("extensions", []) or []]
    bad = [e for e in exts if e in _csv(cfg, "l1_red_extensions")]
    if bad:
        reds.append("Token-2022 red extensions: " + ",".join(bad))
    det = {"program": data.get("program"), "owner": val.get("owner"), "extensions": exts,
           "mintAuthority": info.get("mintAuthority"), "freezeAuthority": info.get("freezeAuthority")}
    if reds:
        return {"status": "fail", "reason": "; ".join(reds), **det}
    return {"status": "pass", "reason": "authorities revoked, no red extensions", **det}


# ---------------------------------------------------------------- L2 market basics
def layer2(c, cfg, conn=None):
    """Solana DexScreener pair; quote wSOL/USDC; liquidity >= [10000]; FDV (or mcap) <= [5M];
    pool age between [10] min and [24] h. The pair is the mint's highest-liquidity pool (picked by the source)."""
    p = c.get("raw") or {}
    if p.get("chainId") != "solana":
        return {"status": "fail", "reason": f"not a Solana pair (chainId={p.get('chainId')})"}
    q = (p.get("quoteToken") or {}).get("address")
    if q not in _csv(cfg, "l2_quote_mints"):
        return {"status": "fail", "reason": f"quote token {q} is not SOL/USDC"}
    liq = (p.get("liquidity") or {}).get("usd")
    min_liq = _f(cfg, "l2_min_liquidity_usd", 10000)
    if liq is None:
        # pump.fun bonding-curve pairs have no liquidity until they graduate to a pool; not red, retry next cycle
        return {"status": "wait", "reason": "no liquidity data yet (bonding curve / no pool), retry next cycle"}
    if liq < min_liq:
        return {"status": "fail", "reason": f"liquidity ${liq:,.0f} < ${min_liq:,.0f}", "liquidity_usd": liq}
    fdv = p.get("fdv") if p.get("fdv") is not None else p.get("marketCap")
    max_fdv = _f(cfg, "l2_max_fdv_usd", 5_000_000)
    if fdv is None:
        return {"status": "fail", "reason": "no FDV/marketCap data"}
    if fdv > max_fdv:
        return {"status": "fail", "reason": f"FDV ${fdv:,.0f} > ${max_fdv:,.0f}", "fdv": fdv}
    age = c["age_min"]
    lo, hi = _f(cfg, "l2_min_age_min", 10), _f(cfg, "l2_max_age_h", 24) * 60
    if age < lo:
        return {"status": "wait", "reason": f"pool age {age:.1f}min < {lo:g}min, retry next cycle"}
    if age > hi:
        return {"status": "fail", "reason": f"pool age {age/60:.1f}h > {hi/60:g}h"}
    return {"status": "pass", "reason": "market basics ok", "liquidity_usd": liq, "fdv": fdv, "age_min": age}


# ---------------------------------------------------------------- L3 activity / dedupe
def layer3(c, cfg, conn=None):
    """m5 buys+sells >= [10]; volume h1 >= [2000]; h1 price change <= [100]% (missing priceChange passes);
    not blocklisted; not already open; not already rejected/seen tonight (other pool of the same mint)."""
    p = c.get("raw") or {}
    mint = c["mint"]
    if mint in _csv(cfg, "blocklist_mints"):
        return {"status": "fail", "reason": "mint is in blocklist_mints"}
    if conn is not None:
        if conn.execute("SELECT 1 FROM positions WHERE mint=? AND status='open'", (mint,)).fetchone():
            return {"status": "fail", "reason": "already held / open position"}
        win = _f(cfg, "l3_tonight_window_h", 18)
        row = conn.execute(
            "SELECT status,pool FROM candidates WHERE mint=? AND pool<>? AND "
            "ts >= strftime('%Y-%m-%dT%H:%M:%SZ','now',?) LIMIT 1", (mint, c["pool"], f"-{win:g} hours")).fetchone()
        if row:
            return {"status": "fail", "reason": f"mint already seen tonight (pool {row['pool']}, {row['status']})"}
    m5 = (p.get("txns") or {}).get("m5") or {}
    tx = (m5.get("buys") or 0) + (m5.get("sells") or 0)
    need_tx = _f(cfg, "l3_min_txns_m5", 10)
    if tx < need_tx:
        return {"status": "fail", "reason": f"m5 txns {tx} < {need_tx:g}", "txns_m5": tx}
    vol = (p.get("volume") or {}).get("h1") or 0
    need_vol = _f(cfg, "l3_min_volume_h1", 2000)
    if vol < need_vol:
        return {"status": "fail", "reason": f"h1 volume ${vol:,.0f} < ${need_vol:,.0f}", "volume_h1": vol}
    chg_raw = (p.get("priceChange") or {}).get("h1")
    if chg_raw is not None:
        try:
            chg = float(chg_raw)
        except (TypeError, ValueError):
            chg = None
        if chg is not None:
            cap = _f(cfg, "l3_max_price_change_h1_pct", 100)
            if chg > cap:
                return {"status": "fail", "reason": f"h1 price change +{chg:g}% > {cap:g}%", "price_change_h1": chg}
    return {"status": "pass", "reason": "activity ok", "txns_m5": tx, "volume_h1": vol}


def run_layers(c, cfg, conn=None):
    """-> (layers dict, overall, reject_reason). overall: 'pass'|'fail'|'wait'|'error'|'pending'."""
    layers = {"layer1": {"status": "skipped", "reason": "not run (earlier layer not green)"}}
    overall = "pass"
    for name, fn in (("layer2", layer2), ("layer3", layer3)):
        res = fn(c, cfg, conn)
        layers[name] = res
        if res["status"] == "fail":
            layers.setdefault("layer3", {"status": "skipped", "reason": "not run"})
            return _ordered(layers), "fail", f"{name}: {res['reason']}"
        if res["status"] in ("wait", "error"):
            layers.setdefault("layer3", {"status": "skipped", "reason": "not run"})
            return _ordered(layers), res["status"], f"{name}: {res['reason']}"
        if res["status"] == "pending":
            overall = "pending"
    res = layer1(c, cfg, conn)
    layers["layer1"] = res
    if res["status"] == "fail":
        return _ordered(layers), "fail", f"layer1: {res['reason']}"
    if res["status"] in ("wait", "error"):
        return _ordered(layers), res["status"], f"layer1: {res['reason']}"
    if res["status"] == "pending":
        overall = "pending"
    return _ordered(layers), overall, None


def _ordered(layers):
    return {k: layers[k] for k in ("layer1", "layer2", "layer3") if k in layers}
