"""Offline tests for helius_feed.py: price math, parsers, PDA, redaction, backoff, additive db. NO key, NO network.

  cd /workspace/fomo-desk && python3 -m unittest risk.test_helius_feed -v

Synthetic account bytes are built with struct.pack from the documented layouts; fixtures/pumpswap_pool_3HZez.b64 is a
real PumpSwap pool account recorded from mainnet (public chain data, no secrets) to pin the offsets.
"""
import base64
import io
import json
import logging
import os
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
DESK = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="helius_test_")
import atexit as _atexit, shutil as _shutil
_atexit.register(_shutil.rmtree, TMP, ignore_errors=True)
os.environ["FOMO_DESK_DB"] = os.path.join(TMP, "never_live.db")
os.environ.pop("HELIUS_API_KEY", None)
sys.path[:0] = [HERE, DESK]

import helius_feed as H  # noqa: E402

MINT = "6B5X3keXJ4J8LLvswa2mbqMhrRDbt85Jo88sbB6apump"
POOL = "3HZez3ezzSDTZaT12pqMZwii8Ury9rknjQumsJQYwYt7"
VB = "11111111111111111111111111111111"  # a valid 32-byte base58 (all zero) used as filler


def pk(n):  # deterministic fake pubkey bytes
    return bytes([n]) * 32


def bc_bytes(v_token, v_sol, r_token=0, r_sol=0, supply=1_000_000_000_000_000, complete=False):
    return b"\x17\xb7\xf8\x37\x60\xd8\xac\x60" + struct.pack("<QQQQQ?", v_token, v_sol, r_token, r_sol, supply, complete) + b"\0" * 32


def token_acct(amount):
    return pk(1) + pk(2) + struct.pack("<Q", amount) + b"\0" * 93


def pumpswap_bytes(base_mint, quote_mint, base_vault, quote_vault):
    d = bytearray(301)
    d[43:75], d[75:107], d[139:171], d[171:203] = (H.b58decode(base_mint), H.b58decode(quote_mint),
                                                    H.b58decode(base_vault), H.b58decode(quote_vault))
    return bytes(d)


def raydium_bytes(base_dec, quote_dec, base_vault, quote_vault, base_mint, quote_mint):
    d = bytearray(752)
    struct.pack_into("<QQ", d, 32, base_dec, quote_dec)
    d[336:368], d[368:400], d[400:432], d[432:464] = (H.b58decode(base_vault), H.b58decode(quote_vault),
                                                      H.b58decode(base_mint), H.b58decode(quote_mint))
    return bytes(d)


class TestMath(unittest.TestCase):
    def test_bonding_curve_initial_pumpfun_price(self):
        """pump.fun launch reserves: 1,073,000,191 tokens (6 dec) and 30 SOL virtual -> 2.796e-8 SOL per token."""
        bc = H.parse_bonding_curve(bc_bytes(1_073_000_191_000_000, 30_000_000_000))
        self.assertEqual(bc["v_sol"], 30_000_000_000)
        p = H.bonding_curve_price_sol(bc["v_sol"], bc["v_token"])
        self.assertAlmostEqual(p, 30 / 1_073_000_191, places=15)
        self.assertAlmostEqual(p * 70.0, 1.9571e-6, places=9)  # at $70/SOL

    def test_bonding_curve_after_buys_price_rises(self):
        a = H.bonding_curve_price_sol(30_000_000_000, 1_073_000_191_000_000)
        b = H.bonding_curve_price_sol(35_000_000_000, 919_000_000_000_000)  # more SOL in, fewer tokens left
        self.assertGreater(b, a)
        self.assertAlmostEqual(b, 35 / 919_000_000, places=14)

    def test_bonding_curve_zero_reserves_is_none(self):
        self.assertIsNone(H.bonding_curve_price_sol(0, 10))
        self.assertIsNone(H.bonding_curve_price_sol(10, 0))

    def test_complete_flag_parsed(self):
        self.assertTrue(H.parse_bonding_curve(bc_bytes(1, 1, complete=True))["complete"])
        self.assertFalse(H.parse_bonding_curve(bc_bytes(1, 1))["complete"])

    def test_amm_wsol_quote(self):
        # pool holds 2,000,000 tokens (6 dec) and 100 SOL; SOL = $70 -> $0.0035 / token
        p = H.amm_price(2_000_000 * 10 ** 6, 6, 100 * 10 ** 9, 9, H.WSOL, 70.0)
        self.assertAlmostEqual(p, 100 / 2_000_000 * 70.0, places=12)

    def test_amm_needs_sol_reference(self):
        self.assertIsNone(H.amm_price(10 ** 12, 6, 10 ** 11, 9, H.WSOL, None))

    def test_amm_stable_quote_needs_no_sol(self):
        p = H.amm_price(500 * 10 ** 9, 9, 1000 * 10 ** 6, 6, H.USDC, None)
        self.assertAlmostEqual(p, 2.0)

    def test_amm_unknown_quote_is_none(self):
        self.assertIsNone(H.amm_price(1, 6, 1, 6, "SomeOtherMint1111111111111111111111111111111", 70.0))

    def test_token_account_amount(self):
        self.assertEqual(H.token_account_amount(token_acct(123456789)), 123456789)

    def test_mint_decimals(self):
        d = bytearray(82)
        d[44] = 6
        self.assertEqual(H.parse_mint_decimals(bytes(d)), 6)


