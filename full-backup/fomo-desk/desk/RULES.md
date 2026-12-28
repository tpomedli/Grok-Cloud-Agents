# FOMO desk — live trading rules

Values below are the **current** live rules as of **Saturday, Nov 28, 2026, about 5:01 AM America/Chicago**, read from `/workspace/fomo-desk/desk.db` table `settings` and from the code that enforces them. Code defaults are noted only when they differ from the stored value. Code-only constants (not in `settings`) are marked as such.

This file is the rules source of truth. Older docs that disagree should be treated as stale: `BRAIN.md` still mentions a $100 max ticket, UTC night TZ, and a $25k liquidity floor; `fomo_web.md` still lists the $25k floor. Live settings are `$150`, `America/Chicago`, and `$10,000`.

**Do not change any setting without Trevor's approval.** The public site must never publish secrets, API keys, tokens, RPC URLs, wallet data, or fomo.family referral links.

## Standing policy

- Mode is **paper** (`settings.mode=paper`; env `FOMO_MODE` overrides). Starting paper cash is **$1,000** (`paper_start_cash_usd` / `paper_starting_cash`). The desk stays paper-only until every exit rule has been seen firing.
- Brain never picks coins. It sizes only Analyst **pass** candidates. Once a positive size is published on `bus.executor` for a mint, that size is locked (`brain_emissions`) and is never re-emitted or changed. Executor stores Brain's `size_usd` and does not alter it.
- Night window: from `night_reset_hour=20` in `night_timezone=America/Chicago` (8 PM CT) to 8 PM CT the next day. `night_key` is the window start in UTC ISO (an 8 PM CST start is `…T02:00:00Z` the next UTC day; `…T01:00:00Z` during CDT).
- Night loss stop: no new buys when night loss ≥ `night_loss_stop_pct=0.10` (10%) of session-start equity. Risk sets `desk_flags.no_buys_tonight` and publishes `bus.brain` `{type: risk_no_buys_tonight}`. This is a buy block, not a sell. Brain also enforces the same math before sizing (`brain_sizer.size_position`).
- Mid-night paper-test reset: `desk_flags` key `night_loss_reset` (see changelog). While `night_key` matches this night, both Brain (`brain.night_loss_reset`, `brain.night_pnl`) and Risk (`Guard.night_reset`, `Guard.check_night_loss`) count only sells with `ts >= since_ts` and open positions opened at/after `since_ts`, against the payload equity.

## Scanner (bot 1) — layers 1–3

Enforced in `filters.py` (`layer1`, `layer2`, `layer3`, `run_layers`); loop in `scanner.py`. Layers run cheap-first: L2, L3, then L1. 3/3 green → `candidates.status=forwarded` and `bus.analyst`. Any fail → `rejected` for the night. `wait` / `error` (too young, no liquidity yet, RPC error) stores nothing and retries next cycle.

| Layer | Rule (live value) | Setting key(s) | Where |
|---|---|---|---|
| L1 token safety | mint + freeze authority revoked; Token-2022 `transferFeeConfig`, `permanentDelegate`, `transferHook` = fail | `l1_require_mint_revoked=1`, `l1_require_freeze_revoked=1`, `l1_red_extensions`, `l1_rpc_timeout_s=10` (RPC URL from env or `rpc_url`, never publish) | `filters.layer1` |
| L2 market basics | Solana; quote wSOL or USDC; liquidity ≥ **$10,000**; FDV (else mcap) ≤ **$5,000,000**; pool age **10 min–24 h** | `l2_min_liquidity_usd=10000`, `l2_max_fdv_usd=5000000`, `l2_min_age_min=10`, `l2_max_age_h=24`, `l2_quote_mints` | `filters.layer2` |
| L3 activity / dedupe | m5 buys+sells ≥ **10**; h1 volume ≥ **$2,000**; h1 price change ≤ **100%** (missing `priceChange` passes); not blocklisted; not already open; mint not already seen tonight on another pool | `l3_min_txns_m5=10`, `l3_min_volume_h1=2000`, `l3_max_price_change_h1_pct=100`, `blocklist_mints` (empty), `l3_tonight_window_h=18` | `filters.layer3` |

Other Scanner loops (not entry filters): new-pool scan every `pool_scan_interval_s=45` s from `pool_sources=dexscreener,geckoterminal`; price loop every `price_loop_interval_s=60` s (prefers a `helius_prices` row younger than `helius_price_max_age_s=10` s, else DexScreener; Scanner never opens a Helius connection and never reads wSOL from `helius_prices`); API poll every `api_poll_interval_s=60` s. `scanner.reconcile` and `scanner.pre_buy_check` treat venue/paper balances as truth; API failure = leave db alone / treat as no-buy.

