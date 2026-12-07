"""Thin DexScreener public API client (no key). Verified working 2026-11-26:
  GET /token-profiles/latest/v1                 -> list of {chainId, tokenAddress, ...}
  GET /token-boosts/latest/v1                   -> same shape (+amounts)
  GET /tokens/v1/solana/{mint1,mint2,...<=30}   -> list of pairs (batch)
  GET /latest/dex/search?q=...                  -> {pairs:[...]} (not a 'new pairs' feed)
Documented limits: profiles/boosts 60 req/min; tokens/pairs 300 req/min.
"""
import logging
import time
import requests

BASE = "https://api.dexscreener.com"
log = logging.getLogger("scanner")


def get_json(path, retries=3, timeout=15):
    last = None
    for i in range(retries):
        try:
            r = requests.get(BASE + path, timeout=timeout, headers={"Accept": "application/json"})
            if r.status_code == 429:
                time.sleep(2 ** i)
                last = "HTTP 429"
                continue
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as e:
            last = e
            time.sleep(1 + i)
    raise RuntimeError(f"DexScreener GET {path} failed: {last}")


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def tokens_batch(mints, chain="solana", batch=30):
    """Pairs for many mints. Dedupes; <=batch mints per call. Returns flat list of pairs.
    NOTE: mints with no pair on DexScreener simply produce no rows."""
    uniq = list(dict.fromkeys(m for m in mints if m))
    pairs = []
    for part in chunks(uniq, min(batch, 30)):
        data = get_json(f"/tokens/v1/{chain}/{','.join(part)}")
        if isinstance(data, list):
            pairs.extend(data)
    return pairs


def latest_profile_mints(chain="solana"):
    d = get_json("/token-profiles/latest/v1")
    return [x["tokenAddress"] for x in d if x.get("chainId") == chain]


def latest_boost_mints(chain="solana"):
    d = get_json("/token-boosts/latest/v1")
    return [x["tokenAddress"] for x in d if x.get("chainId") == chain]


def best_pair(pairs, mint, pool=None):
    """Pick the pair to price `mint` by: exact pool if given, else highest-liquidity pair where
    mint is the BASE token (priceUsd is the base token's price)."""
    cand = [p for p in pairs if (p.get("baseToken") or {}).get("address") == mint]
    if pool:
        for p in cand:
            if p.get("pairAddress") == pool:
                return p
    cand.sort(key=lambda p: ((p.get("liquidity") or {}).get("usd") or 0), reverse=True)
    return cand[0] if cand else None
