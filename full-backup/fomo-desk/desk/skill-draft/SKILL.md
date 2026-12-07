# Proposed skill name and when to use

**Name:** FOMO Solana memecoin desk

**When to use:** Use when building, running, restoring, or changing the whole 5-bot FOMO Solana memecoin desk (Scanner, Analyst, Brain, Executor, Risk): shared SQLite bus/db, paper trading, start/stop supervisors, tests, site export, and the live trading rules in `RULES.md`.

This draft updates and expands the Scanner-only skill at `/home/box/agent-data/workflows/solana-new-pool-scanner-desk/SKILL.md`. Still-correct Scanner, bus, and paper-mode material is kept; values that have since changed are taken from live `desk.db` / code (see `/workspace/fomo-desk/RULES.md`). Do not copy this draft into the skill store until Trevor approves it.

# FOMO Solana memecoin desk

Five bots, in order: **Scanner → Analyst → Brain → Executor**, with **Risk** owning every open position from verified buy to close. Bots talk **only** through `bus.py` and one shared SQLite db. The trading venue's balances are the truth; the db is a copy. In paper mode the paper wallet in the db is that truth.

Reference implementation: `/workspace/fomo-desk`. Read `RULES.md` for **current** rule values (settings change; do not hard-code them in new code). Read `README.md`, `BRAIN.md`, `analyst/README.md`, `schema.sql`, and `/workspace/fomo/fomo_web.md` as background — some older numbers in those files are stale.

**Safety (non-negotiable):**

- The public site is public. Never publish secrets, API keys, tokens, RPC URLs, wallet addresses or private data, or the Helius key (it lives in a private env file; never print or log it).
- Never use or publish fomo.family referral links.
- Mode stays **paper** until Trevor switches it, and until every exit rule has been seen firing.
- Do not change settings without Trevor's approval.
- Brain never picks coins and never changes a size after Executor has taken the order.
- Do not stop Risk while positions are open (leaves them unguarded).
- Keep the desk out of folders named `dist` / `build` / `out` / `target` / `.cache`, which box refreshes wipe.

## Layout

```
/workspace/fomo-desk/
  schema.sql, db.py     SQLite (desk.db, WAL; FOMO_DESK_DB overrides path); db.init_db() idempotent
  bus.py                SQLite message bus + push helper
  links.py              coin/profile URL helpers (no referral codes)
  api.py                venue API client: env FOMO_API_BASE / FOMO_API_KEY, else NotConfigured;
                        paper mode serves balances from the db
  dexscreener.py        public DexScreener helpers
  filters.py            Scanner layers 1-3
  scanner.py            Scanner CLI + main loop
  fields.py             extracts the `cash` key from a /balances payload (no network)
  brain.py              Brain CLI, bus loop, paper/live cash, night book, emit
  brain_sizer.py        pure sizing rules (no I/O)
  executor.py           dip-entry wait, re-checks, take-profit / trail
  desk_bridge.py        local UI/API on 127.0.0.1 only (paper fills)
  social.py             thin shim → analyst/social_engine.py
  export_site_data.py, brain_export.py, dashboard_export.py, analyst/site_export.py
  analyst/              Analyst bot (layers, score, social, own analyst_state.db)
  risk/                 Risk guard + clicker + schema helpers + tests + optional Helius prototype
  tests/                Scanner / Brain / Executor unit tests
  run/                  supervise_*.sh, pid files, with_analyst_env.sh, code backups (*.bak-*)
  logs/                 <bot>.log and <bot>.supervisor.log
  secrets/              private env files (chmod 600; never commit, log, or export)
  start_*.sh / stop_*.sh
```

Live rule values: `RULES.md`. Public desk UI source lives beside the desk at `/workspace/fomo-desk-src` and is served locally by the bridge; the public deploy is the Netlify desk site.

## Tables

All timestamps are ISO-8601 UTC text. Always `db.connect()` per bot/thread; `db.init_db()` is safe at every start.

Shared / core (`schema.sql` + additive Risk/Brain/Executor schema):

