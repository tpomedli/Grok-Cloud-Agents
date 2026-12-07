"""Offline backtest of the FOMO desk (paper). READ-ONLY w.r.t. the live desk.
Inputs : desk_copy.db (backup copy of ../desk.db), ohlcv_cache.json (public GeckoTerminal 1m candles).
Outputs: results.csv (one row per variant), trades_<tag>.csv for named variants, report.json.
Rules mirror brain_sizer.py / executor.py / risk/risk_guard.py as of 2026-11-28 04:20 CT."""
import sqlite3, json, os, csv, itertools, math, heapq, sys
import datetime as dt
from zoneinfo import ZoneInfo
HERE = os.path.dirname(os.path.abspath(__file__))
CT = ZoneInfo('America/Chicago')

def ep(s):  # iso -> epoch seconds
    return dt.datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()

# ------------------------------------------------------------------ load data
def load():
    c = sqlite3.connect(os.path.join(HERE, 'desk_copy.db'))
    ohlcv = json.load(open(os.path.join(HERE, 'ohlcv_cache.json')))
    emis = {m: ep(t) for m, t in c.execute("select mint, emitted_at from brain_emissions")}
    cands = []
    for bid, p, ts in c.execute("select id,payload,ts from bus where topic='bus.brain' and sender='analyst' order by id"):
        d = json.loads(p)
        sc = d.get('score'); score = sc.get('score') if isinstance(sc, dict) else sc
        cr = c.execute("select liquidity_usd, scanner_liq_usd, raw from candidates where mint=? and pool=?",
                       (d['mint'], d['pool'])).fetchone()
        l5 = next((L.get('data') or {} for L in d.get('layers') or [] if L.get('layer') == 5), {})
        liq = d.get('liquidity_usd') or l5.get('liq_now') or (cr[0] if cr else None)
        scan_liq = d.get('scanner_liq_usd') or (cr[1] if cr else None)
        scan_h1 = None
        if cr and cr[2]:
            try: scan_h1 = (json.loads(cr[2]).get('priceChange') or {}).get('h1')
            except Exception: pass
        t_dec = ep(ts)
        # ---- ticks: (t, price, liq, buys5m, sells5m, src)
        rec = c.execute("select ts, price_usd, liquidity_usd, raw, source from prices where mint=? and price_usd>0 order by ts",
                        (d['mint'],)).fetchall()
        r_all, r_risk = [], []
        for t, pr, lq, raw, src in rec:
            b = s = None
            if raw:
                try:
                    tx = (json.loads(raw).get('txns') or {}).get('m5') or {}
                    b, s = tx.get('buys'), tx.get('sells')
                except Exception: pass
            x = (ep(t), pr, lq, b, s, 'rec')
            r_all.append(x)
            if src == 'risk': r_risk.append(x)
        rec_start = r_all[0][0] if r_all else float('inf')
        o_close, o_olhc = [], []
        cl = ohlcv.get(d['pool']) or []
        prev_close = None; prev_t = None
        for k in cl:
            t0, o, h, l, cc = k[0], k[1], k[2], k[3], k[4]
            if prev_t is not None:  # forward-fill silent minutes (no trades = price unchanged)
                tt = prev_t + 60
                while tt < t0 and tt < prev_t + 6 * 3600:
                    o_close.append((tt + 59, prev_close, None, None, None, 'ffill'))
                    o_olhc.append((tt + 59, prev_close, None, None, None, 'ffill'))
                    tt += 60
            # 60 s sampler sees the close; intrabar view orders open, low, high, close (stop before TP)
            o_close.append((t0 + 59, cc, None, None, None, 'ohlcv'))
            for off, px in ((0, o), (15, l), (30, h), (45, cc)):
                o_olhc.append((t0 + off, px, None, None, None, 'ohlcv'))
            prev_close, prev_t = cc, t0
        def merge(oh, rc):
            if not rc: return oh
            return [x for x in oh if x[0] < rc[0][0]] + rc
        tick_sets = {('desk', 'gap'): merge(o_close, r_risk or r_all), ('desk', 'stop'): merge(o_olhc, r_all),
                     ('chain', 'gap'): o_close, ('chain', 'stop'): o_olhc,
                     # Executor reads the latest row from ANY source (Scanner + Risk); Risk exits read only its own polls
                     ('desk', 'gap', 'entry'): merge(o_close, r_all), ('desk', 'stop', 'entry'): merge(o_olhc, r_all),
                     ('chain', 'gap', 'entry'): o_close, ('chain', 'stop', 'entry'): o_olhc}
        ticks = tick_sets[('desk', 'stop')]
        before = [x for x in ticks if x[0] <= t_dec]
        p_dec = d.get('price_usd') or (before[-1][1] if before else None)
        h1 = None
        if before and p_dec:
            back = [x for x in o_olhc if x[0] >= t_dec - 3600]
            if back and back[0][0] < t_dec - 120:
                h1 = (p_dec / back[0][1] - 1) * 100
        if h1 is None: h1 = scan_h1
        cands.append(dict(bus_id=bid, symbol=d.get('symbol'), mint=d['mint'], pool=d['pool'], t_dec=t_dec,
                          t_recv=emis.get(d['mint'], t_dec + 1), emitted=d['mint'] in emis,
                          passed=bool(d.get('pass')), score=float(score or 0),
                          shill=(d.get('size_multiplier') is not None and float(d['size_multiplier']) <= 0.5),
                          liq=liq, scan_liq=scan_liq, analyst_liq=d.get('liquidity_usd'), p_dec=p_dec,
                          analyst_price=d.get('price_usd'), h1=h1, ticks=ticks, tick_sets=tick_sets,
                          n_rec=len(r_all), n_ohlcv=len(cl), reason=d.get('reason')))
    return cands

