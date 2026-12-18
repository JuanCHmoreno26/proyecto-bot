import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from time import time
from unittest import TestCase, mock

import dotenv

dotenv.load_dotenv = lambda *args, **kwargs: False

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot


def make_pair(**overrides):
    data = dict(
        token_address="mint-test",
        symbol="TEST",
        name="Test Token",
        pair_address="pair-test",
        price_usd=1.0,
        liquidity_usd=50000,
        volume_m5=2500,
        volume_h1=10000,
        buys_h1=80,
        sells_h1=40,
        price_change_h1=10,
        created_at=time() - 3600,
        url="",
    )
    data.update(overrides)
    return bot.MarketPair(**data)


class StoreCharacterizationTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "store.sqlite3"
        self.store = bot.Store(self.db_path)
        self.addCleanup(self.store.conn.close)
        self.store.set_state("cash", 1000.0)
        self.store.set_state("initial_cash", 1000.0)

    def test_state_and_opportunity_characterization(self):
        pair = make_pair()
        self.assertEqual(self.store.cash, 1000.0)

        self.store.add_opportunity(pair, "FILTERED", "Liquidez baja", 0.0)
        row = self.store.conn.execute("SELECT * FROM opportunities").fetchone()
        self.assertEqual(row["token_address"], "mint-test")
        self.assertEqual(row["symbol"], "TEST")
        self.assertEqual(row["decision"], "FILTERED")
        self.assertEqual(row["reason"], "Liquidez baja")
        self.assertEqual(row["score"], 0.0)
        metrics = json.loads(row["metrics_json"])
        self.assertEqual(metrics["token_address"], "mint-test")
        self.assertEqual(metrics["price_usd"], 1.0)

    def test_open_update_close_and_snapshot_characterization(self):
        pair = make_pair()
        with mock.patch.object(bot, "PAPER_FEE_PCT", 0.25):
            result = self.store.open_trade(pair, 100.0, 0.5)
            self.assertEqual(result, "opened")

            entry_price = 1.0 * (1 + 0.5 / 100)
            entry_fee = 100.0 * 0.25 / 100
            self.assertAlmostEqual(self.store.cash, 1000.0 - 100.0 - entry_fee)

            row = self.store.open_positions()[0]
            self.assertEqual(row["status"], "OPEN")
            self.assertAlmostEqual(row["entry_price"], entry_price)
            self.assertAlmostEqual(row["quantity"], 100.0 / entry_price)
            self.assertAlmostEqual(row["entry_fee"], entry_fee)
            self.assertAlmostEqual(row["last_price"], 1.0)
            self.assertIsNone(row["pair_address"])
            self.assertIsNone(row["last_price_at"])
            self.assertEqual(row["missing_price_cycles"], 0)
            self.assertIsNone(row["missing_price_first_at"])
            self.assertEqual(row["price_status"], "OK")
            self.assertTrue(self.store.has_traded("mint-test"))

            updated_pair = make_pair(price_usd=1.2)
            self.store.update_open_trade(row, updated_pair)
            refreshed = self.store.conn.execute(
                "SELECT last_price FROM trades WHERE id=?", (row["id"],)
            ).fetchone()
            self.assertEqual(refreshed["last_price"], 1.2)

            self.store.snapshot()
            snapshot = self.store.conn.execute(
                "SELECT * FROM snapshots ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertEqual(snapshot["open_positions"], 1)
            expected_equity = (1000.0 - 100.0 - entry_fee) + (100.0 / entry_price) * 1.2
            self.assertAlmostEqual(snapshot["equity"], expected_equity)

            row = self.store.conn.execute(
                "SELECT * FROM trades WHERE id=?", (row["id"],)
            ).fetchone()
            self.store.close_trade(row, 1.2, "Objetivo de ganancia", 0.5)

            exit_price = 1.2 * (1 - 0.5 / 100)
            proceeds = (100.0 / entry_price) * exit_price
            exit_fee = proceeds * 0.25 / 100
            expected_cash = (1000.0 - 100.0 - entry_fee) + proceeds - exit_fee
            expected_pnl = proceeds - exit_fee - 100.0 - entry_fee
            expected_pnl_pct = expected_pnl / (100.0 + entry_fee) * 100

            closed = self.store.conn.execute(
                "SELECT * FROM trades WHERE id=?", (row["id"],)
            ).fetchone()
            self.assertEqual(closed["status"], "CLOSED")
            self.assertEqual(closed["exit_reason"], "Objetivo de ganancia")
            self.assertIsNotNone(closed["closed_at"])
            self.assertAlmostEqual(closed["exit_price"], exit_price)
            self.assertAlmostEqual(closed["exit_fee"], exit_fee)
            self.assertAlmostEqual(closed["pnl_usd"], expected_pnl)
            self.assertAlmostEqual(closed["pnl_pct"], expected_pnl_pct)
            self.assertAlmostEqual(self.store.cash, expected_cash)
            self.assertAlmostEqual(self.store.equity(), self.store.cash)

            self.store.close_trade(row, 1.2, "Intento duplicado", 0.5)
            self.assertAlmostEqual(self.store.cash, expected_cash)

    def test_open_trade_insufficient_cash_leaves_state_unchanged(self):
        self.store.set_state("cash", 1.0)
        result = self.store.open_trade(make_pair(), 10.0, 0.0)
        self.assertEqual(result, "Insufficient virtual cash")
        self.assertEqual(self.store.cash, 1.0)
        self.assertEqual(
            self.store.conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0], 0
        )

    def test_open_trade_rolls_back_cash_when_insert_fails(self):
        self.store.conn.execute(
            "CREATE TRIGGER fail_trade_insert BEFORE INSERT ON trades "
            "BEGIN SELECT RAISE(ABORT, 'forced insert failure'); END"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.open_trade(make_pair(), 10.0, 0.0)
        self.assertAlmostEqual(self.store.cash, 1000.0)
        self.assertEqual(
            self.store.conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0], 0
        )

    def test_close_trade_rolls_back_cash_when_update_fails(self):
        with mock.patch.object(bot, "PAPER_FEE_PCT", 0.25):
            self.assertEqual(self.store.open_trade(make_pair(), 10.0, 0.0), "opened")
            cash_after_open = self.store.cash
            row = self.store.open_positions()[0]
            self.store.conn.execute(
                "CREATE TRIGGER fail_trade_close BEFORE UPDATE ON trades "
                "WHEN NEW.status='CLOSED' "
                "BEGIN SELECT RAISE(ABORT, 'forced close failure'); END"
            )
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.close_trade(row, 1.5, "Objetivo", 0.0)
            self.assertAlmostEqual(self.store.cash, cash_after_open)
            refreshed = self.store.conn.execute(
                "SELECT status, closed_at, exit_price FROM trades WHERE id=?", (row["id"],)
            ).fetchone()
            self.assertEqual(refreshed["status"], "OPEN")
            self.assertIsNone(refreshed["closed_at"])
            self.assertIsNone(refreshed["exit_price"])

    def test_relative_db_path_resolves_against_root(self):
        resolved = bot.resolve_db_path(Path("data") / "relative.sqlite3")
        self.assertEqual(resolved, (bot.ROOT / "data" / "relative.sqlite3").resolve())

    def test_relative_env_db_path_resolves_against_root(self):
        with mock.patch.dict(os.environ, {"BOT_DB_PATH": "data/env.sqlite3"}):
            resolved = bot.resolve_db_path()
        self.assertEqual(resolved, (bot.ROOT / "data" / "env.sqlite3").resolve())

    def test_absolute_db_path_is_preserved(self):
        absolute = Path(self._tmp.name) / "absolute.sqlite3"
        self.assertEqual(bot.resolve_db_path(absolute), absolute)
        self.assertEqual(bot.resolve_db_path(str(absolute)), absolute)
