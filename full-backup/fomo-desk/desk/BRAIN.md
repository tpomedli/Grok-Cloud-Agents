# Brain (bot 3 of 5) — position sizing

Sizes **passed** Analyst candidates only. Never picks a coin. Once a positive
size has been published on `bus.executor` for a mint, that size is locked and
will not be re-emitted or altered.

## Layout

| Path | Role |
|---|---|
| `/workspace/fomo-desk/brain.py` | CLI, bus loop, PAPER/LIVE cash, night book, emit |
| `/workspace/fomo-desk/brain_sizer.py` | Pure sizing rules (no I/O) |
| `/workspace/fomo-desk/fields.py` | Extracts the `cash` key from a `/balances` payload (no network) |
| `/workspace/fomo-desk/tests/test_brain.py` | PAPER unit + integration tests |
| `/workspace/fomo-desk/logs/brain.log` | Decision log |

Shared desk files used, **not modified**: `bus.py`, `db.py`, `schema.sql`, `api.py`.

## Conventions found

- Desk root is `/workspace/fomo-desk`. Bots talk only via `bus.py` + SQLite `desk.db` (`FOMO_DESK_DB`).
- Topics: `bus.analyst` → Analyst, `bus.brain` → Brain, `bus.executor` → Executor, plus `bus.risk` / `bus.push`.
- API: `bus.publish(topic, payload, sender, conn=…)`, `bus.consume(topic, consumer, …)`, `bus.ack(id, consumer)`.
- Settings live in the `settings` table (text values, `INSERT OR IGNORE` on seed).
- Logs: `/workspace/fomo-desk/logs/<bot>.log` (Scanner already uses this).
- Analyst decision on `bus.brain` (see `analyst/analyst.py`):
  - `pass` (bool) — Brain sizes **only** when this is true (Analyst also publishes rejects).
  - `score` is a **dict**: `{score, social_pts, …}` (not a bare number; both shapes accepted).
  - `size_multiplier` is `0.5` on a social shill ring, else `1.0`.
  - `mint`, `pool`, `symbol`, `layers` (layer 5 `data.liq_now` is current pool liquidity when present).
- Open positions: `positions` (`status='open'`, cost ≈ `qty * entry_price` or `meta.cost_usd`).
- Scanner prices `waiting_mints` where `state='waiting'`. On a locked emit, Brain inserts a row there (role `dip_entry`) and records reserved cash in Brain-owned `dip_entry_waits`.
- **Night window:** Analyst defines a night as `NIGHT_RESET_HOUR` (default **12**) in “local TZ” to the same hour next day. Brain uses setting `night_reset_hour=12` and `night_timezone=UTC` (the box clock; no named TZ was given).
- `fields.py` did **not** exist. Brain added a small extractor. LIVE cash is the `cash` key of `/balances` (via `api.balances()` then `fields.cash()`). `api.parse_balances()` only lists token holdings and does not expose cash.
- No existing values were found for `max_ticket_usd`, `max_trades_night`, `night_loss_stop_pct`, `mode`, or a PAPER starting balance.

## Defaults Brain had to choose (all marked in `settings.description`)

| Key | Value | Source |
|---|---|---|
| `risk_per_trade_pct` | `0.03` | SPECIFIED [3%] |
| `stop_pct` | `0.22` | SPECIFIED [22%] (Trevor; was 0.25) |
| `full_size_score` | `80` | SPECIFIED [80] |
| `below_full_pct` | `0.50` | SPECIFIED [50%] |
| `liquidity_cap_pct` | `0.02` | SPECIFIED [2%] |
| `min_ticket_usd` | `2.00` | SPECIFIED (FOMO min) |
| `max_ticket_usd` | **`100.00`** | **DEFAULT — not found** |
| `max_trades_night` | **`8`** | **DEFAULT — not found** |
| `night_loss_stop_pct` | **`0.10`** (10% of session-start equity) | **DEFAULT — not found** |
| `night_reset_hour` | `12` | Analyst convention |
| `night_timezone` | **`UTC`** | **DEFAULT — Analyst said local TZ, none named** |
| `mode` | **`PAPER`** | **DEFAULT — not found** (override with `FOMO_MODE`) |
| `paper_starting_cash` | **`1000.00`** | **DEFAULT — not found** |
| `cash_includes_positions` | `0` | Wallet cash already excludes open positions |
| `min_pool_liquidity_usd` | **`25000`** | Pre-buy liquidity floor (Trevor). `0` = disabled. Proposed default had been 10000. |

`risk_size = free_cash * risk_per_trade_pct / stop_pct` (so a 22% stop costs ≤ 3% of cash).

## Cash

- **PAPER:** `paper_account.cash` (simulated wallet). Never calls `/balances`.
- **LIVE:** `fields.cash(api.balances())` — the `cash` key. Fail closed if missing/unconfigured (no size).
- **Free cash** = wallet cash − sum of `dip_entry_waits` with `status='waiting'`. Open-position cost is not subtracted again unless `cash_includes_positions=1`.
- A locked emit reserves `sizeUsd` in `dip_entry_waits` immediately (dip-entry wait starts when Executor receives the order). Executor/Risk should later mark the row `filled` or `skipped` (Brain does not change a locked size).

- **Risk `no_buys_tonight`:** Risk writes `desk_flags` key `no_buys_tonight`, `value='1'`, `night_key` = ISO UTC of the current night-window start. It does not delete the row at rollover; Brain treats the flag as set only when `value` is truthy **and** `night_key` matches this night, otherwise it resumes. Skip reason: `no buys tonight (risk guard)`. Brain's own `night_loss_stop` check still runs when the flag is off.
- **Night P&L:** calls `db.ensure_fill_cost_columns`, then realized = sum of `paper_fills.realized_pnl_usd` for sells in the night window (NULLs skipped; if `realized_pnl_usd` is NULL but `cost_basis_usd` is set, use `(price - cost_basis_usd)*qty`). Never falls back to the current `positions.entry_price` (an average-up would restate a closed fill). Unrealized is unchanged: open `qty>0` positions at `db.latest_dex_price`.

