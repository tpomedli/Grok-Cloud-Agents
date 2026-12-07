# FOMO desk web playbook (`fomo_web.md`)

Shared playbook for Trevor's 5-bot Solana memecoin **FOMO desk**. It says how a buy or sell gets clicked, who may click, and what counts as done. Updated 26 Nov 2026 to match what is actually built.

**Desk URL:** https://fomo-desk.netlify.app (Trevor's desk app, not fomo.family). It is a static sample copy (deployed 26 Nov 2026, deploy `6b0824cf4d20cff885ef4ac7`): it now shows the Sell buttons and Guarding card on sample data, but has no `/api`, so nothing saves.
**Desk tab for bots (the real one):** http://127.0.0.1:8787/ is the same UI served by `desk_bridge.py`, which reads and writes **`/workspace/fomo-desk/desk.db`**. All clicks go here.
**Mode:** `settings.mode = 'paper'` (Trevor t6u). Every buy and sell is a paper fill (`db.paper_fill`). The bridge refuses any trade unless the mode is paper.

Tags: **BUILT** = exists and was tested. **ASSUMED / TO CONFIRM** = not yet true or not yet decided.

---

## 1. Roles

| Bot | Does | Never |
|---|---|---|
| 1 Scanner | New pools, layers 1–3, 60s DexScreener loop → `prices`, `candidates`, `waiting_mints` | trades |
| 2 Analyst | 8 layers + score → Brain | trades |
| 3 Brain | Sizes from free cash/score/liquidity. Enforces **`min_pool_liquidity_usd`** (pre-buy liquidity floor, currently **25000**, set by Brain), `max_trades_night`, and night stop. Locks `sizeUsd` and writes `dip_entry_waits`. | picks coins, clicks |
| 4 Executor | Buy + take-profit (50% at `entry×tp_multiple`, 40% trail) on the desk tab | changes size, 2nd buy, averages down, sells while the exit lock is held |
| 5 Risk | Owns every open position: 5s guard, queues top-priority 100% sells | moves the stop down, pauses with positions open, invents data |

All bots share **one db: `/workspace/fomo-desk/desk.db`** (Trevor t4u). Shared schema changes are additive only.

---

## 2. Desk tab — real selectors (BUILT)

Header: `#paper-mode-badge` (reads `Paper mode — desk.db (local bridge)` on the bridge, `Paper mode — sample data` on Netlify), `#free-cash`, `#equity`.
Status bar: `#status-bar` / `data-testid="status-bar"`.

**Candidates pane:** tabs `#tab-desk`, `#tab-buy`. Coin cards are `data-testid="coin-card"`, `#coin-card-{mint}`, `data-mint`. On the bridge, cards are Brain-locked orders (`dip_entry_waits.status='waiting'`). Empty state reads `No Brain-locked orders waiting.`
**Buy tab:** `#contract-address`, `#buy-amount-usd` (`amount-usd`), `#quote-amount-out`, `#quote-price-impact`, `#checks-list`, `#buy-button` (label `Buy (SYMBOL)`).

**Open positions pane:**

| Element | Selector | Notes |
|---|---|---|
| Guarding card | `data-testid="guard-card-{SYM}"`, `#guard-card-{SYM}`, `data-mint` | Title `Guarding`; changes to `Exiting` (red) while a sell is queued |
| Stop pill (red) | `data-testid="pill-stop-{SYM}"` | `stop -25%` (hard stop) |
| Fire pill | `data-testid="pill-fire-{SYM}"` | `fires -22%` (where Risk actually fires) |
| Trail pill (green) | `data-testid="pill-trail-{SYM}"` | `trail 40%` |
| Queued-sell banner | `data-testid="guard-queued-{SYM}"` | `Risk sell queued #ID • reason — click Sell 100%` |
| Risk heartbeat chip | `data-testid="risk-heartbeat"` | `Risk guard Ns ago • poll ok` (`STALE` if older than 60s) |
| Queue chips | `data-testid="queue-item"`, `data-queue-id` | open `click_queue` rows |
| Position row | `data-testid="position-row"`, `data-mint` | Columns: Symbol, **Sell**, Mint, Entry, Current, High10, Peak, TP done, Trail stop, Take-profit |
| **Sell 50%** | `#sell-50-{SYM}`, `data-testid="sell-50-{SYM}"`, `data-mint`, `data-pct="50"` | disabled when `tp_done`, when the exit lock is held, or while busy |
| **Sell 100%** | `#sell-100-{SYM}`, `data-testid="sell-100-{SYM}"`, `data-mint`, `data-pct="100"` | gets class `is-queued` (pulsing red) and `data-queue-id` when Risk has queued a sell |

