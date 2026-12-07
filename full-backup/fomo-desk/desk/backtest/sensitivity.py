"""Sensitivity of the best realistic variant: flip one dimension at a time."""
import sys, os, json, csv
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import backtest as B
cands = B.load()
TOP = dict(universe='all', entry='market_1m', slip=0.0, fee=0.0, tiers=False, floor=10000, full_score=80, max_age=None,
           chase=None, stop=0.15, fill='gap', tp='100at1.5x', dead=0.5, latency=0, src='chain')
out = []
def run(name, v, show=False):
    r, tr = B.simulate(cands, v, True)
    p_pnl = sum(t['pnl'] for t in tr if t['passed']); r_pnl = sum(t['pnl'] for t in tr if not t['passed'])
    out.append(dict(name=name, **r, passed_trades=sum(t['passed'] for t in tr), passed_pnl=round(p_pnl, 2), rejected_pnl=round(r_pnl, 2)))
    print(f"{name:42} tr={r['trades']:2} wr={r['win_rate']:5} pnl={r['total_pnl']:8} dd={r['max_dd_pct']:4} exbest={r['pnl_ex_best']:8} ex2={r['pnl_ex_best2']:8} passedPnL={p_pnl:7.2f} rejPnL={r_pnl:7.2f}")
    if show:
        for t in tr: print('    ', t['symbol'], 'P' if t['passed'] else '-', t['score'], t['liq'], t['entry_ct'], t['size'], t['exit'], t['hold_min'], t['pnl'])
    return tr
run('TOP', TOP, True)
for k, alts in [('src', ['desk']), ('fill', ['stop']), ('universe', ['passed']), ('tiers', [True]), ('fee', [0.02]), ('slip', [0.05]),
                ('stop', [0.22, 0.25]), ('tp', ['live_50at2x_trail40', '50at1.5x_trail30', '100at1.3x', 'none']), ('dead', [3]),
                ('floor', [25000]), ('entry', ['instant_analyst', 'dip_live']), ('chase', [50]), ('max_age', [10])]:
    for a in alts: run(f"TOP but {k}={a}", dict(TOP, **{k: a}))
run('TOP but fee 2% + slip 5%', dict(TOP, fee=0.02, slip=0.05))
run('TOP but desk feed + fee2% + slip5%', dict(TOP, fee=0.02, slip=0.05, src='desk'))
run('TOP, passed only, desk feed', dict(TOP, universe='passed', src='desk'), True)
run('TOP, tiers on', dict(TOP, tiers=True), False)
# split by day: first half vs second half of the sample (time robustness)
mid = sorted(c['t_dec'] for c in cands)[len(cands) // 2]
for half, sel in (('first 30 candidates', lambda c: c['t_dec'] < mid), ('last 30 candidates', lambda c: c['t_dec'] >= mid)):
    sub = [c for c in cands if sel(c)]
    r, tr = B.simulate(sub, TOP, True)
    print(f"TOP on {half:20} tr={r['trades']} wr={r['win_rate']} pnl={r['total_pnl']} exbest={r['pnl_ex_best']}")
    out.append(dict(name=f'TOP on {half}', **r))
# best passed-only realistic in grid
rows = [r for r in csv.DictReader(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'results.csv'))) if r['fill'] == 'gap' and r['universe'] == 'passed']
rows.sort(key=lambda r: -float(r['total_pnl']))
print('best passed-only realistic:')
for r in rows[:5]: print('   ', {k: r[k] for k in ('entry', 'slip', 'fee', 'tiers', 'floor', 'full_score', 'max_age', 'chase', 'stop', 'tp', 'dead', 'src', 'trades', 'win_rate', 'total_pnl', 'pnl_ex_best', 'best_coin')})
pd = [r for r in rows if r['src'] == 'desk']
print('best passed-only realistic, desk feed:')
for r in pd[:3]: print('   ', {k: r[k] for k in ('entry', 'slip', 'fee', 'tiers', 'floor', 'stop', 'tp', 'dead', 'trades', 'win_rate', 'total_pnl', 'pnl_ex_best', 'best_coin')})
json.dump(out, open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'sensitivity.json'), 'w'), indent=1)
