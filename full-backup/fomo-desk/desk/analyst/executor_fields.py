"""Top-level bus.brain keys Executor asked for (pre-click re-checks). Additive, read-only.

Timestamps are ISO-8601 UTC with a trailing Z (e.g. 2026-11-26T14:00:00Z), not epoch.
Never invent a creator balance of 0 on an error — only a successful RPC reading may be 0.
"""
import os
import sys
import time
from datetime import datetime, timezone

from . import config as C
from . import sources as S


def iso_utc(ts=None):
    return datetime.fromtimestamp(time.time() if ts is None else ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _f(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _layer(layers, n):
    return next((L for L in layers or [] if L.get("layer") == n), None) or {}


def _safe_rug(ctx):
    try:
        return ctx.rug() if ctx is not None else None
    except S.SourceError:
        return None
    except Exception:
        return None


def extract_creator(rug, candidate=None):
    """RugCheck `creator` first; then any already-present candidate/on-chain hint. None if unknown."""
    if isinstance(rug, dict):
        for k in ("creator", "deployer", "deployerAddress"):
            v = rug.get(k)
            if isinstance(v, str) and v:
                return v
    cand = candidate or {}
    for k in ("creator", "deployer"):
        v = cand.get(k)
        if isinstance(v, str) and v:
            return v
    return None


def creator_balance(owner, mint, rpc_url=None, helper=None):
    """UI-unit sum of `owner`'s accounts for `mint`. Uses Risk's rpc_token_balance when importable.
    Returns None on 429 or any error (never a fake 0). A real empty holding is 0.0."""
    if not owner or not mint:
        return None
    url = rpc_url or C.SOLANA_RPC_URL
    fn = helper
    if fn is None:
        fn = _risk_helper()
    if fn is None:
        fn = _rpc_token_balance_fallback
    try:
        val = fn(owner, mint, rpc_url=url)
        if val is None:
            return None
        return float(val)
    except Exception as e:
        # HTTP 429, RPC error, timeout, import issues: no fake zero
        return None


def _risk_helper():
    desk = str(C.DESK_DIR)
    if desk not in sys.path:
        sys.path.insert(0, desk)
    try:
        from risk.risk_guard import rpc_token_balance
        return rpc_token_balance
    except Exception:
        return None


def _rpc_token_balance_fallback(owner, mint, rpc_url=None, rpc=None):
    """Same method as Risk: getTokenAccountsByOwner with a mint filter. Raises on 429/error."""
    client = rpc or S.Rpc(url=rpc_url or C.SOLANA_RPC_URL)
    # jsonParsed + mint filter works for both Token and Token-2022
    res = client.call("getTokenAccountsByOwner", [owner, {"mint": mint}, {"encoding": "jsonParsed"}])
    total = 0.0
    for acc in (res or {}).get("value") or []:
        try:
            amt = acc["account"]["data"]["parsed"]["info"]["tokenAmount"]
            total += float(amt.get("uiAmountString") or amt.get("uiAmount") or 0)
        except (TypeError, KeyError, ValueError):
            continue
    return total


def extract_token_warnings(details, rug):
    """Prefer FOMO /coin tokenWarnings when present; else RugCheck risks already fetched; else None.
    The FOMO shape is {buying, selling, disableSelling}. RugCheck does not provide those booleans,
    so they stay null and the raw risks are attached with source='rugcheck_risks'."""
    if isinstance(details, dict):
        tw = details.get("tokenWarnings") or details.get("token_warnings")
        if isinstance(tw, dict) and tw:
            return {
                "buying": tw.get("buying") if isinstance(tw.get("buying"), bool) else None,
                "selling": tw.get("selling") if isinstance(tw.get("selling"), bool) else None,
                "disableSelling": tw.get("disableSelling") if isinstance(tw.get("disableSelling"), bool) else None,
                "source": "fomo_coin",
            }
    if isinstance(rug, dict) and "risks" in rug:
        risks = rug.get("risks") or []
        # keep a compact, JSON-safe summary; do not invent buying/selling flags
        slim = []
        for r in risks if isinstance(risks, list) else []:
            if not isinstance(r, dict):
                continue
            slim.append({k: r.get(k) for k in ("name", "level", "score", "description") if k in r})
        return {"buying": None, "selling": None, "disableSelling": None,
                "source": "rugcheck_risks", "risks": slim}
    return None


def fomo_base(desk=None, env=None, settings=None):
    """Authoritative FOMO web base: live env, then settings, then links.py if it is not the TODO placeholder."""
    env = os.environ if env is None else env
    for k in ("FOMO_BASE_URL",):
        v = env.get(k)
        if v and "TODO-fomo-base-url.invalid" not in v:
            return v.rstrip("/")
    if settings is None and desk is not None and hasattr(desk, "settings"):
        try:
            settings = desk.settings()
        except Exception:
            settings = {}
    for k in ("fomo_base_url", "FOMO_BASE_URL"):
        v = (settings or {}).get(k)
        if v and "TODO-fomo-base-url.invalid" not in str(v):
            return str(v).rstrip("/")
    return None


def coin_url(mint, desk=None, env=None, settings=None):
    """Coin link: {fomo_base}/coin/{mint} when a desk base is set (settings read live each call,
    Trevor 2026-11-26: links point at the Netlify desk); else links.coin_url. None if unavailable."""
    if not mint:
        return None
    base = fomo_base(desk=desk, env=env, settings=settings)
    if base:
        return f"{base}/coin/{mint}"
    links = getattr(desk, "links", None) if desk is not None else None
    if links is None:
        try:
            import importlib
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            if root not in sys.path:
                sys.path.insert(0, root)
            links = importlib.import_module("links")
        except Exception:
            links = None
    if links is not None and hasattr(links, "coin_url"):
        try:
            return links.coin_url(mint)
        except Exception:
            return None
    return None


def coin_url_is_placeholder(url):
    return (not url) or "TODO-fomo-base-url.invalid" in url


def gather(ctx, candidate, layers, desk=None, now=None, balance_fn=None):
    """Build the Executor pre-check keys from data Analyst already has (plus one creator-balance RPC)."""
    now = time.time() if now is None else now
    l5 = (_layer(layers, 5).get("data") or {})
    pair, pair_ts = None, None
    if ctx is not None:
        try:
            pair = ctx.dex_pair()
            pair_ts = getattr(ctx, "dex_fetched_at", None)
        except S.SourceError:
            pair = None
        except Exception:
            pair = None
    price = _f((pair or {}).get("priceUsd") or (pair or {}).get("price_usd") or candidate.get("price_usd"))
    liq_now = l5.get("liq_now")
    if liq_now is None and pair:
        liq_now = (pair.get("liquidity") or {}).get("usd")
    scanner_liq = l5.get("liq_at_scan")
    if scanner_liq is None:
        scanner_liq = candidate.get("scanner_liq_usd")
    rug = _safe_rug(ctx)
    details = None
    if ctx is not None:
        try:
            details = ctx.details()
        except Exception:
            details = None
    creator = extract_creator(rug, candidate)
    bal = ts_bal = None
    if creator:
        bal = creator_balance(creator, candidate.get("mint") or getattr(ctx, "mint", None), helper=balance_fn)
        if bal is not None:
            ts_bal = iso_utc(now)
    return {
        "price_usd": price,
        "price_ts": iso_utc(pair_ts or now) if (price is not None or pair is not None) else None,
        "liquidity_usd": _f(liq_now),
        "scanner_liq_usd": _f(scanner_liq),
        "creator": creator,
        "creator_balance": bal,
        "creator_balance_ts": ts_bal,
        "token_warnings": extract_token_warnings(details, rug),
        "coin_url": coin_url(candidate.get("mint") or getattr(ctx, "mint", None), desk),
        "price_ts_format": "iso_utc_z",  # document the timestamp convention in-band
    }