`{SYM}` is the symbol with any character outside `[A-Za-z0-9_-]` replaced by `_`. Two positions with the same symbol would collide, so **always match on `data-mint`**, not the id.

Status text: `Clicking Buy...` → `Bought • verified`; `Clicking Sell N% SYM...` → **`Sold • verified`**. On failure: `Buy not verified: …` / `Sell not verified: …`. Netlify sample mode shows `… • sample only (not saved)` instead.

Activity (`#activity-feed`, from `activity_log`): `Bought {qty} {SYM} / Executor • {time} CT / ${usd} ({pct}% of cash)` · `Sold {50|100}% {SYM} / {Risk|Executor|Manual} • {time} CT / ${usd} ({reason})` · `Queued Sell 100% {SYM} / Risk • {time} CT / {reason} / {P/L}`.

The page refreshes `/api/state` every 5s on the bridge.

---

## 3. Bridge API (BUILT, `desk_bridge.py`, bound to 127.0.0.1:8787 only)

- `GET /api/state`: balances (paper), coins, positions (`stop_line`, `peak`, `tp_done`, `sell_pending`, `queued_sell`, P/L), activity, queue, Risk heartbeat, and pill settings.
- `POST /api/buy {mint, usd, symbol?}`: refuses if the mint is already open or there is no db price. Paper-fills at the latest `prices` row; sets `peak`, `stop_line`, `tp_done=0`; marks `dip_entry_waits` filled.
- `POST /api/sell {mint, pct: 50|100, actor?, queue_id?}`:
  - **100%**: if the position holds an exit lock, this click fulfils that queued Risk sell (`close_reason` = the Risk reason). Otherwise it creates its own row (`manual_sell`, or `executor_trail` when `actor=executor`).
  - **50%**: Executor TP. Refused if the exit lock is held or `tp_done` is set. Sets `tp_done=1`.
  - Returns `verified:true` only after re-reading the db (100% → position `closed`; 50% → qty halved).

Start: `/workspace/fomo-desk/start_bridge.sh` (pid in `run/bridge.pid`, log in `logs/bridge.log`).

---

## 4. Click lane + exit lock (BUILT)

`click_queue` priorities: **100 Risk sell > 50 Executor TP/trail > 10 Executor buy**.

- **Exit lock** (Trevor t6u): `positions.sell_pending` holds the `click_queue.id` of the one in-flight sell (`exit_lock_at` holds when it was set). While it is set, no second Risk trigger and no Executor TP can queue on those tokens. The lock clears only when the sell is **verified** (`done`) or **failed**.
- When Risk queues a sell, it also cancels queued Executor TP/buy rows for that mint.
- A failed paper fill (nothing sold) sets the row to `failed` and releases the lock, so the next trigger can queue again without risking a double-sell.
- Rows move `queued → in_progress → done|failed|cancelled`.
- **ASSUMED / TO BUILD:** stale-lock takeover (`lock_stale_s` = 30) is a setting, but no code uses it yet. The desk's own `state.busy` flag only stops double clicks within one browser tab.

---

## 5. Risk guard (BUILT, `/workspace/fomo-desk/risk/risk_guard.py`)

