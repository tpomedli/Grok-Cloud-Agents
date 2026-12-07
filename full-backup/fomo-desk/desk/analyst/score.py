"""Score exactly per the user's spec. Pure functions."""
import math


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def rnd(x):
    """round half up (Python's round() is banker's rounding)."""
    return int(math.floor(x + 0.5))


def compute_score(*, volume_h1, price_change_h1,
                  unique_buys=None, unique_sells=None, buys_h1=None,
                  unique_buys_5m=None, unique_sells_5m=None, buys_m5=None, sells_m5=None,
                  bundled_count=0, curve_fill_s=None, fresh_ratio=None, social=None):
    alive = clamp((volume_h1 or 0) / 25000, 0, 1)

    penalties = []
    if unique_buys is not None:
        organic = clamp(unique_buys / 80, 0, 1)
        organic_src = "tokenDetails"
    else:
        organic = clamp((buys_h1 or 0) / 150, 0, 1)
        organic_src = "dexscreener_fallback"
    if unique_buys is not None and unique_sells is not None and unique_sells > unique_buys:
        organic *= 0.5; penalties.append("sells>buys")
    if bundled_count >= 3:
        organic *= 0.5; penalties.append("bundled3+")
    if curve_fill_s is not None and curve_fill_s < 600:
        organic *= 0.5; penalties.append("curve<10m")
    if fresh_ratio is not None and fresh_ratio >= 0.5:
        organic *= 0.5; penalties.append("fresh>=50%")

    if unique_buys_5m is not None and unique_sells_5m is not None:
        b5, s5, flush_src = unique_buys_5m, unique_sells_5m, "tokenDetails"
    else:
        b5, s5, flush_src = buys_m5 or 0, sells_m5 or 0, "dexscreener_m5"
    if s5 <= b5:
        flush = 1.0
    elif s5 <= 1.5 * b5:
        flush = 0.5
    else:
        flush = 0.0

    chase = clamp((price_change_h1 or 0) / 200, 0, 1)
    core = alive + organic + flush + (1 - chase)
    w = 0.5 if social is not None else 0.0  # spec: "w=0.5 if social else 0"
    base = rnd(100 * core / 4)
    score = rnd(100 * core / 4 + w * (social or 0))
    return {"score": score, "social_pts": score - base, "core": round(core, 4),
            "alive": round(alive, 4), "organic": round(organic, 4), "flush": flush,
            "chase": round(chase, 4), "social": social, "w": w,
            "penalties": penalties, "sources": {"organic": organic_src, "flush": flush_src}}


def passes(score, threshold, layers_green):
    return threshold is not None and layers_green and score >= threshold


def _fmt_chase_pct(x):
    x = float(x)
    if x == int(x):
        return str(int(x))
    return f"{x:.1f}"


def eval_chase_cap(price_change_h1, cap_pct=50.0):
    """Hard reject if DexScreener priceChange.h1 is present and strictly above cap.

    Missing/None h1 is not a reject (keeps pre-cap behaviour: score treats it as 0).
    Returns (ok, reason_or_None). reason looks like 'chase h1 +51% > 50%'.
    """
    if price_change_h1 is None or cap_pct is None:
        return True, None
    try:
        h1 = float(price_change_h1)
        cap = float(cap_pct)
    except (TypeError, ValueError):
        return True, None
    if h1 > cap:
        sign = f"{h1:+.0f}" if h1 == int(h1) else f"{h1:+.1f}"
        return False, f"chase h1 {sign}% > {_fmt_chase_pct(cap)}%"
    return True, None
