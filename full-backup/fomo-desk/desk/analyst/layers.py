"""Analyst layers. eval_* are pure (unit-tested); Context.fetch_* gather read-only chain/API data."""
import time
from dataclasses import dataclass, field, asdict
from . import config as C
from . import sources as S
from .solana_util import pump_bonding_curve

LAYER_NAMES = {1: "layer1", 2: "layer2", 3: "layer3", 4: "top10_holders", 5: "liquidity",
               6: "pool_age", 7: "bundles_insiders", 8: "delegations"}


@dataclass
class LayerResult:
    layer: int
    name: str
    ok: bool
    detail: str
    data: dict = field(default_factory=dict)
    push: bool = False

    def to_dict(self):
        return asdict(self)


def _r(n, ok, detail, push=False, **data):
    return LayerResult(n, LAYER_NAMES[n], ok, detail, data, push)


# ---------------- Layers 1-3: NOT SPECIFIED by the user yet ----------------
def eval_pending(n, scanner_layers=None, trust=False):
    """Hard red until the user defines layers 1-3. If trust=True (explicit opt-in), adopt Scanner's
    verdict from the bus.analyst payload: only status 'pass' is green."""
    if not trust:
        return _r(n, False, "layer not configured", pending=True)
    s = (scanner_layers or {}).get(f"layer{n}") or {}
    st = s.get("status")
    if st == "pass":
        return _r(n, True, s.get("reason") or "pass (scanner)", source="scanner")
    if st in (None, "pending", "skipped"):
        return _r(n, False, "layer not configured", pending=True, scanner_status=st)
    return _r(n, False, s.get("reason") or st, source="scanner", scanner_status=st)


# ---------------- Layer 4: top 10 holders ----------------
def eval_top10(supply_raw, holders, excluded_owners):
    """holders: [{'account','owner','amount'(raw int)}] sorted any order."""
    if not supply_raw:
        return _r(4, False, "no data: supply")
    if not holders:
        return _r(4, False, "no data: top holders")
    kept = [h for h in holders if h["owner"] not in excluded_owners and h["account"] not in excluded_owners]
    kept.sort(key=lambda h: h["amount"], reverse=True)
    top = kept[:10]
    pct = 100.0 * sum(h["amount"] for h in top) / supply_raw
    pct_r = round(pct, 2)
    excl = len(holders) - len(kept)
    if pct > C.L4_TOP10_MAX_PCT:
        return _r(4, False, f"top 10 hold {pct_r}%", pct=pct_r, excluded=excl)
    return _r(4, True, f"top 10 hold {pct_r}%", pct=pct_r, excluded=excl)


# ---------------- Layer 5: liquidity ----------------
def eval_liquidity(markets, scanner_pool, liq_now_usd, liq_at_scan_usd):
    m = next((m for m in markets or [] if m.get("pubkey") == scanner_pool), None)
    if m is None:
        return _r(5, False, "no data: scanner pool market", pool=scanner_pool)
    lp = m.get("lp") or {}
    pct = lp.get("lpLockedPct")
    if pct is None:
        return _r(5, False, "no data: LP lock", pool=scanner_pool)
    pct = float(pct)
    if pct < C.L5_LP_MIN_PCT:
        return _r(5, False, "liquidity unlocked", lp_locked_pct=round(pct, 2), pool=scanner_pool)
    if liq_at_scan_usd in (None, 0):
        return _r(5, False, "no data: liquidity at scan", lp_locked_pct=round(pct, 2))
    if liq_now_usd is None:
        return _r(5, False, "no data: liquidity now", lp_locked_pct=round(pct, 2))
    drop = 1 - float(liq_now_usd) / float(liq_at_scan_usd)
    if drop > C.L5_MAX_LIQ_DROP:
        return _r(5, False, f"liquidity down {round(100 * drop, 1)}% since Scanner",
                  lp_locked_pct=round(pct, 2), drop_pct=round(100 * drop, 1))
    detail = "100% burned" if pct >= 100 else f"{round(pct, 2)}% burned/locked"
    return _r(5, True, detail, lp_locked_pct=round(pct, 2), drop_pct=round(100 * drop, 1),
              liq_now=liq_now_usd, liq_at_scan=liq_at_scan_usd)


# ---------------- Layer 6: pool age ----------------
def eval_pool_age(pair_created_at_ms, now_s=None):
    if not pair_created_at_ms:
        return _r(6, False, "no data: pool age")
    now_s = time.time() if now_s is None else now_s
    age = now_s - pair_created_at_ms / 1000.0
    if age < C.L6_MIN_POOL_AGE_S:
        return _r(6, False, "pool too young", age_min=round(age / 60, 1))
    return _r(6, True, f"pool age {round(age / 60, 1)} min", age_min=round(age / 60, 1))


# ---------------- Layer 7: bundles / insiders ----------------
def bundle_groups(holders, funders):
    """holders: {owner: amount_raw}; funders: {owner: funder or None}.
    Graph = holders joined by funding edges (holder<-funder, incl. holder->holder).
    Returns list of groups (sets of holder owners), only groups with >=2 holders."""
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        parent[find(a)] = find(b)

    for o in holders:
        find(o)
        f = funders.get(o)
        if f:
            union(o, f)
    comps = {}
    for o in holders:
        comps.setdefault(find(o), set()).add(o)
    return [g for g in comps.values() if len(g) >= 2]