Every `risk_poll_s` [5] seconds: **one** call to `https://api.dexscreener.com/tokens/v1/solana/{mints}` for all open mints plus waiting mints (it splits into more calls only past 30 mints). Writes `prices` rows (`source='risk'`, `price_usd`, `liquidity_usd`, `volume_m5`, `volume_h1`). Then, for each open position, the first rule that hits wins:

1. **stop**: `price <= stop_line`. `stop_line = entry × (1 − stop_fire_pct)` [22], never looser than `risk_hard_stop_pct` [25]. It is set at the first poll after the buy and **only ever raised**.
2. **dead money**: open ≥ `dead_money_hours` [3] and `price < entry × (1 + dead_money_min_gain_pct)` [5%].
3. **pulled**: `liquidity.usd == 0`, or a drop of more than `pulled_liq_drop_pct` [80%] since the previous Risk poll.
4. **dev dumping** (every 60s): creator token balance, read via Solana RPC `getTokenAccountsByOwner`, down more than `dev_dump_pct` [50%] from the baseline. The creator wallet comes from `positions.creator`/`meta.creator`, else the Rugcheck public report. The baseline is the first reading after the buy (`creator_baseline_ts`).
5. **FOMO warns** (every 60s): `tokenWarnings.disableSelling == true` or `selling == false`. Risk pushes `FOMO turned selling off for X` first, then queues the sell.
6. **no price**: `no_price_polls` [12] polls in a row with no price. A DexScreener HTTP error also counts as no price.
7. **night loss**: realized (tonight's `paper_fills.realized_pnl_usd`, frozen at each sell against the cost basis at that fill) plus unrealized on open positions, when that loss is **greater than or equal to** `night_loss_stop_pct` × `paper_account.session_start_equity` (same side as Brain). Risk sets `desk_flags` key `no_buys_tonight` (value `1`, `night_key`) and publishes `bus.brain {type:'risk_no_buys_tonight'}`. This is not a sell. If `realized_pnl_usd` is set it is used; if it is NULL but `cost_basis_usd` is set, realized is `(price - cost_basis_usd) * qty` (same fallback as `brain.night_pnl`). A sell with both NULL is counted as unknown and never re-derived from the position's current `entry_price` (averaging would rewrite history).

**Night-loss reset (Trevor-approved paper test, 2026-11-28 4:51 AM CT).** To restart the loss budget inside the same night without touching `paper_account` (Brain owns it), Risk writes **`desk_flags` key `night_loss_reset`**: `value='1'`, `night_key` = the current night key (e.g. `2026-11-27T18:00:00Z`), `set_by='risk'`, `set_at`, `reason`, and `payload` JSON `{"since_ts": "<ISO Z>", "session_start_equity": <float>}`. While `night_key` equals the current night's key (a reset for another night is ignored; so is a malformed payload), the night-loss rule (`Guard.night_reset` / `check_night_loss`, and `brain.night_loss_reset` / `brain.night_pnl(opened_since=...)`) counts: realized = sell fills with `ts >= max(night_start, since_ts)`; unrealized = only open positions with `opened_at >= since_ts`; limit = `night_loss_stop_pct` × payload `session_start_equity` (not `paper_account.session_start_equity`). Same `>=` side as before. A re-trip writes `no_buys_tonight` again (payload adds `night_loss_reset_since_ts`). To end a reset early, delete the `night_loss_reset` row. Active now: `since_ts=2026-11-28T10:53:51Z` (4:53 AM CT), equity `726.40`, limit `72.64`. `no_buys_tonight` was cleared after the guard restart at 10:58 UTC and stayed cleared.

**Stale-price ALERT (Trevor-approved, alert only, never a sell).** If an open position goes more than `stale_price_s` [30] seconds without a fresh price, the guard logs `STALE PRICE`, appends `{"bot":"risk","stage":"alert","reason":"stale price","sell_queued":false,...}` to `risk_events.jsonl` and `risk_events`, adds an activity line and pushes `STALE PRICE: SYM has had no fresh price for Ns (alert only, no sell)` (kind `risk_stale_price`). Fresh = a successful DexScreener price for that mint, or a *new* `helius_prices` row under 10s old (once that table exists). It uses monotonic time, so a VM freeze never raises it, and `reset_stale_clock()` restarts the measure after a `CLOCK JUMP`. One alert per stale episode; it re-arms only after a fresh price. `stale_price_s=0` disables it. The 12-poll `no price` sell rule is unchanged and still fires on its own.

Unavailable sources are recorded as `"unavailable: …"` in `checks`, never guessed. Today: warnings always `unavailable` (no FOMO warnings source; `FOMO_API_BASE` is unset). Public RPC often returns 429, which also logs `unavailable`.

**On a trigger:** Risk queues a priority-100 Sell 100% and takes the exit lock. It writes JSON to `risk_events` and `risk/risk_events.jsonl`, adds an `activity_log` line, and pushes (`bus.push` + `pushes`) `Stopped {SYM} • {P/L%} • {±$N}` (for example `Stopped TST • -22% • -$22.50`, or `Stopped X • P/L unknown • no price`) with payload `button: {label:'FOMO', url: desk URL}`.

**Heartbeat:** written only by the main loop after each tick, `risk/heartbeat.json` = `{ts, pid, last_poll_ok, mode, open, fetch, triggers, error, db, tick_s, gap_s, tick_no, clicker, all_ok}`. If the loop blocks, `ts` stops advancing. Alarm if `ts` is more than 60s old or `last_poll_ok` is false (the desk chip shows `STALE`).

**Stall-proofing (t17u):** the 5s loop never waits on a slow source. DexScreener runs under a hard 6s total deadline (covers hung DNS; after 4 hung calls it fails fast, counted as no price). The 60s creator-balance (RPC), Rugcheck lookup and FOMO-warnings checks run in worker threads with a 20s total deadline, and the tick only starts them and reads finished results. No sleeps or retry loops (a 429 is `unavailable`, retried at the next 60s check). The guard's sqlite `busy_timeout` is 1.5s; a locked db costs one tick and the same rule fires on the next tick. Prices are written in one transaction. A watchdog thread logs `STALL: tick #N running Xs, blocked in phase=...` when a tick exceeds 15s (log only, never the heartbeat). Every minute the log gets `tick-stats ticks=N max_gap=Xs max_tick=Ys`. `CLOCK JUMP ... box/VM was paused or frozen` marks a frozen box, which nothing in-process can prevent. Stale heartbeats during a freeze clear on their own within one tick after resume; restarting the guard does not help.

Run: `risk/start_risk.sh` (setsid + nohup supervisor, restarts 5s after any exit). Stop: `risk/stop_risk.sh`, which **leaves positions unguarded** and pushes an alert if any are open. Files: `risk/risk_guard.pid`, `risk/risk_guard.log`, `risk/risk_guard.out`, `risk/heartbeat.json`, `risk/risk_events.jsonl`.

### Risk clicker (BUILT, `/workspace/fomo-desk/risk/risk_clicker.py`)

Auto-clicks queued Risk sells on the local desk. **Paper only**: refuses to start unless `mode == paper` (exit 3, supervisor waits 60s) and does nothing while the mode is anything else.

- Loop every `clicker_poll_s` [1]. Keeps a headless Chrome warm (CDP port 9334, profile `run/chrome-risk`).
- For each `click_queue` row `kind='risk_sell' AND status='queued'` (highest priority, oldest first): opens http://127.0.0.1:8787/, waits for `[data-testid^="sell-100-"][data-mint="{mint}"]` with `data-queue-id` equal to the row id (the position's exit lock), clicks it **once** with a real mouse event, and waits up to `clicker_verify_timeout_s` [20] for the db to show the row `done` and the position `closed` (and the status bar `Sold • verified`).
- **One click per queued sell:** it only clicks a row that is still `queued`. A row that is `in_progress` or `done` is never clicked again. The bridge also refuses a second `/api/sell` on an in-flight row (HTTP 409), so a double click cannot sell twice.
- **Bounded retries:** a click is repeated only when the db proves nothing started (row still `queued`), at most `clicker_max_attempts` [3] per row. Sells that fail (nothing sold) are also counted per position over 15 minutes. On give-up it marks the row `failed`, releases the exit lock, sets `positions.sell_blocked_until` (+`clicker_giveup_backoff_s` [300]s, during which the guard does not re-queue), and writes a push `Risk sell FAILED for X …` (with FOMO button), an activity line, and a `risk_events` JSON with `stage:"clicker_gave_up"`.
- **Lane:** if another click is `in_progress` and fresh (< `lock_stale_s` [30]s) it waits and never clicks over it. If the position was already closed, the queued row is cancelled and the lock released.
- **Outputs on success:** `risk_events` + `risk/risk_events.jsonl` JSON with `stage:"clicked"`, `status:"Sold • verified"`, `reason`, `prices` (entry, fill price, proceeds), `pnl`, `checks`, `link`; plus an `activity_log` line `Risk clicker: Sell 100% X • Sold • verified / Risk • time CT / reason / $proceeds`. (The bridge also logs `Sold 100% X / Risk … (reason)` and pushes `Sold …`.)
- **Heartbeat:** `risk/clicker_heartbeat.json` every loop (`ok`, `bridge_ok`, `chrome_ok`, `queued`, `clicks`, `last_result`, `error`). The guard's `risk/heartbeat.json` embeds it as `clicker{}` and sets `all_ok` (guard poll ok AND clicker ok and fresh < 60s). The desk shows a `Risk clicker Ns ago • ready` chip (`data-testid="clicker-heartbeat"`).
- Files: `risk/risk_clicker.pid` (supervisor + child), `risk/risk_clicker.log`, `risk/risk_clicker.out`. Python: `/workspace/fomo-desk/venv-risk/bin/python` (has `websocket-client`, `requests`).

**Start everything with `risk/start_risk.sh`**: it is idempotent and starts only what is down (guard, local bridge, clicker), exiting 0 when all are up. The 5-minute heartbeat routine can call it and check `risk/heartbeat.json`: `ts` older than 60s or `all_ok:false` means something is down. `risk/stop_risk.sh` stops guard and clicker (leaves positions unguarded).

### Risk JSON (BUILT)

```json
{"bot":"risk","order":"risk-sell-7","queue_id":7,"position_id":3,"mint":"…","symbol":"X",
 "side":"sell","pct":100,"status":"queued","reason":"stop",
 "prices":{"entry":1.0,"price":0.775,"peak":1.0,"stop_line":0.78,"liquidity_usd":10000,"liquidity_prev":10000,"volume_m5":123},
 "pnl":{"pct":-22.5,"usd":-22.5},
 "checks":{"price":"ok","stop":{"hit":true,"stop_line":0.78,"fire_pct":0.22},"dead_money":"…","pulled":"…",
           "dev":"…","fomo_warnings":"unavailable: no FOMO token-warnings source configured","no_price_streak":0},
 "link":"https://fomo-desk.netlify.app","pair_url":"https://dexscreener.com/solana/…","ts":"…Z"}
```

---

## 5b. Helius on-chain price feed (WIRED into Risk's sell rules, paper mode; Trevor approved "use helius for everything" 5:16 AM CT)

`risk/helius_feed.py` follows the **same mint set Scanner's 60s loop prices**: open positions, `waiting_mints` (`state='waiting'`), and `opened_tonight` rows inside `opened_tonight_window_h` [24] hours. Each mint is written to the **new** table `helius_prices(mint, price_usd, source, slot, ts, liq_usd, tracked_reason)` (additive; `prices` is never touched). `tracked_reason` is `position`, `waiting`, or `opened_tonight` (a mint in more than one place gets the highest: position > opened_tonight > waiting). Pump.fun curves are priced from virtual reserves; PumpSwap and Raydium v4 pools from their two vault balances. SOL/USD comes from the Raydium SOL/USDC vaults (HTTP `getMultipleAccounts`, every 60s), else DexScreener; `source` says which (`helius:pumpswap|sol=raydium`). `liq_usd` is the liquidity implied by the reserves (2 x quote side; curves: real SOL), comparison only. While a source is alive and nothing changed it writes a `|keepalive` row every 5s.

**How each mint is followed:**
- **wSOL** (`So11111111111111111111111111111111111111112`) is **never** subscribed by websocket. Its USD price is the 60s poll already used as the SOL/USD reference, also written to `helius_prices` with `tracked_reason='sol_ref'`.
- Mints whose latest DexScreener `volume.m5 * 288` (else `volume.h1 * 24`) is **above $300k/day** are priced with batched `getMultipleAccounts` polls every 15s, not a websocket (keepalives every 5s keep the row fresh).
- Everything else uses one websocket (`accountSubscribe`) on the pool or vault accounts. Open positions have top priority. If the free-tier cap (1,000 subscriptions per connection; we stay under 900) is close, **waiting mints are dropped first**, then `opened_tonight`. Positions are never dropped.
- The mint set is re-read from the db every 5s (cheap SQL). New mints are resolved over HTTP (at most 5 per pass, positions first). Dropouts are unsubscribed immediately. Volume (ws vs poll) is re-checked every 30s.

**Guard wiring (`risk_guard.py`):** unchanged by the wider watch set. It already keys only on `mint` plus a freshness under 10s.
- **Price for every rule** (stop, dead money, `peak`, `last_price_usd`, P/L) = the newest `helius_prices` row for the mint while it is **under 10s old**, else DexScreener. Ages are monotonic-safe; after a `CLOCK JUMP` every row is re-measured. Setting `price_prefer_helius` [1] turns it off (0 = DexScreener only) without a restart.
- **Still DexScreener:** liquidity, the `pulled` rule and `volume.m5`. The Helius reserve liquidity is only logged beside DexScreener's (`checks.liquidity_compare`, and a log line a minute).
- **No-price streak:** a tick counts as priced if either source is fresh. The 12-poll `no price` sell is unchanged.
- **Recorded:** every tick's `checks.price_source` and the sell JSON's `prices.source` (`helius`|`dexscreener`), `prices.age_s`. The heartbeat has `price_src` per open position.
- **Fast stop-only loop:** thread `risk-fast-stop`, own sqlite connection, every `fast_stop_s` [1]s, fresh Helius rows only, same 100% `stop` through `Guard.trigger`. `fast_stop_enabled` [1] switches it off.
- **No double sells** between the loops: `trigger` re-reads `status`/`qty` inside the exit lock.
- **Stale price (section 5) stays alert only.** A new fresh Helius row counts as a fresh price.

**How Scanner and Executor should read `helius_prices` (not wired; their code is untouched):**

```sql
SELECT price_usd, slot, ts, source, liq_usd, tracked_reason
  FROM helius_prices
 WHERE mint = ?
 ORDER BY ts DESC, rowid DESC
 LIMIT 1;
```

- **Freshness:** treat the row as fresh when `(now - ts)` is under **15 seconds** (the feed writes a real or `|keepalive` row at least every 5s for websocket and polled mints). If the row is missing or older, **fall back to DexScreener** exactly as today. For Executor, this 15s cap is well inside `executor_price_max_age_s` [90] and `high10_max_gap_s` [30]; using a looser cap than 30s would break the spike filter.
- **wSOL:** there is no websocket. A `tracked_reason='sol_ref'` row is written about every 60s. Use a longer freshness window for that mint only, up to **90 seconds**, and fall back to DexScreener when it is older or missing.
- **Do not use `liq_usd` for the pulled rule, Executor liquidity checks, or `volume.m5`.** Those stay on DexScreener (`prices.liquidity_usd`, `prices.volume_m5`). `liq_usd` is comparison only.
- **Do not call Helius from Scanner or Executor.** The feed already pays for the credits; just read the table. `prices` (DexScreener, `source='risk'` or Scanner's own rows) stays the fallback and is what Brain's `db.latest_dex_price` already uses.
- A `|keepalive` in `source` is a valid fresh price: the reserves have not changed, the socket or poll is alive.

- **Key:** env `HELIUS_API_KEY` only, loaded from `/home/box/.fomo-secrets/helius.env` by `risk/supervise_helius.sh`. Never in the db, the repo, `fomo-desk-src` or Netlify; all logs redact `api-key=`. The guard never sees the key (it only reads `helius_prices`). No key file: `start_risk.sh` prints `helius: skipped` and the guard falls back to DexScreener on its own.
- **Run:** `risk/start_risk.sh` starts the feed as an optional fourth process (pidfile `risk/helius_feed.pid`, log `risk/helius_feed.log`, status `risk/helius_heartbeat.json` with `by_reason`, `ws_mints`, `poll_mints`, `skipped_wsol`, and estimated credits). `risk/stop_risk.sh` stops it too.
- **Credits (key shared with Analyst, 1M a month, 10 req/s):** see `risk/HELIUS_PLAN.md` section 6. wSOL must never be subscribed by websocket.
- **Limits:** VM freezes stop the guard and the feed alike (only an off-box runner fixes those). A migrated pump.fun curve (`complete`) is not followed to its PumpSwap pool yet.

---

## 6. Browser flows

### Buy (Executor)
1. Open http://127.0.0.1:8787/. Check that the badge reads `desk.db (local bridge)` and the heartbeat chip is not stale. If not, stop and alert.
2. Click the `coin-card` whose `data-mint` is the order mint. Confirm `#contract-address` equals the mint.
3. Confirm `#buy-amount-usd` equals Brain's `sizeUsd`. Wait for `#quote-amount-out`. Skip if impact shows `(too high)`.
4. All re-checks in `#checks-list` must pass (liquidity −20%, price +15%, free cash, warnings, creator, dip/crash). Then click `#buy-button` once.
5. Done only when the status shows `Bought • verified`. Otherwise never re-click; alert instead.

### Take profit 50% (Executor)
Trigger: `price >= entry × tp_multiple` and not `tp_done`. If `sell-50-{SYM}` is disabled (exit lock or `tp_done`), do nothing. Otherwise click it once and wait for `Sold • verified`. Activity reads `Sold 50% … (take profit)`.

### Sell 100% (Risk sell queued, or Executor trail)
Find the `position-row` by `data-mint`. If `sell-100-{SYM}` has `data-queue-id`, that click fulfils the Risk sell. Click once, wait for `Sold • verified`, and confirm the row is gone. On `Sell not verified`, alert and do not loop. Risk will re-queue only after the row is `failed` and the lock is released.

### Token warnings
The desk shows `tokenWarnings` as `{buying, selling}` (true = allowed); `disableSelling: true` is also honoured. On the bridge, coins currently have `tokenWarnings: null` (unknown) because no source exists.

---

## 7. Failure handling

| Case | Action |
|---|---|
| Badge not `desk.db`, page blank, heartbeat STALE | stop, alert, no click |
| `Sell not verified` / `failed` row | alert; nothing was sold; never auto re-click |
| Exit lock held | no TP, no second Risk queue |
| No db price | bridge refuses buy/sell (never invents a price) |
| mode ≠ paper | bridge refuses (HTTP 403) |
| Selling disabled | push `FOMO turned selling off for X`, queue `FOMO warns`, alert if the sell fails |
| Price impact too high / quote timeout | skip (Executor rules: wait 10s, reload once) |

---

## 8. Settings (in `desk.db.settings`)

| Key | Value | Owner / note |
|---|---|---|
| `mode` | `paper` | Trevor t6u |
| `stop_fire_pct` | `22` (percent) | Risk fire line, Trevor t6u |
| `risk_hard_stop_pct` | `25` (percent) | Risk hard stop |
| `stop_pct` | `0.22` (fraction) | **Brain's sizing key; Risk never reads it** |
| `min_pool_liquidity_usd` | `25000` | **Pre-buy liquidity floor; Brain enforces** |
| `dead_money_hours` / `dead_money_min_gain_pct` | `3` / `0.05` | Risk |
| `pulled_liq_drop_pct` / `dev_dump_pct` | `0.80` / `0.50` | Risk |
| `no_price_polls` / `risk_poll_s` | `12` / `5` | Risk |
| `dev_check_interval_s` / `warnings_check_interval_s` | `60` / `60` | Risk |
| `stale_price_s` | `30` (default; not stored; `0` disables) | Risk stale-price alert |
| `trail_pct` / `tp_multiple` | `0.40` / `2.0` | Executor |
| `night_loss_stop_pct` | `0.10` | Brain default — **TO CONFIRM** |
| `plan_b_stop_pct` | `0.22` | legacy alias; superseded by `stop_fire_pct` |
| `lock_stale_s` | `30` | clicker waits on a fresh in-flight click; stale-lock takeover by the guard is still not built |
| `clicker_max_attempts` / `clicker_verify_timeout_s` | `3` / `20` | Risk clicker |
| `clicker_giveup_backoff_s` / `clicker_poll_s` | `300` / `1` | Risk clicker |

New schema (additive): `positions` + `peak, stop_line, tp_done, creator, creator_balance_at_buy, creator_baseline_ts, no_price_streak, last_liq_usd, last_price_usd, last_poll_ts, sell_pending, exit_lock_at, sell_fail_count, sell_blocked_until`; `click_queue` + `click_attempts`; `prices` + `volume_m5, source`; `paper_fills` + `cost_basis_usd, realized_pnl_usd, cost_basis_source` (per-fill cost basis, written by `db.paper_fill`, backfilled from fill history only); new tables `click_queue`, `activity_log`, `desk_flags` (also in `schema.sql`), `risk_events`.

---

## 9. Safety rules

Never invent data. The stop only tightens. Never wait for a bounce. One sell in flight per position (exit lock). Never re-click an unverified order. Never a second buy on an open mint. Paper fills only until Trevor switches the mode. Do not stop Risk while positions are open.

## 10. Open questions / still blocking

1. **Executor TP / buys are still not automated.** The clicker only handles Risk sells. Executor buys and take-profits still need a person or an Executor clicker on http://127.0.0.1:8787/.
2. **Note for Brain (do not edit Brain from Risk):** Brain already reads `desk_flags.no_buys_tonight` and already uses `paper_fills` for realized night P/L, but `brain.night_pnl` still joins each sell to the position's *current* `entry_price`. After an average-up, that rewrites earlier realized P/L. Change `night_pnl` to sum `paper_fills.realized_pnl_usd` for tonight's sells (skip NULL; never fall back to `positions.entry_price`). Full patch is in the Risk report for t11u. `BRAIN.md` line 67 still describes the old join.
3. **FOMO token-warnings source:** none exists, so `FOMO warns` can't fire for real until one is wired in (`FOMO_API_BASE/coin/{mint}` or similar).
4. **Creator RPC:** the public mainnet RPC rate-limits (429), so the dev check is often `unavailable`. A private RPC (`RISK_RPC_URL`) would fix this. Trevor's call.
5. **The clicker has not clicked a real sell yet** on the live db (no positions have been opened). It is proven end to end only on db copies with a throwaway bridge, plus a live read-only smoke test.
6. **The Netlify copy can never save fills**; only the local bridge can. If the box sleeps, both the bridge and the guard stop.
