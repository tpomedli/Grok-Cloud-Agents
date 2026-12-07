"""All tunables come from env vars. No secrets are hardcoded."""
import os
from pathlib import Path

DESK_DIR = Path(os.getenv("FOMO_DESK_DIR", Path(__file__).resolve().parent.parent))


def load_secrets(path=None):
    """Load secrets/analyst.env into os.environ if not already set. Never logs values."""
    if os.environ.get("ANALYST_NO_SECRETS") == "1":  # tests: never pick up real credentials
        return
    p = Path(path) if path else DESK_DIR / "secrets" / "analyst.env"
    try:
        raw = p.read_text()
    except OSError:
        return
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip()
        if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
            v = v[1:-1]
        if k and k not in os.environ:
            os.environ[k] = v


load_secrets()
from .redact import install as _install_redact  # noqa: E402
_install_redact()

LOG_DIR = Path(os.getenv("FOMO_LOG_DIR", DESK_DIR / "logs"))
ANALYST_LOG = LOG_DIR / "analyst.log"
# Analyst-owned state (reject list, social runs). NOT the shared desk db.
STATE_DB = Path(os.getenv("ANALYST_STATE_DB", Path(__file__).resolve().parent / "analyst_state.db"))
# Shared desk db (owned by the desk / FOMO). Only read if it exists.
DESK_DB = Path(os.getenv("FOMO_DESK_DB", DESK_DIR / "desk.db"))  # same env as desk db.py
SETTINGS_PATH = Path(os.getenv("FOMO_SETTINGS_PATH", DESK_DIR / "settings.json"))

SOLANA_RPC_URL = os.getenv("SOLANA_RPC_URL") or os.getenv("RPC_URL") or "https://api.mainnet-beta.solana.com"
DEXSCREENER_BASE = os.getenv("DEXSCREENER_BASE", "https://api.dexscreener.com")
RUGCHECK_BASE = os.getenv("RUGCHECK_BASE", "https://api.rugcheck.xyz/v1")
# Rule: "No key = 0 networks". insiderNetworks only counted when a key is configured.
INSIDER_API_KEY = os.getenv("RUGCHECK_API_KEY") or os.getenv("INSIDER_API_KEY")
FOMO_API_BASE = os.getenv("FOMO_API_BASE")  # e.g. http://127.0.0.1:8000/api (TODO: confirm with desk)

SOCIAL_SCRIPT = os.getenv("FOMO_SOCIAL_SCRIPT", str(DESK_DIR / "social.py"))
SOCIAL_MODE = os.getenv("FOMO_SOCIAL_MODE", "auto")  # auto | off
SOCIAL_TIMEOUT_S = 120
SOCIAL_MAX_PER_HOUR = 20

# Trevor (Nov 26 2026): L1-L3 = Scanner's drafts; trusted by default.
# Set ANALYST_TRUST_SCANNER_L1_3=0 to force red "layer not configured" instead.
TRUST_SCANNER_L1_3 = os.getenv("ANALYST_TRUST_SCANNER_L1_3", "1") == "1"

RETRIES = 3
RETRY_DELAY_S = 2.0
HTTP_TIMEOUT_S = float(os.getenv("ANALYST_HTTP_TIMEOUT", "15"))
# Global floor between RPC calls (pacing). On 429, backoff is at least RETRY_DELAY_S.
RPC_MIN_INTERVAL_S = float(os.getenv("ANALYST_RPC_MIN_INTERVAL_S", "0.2"))
RPC_BACKOFF_CAP_S = float(os.getenv("ANALYST_RPC_BACKOFF_CAP_S", "30"))

# "Tonight": a night runs from NIGHT_RESET_HOUR (local TZ) to the same hour next day.
NIGHT_RESET_HOUR = int(os.getenv("ANALYST_NIGHT_RESET_HOUR", "12"))

# Layer 7 graph limits (keep RPC load bounded)
L7_HOLDERS = int(os.getenv("ANALYST_L7_HOLDERS", "20"))
L7_SIG_PAGES = int(os.getenv("ANALYST_L7_SIG_PAGES", "3"))

TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
SYSTEM_PROGRAM = "11111111111111111111111111111111"
PUMP_FUN_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
# Programs whose PDAs hold pool/curve vaults -> excluded from holder stats.
POOL_CURVE_PROGRAMS = {
    PUMP_FUN_PROGRAM,
    "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",  # PumpSwap
    "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8",  # Raydium AMM v4
    "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C",  # Raydium CPMM
    "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK",  # Raydium CLMM
    "LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj",  # Raydium LaunchLab
    "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo",  # Meteora DLMM
    "Eo7WjKq67rjJQSZxS6z3YkapzY3eMj6Xy8X5EQVn5UaB",  # Meteora pools
    "cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG",  # Meteora DAMM v2
    "dbcij3LWUppWqq96dh6gJWwBifmcGfLSB5D4DuSMaqN",  # Meteora DBC
    "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",  # Orca Whirlpool
}
POOL_AUTHORITIES = {"5Q544fKrFoe6tsEbD7S8EgxGHnYAzLA9yYF6LHDzGRdA"}  # Raydium AMM v4 authority

# Thresholds from the user's rules
L4_TOP10_MAX_PCT = 25.0
L5_LP_MIN_PCT = 99.0
L5_MAX_LIQ_DROP = 0.50
L6_MIN_POOL_AGE_S = 600
L7_MAX_GROUP = 5          # biggest group must be < 5
L7_MAX_HOLD_PCT = 15.0
L8_MAX_DELEGATE_SHARE = 0.10
# Trevor 2026-11-28 04:18 CT: hard reject if DexScreener priceChange.h1 > this.
# Missing h1 is not a reject. Desk settings key chase_cap_h1_pct overrides this.
CHASE_CAP_H1_PCT = float(os.getenv("ANALYST_CHASE_CAP_H1_PCT", "50"))
FRESH_SIG_LIMIT = 18
FRESH_TOP_N = 20