def eval_bundles(supply_raw, holders, funders, insider_networks, has_key):
    if not supply_raw:
        return _r(7, False, "no data: supply")
    groups = bundle_groups(holders, funders)
    biggest = max((len(g) for g in groups), default=1 if holders else 0)
    bundled = set().union(*groups) if groups else set()
    bundled_raw = sum(holders[o] for o in bundled)
    nets = insider_networks if has_key else []  # rule: no key = 0 networks
    insider_raw = sum(int(n.get("currentHolding") or 0) for n in nets or [])
    raw_pct = 100.0 * (bundled_raw + insider_raw) / supply_raw
    pct = round(raw_pct, 4)
    data = dict(bundled_count=len(bundled), biggest_group=biggest, groups=len(groups),
                insider_networks=len(nets or []), pct=pct,
                bundled_pct=round(100.0 * bundled_raw / supply_raw, 2),
                insider_pct=round(100.0 * insider_raw / supply_raw, 2),
                funders_known=sum(1 for o in holders if funders.get(o)), holders_checked=len(holders))
    if biggest >= C.L7_MAX_GROUP:
        return _r(7, False, f"bundle group of {biggest} wallets ({pct}% held)", **data)
    if raw_pct > C.L7_MAX_HOLD_PCT:
        return _r(7, False, f"bundled/insiders hold {pct}%", **data)
    return _r(7, True, f"bundled/insiders hold {pct}%", **data)


# ---------------- Layer 8: delegations ----------------
def eval_delegations(token_accounts, refused=False):
    """token_accounts: [{'owner','amount'(raw),'delegate' or None,'delegatedAmount'}]."""
    if refused:
        return _r(8, False, "no data: delegations", push=True)
    holders = [a for a in token_accounts if a["amount"] > 0]
    if not holders:
        return _r(8, False, "no data: delegations", push=True)
    by_del = {}
    for a in holders:
        if a.get("delegate") and int(a.get("delegatedAmount") or 0) > 0:
            by_del.setdefault(a["delegate"], []).append(a["owner"])
    n = len(holders)
    worst = max(by_del.items(), key=lambda kv: len(kv[1]), default=None)
    if worst and len(worst[1]) / n > C.L8_MAX_DELEGATE_SHARE:
        return _r(8, False, f"{len(worst[1])} wallets delegate to {worst[0]} (e.g. {worst[1][0]})",
                  wallets=len(worst[1]), delegate=worst[0], example=worst[1][0], holder_accounts=n)
    if not by_del:
        return _r(8, True, "None", holder_accounts=n)
    return _r(8, True, f"max {len(worst[1])}/{n} wallets per delegate", holder_accounts=n,
              delegates=len(by_del))


# ---------------- Data gathering ----------------
class Context:
    """Per-mint read-only data cache shared by layers and score."""

    def __init__(self, candidate, rpc=None):
        self.c = candidate
        self.mint = candidate["mint"]
        self.pool = candidate.get("pool")
        self.rpc = rpc or S.Rpc()
        self._cache = {}
        self.errors = []
        self.dex_fetched_at = None  # epoch seconds, ISO'd as price_ts for Executor

    def _get(self, key, fn):
        if key not in self._cache:
            try:
                self._cache[key] = fn()
            except S.SourceError as e:
                self.errors.append(f"{key}: {e}")
                self._cache[key] = e
        v = self._cache[key]
        if isinstance(v, Exception):
            raise v
        return v

    def supply(self):
        return self._get("supply", lambda: self.rpc.token_supply(self.mint))

    def dex_pairs(self):
        def load():
            pairs = S.dexscreener_pairs(self.mint)
            self.dex_fetched_at = time.time()
            return pairs
        return self._get("dex", load)

    def dex_pair(self):
        pairs = self.dex_pairs()
        p = next((p for p in pairs if p.get("pairAddress") == self.pool), None)
        return p

    def rug(self):
        return self._get("rug", lambda: S.rugcheck_report(self.mint))

    def details(self):
        if "details" not in self._cache:
            self._cache["details"] = S.fomo_token_details(self.mint)
        return self._cache["details"]

    def curve(self):
        return pump_bonding_curve(self.mint) if self.mint.endswith("pump") else None

    def holders(self):
        """Largest token accounts with owners resolved + exclusion set (pool + curve)."""
        def load():
            accs = self.rpc.largest_accounts(self.mint)
            keys = [a["address"] for a in accs]
            infos = self.rpc.multiple_accounts(keys)
            hs = []
            for a, inf in zip(accs, infos):
                owner = None
                try:
                    owner = inf["data"]["parsed"]["info"]["owner"]
                except (TypeError, KeyError):
                    pass
                hs.append({"account": a["address"], "owner": owner or a["address"], "amount": int(a["amount"])})
            owners = sorted({h["owner"] for h in hs})
            oinfo = self.rpc.multiple_accounts(owners)
            excl = set(C.POOL_AUTHORITIES)
            if self.pool:
                excl.add(self.pool)
            cv = self.curve()
            if cv:
                excl.add(cv)
            for o, inf in zip(owners, oinfo):
                if inf and inf.get("owner") in C.POOL_CURVE_PROGRAMS:
                    excl.add(o)
            return hs, excl
        return self._get("holders", load)

    def wallet_profile(self, owner):
        """(signature_count_capped, funder). Funder = source of the earliest tx (SOL transfer in, else fee payer)."""
        def load():
            sigs = self.rpc.signatures(owner, limit=1000)
            first_count = len(sigs)
            pages = 1
            while len(sigs) and len(sigs) % 1000 == 0 and pages < C.L7_SIG_PAGES:
                more = self.rpc.signatures(owner, limit=1000, before=sigs[-1]["signature"])
                if not more:
                    break
                sigs += more
                pages += 1
            funder = None
            if sigs and len(sigs) % 1000 != 0:  # reached the wallet's first tx
                tx = self.rpc.transaction(sigs[-1]["signature"])
                funder = _funder_from_tx(tx, owner)
            return first_count, funder
        return self._get(f"wallet:{owner}", load)

    def token_accounts(self):
        def load():
            out = []
            for prog in (C.TOKEN_PROGRAM, C.TOKEN_2022_PROGRAM):
                for a in self.rpc.token_accounts_by_mint(prog, self.mint) or []:
                    try:
                        info = a["account"]["data"]["parsed"]["info"]
                    except (TypeError, KeyError):
                        continue
                    out.append({"owner": info.get("owner"),
                                "amount": int(info.get("tokenAmount", {}).get("amount", 0)),
                                "delegate": info.get("delegate"),
                                "delegatedAmount": int((info.get("delegatedAmount") or {}).get("amount", 0))})
            return out
        return self._get("token_accounts", load)


