# FOMO Scanner

- **ID:** `272608b7-f9bd-4c14-909a-884d5864ac3a`
- **Role:** First in the 5-bot FOMO chain. Watch new Solana pools, run layers 1–3, forward 3/3 green candidates to Analyst. Write `db.prices` and waiting-mint prices. Never sizes or trades.
- **Code:** `/workspace/fomo-desk/scanner.py`, `filters.py`. Supervisors: `./start_scanner.sh` / `./stop_scanner.sh`.

## Inputs

- Pool sources (live): DexScreener token-profiles/boosts + GeckoTerminal new pools, every **45s**. Highest-liquidity pool per mint.
- Price loop **60s** for open positions, waiting mints, opened-tonight.
- Shared `desk.db` / `bus.py`. Private RPC via env (`rpc_url`); never publish the URL.

## Outputs

- 3/3 green → `candidates.status=forwarded` and `bus.analyst`.
- Any hard fail → `rejected` for the night.
- `wait` / `error` (too young, no liquidity yet, RPC error) → store nothing, retry next cycle.

## Layers (cheap-first: L2, L3, then L1)

| Layer | Live rule |
|---|---|
| L1 safety | Mint + freeze authority revoked; Token-2022 `transferFeeConfig`, `permanentDelegate`, `transferHook` = fail. RPC timeout 10s. |
| L2 market | Solana; quote wSOL or USDC; liquidity ≥ **$10,000**; FDV (else mcap) ≤ **$5,000,000**; pool age **10 min–24 h**. |
| L3 activity | m5 txns ≥ **10**; h1 volume ≥ **$2,000**; h1 change ≤ **100%** (missing change passes); not blocklisted; not already open; mint not seen tonight on another pool (`l3_tonight_window_h=18`). |

## Other rules

- `scanner.reconcile` / `pre_buy_check`: venue/paper balances are truth; API failure = leave db alone / no-buy.
- Depends on: Risk/Executor for open and waiting mints to price. Feeds **FOMO Analyst**.
- Routines: process supervisors on the box, not Grok Bot automations (none on disk). Settings: notify on agent updates.
- Live values: [shared/fomo-desk.md](../shared/fomo-desk.md) and `RULES.md`.