class TestLayouts(unittest.TestCase):
    def test_recorded_real_pumpswap_pool(self):
        with open(os.path.join(HERE, "fixtures", "pumpswap_pool_3HZez.b64")) as f:
            raw = base64.b64decode(f.read())
        p = H.parse_pumpswap_pool(raw)
        self.assertEqual(p["base_mint"], MINT)
        self.assertEqual(p["quote_mint"], H.WSOL)
        self.assertEqual(len(H.b58decode(p["base_vault"])), 32)
        self.assertNotEqual(p["base_vault"], p["quote_vault"])

    def test_pumpswap_roundtrip(self):
        a, b = H.b58encode(pk(7)), H.b58encode(pk(8))
        p = H.parse_pumpswap_pool(pumpswap_bytes(MINT, H.WSOL, a, b))
        self.assertEqual((p["base_mint"], p["quote_mint"], p["base_vault"], p["quote_vault"]), (MINT, H.WSOL, a, b))

    def test_raydium_roundtrip(self):
        a, b = H.b58encode(pk(7)), H.b58encode(pk(8))
        p = H.parse_raydium_v4(raydium_bytes(9, 6, a, b, H.WSOL, H.USDC))
        self.assertEqual((p["base_decimals"], p["quote_decimals"], p["base_mint"], p["quote_mint"]), (9, 6, H.WSOL, H.USDC))
        self.assertEqual((p["base_vault"], p["quote_vault"]), (a, b))

    def test_short_accounts_rejected(self):
        for fn in (H.parse_bonding_curve, H.parse_pumpswap_pool, H.parse_raydium_v4, H.token_account_amount,
                   H.parse_mint_decimals):
            with self.assertRaises(ValueError):
                fn(b"\0" * 10)

    def test_base58_roundtrip_and_known_address(self):
        self.assertEqual(H.b58encode(H.b58decode(MINT)), MINT)
        self.assertEqual(H.b58encode(b"\0" * 32), VB)
        self.assertEqual(len(H.b58decode(H.PUMP_PROGRAM)), 32)

    def test_bonding_curve_pda_matches_mainnet(self):
        """Recorded from mainnet: this mint's pump.fun bonding curve account (owner 6EF8rrec...)."""
        self.assertEqual(H.bonding_curve_address(MINT), "DjwZFY97YZGVw4Ehtb7exigHekoFBAuNkgTDEwuv3GuH")


