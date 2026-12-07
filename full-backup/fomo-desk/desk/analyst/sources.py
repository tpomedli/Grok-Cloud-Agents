"""Read-only data sources with 3x / 2s retry, RPC pacing, and 429 backoff. No signing, no transactions."""
import threading
import time
import requests
from . import config as C
from .redact import redact

class SourceError(Exception):
    def __init__(self, message):
        super().__init__(redact(message))


class RpcRefused(SourceError):
    """RPC refused / silently filtered a request (not necessarily a rate limit)."""


class RateLimited(RpcRefused):
    """HTTP 429 or provider rate-limit. After retries, do not nightly-reject; leave un-acked."""

    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


_rpc_lock = threading.Lock()
_next_ok = 0.0
_backoff_until = 0.0


def _rate_limit_message(msg) -> bool:
    """Match provider rate-limit wording only. Do NOT look for a bare '429' — it
    appears inside normal Solana JSON (pubkeys, amounts, slots)."""
    m = (msg or "").lower()
    return "too many requests" in m or "rate limit" in m or "rate-limit" in m


def _retry_after(resp):
    if resp is None:
        return None
    v = resp.headers.get("Retry-After") if resp.headers else None
    if not v:
        return None
    try:
        return max(0.0, float(v))
    except ValueError:
        return None


def pace(sleep=time.sleep):
    """Wait for the global RPC spacing / 429 backoff window, then reserve the next slot."""
    global _next_ok
    with _rpc_lock:
        now = time.time()
        wait = max(0.0, _next_ok - now, _backoff_until - now)
        _next_ok = max(now, _next_ok, _backoff_until) + C.RPC_MIN_INTERVAL_S
    if wait:
        sleep(wait)


def note_rate_limit(retry_after=None, attempt=0, sleep=time.sleep):
    """Extend the global backoff (min 2s, cap RPC_BACKOFF_CAP_S). Sleep that long. Returns waited seconds."""
    global _backoff_until
    if retry_after is not None:
        wait = float(retry_after)
    else:
        wait = C.RETRY_DELAY_S * (2 ** attempt)
    wait = min(C.RPC_BACKOFF_CAP_S, max(C.RETRY_DELAY_S, wait))
    with _rpc_lock:
        _backoff_until = max(_backoff_until, time.time() + wait)
    sleep(wait)
    return wait


def with_retry(fn, *a, retries=None, delay=None, sleep=time.sleep, **kw):
    retries = C.RETRIES if retries is None else retries
    delay = C.RETRY_DELAY_S if delay is None else delay
    last = None
    for i in range(retries):
        try:
            return fn(*a, **kw)
        except RateLimited as e:
            last = e
            if i < retries - 1:
                note_rate_limit(e.retry_after, attempt=i, sleep=sleep)
        except SourceError as e:
            last = e
            if i < retries - 1:
                sleep(delay)
    raise last


class Rpc:
    def __init__(self, url=None, session=None):
        self.url = url or C.SOLANA_RPC_URL
        self.s = session or requests.Session()

    def _call_once(self, method, params):
        pace()
        try:
            r = self.s.post(self.url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                            timeout=C.HTTP_TIMEOUT_S)
        except requests.RequestException as e:
            raise SourceError(f"{method}: {e}")
        if r.status_code == 429:
            raise RateLimited(f"{method}: HTTP {r.status_code}", retry_after=_retry_after(r))
        if r.status_code in (403, 401):
            raise RpcRefused(f"{method}: HTTP {r.status_code}")
        try:
            j = r.json()
        except ValueError:
            raise SourceError(f"{method}: bad json HTTP {r.status_code}")
        if "error" in j:
            err = j["error"]
            code = err.get("code") if isinstance(err, dict) else None
            msg = err.get("message") if isinstance(err, dict) else str(err)
            if code == 429 or _rate_limit_message(str(msg)):
                raise RateLimited(f"{method}: {code} {msg}", retry_after=_retry_after(r))
            if code in (403, -32052, -32602, 35, -32010, -32600):
                raise RpcRefused(f"{method}: {code} {msg}")
            raise SourceError(f"{method}: {code} {msg}")
        return j.get("result")

    def call(self, method, params):
        return with_retry(self._call_once, method, params)

    def largest_accounts(self, mint):
        return self.call("getTokenLargestAccounts", [mint])["value"]

    def token_supply(self, mint):
        v = self.call("getTokenSupply", [mint])["value"]
        return int(v["amount"]), int(v["decimals"])

    def multiple_accounts(self, keys):
        out = []
        for i in range(0, len(keys), 100):
            out += self.call("getMultipleAccounts", [keys[i:i + 100], {"encoding": "jsonParsed"}])["value"]
        return out

    def signatures(self, addr, limit=1000, before=None):
        opts = {"limit": limit}
        if before:
            opts["before"] = before
        return self.call("getSignaturesForAddress", [addr, opts])

    def transaction(self, sig):
        return self.call("getTransaction", [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}])

    def token_accounts_by_mint(self, program, mint):
        filters = [{"memcmp": {"offset": 0, "bytes": mint}}]
        if program == C.TOKEN_PROGRAM:
            filters.insert(0, {"dataSize": 165})
        return self.call("getProgramAccounts", [program, {"encoding": "jsonParsed", "filters": filters}])


def _get_json(url, headers=None):
    try:
        r = requests.get(url, headers=headers or {}, timeout=C.HTTP_TIMEOUT_S)
    except requests.RequestException as e:
        raise SourceError(f"GET {url}: {e}")
    if r.status_code == 429:
        raise RateLimited(f"GET {url}: HTTP {r.status_code}", retry_after=_retry_after(r))
    if r.status_code != 200:
        raise SourceError(f"GET {url}: HTTP {r.status_code}")
    try:
        return r.json()
    except ValueError:
        raise SourceError(f"GET {url}: bad json")


def get_json(url, headers=None):
    return with_retry(_get_json, url, headers)


def dexscreener_pairs(mint):
    d = get_json(f"{C.DEXSCREENER_BASE}/tokens/v1/solana/{mint}")
    return d if isinstance(d, list) else (d or {}).get("pairs") or []


def rugcheck_report(mint):
    h = {"Authorization": C.INSIDER_API_KEY} if C.INSIDER_API_KEY else None
    return get_json(f"{C.RUGCHECK_BASE}/tokens/{mint}/report", h)


def fomo_token_details(mint):
    """TODO adapter: FOMO tokenDetails (uniqueBuys, uniqueSells, uniqueBuys5m, uniqueSells5m,
    curveCreatedAt, graduatedAt). Endpoint path is an assumption until the desk confirms it."""
    if not C.FOMO_API_BASE:
        return None
    try:
        return get_json(f"{C.FOMO_API_BASE.rstrip('/')}/coin/{mint}")
    except SourceError:
        return None
