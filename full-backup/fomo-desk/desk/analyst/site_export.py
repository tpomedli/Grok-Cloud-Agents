"""Analyst outputs -> public Netlify site 'fomo-analyst' (https://fomo-analyst.netlify.app).

Files written under analyst-site/public/ (the Netlify publish dir):
  decisions/<mint>.json       latest bus.brain decision for a mint (passes AND rejects; never retry_later)
  decisions-summary.json      rolling summary (newest first, last SUMMARY_MAX decisions + counts)
  dryrun-<mint>.json          result of `python3 -m analyst.analyst dry-run`
  index.html                  small viewer (reads decisions-summary.json)

The site is public (no password gate). Everything written is passed through redact_obj and a
leak check; a file that still contains a secret is NOT written, and deploy_now leak-checks
the public tree again before upload.

DEPLOY: `python3 -m analyst.site_export deploy` deploys only if the public tree hash changed since the
last successful deploy, and at most once every DEPLOY_MIN_INTERVAL_S (600s). The analyst loop calls
`maybe_deploy()` after each cycle, which launches that command detached. Credential: a Netlify connector
proxy path in secrets/analyst_netlify_deploy.env (NETLIFY_MCP_PROXY_PATH); if it is missing/expired the
deploy fails closed, is logged, and files simply stay local until the credential is refreshed.
Every export/deploy step is wrapped so it can never break the Analyst loop."""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import config as C
from .redact import redact, redact_obj, _secrets

SITE_DIR = Path(os.getenv("ANALYST_SITE_DIR", C.DESK_DIR / "analyst-site"))
PUBLIC = SITE_DIR / "public"
DECISIONS = PUBLIC / "decisions"
SUMMARY = PUBLIC / "decisions-summary.json"
STATE_FILE = Path(os.getenv("ANALYST_SITE_STATE", C.DESK_DIR / "analyst" / "site_state.json"))
SITE_ID = "277691c9-680a-4ae6-b34b-0c9f252e8a12"
SITE_URL = "https://fomo-analyst.netlify.app"
SUMMARY_MAX = 500
DEPLOY_MIN_INTERVAL_S = 600
DEPLOY_ENV = C.DESK_DIR / "secrets" / "analyst_netlify_deploy.env"
_MINT = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_LEAK = re.compile(r"(?i)(api[_-]?key=(?!REDACTED)|xai-[A-Za-z0-9]{20,}|bearer\s+(?!REDACTED)\S{12,}|helius-rpc\.com/\?)")


class LeakError(Exception):
    pass


def _leftover_secrets():
    """Values from leftover site-password files, if they still exist, plus ANALYST_SITE_PASSWORD in the env."""
    out = []
    v = os.environ.get("ANALYST_SITE_PASSWORD")
    if v and len(v) >= 8:
        out.append(v)
    base = C.DESK_DIR / "secrets"
    for path in (base / "analyst_site.env", base / "analyst_site_password.txt"):
        try:
            raw = path.read_text()
        except OSError:
            continue
        if path.name.endswith(".env"):
            for ln in raw.splitlines():
                if ln.startswith("ANALYST_SITE_PASSWORD="):
                    val = ln.split("=", 1)[1].strip()
                    if val:
                        out.append(val)
        else:
            val = raw.strip()
            if val:
                out.append(val)
    return out


def _check_leak(text):
    """Raise if any known secret (or key-looking string) survives into publishable text."""
    for v in _secrets() + _leftover_secrets():
        if v and v in text:
            raise LeakError("secret value present in output")
    if _LEAK.search(text):
        raise LeakError("secret-looking pattern present in output")


def _write_if_changed(path, text):
    """Atomic write; returns True if content changed."""
    _check_leak(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.read_text() == text:
            return False
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)
    return True


def _dump(obj):
    return json.dumps(redact_obj(obj), indent=1, sort_keys=True, default=str) + "\n"


def _brief(d):
    sc = d.get("score") or {}
    soc = d.get("social") or {}
    return {
        "mint": d.get("mint"), "symbol": d.get("symbol"), "pass": d.get("pass"), "reason": d.get("reason"),
        "ts": d.get("ts"), "green": d.get("green"), "score": sc.get("score") if isinstance(sc, dict) else sc,
        "threshold": d.get("threshold"), "size_multiplier": d.get("size_multiplier"),
        "shill_ring": bool(soc.get("shill_ring")) if isinstance(soc, dict) else None,
        "price_usd": d.get("price_usd"), "liquidity_usd": d.get("liquidity_usd"), "coin_url": d.get("coin_url"),
        "file": f"decisions/{d.get('mint')}.json",
    }