class TestBook(unittest.TestCase):
    def setUp(self):
        self.sv, self.qv = H.b58encode(pk(7)), H.b58encode(pk(8))
        pool = pumpswap_bytes(MINT, H.WSOL, self.sv, self.qv)
        self.tr = H.make_track(MINT, H.PUMPSWAP_PROGRAM, POOL, pool, mint_decimals=6)
        self.book = H.PriceBook()
        self.book.add(self.tr)
        self.book.set_sol(70.0, "raydium", 0)

    def test_amm_price_waits_for_both_vaults_of_the_same_slot(self):
        self.assertIsNone(self.book.on_account(self.sv, 100, token_acct(2_000_000 * 10 ** 6), 1.0))
        row = self.book.on_account(self.qv, 100, token_acct(100 * 10 ** 9), 1.0)
        self.assertEqual(row[0], MINT)
        self.assertAlmostEqual(row[1], 0.0035, places=10)
        self.assertEqual(row[2], "helius:pumpswap|sol=raydium")
        self.assertEqual(row[3], 100)

    def test_mid_slot_inconsistency_is_not_priced(self):
        self.book.on_account(self.sv, 100, token_acct(2_000_000 * 10 ** 6), 1.0)
        self.book.on_account(self.qv, 100, token_acct(100 * 10 ** 9), 1.0)
        # a swap lands in slot 101: only the token vault update has arrived so far
        self.assertIsNone(self.book.on_account(self.sv, 101, token_acct(1_900_000 * 10 ** 6), 2.0))
        row = self.book.on_account(self.qv, 101, token_acct(105 * 10 ** 9), 2.0)
        self.assertAlmostEqual(row[1], 105 / 1_900_000 * 70.0, places=10)

    def test_orphan_vault_update_is_flushed_after_timeout(self):
        self.book.on_account(self.sv, 100, token_acct(2_000_000 * 10 ** 6), 1.0)
        self.book.on_account(self.qv, 100, token_acct(100 * 10 ** 9), 1.0)
        self.assertIsNone(self.book.on_account(self.sv, 101, token_acct(1_900_000 * 10 ** 6), 5.0))
        self.assertEqual(self.book.flush_pending(5.1), [])
        rows = self.book.flush_pending(5.0 + H.PENDING_FLUSH_S + 0.01)
        self.assertEqual(len(rows), 1)

    def test_out_of_order_notification_ignored(self):
        self.book.on_account(self.sv, 100, token_acct(2_000_000 * 10 ** 6), 1.0)
        self.book.on_account(self.qv, 100, token_acct(100 * 10 ** 9), 1.0)
        self.assertIsNone(self.book.on_account(self.sv, 99, token_acct(5), 9.0))

    def test_no_sol_reference_no_price(self):
        self.book.sol_usd = None
        self.book.on_account(self.sv, 100, token_acct(2_000_000 * 10 ** 6), 1.0)
        self.assertIsNone(self.book.on_account(self.qv, 100, token_acct(100 * 10 ** 9), 1.0))

    def test_sol_source_is_recorded(self):
        self.book.set_sol(71.0, "dexscreener", 1)
        self.book.on_account(self.sv, 100, token_acct(2_000_000 * 10 ** 6), 1.0)
        row = self.book.on_account(self.qv, 100, token_acct(100 * 10 ** 9), 1.0)
        self.assertTrue(row[2].endswith("|sol=dexscreener"))

    def test_write_throttle_and_keepalive(self):
        self.book.on_account(self.sv, 100, token_acct(2_000_000 * 10 ** 6), 10.0)
        self.assertIsNotNone(self.book.on_account(self.qv, 100, token_acct(100 * 10 ** 9), 10.0))
        self.book.on_account(self.sv, 101, token_acct(1_900_000 * 10 ** 6), 10.1)
        self.assertIsNone(self.book.on_account(self.qv, 101, token_acct(105 * 10 ** 9), 10.1))  # < 0.5s: coalesced
        self.assertEqual(self.book.keepalives(12.0, alive=True), [])  # < 5s since the last row
        ka = self.book.keepalives(15.5, alive=True)
        self.assertEqual(len(ka), 1)
        self.assertTrue(ka[0][2].endswith("|keepalive"))
        self.assertEqual(ka[0][3], 101)  # carries the slot of the last real update (newest, coalesced one)
        self.assertEqual(self.book.keepalives(21.0, alive=False), [])  # dead socket: never claim freshness
        self.assertEqual(self.book.keepalives(21.0, alive=True)[0][2].count("keepalive"), 1)

    def test_amm_liquidity_is_twice_the_quote_side_in_usd(self):
        self.book.on_account(self.sv, 100, token_acct(2_000_000 * 10 ** 6), 1.0)
        row = self.book.on_account(self.qv, 100, token_acct(100 * 10 ** 9), 1.0)
        self.assertAlmostEqual(row[4], 2 * 100 * 70.0)   # 100 SOL * $70 on each side
        ka = self.book.keepalives(10.0, True)[0]
        self.assertAlmostEqual(ka[4], 2 * 100 * 70.0)    # keepalive carries the same liquidity

    def test_bonding_curve_liquidity_is_real_sol_in_usd(self):
        bcs = H.b58encode(pk(9))
        tr = H.make_track("MintXpump", H.PUMP_PROGRAM, bcs, bc_bytes(1, 1))
        book = H.PriceBook()
        book.add(tr)
        book.set_sol(70.0, "raydium", 0)
        row = book.on_account(bcs, 5, bc_bytes(1_000_000_000_000_000, 30_000_000_000, r_sol=10_000_000_000), 1.0)
        self.assertAlmostEqual(row[4], 10 * 70.0)

    def test_bonding_curve_track_and_complete_stops_keepalive(self):
        bcs = H.b58encode(pk(9))
        tr = H.make_track("MintXpump", H.PUMP_PROGRAM, bcs, bc_bytes(1_073_000_191_000_000, 30_000_000_000))
        book = H.PriceBook()
        book.add(tr)
        book.set_sol(70.0, "raydium", 0)
        row = book.on_account(bcs, 50, bc_bytes(1_073_000_191_000_000, 30_000_000_000), 1.0)
        self.assertAlmostEqual(row[1], 30 / 1_073_000_191 * 70.0, places=12)
        self.assertEqual(row[2], "helius:pumpfun_bc|sol=raydium")
        self.assertEqual(len(book.keepalives(10.0, True)), 1)
        self.assertIsNone(book.on_account(bcs, 51, bc_bytes(1, 1, complete=True), 11.0))  # migrated
        self.assertEqual(book.keepalives(30.0, True), [])  # frozen curve must not look fresh

    def test_raydium_orientation_token_on_quote_side(self):
        a, b = H.b58encode(pk(7)), H.b58encode(pk(8))
        # pool: base = WSOL (9 dec), quote = our token (6 dec) -> we are the quote side; quote of OUR price is WSOL
        tr = H.make_track(MINT, H.RAYDIUM_V4_PROGRAM, "P", raydium_bytes(9, 6, a, b, H.WSOL, MINT))
        self.assertEqual((tr.token_vault, tr.quote_vault, tr.quote_mint), (b, a, H.WSOL))
        self.assertEqual((tr.token_decimals, tr.quote_decimals), (6, 9))

    def test_unsupported_programs_and_wrong_pool(self):
        with self.assertRaises(ValueError):
            H.make_track(MINT, "SomeDexProgram111111111111111111111111111111", "P", b"\0" * 400)
        a, b = H.b58encode(pk(7)), H.b58encode(pk(8))
        with self.assertRaises(ValueError):
            H.make_track("OtherMint", H.PUMPSWAP_PROGRAM, "P", pumpswap_bytes(MINT, H.WSOL, a, b), 6)
        with self.assertRaises(ValueError):  # our mint is the quote side of a PumpSwap pool
            H.make_track(MINT, H.PUMPSWAP_PROGRAM, "P", pumpswap_bytes("OtherMint", MINT, a, b), 6)


