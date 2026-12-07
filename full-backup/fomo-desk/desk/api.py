"""Client for the FOMO desk API ("FOMO is the truth; the db is a copy").

Config (env, read at call time):
  FOMO_API_BASE         base URL, e.g. https://.../   (UNKNOWN - TODO)
  FOMO_API_KEY          API key
  FOMO_API_AUTH_HEADER  header name carrying the key   (default 'Authorization'; TODO verify)
  FOMO_API_AUTH_SCHEME  prefix before the key          (default 'Bearer'; '' = raw key; TODO verify)

In paper mode (the default: settings.mode=paper, or FOMO_MODE=paper) balances() and account()
are served from the paper wallet in desk.db and never touch the network; is_configured() is True.
In live mode, if base/key are missing every function raises NotConfigured. Callers must treat
that as "cannot verify" (e.g. never buy, never close positions).

RESEARCH (2026-11-26): FOMO (fomo.family) publishes NO documented public developer API
(Bitquery docs, checked 29 Sep 2026: https://docs.bitquery.io/docs/blockchain/Solana/fomo-api/ ;
https://fomoapi.io/blog/fomo-family-api ; https://pumpfomo.com/blog/fomo-family-api). So no real FOMO
endpoints are wired here. Third-party UNOFFICIAL services (fomoapi.io, pumpfomo.com) exist but are not
FOMO, need keys/paid plans and have different paths - deliberately NOT wired. Point FOMO_API_BASE at
whatever the desk's real API turns out to be.

Only the paths named in the brief exist here: /balances /state /coin /account /settings /push.
Their HTTP methods, query params and response shapes are UNVERIFIED (TODO) - see PATHS and
parse_balances().
"""
import os
import requests
import db


class NotConfigured(RuntimeError):
    """FOMO_API_BASE / FOMO_API_KEY not set."""


class ApiError(RuntimeError):
    """Transport/HTTP/parse failure talking to FOMO."""


# TODO: verify these paths/methods against the real API.
PATHS = {"balances": "/balances", "state": "/state", "coin": "/coin",
         "account": "/account", "settings": "/settings", "push": "/push"}


def _cfg():
    base, key = os.environ.get("FOMO_API_BASE"), os.environ.get("FOMO_API_KEY")
    if not base or not key:
        raise NotConfigured("FOMO API not configured: set FOMO_API_BASE and FOMO_API_KEY env vars")
    return base.rstrip("/"), key


def is_paper():
    """True when the desk is in paper mode (settings.mode / FOMO_MODE). Default is paper."""
    return db.is_paper_mode()


def is_configured():
    """True if we can serve balances/account: paper mode, or live with FOMO_API_BASE+KEY set."""
    if is_paper():
        return True
    try:
        _cfg()
        return True
    except NotConfigured:
        return False


def _request(method, path, params=None, json_body=None, timeout=15):
    base, key = _cfg()
    header = os.environ.get("FOMO_API_AUTH_HEADER", "Authorization")
    scheme = os.environ.get("FOMO_API_AUTH_SCHEME", "Bearer")
    headers = {header: f"{scheme} {key}".strip(), "Accept": "application/json"}
    try:
        r = requests.request(method, base + path, params=params, json=json_body, headers=headers, timeout=timeout)
    except requests.RequestException as e:
        raise ApiError(f"{method} {path}: {e}") from e
    if r.status_code >= 400:
        raise ApiError(f"{method} {path}: HTTP {r.status_code} {r.text[:200]}")
    try:
        return r.json()
    except ValueError as e:
        raise ApiError(f"{method} {path}: non-JSON response: {r.text[:200]}") from e


def _paper_balances_payload():
    """Paper /balances: cash plus holdings derived from open positions.
    Includes a 'cash' key so fields.cash() / Brain work. Holdings list is what
    parse_balances() and Scanner reconcile / pre_buy_check consume."""
    snap = db.paper_snapshot()
    holdings = [{"mint": h["mint"], "qty": h["qty"], "entry_price": h["entry_price"],
                 "pool": h.get("pool"), "symbol": h.get("symbol")} for h in snap["holdings"]]
    return {"mode": "paper", "cash": snap["cash"], "cash_usd": snap["cash_usd"],
            "balances": holdings, "holdings": holdings, "equity_usd": snap["equity_usd"]}


def balances():
    """GET /balances -> raw JSON. In paper mode, served from paper_wallet + open positions (no HTTP).
    Use parse_balances() to normalise holdings. The 'cash' key is spendable USD."""
    if is_paper():
        return _paper_balances_payload()
    return _request("GET", PATHS["balances"])


