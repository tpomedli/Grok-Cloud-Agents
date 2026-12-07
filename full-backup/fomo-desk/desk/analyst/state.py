"""Analyst-owned persistence: tonight's reject list + social rate limiting."""
import sqlite3
import time
from datetime import datetime, timedelta
from . import config as C


def night_key(ts=None):
    t = datetime.fromtimestamp(time.time() if ts is None else ts)
    return (t - timedelta(hours=C.NIGHT_RESET_HOUR)).strftime("%Y-%m-%d")


class State:
    def __init__(self, path=None):
        self.con = sqlite3.connect(str(path or C.STATE_DB))
        self.con.executescript("""
        CREATE TABLE IF NOT EXISTS rejects(mint TEXT, night TEXT, reason TEXT, ts REAL, PRIMARY KEY(mint, night));
        CREATE TABLE IF NOT EXISTS social_runs(mint TEXT PRIMARY KEY, ts REAL, value REAL);
        """)

    def rejected_tonight(self, mint, ts=None):
        return self.con.execute("SELECT 1 FROM rejects WHERE mint=? AND night=?",
                                (mint, night_key(ts))).fetchone() is not None

    def reject(self, mint, reason, ts=None):
        ts = time.time() if ts is None else ts
        self.con.execute("INSERT OR IGNORE INTO rejects VALUES(?,?,?,?)", (mint, night_key(ts), reason, ts))
        self.con.commit()

    def social_done(self, mint):
        return self.con.execute("SELECT 1 FROM social_runs WHERE mint=?", (mint,)).fetchone() is not None

    def social_count_last_hour(self, now=None):
        now = time.time() if now is None else now
        return self.con.execute("SELECT COUNT(*) FROM social_runs WHERE ts>?", (now - 3600,)).fetchone()[0]

    def record_social(self, mint, value, now=None):
        self.con.execute("INSERT OR REPLACE INTO social_runs VALUES(?,?,?)",
                         (mint, time.time() if now is None else now, value))
        self.con.commit()
