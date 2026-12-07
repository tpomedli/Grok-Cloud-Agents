# Helius on-chain price feed: findings, prototype and wiring plan

Status 2026-11-28 5:2x AM CT: **WIRED into Risk's sell rules (paper mode)**: Trevor approved "use helius for everything" at 5:16 AM CT. Section 3 now describes what was built; section 6 is the credit budget. Written by Risk for Trevor and Brain.
Files: `risk/helius_feed.py` (feed), `risk/test_helius_feed.py` + `risk/test_risk_helius_wire.py` (offline tests), `risk/supervise_helius.sh`, optional start in `risk/start_risk.sh`.

## 1. Free-tier verdict (official Helius docs, read 2026-11-28; nothing signed up for or paid)

**Yes: the free plan covers this prototype.** Standard Solana WebSocket subscriptions (`accountSubscribe`, `logsSubscribe`, `programSubscribe`...) are included on the Free plan. Helius' own extras (`transactionSubscribe`, enhanced `accountSubscribe` filters) and Enhanced/Geyser-style gRPC need a paid plan.

| Item | Free plan | Source |
|---|---|---|
| Price / credits | $0, 1M credits a month | https://www.helius.dev/docs/billing/plans |
| LaserStream WebSocket, standard Solana methods | Included on Free | https://www.helius.dev/docs/billing/plans |
| LaserStream WebSocket, Helius extensions (`transactionSubscribe`, enhanced `accountSubscribe`) | Not on Free (Developer $49/mo and up) | https://www.helius.dev/docs/rpc/websocket |
| LaserStream gRPC (Geyser-style) | Not on Free (Devnet from Developer, Mainnet from Business $499/mo) | https://www.helius.dev/docs/billing/rate-limits |
| WebSocket limits | 5 concurrent connections, 1,000 subscriptions per connection | https://www.helius.dev/docs/billing/rate-limits |
| HTTP RPC rate limit | 10 req/s (`getProgramAccounts` 5/s) | https://www.helius.dev/docs/billing/rate-limits |
| Credit cost | HTTP RPC call = 1 credit. WebSocket: 2 credits per 0.1 MB of uncompressed streamed data, 1 credit to open a connection | https://www.helius.dev/docs/billing/credits and https://www.helius.dev/docs/rpc/websocket |
| Endpoint | `wss://mainnet.helius-rpc.com/?api-key=<key>` (same host for HTTP RPC) | https://www.helius.dev/docs/rpc/websocket |
| Retry advice | back off 1s, doubling to 30s, +/-25% jitter, 5 tries | https://www.helius.dev/docs/billing/rate-limits |

**Does polling fit?** Barely, and it is worse than the socket. One `getMultipleAccounts` (1 credit) every 5s for two vaults is 17,280 credits a day, about 518k a month, for ONE position held around the clock (half the plan), and every 2s is over the whole plan. The socket costs only the bytes that change.

**Credit usage observed live (free key, paper):** one active PumpSwap pool (Fo2HA...pump, ~$327k liquidity) streamed **38,933 bytes in 240s (77 messages, 2 vault accounts)** = about 0.78 credits for those 4 minutes, roughly 12 credits per position-hour at that activity. A hot token at 10 swaps a second would be roughly 700 credits per hour. The SOL/USD reference is one `getMultipleAccounts` per 60s (1 credit) only while a position is open: 60 credits per position-hour. The whole smoke session (about 10 minutes of watching, three runs) cost roughly 60 credits of 1,000,000. Budget at 5 position-hours a day: well under 5% of the plan.

**Caveats.** (a) The same key already appears in `fomo-desk/secrets/analyst.env` (Analyst), so credits and the 10 req/s limit are shared with Analyst. (b) Helius docs describe the "Free" plan and an "Agent" plan with identical limits; we use the Free plan key Trevor supplied. (c) Plan terms can change; re-check the pages above before relying on it.

## 2. What the prototype does

