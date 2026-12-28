"""Pure FOMO Brain position-sizing. No I/O, no bus, no live funds."""
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

CENTS = Decimal("0.01")
HUNDRED = Decimal("100")


def D(x) -> Decimal:
    if isinstance(x, Decimal):
        return x
    return Decimal(str(x))


def cents(x) -> Decimal:
    return D(x).quantize(CENTS, rounding=ROUND_HALF_UP)


def usd_str(x) -> str:
    return f"{cents(x):.2f}"


def pct_str(pct) -> str:
    p = cents(pct)
    if p == p.to_integral_value():
        return f"{int(p)}%"
    s = f"{p:.2f}".rstrip("0").rstrip(".")
    return f"{s}%"


@dataclass(frozen=True)
class SizerConfig:
    """Numbers in SPECIFIED came from the Brain brief. DEFAULT values were not in any desk config."""
    risk_per_trade_pct: Decimal = Decimal("0.03")       # SPECIFIED [3%]
    stop_pct: Decimal = Decimal("0.22")                 # SPECIFIED [22%] (0.22 in settings units)
    full_size_score: Decimal = Decimal("80")            # SPECIFIED [80]
    below_full_pct: Decimal = Decimal("0.50")           # SPECIFIED [50%]
    liquidity_cap_pct: Decimal = Decimal("0.02")        # SPECIFIED [2%]
    min_ticket_usd: Decimal = Decimal("2.00")           # SPECIFIED FOMO min
    max_ticket_usd: Decimal = Decimal("100.00")         # DEFAULT — not found
    max_trades_night: int = 8                           # DEFAULT — not found
    night_loss_stop_pct: Decimal = Decimal("0.10")      # DEFAULT — not found
    min_pool_liquidity_usd: Decimal = Decimal("25000")  # Trevor: pre-buy floor; 0 = disabled
    red_size_mult: Decimal = Decimal("0.5")             # SPECIFIED: RED market ticket multiplier
    red_max_positions: int = 1                          # SPECIFIED: skip 'red mode' at this many open-or-waiting
    quiet_max_positions: int = 1                        # SPECIFIED: skip 'quiet market' at this many open-or-waiting
    # Trevor 2026-11-28 4:18 AM CT: liquidity-tiered ticket cap. "below_liq:max_usd" pairs;
    # pool liquidity < below_liq caps the ticket at max_usd. Above all tiers, max_ticket_usd applies. "" = off.
    ticket_tiers: str = ""  # live value comes from settings.ticket_tiers (seeded 20000:30,50000:60)
    # Trevor approved 2026-12-22: size off the worse of the stop and an assumed worst-case stop:
    # risk_size = free_cash * risk_per_trade_pct / max(stop_pct, sizing_stop_pct). 0 = use stop_pct only.
    sizing_stop_pct: Decimal = Decimal("0.65")
    # Trevor approved 2026-12-22: open-position cost + waiting (sized, unfilled) orders <= this share of
    # current equity. A new size is trimmed to the remaining room; room < min_ticket -> skip. 0 = off.
    max_exposure_pct: Decimal = Decimal("0.15")


