import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest import TestCase, mock

import dotenv

dotenv.load_dotenv = lambda *args, **kwargs: False

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot


LEGACY_SCHEMA = """
CREATE TABLE bot_state (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE opportunities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seen_at TEXT NOT NULL, token_address TEXT NOT NULL,
    symbol TEXT NOT NULL, decision TEXT NOT NULL,
    reason TEXT NOT NULL, score REAL NOT NULL,
    metrics_json TEXT NOT NULL
);
CREATE TABLE trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_address TEXT NOT NULL, symbol TEXT NOT NULL,
    opened_at TEXT NOT NULL, closed_at TEXT,
    entry_price REAL NOT NULL, exit_price REAL,
    quantity REAL NOT NULL, notional REAL NOT NULL,
    entry_fee REAL NOT NULL, exit_fee REAL DEFAULT 0,
    pnl_usd REAL, pnl_pct REAL, last_price REAL NOT NULL,
    status TEXT NOT NULL, exit_reason TEXT,
    slippage_pct REAL NOT NULL
);
CREATE TABLE snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at TEXT NOT NULL, cash REAL NOT NULL,
    equity REAL NOT NULL, open_positions INTEGER NOT NULL
);
CREATE INDEX idx_trades_status ON trades(status);
CREATE INDEX idx_opp_seen ON opportunities(seen_at);
"""


def make_legacy_db(path: Path) -> None:
    con = sqlite3.connect(path)
    try:
        con.executescript(LEGACY_SCHEMA)
        con.execute(
            "INSERT INTO bot_state(key,value) VALUES(?,?)",
            ("cash", "250.5"),
        )
        con.execute(
            "INSERT INTO bot_state(key,value) VALUES(?,?)",
            ("initial_cash", "200.0"),
        )
        con.execute(
            "INSERT INTO opportunities(seen_at,token_address,symbol,decision,reason,score,metrics_json) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                "2026-01-01T00:00:00+00:00",
                "mint-opp",
                "OPP",
                "PAPER_BUY",
                "Señal histórica",
                77.5,
                '{"symbol":"OPP"}',
            ),
        )
        con.execute(
            "INSERT INTO trades(token_address,symbol,opened_at,entry_price,quantity,notional,"
            "entry_fee,last_price,status,slippage_pct) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                "mint-open",
                "OPEN",
                "2026-01-01T00:00:00+00:00",
                1.0,
                10.0,
                10.0,
                0.025,
                1.1,
                "OPEN",
                0.3,
            ),
        )
        con.execute(
            "INSERT INTO trades(token_address,symbol,opened_at,closed_at,entry_price,exit_price,"
            "quantity,notional,entry_fee,exit_fee,pnl_usd,pnl_pct,last_price,status,exit_reason,"
            "slippage_pct) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "mint-closed",
                "CLOSED",
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T01:00:00+00:00",
                2.0,
                2.2,
                5.0,
                10.0,
                0.025,
                0.0275,
                0.9475,
                9.45,
                2.2,
                "CLOSED",
                "Objetivo de ganancia",
                0.3,
            ),
        )
        con.execute(
            "INSERT INTO snapshots(captured_at,cash,equity,open_positions) VALUES(?,?,?,?)",
            ("2026-01-01T00:30:00+00:00", 240.0, 260.0, 1),
        )
        con.commit()
    finally:
        con.close()