def rebuild_summary():
    items = []
    for p in DECISIONS.glob("*.json"):
        try:
            items.append(_brief(json.loads(p.read_text())))
        except (OSError, ValueError):
            continue
    items.sort(key=lambda x: x.get("ts") or 0, reverse=True)
    items = items[:SUMMARY_MAX]
    reasons = {}
    for i in items:
        if not i["pass"]:
            r = re.sub(r"[0-9.]+", "#", str(i["reason"]))[:80]
            reasons[r] = reasons.get(r, 0) + 1
    # no wall-clock field: the file changes only when decisions change (drives deploy-on-change)
    summary = {"decisions": len(items), "passes": sum(1 for i in items if i["pass"]),
               "rejects": sum(1 for i in items if not i["pass"]),
               "top_reject_reasons": sorted(reasons.items(), key=lambda kv: -kv[1])[:10],
               "latest_ts": items[0]["ts"] if items else None, "items": items}
    return _write_if_changed(SUMMARY, _dump(summary))


def export_decision(decision):
    """Called after each real (non-dry-run, non-retry) decision. Never raises."""
    try:
        if not decision or decision.get("retry_later") or decision.get("dry_run"):
            return False
        mint = decision.get("mint") or ""
        if not _MINT.match(mint):
            return False
        changed = _write_if_changed(DECISIONS / f"{mint}.json", _dump(decision))
        if changed:
            rebuild_summary()
        return changed
    except Exception as e:  # incl. LeakError: skip publishing, never break the loop
        _log("export_decision_failed", type(e).__name__, str(e))
        return False


def export_dryrun(decision):
    try:
        mint = (decision or {}).get("mint") or ""
        if not _MINT.match(mint):
            return False
        return _write_if_changed(PUBLIC / f"dryrun-{mint}.json", _dump(decision))
    except Exception as e:
        _log("export_dryrun_failed", type(e).__name__, str(e))
        return False


def backfill(desk=None):
    """Write every analyst bus.brain decision on the bus (latest per mint wins). Idempotent."""
    from .desk import Desk
    desk = desk or Desk()
    if not desk.bus:
        return 0
    n, since = 0, 0
    while True:
        msgs = desk.bus.consume("bus.brain", consumer="__site_export__", since_id=since, limit=500, include_acked=True)
        if not msgs:
            break
        for m in msgs:
            since = max(since, m["id"])
            if m.get("sender") == "analyst" and export_decision(m["payload"]):
                n += 1
    legacy = C.DESK_DIR / "analyst" / "dryrun_last.json"
    try:
        export_dryrun(json.loads(legacy.read_text()))
    except (OSError, ValueError):
        pass
    write_index()
    return n


INDEX_HTML = """<!doctype html><html><head><meta charset="utf-8"><meta name="robots" content="noindex,nofollow">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>FOMO Analyst outputs</title>
<style>body{font:14px system-ui;background:#0b0d10;color:#e6e8eb;margin:0;padding:1.5rem}h1{font-size:1.2rem}
table{border-collapse:collapse;width:100%}td,th{padding:.35rem .6rem;border-bottom:1px solid #222;text-align:left}
.p{color:#4ade80}.r{color:#f87171}a{color:#7aa2ff}small{color:#8b9097}code{color:#aab}</style></head><body>
<h1>FOMO Analyst outputs</h1><p id=s>loading...</p>
<table id=t><thead><tr><th>time</th><th>symbol</th><th>result</th><th>score</th><th>reason</th><th>json</th></tr></thead><tbody></tbody></table>
<script>fetch('decisions-summary.json').then(r=>r.json()).then(d=>{
document.getElementById('s').textContent=d.decisions+' decisions: '+d.passes+' pass, '+d.rejects+' reject';
const b=document.querySelector('#t tbody');d.items.forEach(i=>{const tr=document.createElement('tr');
const c=(t,cl)=>{const td=document.createElement('td');td.textContent=t==null?'':t;if(cl)td.className=cl;tr.appendChild(td);return td};
c(i.ts?new Date(i.ts*1000).toLocaleString():'');c(i.symbol);c(i.pass?'PASS':'reject',i.pass?'p':'r');
c(i.score==null?'':Number(i.score).toFixed(1));c(i.reason);const td=c('');const a=document.createElement('a');
a.href=i.file;a.textContent=String(i.mint).slice(0,8)+'...';td.appendChild(a);b.appendChild(tr)})}).catch(e=>{document.getElementById('s').textContent='error loading summary'})</script></body></html>
"""