- `settings` — key/value/description; **every tunable lives here**. Read with `db.get_setting(conn, key, cast, default)`. Seed paths use `INSERT OR IGNORE` and do not overwrite a live value.
- `bus` — `(id, topic, sender, payload json, ts, acked_by json array)`; at-least-once, per-consumer acks, never deleted. Topics: `bus.analyst`, `bus.brain`, `bus.executor`, `bus.risk`, `bus.push` (Analyst also emits `bus.stream` layer events).
- `desk_flags` — `(key, value, night_key, reason, set_by, set_at, payload)`. Used for `no_buys_tonight` and `night_loss_reset`.
- `paper_wallet` — singleton spendable cash (`cash_usd`). Holdings are open rows in `positions`, not stored here.
- `paper_account` — Brain's cash row (`id=1`): `cash`, `session_key`, `session_start_equity`. `db.set_paper_cash` / `paper_fill` keep this equal to `paper_wallet.cash_usd`.
- `paper_fills` — audit of every simulated fill, including `cost_basis_usd` and `realized_pnl_usd` (frozen at sell time).
- `positions` — one OPEN row per mint; `source` executor/adopted/paper; plus Risk/Executor columns (`peak`, `stop_line`, `tp_done`, `creator*`, `no_price_streak`, `last_liq_usd`, `last_price_usd`, `sell_pending`, `exit_lock_at`, …).
- `prices` + view `latest_prices` — one row per mint per tick (`source` scanner or risk; `volume_m5` too).
- `candidates` — UNIQUE(mint,pool); `scanner_liq_usd` is immutable scan-time liquidity (Analyst layer 5 compares against it).
- `waiting_mints`, `opened_tonight`, `pushes`, `api_snapshots`.

Bot-owned (created if missing):

- `brain_emissions` — locked size per mint (Brain will not re-size).
- `dip_entry_waits` — reserved cash while Executor waits for a dip (`waiting` / `filled` / `skipped`).
- `executor_orders`, `executor_events`.
- `click_queue`, `activity_log`, `risk_events`.
- Optional prototype: `helius_prices` (additive; not a substitute for `prices` in exit math).

## Bus

```python
import bus
mid = bus.publish("bus.brain", {"mint": "..."}, sender="analyst")
for m in bus.consume("bus.analyst", consumer="analyst"):   # unacked by this consumer, oldest first
    handle(m["payload"]); bus.ack(m["id"], "analyst")
bus.push("adopted", "text for the human", sender="scanner", payload={...})
```

`ack` uses BEGIN IMMEDIATE, reads `acked_by`, appends the consumer, commits. One consumer's ack never hides a message from another.

Scanner → Analyst payload includes `{mint, pool, dex, symbol, liquidity_usd, scanner_liq_usd, price_usd, pool_created_at, layers_1_3, status, source}`. Brain → Executor payload includes locked `sizeUsd`, `capHit`, `reason`, a `card`, and a copied `analyst` block (missing fields are `null`, never invented).

## Paper mode (default)

`settings.mode='paper'` (case-insensitive; env `FOMO_MODE` overrides). `api.balances()` / `account()` come from the db: cash in `paper_wallet.cash_usd` (seed $1,000 from `paper_start_cash_usd` / `paper_starting_cash` on first create), holdings = open positions. Pushes stay local. The local bridge and the Risk clicker refuse to trade if mode is not paper.

Record fills only through `paper_fill` / `db.set_paper_cash` so Brain's free-cash calc stays in sync:

```python
import db
# price=None -> latest DexScreener price already in db.prices
fill = db.paper_fill(
    mint, "buy",   # or "sell"
    qty,
    price=None,
    pool=pool, symbol=symbol, sender="executor",
)
# buy opens/adds a positions row (source='paper') and deducts cash
# sell credits cash and closes when remaining qty ~ 0
# raises db.PaperError on insufficient cash/qty, missing price, or mode != paper
```

Switch to `live` only once a real venue API is configured **and** Trevor approves it.

## Night window and night-loss reset

A night runs from noon (`night_reset_hour=12`) in `night_timezone` (live: `America/Chicago`) to the next noon. Both Brain (`brain.night_window`, `brain.session_state`) and Risk (`risk_guard.night_window`) read those settings.

When Risk's night-loss budget is exhausted it writes `desk_flags.no_buys_tonight` with `night_key` = ISO UTC of this night's start, and publishes `{type: "risk_no_buys_tonight"}` on `bus.brain`. Brain treats the flag as set only when `value` is truthy **and** `night_key` matches; a stale row from a previous night is ignored.

A mid-night paper-test restart of the loss budget (Trevor-approved, this night only unless re-approved) uses:

```python
# desk_flags key='night_loss_reset', night_key must equal the current night start
# payload example (shape only; live numbers belong in RULES.md):
# {"since_ts": "2026-11-28T10:53:51Z", "session_start_equity": 726.4}
```

Brain: `brain.night_loss_reset` → `nl_start = max(night_start, since_ts)`, `session_equity` from the payload, `night_pnl(..., opened_since=since)`. Risk: `Guard.night_reset` / `check_night_loss` do the same. Realized P&L is the sum of `paper_fills.realized_pnl_usd` for sells in the window (NULL fallback: `(price - cost_basis_usd) * qty` if cost is set; never re-derive from the current `positions.entry_price`).

## Each bot

### 1. Scanner — `scanner.py`, `filters.py`

