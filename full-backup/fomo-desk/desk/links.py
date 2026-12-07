"""FOMO (fomo.family) URL helpers. Our own links, no referral code."""
import logging
import os

log = logging.getLogger("links")

CHAIN_ID = {"solana": 1399811149}

FOMO_BASE_URL = os.environ.get("FOMO_BASE_URL", "https://fomo.family").rstrip("/")
SIGNUP_URL = "https://fomo.family"
# Path template kept for callers that build base + COIN_PATH (e.g. analyst/executor_fields.py).
COIN_PATH = "/coin?address={mint}&chainId=" + str(CHAIN_ID["solana"]) + "&source=share_link"
PROFILE_PATH = "/{handle}?source=share_link"


def coin_url(address, chain="solana"):
    cid = CHAIN_ID.get(chain)
    if cid is None:
        log.warning("coin_url: unknown chain %r for %s", chain, address)
        return None
    return f"https://fomo.family/coin?address={address}&chainId={cid}&source=share_link"


def profile_url(handle):
    return f"https://fomo.family/{handle}?source=share_link"


def dexscreener_url(pool):
    return f"https://dexscreener.com/solana/{pool}"
