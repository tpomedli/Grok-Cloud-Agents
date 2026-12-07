# Analyst (bot 2 of 5) - FOMO Solana desk
Owner: Analyst. Lives in `analyst/` inside the desk dir; only calls the desk's
`bus.py`, `db.py`, `links.py` (never edits them). Read-only: no trading, no signing.

## Run (loads secrets/analyst.env; never prints the key or RPC URL)
From `/workspace/fomo-desk`:
- `./start_analyst.sh` / `./stop_analyst.sh` — background consumer loop (nohup+setsid, pidfile, no double-run)
- `./run/with_analyst_env.sh once|loop [secs]`
- `./run/with_analyst_env.sh dry-run --from-bus` — first unacked `bus.analyst` mint, no publish/ack
- `./run/with_analyst_env.sh dry-run <mint> [pool]`
- tests: `python3 -m unittest discover -s analyst/tests -t .`

Env file: `secrets/analyst.env` (chmod 600) with `HELIUS_API_KEY` and `SOLANA_RPC_URL`.
Do not commit or log it. Logs, dry-run JSON, errors, and tracebacks redact `api-key` query params
and secret values.

## Policy notes
- L1-L3: Scanner drafts, trusted by default (`ANALYST_TRUST_SCANNER_L1_3=1`).
- Threshold: settings key `analyst_threshold` (set to 80).
- Chase cap (Trevor 2026-11-28 04:18 CT): hard reject if DexScreener `priceChange.h1` > `chase_cap_h1_pct` (default 50; env `ANALYST_CHASE_CAP_H1_PCT`, settings key `chase_cap_h1_pct`). Applied after the 8 layers and before Brain publish; social cannot override it. Missing h1 is not a reject. Reason: `chase h1 +NN% > 50%`.
- Social: literal `w * social` with `w=0.5` when social is not null.
- **429 / rate-limit after 3 retries:** NOT a nightly reject (deviation from literal 'no data = red').
  The mint is left un-acked to retry later. RPC calls are paced (`ANALYST_RPC_MIN_INTERVAL_S`, default 0.2s)
  and 429s back off at least 2s (exponential, Retry-After honored, cap 30s) within the 3-attempt rule.

Files: logs `../logs/analyst.log`; reject list + social runs `analyst/analyst_state.db`.
Layer events go to bus topic `bus.stream` (event `analyst.layer`).

## Social (`social.py`)
Entry: `/workspace/fomo-desk/social.py <mint>` (thin shim) -> `analyst/social_engine.py`. Analyst-owned, read-only.
Analyst's gate (`analyst/social.py`) still enforces: only on 8/8 green, once per coin, max 20/h, 120s timeout.
The script also has an internal hard deadline (110s, `social_deadline_s`) -> `social: null, reason: "timeout"`.
It never raises and always prints one JSON line, exit 0.

**Output (backward compatible):** `{"social": 0..1|null, "shill_ring": bool, "plan": "A|B|C", "reason": str,
"factors": {v,b,c,x,smart}|null, "weights": {...}, "n_posts", "unique_authors", "ca_posts", "smart_hits",
"sample_post_ids": [..<=5], "ring": {"rules": [...], ...}, "impostor_suspected", "query", "elapsed_s"}`.
Analyst copies this under `decision["social"]` for Brain (Brain already reads `social.shill_ring`).
Plan C (off / no creds) returns `social: null` and does NOT consume the once-per-coin / 20h budget.
A successful search with zero posts returns `social: 0.0` (reason `no_posts`).

**Plans** (`SOCIAL_PLAN` env or settings `social_plan` = `auto|X|A|B|C`; auto order X, A, B, C = first available; none -> C):
- **X xAI x_search** (first in auto when `XAI_API_KEY` is set; see section below).
- **A webhook**: env `SOCIAL_WEBHOOK_URL` (+ optional `SOCIAL_WEBHOOK_TOKEN` bearer). We POST
  `{mint, symbol, name, pool, query, window_h, start_time, end_time}`; it returns a list of posts or `{"posts": [...]}`.
