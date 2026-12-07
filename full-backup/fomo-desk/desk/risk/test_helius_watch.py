"""Watch-set tests for helius_feed.py: waiting + opened_tonight + positions, no wSOL websocket,
hot-mint polling, subscription-cap priority, additive tracked_reason. No key, no network.

Uses a small SCHEMA-ONLY temp db, never a copy of the live desk.db.

  cd /workspace/fomo-desk && python3 -m unittest risk.test_helius_watch -v
"""
import atexit as _atexit
import os
import shutil as _shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DESK = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="helius_watch_")
_atexit.register(_shutil.rmtree, TMP, ignore_errors=True)
os.environ["FOMO_DESK_DB"] = os.path.join(TMP, "never_live.db")
sys.path[:0] = [HERE, DESK]

import helius_feed as H  # noqa: E402

WSOL = H.WSOL
T0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
POS = "PosMint11111111111111111111111111111111111"
WAIT = "WaitMint1111111111111111111111111111111111"
OPEN = "OpenMint1111111111111111111111111111111111"
BOTH = "BothMint1111111111111111111111111111111111"
HOT = "HotMint11111111111111111111111111111111111"
OLD = "OldMint11111111111111111111111111111111111"


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class WatchDB(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(TMP, self.id().split(".")[-1] + ".db")
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE settings(key TEXT, value TEXT);
            CREATE TABLE positions(id INTEGER PRIMARY KEY, mint TEXT, pool TEXT, symbol TEXT, status TEXT, qty REAL);
            CREATE TABLE waiting_mints(mint TEXT, pool TEXT, state TEXT);
            CREATE TABLE opened_tonight(mint TEXT, opened_at TEXT, source TEXT, note TEXT);
            CREATE TABLE prices(id INTEGER PRIMARY KEY, mint TEXT, pool TEXT, price_usd REAL,
                                volume_m5 REAL, volume_h1 REAL, ts TEXT);
        """)
        self.conn.execute("INSERT INTO settings VALUES('opened_tonight_window_h','24')")

    def tearDown(self):
        self.conn.close()

    def add_pos(self, mint, pool="Ppos", status="open", qty=1, symbol="S"):
        self.conn.execute("INSERT INTO positions(mint,pool,symbol,status,qty) VALUES(?,?,?,?,?)",
                          (mint, pool, symbol, status, qty))

    def add_wait(self, mint, pool="Pwait", state="waiting"):
        self.conn.execute("INSERT INTO waiting_mints VALUES(?,?,?)", (mint, pool, state))

    def add_opened(self, mint, hours_ago=1):
        self.conn.execute("INSERT INTO opened_tonight VALUES(?,?,?,?)",
                          (mint, iso(T0 - timedelta(hours=hours_ago)), "paper", ""))

    def add_vol(self, mint, m5=None, h1=None, pool=None, ts=None):
        self.conn.execute("INSERT INTO prices(mint,pool,price_usd,volume_m5,volume_h1,ts) VALUES(?,?,?,?,?,?)",
                          (mint, pool, 1.0, m5, h1, ts or iso(T0)))

    def targets(self):
        rows, skipped = H.watch_targets(self.conn, now=T0)
        return {r["mint"]: r for r in rows}, skipped


class TestDailyVolume(unittest.TestCase):
    def test_prefers_m5_then_h1_then_zero(self):
        self.assertAlmostEqual(H.daily_volume_usd(volume_m5=1000), 1000 * 288)
        self.assertAlmostEqual(H.daily_volume_usd(volume_h1=1000), 1000 * 24)
        self.assertAlmostEqual(H.daily_volume_usd(volume_m5=10, volume_h1=99999), 10 * 288)
        self.assertEqual(H.daily_volume_usd(), 0.0)


class TestWatchTargets(WatchDB):
    def test_1_merges_three_sources_and_skips_wsol(self):
        self.add_pos(POS)
        self.add_wait(WAIT)
        self.add_wait(WSOL, pool=None)
        self.add_opened(OPEN, hours_ago=2)
        rows, skipped = self.targets()
        self.assertTrue(skipped)
        self.assertEqual(set(rows), {POS, WAIT, OPEN})
        self.assertEqual(rows[POS]["reason"], "position")
        self.assertEqual(rows[WAIT]["reason"], "waiting")
        self.assertEqual(rows[OPEN]["reason"], "opened_tonight")
        self.assertNotIn(WSOL, rows)

    def test_2_reason_priority_position_beats_opened_beats_waiting(self):
        self.add_wait(BOTH, pool="Pwait")
        self.add_opened(BOTH)
        self.add_pos(BOTH, pool="Ppos")
        rows, _ = self.targets()
        self.assertEqual(rows[BOTH]["reason"], "position")
        self.assertEqual(rows[BOTH]["pool"], "Ppos")
        # opened + waiting, no position
        self.add_wait(OPEN, pool="Pw")
        self.add_opened(OPEN)
        rows, _ = self.targets()
        self.assertEqual(rows[OPEN]["reason"], "opened_tonight")
        self.assertEqual(rows[OPEN]["pool"], "Pw")  # inherited from waiting

    def test_3_opened_tonight_window_excludes_old_rows(self):
        self.add_opened(OPEN, hours_ago=2)
        self.add_opened(OLD, hours_ago=25)
        rows, _ = self.targets()
        self.assertIn(OPEN, rows)
        self.assertNotIn(OLD, rows)

    def test_4_pool_filled_from_closed_position_or_prices(self):
        self.add_opened(OPEN)  # no pool on opened_tonight
        self.add_pos(OPEN, pool="Pclosed", status="closed", qty=0)
        self.add_wait(WAIT, pool=None)
        self.add_vol(WAIT, m5=1, pool="Pfromprices")
        rows, _ = self.targets()
        self.assertEqual(rows[OPEN]["pool"], "Pclosed")
        self.assertEqual(rows[WAIT]["pool"], "Pfromprices")

    def test_5_ignores_non_waiting_and_zero_qty_positions(self):
        self.add_wait(WAIT, state="done")
        self.add_pos(POS, qty=0)
        rows, _ = self.targets()
        self.assertEqual(rows, {})

    def test_6_missing_tables_are_fine(self):
        self.conn.execute("DROP TABLE waiting_mints")
        self.conn.execute("DROP TABLE opened_tonight")
        self.add_pos(POS)
        rows, skipped = H.watch_targets(self.conn, now=T0)
        self.assertEqual([r["mint"] for r in rows], [POS])
        self.assertFalse(skipped)


class TestClassify(unittest.TestCase):
    def _rows(self, *items):
        return [{"mint": m, "pool": "P", "reason": r} for m, r in items]

    def test_1_hot_mint_is_polled_quiet_is_ws(self):
        rows = self._rows((HOT, "waiting"), (WAIT, "waiting"))
        vols = {HOT: H.HOT_VOL_USD_DAY + 1, WAIT: H.HOT_VOL_USD_DAY - 1}
        out, dropped = H.classify_targets(rows, vols)
        by = {x["mint"]: x for x in out}
        self.assertEqual(by[HOT]["mode"], "poll")
        self.assertEqual(by[WAIT]["mode"], "ws")
        self.assertEqual(dropped, [])

    def test_2_exactly_threshold_stays_on_websocket(self):
        out, _ = H.classify_targets(self._rows((HOT, "waiting")), {HOT: H.HOT_VOL_USD_DAY})
        self.assertEqual(out[0]["mode"], "ws")

    def test_3_wsol_never_classified(self):
        out, dropped = H.classify_targets([{"mint": WSOL, "pool": None, "reason": "waiting"}], {WSOL: 1e9})
        self.assertEqual((out, dropped), ([], []))

    def test_4_cap_drops_waiting_first_then_opened_never_a_position(self):
        # 1 position + 1 opened_tonight + 3 waiting, 2 accounts each, cap 4 -> keep pos+opened (4) and drop all waiting
        rows = self._rows((POS, "position"), (OPEN, "opened_tonight"),
                          ("W1", "waiting"), ("W2", "waiting"), ("W3", "waiting"))
        out, dropped = H.classify_targets(rows, {}, max_ws_accounts=4)
        self.assertEqual({x["mint"] for x in out}, {POS, OPEN})
        self.assertEqual({d["mint"] for d in dropped}, {"W1", "W2", "W3"})
        self.assertTrue(all(d["why"] == "ws_account_cap" for d in dropped))

    def test_5_poll_mints_do_not_consume_the_ws_cap(self):
        # 3 hot waiting (poll) + 1 quiet waiting (ws, 2 accts) with cap 2: the quiet one still fits
        rows = self._rows((HOT, "waiting"), ("H2", "waiting"), ("H3", "waiting"), (WAIT, "waiting"))
        vols = {HOT: 5e7, "H2": 5e7, "H3": 5e7, WAIT: 1}
        out, dropped = H.classify_targets(rows, vols, max_ws_accounts=2)
        self.assertEqual(dropped, [])
        self.assertEqual(sum(1 for x in out if x["mode"] == "poll"), 3)
        self.assertEqual([x["mint"] for x in out if x["mode"] == "ws"], [WAIT])

    def test_6_positions_are_kept_even_when_they_exceed_the_cap(self):
        rows = self._rows(("P1", "position"), ("P2", "position"), ("P3", "position"))
        out, dropped = H.classify_targets(rows, {}, max_ws_accounts=2)  # 3*2=6 > 2
        self.assertEqual(len(out), 3)
        self.assertEqual(dropped, [])


class TestTrackedReasonColumn(unittest.TestCase):
    def test_additive_column_and_row_write(self):
        path = os.path.join(TMP, "reasoncol.db")
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE helius_prices(mint TEXT, price_usd REAL, source TEXT, slot INTEGER, ts TEXT, liq_usd REAL)")
        c.execute("INSERT INTO helius_prices VALUES('old', 1.0, 'x', 1, '2026-01-01T00:00:00.000Z', 10)")
        c.commit()
        c.close()
        conn = H.connect_db(path)
        H.ensure_table(conn, path, backup=False)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(helius_prices)")]
        self.assertIn("tracked_reason", cols)
        self.assertEqual(conn.execute("SELECT price_usd, tracked_reason FROM helius_prices").fetchone()[0], 1.0)
        feed = H.Feed.__new__(H.Feed)
        feed.rows_written, feed.last_row_ts = 0, None
        feed.write_rows([("n", 2.0, "helius:pumpswap", 9, 50.0, "waiting")], conn)
        r = conn.execute("SELECT mint, tracked_reason, liq_usd FROM helius_prices WHERE mint='n'").fetchone()
        self.assertEqual((r["mint"], r["tracked_reason"]), ("n", "waiting"))
        self.assertAlmostEqual(r["liq_usd"], 50.0)
        # 5-tuples still write (reason NULL) so older call sites keep working
        feed.write_rows([("o", 3.0, "helius:x", 1, None)], conn)
        self.assertIsNone(conn.execute("SELECT tracked_reason FROM helius_prices WHERE mint='o'").fetchone()[0])

    def test_price_tuple_carries_reason_from_the_track(self):
        sv, qv = H.b58encode(bytes(32)), H.b58encode(bytes([1]) + bytes(31))
        # use real-looking vaults from TestBook style
        sv = H.b58encode(bytes([7]) * 32)
        qv = H.b58encode(bytes([8]) * 32)
        pool = bytearray(301)
        mint = "6B5X3keXJ4J8LLvswa2mbqMhrRDbt85Jo88sbB6apump"
        pool[43:75] = H.b58decode(mint)
        pool[75:107] = H.b58decode(H.WSOL)
        pool[139:171] = H.b58decode(sv)
        pool[171:203] = H.b58decode(qv)
        tr = H.make_track(mint, H.PUMPSWAP_PROGRAM, "P", bytes(pool), mint_decimals=6)
        tr.reason = "opened_tonight"
        book = H.PriceBook()
        book.add(tr)
        book.set_sol(70.0, "raydium", 0)

        def tok(n):
            return bytes([1]) * 32 + bytes([2]) * 32 + __import__("struct").pack("<Q", n) + b"\0" * 93
        book.on_account(sv, 1, tok(2_000_000 * 10 ** 6), 1.0)
        row = book.on_account(qv, 1, tok(100 * 10 ** 9), 1.0)
        self.assertEqual(row[5], "opened_tonight")
        ka = book.keepalives(10.0, True)
        self.assertEqual(ka[0][5], "opened_tonight")


if __name__ == "__main__":
    unittest.main()