## Market mode and lessons

Brain does **not** compute market mode itself (it never infers GREEN/RED/QUIET from BTC/SOL prices, Fear & Greed, graduations, or stop streaks). It reads a regime source if one is present, and otherwise treats the market as GREEN.

Expected sources (first match wins):

- `db.read_regime` / `db.regime` if those helpers exist
- a `regime` or `market_mode` table with a `mode` / `market_mode` / `regime` / `value` column (`GREEN` | `RED` | `QUIET`)
- a `settings` key `market_mode` or `regime`, if written

If none of those exist, Brain logs `regime source missing` once and sizes as GREEN. An empty or unrecognised value is also GREEN — it is never guessed as RED or QUIET.

When the mode is present:

- **RED:** ticket is multiplied by `red_size_mult` (0.5) after score/shill and before caps. Reason and card line include `red mode half`. If open positions + waiting dip-entry reservations already reach `red_max_positions` (1), skip with reason `red mode`.
- **QUIET:** if open positions + dip-entry waits already reach `quiet_max_positions` (1), skip with reason `quiet market`. Otherwise size as usual.

Lesson check runs before the size math. Expected source: `db.active_lessons` / `db.lessons`, or a `lessons` table with `tag`, `field` (or `check_field`), `operator` (or `op`), `value`, and `status='active'`. A hit skips with reason `lesson: <tag>` and is logged. Lessons can only tighten (skip); loosening operators such as `allow` / `force` are ignored. If no lessons source exists, Brain logs `lessons source missing` once and applies no lesson skips.

These skips are logged to `logs/brain.log` and are not published on `bus.executor`.

New settings (INSERT OR IGNORE; existing keys are not overwritten):

| Key | Value | Source |
|---|---|---|
| `red_size_mult` | `0.5` | SPECIFIED: RED ticket multiplier |
| `red_max_positions` | `1` | SPECIFIED: RED open-or-waiting cap |
| `quiet_max_positions` | `1` | SPECIFIED: QUIET open-or-waiting cap |

## CLI

```
python3 brain.py init
python3 brain.py once              # PAPER unless FOMO_MODE=LIVE
python3 brain.py run
python3 brain.py size --mint X --score 72 --cash 500 --liquidity 40000 --shill
```

Output JSON to `bus.executor` (sized orders only; `$0` skips are logged to `logs/brain.log` and not published):

```json
{"bot":"brain","mint":"…","score":72,"sizeUsd":17.05,"pctOfCash":3.41,"capHit":null,"reason":"below full; shill ring half","card":{"title":"Sizing","line":"$17.05 • 3.41% of cash","cap":null},"analyst":{"price_usd":null,"price_ts":null,"liquidity_usd":40000.0,"scanner_liq_usd":40000.0,"creator":null,"creator_balance":null,"creator_balance_ts":null,"token_warnings":null,"coin_url":null,"bus_id":123}}
```

The `analyst` block is copied from the Analyst `bus.brain` message (top-level keys if present, otherwise layer-5 `liq_now` / `liq_at_scan` and `coin_url`). Missing fields are `null`, never invented. Existing top-level fields are unchanged.

Card: title `Sizing`, line `$X • N% of cash`, plus which cap hit (`liquidity cap` / `max ticket cap` / `small-pool ticket cap` / `min pool liquidity`).

If `min_pool_liquidity_usd` > 0 and `liquidity.usd` is missing, Brain skips with reason `liquidity unknown`. If it is present but below the floor, reason `liquidity below floor` and `capHit` `min_pool_liquidity`.

To change the floor (desk db: `/workspace/fomo-desk/desk.db`):

```
sqlite3 /workspace/fomo-desk/desk.db "UPDATE settings SET value='25000', updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='min_pool_liquidity_usd';"
```

## Worked example

$500 free cash, score 72, shill ring, $40k pool liquidity (default caps; floor $25,000 does not bind):

- `risk_size` = 500 × 0.03 / 0.22 = **$68.18** (68.1818… rounded to cents)
- score 72 < 80 → 50% = **$34.09**
- shill ring → half = **$17.05** (17.0454… rounded to cents)
- liquidity cap 2% × 40,000 = $800 (not binding); max ticket $100 (not binding)
- final **$17.05** (3.41% of cash), `capHit` none, card `Sizing` / `$17.05 • 3.41% of cash`


## Liquidity-tiered ticket cap (Trevor approved 2026-11-28 4:18 AM CT)

Setting `ticket_tiers` = `20000:30,50000:60`. Pools whose `liquidity.usd` is under $20k cap the ticket at $30. Pools from $20k up to (but not including) $50k cap it at $60. At $50k and above, `max_ticket_usd` ($150) applies. The cap is applied after the 2% liquidity cap and the max ticket cap, and the result is still rounded to cents and checked against the $2 minimum. When it binds, `capHit` is `pool_tier` and the card shows `small-pool ticket cap`. An empty value turns it off. Settings are read every tick, so no restart is needed.

Context: the four paper fills from Nov 26-28 gapped through the stop (Riku -96%, DIH -56%, Air -82%), so the real loss was close to the whole ticket. At a $30 cap those four trades would have lost about $77 instead of $273.60. These were NOT approved and are unchanged: the $25k floor (stays $10k), stricter score scaling, and the regime source.
