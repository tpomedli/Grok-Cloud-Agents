# FOMO Overnight Desk – shared scaffold + Scanner (bot 1 of 5)

Python 3 (stdlib + `requests`). Bots talk **only** through `bus.py` and the shared SQLite db. **FOMO is the truth; the db is a copy.**

```
/workspace/fomo-desk/
  schema.sql   db.py     SQLite schema + access (desk.db, WAL)
  bus.py                 message bus + push helper
  links.py               URL constants/helpers (FOMO URLs are TODO)
  api.py                 FOMO desk API client (env-configured, NotConfigured otherwise)
  dexscreener.py         DexScreener public API helpers
  filters.py             Layers 1-3 (Scanner-drafted defaults)
  scanner.py             Scanner bot (CLI + main loop)
  tests/test_offline.py  offline unit tests: python3 -m unittest discover -s tests
  logs/scanner.log
```

## Database (`desk.db`, override path with `FOMO_DESK_DB`)
All timestamps ISO-8601 UTC text (`2026-11-26T03:17:00Z`). Always `db.connect()` per bot/thread; `db.init_db()` is idempotent (safe to call at every bot start).

| table | purpose |
|---|---|
| `positions` | mint, pool, symbol, status `open`/`closed`, entry_price, qty, opened_at, closed_at, close_reason, exit_price, `source` (`executor`/`adopted`/…), meta json. Unique index: one OPEN row per mint. |
| `waiting_mints` | mint, pool, added_at, `state` (`waiting` = Scanner prices it), meta |
| `candidates` | mint, pool, dex, symbol, `liquidity_usd`, **`scanner_liq_usd`** (immutable scan-time liquidity – Analyst layer 5 compares against it), price_usd, pool_created_at, source, `layers_1_3` json, `status`, `reject_reason`, ts, raw (DexScreener pair json). UNIQUE(mint,pool). Status: `forwarded` (3/3 green, published to bus.analyst), `rejected`, `pending_rules` / `forwarded_untested` (only if a layer returns 'pending'). |
| `prices` (+ view `latest_prices`) | mint, pool, price_usd, liquidity_usd, volume_h1, price_change_h1, ts, raw json. Scanner appends a row per mint per 60 s. |
| `opened_tonight` | mints opened this session (Executor should INSERT when it opens a position; Scanner does for adopted ones). Priced for `opened_tonight_window_h`. |
| `settings` | key/value/description – **all [bracketed] numbers**, text-valued; read with `db.get_setting(conn, key, cast, default)`. |
| `pushes` | log of human pushes (kind, message, payload, bus_id) |
| `bus` | the message bus |
| `api_snapshots` | latest FOMO `/balances` and `/state` poll per endpoint |
| `paper_wallet` | singleton paper cash (`cash_usd`, started_at, updated_at). Holdings are **not** stored here — they are open rows in `positions`. |
| `paper_account` | Brain's pre-existing cash row (`cash`). `db.set_paper_cash` / `paper_fill` keep this equal to `paper_wallet.cash_usd`. |
| `paper_fills` | audit log of every simulated fill |

