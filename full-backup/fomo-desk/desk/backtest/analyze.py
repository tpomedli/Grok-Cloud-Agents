"""Rank backtest variants, robustness checks, one-at-a-time table, charts. Run with venv-bt/bin/python."""
import csv, json, os, sys, datetime as dt
from collections import Counter, defaultdict
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import backtest as B
import matplotlib; matplotlib.use('Agg')
import matplotlib.pyplot as plt, matplotlib.dates as mdates
CH = os.path.join(HERE, 'charts'); os.makedirs(CH, exist_ok=True)
cands = B.load()
rows = list(csv.DictReader(open(os.path.join(HERE, 'results.csv'))))
for r in rows:
    for k in ('trades', 'wins'): r[k] = int(r[k])
    for k in ('win_rate', 'total_pnl', 'max_dd_pct', 'end_cash', 'best_trade', 'pnl_ex_best', 'pnl_ex_best2'): r[k] = float(r[k])
out = {}
def short(r):
    keys = ['universe', 'entry', 'slip', 'fee', 'tiers', 'floor', 'full_score', 'max_age', 'chase', 'stop', 'fill', 'tp', 'dead', 'src']
    return ' '.join(f"{k}={r[k]}" for k in keys)
# ---- coverage
ts = [c['t_dec'] for c in cands]
cov = dict(candidates=len(cands), passed=sum(c['passed'] for c in cands), rejected=sum(not c['passed'] for c in cands),
           first_ct=dt.datetime.fromtimestamp(min(ts), B.CT).isoformat(), last_ct=dt.datetime.fromtimestamp(max(ts), B.CT).isoformat(),
           with_desk_prices=sum(1 for c in cands if c['n_rec']), with_ohlcv=sum(1 for c in cands if c['n_ohlcv']),
           ohlcv_candles_median=sorted(c['n_ohlcv'] for c in cands)[len(cands) // 2],
           no_or_tiny_ohlcv=[c['symbol'] for c in cands if c['n_ohlcv'] < 30])
out['coverage'] = cov
# ---- grid stats
real = [r for r in rows if r['fill'] == 'gap']
out['grid'] = dict(variants=len(rows), profitable=sum(r['total_pnl'] > 0 for r in rows),
                   realistic_gapfill=len(real), realistic_profitable=sum(r['total_pnl'] > 0 for r in real),
                   realistic_profitable_ex_best=sum(r['total_pnl'] > 0 and r['pnl_ex_best'] > 0 for r in real),
                   realistic_profitable_ex_best2=sum(r['total_pnl'] > 0 and r['pnl_ex_best2'] > 0 for r in real),
                   realistic_prof_5plus_trades=sum(r['total_pnl'] > 0 and r['trades'] >= 5 for r in real),
                   best_coin_in_profitable=Counter(r['best_coin'] for r in real if r['total_pnl'] > 0).most_common(6))
# per-dimension: share profitable & median pnl (realistic)
dim = {}
for k in B.GRID:
    if k in ('latency', 'fill'): continue
    g = defaultdict(list)
    for r in real: g[r[k]].append(r['total_pnl'])
    dim[k] = {val: dict(n=len(v), pct_profitable=round(100 * sum(x > 0 for x in v) / len(v), 1),
                        median_pnl=round(sorted(v)[len(v) // 2], 2), mean_pnl=round(sum(v) / len(v), 2)) for val, v in g.items()}
out['by_dimension_realistic'] = dim
# ---- top lists
def top(lst, n=15): return sorted(lst, key=lambda r: -r['total_pnl'])[:n]
cols = ['trades', 'wins', 'win_rate', 'total_pnl', 'max_dd_pct', 'end_cash', 'best_coin', 'best_trade', 'pnl_ex_best', 'pnl_ex_best2']
out['top_realistic'] = [dict(variant=short(r), **{c: r[c] for c in cols}) for r in top(real)]
robust = [r for r in real if r['trades'] >= 5 and r['pnl_ex_best'] > 0]
out['top_robustish'] = [dict(variant=short(r), **{c: r[c] for c in cols}) for r in top(robust)]
out['top_optimistic_stopfill'] = [dict(variant=short(r), **{c: r[c] for c in cols}) for r in top([r for r in rows if r['fill'] == 'stop'], 5)]
# ---- named one-at-a-time variants off the current rules (LIVE)
def V(**kw): return dict(B.LIVE, **kw)
named = [
    ('AS RUN (pre-4:18 rules, real 4 fills)', B.LIVE_PRE418),
    ('CURRENT rules (tiers + new -15% recheck)', B.LIVE),
    ('current, old rechecks (no -15% vs Analyst)', V(entry='dip_live')),
    ('current, tiers OFF', V(tiers=False)),
    ('current, old rechecks, tiers OFF', V(entry='dip_live', tiers=False)),
    ('old rechecks, floor $25k', V(entry='dip_live', floor=25000)),
    ('old rechecks, full size at 90', V(entry='dip_live', full_score=90)),
    ('old rechecks, max pass age 10m', V(entry='dip_live', max_age=10)),
    ('old rechecks, chase cap h1>50%', V(entry='dip_live', chase=50)),
    ('old rechecks, age 10m + chase 50%', V(entry='dip_live', max_age=10, chase=50)),
    ('instant buy @ Analyst price', V(entry='instant_analyst')),
    ('instant buy @ Analyst +5% slip', V(entry='instant_analyst', slip=0.05)),
    ('market buy 1 min after pass', V(entry='market_1m')),
    ('market 1m, +5% slip, 2%/side fees', V(entry='market_1m', slip=0.05, fee=0.02)),
    ('old rechecks, stop -15%', V(entry='dip_live', stop=0.15)),
    ('old rechecks, stop -25%', V(entry='dip_live', stop=0.25)),
    ('old rechecks, stop -35%', V(entry='dip_live', stop=0.35)),
    ('old rechecks, stop fills AT stop (optimistic)', V(entry='dip_live', fill='stop')),
    ('old rechecks, on-chain 1m prices', V(entry='dip_live', src='chain')),
    ('old rechecks, TP none', V(entry='dip_live', tp='none')),
    ('old rechecks, TP 100% @1.3x', V(entry='dip_live', tp='100at1.3x')),
    ('old rechecks, TP 50%@1.5x trail 30', V(entry='dip_live', tp='50at1.5x_trail30')),
    ('old rechecks, dead money 1h', V(entry='dip_live', dead=1)),
    ('old rechecks, dead money 30m', V(entry='dip_live', dead=0.5)),
    ('ALL scored coins, old rechecks', V(entry='dip_live', universe='all')),
    ('ALL scored coins, market 1m', V(entry='market_1m', universe='all')),
    ('ALL scored, instant @ Analyst', V(entry='instant_analyst', universe='all')),
    ('passed, instant @ Analyst, tiers off', V(entry='instant_analyst', tiers=False)),
]
TOP = dict(universe='all', entry='market_1m', slip=0.0, fee=0.0, tiers=False, floor=10000, full_score=80, max_age=None,
           chase=None, stop=0.15, fill='gap', tp='100at1.5x', dead=0.5, latency=0, src='chain')
BESTP = dict(TOP, universe='passed', max_age=10, chase=50, dead=3)
extra = [
    ('GRID #1: all scored, market 1m, stop 15%, TP 100%@1.5x, dead 30m, on-chain feed, no tiers', TOP),
    ('#1 but TP fills AT +50% target (no overshoot)', dict(TOP, tp_cap=True)),
    ('#1, TP at target, +5% slip, 2%/side fees', dict(TOP, tp_cap=True, slip=0.05, fee=0.02)),
    ('#1, TP at target, desk DexScreener feed', dict(TOP, tp_cap=True, src='desk')),
    ('#1, TP at target, tiers ON', dict(TOP, tp_cap=True, tiers=True)),
    ('#1, TP at target, passed coins only', dict(TOP, tp_cap=True, universe='passed')),
    ('#1, TP at target, passed only, desk feed', dict(TOP, tp_cap=True, universe='passed', src='desk')),
    ('#1, intrabar wicks (low before high)', dict(TOP, fill='stop')),
    ('best passed-only: +age10m +chase50, TP at target', dict(BESTP, tp_cap=True)),
]
named = named + extra
nres = []
for name, v in named:
    r, tr, eq = B.simulate(cands, v, 'curve')
    nres.append((name, v, r, tr, eq))
out['named'] = [dict(name=n, **r, trade_list=[f"{t['symbol']} {t['pnl']:+.2f} ({t['exit']})" for t in tr]) for n, v, r, tr, eq in nres]
# real-size replay of the 4 real fills
real_sizes = {'Elonmas': 100.0, 'Riku': 95.45, 'DIH': 120.76, 'Air': 111.57}
r, tr = B.simulate(cands, B.LIVE_PRE418, True)
rep = []
for t in tr:
    ret = t['pnl'] / t['size']
    rep.append(dict(symbol=t['symbol'], sim_return_pct=round(100 * ret, 1), pnl_at_real_size=round(real_sizes[t['symbol']] * ret, 2)))
out['reproduction'] = dict(trades=rep, total_at_real_sizes=round(sum(x['pnl_at_real_size'] for x in rep), 2), real_total=-273.60)
# named-variant trade CSV
with open(os.path.join(HERE, 'trades_named.csv'), 'w', newline='') as f:
    w = None
    for n, v, r, tr, eq in nres:
        for t in tr:
            d = dict(variant=n, **t)
            if w is None: w = csv.DictWriter(f, fieldnames=list(d)); w.writeheader()
            w.writerow(d)
json.dump(out, open(os.path.join(HERE, 'report.json'), 'w'), indent=1, default=str)

# ================= charts
CTZ = B.CT
def curve_xy(eq, start):
    xs = [dt.datetime.fromtimestamp(start, CTZ)] + [dt.datetime.fromtimestamp(t, CTZ) for t, _ in eq[1:]]
    ys = [e for _, e in eq]
    xs.append(dt.datetime.fromtimestamp(max(c['t_dec'] for c in cands) + 3600, CTZ)); ys.append(ys[-1])
    return xs, ys
start = min(c['t_dec'] for c in cands)
# (1) equity curves
fig, ax = plt.subplots(figsize=(13, 7))
show = ['AS RUN (pre-4:18 rules, real 4 fills)', 'CURRENT rules (tiers + new -15% recheck)', 'current, old rechecks (no -15% vs Analyst)',
        extra[0][0], extra[1][0], extra[2][0], extra[3][0], extra[8][0]]
for n in show:
    nn = next(x for x in nres if x[0] == n)
    xs, ys = curve_xy(nn[4], start)
    sty = dict(lw=2.4) if n in show[:3] else dict(lw=1.5, ls='--')
    ax.step(xs, ys, where='post', label=f"{n}: {nn[2]['trades']} trades, {'+' if nn[2]['total_pnl'] >= 0 else '-'}${abs(nn[2]['total_pnl']):.0f}", **sty)
ax.axhline(1000, color='grey', lw=0.8, ls=':')
ax.set_title('FOMO desk backtest: paper equity from $1,000 (60 s sampled fills, Nov 26-28)')
ax.set_ylabel('Equity, USD (cash + cost of open)'); ax.set_xlabel('Time (America/Chicago)')
ax.xaxis.set_major_formatter(mdates.DateFormatter('%m-%d %H:%M', tz=CTZ))
ax.legend(fontsize=7.5, loc='upper left'); ax.grid(alpha=0.3); fig.autofmt_xdate(); fig.tight_layout()
fig.savefig(os.path.join(CH, '1_equity_curves.png'), dpi=130); plt.close(fig)
# (2) ranked P&L bars for named variants
srt = sorted(nres, key=lambda x: x[2]['total_pnl'])
fig, ax = plt.subplots(figsize=(12, 13))
vals = [x[2]['total_pnl'] for x in srt]
ax.barh([f"{x[0]}  [{x[2]['trades']} tr]" for x in srt], vals, color=['#2a9d55' if v > 0 else '#c0392b' for v in vals])
for i, v in enumerate(vals): ax.text(v + (3 if v >= 0 else -3), i, f"{'+' if v >= 0 else '-'}${abs(v):.0f}", va='center', ha='left' if v >= 0 else 'right', fontsize=8)
ax.axvline(0, color='k', lw=0.8); ax.set_xlabel('Total P&L from $1,000 (USD)')
ax.set_title('Backtest P&L by variant, ranked\n[n tr] = trades taken; AS RUN uses sim sizing (real was -$273.60)', fontsize=10)
ax.tick_params(axis='y', labelsize=8); ax.grid(axis='x', alpha=0.3); fig.tight_layout()
fig.savefig(os.path.join(CH, '2_pnl_by_variant.png'), dpi=130); plt.close(fig)
# (3) per-trade paths for the 4 real fills
fills = {'Elonmas': ('2026-11-26T12:58:20Z', 1.638e-4, '2026-11-26T13:19:02Z', 1.268e-4),
         'Riku': ('2026-11-26T13:13:50Z', 3.995e-05, '2026-11-26T13:16:11Z', 1.504e-06),
         'DIH': ('2026-11-27T13:13:43Z', 3.509e-05, '2026-11-27T13:20:46Z', 1.551e-05),
         'Air': ('2026-11-28T06:47:49Z', 3.968e-05, '2026-11-28T06:51:33Z', 7.043e-06)}
fig, axs = plt.subplots(2, 2, figsize=(13, 9))
for ax, (sym, (te, pe, tx, px)) in zip(axs.flat, fills.items()):
    c = next(x for x in cands if x['symbol'] == sym)
    t0, t1 = B.ep(te), B.ep(tx)
    lo, hi = t0 - 10 * 60, max(t1, t0) + 25 * 60
    for key, lab, sty in ((('desk', 'gap'), 'Risk feed (DexScreener, what the desk saw)', dict(lw=1.6)),
                          (('chain', 'stop'), 'On-chain 1-min candles (open/low/high/close)', dict(lw=0.9, alpha=0.7))):
        pts = [(x[0], x[1]) for x in c['tick_sets'][key] if lo <= x[0] <= hi]
        ax.plot([(t - t0) / 60 for t, _ in pts], [(p / pe - 1) * 100 for _, p in pts], label=lab, **sty)
    ax.axhline(-25, color='red', ls='--', lw=1, label='-25% stop')
    ax.axhline(-22, color='orange', ls=':', lw=1, label='-22% live fire line')
    ax.axhline(0, color='grey', lw=0.6)
    ax.scatter([0], [0], color='green', zorder=5, s=60, label='entry (paper fill)')
    ax.scatter([(t1 - t0) / 60], [(px / pe - 1) * 100], color='black', marker='x', zorder=5, s=70, label=f'exit {(px / pe - 1) * 100:+.0f}%')
    ax.set_title(f"{sym}: entry {dt.datetime.fromtimestamp(t0, CTZ).strftime('%m-%d %H:%M')} CT, exit {(px / pe - 1) * 100:+.0f}% after {(t1 - t0) / 60:.1f} min")
    ax.set_xlabel('Minutes from entry'); ax.set_ylabel('% from entry'); ax.set_ylim(-100, 80); ax.grid(alpha=0.3)
    ax.legend(fontsize=7, loc='upper right')
fig.suptitle('The 4 real paper fills: price path vs stop', fontsize=13); fig.tight_layout()
fig.savefig(os.path.join(CH, '3_real_fill_paths.png'), dpi=130); plt.close(fig)
json.dump(out, open(os.path.join(HERE, 'report.json'), 'w'), indent=1, default=str)
print(json.dumps({k: out[k] for k in ('coverage', 'grid', 'reproduction')}, indent=1, default=str))