def _funder_from_tx(tx, owner):
    if not tx:
        return None
    msg = tx.get("transaction", {}).get("message", {})
    ixs = list(msg.get("instructions", []))
    for inner in (tx.get("meta") or {}).get("innerInstructions") or []:
        ixs += inner.get("instructions", [])
    for ix in ixs:
        p = ix.get("parsed") if isinstance(ix, dict) else None
        if isinstance(p, dict) and p.get("type") in ("transfer", "transferWithSeed", "createAccount"):
            info = p.get("info", {})
            dest = info.get("destination") or info.get("newAccount")
            if dest == owner and info.get("source") and info.get("source") != owner:
                return info["source"]
    keys = msg.get("accountKeys") or []
    if keys:
        payer = keys[0]["pubkey"] if isinstance(keys[0], dict) else keys[0]
        if payer != owner:
            return payer
    return None


# ---------------- Layer runners (fetch + eval) ----------------
def run_layer(n, ctx, now_s=None):
    try:
        if n in (1, 2, 3):
            return eval_pending(n, ctx.c.get("layers_1_3"), C.TRUST_SCANNER_L1_3)
        if n == 4:
            supply, _ = ctx.supply()
            hs, excl = ctx.holders()
            return eval_top10(supply, hs, excl)
        if n == 5:
            p = ctx.dex_pair()
            liq_now = (p or {}).get("liquidity", {}).get("usd")
            return eval_liquidity(ctx.rug().get("markets"), ctx.pool, liq_now, ctx.c.get("scanner_liq_usd"))
        if n == 6:
            p = ctx.dex_pair()
            return eval_pool_age((p or {}).get("pairCreatedAt"), now_s)
        if n == 7:
            supply, _ = ctx.supply()
            hs, excl = ctx.holders()
            kept = [h for h in hs if h["owner"] not in excl][: C.L7_HOLDERS]
            amounts = {}
            for h in kept:
                amounts[h["owner"]] = amounts.get(h["owner"], 0) + h["amount"]
            funders = {}
            for o in amounts:
                try:
                    funders[o] = ctx.wallet_profile(o)[1]
                except S.RateLimited:
                    raise
                except S.SourceError:
                    funders[o] = None
            nets = []
            if C.INSIDER_API_KEY:
                try:
                    nets = ctx.rug().get("insiderNetworks") or []
                except S.RateLimited:
                    raise
                except S.SourceError:
                    nets = []
            return eval_bundles(supply, amounts, funders, nets, bool(C.INSIDER_API_KEY))
        if n == 8:
            try:
                return eval_delegations(ctx.token_accounts())
            except S.RateLimited as e:
                return _r(8, False, "no data: delegations (rate limited, will retry)",
                          rate_limited=True, error=str(e)[:200])
            except S.SourceError:
                return eval_delegations([], refused=True)
    except S.RateLimited as e:
        return _r(n, False, f"no data: {LAYER_NAMES[n]} (rate limited, will retry)",
                  rate_limited=True, error=str(e)[:200])
    except S.SourceError as e:
        return _r(n, False, f"no data: {LAYER_NAMES[n]}", error=str(e)[:200])
    raise ValueError(n)