def parse_ticket_tiers(spec) -> list:
    out = []
    for part in str(spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        lim, cap = part.split(":")
        out.append((D(lim), D(cap)))
    return sorted(out)


def tier_ticket_cap(liquidity_usd, spec) -> Optional[Decimal]:
    liq = D(liquidity_usd)
    for lim, cap in parse_ticket_tiers(spec):
        if liq < lim:
            return cap
    return None


def free_cash(wallet_cash, dip_wait_usd=0, open_position_usd=0, cash_includes_positions=False) -> Decimal:
    """Wallet cash minus dip-entry reservations. Open positions are subtracted only if
    `cash` is an equity figure that still includes them (default: cash is wallet cash)."""
    cash = D(wallet_cash or 0)
    reserved = D(dip_wait_usd or 0)
    pos = D(open_position_usd or 0) if cash_includes_positions else Decimal("0")
    return max(Decimal("0"), cash - reserved - pos)


def _num_or_none(x) -> Optional[float]:
    """float(x), or None when x is not a finite number (e.g. 'n/a'). Never raises."""
    if x is None or isinstance(x, (dict, list, tuple)):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if v != v or v in (float("inf"), float("-inf")):
        return None
    return v


def extract_score(payload: dict) -> tuple[Optional[float], float]:
    """Analyst publishes score as {score, social_pts, ...}; also accept a bare number.
    A non-numeric score (e.g. 'n/a') is treated as no score, so the candidate is skipped
    ('no score') and acked instead of raising and blocking the bus."""
    sc = payload.get("score")
    if isinstance(sc, dict):
        pts = _num_or_none(sc.get("social_pts")) or 0.0
        if sc.get("score") is None:
            return None, pts
        return _num_or_none(sc["score"]), pts
    if sc is not None:
        return _num_or_none(sc), _num_or_none(payload.get("social_pts")) or 0.0
    return None, _num_or_none(payload.get("social_pts")) or 0.0


def is_passed(payload: dict) -> bool:
    """Analyst publishes every decision on bus.brain; Brain sizes passed-only."""
    if "pass" in payload:
        return bool(payload["pass"])
    if "passed" in payload:
        return bool(payload["passed"])
    return True


def is_shill_ring(payload: dict) -> bool:
    """Analyst sets size_multiplier=0.5 on a shill ring; also accept explicit flags."""
    if "size_multiplier" in payload and payload["size_multiplier"] is not None:
        try:
            return float(payload["size_multiplier"]) <= 0.5
        except (TypeError, ValueError):
            pass
    for key in ("shill_ring", "shillRing", "social_shill_ring"):
        if key in payload:
            return bool(payload[key])
    social = payload.get("social")
    if isinstance(social, dict) and "shill_ring" in social:
        return bool(social["shill_ring"])
    return False


def extract_liquidity_usd(payload: dict) -> Optional[Decimal]:
    if payload.get("liquidity_usd") is not None:
        return D(payload["liquidity_usd"])
    liq = payload.get("liquidity")
    if isinstance(liq, dict) and liq.get("usd") is not None:
        return D(liq["usd"])
    if isinstance(liq, (int, float, str, Decimal)) and liq is not None and liq != "":
        return D(liq)
    for layer in payload.get("layers") or []:
        if not isinstance(layer, dict):
            continue
        data = layer.get("data") or {}
        if layer.get("layer") == 5 or layer.get("name") in ("liquidity", "layer5"):
            if data.get("liq_now") is not None:
                return D(data["liq_now"])
    return None


def make_card(size, pct_of_cash, cap_hit, note=None) -> dict:
    cap = None
    if cap_hit == "liquidity":
        cap = "liquidity cap"
    elif cap_hit == "max_ticket":
        cap = "max ticket cap"
    elif cap_hit == "pool_tier":
        cap = "small-pool ticket cap"
    elif cap_hit == "min_pool_liquidity":
        cap = "min pool liquidity"
    elif cap_hit == "exposure":
        cap = "exposure cap"
    line = f"${usd_str(size)} • {pct_str(pct_of_cash)} of cash"
    if note:
        line = f"{line} • {note}"
    return {
        "title": "Sizing",
        "line": line,
        "cap": cap,
    }


@dataclass
class Decision:
    bot: str = "brain"
    mint: str = ""
    score: Optional[float] = None
    sizeUsd: float = 0.0
    pctOfCash: float = 0.0
    capHit: Optional[str] = None
    reason: str = ""
    card: dict = field(default_factory=dict)
    publish: bool = False
    lock: bool = False
    social_pts: float = 0.0
    cash: float = 0.0
    raw_size: Optional[float] = None
    after_score: Optional[float] = None
    after_shill: Optional[float] = None
    after_red: Optional[float] = None
    cap_liquidity: Optional[float] = None
    cap_ticket: Optional[float] = None
    skipped: bool = False

    def bus_payload(self) -> dict[str, Any]:
        return {
            "bot": self.bot,
            "mint": self.mint,
            "score": self.score,
            "sizeUsd": self.sizeUsd,
            "pctOfCash": self.pctOfCash,
            "capHit": self.capHit,
            "reason": self.reason,
            "card": self.card,
        }


def _decision(*, mint, score, social_pts, cash, reason, size=Decimal("0"), pct=Decimal("0"),
              cap_hit=None, publish=False, lock=False, skipped=True,
              raw_size=None, after_score=None, after_shill=None, after_red=None,
              cap_liquidity=None, cap_ticket=None, card_note=None) -> Decision:
    size = cents(size)
    pct = cents(pct)
    if skipped:
        publish = False
        lock = False
    return Decision(
        mint=mint,
        score=None if score is None else float(score),
        sizeUsd=float(size),
        pctOfCash=float(pct),
        capHit=cap_hit,
        reason=reason,
        card=make_card(size, pct, cap_hit, note=card_note),
        publish=publish,
        lock=lock,
        social_pts=float(social_pts or 0),
        cash=float(cents(cash)),
        raw_size=None if raw_size is None else float(cents(raw_size)),
        after_score=None if after_score is None else float(cents(after_score)),
        after_shill=None if after_shill is None else float(cents(after_shill)),
        after_red=None if after_red is None else float(cents(after_red)),
        cap_liquidity=None if cap_liquidity is None else float(cents(cap_liquidity)),
        cap_ticket=None if cap_ticket is None else float(cents(cap_ticket)),
        skipped=skipped,
    )



# --- Market mode + lesson helpers (pure). Missing sources are handled in brain.py. ---

MARKET_MODES = ("GREEN", "RED", "QUIET")
# Lessons may only tighten (skip). These operators would loosen or force a buy and are ignored.
LESSON_LOOSENING_OPS = frozenset({
    "allow", "permit", "force", "boost", "increase", "loosen", "raise", "min_size",
    "override", "bypass",
})
_MISSING = object()


def normalize_market_mode(value) -> str:
    """Return GREEN, RED, or QUIET. Anything else (including None) is GREEN — never guessed as RED/QUIET."""
    if value is None:
        return "GREEN"
    s = str(value).strip().upper()
    if s in MARKET_MODES:
        return s
    return "GREEN"


def _walk(obj, parts):
    cur = obj
    for part in parts:
        if isinstance(cur, dict):
            if part in cur:
                cur = cur[part]
                continue
            match = None
            for k in cur:
                if str(k).lower() == part.lower():
                    match = cur[k]
                    break
            if match is None:
                return _MISSING
            cur = match
        else:
            return _MISSING
    return cur


def get_candidate_value(payload: dict, field: str):
    """Look up a lesson check field on an Analyst candidate payload. Missing -> _MISSING."""
    if not field or not isinstance(payload, dict):
        return _MISSING
    path = str(field).strip()
    if not path:
        return _MISSING
    parts = [p for p in path.split(".") if p]
    got = _walk(payload, parts)
    if got is not _MISSING:
        return got
    # Common derived aliases so lessons can use stable names.
    aliases = {
        "score": lambda: (extract_score(payload)[0] if extract_score(payload)[0] is not None else _MISSING),
        "social_pts": lambda: extract_score(payload)[1],
        "liquidity_usd": lambda: (extract_liquidity_usd(payload) if extract_liquidity_usd(payload) is not None else _MISSING),
        "liquidity.usd": lambda: (extract_liquidity_usd(payload) if extract_liquidity_usd(payload) is not None else _MISSING),
        "shill_ring": lambda: is_shill_ring(payload),
    }
    key = path.lower()
    if key in aliases:
        return aliases[key]()
    return _MISSING


def _as_number(v):
    if v is None or v is _MISSING or isinstance(v, bool):
        return None
    if isinstance(v, (int, float, Decimal)):
        return D(v)
    try:
        s = str(v).strip()
        if s == "":
            return None
        return D(s)
    except (ArithmeticError, ValueError, TypeError):
        return None


def _as_text(v) -> str:
    if isinstance(v, (dict, list, tuple)):
        return str(v)
    return str(v)


def _list_values(raw):
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip() for x in raw]
    s = str(raw).strip()
    if s.startswith("[") and s.endswith("]"):
        import json as _json
        try:
            parsed = _json.loads(s)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed]
        except (ValueError, TypeError):
            pass
    return [part.strip() for part in s.split(",") if part.strip()]