New-pool feeds (setting `pool_sources`, default DexScreener profiles/boosts + GeckoTerminal new pools), union mints, one DexScreener batch, highest-liquidity pool per mint, layers 1–3, 3/3 green → `bus.analyst`. Price loop every 60s for open positions + waiting mints + opened_tonight. Reconcile on start and after a crash. `pre_buy_check(mint)` before every buy: already held or open → False; API down → no-buy.

Layers and live thresholds: **RULES.md**. Run cheap-first (L2, L3, then L1). Too young, no liquidity yet, or RPC error = `wait`/`error`, nothing stored, retry. Public Solana RPC is slow and rate-limited; production should use a private RPC via env (never publish the URL).

```
python3 scanner.py init | reconcile | price-once [--extra-mints a,b] | pools-once | api-once | run [--max-ticks N]
./start_scanner.sh
./stop_scanner.sh
```

PIDs: `run/scanner.pid` (`supervisor=` / `scanner=`). Logs: `logs/scanner.log`, `logs/supervisor.log` / scanner supervisor log. Supervisor (`run/supervise_scanner.sh`) relaunches **10s** after any exit. Stop flag: `run/scanner.stop`.

### 2. Analyst — `analyst/`

Read-only: no trading, no signing. Consumes `bus.analyst`, runs 8 layers + score + optional social, publishes on `bus.brain` (pass and reject). Own state: `analyst/analyst_state.db`. Secrets from `secrets/analyst.env` (chmod 600); logs redact keys and RPC URLs (`analyst/redact.py`).

```
./start_analyst.sh
./stop_analyst.sh
./run/with_analyst_env.sh once|loop [secs]
./run/with_analyst_env.sh dry-run --from-bus
./run/with_analyst_env.sh dry-run <mint> [pool]
```

PIDs: `run/analyst.pid`, `run/analyst.loop.pid`. Logs: `logs/analyst.log`, `logs/analyst.supervisor.log`. Supervisor: `run/supervise_analyst.sh`. Site export: `python3 -m analyst.site_export` (public Analyst site; leak-checks before write/deploy). Credential for deploy lives in a private env file.

### 3. Brain — `brain.py`, `brain_sizer.py`

