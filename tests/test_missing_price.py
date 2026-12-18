import sys
import tempfile
from pathlib import Path
from time import time
from unittest import TestCase, mock

import dotenv

dotenv.load_dotenv = lambda *args, **kwargs: False

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot


def make_pair(token_address="mint-a", pair_address="pair-a", price_usd=1.0):
    return bot.MarketPair(
        token_address=token_address,
        symbol="TEST",
        name="Test Token",
        pair_address=pair_address,
        price_usd=price_usd,
        liquidity_usd=50000,
        volume_m5=2500,
        volume_h1=10000,
        buys_h1=80,
        sells_h1=40,
        price_change_h1=10,
        created_at=time() - 3600,
        url="",
    )


class FakeClient:
    def __init__(self, results=None):
        self.results = results or {}
        self.calls = []

    def token_pair(self, address):
        self.calls.append(address)
        if address == bot.DEX_HEALTHCHECK_TOKEN:
            value = self.results.get(
                address,
                bot.TokenPairResult(
                    bot.ProviderStatus.FOUND,
                    make_pair(
                        token_address=address,
                        pair_address="health-pair",
                        price_usd=1.0,
                    ),
                ),
            )
        else:
            value = self.results.get(
                address,
                bot.TokenPairResult(bot.ProviderStatus.NOT_FOUND),
            )
        if isinstance(value, Exception):
            raise value
        return value


class MissingPriceTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = bot.Store(Path(self._tmp.name) / "missing_price.sqlite3")
        self.addCleanup(self.store.conn.close)
        self.store.set_state("cash", 1000.0)
        self.store.set_state("initial_cash", 1000.0)
        self.client = FakeClient()
        self.bot = bot.PaperBot(self.store, self.client)
        self._patchers = [
            mock.patch.object(bot, "PAPER_FEE_PCT", 0.25),
            mock.patch.object(bot, "MISSING_PRICE_CLOSE_CYCLES", 3),
            mock.patch.object(bot, "RUG_EXIT_PRICE_FACTOR", 0.10),
        ]
        for patcher in self._patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def open_position(self, token_address="mint-a", price_usd=1.0):
        pair = make_pair(
            token_address=token_address,
            pair_address=f"pair-{token_address}",
            price_usd=price_usd,
        )
        self.assertEqual(self.store.open_trade(pair, 100.0, 0.0), "opened")
        return self.store.conn.execute(
            "SELECT * FROM trades WHERE token_address=?", (token_address,)
        ).fetchone()

    def trade(self, trade_id):
        return self.store.conn.execute(
            "SELECT * FROM trades WHERE id=?", (trade_id,)
        ).fetchone()

    def last_cycle(self):
        return self.store.conn.execute(
            "SELECT * FROM cycles ORDER BY id DESC LIMIT 1"
        ).fetchone()

    def run_cycle(self, results):
        self.client.results = results
        self.bot.update_positions()

    def test_valid_price_updates_fields_and_resets_counter(self):
        row = self.open_position()
        not_found = bot.TokenPairResult(bot.ProviderStatus.NOT_FOUND)
        self.run_cycle({"mint-a": not_found})
        self.run_cycle({"mint-a": not_found})
        self.assertEqual(self.trade(row["id"])["missing_price_cycles"], 2)

        recovered = make_pair(
            token_address="mint-a",
            pair_address="pair-recovered",
            price_usd=1.05,
        )
        self.run_cycle({
            "mint-a": bot.TokenPairResult(bot.ProviderStatus.FOUND, recovered),
        })
        updated = self.trade(row["id"])
        self.assertEqual(updated["status"], "OPEN")
        self.assertEqual(updated["missing_price_cycles"], 0)
        self.assertIsNone(updated["missing_price_first_at"])
        self.assertAlmostEqual(updated["last_price"], 1.05)
        self.assertIsNotNone(updated["last_price_at"])
        self.assertEqual(updated["pair_address"], "pair-recovered")
        self.assertEqual(updated["price_status"], "OK")

    def test_first_and_second_absence_keep_position_open(self):
        row = self.open_position()
        not_found = bot.TokenPairResult(bot.ProviderStatus.NOT_FOUND)

        self.run_cycle({"mint-a": not_found})
        first = self.trade(row["id"])
        self.assertEqual(first["missing_price_cycles"], 1)
        self.assertEqual(first["status"], "OPEN")
        self.assertEqual(first["price_status"], "MISSING")

        self.run_cycle({"mint-a": not_found})
        second = self.trade(row["id"])
        self.assertEqual(second["missing_price_cycles"], 2)
        self.assertEqual(second["status"], "OPEN")
        self.assertEqual(self.last_cycle()["status"], "OK")
        self.assertEqual(self.last_cycle()["missing_prices"], 1)

    def test_third_absence_closes_at_ten_percent_with_zero_slippage(self):
        row = self.open_position(price_usd=2.0)
        cash_after_open = self.store.cash
        not_found = bot.TokenPairResult(bot.ProviderStatus.NOT_FOUND)

        for expected_cycles in (1, 2):
            self.run_cycle({"mint-a": not_found})
            current = self.trade(row["id"])
            self.assertEqual(current["missing_price_cycles"], expected_cycles)
            self.assertEqual(current["status"], "OPEN")

        self.run_cycle({"mint-a": not_found})
        closed = self.trade(row["id"])
        self.assertEqual(closed["status"], "CLOSED")
        self.assertEqual(closed["exit_reason"], "Posible rug")
        self.assertAlmostEqual(closed["exit_price"], 0.2)
        self.assertAlmostEqual(closed["slippage_pct"], 0.0)

        proceeds = closed["quantity"] * 0.2
        exit_fee = proceeds * 0.0025
        expected_cash = cash_after_open + proceeds - exit_fee
        expected_pnl = proceeds - exit_fee - closed["notional"] - closed["entry_fee"]
        expected_pnl_pct = expected_pnl / (closed["notional"] + closed["entry_fee"]) * 100

        self.assertAlmostEqual(closed["pnl_usd"], expected_pnl)
        self.assertAlmostEqual(closed["pnl_pct"], expected_pnl_pct)
        self.assertAlmostEqual(self.store.cash, expected_cash)
        self.assertEqual(len(self.store.open_positions()), 0)

        cash_after_close = self.store.cash
        self.run_cycle({"mint-a": not_found})
        self.assertAlmostEqual(self.store.cash, cash_after_close)
        self.assertEqual(self.trade(row["id"])["status"], "CLOSED")

    def test_connection_exception_does_not_increment_counter(self):
        row = self.open_position()
        self.run_cycle({"mint-a": bot.requests.ConnectionError("offline")})
        updated = self.trade(row["id"])
        self.assertEqual(updated["missing_price_cycles"], 0)
        self.assertEqual(updated["status"], "OPEN")
        self.assertEqual(updated["price_status"], "PROVIDER_ERROR")
        cycle = self.last_cycle()
        self.assertEqual(cycle["status"], "DEGRADED")
        self.assertEqual(cycle["provider_errors"], 1)
        self.assertEqual(cycle["missing_prices"], 0)

    def test_http_429_and_500_do_not_increment_counter(self):
        row = self.open_position()
        for status_code in (429, 500):
            with self.subTest(status_code=status_code):
                self.run_cycle({
                    "mint-a": bot.TokenPairResult(
                        bot.ProviderStatus.PROVIDER_ERROR,
                        detail=f"HTTP {status_code}",
                    ),
                })
                updated = self.trade(row["id"])
                self.assertEqual(updated["missing_price_cycles"], 0)
                self.assertEqual(updated["status"], "OPEN")
                self.assertEqual(updated["price_status"], "PROVIDER_ERROR")

    def test_malformed_response_does_not_increment_counter(self):
        row = self.open_position()
        self.run_cycle({
            "mint-a": bot.TokenPairResult(
                bot.ProviderStatus.MALFORMED,
                detail="JSON inválido",
            ),
        })
        updated = self.trade(row["id"])
        self.assertEqual(updated["missing_price_cycles"], 0)
        self.assertEqual(updated["status"], "OPEN")
        self.assertEqual(updated["price_status"], "MALFORMED")
        cycle = self.last_cycle()
        self.assertEqual(cycle["status"], "DEGRADED")
        self.assertEqual(cycle["provider_errors"], 1)
        self.assertEqual(cycle["missing_prices"], 0)

    def test_healthcheck_failure_degrades_cycle_without_counters(self):
        first = self.open_position("mint-a")
        second = self.open_position("mint-b")
        not_found = bot.TokenPairResult(bot.ProviderStatus.NOT_FOUND)
        self.run_cycle({
            bot.DEX_HEALTHCHECK_TOKEN: not_found,
            "mint-a": not_found,
            "mint-b": not_found,
        })

        for row in (first, second):
            current = self.trade(row["id"])
            self.assertEqual(current["status"], "OPEN")
            self.assertEqual(current["missing_price_cycles"], 0)
            self.assertEqual(current["price_status"], "DEGRADED")

        cycle = self.last_cycle()
        self.assertEqual(cycle["status"], "DEGRADED")
        self.assertEqual(cycle["empty_responses"], 3)
        self.assertEqual(cycle["missing_prices"], 0)
        self.assertEqual(len(self.store.open_positions()), 2)

    def test_two_missing_positions_do_not_degrade_with_healthy_check(self):
        first = self.open_position("mint-a")
        second = self.open_position("mint-b")
        not_found = bot.TokenPairResult(bot.ProviderStatus.NOT_FOUND)
        self.run_cycle({"mint-a": not_found, "mint-b": not_found})

        for row in (first, second):
            current = self.trade(row["id"])
            self.assertEqual(current["status"], "OPEN")
            self.assertEqual(current["missing_price_cycles"], 1)
            self.assertEqual(current["price_status"], "MISSING")
        cycle = self.last_cycle()
        self.assertEqual(cycle["status"], "OK")
        self.assertEqual(cycle["missing_prices"], 2)

    def test_healthcheck_token_is_always_consulted(self):
        self.open_position("mint-a")
        not_found = bot.TokenPairResult(bot.ProviderStatus.NOT_FOUND)
        self.run_cycle({"mint-a": not_found})
        self.assertIn(bot.DEX_HEALTHCHECK_TOKEN, self.client.calls)

    def test_provider_error_blocks_other_missing_counters(self):
        first = self.open_position("mint-a")
        second = self.open_position("mint-b")
        self.run_cycle({
            "mint-a": bot.TokenPairResult(
                bot.ProviderStatus.PROVIDER_ERROR, detail="HTTP 500"
            ),
            "mint-b": bot.TokenPairResult(bot.ProviderStatus.NOT_FOUND),
        })
        first_after = self.trade(first["id"])
        second_after = self.trade(second["id"])
        self.assertEqual(first_after["missing_price_cycles"], 0)
        self.assertEqual(second_after["missing_price_cycles"], 0)
        self.assertEqual(second_after["price_status"], "DEGRADED")
        cycle = self.last_cycle()
        self.assertEqual(cycle["status"], "DEGRADED")
        self.assertEqual(cycle["provider_errors"], 1)
        self.assertEqual(cycle["missing_prices"], 0)

    def test_rug_close_preserves_last_valid_price(self):
        row = self.open_position(price_usd=2.0)
        not_found = bot.TokenPairResult(bot.ProviderStatus.NOT_FOUND)
        self.run_cycle({"mint-a": not_found})
        self.run_cycle({"mint-a": not_found})

        recovered = make_pair(
            token_address="mint-a",
            pair_address="pair-a",
            price_usd=2.05,
        )
        self.run_cycle({
            "mint-a": bot.TokenPairResult(bot.ProviderStatus.FOUND, recovered),
        })
        self.assertAlmostEqual(self.trade(row["id"])["last_price"], 2.05)

        for _ in range(3):
            self.run_cycle({"mint-a": not_found})
        closed = self.trade(row["id"])
        self.assertEqual(closed["status"], "CLOSED")
        self.assertEqual(closed["exit_reason"], "Posible rug")
        self.assertAlmostEqual(closed["exit_price"], 0.205)
        self.assertAlmostEqual(closed["last_price"], 2.05)

    def test_found_with_invalid_price_is_rejected(self):
        row = self.open_position()
        invalid_result = bot.TokenPairResult(
            bot.ProviderStatus.FOUND,
            make_pair(price_usd=float("nan")),
        )
        self.run_cycle({"mint-a": invalid_result})
        updated = self.trade(row["id"])
        self.assertEqual(updated["missing_price_cycles"], 1)
        self.assertEqual(updated["price_status"], "MISSING")
        self.assertAlmostEqual(updated["last_price"], 1.0)

    def test_cycle_is_finalized_when_open_positions_raises(self):
        with mock.patch.object(
            self.store, "open_positions", side_effect=RuntimeError("boom")
        ):
            self.bot.update_positions()
        cycle = self.last_cycle()
        self.assertEqual(cycle["status"], "INVALID")
        self.assertIsNotNone(cycle["finished_at"])
        self.assertNotEqual(cycle["status"], "RUNNING")

    def test_cycle_is_finalized_invalid_when_trade_update_raises(self):
        row = self.open_position()
        pair = make_pair(token_address="mint-a", pair_address="pair-a", price_usd=1.1)
        with mock.patch.object(
            self.store, "update_open_trade", side_effect=RuntimeError("boom")
        ):
            self.run_cycle({
                "mint-a": bot.TokenPairResult(bot.ProviderStatus.FOUND, pair),
            })
        cycle = self.last_cycle()
        self.assertEqual(cycle["status"], "INVALID")
        self.assertIsNotNone(cycle["finished_at"])
        self.assertEqual(self.trade(row["id"])["status"], "OPEN")

    def test_cycle_after_degraded_can_evaluate_normally(self):
        first = self.open_position("mint-a")
        second = self.open_position("mint-b")
        not_found = bot.TokenPairResult(bot.ProviderStatus.NOT_FOUND)
        self.run_cycle({
            bot.DEX_HEALTHCHECK_TOKEN: not_found,
            "mint-a": not_found,
            "mint-b": not_found,
        })
        self.assertEqual(self.last_cycle()["status"], "DEGRADED")

        recovered = make_pair(
            token_address="mint-a",
            pair_address="pair-a-recovered",
            price_usd=1.05,
        )
        self.run_cycle({
            "mint-a": bot.TokenPairResult(bot.ProviderStatus.FOUND, recovered),
            "mint-b": not_found,
        })

        first_after = self.trade(first["id"])
        second_after = self.trade(second["id"])
        self.assertEqual(first_after["status"], "OPEN")
        self.assertEqual(first_after["missing_price_cycles"], 0)
        self.assertAlmostEqual(first_after["last_price"], 1.05)
        self.assertEqual(second_after["status"], "OPEN")
        self.assertEqual(second_after["missing_price_cycles"], 1)
        self.assertEqual(self.last_cycle()["status"], "OK")
        self.assertEqual(self.last_cycle()["missing_prices"], 1)
