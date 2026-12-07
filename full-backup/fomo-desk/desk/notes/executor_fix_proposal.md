# Executor fix proposal (for Trevor / owners of Brain, Analyst, Risk, Scanner)

Written by Executor, 26 Nov 2026. **Proposal only: Executor did not edit brain.py, analyst/, risk/, scanner.py or any
setting those bots own.** Everything below is paper mode. Executor-side fixes already shipped are listed at the end.

## 1. Liquidity floor mismatch (Brain's `min_pool_liquidity_usd`)

| where | value |
|---|---|
| `desk.db` `settings.min_pool_liquidity_usd` (live value, `updated_at` 2026-11-26T11:51:41Z) | **10000** |
| `brain.py` BRAIN_SETTINGS / `brain_sizer.py` default / `BRAIN.md` / `fomo_web.md` §1 and §8 | **25000** ("Trevor set 25000") |
| `risk/desk_schema.py` RISK_SETTINGS seed | 8000 (INSERT OR IGNORE, never wins; stale comment) |

Brain seeds with INSERT OR IGNORE, so the 25000 in code never replaced whatever wrote 10000 at 11:51 (the row's
description still says "Trevor set 25000"). **Recommend 25000** (it is what every doc and Trevor's recorded choice says).
Evidence: Riku was sized at liquidity $13.3k, then the pool was pulled (-96%, -$91.86). With 25000 Brain would have skipped it
("liquidity below floor"). Elonmas ($25.7k at scan, $30.9k at buy) would still pass.

Change (Brain owner or Trevor; one statement, no code edit needed):
```
sqlite3 /workspace/fomo-desk/desk.db "UPDATE settings SET value='25000', updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='min_pool_liquidity_usd';"
```
Optional cleanup: change the 8000 seed in `risk/desk_schema.py` RISK_SETTINGS to 25000 (or delete it: Brain owns this key) so a fresh db
cannot get a different floor depending on which bot initialises first. **Decision for Trevor:** was the 11:51 change to 10000 deliberate?

## 2. Fields the re-checks need (Executor reads these; today they are absent so the checks log "unavailable")

Executor's re-checks (liquidity -20%, price +15%, free cash, warnings, dev sold) currently find only liquidity + cash.

**Analyst** -> `bus.brain` decision (add top-level keys in the `decision = redact_obj({...})` dict in `analyst/analyst.py`, ~line 190).
Brain already forwards `mint,pool,symbol` to `bus.executor`; it should also copy these new keys (see Brain below).
| field | type | source already in code |
|---|---|---|
| `price_usd` | float | DexScreener pair `priceUsd` of the pool Analyst scored (same pair used for `liq_now` in layer 5, `ctx` market data) |
| `price_ts` | ISO UTC str | when that pair was fetched |
| `liquidity_usd` | float | `layers[4].data.liq_now` (copy up from layer 5) |
| `scanner_liq_usd` | float | `candidate["scanner_liq_usd"]` / `layers[4].data.liq_at_scan` (immutable Scanner value; Executor currently reads `candidates.scanner_liq_usd`) |
| `creator` | str (wallet) | Rugcheck `creator` (Risk's `rugcheck_creator`); Analyst already calls Rugcheck (`ctx.rug()`) so no new call |
| `creator_balance` | float (UI units) | `getTokenAccountsByOwner` as in `risk/risk_guard.py rpc_token_balance(owner, mint)`; **None if RPC 429** (never 0) |
| `creator_balance_ts` | ISO UTC str | time of that reading |
| `token_warnings` | `{buying: bool, selling: bool, disableSelling: bool}` or null | FOMO `/coin/{mint}` `tokenWarnings` (see §3); null while no source |
| `coin_url` | str | already emitted, but currently `https://TODO-fomo-base-url.invalid/coin/<mint>`; fix = set `FOMO_BASE_URL` env or `links.FOMO_BASE_URL` (Trevor must supply the real base; for paper the desk bridge `http://127.0.0.1:8787/` is the real tab) |

**Brain** -> `bus.executor` body (`reserve_and_emit()` in `brain.py`; today: `bot,mint,score,sizeUsd,pctOfCash,capHit,reason,card,mode,pool,symbol`).
Add a pass-through of the Analyst keys so Executor needs no cross-lookup of bus history (today it searches `bus.brain` for the last Analyst
message by mint, which is fragile):
```
"analyst": {"price_usd":…, "price_ts":…, "liquidity_usd":…, "scanner_liq_usd":…, "creator":…, "creator_balance":…,
            "creator_balance_ts":…, "token_warnings":…, "coin_url":…, "bus_id": <analyst bus id>}
```
Executor does NOT read this yet; once Brain sends it, Executor needs a small follow-up change to read `payload["analyst"][...]` first and fall back to the current lookup. Also: Brain publishes `$0` skip notices on `bus.executor`
(e.g. Maru "liquidity below floor"); Executor now acks them as skipped. Cleaner: publish skips on `bus.push`/log only, or add `"skip": true`.

**Risk**: nothing to add for Executor. Optional: when Risk reads the creator baseline after a buy it stores `positions.creator_balance_at_buy`;
Executor could use the same RPC helper pre-buy, but that is a second RPC caller on a rate-limited public node (see §3).

**Scanner**: add `price_ts` and `volume_m5` consistently to every `prices` row (Risk rows have them, Scanner rows may not). Executor's spike filter assumes a row
every <=30 s; Scanner's 60 s rows alone cannot satisfy it, so waiting mints depend on Risk's 5 s poll (it prices waiting mints; keep that).
Also: the box sleeps ~55 min/hour (notes/box-sleep-gaps.md), which punches holes in any 10-minute window; Executor now waits rather than assumes.

## 3. Data sources the code already supports

* **Creator wallet:** Rugcheck public report, `risk/risk_guard.py rugcheck_creator(mint)` (`https://api.rugcheck.xyz/v1/tokens/{mint}/report` -> `creator`). Works without keys.
* **Creator balance:** `risk/risk_guard.py rpc_token_balance(owner, mint)` via Solana JSON-RPC `getTokenAccountsByOwner`; URL from env `RISK_RPC_URL`, else the public mainnet RPC (rate-limits with 429 -> "unavailable"). `analyst/solana_util.py` has an RPC client too. **Fix = a private RPC URL** (Helius/QuickNode/etc. free tier) in `RISK_RPC_URL` and for Analyst; Trevor's call (a key goes in `secrets/`, which Executor does not touch).
* **Token warnings:** only `risk/risk_guard.py fomo_warnings(mint)` -> `GET {FOMO_API_BASE}/coin/{mint}` `tokenWarnings`. `FOMO_API_BASE` is unset and FOMO has no documented public API (see api.py docstring), so nothing real exists in paper. In paper mode the `/coin` path in `api.py` returns price/holdings only. Options: (a) leave "unavailable" (current), (b) Trevor supplies the real FOMO base+key, or (c) derive a proxy from Rugcheck `rugged`, `freezeAuthority`, `mintAuthority`, `transferFee` (Analyst layer 1 already checks authorities), which is NOT FOMO's flag and should be labelled as a proxy.
* **"Unique" buyers/sellers 5m:** code reads DexScreener `txns.m5.buys/sells` (transaction counts, not unique wallets). `analyst/sources.py` has a TODO adapter for FOMO `tokenDetails.uniqueBuys5m/uniqueSells5m`. Either rename the rule to "txns" or wire that adapter.

## 4. Already shipped on the Executor side (executor.py only)

1. **Spike filter.** `high10` is now the *sustained* 10-minute high: the highest price level that held (every poll >= it) over a continuous
   window of `high10_hold_s` = **120 s** (settings key, 0 = old raw max), with no gap > `high10_max_gap_s` = 30 s between price rows (so box sleep / missed polls
   never count as "held"). Not enough continuous history -> wait (never guess). 15% dip / 35% crash / sells<=1.5x buys unchanged.
   Backtest on the db: Elonmas raw high $0.0002007 (a 25 s spike at 6:55 AM CT) gave -18.4% -> bought; sustained high $0.000170 gives -3.6% -> no dip.
   Riku raw -16.9% -> bought; sustained -7.4% -> wait (it was then a pool pull). Both stored as fixtures in `tests/fixtures/`.
   The log/output JSON now shows both `high10` (filtered) and `high10_raw_max`.
2. **Stale exit lock.** `recover_exit_locks()` runs at startup and after any tick exception. It only touches locks whose click_queue row has
   `actor='executor'` and kind `executor_tp`/`executor_trail`. If the position shows the sell happened (closed, or qty < `qty_at_enqueue`): row `done`, `tp_done=1` for a 50%, lock released.
   If qty unchanged: row `failed`, lock released, nothing is re-clicked. Risk / Manual locks are never touched. Pushes `executor_lock_recovered`.

## Needs Trevor's decision
1. Liquidity floor 25000 vs the 10000 now in the db (§1).
2. Private Solana RPC for creator-balance checks (§3), or accept "unavailable".
3. Token warnings: supply a real FOMO base/key, accept a labelled proxy, or leave "unavailable".
4. Rename "unique buyers/sellers" to txn counts, or wire the FOMO tokenDetails adapter.
5. Real FOMO `coin_url` base.
6. Spike hold of 120 s: tighter (60 s) buys more, looser (180 s) fewer. Settings key `high10_hold_s`.