def write_index():
    return _write_if_changed(PUBLIC / "index.html", INDEX_HTML)


# ---------------------------------------------------------------- deploy
def tree_hash():
    h = hashlib.sha256()
    for root in (PUBLIC, SITE_DIR / "netlify", SITE_DIR / "netlify.toml"):
        if not root.exists():
            continue
        files = [root] if root.is_file() else sorted(p for p in root.rglob("*") if p.is_file())
        for p in files:
            if p.name.startswith(".tmp-"):
                continue
            h.update(str(p.relative_to(SITE_DIR)).encode()); h.update(b"\0"); h.update(p.read_bytes()); h.update(b"\0")
    return h.hexdigest()


def _state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _save_state(**kw):
    s = _state(); s.update(kw)
    STATE_FILE.write_text(json.dumps(s, indent=1))


def _log(event, *a):
    try:
        C.LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(C.ANALYST_LOG, "a") as f:
            f.write(redact(json.dumps({"event": "site_" + event, "ts": time.time(), "info": [str(x)[:200] for x in a]})) + "\n")
    except OSError:
        pass


def _proxy_path():
    try:
        for ln in DEPLOY_ENV.read_text().splitlines():
            if ln.startswith("NETLIFY_MCP_PROXY_PATH="):
                return ln.split("=", 1)[1].strip()
    except OSError:
        pass
    return None


def deploy_due(now=None):
    """(due, reason). Pure-ish: used by maybe_deploy and tests."""
    now = time.time() if now is None else now
    st = _state()
    if st.get("deployed_hash") == tree_hash():
        return False, "unchanged"
    if now - float(st.get("last_attempt_ts") or 0) < DEPLOY_MIN_INTERVAL_S:
        return False, "throttled"
    if not _proxy_path():
        return False, "no deploy credential"
    return True, "changed"


def deploy_now():
    """Run the deploy (blocking). Returns True on success. Fails closed."""
    lock = STATE_FILE.with_suffix(".lock")
    try:
        if lock.exists() and time.time() - lock.stat().st_mtime < 900:
            return False
        lock.write_text(str(os.getpid()))
        due, why = deploy_due()
        if not due:
            _log("deploy_skipped", why)
            return False
        h = tree_hash()
        _save_state(last_attempt_ts=time.time())
        for p in PUBLIC.rglob("*.json"):  # final leak check over everything about to ship
            _check_leak(p.read_text())
        cmd = ["npx", "-y", "@netlify/mcp@latest", "--site-id", SITE_ID, "--proxy-path", _proxy_path()]
        r = subprocess.run(cmd, cwd=str(SITE_DIR), capture_output=True, text=True, timeout=600)
        out = redact(re.sub(r"proxy/[A-Za-z0-9._-]+", "proxy/REDACTED", (r.stdout or "") + (r.stderr or "")))
        ok = r.returncode == 0 and "Deploy is ready" in out
        if ok:
            _save_state(deployed_hash=h, deployed_ts=time.time(), last_error=None)
        else:
            _save_state(last_error=out[-300:])
        _log("deploy_ok" if ok else "deploy_failed", out[-200:])
        return ok
    except Exception as e:
        _log("deploy_error", type(e).__name__, str(e))
        return False
    finally:
        try:
            lock.unlink()
        except OSError:
            pass


def maybe_deploy():
    """Loop hook: fire-and-forget detached deploy when content changed. Never raises or blocks."""
    try:
        due, _ = deploy_due()
        if due:
            subprocess.Popen([sys.executable, "-m", "analyst.site_export", "deploy"], cwd=str(C.DESK_DIR),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            return True
    except Exception as e:
        _log("maybe_deploy_error", type(e).__name__)
    return False


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "backfill":
        print(json.dumps({"written": backfill()}))
    elif cmd == "deploy":
        print(json.dumps({"deployed": deploy_now()}))
    elif cmd == "status":
        due, why = deploy_due()
        st = _state()
        print(json.dumps({"deploy_due": due, "why": why, "deployed_ts": st.get("deployed_ts"),
                          "last_error": st.get("last_error"), "decisions": len(list(DECISIONS.glob('*.json')))}))
    else:
        print("usage: python3 -m analyst.site_export backfill|deploy|status", file=sys.stderr); sys.exit(2)


if __name__ == "__main__":
    main(sys.argv)