def lesson_matches(payload: dict, field, operator, value) -> bool:
    """True when an active lesson's check hits the candidate. Never used to loosen size."""
    op = ("" if operator is None else str(operator)).strip().lower()
    if not op or op in LESSON_LOOSENING_OPS:
        return False
    got = get_candidate_value(payload, field)
    if got is _MISSING or got is None:
        return False
    want = value
    gn, wn = _as_number(got), _as_number(want)

    def _cmp(pred_num, pred_txt):
        if gn is not None and wn is not None:
            return pred_num(gn, wn)
        return pred_txt(_as_text(got), _as_text(want))

    if op in ("eq", "==", "=", "is"):
        if gn is not None and wn is not None:
            return gn == wn
        return _as_text(got).strip().lower() == _as_text(want).strip().lower()
    if op in ("ne", "!=", "<>", "is_not", "is not"):
        if gn is not None and wn is not None:
            return gn != wn
        return _as_text(got).strip().lower() != _as_text(want).strip().lower()
    if op in ("lt", "<"):
        return _cmp(lambda a, b: a < b, lambda a, b: a < b)
    if op in ("le", "<=", "lte"):
        return _cmp(lambda a, b: a <= b, lambda a, b: a <= b)
    if op in ("gt", ">"):
        return _cmp(lambda a, b: a > b, lambda a, b: a > b)
    if op in ("ge", ">=", "gte"):
        return _cmp(lambda a, b: a >= b, lambda a, b: a >= b)
    if op in ("contains", "includes"):
        return _as_text(want).lower() in _as_text(got).lower()
    if op in ("in", "in_list", "oneof", "one_of"):
        options = [v.lower() for v in _list_values(want)]
        return _as_text(got).strip().lower() in options
    if op in ("not_in", "not in"):
        options = [v.lower() for v in _list_values(want)]
        return _as_text(got).strip().lower() not in options
    if op in ("startswith", "starts_with", "prefix"):
        return _as_text(got).lower().startswith(_as_text(want).lower())
    if op in ("endswith", "ends_with", "suffix"):
        return _as_text(got).lower().endswith(_as_text(want).lower())
    # Unknown operator: do not invent a restriction (and do not loosen).
    return False