class TestSecretsAndBackoff(unittest.TestCase):
    def test_redact_hides_key_and_query(self):
        H.register_secret("abcd1234-secret-key-0000")
        t = H.redact("HTTPSConnectionPool: url: <REDACTED> failed; key abcd1234-secret-key-0000")
        self.assertNotIn("abcd1234", t)
        self.assertIn("api-key=<redacted>", t)
        self.assertNotIn("abcd1234", H.redact("wss:<REDACTED>"))

    def test_log_filter_redacts(self):
        H.register_secret("abcd1234-secret-key-0000")
        buf = io.StringIO()
        lg = logging.getLogger("helius_test_logger")
        h = logging.StreamHandler(buf)
        h.addFilter(H.RedactFilter())
        lg.addHandler(h)
        lg.warning("boom %s", "wss:<REDACTED>")
        self.assertNotIn("abcd1234", buf.getvalue())

    def test_backoff_grows_caps_and_jitters(self):
        mid = [H.backoff_delay(a, rnd=lambda: 0.5) for a in range(8)]
        self.assertEqual(mid, [1, 2, 4, 8, 16, 30, 30, 30])
        self.assertAlmostEqual(H.backoff_delay(0, rnd=lambda: 0.0), 0.75)
        self.assertAlmostEqual(H.backoff_delay(0, rnd=lambda: 1.0), 1.25)
        self.assertAlmostEqual(H.backoff_delay(9, rnd=lambda: 1.0), 37.5)

    def test_no_key_exits_cleanly_with_message(self):
        env = {k: v for k, v in os.environ.items() if k != "HELIUS_API_KEY"}
        env["FOMO_DESK_DB"] = os.path.join(TMP, "nokey.db")
        r = subprocess.run([sys.executable, os.path.join(HERE, "helius_feed.py"), "run"], env=env, capture_output=True,
                           text=True, timeout=20)
        self.assertEqual(r.returncode, 0)
        self.assertIn("HELIUS_API_KEY is not set", r.stdout)
        self.assertFalse(os.path.exists(env["FOMO_DESK_DB"]))  # nothing created without a key

    def test_source_has_no_hardcoded_key(self):
        with open(os.path.join(HERE, "helius_feed.py")) as f:
            src = f.read()
        self.assertNotRegex(src, r"api-key=[0-9a-f]{8}-")