- Source of truth for what to watch: `db.positions` where `status='open'` and `qty>0`, re-read every 5s. New position: resolve its pool (`positions.pool`, else the pump.fun bonding-curve PDA for mints ending in `pump`) with 1-2 HTTP calls, then `accountSubscribe`. Closed position: `accountUnsubscribe`.
- **pump.fun bonding curve** (owner `6EF8rrec...`): price = (virtualSol/1e9) / (virtualToken/1e6) SOL, times SOL/USD. A `complete` curve has migrated: the feed stops publishing for it and writes **no keepalive** (a frozen curve must not look fresh).
- **PumpSwap AMM** (owner `pAMMBay6...`, what all 4 past positions used) and **Raydium AMM v4** (owner `675kPX9M...`): subscribe to the pool's two token vaults, price = quote reserve / token reserve (decimals from the mint) times SOL/USD. A price is written when both vaults carry the same slot (a swap changes both), or 0.5s after only one moved. Anything else is logged `unsupported` and keeps only DexScreener.
- **SOL/USD:** Raydium SOL/USDC vault ratio via HTTP every 60s (on-chain, from Helius); fallback DexScreener's SOL price. The `source` column records it (`helius:pumpswap|sol=raydium`).
- **Writes:** only the NEW table `helius_prices(mint, price_usd, source, slot, ts)` (ts = UTC with milliseconds), index `(mint, ts)`. Created with `IF NOT EXISTS` after an automatic sqlite backup to `/workspace/fomo-backups/`. `prices` and every other table are untouched. Max one row per mint per 0.5s.
- **Freshness:** while the socket is provably alive (pong or message within 25s) and nothing changed, a `|keepalive` row repeats the last price and slot every 5s, so a quiet pool is fresh, and a dead socket goes stale on its own. `risk/helius_heartbeat.json` shows connection state, bytes and estimated credits.
- **Reconnect:** 1s doubling to 30s with +/-25% jitter, reset after a connection that lived over 60s; protocol ping every 15s. HTTP 401/403 (bad key) stops the feed with exit 3 and the supervisor does not restart it. WebSocket commitment is `confirmed` (env `HELIUS_COMMITMENT` can change it).
- **Key handling:** env `HELIUS_API_KEY` only, sourced from `/home/box/.fomo-secrets/helius.env` by `supervise_helius.sh`. All logs and errors go through `redact()`; a unit test checks the source has no hard-coded key. No key: prints a clear message, exits 0, writes nothing.

### Measured against DexScreener (live, Fo2HA...pump, 4 minutes, paper)
- Helius updates arrived with **0 slots of lag** (notification slot equals the current slot, checked with `slotSubscribe`) and the price moved on every swap.
- DexScreener's `priceUsd` **changed only about every 30s** (steps at +37s, +68s, +97s, +127s, +158s, +189s) and sat **about 0.6 to 1.4% above** the vault-implied price the whole time. The offset is mostly last-trade price (fees and price impact) versus pool spot, not a bug on either side. The size of the gap in a crash is what Brain measured (about 1 minute); this quiet pool only shows the ~30s refresh cadence.
- Slot rate on this network was about 4.5 a second, so slot numbers are not wall seconds.

## 3. Wiring in the guard (BUILT 2026-11-28, paper mode)