## Analyst (bot 2) — 8 layers + score

Loop in `analyst/analyst.py` (`analyze`). L1–L3 are trusted from Scanner by default (`ANALYST_TRUST_SCANNER_L1_3=1`, env, not a settings key) via `analyst.layers.eval_pending`. L4–L8 thresholds are **code constants** in `analyst/config.py`, not settings.

| Layer | Rule | Constant / source | Where |
|---|---|---|---|
| 1–3 | Adopt Scanner pass/fail (see above) | env `ANALYST_TRUST_SCANNER_L1_3` | `layers.eval_pending` |
| 4 top 10 holders | Fail if top 10 (excluding pool/curve vaults) hold **> 25%** of supply | `L4_TOP10_MAX_PCT=25.0` | `layers.eval_top10` |
| 5 liquidity | LP lock/burn ≥ **99%**; liquidity drop since Scanner scan **> 50%** fails; missing lock or liq data fails | `L5_LP_MIN_PCT=99.0`, `L5_MAX_LIQ_DROP=0.50` | `layers.eval_liquidity` |
| 6 pool age | Fail if pool younger than **10 minutes** | `L6_MIN_POOL_AGE_S=600` | `layers.eval_pool_age` |
| 7 bundles / insiders | Fail if a funding-graph group is **≥ 5** wallets, or bundled + insider holdings **> 15%** of supply. No insider-API key → 0 networks counted | `L7_MAX_GROUP=5`, `L7_MAX_HOLD_PCT=15.0` | `layers.eval_bundles` |
| 8 delegations | Fail if **> 10%** of holder accounts delegate to one address. RPC refuse / no data is a fail (and a push) | `L8_MAX_DELEGATE_SHARE=0.10` | `layers.eval_delegations` |

**Pass rule:** all 8 layers green, score ≥ `analyst_threshold=80`, and the chase cap does not fire (`analyst.score.passes`, `analyst.analyst.analyze`).

**Score** (`analyst/score.py` `compute_score`): four 0–1 factors averaged, then rounded: `alive` (h1 volume / 25,000), `organic` (unique buys / 80, or DexScreener fallback buys_h1 / 150, with 0.5 penalties for sells>buys, bundled≥3, curve fill <10 min, fresh wallets ≥50%), `flush` (5m sells vs buys: 1.0 / 0.5 / 0.0), and `1 - chase` where `chase = clamp(h1% / 200)`. If social is present, add `0.5 * social` (social is 0–1).

**Chase cap** (after the 8 layers, before Brain publish; social cannot override): hard reject if DexScreener `priceChange.h1` is present and **> 50%**. Missing h1 is not a reject. Reason like `chase h1 +51% > 50%`. Live value is the **code/env default** `ANALYST_CHASE_CAP_H1_PCT` / `config.CHASE_CAP_H1_PCT=50`, via `analyst.desk.load_chase_cap`. Settings keys `chase_cap_h1_pct` / `analyst_chase_cap_h1_pct` would override, but **neither key is in desk.db**.

**Social** (`analyst/social_engine.py`, gate in `analyst/social.py`): only on 8/8 green, once per coin, max 20/h, 120s timeout (internal deadline `social_deadline_s=110`). `social =` weighted v/b/c/x/smart (`social_w_v=0.25`, `social_w_b=0.20`, `social_w_c=0.20`, `social_w_x=0.20`, `social_w_smart=0.15`). Shill ring (needs ≥ `social_ring_min_posts=6`): near-duplicate clusters, burner burst, or repeated off-list links (see settings `social_dup_*`, `social_burst_*`, `social_link_*`). Ring → `shill_ring=true`, social capped at `social_ring_cap=0.15`, and Analyst sets `size_multiplier=0.5` (`analyst.analyst.analyze`).

429 / rate-limit after 3 retries is **not** a nightly reject: the mint is left un-acked to retry.

## Brain (bot 3) — sizing only

Enforced in `brain_sizer.size_position`; config loaded every tick by `brain.load_config`. Formula:

```text
risk_size = free_cash × risk_per_trade_pct / max(stop_pct, sizing_stop_pct)
         = free_cash × 0.03 / max(0.22, 0.65)
         = free_cash × 0.03 / 0.65
```