class TestDbAdditive(unittest.TestCase):
    def test_creates_only_helius_table_and_leaves_others_untouched(self):
        path = os.path.join(TMP, "additive.db")
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE prices(mint TEXT, price_usd REAL)")
        c.execute("INSERT INTO prices VALUES('m', 1.5)")
        c.execute("CREATE TABLE positions(id INTEGER PRIMARY KEY, mint TEXT, pool TEXT, symbol TEXT, status TEXT, qty REAL)")
        c.execute("INSERT INTO positions VALUES(1,'m','p','S','open',5)")
        c.execute("INSERT INTO positions VALUES(2,'n','q','T','closed',0)")
        c.commit()
        c.close()
        b = sqlite3.connect(path)
        before = b.execute("SELECT name FROM sqlite_master ORDER BY name").fetchall()
        b.close()
        conn = H.connect_db(path)
        H.ensure_table(conn, path, backup=False)
        H.ensure_table(conn, path, backup=False)  # idempotent
        after = [r[0] for r in conn.execute("SELECT name FROM sqlite_master ORDER BY name")]
        self.assertEqual(sorted(set(after) - {r[0] for r in before}), ["helius_prices", "idx_helius_prices_mint_ts"])
        self.assertEqual(conn.execute("SELECT price_usd FROM prices").fetchall()[0][0], 1.5)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(helius_prices)")]
        self.assertEqual(cols, ["mint", "price_usd", "source", "slot", "ts", "liq_usd", "tracked_reason"])
        self.assertEqual([p["mint"] for p in H.open_positions(conn)], ["m"])
        feed = H.Feed.__new__(H.Feed)
        feed.rows_written, feed.last_row_ts = 0, None
        feed.write_rows([("m", 0.1, "helius:test", 7, 1234.5, "position")], conn)
        r = conn.execute("SELECT mint, price_usd, source, slot, ts FROM helius_prices").fetchone()
        self.assertEqual((r["mint"], r["slot"]), ("m", 7))
        self.assertAlmostEqual(conn.execute("SELECT liq_usd FROM helius_prices").fetchone()[0], 1234.5)
        self.assertEqual(conn.execute("SELECT tracked_reason FROM helius_prices").fetchone()[0], "position")
        self.assertRegex(r["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0], 1)  # db.prices untouched


if __name__ == "__main__":
    unittest.main()