# ------------------------------------------------------------------ sizing (brain_sizer.py)
def size_ticket(free_cash, cand, v):
    liq = cand['liq']
    if liq is None or liq < v['floor']: return 0.0, 'floor'
    raw = free_cash * 0.03 / 0.22
    s = raw if cand['score'] >= v['full_score'] else raw * 0.5
    if cand['shill']: s *= 0.5
    cap = 'none'
    if s > liq * 0.02: s, cap = liq * 0.02, 'liq2pct'
    tcap = 150.0
    if v['tiers']:
        tcap = 30.0 if liq < 20000 else 60.0 if liq < 50000 else 150.0
    if s > tcap: s, cap = tcap, 'ticket'
    s = round(s, 2)
    if s < 2: return 0.0, 'under $2'
    return s, cap

# ------------------------------------------------------------------ entry (executor.py dip rule) -> (t, price) or (None, reason)
def sustained_high(rows, hold_s=120, max_gap=30):
    best = None
    n = len(rows)
    for i in range(n):
        ti = rows[i][0]; j = i
        while j > 0 and ti - rows[j - 1][0] <= hold_s: j -= 1
        win = rows[j:i + 1]
        if ti - win[0][0] < hold_s - max_gap: continue
        if any(win[k + 1][0] - win[k][0] > max_gap for k in range(len(win) - 1)): continue
        lvl = min(p for _, p in win)
        best = lvl if best is None else max(best, lvl)
    return best

