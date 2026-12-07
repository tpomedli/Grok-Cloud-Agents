-- FOMO Overnight Desk shared schema. Applied idempotently by db.init_db().
-- All timestamps are ISO-8601 UTC text (e.g. 2026-11-26T03:17:00Z) unless noted.
-- JSON columns are TEXT holding JSON.

CREATE TABLE IF NOT EXISTS positions (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  mint         TEXT NOT NULL,
  pool         TEXT,                          -- pair address if known
  symbol       TEXT,
  status       TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed')),
  entry_price  REAL,                          -- USD per token at entry (NULL if API gave none)
  qty          REAL,                          -- token quantity held
  opened_at    TEXT NOT NULL,
  closed_at    TEXT,
  close_reason TEXT,                          -- e.g. 'not found on FOMO'
  exit_price   REAL,
  source       TEXT NOT NULL DEFAULT 'executor', -- 'executor' | 'adopted' | ...
  meta         TEXT                           -- JSON
);
-- at most one OPEN position per mint ("mint already held -> no buy")
CREATE UNIQUE INDEX IF NOT EXISTS ux_positions_open_mint ON positions(mint) WHERE status='open';
CREATE INDEX IF NOT EXISTS ix_positions_status ON positions(status);

CREATE TABLE IF NOT EXISTS waiting_mints (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  mint      TEXT NOT NULL,
  pool      TEXT,
  added_at  TEXT NOT NULL,
  state     TEXT NOT NULL DEFAULT 'waiting',  -- 'waiting' = scanner prices it; anything else = not priced
  meta      TEXT,
  UNIQUE(mint, pool)
);

CREATE TABLE IF NOT EXISTS candidates (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  mint             TEXT NOT NULL,
  pool             TEXT NOT NULL,
  dex              TEXT,
  symbol           TEXT,
  liquidity_usd    REAL,                      -- liquidity seen at scan time (may be refreshed by others)
  scanner_liq_usd  REAL,                      -- IMMUTABLE snapshot at scan time; Analyst layer 5 compares against this
  price_usd        REAL,
  pool_created_at  TEXT,                      -- from pairCreatedAt
  source           TEXT,                      -- pool source name, e.g. 'dexscreener'
  layers_1_3       TEXT,                      -- JSON {layer1:{status,reason,..},layer2:..,layer3:..}
  status           TEXT NOT NULL DEFAULT 'pending_rules',
     -- pending_rules : a layer returned 'pending' (rule unimplemented), NOT forwarded
     -- forwarded     : all layers passed, published to bus.analyst
     -- forwarded_untested : forwarded despite pending rules (config forward_pending=1, testing only)
     -- rejected      : a layer failed
  ts               TEXT NOT NULL,
  raw              TEXT,                      -- JSON of source pair
  reject_reason    TEXT,                      -- 'layerN: reason' when status='rejected'
  UNIQUE(mint, pool)
);
CREATE INDEX IF NOT EXISTS ix_candidates_status ON candidates(status);

CREATE TABLE IF NOT EXISTS prices (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  mint             TEXT NOT NULL,
  pool             TEXT,
  price_usd        REAL,
  liquidity_usd    REAL,
  volume_h1        REAL,
  price_change_h1  REAL,
  ts               TEXT NOT NULL,
  raw              TEXT                       -- JSON of the DexScreener pair
);
CREATE INDEX IF NOT EXISTS ix_prices_mint_ts ON prices(mint, ts);

CREATE VIEW IF NOT EXISTS latest_prices AS
  SELECT p.* FROM prices p
  JOIN (SELECT mint, MAX(id) mid FROM prices GROUP BY mint) m ON p.id = m.mid;

CREATE TABLE IF NOT EXISTS opened_tonight (
  mint       TEXT PRIMARY KEY,
  opened_at  TEXT NOT NULL,
  source     TEXT,
  note       TEXT
);

CREATE TABLE IF NOT EXISTS settings (
  key         TEXT PRIMARY KEY,
  value       TEXT,                            -- always text; cast in code (db.get_setting(key, cast))
  description TEXT,
  updated_at  TEXT
);
-- Default settings rows are seeded by db.DEFAULT_SETTINGS in db.init_db() (INSERT OR IGNORE).
-- Includes l3_max_price_change_h1_pct (default 100): L3 rejects DexScreener priceChange.h1 above the cap.

CREATE TABLE IF NOT EXISTS pushes (            -- log of every push to the human
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  ts       TEXT NOT NULL,
  sender   TEXT,
  kind     TEXT,                               -- 'adopted' | 'closed_not_found' | 'error' | ...
  message  TEXT,
  payload  TEXT,                               -- JSON
  bus_id   INTEGER                             -- id of the matching bus.push message
);

CREATE TABLE IF NOT EXISTS bus (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  topic     TEXT NOT NULL,
  sender    TEXT NOT NULL,
  payload   TEXT NOT NULL,                     -- JSON
  ts        TEXT NOT NULL,
  acked_by  TEXT NOT NULL DEFAULT '[]'         -- JSON array of consumer names
);
CREATE INDEX IF NOT EXISTS ix_bus_topic_id ON bus(topic, id);

CREATE TABLE IF NOT EXISTS api_snapshots (     -- latest FOMO API poll result per endpoint
  endpoint TEXT PRIMARY KEY,
  ts       TEXT NOT NULL,
  ok       INTEGER NOT NULL,
  payload  TEXT                                -- JSON (or error text when ok=0)
);

-- Paper-trading wallet (mode=paper). cash_usd is spendable cash; token holdings
-- are derived from open positions (not stored here). paper_account is Brain's
-- pre-existing cash row (same singleton); db.set_paper_cash / paper_fill keep
-- paper_wallet.cash_usd and paper_account.cash in sync.
CREATE TABLE IF NOT EXISTS paper_wallet (
  id         INTEGER PRIMARY KEY CHECK (id = 1),
  cash_usd   REAL NOT NULL,
  started_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_account (
  id                    INTEGER PRIMARY KEY CHECK (id = 1),
  cash                  REAL NOT NULL,
  session_key           TEXT,
  session_start_equity  REAL,
  updated_at            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_fills (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  ts            TEXT NOT NULL,
  mint          TEXT NOT NULL,
  side          TEXT NOT NULL CHECK (side IN ('buy','sell')),
  qty           REAL NOT NULL,
  price         REAL NOT NULL,                 -- USD per token
  notional_usd  REAL NOT NULL,                 -- qty * price
  cash_before   REAL,
  cash_after    REAL,
  position_id   INTEGER,
  pool          TEXT,
  symbol        TEXT,
  sender        TEXT,
  meta          TEXT,                          -- JSON
  cost_basis_usd    REAL,                      -- USD/token: sells = avg cost at fill time; buys = avg after the buy
  realized_pnl_usd  REAL,                      -- sells: (price - cost_basis_usd) * qty, frozen at fill time
  cost_basis_source TEXT                       -- 'recorded' | 'backfill_replay' | NULL (unknown)
);
-- Existing dbs get the 3 columns above via db.ensure_fill_cost_columns() (ALTER TABLE ADD COLUMN).

-- Desk-wide flags, e.g. key='no_buys_tonight' set by Risk for Brain. Matches risk/desk_schema.py.
CREATE TABLE IF NOT EXISTS desk_flags (
  key        TEXT PRIMARY KEY,
  value      TEXT,
  night_key  TEXT,
  reason     TEXT,
  set_by     TEXT,
  set_at     TEXT,
  payload    TEXT
);
