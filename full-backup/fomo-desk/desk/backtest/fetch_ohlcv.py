"""Fetch public GeckoTerminal 1-minute OHLCV for every pool the Analyst scored.
Read-only: reads desk_copy.db, writes ohlcv_cache.json. Never touches the live desk."""
import sqlite3, json, time, urllib.request, os, datetime as dt
DB = os.path.join(os.path.dirname(__file__), 'desk_copy.db')
OUT = os.path.join(os.path.dirname(__file__), 'ohlcv_cache.json')
cache = json.load(open(OUT)) if os.path.exists(OUT) else {}
c = sqlite3.connect(DB)
rows = c.execute("select payload, ts from bus where topic='bus.brain' and sender='analyst' order by id").fetchall()
def get(url):
    for attempt in range(5):
        try:
            req = urllib.request.Request(url, headers={'Accept': 'application/json', 'User-Agent': 'Mozilla/5.0'})
            return json.load(urllib.request.urlopen(req, timeout=30))
        except urllib.error.HTTPError as e:
            if e.code == 429: time.sleep(20); continue
            if e.code == 404: return None
            time.sleep(5)
        except Exception: time.sleep(5)
    return None
for p, ts in rows:
    d = json.loads(p); pool = d['pool']
    if pool in cache: continue
    t0 = int(dt.datetime.fromisoformat(ts.replace('Z', '+00:00')).timestamp())
    end = t0 + 8 * 3600
    candles = {}
    before = end
    for _ in range(3):
        u = (f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute"
             f"?aggregate=1&limit=1000&currency=usd&token={d['mint']}&before_timestamp={before}")
        j = get(u); time.sleep(2.2)
        if not j: break
        l = j['data']['attributes']['ohlcv_list']
        for k in l: candles[k[0]] = k
        if not l or min(k[0] for k in l) <= t0 - 3 * 3600: break
        before = min(k[0] for k in l)
    cache[pool] = sorted(candles.values())
    print(d.get('symbol'), len(cache[pool]), flush=True)
    json.dump(cache, open(OUT, 'w'))