ENTRY_CACHE = {}
HOLD_SINCE = ep('2026-11-26T13:58:24Z')
def entry(cand, v):
    key = (cand['bus_id'], v['entry'], v['max_age'], v['slip'], v['src'], v['fill'])
    if key in ENTRY_CACHE: return ENTRY_CACHE[key]
    ticks = cand['tick_sets'][(v['src'], v['fill'], 'entry')]; t0 = cand['t_recv']; ap = cand['analyst_price'] or cand['p_dec']
    deadline = t0 + 30 * 60
    if v['max_age']: deadline = min(deadline, cand['t_dec'] + v['max_age'] * 60)
    res = (None, 'no data')
    if v['entry'] in ('instant_analyst', 'market_1m'):
        if v['max_age'] and t0 - cand['t_dec'] > v['max_age'] * 60:
            res = (None, 'pass too old')
        elif v['entry'] == 'instant_analyst' and ap:
            res = (max(t0, cand['t_dec']), ap * (1 + v['slip']))
        else:
            nxt = [x for x in ticks if x[0] >= t0 + 60]
            if nxt and nxt[0][0] <= deadline: res = (nxt[0][0], nxt[0][1] * (1 + v['slip']))
    else:  # dip_live / dip_new / dip_asrun  (dip_new adds Trevor's 4:18 AM CT "fell >=15% vs Analyst" + liq -10% re-checks)
        res = (None, 'no dip')
        win = [x for x in ticks if t0 <= x[0] <= deadline]  # live: prices only recorded from Brain emission on
        gap = 30 if any(x[5] == 'rec' for x in win) else 65
        for i, x in enumerate(win):
            t, px, lq, b, s, src = x
            if t < t0: continue
            rows = [(y[0], y[1]) for y in win[:i + 1] if y[0] >= t - 600]
            hold = 0 if (v['entry'] == 'dip_asrun' and t < HOLD_SINCE) else 120  # spike filter went live 11-26 07:58 CT
            h10 = sustained_high(rows, hold, gap)
            if not h10: continue
            drop = 1 - px / h10
            if drop > 0.35: res = (None, 'crash'); break
            if px < h10 * 0.85:
                if b is not None and s is not None and s > 1.5 * b: continue
                # re-checks
                if ap and px / ap - 1 > 0.15: res = (None, 'ran before click'); break
                if lq is not None and cand['scan_liq'] and lq / cand['scan_liq'] - 1 < -0.20: res = (None, 'liquidity dropping'); break
                if v['entry'] == 'dip_new':
                    if ap and px <= ap * 0.85: res = (None, 'fell >=15% vs Analyst'); break
                    if lq is not None and cand['analyst_liq'] and lq <= cand['analyst_liq'] * 0.9: res = (None, 'liq -10% vs Analyst'); break
                res = (t + 30, px * (1 + v['slip'])); break  # ~30 s click latency, fill at the dip tick price
    ENTRY_CACHE[key] = res
    return res

# ------------------------------------------------------------------ exits (risk_guard.py + executor TP/trail)
TP = {  # name: (tp_multiple, tp_fraction, trail_pct)   trail arms only after the TP fires
    'live_50at2x_trail40': (2.0, 0.5, 0.40),
    'none': (None, 0, None),
    '50at1.5x_trail30': (1.5, 0.5, 0.30),
    '100at1.5x': (1.5, 1.0, None),
    '100at1.3x': (1.3, 1.0, None),
    '50at1.3x_trail25': (1.3, 0.5, 0.25),
}
EXIT_CACHE = {}
def exits(cand, t_e, p_e, v):
    """-> list of (t, fraction_of_original_qty, price, reason)."""
    key = (cand['bus_id'], t_e, p_e, v['stop'], v['fill'], v['tp'], v['dead'], v['latency'], v['src'], v.get('tp_cap'))
    if key in EXIT_CACHE: return EXIT_CACHE[key]
    tpm, tpf, trail = TP[v['tp']]
    stop_line = p_e * (1 - v['stop'])
    left = 1.0; out = []; peak = p_e; tp_done = False; prev_liq = None; prev_px = p_e
    ticks = [x for x in cand['tick_sets'][(v['src'], v['fill'])] if x[0] > t_e]
    def fill_at(t_trig, trig_px, level):
        if v['fill'] == 'stop' and level is not None and prev_px > level:
            return t_trig, level  # optimistic: fills exactly at the line
        tt = t_trig + v['latency']
        nxt = next((y for y in ticks if y[0] >= tt), None)
        return (nxt[0], nxt[1]) if (nxt and v['latency']) else (t_trig, trig_px)
    for t, px, lq, b, s, src in ticks:
        peak = max(peak, px)
        reason = level = None
        if px <= stop_line: reason, level = 'stop', stop_line
        elif lq is not None and (lq <= 0 or (prev_liq and lq < prev_liq * 0.2)): reason = 'pulled'
        elif v['dead'] and t - t_e >= v['dead'] * 3600 and px < p_e * 1.05: reason = 'dead money'
        elif tp_done and trail and px <= peak * (1 - trail): reason, level = 'trail', peak * (1 - trail)
        if reason:
            ft, fp = fill_at(t, px, level)
            out.append((ft, left, fp, reason)); left = 0; break
        if tpm and not tp_done and px >= p_e * tpm:
            ft, fp = (t, p_e * tpm) if (v['fill'] == 'stop' or v.get('tp_cap')) else (t, px)
            out.append((ft, tpf, fp, 'tp')); left -= tpf; tp_done = True
            if left <= 1e-9: break
        if lq is not None: prev_liq = lq
        prev_px = px
    if left > 1e-9:
        last = ticks[-1] if ticks else (t_e, p_e)
        out.append((last[0], left, last[1], 'open@end(mark)'))
    EXIT_CACHE[key] = out
    return out