`sizing_stop_pct=0.65` (Trevor approved 2026-12-22): Brain sizes off the worse of the 22% stop and an assumed 65% worst-case stop, because recorded stops filled at -56% to -96%. At $726.40 free cash, full size is **$33.53** (the exact value is $33.526; $33.52 if truncated). `sizing_stop_pct=0` restores the old ÷ 0.22 formula. This is sizing only: Risk still fires the stop at `stop_fire_pct=22`, and Executor stops are unchanged.

Then, in order: score ≥ `full_size_score=80` keeps full size, else × `below_full_pct=0.50`; a shill ring halves again; in RED market, × `red_size_mult=0.5` (see regime note). Caps, in order: 2% of pool liquidity (`liquidity_cap_pct=0.02`); `max_ticket_usd=150`; then the **tiered ticket cap** `ticket_tiers=20000:30,50000:60` (pools under $20k → $30; $20k–under $50k → $60; $50k+ stays at the $150 max). When the tier binds, `capHit=pool_tier` and the card reads "small-pool ticket cap" (`parse_ticket_tiers`, `tier_ticket_cap`). Then the **exposure cap** `max_exposure_pct=0.15` (Trevor approved 2026-12-22): cost of open positions + sized-but-unfilled (`dip_entry_waits.status='waiting'`) orders + the new size must stay ≤ 15% of **current equity** (wallet cash + open positions at their latest mark, entry price if no mark; `brain.exposure_usd`, `brain.current_equity`). About $108.96 at $726.40 with nothing open. A new size above the remaining room is trimmed to the room (`capHit=exposure`, card "exposure cap"); if the room is under `min_ticket_usd=2.00` ($2), skip with reason "exposure cap: room $X < $2 (...)". A filled order counts once as its open position; skipped waits and closed positions release their room. `max_exposure_pct=0` turns it off. Final size is rounded to cents. Under `min_ticket_usd=2.00` → skip "under $2" (not published as a locked size).

**Night session roll:** `session_start_equity` / `session_key` roll to the new night at the 8 PM CT reset on every Brain loop tick and at the start of each `process_pending`, even with no Analyst message (`brain.ensure_session`). Risk reads the same `paper_account.session_start_equity` (`risk_guard.check_night_loss`), so it stays consistent while Brain runs. Open losses from earlier nights still count toward the night stop (unchanged, Trevor: keep counting them).

**Order publishing:** `brain.reserve_and_emit` writes the `bus.executor` message, the `brain_emissions` lock, the `dip_entry_waits` reservation and `waiting_mints` in one `BEGIN IMMEDIATE` transaction, and does not publish a mint that is already locked.

**Bad score:** a non-numeric Analyst score (e.g. 'n/a') is treated as no score: skip "no score", ack the message (`brain_sizer.extract_score`).

**Free cash** (`brain_sizer.free_cash`, `brain.compute_free_cash`): wallet cash minus reserved `dip_entry_waits` with `status=waiting`. Open position cost is subtracted only if `cash_includes_positions=1` (live: `0`).

**Skips** (logged; `$0` sizes are not published on `bus.executor`): not passed; already sized; already held; `no buys tonight (risk guard)`; `max_trades_night=8` (open positions opened tonight plus **all** still-waiting dip-entry reservations, including ones reserved before the night reset, with no double count once opened; `brain.trades_tonight`); "exposure cap"; `night loss stop`; no free cash; no score; `liquidity unknown` / `liquidity below floor` / no liquidity; lesson hit (none today). Pre-buy floor `min_pool_liquidity_usd=10000` (`capHit=min_pool_liquidity`).

**Regime / lessons:** Brain does not infer market mode. It reads a regime source if one exists, else treats the market as GREEN (`brain_sizer.normalize_market_mode`). RED/QUIET caps exist (`red_max_positions=1`, `quiet_max_positions=1`) but no regime source is written on the desk today, so these do not bind. Lessons can only skip; no lessons source exists today.

## Executor (bot 4) — dip entry and re-checks

Settings in `executor.EXECUTOR_SETTINGS`; decisions in `executor.dip_decision`, `executor.recheck`, `executor.process_waiting`. Poll every `executor_poll_s=5` s. A db price older than `executor_price_max_age_s=90` s is stale: wait, never act. Dip wait starts at Executor receipt (`executor_orders.received_at`); deadline = receipt + `dip_wait_min=30` minutes.

