# FOMO Analyst

- **ID:** `5faa3687-c964-4a48-891c-cfbb57f1a984`
- **Role:** 8-layer security/liquidity/holder checks on Scanner candidates. Score; pass only full green (8/8) and score ≥ 80 to Brain. Read-only: no trading, no signing. Never re-asks rejected mints (nightly reject). Rate-limit after 3 retries is not a nightly reject (leave un-acked).
- **Code:** `/workspace/fomo-desk/analyst/`. Own state: `analyst/analyst_state.db`. Secrets: `secrets/analyst.env` (not in this repo). Logs redact keys/RPC URLs.

## Inputs

- `bus.analyst` from **FOMO Scanner**. L1–L3 trusted from Scanner by default (`ANALYST_TRUST_SCANNER_L1_3=1`).
- L4–L8 thresholds are code constants (`analyst/config.py`), not `settings`.

## Outputs

- Pass or reject on `bus.brain`. Optional `shill_ring=true` and `size_multiplier=0.5`.
- Public site export via `python3 -m analyst.site_export` (leak-check first).

## Layers 4–8 + pass

| Layer | Fail if |
|---|---|
| 4 top 10 | Top 10 holders (ex pool/curve vaults) > **25%** of supply |
| 5 liquidity | LP lock/burn < **99%**, or liquidity down **> 50%** since Scanner scan; missing lock/liq data fails |
| 6 age | Pool younger than **10 min** |
| 7 bundles | Funding-graph group ≥ **5**, or bundled+insider holdings **> 15%**. No insider-API key → 0 networks counted |
| 8 delegations | **> 10%** of holder accounts delegate to one address; RPC refuse / no data = fail |

**Pass:** all 8 green, score ≥ `analyst_threshold=80`, and chase cap does not fire.

**Score:** average of alive (h1 vol / 25,000), organic (unique buys / 80 or Dex fallback), flush (5m sells vs buys), and `1 - chase` (`chase = clamp(h1% / 200)`); if social present, add `0.5 * social`. Then rounded.

**Chase cap** (after layers, before Brain; social cannot override): reject if DexScreener `priceChange.h1` **> 50%**. Missing h1 is not a reject. Live default is code/env (`ANALYST_CHASE_CAP_H1_PCT=50`); not a `settings` row.

**Social:** only on 8/8 green, once per coin, max 20/h, ~120s timeout. Shill ring (≥6 near-dup/burner-burst/off-list links) → social capped 0.15 and size ×0.5.

Depends on **Scanner**; feeds **Brain**. See [shared/fomo-desk.md](../shared/fomo-desk.md).