# ------------------------------------------------------------------ portfolio sim
def night_key(t):
    d = dt.datetime.fromtimestamp(t, CT)
    return (d - dt.timedelta(hours=12)).date().isoformat()

def simulate(cands, v, want_trades=False):
    cash = 1000.0; reserved = {}; openpos = {}; trades = []
    ev = []
    pool = [c for c in cands if (c['passed'] or v['universe'] == 'all')]
    for c in pool: heapq.heappush(ev, (c['t_recv'], 0, c['bus_id'], 'recv', c))
    night = {}; equity_curve = [(0, 1000.0)]
    def nstate(t):
        k = night_key(t)
        if k not in night:
            night[k] = dict(trades=0, pnl=0.0, start_eq=cash + sum(reserved.values()) + sum(p['cost'] for p in openpos.values()))
        return night[k]
    while ev:
        t, pri, bid, kind, obj = heapq.heappop(ev)
        if kind == 'recv':
            c = obj
            if v['chase'] and c['h1'] is not None and c['h1'] > v['chase']: continue
            ns = nstate(t)
            if ns['trades'] >= 8 or ns['pnl'] <= -0.10 * ns['start_eq']: continue
            if c['mint'] in openpos: continue
            free = cash - sum(reserved.values())
            size, cap = size_ticket(free, c, v)
            if size <= 0 or size > free: continue
            te, pe = entry(c, v)
            if te is None: continue
            ns['trades'] += 1
            reserved[bid] = size
            heapq.heappush(ev, (te, 1, bid, 'buy', (c, size, pe, cap)))
        elif kind == 'buy':
            c, size, pe, cap = obj
            reserved.pop(bid, None)
            cost = size * (1 + v['fee']); cash -= cost
            qty = size / pe
            pos = dict(c=c, size=size, cost=cost, qty=qty, pe=pe, te=t, cap=cap, proceeds=0.0, legs=[])
            openpos[c['mint']] = pos
            for (tx, frac, px, why) in exits(c, t, pe, v):
                heapq.heappush(ev, (tx, 2, bid, 'sell', (c['mint'], frac, px, why)))
        elif kind == 'sell':
            mint, frac, px, why = obj
            pos = openpos.get(mint)
            if not pos: continue
            proceeds = pos['qty'] * frac * px * (1 - v['fee'])
            cash += proceeds; pos['proceeds'] += proceeds; pos['legs'].append((t, frac, px, why))
            if abs(sum(l[1] for l in pos['legs']) - 1) < 1e-9:
                pnl = pos['proceeds'] - pos['cost']
                nstate(pos['te'])['pnl'] += pnl if night_key(pos['te']) == night_key(t) else 0
                if night_key(pos['te']) != night_key(t): nstate(t)['pnl'] += pnl
                c = pos['c']
                trades.append(dict(symbol=c['symbol'], passed=c['passed'], score=c['score'], liq=round(c['liq'] or 0),
                                   h1=None if c['h1'] is None else round(c['h1'], 1), pass_age_min=round((pos['te'] - c['t_dec']) / 60, 1),
                                   entry_ct=dt.datetime.fromtimestamp(pos['te'], CT).strftime('%m-%d %H:%M'),
                                   size=pos['size'], cap=pos['cap'], entry_px=pos['pe'],
                                   entry_vs_analyst_pct=round((pos['pe'] / (c['analyst_price'] or c['p_dec']) - 1) * 100, 1) if (c['analyst_price'] or c['p_dec']) else None,
                                   exit=';'.join(f"{l[3]}@{(l[2] / pos['pe'] - 1) * 100:+.0f}%" for l in pos['legs']),
                                   hold_min=round((t - pos['te']) / 60, 1), pnl=round(pnl, 2),
                                   data=('rec' if c['n_rec'] else 'ohlcv') if v['src'] == 'desk' else 'ohlcv'))
                del openpos[mint]
                equity_curve.append((t, cash + sum(p['cost'] for p in openpos.values()) + sum(reserved.values())))
    eq = [e for _, e in equity_curve]
    peak = eq[0]; mdd = 0
    for e in eq:
        peak = max(peak, e); mdd = max(mdd, (peak - e) / peak)
    pnls = [x['pnl'] for x in trades]
    tot = sum(pnls)
    best = max(pnls) if pnls else 0
    res = dict(trades=len(trades), wins=sum(1 for p in pnls if p > 0),
               win_rate=round(100 * sum(1 for p in pnls if p > 0) / len(pnls), 1) if pnls else 0,
               total_pnl=round(tot, 2), max_dd_pct=round(100 * mdd, 1), end_cash=round(cash, 2),
               best_trade=round(best, 2), pnl_ex_best=round(tot - best, 2) if pnls else 0,
               pnl_ex_best2=round(tot - sum(sorted(pnls)[-2:]), 2) if pnls else 0,
               best_coin=max(trades, key=lambda x: x['pnl'])['symbol'] if trades else '')
    return (res, trades, equity_curve) if want_trades == 'curve' else (res, trades) if want_trades else res