def first_lesson_hit(payload: dict, lessons) -> Optional[str]:
    """Return the tag of the first matching active lesson, or None."""
    for lesson in lessons or []:
        if not isinstance(lesson, dict):
            continue
        tag = lesson.get("tag") or lesson.get("name") or lesson.get("lesson")
        field = lesson.get("field", lesson.get("check_field", lesson.get("check", lesson.get("key"))))
        op = lesson.get("operator", lesson.get("op", lesson.get("cmp")))
        value = lesson.get("value", lesson.get("val", lesson.get("threshold")))
        if not tag:
            continue
        if lesson_matches(payload, field, op, value):
            return str(tag)
    return None


def size_position(
    *,
    mint: str,
    score: Optional[float],
    free_cash_usd,
    liquidity_usd=None,
    social_pts: float = 0,
    shill_ring: bool = False,
    trades_tonight: int = 0,
    night_loss_usd=0,
    session_start_equity=None,
    already_emitted: bool = False,
    already_held: bool = False,
    passed: bool = True,
    no_buys_tonight: bool = False,
    market_mode: str = "GREEN",
    open_or_waiting: int = 0,
    lesson_tag: Optional[str] = None,
    cfg: SizerConfig = SizerConfig(),
    exposure_usd=None,
    equity_now=None,
) -> Decision:
    """Apply Brain sizing rules. Never picks a coin; caller supplies a passed Analyst candidate."""
    cash = D(free_cash_usd or 0)

    if not passed:
        return _decision(mint=mint, score=score, social_pts=social_pts, cash=cash,
                         reason="not passed", publish=False, skipped=True)

    if already_emitted:
        return _decision(mint=mint, score=score, social_pts=social_pts, cash=cash,
                         reason="already sized", publish=False, skipped=True)

    if already_held:
        return _decision(mint=mint, score=score, social_pts=social_pts, cash=cash,
                         reason="already held", publish=True, skipped=True)

    if no_buys_tonight:
        return _decision(mint=mint, score=score, social_pts=social_pts, cash=cash,
                         reason="no buys tonight (risk guard)", publish=True, skipped=True)

    if trades_tonight >= int(cfg.max_trades_night):
        return _decision(mint=mint, score=score, social_pts=social_pts, cash=cash,
                         reason="max_trades_night", publish=True, skipped=True)

    if lesson_tag:
        return _decision(mint=mint, score=score, social_pts=social_pts, cash=cash,
                         reason=f"lesson: {lesson_tag}", publish=True, skipped=True)

    mode = normalize_market_mode(market_mode)
    slots = int(open_or_waiting or 0)
    quiet_max = int(getattr(cfg, "quiet_max_positions", 1) or 0)
    red_max = int(getattr(cfg, "red_max_positions", 1) or 0)
    if mode == "QUIET" and quiet_max > 0 and slots >= quiet_max:
        return _decision(mint=mint, score=score, social_pts=social_pts, cash=cash,
                         reason="quiet market", publish=True, skipped=True)
    if mode == "RED" and red_max > 0 and slots >= red_max:
        return _decision(mint=mint, score=score, social_pts=social_pts, cash=cash,
                         reason="red mode", publish=True, skipped=True)

    equity = D(session_start_equity) if session_start_equity is not None else cash
    loss = D(night_loss_usd or 0)
    if loss < 0:
        loss = -loss
    if equity > 0 and loss >= equity * D(cfg.night_loss_stop_pct):
        return _decision(mint=mint, score=score, social_pts=social_pts, cash=cash,
                         reason="night loss stop", publish=True, skipped=True)

    if cash <= 0:
        return _decision(mint=mint, score=score, social_pts=social_pts, cash=cash,
                         reason="no free cash", publish=True, skipped=True)

    if score is None:
        return _decision(mint=mint, score=score, social_pts=social_pts, cash=cash,
                         reason="no score", publish=True, skipped=True)

    # Liquidity floor is checked first after reading liquidity (before the 2% cap).
    floor = D(getattr(cfg, "min_pool_liquidity_usd", 0) or 0)
    if floor > 0 and liquidity_usd is None:
        return _decision(mint=mint, score=score, social_pts=social_pts, cash=cash,
                         reason="liquidity unknown", publish=True, skipped=True)
    if floor > 0 and D(liquidity_usd) < floor:
        return _decision(mint=mint, score=score, social_pts=social_pts, cash=cash,
                         reason="liquidity below floor", size=Decimal("0"), pct=Decimal("0"),
                         cap_hit="min_pool_liquidity", publish=True, lock=False, skipped=True)
    if liquidity_usd is None:
        return _decision(mint=mint, score=score, social_pts=social_pts, cash=cash,
                         reason="no liquidity", publish=True, skipped=True)

    if D(cfg.stop_pct) <= 0:
        return _decision(mint=mint, score=score, social_pts=social_pts, cash=cash,
                         reason="bad stop_pct", publish=True, skipped=True)

    sizing_stop = D(cfg.stop_pct)
    assumed = D(getattr(cfg, "sizing_stop_pct", 0) or 0)
    if assumed > sizing_stop:
        sizing_stop = assumed
    raw = cash * D(cfg.risk_per_trade_pct) / sizing_stop
    reasons = []
    if D(score) >= D(cfg.full_size_score):
        sized = raw
        reasons.append("full")
    else:
        sized = raw * D(cfg.below_full_pct)
        reasons.append("below full")
    after_score = sized

    if shill_ring:
        sized = sized * D("0.5")
        reasons.append("shill ring half")
    after_shill = sized

    card_note = None
    if mode == "RED":
        sized = sized * D(getattr(cfg, "red_size_mult", Decimal("0.5")) or 0)
        reasons.append("red mode half")
        card_note = "red mode half"
    after_red = sized

    liq_cap = D(liquidity_usd) * D(cfg.liquidity_cap_pct)
    ticket_cap = D(cfg.max_ticket_usd)
    cap_hit = None
    if sized > liq_cap:
        sized = liq_cap
        cap_hit = "liquidity"
        reasons.append("liquidity cap")
    if sized > ticket_cap:
        sized = ticket_cap
        cap_hit = "max_ticket"
        reasons.append("max ticket cap")
    tier_cap = tier_ticket_cap(liquidity_usd, getattr(cfg, "ticket_tiers", ""))
    if tier_cap is not None and tier_cap < ticket_cap:
        ticket_cap = tier_cap
        if sized > tier_cap:
            sized = tier_cap
            cap_hit = "pool_tier"
            reasons.append("small-pool ticket cap")

    sized = cents(sized)
    # Exposure cap (Trevor 2026-12-22): open-position cost + waiting orders + this size
    # must stay <= max_exposure_pct * current equity. Trim to the room; room < $2 -> skip.
    max_exp = D(getattr(cfg, "max_exposure_pct", 0) or 0)
    if max_exp > 0 and exposure_usd is not None and equity_now is not None:
        room = cents(D(equity_now) * max_exp - D(exposure_usd or 0))
        if room < cents(cfg.min_ticket_usd):
            return _decision(
                mint=mint, score=score, social_pts=social_pts, cash=cash,
                reason=(f"exposure cap: room ${usd_str(max(room, Decimal('0')))} < "
                        f"${usd_str(cfg.min_ticket_usd)} (open+waiting ${usd_str(exposure_usd or 0)} of "
                        f"{pct_str(max_exp * 100)} x equity ${usd_str(equity_now)})"),
                size=Decimal("0"), pct=Decimal("0"),
                cap_hit="exposure", publish=True, lock=False, skipped=True,
                raw_size=raw, after_score=after_score, after_shill=after_shill,
                after_red=after_red, cap_liquidity=liq_cap, cap_ticket=ticket_cap,
            )
        if sized > room:
            sized = room
            cap_hit = "exposure"
            reasons.append("exposure cap")

    if sized < cents(cfg.min_ticket_usd):
        return _decision(
            mint=mint, score=score, social_pts=social_pts, cash=cash,
            reason="under $2", size=Decimal("0"), pct=Decimal("0"),
            cap_hit=cap_hit, publish=True, lock=False, skipped=True,
            raw_size=raw, after_score=after_score, after_shill=after_shill,
            after_red=after_red, cap_liquidity=liq_cap, cap_ticket=ticket_cap,
        )

    pct = (sized / cash * HUNDRED) if cash > 0 else Decimal("0")
    return _decision(
        mint=mint, score=score, social_pts=social_pts, cash=cash,
        reason="; ".join(reasons), size=sized, pct=pct,
        cap_hit=cap_hit, publish=True, lock=True, skipped=False,
        raw_size=raw, after_score=after_score, after_shill=after_shill,
        after_red=after_red, cap_liquidity=liq_cap, cap_ticket=ticket_cap,
        card_note=card_note,
    )