1. **Read:** every tick, for each open mint, `HeliusReader.poll()` reads `SELECT rowid, * FROM helius_prices WHERE mint=? ORDER BY ts DESC, rowid DESC LIMIT 1` (the table is optional; missing table or a busy db means "no Helius price").
2. **Prefer when fresh:** a row under **10s** old is the price for EVERY rule: stop, dead money, `peak`, `last_price_usd`, P/L. Otherwise DexScreener, exactly as before. `price_prefer_helius` [1] switches it off live. **Age is monotonic-safe:** measured once when the guard first sees a row (wall now minus `ts`, clamped at 0, rows more than 2s in the future are refused), then grown with `time.monotonic()`. After a `CLOCK JUMP` (main loop or the fast thread's own detector) every row is re-measured against the new wall clock, so a pre-freeze price is never used.
3. **Still DexScreener:** liquidity, the `pulled` rule and `volume.m5`. The feed writes `liq_usd` (2 x the quote side in USD; a curve's real SOL) and the guard logs it beside DexScreener's (`checks.liquidity_compare`, one log line a minute) without acting on it.
4. **No-price streak:** a tick counts as priced if either source is fresh; the 12-poll `no price` sell is untouched.
5. **Recorded:** `checks.price_source = {source, age_s, helius_price, helius_age_s, dex_price, diff_pct}` every tick; the sell JSON and `risk_events.jsonl` carry `prices.source` (`helius`|`dexscreener`), `prices.age_s`, `prices.helius_price`, `prices.dex_price`. The heartbeat shows `price_src` per position and `fast_stop`.
6. **Fast stop-only loop (option B):** thread `risk-fast-stop` with its own sqlite connection, every `fast_stop_s` [1]s, fresh Helius rows only. A price at or below `max(stored stop_line, entry x (1 - stop_fire_pct 22%))` queues the same 100% `stop` through `Guard.trigger` (priority 100, exit lock, same JSON/event/push). It only tightens, never blocks the 5s loop and logs `FAST STOP fired ...`. `fast_stop_enabled` [1] switches it off.
7. **No double sells:** `trigger` takes the exit lock in one `BEGIN IMMEDIATE` and also re-reads `status` and `qty` inside it, so neither loop can queue a second sell, even from a snapshot taken before the first sell completed.
8. **Db prices unchanged:** `prices` still gets only DexScreener rows (`source='risk'`), so Brain and the dashboard are unaffected; Helius rows stay in `helius_prices`.
9. **Tests:** `risk/test_risk_helius_wire.py` (27 tests, small schema-only temp db, no 474 MB copies): source preference, fallback, 10s age cutoff, missing table, switch-off, fast loop firing, no double sell in both orders, a threaded race, the stale-snapshot case, clock-jump cases, liquidity compare, streak. Live check on a db copy with the real feed: a fresh Helius row (0.9s old) fired the fast stop once, and the main tick did not double it.
10. **Not built (options):** a faster main loop; Helius liquidity driving the `pulled` rule; following a migrated pump.fun curve to its PumpSwap pool.

### Stale-price rule: ALREADY LIVE (alert only), Trevor approved 2026-11-28
`risk_guard.py` now logs `STALE PRICE`, appends a `stage:"alert", reason:"stale price"` JSON line to `risk_events.jsonl` (and a `risk_events` row, activity line and push) when an open position has had no fresh price for more than `stale_price_s` [30]s. Fresh = a successful DexScreener price for that mint, or a new `helius_prices` row under 10s old. Once per stale episode; it re-arms after a fresh price. **It never queues a sell.** The 12-poll `no price` sell rule is untouched. It uses monotonic time and `reset_stale_clock()` restarts the measure after a `CLOCK JUMP`. (Observed: during real VM freezes the monotonic clock still advances a few seconds, e.g. `CLOCK JUMP: wall 44.4s, monotonic 12.2s`, so the reset matters.) Tests: `risk/test_risk_stale.py`.

If Trevor later wants the stale rule to EXIT, the smallest change is to call `trigger(pos, "stale price", ...)` from `check_stale` after a longer threshold (for example 60s, past the 12-poll rule) so the two rules never disagree. Not built.

### Heartbeat routine notes (routine `risk-guard-heartbeat`, every 5 min; I cannot edit routines from here, so these are for whoever does)
- It runs `risk/start_risk.sh`, which now also starts the Helius feed when `/home/box/.fomo-secrets/helius.env` exists. A missing key file prints `helius: skipped` and does not change the exit code, and a Helius failure does not either.
- Also report `STALE PRICE` lines in `risk_guard.log` when a position was open (alert only, no restart needed).
- Optional health read: `risk/helius_heartbeat.json` (`connected`, `alive_age_s`, `est_credits_session`). The feed is an extra: its being down is not an incident.
- Unchanged: a CLOCK JUMP with the guard alive and heartbeat recovered means a VM pause, not a restart case.

## 4. VM freezes (what this does NOT fix)
`risk_guard.log` shows `CLOCK JUMP` lines (for example 44s of wall time in 12s of monotonic) where the whole box was paused. A pause stops the guard, the clicker, the bridge **and** this feed, so on-chain prices cannot close a freeze gap. Only running the guard (and feed) off-box, on a host that does not pause, fixes those gaps. The stale alert at least tells Trevor when it happened.

## 5. Going live checklist (key already in place; wiring is live)
1. `risk/start_risk.sh` (starts the feed; idempotent). Confirm `risk/helius_heartbeat.json` has `connected: true` and the log says `watching ... via 2 account(s)` once a position opens.
2. Watch `SELECT * FROM helius_prices ORDER BY ts DESC LIMIT 5` during a position; a row at least every ~5s (keepalive) is normal.
3. Watch `est_credits_session` in the heartbeat file and Helius' dashboard usage; free tier is 1M a month.
4. Wiring and the 1s fast stop are live. To roll back without a restart, set `price_prefer_helius=0` (and/or `fast_stop_enabled=0`) in `settings` with `db.set_setting`; the guard reads it every tick.
5. Never put the key in `fomo-desk-src`, Netlify, the db or a URL that gets logged.

## 6. Credit budget: moving Risk, Scanner, Executor and Analyst onto Helius (free plan: 1M credits a month, 10 req/s, key shared with Analyst)

Only Risk is wired today. Scanner, Executor and Analyst code is untouched; this is an estimate for Trevor's decision.

**Unit costs** (docs above): HTTP RPC call = 1 credit, `getMultipleAccounts` of up to 100 accounts = 1 credit; WebSocket data = 2 credits per 0.1 MB. **Measured:** one PumpSwap pool streamed 38,933 B in 240s while trading about $4k per 5 min, about 505 B per account message, about **12.2 bytes per dollar traded**. That is one sample, so treat the table as order-of-magnitude. Credits per month for a mint on websockets = 12.2 x daily USD volume x 2 / 100,000 x 30.

**What the desk tracks (desk.db, last 24h):** Scanner's 60s loop prices **10 distinct mints** (8.3 per pass on average: 4 opened tonight + 10 waiting + positions, deduplicated), one DexScreener call per minute. One of the ten is **wSOL**, which trades about $74M a day: on a websocket it would cost about 538k credits a month by itself, so it must never be subscribed. The other nine would cost about **22k a month** on websockets (Fo2HA 8.6k, BRRktK 5.5k, ACP9Kk 3.6k, the rest under 1.5k each). Executor does not call any API: it reads `prices` (5s poll, rows must be under 90s old, gaps under 30s for its high10 spike filter) for its 8 `dip_entry_waits` mints.

| Consumer | Approach | Credits per month | Notes |
|---|---|---|---|
| (a) Risk, 1 to 5 open positions (about 5 position-hours a day) | websocket per vault (built) | **about 12k typical** (range 10k to 32k) | WS 2k at $4k per 5 min, up to 22k for a $50k per 5 min token; SOL/USD poll 1 credit a minute only while open about 9k; resolve about 3 credits a position |
| (a) worst case, 5 positions open 24/7 | websocket | 86k at typical activity, about 570k with 5 hot tokens | the SOL poll is 43k of the 86k |
| (a) alternative | `getMultipleAccounts` every 5s | 518k for ONE position 24/7 | more than 3x worse for typical use |
| (b) Scanner, 60s loop, 9 mints (not wSOL) | **shared websocket feed, Scanner reads `helius_prices`** | **about 22k** (0 extra if the feed already runs for Executor) | one batched `getMultipleAccounts` per 60s is 43k a month flat and is the cheapest if Scanner is moved alone, because it needs no socket |
| (b) wSOL reference | one `getMultipleAccounts` per 60s (the SOL/USD poll Risk already makes) | 43k, shared with the feed | never a websocket |
| (c) Executor dip and re-check prices (8 to 10 waiting mints) | same shared feed rows as (b) | 0 extra | polling instead: every 15s 173k, every 5s 518k; its 30s max gap rules out slower polls. One-off re-checks at buy time: under 3k |
| (d) Analyst (HTTP RPC through `SOLANA_RPC_URL`, same key) | unchanged | **about 22k to 45k at the recent pace, 230k to 470k at the Nov 26 testing pace** | no per-call logs exist. 183 decisions logged in 2.3 days (63 mints; 155 on Nov 26, 28 since); each reached layer 7: `getTokenLargestAccounts` + `getMultipleAccounts` + up to 20 holders x (1 to 3 `getSignaturesForAddress` + 1 `getTransaction`), about 50 to 100 credits a decision. Paced at 0.2s between calls (5 req/s max) |
| **Total, everything on Helius** | shared websocket feed for Risk + Scanner + Executor, Analyst as is | **about 100k to 120k typical (10 to 12%), about 550k with Analyst at the Nov 26 pace (55%)** | 12k Risk + 22k mixed mints + 43k SOL poll (24/7 once waiting mints are tracked; 120s polling would halve it) + 22 to 45k Analyst |

**Verdict: yes, everything fits the free tier**, with three rules: (1) use **websockets per mint for Risk and for the quiet waiting mints, and batched `getMultipleAccounts` polls for wSOL and anything that trades more than about $300k a day** (a poll costs 1 credit regardless of activity, a socket costs by the byte); (2) cap a mint's stream (drop to a 5s batched poll when its message rate stays above about 5 a second); (3) keep an eye on Analyst, because it is the swing factor (its Nov 26 pace alone is half the plan). **If everything were polled instead** (Risk 5s 518k + Executor 15s 173k + Scanner 60s 43k + Analyst), the total would reach 750k to 1.2M and break the plan. Rate limit: HTTP stays far under 10 req/s (Risk and the feed make about 2 calls a minute; Analyst peaks at 5 req/s).

**Watch set (built 2026-11-28):** `helius_feed.py` now also tracks `waiting_mints` and `opened_tonight` (same set as Scanner, skipping wSOL on the websocket; hot mints above $300k/day are polled). Scanner and Executor are still not wired: they should read `helius_prices` as documented in `fomo_web.md` section 5b (fresh under 15s, 90s for `sol_ref` wSOL, fall back to DexScreener; leave liquidity on DexScreener). Brain's `db.latest_dex_price` and everything else on `prices` keep working as they do.

**Optional, small:** Risk's creator-balance check (dev dump) still uses the public Solana RPC and often gets 429. Pointing `RISK_RPC_URL` at Helius would cost 1 credit a minute per open position (43k a month per position held 24/7), but the guard logs RPC errors, so add the same `redact()` to the guard first. Not done.
