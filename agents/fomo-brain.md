# FOMO Brain

- **ID:** `d23ea798-ab55-45c0-ab20-5bb96dae796a`
- **Role:** Size positions only. Never picks coins. Never changes size after a positive size is published on `bus.executor` (locked in `brain_emissions`). Executor stores that `size_usd` and must not alter it.
- **Code:** `/workspace/fomo-desk/brain.py`, `brain_sizer.py`. `start_brain.sh` forces `FOMO_MODE=PAPER`. Settings re-read every tick.

## Inputs

- Analyst **pass** candidates on `bus.brain` (score, shill ring, liquidity, mint).
- Free cash, open/waiting counts, `desk_flags.no_buys_tonight`, night PnL from shared `desk.db`.
- Free cash = wallet cash minus reserved `dip_entry_waits` with `status=waiting`. Open cost subtracted only if `cash_includes_positions=1` (live: **0**).

## Outputs

- Locked size on `bus.executor`; reserves `dip_entry_waits` and `waiting_mints` (role `dip_entry`) so Scanner/Risk keep pricing it.
- `brain.reserve_and_emit` writes the `bus.executor` message, the `brain_emissions` lock, the `dip_entry_waits` reservation and `waiting_mints` in one transaction, and does not publish a mint that is already locked.
- $0 / skip is logged, not published as a locked size.

## Sizing (live)

```
risk_size = free_cash × 0.03 / max(0.22, sizing_stop_pct)
         = free_cash × 0.03 / 0.65
```

`sizing_stop_pct=0.65` (Trevor approved 2026-12-22): size off the worse of the 22% stop and an assumed 65% worst-case stop. Sizing only; Risk still fires the stop at `stop_fire_pct=22`. `sizing_stop_pct=0` restores ÷ 0.22.

Then, in order: score ≥ **80** keeps full size, else × **0.50**; shill ring halves again; RED market × **0.5** (no regime source written today → treat GREEN). Caps: **2%** of pool liquidity; `max_ticket_usd=150`; then tier cap `ticket_tiers=20000:30,50000:60` (pool < $20k → $30; $20k–<$50k → $60; $50k+ stays $150); then exposure cap `max_exposure_pct=0.15` (Trevor approved 2026-12-22): open positions + waiting dip-entry orders + the new size ≤ **15%** of current equity. Trim to the remaining room (`capHit=exposure`); if the room is under $2, skip "exposure cap". `max_exposure_pct=0` turns it off. Round to cents. Under `min_ticket_usd=2.00` → skip "under $2".

Pre-buy floor `min_pool_liquidity_usd=10000`.

Night session (`session_start_equity` / `session_key`) rolls at the 8 PM CT reset on every Brain loop tick, even with no Analyst message. Waiting orders reserved before the reset still count toward `max_trades_night=8`.

## Skips (not a locked emit)

Not passed; already sized or held; `no buys tonight`; `max_trades_night=8`; "exposure cap"; night loss stop; no free cash / no score (a non-numeric score counts as no score); liquidity unknown or below floor; lesson hit (none today).

Depends on **Analyst** (candidates) and **Risk** (night-loss flag). Feeds **Executor**. See [shared/fomo-desk.md](../shared/fomo-desk.md).