Sizes **passed** Analyst candidates only. Settings are re-read every tick (`load_config`), so many rule changes do not need a restart (still get Trevor's approval first).

```python
# brain_sizer.size_position (abridged)
raw = cash * cfg.risk_per_trade_pct / cfg.stop_pct   # live: free_cash × 0.03 / 0.22
sized = raw if score >= cfg.full_size_score else raw * cfg.below_full_pct
if shill_ring:
    sized *= Decimal("0.5")
# then RED multiplier if a regime source says RED; then
# min(sized, liquidity * 0.02, max_ticket_usd, optional tier_ticket_cap)
# skip if cents(sized) < min_ticket_usd
```

Tier cap, night-loss, max trades, floors: **RULES.md**. A locked emit reserves `sizeUsd` in `dip_entry_waits` and inserts `waiting_mints` (role `dip_entry`) so Scanner/Risk keep pricing it. Executor/Risk later mark the wait `filled` or `skipped`.

```
python3 brain.py init | once | run
python3 brain.py size --mint X --score 72 --cash 500 --liquidity 40000 --shill
./start_brain.sh
./stop_brain.sh
```

`start_brain.sh` / `run/supervise_brain.sh` force `FOMO_MODE=PAPER` and `brain.py run --mode PAPER`. PID: `run/brain.pid`. Log: `logs/brain.log`. Restart: 10s.

### 4. Executor — `executor.py`

Consumes `bus.executor`. Waits up to `dip_wait_min` for a spike-filtered dip, runs pre-buy re-checks (Option A: `recheck_price_down_on_dip`), then paper-buys the **locked** size. Also runs take-profit 50% and the 40% trail (Risk owns stops). One click per tick; honors `no_buys_tonight` and the click lane.

```
python3 executor.py run | once | status
./start_executor.sh
./stop_executor.sh
```

PID: `run/executor.pid`. Logs: `logs/executor.log`, `logs/executor.supervisor.log`. Supervisor: `run/supervise_executor.sh` (10s restart). Paper guard: exits if mode is not paper (`EXIT_NOT_PAPER=3`).

### 5. Risk — `risk/risk_guard.py`, `risk/risk_clicker.py`, `risk/desk_schema.py`

Every `risk_poll_s` seconds: one DexScreener batch for open (and waiting) mints, write `prices` with `source='risk'`, then evaluate exits in order (stop, dead money, pulled, dev dump, FOMO warns, no-price streak). First hit queues Sell 100% at priority 100 and cancels queued Executor jobs for that mint. **Stale price (30s) is alert-only and never sells.** Night loss sets the buy flag, not a sell.

```
python3 risk/risk_guard.py run | once
python3 risk/risk_clicker.py run
# preferred: starts guard, local bridge if needed, and clicker (idempotent)
risk/start_risk.sh
risk/stop_risk.sh    # WARNING: leaves positions unguarded
```

PIDs: `risk/risk_guard.pid`, `risk/risk_clicker.pid`. Logs: `risk/risk_guard.log`, `risk/risk_clicker.log`, `risk/supervisor.log`. Heartbeats: `risk/heartbeat.json`, `risk/clicker_heartbeat.json` (stale if `ts` > 60s old). Events: `risk/risk_events.jsonl` + table `risk_events`. Supervisors: `risk/supervise_risk.sh`, `risk/supervise_clicker.sh` (restart **5s**, or 60s if the clicker exits 3 / not-paper). Clicker uses `venv-risk/bin/python`.

Helius prototype: `risk/helius_feed.py` (paper, open positions, key from `HELIUS_API_KEY` in a private env file). Documented in-code as not wired into exit decisions. Do not start it, log the key, or paste RPC endpoints.

Local desk UI: `./start_bridge.sh` → http://127.0.0.1:8787/ (PID `run/bridge.pid`, log `logs/bridge.log`).

## Tests

`pytest` is not installed. Use unittest from `/workspace/fomo-desk`. Tests must **never** point `FOMO_DESK_DB` at the live `desk.db` (Risk tests already force a temp path).

```
# Scanner + Brain + Executor (the desk suite)
python3 -m unittest discover -s tests

# per-file
python3 -m unittest tests.test_offline tests.test_brain tests.test_executor -v

# Analyst
python3 -m unittest discover -s analyst/tests -t .

# Risk (files live under risk/)
python3 -m unittest risk.test_risk_guard risk.test_risk_stale risk.test_risk_stall risk.test_risk_clicker -v
```

Recent passing counts (for sanity, not a guarantee): desk 122, analyst 110, risk 52.

## Backups

Before changing bot code, copy the file to `run/` with a reason suffix — do not overwrite earlier backups:

```
run/brain.py.bak-tiers
run/brain_sizer.py.bak-tiers
run/brain.py.bak-nightreset
```

Longer-lived copies also exist under `/workspace/fomo-backups` (desk.db and occasional source snapshots). Prefer a new timestamped name; never overwrite.

## Netlify / site export

Public desk site: `https://fomo-desk.netlify.app`. Source: `/workspace/fomo-desk-src`. Exports are merge-only and must not wipe other keys in `data.json` or touch `secrets/`.

```
python3 /workspace/fomo-desk/brain_export.py          # Brain tab (rules, decisions, paper cash)
python3 /workspace/fomo-desk/export_site_data.py      # candidates / positions / balances / activity
python3 /workspace/fomo-desk/dashboard_export.py      # dashboard payload
python3 -m analyst.site_export                        # Analyst public site (leak-checked)
```

Redeploy `/workspace/fomo-desk-src` only after a leak check. A Netlify refresh routine, if one is running, should stay quiet on success. Never put keys, RPC URLs, or referral links in `data.json`.

## Changing rules

1. Get Trevor's explicit approval for the exact setting or behavior.
2. Back up the file you will edit (`run/*.bak-<reason>`).
3. Prefer a `settings` row (bots re-read many keys every tick) over a code change.
4. Add or extend a unittest.
5. Run the suites above. Do not restart Risk with open positions unless necessary; Brain/Executor often pick up setting changes on the next tick.
6. Update `RULES.md` in the same change. Do not treat `BRAIN.md` / `fomo_web.md` as live numbers until they are reconciled.

## Gotchas

- FOMO (fomo.family) has no documented public API; third-party wrappers are unofficial. Never invent endpoints. Live mode needs a real base URL, auth, and response shapes, plus Trevor's go-ahead.
- Public Solana RPC is slow (1–5 s) and rate-limited. Analyst/Risk creator checks often log `unavailable` on 429.
- The box/VM can freeze for tens to hundreds of seconds; that appears as price gaps. Risk's stale-price path measures from resume after a clock jump and alerts only. A durable fix is running Risk on a machine that does not pause.
- Pump.fun frontend-api-v3 has returned 404; DexScreener search is not a new-pairs feed. Scanner uses token-profiles/boosts + GeckoTerminal new pools.
- Useful public smoke-test mints (not secrets): BONK `DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263`, wSOL `So11111111111111111111111111111111111111112`.
- `sqlite3` CLI may not be installed; use `python3` and the stdlib `sqlite3` module.
- Disk on this box can be tight (`desk.db` is large). Do not install or download casually; write only small text files; do not copy the db without a reason.