def state():
    """GET /state -> raw JSON. In paper mode, a local snapshot (no HTTP)."""
    if is_paper():
        snap = db.paper_snapshot()
        return {"mode": "paper", "ok": True, "cash_usd": snap["cash_usd"],
                "equity_usd": snap["equity_usd"], "open_positions": len(snap["holdings"])}
    return _request("GET", PATHS["state"])


def coin(mint):
    """GET /coin?mint=<mint> -> raw JSON.  TODO: real param/path form unknown.
    In paper mode, returns the latest Scanner DexScreener price if we have one."""
    if is_paper():
        conn = db.connect()
        try:
            px = db.latest_dex_price(conn, mint)
            pos = conn.execute("SELECT * FROM positions WHERE mint=? AND status='open'", (mint,)).fetchone()
            return {"mode": "paper", "mint": mint, "price_usd": px,
                    "held": bool(pos), "qty": (float(pos["qty"]) if pos else 0),
                    "entry_price": (pos["entry_price"] if pos else None)}
        finally:
            conn.close()
    return _request("GET", PATHS["coin"], params={"mint": mint})


def account():
    """GET /account -> raw JSON. In paper mode, paper_wallet cash + holdings (no HTTP)."""
    if is_paper():
        snap = db.paper_snapshot()
        return {"mode": "paper", "cash": snap["cash"], "cash_usd": snap["cash_usd"],
                "equity_usd": snap["equity_usd"], "holdings": snap["holdings"],
                "started_at": snap["started_at"], "updated_at": snap["updated_at"]}
    return _request("GET", PATHS["account"])


def settings():
    """GET /settings -> raw JSON. In paper mode, returns the desk settings table (no HTTP)."""
    if is_paper():
        conn = db.connect()
        try:
            return {"mode": "paper", "settings": db.all_settings(conn)}
        finally:
            conn.close()
    return _request("GET", PATHS["settings"])


def push(payload):
    """POST /push. In paper mode this ONLY writes bus.push + the pushes log — no Telegram, no FOMO HTTP.
    Live mode POSTs to the FOMO /push path (TODO: body shape unknown)."""
    if is_paper():
        import bus
        if isinstance(payload, dict):
            message = payload.get("message") or payload.get("text") or db.jdump(payload)
            data = payload
        else:
            message = str(payload)
            data = {"raw": payload}
        bid = bus.push("api_push", message, "api", data)
        return {"ok": True, "mode": "paper", "bus_id": bid}
    return _request("POST", PATHS["push"], json_body=payload)


# ---- /balances normalisation -------------------------------------------------------------
# TODO: response shape is UNKNOWN. This accepts several plausible shapes:
#   [ {mint, qty, entry_price}, ... ]  |  {"balances"|"positions"|"holdings"|"tokens": [...]}
#   |  {"<mint>": {qty, entry_price}, ...}
# Field aliases tried (first present wins):
MINT_KEYS = ("mint", "mint_address", "token", "address", "token_address")
QTY_KEYS = ("qty", "quantity", "amount", "balance", "size")
PRICE_KEYS = ("entry_price", "avg_entry_price", "avg_price", "cost_basis_price", "price_usd", "price")


def _first(d, keys):
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def parse_balances(raw, ignore_mints=()):
    """-> list of {'mint','qty','entry_price','raw'} for holdings with qty>0, excluding ignore_mints.
    Raises ApiError if the shape is unrecognised (so the caller never reconciles on garbage)."""
    items = None
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        for k in ("balances", "positions", "holdings", "tokens", "data"):
            if isinstance(raw.get(k), list):
                items = raw[k]
                break
        if items is None and raw and all(isinstance(v, dict) for v in raw.values()):
            items = [dict(v, mint=k) for k, v in raw.items()]
        if items is None and raw == {}:
            items = []
    if items is None:
        raise ApiError(f"unrecognised /balances shape: {str(raw)[:200]}")
    out = []
    for it in items:
        if not isinstance(it, dict):
            raise ApiError(f"unrecognised /balances item: {str(it)[:200]}")
        mint = _first(it, MINT_KEYS)
        if not mint:
            raise ApiError(f"/balances item without a mint field: {str(it)[:200]}")
        try:
            qty = float(_first(it, QTY_KEYS) or 0)
        except (TypeError, ValueError):
            raise ApiError(f"/balances bad qty: {str(it)[:200]}")
        price = _first(it, PRICE_KEYS)
        try:
            price = float(price) if price is not None else None
        except (TypeError, ValueError):
            price = None
        if qty > 0 and mint not in ignore_mints:
            out.append({"mint": mint, "qty": qty, "entry_price": price, "raw": it})
    return out