## Bus (`bus.py`)
Table `bus(id, topic, sender, payload json, ts, acked_by json-array)`. Topics: `bus.analyst`, `bus.brain`, `bus.risk`, `bus.executor`, `bus.push`.
```python
import bus
mid = bus.publish("bus.brain", {"mint": "..."}, sender="analyst")
for m in bus.consume("bus.brain", consumer="brain", since_id=0, limit=100):   # unacked by 'brain', oldest first
    handle(m["payload"]);  bus.ack(m["id"], "brain")
bus.consume(topic, consumer, since_id=N, include_acked=True)   # cursor-style reading
bus.push("adopted", "text for the human", sender="scanner", payload={...})     # bus.push + pushes log
```
Delivery is at-least-once and per consumer (one consumer's ack never hides a message from another). Messages are never deleted.

`bus.analyst` payload from Scanner: `{mint, pool, dex, symbol, liquidity_usd, scanner_liq_usd, price_usd, pool_created_at, layers_1_3, status, source}`.
`bus.push` payload: `{kind, message, data}`; kinds from Scanner: `adopted`, `closed_not_found`, `scanner_crash`.

## Scanner
```
python3 scanner.py run            # main loop (reconcile first; on any exception: log, push, reconcile, resume)
python3 scanner.py reconcile | price-once [--extra-mints a,b] | pools-once | api-once | init
```
* **Reconcile** (`scanner.reconcile()`): `/balances` is truth. Held on FOMO but not open in db → insert `positions(source='adopted')` at API qty/entry_price + `opened_tonight` + push. Open in db but absent → close `'not found on FOMO'` + push. If the API is unconfigured/erroring/unparseable the db is left untouched.
* **`scanner.pre_buy_check(mint)`** – call before EVERY buy. Fresh `/balances`; returns `False` if held (or open in db), `True` if OK. Raises `api.NotConfigured`/`api.ApiError` if FOMO can't be checked → **treat as no-buy**.
* **Price loop** every `price_loop_interval_s` [60]: DexScreener `tokens/v1/solana/<≤30 mints>` for open positions + `waiting_mints.state='waiting'` + `opened_tonight` → `prices`. Pool = the position/waiting pool if known, else highest-liquidity pool where the mint is the base token.
* **API poll** every `api_poll_interval_s` [60] into `api_snapshots` (skipped if not configured). `reconcile_on_poll=1` also reconciles each poll (off by default so it can't race the Executor's own inserts).
* **New-pool sources** every `pool_scan_interval_s` **[45]** s (pluggable, setting `pool_sources`, default `dexscreener,geckoterminal`): mint feeds are unioned, resolved with one DexScreener batch lookup, highest-liquidity pool per mint. Feeds: `dexscreener` (token-profiles/latest + token-boosts/latest), `geckoterminal` (`/networks/solana/new_pools`, true new-pool feed incl. PumpSwap/Raydium/Meteora), `fomo` (stub – FOMO has no documented feed). Add a feed = subclass `MintFeed` in scanner.py and register in `FEEDS`.

### Layers 1-3 (SCANNER-DRAFTED DEFAULTS – Trevor can edit; all are rows in `settings`)
Any red = candidate stored as `rejected` with `reject_reason` (not re-evaluated; logged `REJECT`). 3/3 green = `forwarded` + published on `bus.analyst`. Layers are evaluated cheap-first (L2, L3, then L1) so the RPC is only hit for survivors; skipped layers show `skipped` in `layers_1_3`.

| layer | rule | setting(s) |
|---|---|---|
| **L1 Token safety** (Solana RPC `getAccountInfo` jsonParsed; `RPC_URL` env or `rpc_url`) | mintAuthority null; freezeAuthority null; Token-2022 extensions `transferFeeConfig`, `permanentDelegate`, `transferHook` = red | `l1_require_mint_revoked`=1, `l1_require_freeze_revoked`=1, `l1_red_extensions`, `rpc_url`, `l1_rpc_timeout_s` |
| **L2 Market basics** (DexScreener pair) | chain solana; quote wSOL or USDC; liquidity ≥ **[10000]** USD; FDV (else mcap) ≤ **[5,000,000]**; pool age ≥ **[10]** min and ≤ **[24]** h; one pool/mint = highest liquidity | `l2_min_liquidity_usd`, `l2_max_fdv_usd`, `l2_min_age_min`, `l2_max_age_h`, `l2_quote_mints` |
| **L3 Activity / dedupe** | m5 buys+sells ≥ **[10]**; volume h1 ≥ **[2000]**; h1 price change ≤ **[100]**% (missing `priceChange` passes); not blocklisted; not already open; mint not already seen tonight under another pool | `l3_min_txns_m5`, `l3_min_volume_h1`, `l3_max_price_change_h1_pct`, `blocklist_mints`, `l3_tonight_window_h` (placeholder 18) |

Deliberate deviations from "red = reject": **too young (<10 min)**, **no liquidity yet** (pump.fun bonding curve, no pool) and **RPC errors** return `wait`/`error` – nothing is stored and the mint is re-checked next cycle (otherwise a mint would be permanently rejected before it matures/graduates). Pools older than `l2_max_age_h` are silently skipped (not "new"). Analyst separately enforces ≥10 min age. Public mainnet RPC takes ~1-5 s per call and is rate-limited: set `RPC_URL` to a private RPC for production.

### FOMO API (`api.py`) – paper by default, live not configured
Env: `FOMO_API_BASE`, `FOMO_API_KEY` (+ optional `FOMO_API_AUTH_HEADER` default `Authorization`, `FOMO_API_AUTH_SCHEME` default `Bearer`). Unset → `api.NotConfigured`. Functions: `balances() state() coin(mint) account() settings() push(payload)`; paths `/balances /state /coin /account /settings /push`, methods/params/response shape unverified. `parse_balances()` tolerates several shapes. Research found no official FOMO API (see docstring in api.py) so nothing was invented.

## Still TODO / unknown
FOMO API base URL, auth scheme, endpoint shapes; FOMO web base URL + signup URL in `links.py`; real values for placeholder settings (`pool_scan_interval_s`, `opened_tonight_window_h`, `l3_tonight_window_h`, `balances_ignore_mints`, …); FOMO-native new-coin feed; whether Trevor wants different L1-L3 thresholds.


## Paper mode (default — overnight paper trading)

The desk starts in **paper** mode (`settings.mode`, default `paper`; Brain already stored `PAPER`). Case-insensitive; env `FOMO_MODE` overrides. Set `mode=live` (or `FOMO_MODE=live`) only when a real FOMO API is configured.

In paper mode:

* `api.balances()` and `api.account()` are served from the **paper wallet** in `desk.db` — no HTTP, no `FOMO_API_*` required. `api.is_configured()` is True, so Scanner reconcile, `pre_buy_check`, and the 60s API poll all work.
* Holdings in `/balances` are **derived from open positions**. Spendable cash lives in `paper_wallet.cash_usd` (seeded at **[1000]** from `paper_start_cash_usd` / Brain's `paper_starting_cash`, only on first create). `api.balances()` includes a `cash` key so `fields.cash()` works.
* **Pushes stay local**: `bus.push` and `api.push` write the `pushes` table + `bus.push` only. No Telegram, no FOMO HTTP.
* Live mode is unchanged: missing `FOMO_API_BASE`/`FOMO_API_KEY` raises `NotConfigured`.

### Recording a simulated fill (Brain / Executor / Risk)

```python
import db

# price=None -> latest DexScreener price already written by Scanner to db.prices
# (add the mint to waiting_mints or opened_tonight so the 60s loop prices it).
# Or pass price= explicitly.
fill = db.paper_fill(
    mint, "buy",   # or "sell"
    qty,
    price=None,
    pool=pool, symbol=symbol, sender="executor",
)
# fill = {mint, side, qty, price, notional_usd, cash_before, cash_after, position_id, status}
# buy  opens/adds a positions row (source='paper', avg entry on adds) and deducts cash
# sell credits cash and closes the position when remaining qty ~ 0
# raises db.PaperError on insufficient cash/qty, missing price, or mode != paper

db.get_paper_cash(conn)              # spendable USD
db.set_paper_cash(conn, 1000)        # also mirrors Brain's paper_account.cash
db.paper_snapshot(conn)              # {cash_usd, cash, holdings, equity_usd, ...}
db.latest_dex_price(conn, mint)      # latest Scanner price or None
db.is_paper_mode()
```

Cash is kept in sync across `paper_wallet.cash_usd` and Brain's `paper_account.cash`. Always mutate cash through `paper_fill` / `db.set_paper_cash` so Brain's free-cash calc stays correct. `scanner.pre_buy_check(mint)` uses paper `/balances`, so a mint already bought in paper returns False.

Starting / stopping the Scanner for a paper overnight run:

```
./start_scanner.sh     # setsid supervisor; auto-restarts scanner.py 10s after a crash
./stop_scanner.sh      # stops supervisor + scanner
# PIDs: run/scanner.pid   (supervisor=... / scanner=...)
# logs: logs/scanner.log  (and logs/supervisor.log for the setsid wrapper)
```


## Brain site export

To refresh the public FOMO Desk Brain tab (https://fomo-desk.netlify.app/#brain):

```
python3 /workspace/fomo-desk/brain_export.py
```

This merges a `brain` object into `/workspace/fomo-desk-src/data.json` (sizing rules, live settings, recent decisions, paper cash). It does not change `dashboard_export.py` or wipe other keys in `data.json`. Redeploy `/workspace/fomo-desk-src` to Netlify after running it.