GRID = dict(
    universe=['passed', 'all'],
    entry=['dip_live', 'dip_new', 'instant_analyst', 'market_1m'],
    slip=[0.0, 0.05],
    fee=[0.0, 0.02],
    tiers=[True, False],
    floor=[10000, 25000],
    full_score=[80, 90],
    max_age=[None, 10],
    chase=[None, 50],
    stop=[0.15, 0.22, 0.25, 0.35],
    fill=['gap', 'stop'],
    tp=list(TP),
    dead=[3, 1, 0.5],
    latency=[0],
    src=['desk', 'chain'],
)
LIVE = dict(universe='passed', entry='dip_new', slip=0.0, fee=0.0, tiers=True, floor=10000, full_score=80,
            max_age=None, chase=None, stop=0.22, fill='gap', tp='live_50at2x_trail40', dead=3, latency=0, src='desk')
LIVE_PRE418 = dict(LIVE, entry='dip_asrun', tiers=False)  # rules the 4 real fills ran under

def vtag(v): return '|'.join(f"{k}={v[k]}" for k in GRID)

if __name__ == '__main__':
    cands = load()
    print('candidates', len(cands), 'passed', sum(c['passed'] for c in cands))
    keys = list(GRID)
    rows = []
    combos = list(itertools.product(*[GRID[k] for k in keys]))
    print('variants', len(combos), flush=True)
    for i, vals in enumerate(combos):
        v = dict(zip(keys, vals))
        r = simulate(cands, v)
        rows.append({**v, **r})
        if i % 20000 == 0: print(i, flush=True)
    with open(os.path.join(HERE, 'results.csv'), 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)
    print('done')