class MigrationTests(TestCase):
    def test_fresh_database_initializes_at_v1(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fresh.sqlite3"
            store = bot.Store(path)
            try:
                version = store.conn.execute("PRAGMA user_version").fetchone()[0]
                self.assertEqual(version, bot.SCHEMA_VERSION)
                self.assertEqual(version, 1)

                tables = {
                    row[0]
                    for row in store.conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                self.assertTrue(
                    {"bot_state", "opportunities", "trades", "snapshots",
                     "detected_tokens", "cycles"}.issubset(tables)
                )

                trade_columns = {
                    row[1] for row in store.conn.execute("PRAGMA table_info(trades)").fetchall()
                }
                self.assertTrue(
                    {
                        "pair_address",
                        "last_price_at",
                        "missing_price_cycles",
                        "missing_price_first_at",
                        "price_status",
                    }.issubset(trade_columns)
                )

                detected_columns = {
                    row[1]
                    for row in store.conn.execute("PRAGMA table_info(detected_tokens)").fetchall()
                }
                self.assertTrue(
                    {
                        "token_address",
                        "symbol",
                        "pair_address",
                        "first_detected_at",
                        "last_detected_at",
                        "expires_at",
                        "decision",
                        "reason",
                        "risk_json",
                    }.issubset(detected_columns)
                )

                cycle_columns = {
                    row[1] for row in store.conn.execute("PRAGMA table_info(cycles)").fetchall()
                }
                self.assertTrue(
                    {
                        "started_at",
                        "finished_at",
                        "status",
                        "profiles_count",
                        "unique_tokens",
                        "cache_hits",
                        "candidates_evaluated",
                        "provider_errors",
                        "empty_responses",
                        "missing_prices",
                        "rpc_errors",
                        "notes",
                    }.issubset(cycle_columns)
                )
            finally:
                store.conn.close()

    def test_legacy_v0_database_is_migrated_preserving_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.sqlite3"
            make_legacy_db(path)

            store = bot.Store(path)
            try:
                self.assertEqual(
                    store.conn.execute("PRAGMA user_version").fetchone()[0], 1
                )
                self.assertEqual(store.get_state("cash"), "250.5")
                self.assertEqual(store.get_state("initial_cash"), "200.0")

                opportunity = store.conn.execute("SELECT * FROM opportunities").fetchone()
                self.assertEqual(opportunity["symbol"], "OPP")
                self.assertEqual(opportunity["decision"], "PAPER_BUY")
                self.assertEqual(opportunity["metrics_json"], '{"symbol":"OPP"}')

                trades = store.conn.execute("SELECT * FROM trades ORDER BY id").fetchall()
                self.assertEqual(len(trades), 2)

                open_trade = trades[0]
                self.assertEqual(open_trade["token_address"], "mint-open")
                self.assertEqual(open_trade["status"], "OPEN")
                self.assertEqual(open_trade["entry_price"], 1.0)
                self.assertEqual(open_trade["last_price"], 1.1)
                self.assertIsNone(open_trade["pair_address"])
                self.assertIsNone(open_trade["last_price_at"])
                self.assertEqual(open_trade["missing_price_cycles"], 0)
                self.assertIsNone(open_trade["missing_price_first_at"])
                self.assertEqual(open_trade["price_status"], "OK")

                closed_trade = trades[1]
                self.assertEqual(closed_trade["token_address"], "mint-closed")
                self.assertEqual(closed_trade["status"], "CLOSED")
                self.assertAlmostEqual(closed_trade["pnl_usd"], 0.9475)
                self.assertAlmostEqual(closed_trade["pnl_pct"], 9.45)
                self.assertEqual(closed_trade["exit_reason"], "Objetivo de ganancia")
                self.assertEqual(closed_trade["missing_price_cycles"], 0)
                self.assertEqual(closed_trade["price_status"], "OK")

                snapshots = store.conn.execute("SELECT * FROM snapshots").fetchall()
                self.assertEqual(len(snapshots), 1)
                self.assertEqual(snapshots[0]["equity"], 260.0)

                open_rows = store.open_positions()
                self.assertEqual([row["token_address"] for row in open_rows], ["mint-open"])
                self.assertEqual(
                    store.conn.execute("SELECT COUNT(*) FROM detected_tokens").fetchone()[0], 0
                )
                self.assertEqual(
                    store.conn.execute("SELECT COUNT(*) FROM cycles").fetchone()[0], 0
                )
            finally:
                store.conn.close()

            reopened = bot.Store(path)
            try:
                self.assertEqual(
                    reopened.conn.execute("PRAGMA user_version").fetchone()[0], 1
                )
                self.assertEqual(
                    reopened.conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0], 2
                )
                self.assertEqual(reopened.get_state("cash"), "250.5")
            finally:
                reopened.conn.close()

    def test_existing_columns_are_checked_before_alter(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "partial.sqlite3"
            make_legacy_db(path)
            con = sqlite3.connect(path)
            try:
                con.execute(
                    "ALTER TABLE trades ADD COLUMN price_status TEXT NOT NULL DEFAULT 'MANUAL'"
                )
                con.commit()
            finally:
                con.close()

            store = bot.Store(path)
            try:
                self.assertEqual(
                    store.conn.execute("PRAGMA user_version").fetchone()[0], 1
                )
                trades = store.conn.execute("SELECT price_status FROM trades").fetchall()
                self.assertEqual([row["price_status"] for row in trades], ["MANUAL", "MANUAL"])
                columns = {
                    row[1] for row in store.conn.execute("PRAGMA table_info(trades)").fetchall()
                }
                self.assertTrue(
                    {
                        "pair_address",
                        "last_price_at",
                        "missing_price_cycles",
                        "missing_price_first_at",
                        "price_status",
                    }.issubset(columns)
                )
            finally:
                store.conn.close()

    def test_failed_migration_rolls_back_and_keeps_v0(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rollback.sqlite3"
            make_legacy_db(path)

            def broken_migration(store_self):
                store_self.conn.execute(
                    "ALTER TABLE trades ADD COLUMN __rollback_probe TEXT"
                )
                raise RuntimeError("fallo forzado de migración")

            with mock.patch.object(bot.Store, "_migrate_to_v1", broken_migration):
                with self.assertRaises(RuntimeError):
                    bot.Store(path)

            con = sqlite3.connect(path)
            try:
                version = con.execute("PRAGMA user_version").fetchone()[0]
                columns = {
                    row[1] for row in con.execute("PRAGMA table_info(trades)").fetchall()
                }
                trade_count = con.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
                state = dict(con.execute("SELECT key, value FROM bot_state").fetchall())
            finally:
                con.close()

            self.assertEqual(version, 0)
            self.assertNotIn("__rollback_probe", columns)
            self.assertEqual(trade_count, 2)
            self.assertEqual(state["cash"], "250.5")