**Dip entry** (`dip_decision`), in order: timeout → crash → dip+flow → wait.

- **Crash cut:** if price is more than `crash_pct=0.35` (35%) under spike-filtered high10 → skip "crash".
- **Dip:** buy only when price < high10 × (1 − `dip_pct=0.15`) **and** 5-minute sells ≤ `dip_sell_buy_ratio=1.5` × buys. Otherwise wait. After 30 minutes with no qualifying dip → skip "no dip".
- **high10:** lookback `high10_window_min=10` minutes. A print counts only if it **held** for `high10_hold_s=120` s with no gap longer than `high10_max_gap_s=30` s (`sustained_high`). Not enough continuous history → wait, never guess.

Every normal buy through this wait is flagged `dip_buy=True`. Then `recheck` runs (first failure wins):

| Check | Live rule | Setting | Notes |
|---|---|---|---|
| Already open | never a second buy on an open mint | — | |
| Liquidity vs Scanner | skip if now down **more than 20%** vs Scanner scan liq | `recheck_liq_drop_pct=0.20` | reason "liquidity dropping" |
| Liquidity vs Analyst | skip if now down **≥ 10%** vs Analyst liquidity | `recheck_liq_down_vs_analyst_pct=0.10` | reason "liquidity dropping"; missing Analyst baseline does not block |
| Price run | skip if now up **more than 15%** vs Analyst pass price | `recheck_price_run_pct=0.15` | "ran before the click" |
| Price down vs Analyst | skip if now down **≥ 15%** vs Analyst pass price | `recheck_price_down_pct=0.15` | **Off on dip buys** when `recheck_price_down_on_dip=0` (Option A, approved). Still runs on non-dip buys. Missing Analyst price does not block. |
| Free cash | skip if paper cash < locked size | — | missing cash is a skip |
| Token warnings | skip if FOMO selling is off | — | today usually "unavailable" (no FOMO /coin source) |
| Creator | skip if creator token balance fell since Analyst | — | missing baseline does not block |

`no_buys_tonight` also skips a dip that otherwise passed. Lane: one click per tick; wait if `click_queue` is busy.

**Take profit / trail** (Executor still owns these, `executor.tp_decision` / `process_positions`): sell **50%** when price ≥ entry × `tp_multiple=2.0`; after that, sell **100%** if price ≤ peak × (1 − `trail_pct=0.40`). Uses a price no older than 90 s. Does not move Risk's stop.

## Risk (bot 5) — exits and night flag

Loop in `risk/risk_guard.py` `Guard` every `risk_poll_s=5` s. First hitting rule queues a priority-100 **Sell 100%** on `click_queue` (`Guard.trigger`). The stop only tightens (`desk_schema.tighten_stop`). Unavailable sources are logged, never guessed. Paper clicker: `risk/risk_clicker.py` (refuses to start if mode is not paper).

| Rule | Live value | Setting | Where | Sells? |
|---|---|---|---|---|
| Stop | fires at **−22%** of entry; never looser than hard stop **−25%**. `stop_line = entry × (1 − fire_pct)`, set after buy and only raised | `stop_fire_pct=22` (percent), `risk_hard_stop_pct=25` (percent). Risk does **not** read Brain's `stop_pct` | `desk_schema.fire_stop_pct`, `Guard` evaluate | yes |
| Dead money | open ≥ **3 h** and price still < entry × (1 + **5%**) | `dead_money_hours=3`, `dead_money_min_gain_pct=0.05` | `Guard` evaluate | yes |
| Pulled liquidity | `liquidity.usd == 0`, or down **more than 80%** since the previous Risk poll | `pulled_liq_drop_pct=0.80` | `Guard` evaluate | yes |
| Dev dump | every `dev_check_interval_s=60` s: creator token balance down **more than 50%** since the post-buy baseline | `dev_dump_pct=0.50` | `Guard` evaluate / slow check | yes |
| FOMO warns | every `warnings_check_interval_s=60` s: selling disabled → push, then sell | — | `fomo_warnings`, `Guard` evaluate | yes (source usually unavailable today) |
| No price (polls) | **12** consecutive Risk polls with no DexScreener price → sell | `no_price_polls=12` | `Guard` evaluate | yes |
| Stale price (clock) | **30 s** (monotonic) without a fresh DexScreener tick **or** a new `helius_prices` row younger than 10 s → **one alert per episode**. `sell_queued=false` | `stale_price_s` is **not** in settings; code default `STALE_PRICE_S=30` (read if the key is added). Fresh-Helius window is code `HELIUS_FRESH_S=10` | `Guard.check_stale`, `_stale_alert` | **no — alert only** |
| Night loss | loss tonight ≥ 10% of session-start equity → `no_buys_tonight` | `night_loss_stop_pct=0.10`, plus `night_reset_hour` / `night_timezone` | `Guard.check_night_loss` | **no** |

