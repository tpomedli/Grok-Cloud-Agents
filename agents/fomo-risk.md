# FOMO Risk

- **ID:** `d35e7e62-cd3d-4185-ba08-2ef5285cdcfb`
- **Role:** Own every open position from verified buy to close. Poll every **5s**. First hitting exit queues a priority-100 **Sell 100%** that jumps the click lane. Stop is set at buy and **only ever tightens** — never looser, never wait for a bounce. Cannot pause while a position is open. Stopping Risk leaves positions unguarded.
- **Code:** `/workspace/fomo-desk/risk/risk_guard.py`, `risk_clicker.py`, `desk_schema.py`. Paper clicker refuses to start if mode is not paper. Unavailable sources are logged, never guessed.

## Inputs

- Open positions + `db.prices` (own DexScreener poll, 6s-class deadline). Optional Helius `helius_prices` (key from env only; never log). Creator-balance checks every 60s.

## Outputs

- 100% sells on the click queue. Night-loss buy block: `desk_flags.no_buys_tonight` + `bus.brain` `{type: risk_no_buys_tonight}` (not a sell).
- Price series for Executor TP/dip. Stale-price path: **alert only**, no auto-sell.

## Exit rules (first hit wins)

| Rule | Live value | Sells? |
|---|---|---|
| Pulled liquidity | liq == 0, or down **> 80%** vs previous Risk poll (checked before the stop) | yes |
| Stop | Fires at **−22%** of entry; never looser than hard **−25%**. Line only ratchets up. After TP, Executor trails; Risk does not read Brain's `stop_pct`. | yes |
| Dead money | Open ≥ **3 h** and price still < entry × **+5%** | yes |
| Dev dump | Creator token balance down **> 50%** vs post-buy baseline (every 60s) | yes |
| FOMO warns | Selling disabled → sell (source usually unavailable today) | yes |
| No price | **12** consecutive polls with no DexScreener price | yes |
| Stale clock | **30s** without a fresh Dex tick or a `helius_prices` row < 10s old | **alert only** |
| Night loss | Loss tonight ≥ **10%** of session-start equity | **no** (buy block) |

`plan_b_stop_pct` is stored but unused (legacy). Helius feed is a paper prototype; do not treat it as the sole exit truth unless RULES.md says it is wired.

Depends on Executor/Brain for opens; signals **Brain** and the click lane. See [shared/fomo-desk.md](../shared/fomo-desk.md).
