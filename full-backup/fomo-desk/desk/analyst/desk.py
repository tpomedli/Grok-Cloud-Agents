"""Desk adapters over the Scanner-owned shared files in the desk dir (bus.py, db.py, links.py).
Analyst never edits those files; it only calls their public functions.

  candidates():           bus.consume("bus.analyst", consumer="analyst") - Scanner's forwarded mints
                          payload: mint, pool, dex, symbol, liquidity_usd, scanner_liq_usd, price_usd,
                                   pool_created_at, layers_1_3, status, source
  ack(msg):               bus.ack(id, "analyst") after a decision is recorded
  publish_brain(d):       bus.publish("bus.brain", d, sender="analyst")
  emit_layer(mint, r):    bus.publish("bus.stream", {"event":"analyst.layer", ...})  # ASSUMPTION: no SSE
                          endpoint exists yet; whoever builds /stream should relay topic bus.stream
  push(kind, msg, data):  bus.push(kind, msg, sender="analyst")  (desk relays bus.push to Telegram)
  threshold:              settings table key analyst_threshold | score_threshold | threshold
If bus.py is absent (e.g. unit tests), everything goes to analyst/outbox.jsonl instead."""
import json
import sys
import time
from . import config as C

SENDER = "analyst"


def _import_desk(name):
    if not (C.DESK_DIR / f"{name}.py").exists():
        return None
    if str(C.DESK_DIR) not in sys.path:
        sys.path.insert(0, str(C.DESK_DIR))
    return __import__(name)


class Desk:
    def __init__(self):
        self.bus = _import_desk("bus")
        self.db = _import_desk("db") if self.bus else None
        self.links = _import_desk("links")
        self.outbox = C.DESK_DIR / "analyst" / "outbox.jsonl"

    @property
    def mode(self):
        return "bus.py" if self.bus else "local-fallback"

    def _local(self, kind, payload):
        with open(self.outbox, "a") as f:
            f.write(json.dumps({"ts": time.time(), "kind": kind, **payload}) + "\n")

    def candidates(self):
        if not self.bus:
            return []
        out = []
        for m in self.bus.consume("bus.analyst", consumer=SENDER):
            c = dict(m["payload"]); c["_bus_id"] = m["id"]
            out.append(c)
        return out

    def ack(self, cand):
        if self.bus and cand.get("_bus_id"):
            self.bus.ack(cand["_bus_id"], SENDER)

    def publish_brain(self, decision):
        if self.bus:
            return self.bus.publish("bus.brain", decision, SENDER)
        self._local("bus.brain", {"data": decision})

    def emit_layer(self, mint, layer):
        ev = {"event": "analyst.layer", "mint": mint, **layer}
        if self.bus:
            return self.bus.publish("bus.stream", ev, SENDER)
        self._local("bus.stream", {"data": ev})

    def push(self, kind, text, data=None):
        if self.bus:
            return self.bus.push(kind, text, SENDER, payload=data)
        self._local("push", {"kind": kind, "text": text})

    def coin_url(self, mint):
        # Prefer a live env/settings FOMO_BASE_URL over links.py's import-time value,
        # which is still the TODO placeholder unless Trevor sets the env before import.
        from .executor_fields import coin_url as _coin_url
        return _coin_url(mint, desk=self)

    def settings(self):
        if not self.db:
            return {}
        conn = self.db.connect()
        try:
            return self.db.all_settings(conn)
        finally:
            conn.close()


def load_threshold(desk=None):
    """Threshold from desk settings table. None -> nothing passes (no default invented)."""
    s = (desk or Desk()).settings()
    for k in ("analyst_threshold", "score_threshold", "threshold"):
        if s.get(k) not in (None, ""):
            try:
                return float(s[k])
            except ValueError:
                pass
    return None


def load_chase_cap(desk=None):
    """Chase cap (DexScreener priceChange.h1 %). Settings override config/env default."""
    s = (desk or Desk()).settings()
    for k in ("chase_cap_h1_pct", "analyst_chase_cap_h1_pct"):
        if s.get(k) not in (None, ""):
            try:
                return float(s[k])
            except ValueError:
                pass
    return float(C.CHASE_CAP_H1_PCT)