`plan_b_stop_pct=0.22` and `plan_b_enabled=0` are stored but were **not found in any decision path** (legacy; `stop_fire_pct` is what fires). `lock_stale_s=30` is used by the clicker to wait on a fresh in-flight click (`risk_clicker.py`); a guard-side stale-lock takeover is described as not built in `fomo_web.md`.

Stopping Risk (`risk/stop_risk.sh`) leaves open positions unguarded.

## Paper fills

All buys and sells in paper mode go through `db.paper_fill` (mode must be paper). Cash is kept in sync across `paper_wallet.cash_usd` and `paper_account.cash`. The local bridge (`desk_bridge.py`, 127.0.0.1 only) refuses trades unless mode is paper.

## Change log

- **2026-11-28, 4:18 AM America/Chicago** — Trevor approved the liquidity-tiered ticket cap only: `ticket_tiers=20000:30,50000:60` (stored `updated_at` 4:20:04 AM CT). He declined a $25k liquidity floor (it stays `$10,000`), stricter score scaling, and adding a regime source. Same window: Executor downside re-checks `recheck_price_down_pct=0.15` and `recheck_liq_down_vs_analyst_pct=0.10` were added (Analyst chase-cap default 50% is in Analyst code from this window; the settings key was not seeded).
- **2026-11-28, ~4:51 AM America/Chicago** — Trevor cleared the night-loss flag **for this paper test only**. Risk wrote `desk_flags.night_loss_reset` (`value=1`, `night_key=2026-11-27T18:00:00Z`, `set_at=2026-11-28T10:53:51Z`) with payload `{"since_ts": "2026-11-28T10:53:51Z", "session_start_equity": 726.4}`. That is about $72.64 of remaining night-loss budget (10% of $726.40). The row applies only while `night_key` matches the current night (until noon CT Nov 28).
- **2026-11-28, Option A** — Trevor chose A: skip the price-down-vs-Analyst re-check on dip buys only; keep liquidity −10% vs Analyst, the price-run check, and the −35% crash cut. Setting `recheck_price_down_on_dip=0` (comments: approved 4:54 AM CT; stored `updated_at` 4:58:19 AM CT, when Executor reported it live).

## Unverified / notes

- Analyst chase cap **50%** is the live code/env default and is documented as Trevor's 4:18 AM CT rule, but `chase_cap_h1_pct` is not a row in `settings`. If the env var is unset, 50 applies.
- L4–L8 thresholds and the score formula constants (25k volume, etc.) are hardcoded, not settings.
- `l3_tonight_window_h=18` is live and used; the Scanner README historically called it a placeholder.
- FOMO token-warnings and a live venue API are not configured; those checks stay "unavailable".
- Helius: `risk/helius_feed.py` is a paper-mode prototype (key from env `HELIUS_API_KEY` in a private env file; never log it). The feed is documented in-code as not wired into exit decisions. The stale-price **alert** path will treat a recent `helius_prices` row as fresh if that table exists.
- No regime or lessons table is written today; RED/QUIET/lesson skips are implemented but idle.
- **2026-12-13, ~10:15 AM America/Chicago** — Trevor: trading night now starts at 8 PM CT. `night_reset_hour` changed 12 → 20 (night trade count, night loss stop and session-start equity all reset at 8 PM CT). Desk was paused at the time; nothing restarted.
- **2026-12-22, ~8:20 PM America/Chicago** — Trevor approved both Brain changes and four Brain bug fixes. Added `sizing_stop_pct=0.65` (risk size = free cash × 3% / max(0.22, 0.65); $33.53 full size at $726.40) and `max_exposure_pct=0.15` (open positions + waiting orders ≤ 15% of current equity; trim, or skip "exposure cap" if room < $2). Fixes: waiting orders reserved before the night reset now count toward `max_trades_night`; the night session rolls at 8 PM CT without waiting for a message; order publish + lock + reservation are one transaction; a non-numeric score is skipped and acked. Risk/Executor stop settings unchanged. Earlier-night open losses still count toward the night stop. Brain was not running; the parent starts it.
