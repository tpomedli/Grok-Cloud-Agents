# FOMO Solana desk (shared)

Five-bot paper trading desk. Source of truth: `/workspace/fomo-desk/RULES.md` (this snapshot Wed Dec 23, 2026; RULES.md last changed 2026-12-22 evening CT). Older docs (`BRAIN.md`, parts of `fomo_web.md`) can be stale — e.g. live max ticket is $150, night TZ is America/Chicago, L2 liquidity floor is $10,000 (not $25k / $100).

**Do not change settings without Trevor's approval.** Never publish secrets, API keys, tokens, RPC URLs, wallet data, or referral links.

## Standing policy

- Mode: **paper** (`settings.mode=paper`; `FOMO_MODE` may override). Start cash **$1,000**. Stay paper until every exit rule has been seen firing.
- Chain: Scanner → Analyst → Brain → Executor. Risk owns open positions independently and can jump the click lane for 100% sells.
- Bots talk only via shared SQLite (`desk.db`) and `bus.py`. Holdings/venue (or paper wallet) are truth; the db is a copy. Never invent a price, fill, or warning.
- Night window: `night_reset_hour=20` America/Chicago (8 PM CT → next 8 PM CT). `night_key` is that start in UTC ISO.
- Night loss: no new buys when night loss ≥ **10%** of session-start equity. Risk sets `desk_flags.no_buys_tonight` and publishes `bus.brain` `{type: risk_no_buys_tonight}` (buy block, not a sell). Brain also enforces before sizing. Open losses from earlier nights still count.
- Max **8** trades/night (opens + all still-waiting dip reservations, including ones reserved before the night reset). Brain never re-emits or changes a size once published on `bus.executor`.
- Brain sizing (approved 2026-12-22): `risk_size = free_cash × 0.03 / max(0.22, sizing_stop_pct)` with `sizing_stop_pct=0.65`. Exposure cap `max_exposure_pct=0.15`: open positions + waiting orders + new size ≤ 15% of current equity. See [agents/fomo-brain.md](../agents/fomo-brain.md).
- Public site export must leak-check; deploy creds stay in private env files (not here).

## Layout (box)

`/workspace/fomo-desk/` — code, `RULES.md`, supervisors (`start_*.sh` / `stop_*.sh`, 10s restart).  
`/workspace/fomo/fomo_web.md` — Executor/Risk browser playbook (some floors stale; trust RULES.md).  
Skill: `solana-new-pool-scanner-desk`. Secrets live under `secrets/` (chmod 600); never commit.

## Bot IDs

| Role | Bot | ID |
|---|---|---|
| 1 Scanner | FOMO Scanner | `272608b7-f9bd-4c14-909a-884d5864ac3a` |
| 2 Analyst | FOMO Analyst | `5faa3687-c964-4a48-891c-cfbb57f1a984` |
| 3 Brain | FOMO Brain | `d23ea798-ab55-45c0-ab20-5bb96dae796a` |
| 4 Executor | FOMO Executor | `ea423dd0-4819-4df2-9db2-55e836030aab` |
| 5 Risk | FOMO Risk | `d35e7e62-cd3d-4185-ba08-2ef5285cdcfb` |

Separate from this desk: Trading Agent Tatiana, New test Shania.
