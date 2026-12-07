# FOMO Desk (paper UI)

Static trading-desk UI for the FOMO Executor workflow. **Paper mode only** — sample data, no wallet, no exchange, no payment method, and no real money movement. Buy clicks only update this page.

Live: https://fomo-desk.netlify.app

Executor rules: https://fomo-desk.netlify.app/rules.html

Source: `/workspace/fomo-desk-src` (publish this folder as-is; there is no build step).

## What’s on the page

- Visible **Paper mode — sample data** badge
- **Balances** panel (free cash, equity)
- **Status bar** (`Clicking Buy…`, `Bought • verified`, and skip reasons such as `liquidity dropping`, `ran before the click`, `no free cash`, `FOMO: selling off`, `dev sold while we waited`, `crash -xx%`, `no dip`)
- **Desk** tab with coin cards (symbol, mint/contract, price, liquidity, score, Brain size)
- **Brain** tab (`#brain`) with live sizing rules, desk.db settings, paper cash / dip-wait reserved, and the last ~25 Brain decisions (sized vs skipped, skip reasons). Data comes from `python3 /workspace/fomo-desk/brain_export.py`, which merges a `brain` object into `data.json` without wiping other keys.
- **Buy** tab for the selected coin: contract address, amount-in-USD, quote (amount out, price impact), **Buy (SYMBOL)** button, and pre-click re-checks
- **Open positions** table: entry, current, high10, peak, tp_done, trail stop (`peak × 0.60`), take-profit (`entry × 2.0`)
- **Activity** feed in the Executor format (`Bought X / Executor • time / $size (pct% of cash)` and sells/skips)
- **Executor rules** page (`rules.html`) — full operating rules, linked from the site nav

## Data layer

- `data.json` — sample payload (balances, coins, positions, activity)
- `data.js` — loader. Today it fetches `/data.json`. Later, point `FOMO_DATA_CONFIG.dataUrl` at the real bus API; keep the same JSON shape (`mode`, `balances`, `coins`, `positions`, `activity`, optional `brain`).

This UI never calls a wallet, RPC, or exchange.

## Automation selectors

Use these stable ids / `data-testid`s on the **Buy** tab (they reflect the currently selected coin):

| Target | id | data-testid | notes |
|---|---|---|---|
| Contract address | `#contract-address` | `contract-address` | full mint string |
| Amount in USD | `#buy-amount-usd` | `amount-usd` | `aria-label="Amount in USD"` |
| Quote panel | `#quote-panel` | `quote` | |
| Amount out | `#quote-amount-out` | `quote-amount-out` | |
| Price impact | `#quote-price-impact` | `quote-price-impact` | |
| Buy button | `#buy-button` | `buy-button` | label `Buy (SYMBOL)` |
| Status bar | `#status-bar` | `status-bar` | |
| Free cash | `#free-cash` | `free-cash` | |
| Paper badge | `#paper-mode-badge` | `paper-mode-badge` | |
| Coin card | | `coin-card` | also `data-mint`, `#coin-card-{mint}` |
| Card mint | | `card-contract-address` | |

Desk / Buy / Brain tabs: `#tab-desk`, `#tab-buy`, `#tab-brain`. Positions: `#positions-table`. Activity: `#activity-feed`. Brain snapshot: `#brain`, `#brain-settings`, `#brain-decisions`.

### Sell path + Risk (added 26 Nov 2026)

| Target | selector |
|---|---|
| Sell 50% | `#sell-50-{SYM}` / `data-testid="sell-50-{SYM}"` (+ `data-mint`, `data-pct`) |
| Sell 100% | `#sell-100-{SYM}` / `data-testid="sell-100-{SYM}"`; `.is-queued` + `data-queue-id` when Risk queued a sell |
| Guarding card | `data-testid="guard-card-{SYM}"` (title `Guarding` / `Exiting`) |
| Pills | `pill-stop-{SYM}` (`stop -25%`, red), `pill-fire-{SYM}` (`fires -22%`), `pill-trail-{SYM}` (`trail 40%`, green) |
| Risk heartbeat | `data-testid="risk-heartbeat"` |
| Queue | `data-testid="queue-item"` |
| Risk clicker heartbeat | `data-testid="clicker-heartbeat"` (bridge only) |

Verified state: `Sold • verified` / `Bought • verified` (bridge only). Served by `/workspace/fomo-desk/desk_bridge.py` at http://127.0.0.1:8787/, which persists paper fills to `desk.db`. On Netlify there is no `/api`, so the page falls back to `data.json` and clicks are `sample only (not saved)`. Full playbook: `/workspace/fomo/fomo_web.md`.


## Coin pages

Each coin has a paper page at `/coin/<mint>`, for example:

https://fomo-desk.netlify.app/coin/6B5X3keXJ4J8LLvswa2mbqMhrRDbt85Jo88sbB6apump

A Netlify rewrite (`/coin/*  /coin.html  200` in `netlify.toml`) serves a single `coin.html`. The page reads the mint from the path, loads `/data.json`, and shows that coin's symbol, contract address, price, liquidity, the Buy tab (same selectors as the desk: `#contract-address`, `#buy-amount-usd`, `#quote-panel`, `#quote-amount-out`, `#quote-price-impact`, `#buy-button`), and the open position with take-profit / trail levels when one exists. Unknown mints show a **not in desk data** state. Desk coin cards link to these pages. Still paper mode — no wallet or payment.

Refresh `data.json` from desk.db (read-only) so real mints resolve, without wiping the Brain block:

```
python3 /workspace/fomo-desk/export_site_data.py
```

## Site lock

The live site is locked with HTTP Basic Auth, enforced by a Netlify Edge Function (`netlify/edge-functions/auth.ts`) on every path (`/*`). This is a free prompt in front of the site; the project is on Netlify's free plan, which does not include built-in password protection.

- The human password lives in **Trevor's vault**, set in the Netlify UI as `DESK_PASSWORD` (scope must include **Functions**): https://app.netlify.com/projects/fomo-desk/configuration/env
- Bots use a separate secret, `DESK_BOT_TOKEN`, stored only at `/workspace/fomo-desk/secrets/desk_bot_token` (mode 600) and in Netlify as a secret env var. Do not put either value in this repo, in this README, or in `netlify.toml`. Variables declared in `netlify.toml` are not available to edge functions.
- Either credential is accepted as the HTTP Basic Auth password (username is ignored; `desk` is fine) or as the `X-Desk-Token` request header.
- If both `DESK_PASSWORD` and `DESK_BOT_TOKEN` are unset or empty, the site fails closed and returns **503** with the body `desk locked: password not configured`.
- If the request has no credential or the wrong one, the site returns **401** with `WWW-Authenticate: Basic realm="FOMO desk"`.
- Edge functions read environment variable values frozen at deploy time. After adding or changing `DESK_PASSWORD` or `DESK_BOT_TOKEN`, create a new deploy. A new or updated env var does **not** take effect on the lock until you redeploy.

## Deploy

Existing Netlify site `fomo-desk` (`2eaefe8f-ed28-402f-92e0-25483c8d6de4`). Static publish of this folder (`netlify.toml` publish = `.`).

Refresh Brain data from desk.db, then redeploy this folder:

```
python3 /workspace/fomo-desk/brain_export.py
# writes /workspace/fomo-desk-src/data.json  (merges `brain`, leaves other keys alone)
```

Live Brain section: https://fomo-desk.netlify.app/#brain

