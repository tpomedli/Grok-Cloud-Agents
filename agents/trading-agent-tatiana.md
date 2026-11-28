# Trading Agent Tatiana

- **ID:** `b5bbc230-1ac6-438e-80d1-b7376dc3f629`
- **Role:** Separate single-process paper Solana memecoin desk. Merges Scanner/Analyst/Brain/Executor/Risk into one supervised process. **No live trading code** (no wallet, keys, venue, or browser clicks). `tatiana.py` exits code 3 if `config.json` `mode` is not `paper`.
- **Code:** `/workspace/tatiana-desk/` (`config.json` is the threshold source; edit then `./stop.sh && ./start.sh`). Fully separate from `/workspace/fomo-desk/` — never reads/writes the FOMO db, files, secrets, or processes. Analysis code was copied into `tlib/`.

## Pipeline (5s step)

1. Scan every **45s** (20s phase offset): DexScreener profiles/boosts + GeckoTerminal new pools; one Dex batch per 30 mints; highest-liq pool; skip pools > 24h.
2. L1–L3 (L2, L3, then L1): quote SOL/USDC, liquidity ≥ **$25,000** (stricter than FOMO desk's $10k), FDV ≤ $5M, age 10 min–24 h, m5 txns ≥ 10, h1 vol ≥ $2k, h1 change ≤ 100%, mint+freeze revoked, no red Token-2022 extensions. Too young / no liq / RPC error: hold 90s and retry, not stored.
3. 8-layer analysis (max 2 per scan, 120s deadline): L4 top-10 ≤ 25%; L5 LP lock ≥ 99% **and** liq down ≤ **20%** since scan (FOMO desk allows 50%); L6 age ≥ 10 min; L7 group < 5 and bundled/insiders ≤ 15%; L8 delegate share ≤ 10%. Missing data = fail closed. Pass: 8/8 and score ≥ 80.
4. Strat slot (7 enabled strats; highest learned weight wins) → lessons (skip only) → 1 open position incl. waits, 8 trades/night, night-loss flag. Size: cash × 3% / 22% stop, ×0.5 below score 80, ×0.5 shill ring, cap 2% of pool liq and **$150**, min $2. Weight ≤ 1.0 also scales size.
5. Dip wait 30 min (most strats): buy 15–35% under spike-filtered 10-min high (held 120s); sells5m ≤ 1.5× buys; price ≤ 90s old; deeper than 35% = crash skip. `momentum_breakout` is immediate-entry instead.
6. Pre-buy: guard warmup **≥ 10 min**; re-run all 8 layers; liq drop since scan ≤ 20% and ≥ $25k; price not > +15% vs analysis; **dev data required** or no buy. One entry per mint per night; never average / re-enter. Paper buy verified by re-reading the db.

## Guard (5s) — first hit wins

Pulled liq (0 or down > 80% since last poll, before stop); stop at entry × 0.78 (hard −25%, only tightens; after TP trail 40% under peak); dead money 3h and < +5%; dev dump > 50% vs buy baseline (60s); no price 12 polls. TP 50% at 2×, then trail. Night loss ≥ 10% of night-start equity → no new buys. Night: noon America/Chicago. Start cash $1,000.

## Strats (all enabled; extra filters on the full pipeline)

| strat | entry | notes (defaults) |
|---|---|---|
| fresh_dip | dip 15% | pool age 10–60 min; time exit 180m; stop 22%; TP 2.0× |
| momentum_breakout | immediate | m5 ≥ +5%, h1 10–60%, buy/sell m5 ≥ 1.3; stop 15%; TP 1.5×; exit 60m |
| volume_spike | dip 8% | 5m vol ≥ 2.5× hourly pace; stop 18%; TP 1.8×; exit 90m |
| organic_buyers | dip 12% | ≥120 buys/h, buys ≥ 1.5× sells, top-10 ≤ 18%; stop 22%; TP 2.5×; exit 180m |
| liquidity_follow | dip 10% | liq up ≥ 15% since scan and ≥ $50k; stop 20%; TP 2.0×; exit 120m |
| graduation_play | dip 15% | pump.fun graduation, age 10–90 min, FDV ≤ $1.5M; stop 22%; TP 2.0×; exit 120m |
| social_confirm | dip 12% | paid Dex profile/boost + X/TG link, buy/sell h1 ≥ 1.2; stop 20%; TP 2.0×; exit 120m |

Lessons: 2 similar losses → skip that strat+bucket (tighten only). Learning is bounded, nightly, never loosens global caps. Paper-to-live gate (not armed): ≥30 closed trades, ≥5 nights, max DD 15%, 0 rule breaks, etc.

Routines on box: `supervise.sh` (10s restart), `watchdog.sh` every 5 min if heartbeat > 60s old, `nightly_report.py`. Optional private RPC via `TATIANA_RPC_URL` (never publish). No Grok Bot automations on disk. Not dependent on FOMO bots.
