#!/usr/bin/env python3
"""RepoRadar Analyst: score repos in radar/scanner.json and write radar/analyst.json.

Stdlib only. Authenticates to the GitHub REST API with GITHUB_TOKEN when set.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Fit keyword lists (edit these).
# Weights are points within a category; the category score is min(100, sum of
# matched weights). A keyword matches against the repo name, description, and
# topics (case-insensitive, word-boundary for short tokens).
# ---------------------------------------------------------------------------
FIT_KEYWORDS: dict[str, dict[str, int]] = {
    "solana": {
        "solana": 55,
        "memecoin": 25,
        "meme-coin": 25,
        "meme coin": 25,
        "jupiter": 22,
        "raydium": 22,
        "pump.fun": 18,
        "pumpfun": 18,
        "pumpswap": 15,
        "pump": 10,
        "token security": 20,
        "honeypot": 12,
        "rugcheck": 15,
        "rug pull": 10,
        "new pool": 18,
        "new-pool": 18,
        "liquidity pool": 10,
        "holder": 8,
        "spl-token": 15,
        "spl token": 15,
        "token-2022": 12,
        "token2022": 12,
        "dex": 8,
        "defi": 6,
    },
    "agents": {
        "multi-agent": 30,
        "multiagent": 30,
        "multi agent": 30,
        "agent framework": 28,
        "ai-agents": 22,
        "ai agents": 22,
        "ai agent": 20,
        "langgraph": 18,
        "langchain": 12,
        "crewai": 18,
        "autogen": 14,
        "llm": 16,
        "llms": 16,
        "large language": 10,
        "aiagentframework": 18,
        "orchestrating": 10,
        "mcp": 20,
        "model context protocol": 20,
        "grok": 16,
        "xai": 10,
        "orchestration": 10,
        "agent": 10,
    },
    "trading": {
        "trading": 20,
        "trade": 8,
        "exchange": 12,
        "cryptocurrency": 10,
        "cryptocurrencies": 10,
        "crypto": 8,
        "market-data": 10,
        "market data": 10,
        "arbitrage": 8,
        "backtesting": 18,
        "backtest": 18,
        "quantitative": 16,
        "quant": 16,
        "robinhood": 22,
        "stocks": 12,
        "stock": 8,
        "options": 10,
        "equity": 8,
        "algotrading": 16,
        "algorithmic-trading": 16,
        "algorithmic trading": 16,
        "paper trading": 12,
        "market-making": 10,
        "market making": 10,
        "execution": 8,
        "trading-bot": 14,
        "trading bot": 14,
    },
    "browser": {
        "browser automation": 40,
        "playwright": 40,
        "selenium": 40,
        "puppeteer": 30,
        "webdriver": 25,
        "headless browser": 25,
        "browser-use": 30,
    },
    "python": {
        "python": 70,
        "sqlite3": 40,
        "sqlite": 40,
    },
}

# Max points each category can contribute before diminishing-returns combine.
FIT_CATEGORY_CAPS: dict[str, int] = {
    "solana": 80,
    "agents": 80,
    "trading": 70,
    "browser": 40,
    "python": 25,
}

STANDARD_LICENSES = {
    "MIT",
    "Apache-2.0",
    "GPL-3.0",
    "GPL-2.0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "MPL-2.0",
    "ISC",
    "LGPL-3.0",
    "AGPL-3.0",
    "Unlicense",
    "CC0-1.0",
}

API = "https://api.github.com"
USER_AGENT = "RepoRadar-Analyst"
API_VERSION = "2022-11-28"


# ---------------------------------------------------------------------------
# Scoring (kept in sync with the 2026-12-07 manual Analyst batch)
# ---------------------------------------------------------------------------
def commit_score(count: int, cap: int) -> int:
    if count <= 0:
        return 0
    return min(100, int(round(12 + 88 * math.log(count + 1) / math.log(cap + 1))))


def release_score(published_at: str | None, now: datetime) -> int:
    if not published_at:
        return 0
    days = (now - _parse_dt(published_at)).total_seconds() / 86400
    if days <= 7:
        return 100
    if days <= 14:
        return 95
    if days <= 30:
        return 85
    if days <= 60:
        return 70
    if days <= 90:
        return 55
    if days <= 180:
        return 30
    if days <= 365:
        return 15
    return 5


def activity_score(commits_30: int, commits_90: int, published_at: str | None, now: datetime) -> int:
    return int(
        round(
            0.45 * commit_score(commits_30, 250)
            + 0.35 * commit_score(commits_90, 800)
            + 0.20 * release_score(published_at, now)
        )
    )


def _log_level(n: int | float | None) -> int:
    if not n or n <= 0:
        return 0
    return min(100, max(0, int(round(28 * math.log10(n) - 30))))


def _growth_from_stars_per_year(stars_per_year: float) -> int:
    return min(100, max(0, int(round(25 * math.log10(stars_per_year + 1) - 15))))


def _scanner_growth(item: dict[str, Any] | None, stars: int) -> int | None:
    """Optional growth field from scanner.json, mapped to a 0-100 score."""
    if not item:
        return None
    for key in ("growth", "star_growth", "adoption_growth"):
        if key in item and item[key] is not None:
            try:
                val = float(item[key])
            except (TypeError, ValueError):
                continue
            if 0 <= val <= 1:
                return int(round(val * 100))
            return int(max(0, min(100, round(val))))
    prev = item.get("stars_prev") or item.get("previous_stars") or item.get("stars_30d_ago")
    if prev is not None:
        try:
            prev_f = float(prev)
        except (TypeError, ValueError):
            return None
        if prev_f <= 0:
            return 100 if stars > 0 else 0
        # Annualize a 30d delta when stars_30d_ago is used; otherwise treat as
        # a snapshot-to-now rate already baked into the two star counts.
        delta = (stars - prev_f) / prev_f
        if item.get("stars_30d_ago") is not None:
            delta *= 365.25 / 30
        # Map e.g. 0% -> ~15, 50%/yr -> ~40, 100%/yr -> ~50, 10x -> ~85
        return min(100, max(0, int(round(25 * math.log10(max(delta, 0) * 100 + 1) + 15))))
    return None


def adoption_score(
    stars: int,
    forks: int,
    created_at: str | None,
    now: datetime,
    scanner_item: dict[str, Any] | None = None,
) -> int:
    level = 0.75 * _log_level(stars) + 0.25 * _log_level(forks)
    if created_at:
        age_years = max((now - _parse_dt(created_at)).total_seconds() / (365.25 * 86400), 1 / 12)
    else:
        age_years = 1.0
    implied = _growth_from_stars_per_year(stars / age_years)
    scanned = _scanner_growth(scanner_item, stars)
    growth = implied if scanned is None else int(round(0.5 * implied + 0.5 * scanned))
    adoption = int(round(0.7 * level + 0.3 * growth))
    # Anomalous fork/star ratio (seen on inflated or unusual lists).
    # Only clearly anomalous ratios (e.g. forks nearly matching stars).
    if stars > 0 and forks / stars > 0.6:
        adoption = max(0, adoption - 6)
    return adoption


def _issue_score(issues_per_1k_stars: float) -> int:
    ipk = issues_per_1k_stars
    if ipk <= 2:
        return 98
    if ipk <= 5:
        return 90
    if ipk <= 10:
        return 82
    if ipk <= 15:
        return 74
    if ipk <= 25:
        return 62
    if ipk <= 40:
        return 48
    if ipk <= 60:
        return 32
    return 20


def _license_score(spdx_id: str | None) -> int:
    if not spdx_id:
        return 0
    if spdx_id in STANDARD_LICENSES:
        return 100
    if spdx_id == "NOASSERTION":
        return 85
    return 90


def maintenance_score(open_issues: int, stars: int, license_spdx: str | None, archived: bool) -> int:
    ipk = open_issues / max(stars, 1) * 1000
    iss = _issue_score(ipk)
    lic = _license_score(license_spdx)
    if lic == 0:
        maintenance = min(40, int(round(0.4 * iss)))
    else:
        maintenance = int(round(0.65 * iss + 0.35 * lic))
    if archived:
        maintenance = min(15, max(0, maintenance - 50))
    return maintenance


def _haystack(name: str, description: str | None, topics: list[str] | None) -> str:
    topics = topics or []
    # Flatten hyphenated topics so "ai-agents" also matches "ai agents" / "agents".
    topic_bits = []
    for t in topics:
        topic_bits.append(t)
        topic_bits.append(t.replace("-", " "))
    return " ".join([name or "", description or "", " ".join(topic_bits)]).lower()


def _keyword_in(text: str, keyword: str) -> bool:
    kw = keyword.lower()
    if re.search(r"[^\w]", kw):
        # Phrase or hyphenated token: literal substring is enough.
        return kw in text
    return re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", text) is not None


def category_scores(name: str, description: str | None, topics: list[str] | None) -> dict[str, int]:
    text = _haystack(name, description, topics)
    scores: dict[str, int] = {}
    for cat, words in FIT_KEYWORDS.items():
        total = 0
        for kw, weight in words.items():
            if _keyword_in(text, kw):
                total += weight
        scores[cat] = min(100, total)
    return scores


def fit_score(name: str, description: str | None, topics: list[str] | None) -> int:
    cats = category_scores(name, description, topics)
    parts = sorted(
        (FIT_CATEGORY_CAPS[c] * cats[c] / 100.0 for c in FIT_CATEGORY_CAPS if cats.get(c, 0) > 0),
        reverse=True,
    )
    total = 0.0
    decay = 1.0
    for part in parts:
        total += part * decay
        decay *= 0.5
    return min(100, int(round(total)))


def overall_score(activity: int, adoption: int, maintenance: int, fit: int) -> int:
    return int(round(0.25 * activity + 0.25 * adoption + 0.2 * maintenance + 0.3 * fit))


def _parse_dt(value: str) -> datetime:
    value = value.replace("Z", "+00:00")
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def days_since(value: str | None, now: datetime) -> int | None:
    if not value:
        return None
    return int((now - _parse_dt(value)).total_seconds() / 86400)


def rationale(full_name: str, stats: dict[str, Any], scores: dict[str, int], now: datetime) -> str:
    c30, c90 = stats["commits_30"], stats["commits_90"]
    rel_days = days_since(stats.get("release_published_at"), now)
    bits: list[str] = []
    if c30 == 0 and c90 == 0:
        bits.append("no commits in 90d")
    else:
        bits.append(f"{c30}/{c90} commits 30/90d")
    if rel_days is None:
        bits.append("no releases")
    elif rel_days > 365:
        bits.append("stale GitHub releases")
    else:
        bits.append(f"release {rel_days}d ago")
    bits.append(f"{stats['stars']} stars")
    if stats.get("archived"):
        bits.append("archived")
    if not stats.get("license"):
        bits.append("no license")
    fit = scores["fit"]
    if fit >= 80:
        bits.append("strong stack fit")
    elif fit >= 60:
        bits.append("moderate stack fit")
    else:
        bits.append("weak stack fit")
    return f"{full_name.split('/')[-1]}: " + ", ".join(bits) + "."


# ---------------------------------------------------------------------------
# GitHub REST
# ---------------------------------------------------------------------------
def _token() -> str | None:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None


def github_request(path_or_url: str, token: str | None, params: dict[str, str] | None = None) -> tuple[int, Any]:
    if path_or_url.startswith("http"):
        url = path_or_url
    else:
        url = API + path_or_url
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    last_err: Exception | None = None
    for attempt in range(5):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
                if not body:
                    return resp.status, None
                return resp.status, json.loads(body.decode())
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return 404, None
            if exc.code in (403, 429, 500, 502, 503, 504) and attempt < 4:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    wait = float(retry_after) if retry_after else 2 ** attempt
                except ValueError:
                    wait = 2 ** attempt
                time.sleep(min(wait, 30))
                last_err = exc
                continue
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"GitHub API {exc.code} for {url}: {detail}") from exc
        except urllib.error.URLError as exc:
            last_err = exc
            time.sleep(2 ** attempt)
    raise RuntimeError(f"GitHub API failed after retries: {last_err}")


def fetch_repo(full_name: str, token: str | None) -> dict[str, Any]:
    owner, name = full_name.split("/", 1)
    status, data = github_request(f"/repos/{owner}/{name}", token)
    if status != 200 or not data:
        raise RuntimeError(f"failed to fetch repo {full_name} (HTTP {status})")
    license_info = data.get("license") or {}
    spdx = license_info.get("spdx_id")
    return {
        "full_name": data.get("full_name") or full_name,
        "stars": int(data.get("stargazers_count") or 0),
        "forks": int(data.get("forks_count") or 0),
        "created_at": data.get("created_at"),
        "pushed_at": data.get("pushed_at"),
        "archived": bool(data.get("archived")),
        "license": spdx,
        "license_spdx": spdx,
        "open_issues": int(data.get("open_issues_count") or 0),
        "description": data.get("description"),
        "topics": data.get("topics") or [],
        "name": data.get("name") or name,
        "default_branch": data.get("default_branch"),
    }


def fetch_latest_release(full_name: str, token: str | None) -> str | None:
    owner, name = full_name.split("/", 1)
    status, data = github_request(f"/repos/{owner}/{name}/releases/latest", token)
    if status == 404 or not data:
        return None
    return data.get("published_at") or data.get("created_at")


_last_search_at = 0.0


def fetch_commit_count(full_name: str, since: datetime, token: str | None) -> int:
    global _last_search_at
    # Unauthenticated search is 10 req/min; authenticated is 30 req/min.
    min_gap = 6.2 if not token else 0.25
    wait = min_gap - (time.time() - _last_search_at)
    if wait > 0:
        time.sleep(wait)
    since_s = since.strftime("%Y-%m-%d")
    status, data = github_request(
        "/search/commits",
        token,
        params={"q": f"repo:{full_name} committer-date:>={since_s}", "per_page": "1"},
    )
    _last_search_at = time.time()
    if status != 200 or not data:
        raise RuntimeError(f"commit search failed for {full_name} (HTTP {status})")
    return int(data.get("total_count") or 0)


def fetch_stats(full_name: str, token: str | None, now: datetime) -> dict[str, Any]:
    repo = fetch_repo(full_name, token)
    release_at = fetch_latest_release(full_name, token)
    c30 = fetch_commit_count(full_name, now - timedelta(days=30), token)
    c90 = fetch_commit_count(full_name, now - timedelta(days=90), token)
    repo["release_published_at"] = release_at
    repo["commits_30"] = c30
    repo["commits_90"] = c90
    return repo


def score_item(full_name: str, stats: dict[str, Any], now: datetime, scanner_item: dict[str, Any] | None) -> dict[str, Any]:
    activity = activity_score(stats["commits_30"], stats["commits_90"], stats.get("release_published_at"), now)
    adoption = adoption_score(
        stats["stars"],
        stats["forks"],
        stats.get("created_at"),
        now,
        scanner_item,
    )
    maintenance = maintenance_score(
        stats["open_issues"],
        stats["stars"],
        stats.get("license_spdx") if "license_spdx" in stats else stats.get("license"),
        bool(stats.get("archived")),
    )
    fit = fit_score(stats.get("name") or full_name.split("/")[-1], stats.get("description"), stats.get("topics") or [])
    scores = {
        "activity": activity,
        "adoption": adoption,
        "maintenance": maintenance,
        "fit": fit,
        "score": overall_score(activity, adoption, maintenance, fit),
    }
    return {
        "full_name": full_name,
        "score": scores["score"],
        "activity": activity,
        "adoption": adoption,
        "maintenance": maintenance,
        "fit": fit,
        "rationale": rationale(full_name, stats, scores, now),
    }


# ---------------------------------------------------------------------------
# IO
# ---------------------------------------------------------------------------
def repo_root(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    env = os.environ.get("REPO_ROOT")
    if env:
        return Path(env).resolve()
    here = Path(__file__).resolve().parent
    for cand in (Path.cwd(), here, here.parent):
        if (cand / "radar" / "scanner.json").is_file():
            return cand
    return Path.cwd()


def short_sha(sha: str) -> str:
    sha = sha.strip()
    return sha[:7] if sha else "unknown"


def source_commit(root: Path, token: str | None) -> str:
    for key in ("SOURCE_COMMIT", "GITHUB_SHA"):
        val = os.environ.get(key)
        if val:
            return short_sha(val)
    try:
        out = subprocess.check_output(
            ["git", "log", "-1", "--format=%h", "--", "radar/scanner.json"],
            cwd=root,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        if out:
            return short_sha(out)
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        pass
    slug = os.environ.get("GITHUB_REPOSITORY")
    if slug:
        status, data = github_request(
            f"/repos/{slug}/commits",
            token,
            params={"path": "radar/scanner.json", "per_page": "1"},
        )
        if status == 200 and data:
            return short_sha(data[0].get("sha") or "")
    return "unknown"


def load_scanner(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def write_analyst(path: Path, payload: dict[str, Any]) -> None:
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    root = repo_root(argv[0] if argv else None)
    scanner_path = root / "radar" / "scanner.json"
    out_path = root / "radar" / "analyst.json"
    if not scanner_path.is_file():
        print(f"missing {scanner_path}", file=sys.stderr)
        return 1

    scanner = load_scanner(scanner_path)
    items = scanner.get("items") or []
    token = _token()
    now = datetime.now(timezone.utc)
    src = source_commit(root, token)

    failed: list[str] = []
    scored: list[dict[str, Any]] = []
    by_name = {i.get("full_name"): i for i in items if i.get("full_name")}

    for item in items:
        full_name = item.get("full_name")
        if not full_name:
            continue
        try:
            stats = fetch_stats(full_name, token, now)
            scored.append(score_item(full_name, stats, now, by_name.get(full_name)))
            print(
                f"scored {full_name}: {scored[-1]['score']} "
                f"(act={scored[-1]['activity']} ado={scored[-1]['adoption']} "
                f"mnt={scored[-1]['maintenance']} fit={scored[-1]['fit']})",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001 — surface every fetch failure
            failed.append(full_name)
            print(f"ERROR {full_name}: {exc}", file=sys.stderr, flush=True)

    scored.sort(key=lambda r: (-r["score"], r["full_name"]))
    payload = {
        "updated": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_commit": src,
        "items": scored,
    }
    write_analyst(out_path, payload)
    print(f"wrote {out_path} ({len(scored)} items, source_commit={src})")
    if failed:
        print("failed: " + ", ".join(failed), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