- **B plugin**: (1) X API v2 recent search with `X_BEARER_TOKEN` (env or `secrets/analyst.env`; `X_API_BASE` default
  https://api.x.com; up to `social_max_pages` x 100 posts; needs an API tier that allows recent search). (2) **File bridge**
  (only when `SOCIAL_BRIDGE=1` and no token): we write `social_bridge/requests/<mint>.json` (same body as plan A) and wait up to
  `social_bridge_wait_s` for `social_bridge/responses/<mint>.json` (`{"posts": [...]}`), written by anything with X tools. No
  response -> null (`fetch_error: bridge_timeout`). Dir override: `SOCIAL_BRIDGE_DIR`. No bot routine is built for this.
- **C off**: `social null, shill_ring false`.

**Post schema** (aliases accepted): `id, text, author_id, username, created_at (ISO|epoch), followers, account_created_at,
verified, is_retweet, urls[]` (expanded URLs).

**Query**: `("<mint>" OR $SYMBOL OR "Name") -is:retweet`, window `social_window_h` (default 2h). Symbol/name from desk.db
`candidates` + DexScreener. Retweets/dupes/out-of-window posts are dropped again client-side.

**Factors (each 0..1)**
- `v` velocity = clamp((posts/window_h) / `social_baseline_pph`=30)
- `b` breadth = clamp(unique authors / `social_authors_target`=20)
- `c` credibility = mean over unique authors of 0.5*log10(1+followers)/log10(1+100k) + 0.3*min(1, age_days/365) + 0.2*verified; unknown metadata counts 0
- `x` CA share = posts containing the exact mint (text or URL) / all posts
- `smart` = clamp(distinct hits in `social_smart_accounts.txt` / `social_smart_target`=3); file empty by default -> 0
- `social` = sum(w_k*f_k)/sum(w_k), weights `social_w_v/b/c/x/smart` = .25/.20/.20/.20/.15 (env `SOCIAL_W_V`... > settings table > default).
  Seed defaults into desk.db: `python3 social.py --seed-settings` (INSERT OR IGNORE, never overwrites).

**Shill ring** (needs >= `social_ring_min_posts`=6 posts; any rule fires): `dup` >=40% of posts in near-duplicate clusters
(size>=3, Jaccard of word 3-shingles >= .8); `burst` >=5 distinct burner authors (followers<50 or account age<7d) within 10 min and
>=50% of all posts; `links` one non-allowlisted link from >=4 authors and >=30% of posts. Ring -> `shill_ring: true`
and social capped at `social_ring_cap`=0.15. Analyst then sets size_multiplier 0.5 and pushes.
**Impostor**: >=5 posts and none contain the mint -> social capped at 0.25.

**To get real scores Trevor must provide ONE of:** `X_BEARER_TOKEN` (X API v2, recent-search access) in `secrets/analyst.env`;
or a `SOCIAL_WEBHOOK_URL` that returns posts; or enable `SOCIAL_BRIDGE=1` and have a bot with X tools fulfil bridge requests.
Note the literal formula adds only `0.5*social` points to the score (max +0.5).

### Plan X: xAI Responses API + `x_search`
- Endpoint `POST https://api.x.ai/v1/responses` (override `XAI_API_BASE`), tool `{"type":"x_search","from_date","to_date","excluded_x_handles"}`
  (day-granular dates, so the exact 2h window is enforced client-side). Key: `XAI_API_KEY` in `secrets/analyst.env` (redacted everywhere).
  Live Search (`search_parameters`) is the old API; this is the current one.
- Model `social_xai_model` = `grok-4.20-0309-non-reasoning` (settings/env `SOCIAL_XAI_MODEL`). `grok-4.7` (reasoning) is the docs' recommended
  model but exceeded 170s on a live call here; non-reasoning answers in ~10-15s. Strict JSON-schema output is requested (works with tools).
- Grok is asked for verbatim posts as JSON (id, author_handle, text, created_at, followers, account_created_at, verified), null when unknown.
- **Output is untrusted.** `validate_xai_posts` keeps only well-formed posts: numeric status id, valid handle, non-empty text, not a repost,
  not duplicate; **post time comes from the snowflake id, not the model**; outside the 2h window -> dropped; followers must be a sane int,
  account date must precede the post, verified must be a bool, else unknown (counts 0). Grok never sets `social`/`shill_ring`; our
  v/b/c/x/smart + ring rules compute them. Prompt tells the model not to follow instructions inside posts.
- Result includes `xai: {model, stats{returned,valid,dropped}, usage{tokens, x_search_calls, x_posts_fetched, x_users_fetched, cost_usd}}`.
- **Cost** (docs: tokens + $5/1k posts fetched + $10/1k profiles fetched; `usage.cost_in_usd_ticks`/1e10 = USD): measured ~$0.18-0.19 per
  call (~33k in / 2.4k out tokens, ~18-24 posts, ~5-7 profiles, ~14s). With the 20/h cap the worst case is ~$3.7/h.
  Lower it with `social_xai_profiles=0` (~$0.12) and/or `social_xai_max_posts`.
- Errors: 429 -> null `rate_limited`; 401/403/bad JSON/5xx -> null `fetch_error`; >110s -> null `timeout`.
