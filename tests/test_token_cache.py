import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from unittest import TestCase, mock

with mock.patch("dotenv.load_dotenv", return_value=False):
    import bot


# Base58 encodings of distinct 32-byte values; no provider calls use these.
TOKEN_A, TOKEN_B, TOKEN_C, TOKEN_D = ("1" * 31 + digit for digit in "2345")


def make_pair(address, price=1.0):
    return bot.MarketPair(
        token_address=address,
        symbol="TEST",
        name="Test Token",
        pair_address=f"pair-{address}",
        price_usd=price,
        liquidity_usd=50000,
        volume_m5=2500,
        volume_h1=10000,
        buys_h1=80,
        sells_h1=40,
        price_change_h1=10,
        created_at=None,
    )


class FakeClient:
    def __init__(self):
        self.profiles = []
        self.results = {}
        self.pair_calls = []
        self.risk_calls = []
        self.risk_result = (True, "Controles aprobados")

    def latest_profiles(self):
        return [{"tokenAddress": address} for address in self.profiles]

    def token_pair(self, address):
        result = self.results.get(address, make_pair(address))
        self.pair_calls.append(address)
        if isinstance(result, Exception):
            raise result
        return result

    def basic_token_risk(self, address):
        self.risk_calls.append(address)
        if isinstance(self.risk_result, Exception):
            raise self.risk_result
        return self.risk_result


class TokenCacheTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "cache.sqlite3"
        self.store = bot.Store(self.path)
        self.addCleanup(self.store.conn.close)
        self.store.cash = 1000
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.enterContext(mock.patch.object(bot, "utc_now", side_effect=lambda: self.now.isoformat()))
        self.enterContext(mock.patch.object(bot, "TOKEN_CACHE_TTL_MINUTES", 30))
        self.enterContext(mock.patch.object(bot, "MAX_CANDIDATES_PER_CYCLE", 2))
        self.enterContext(mock.patch.object(bot, "DEX_HEALTHCHECK_TOKEN", "1" * 31 + "6"))
        self.score = self.enterContext(
            mock.patch.object(bot, "score_pair", return_value=(False, "Liquidez baja", 0))
        )
        self.client = FakeClient()
        self.bot = bot.PaperBot(self.store, self.client)

    def opportunities(self):
        return self.store.conn.execute("SELECT * FROM opportunities ORDER BY id").fetchall()

    def cycles(self):
        return self.store.conn.execute("SELECT * FROM cycles ORDER BY id").fetchall()

    def cached(self, address):
        return self.store.conn.execute(
            "SELECT * FROM detected_tokens WHERE token_address=?", (address,)
        ).fetchone()

    def seed_cache(self, address):
        self.store.record_token_evaluation(address, make_pair(address), "FILTERED", "Liquidez baja", 0)

    def test_new_token_is_not_cached(self):
        self.assertFalse(self.store.has_recent_evaluation(TOKEN_A))

    def test_completed_evaluation_is_cached_with_expiration(self):
        self.client.profiles = [TOKEN_A]
        self.bot.scan()
        cached = self.cached(TOKEN_A)
        self.assertTrue(self.store.has_recent_evaluation(TOKEN_A))
        self.assertEqual(cached["expires_at"], (self.now + timedelta(minutes=30)).isoformat())
        self.assertEqual(cached["decision"], self.opportunities()[0]["decision"])
        self.assertEqual(cached["reason"], self.opportunities()[0]["reason"])

    def test_fresh_cache_skips_provider_and_strategy(self):
        self.seed_cache(TOKEN_A)
        self.client.profiles = [TOKEN_A]
        self.bot.scan()
        self.assertEqual(self.client.pair_calls, [bot.DEX_HEALTHCHECK_TOKEN])
        self.score.assert_not_called()
        self.assertEqual(self.cycles()[0]["cache_hits"], 1)

    def test_expired_token_is_reevaluated_at_exact_boundary(self):
        self.seed_cache(TOKEN_A)
        first = self.cached(TOKEN_A)["first_detected_at"]
        self.now += timedelta(minutes=30)
        self.assertFalse(self.store.has_recent_evaluation(TOKEN_A))
        self.client.profiles = [TOKEN_A]
        self.bot.scan()
        self.assertEqual(self.client.pair_calls, [bot.DEX_HEALTHCHECK_TOKEN, TOKEN_A])
        cached = self.cached(TOKEN_A)
        self.assertEqual(cached["first_detected_at"], first)
        self.assertEqual(cached["last_detected_at"], self.now.isoformat())
        self.assertEqual(len(self.opportunities()), 2)

    def test_cache_persists_after_reopen(self):
        self.seed_cache(TOKEN_A)
        self.store.conn.close()
        reopened = bot.Store(self.path)
        self.addCleanup(reopened.conn.close)
        self.assertTrue(reopened.has_recent_evaluation(TOKEN_A))

    def test_two_cycles_do_not_duplicate_opportunities(self):
        self.client.profiles = [TOKEN_A]
        self.bot.cycle()
        self.bot.cycle()
        self.assertEqual(len(self.opportunities()), 1)
        self.assertEqual([row["cache_hits"] for row in self.cycles()], [0, 1])
        self.assertEqual([row["status"] for row in self.cycles()], ["OK", "OK"])

    def test_duplicates_do_not_consume_budget(self):
        self.client.profiles = [TOKEN_A, TOKEN_A, TOKEN_B]
        self.bot.scan()
        self.assertEqual(self.client.pair_calls, [bot.DEX_HEALTHCHECK_TOKEN, TOKEN_A, TOKEN_B])
        self.assertEqual(self.cycles()[0]["unique_tokens"], 2)

    def test_cache_hits_do_not_consume_budget(self):
        self.seed_cache(TOKEN_A)
        self.client.profiles = [TOKEN_A, TOKEN_B, TOKEN_C]
        self.bot.scan()
        self.assertEqual(self.client.pair_calls, [bot.DEX_HEALTHCHECK_TOKEN, TOKEN_B, TOKEN_C])

    def test_traded_tokens_do_not_consume_budget(self):
        self.store.open_trade(make_pair(TOKEN_A), 10, 0)
        self.client.profiles = [TOKEN_A, TOKEN_B, TOKEN_C]
        self.bot.scan()
        self.assertEqual(self.client.pair_calls, [bot.DEX_HEALTHCHECK_TOKEN, TOKEN_B, TOKEN_C])

    def test_candidate_limit_is_exact(self):
        self.client.profiles = [TOKEN_A, TOKEN_B, TOKEN_C]
        self.bot.scan()
        self.assertEqual(self.client.pair_calls, [bot.DEX_HEALTHCHECK_TOKEN, TOKEN_A, TOKEN_B])
        self.assertEqual(self.cycles()[0]["candidates_evaluated"], 2)

    def test_provider_failures_are_retryable(self):
        responses = []
        for code in (429, 503):
            response = bot.requests.Response()
            response.status_code = code
            responses.append(bot.requests.HTTPError(response=response))
        self.client.profiles = [TOKEN_A]
        for result in (
            bot.TokenPairResult(bot.ProviderStatus.PROVIDER_ERROR),
            bot.TokenPairResult(bot.ProviderStatus.MALFORMED),
            bot.requests.Timeout("timeout"),
            *responses,
        ):
            with self.subTest(result=result):
                self.client.results[TOKEN_A] = result
                self.bot.scan()
                self.assertIsNone(self.cached(TOKEN_A))
                self.assertEqual(self.opportunities(), [])
                self.assertEqual(self.cycles()[-1]["status"], "DEGRADED")
                self.assertEqual(self.cycles()[-1]["provider_errors"], 1)
        del self.client.results[TOKEN_A]
        self.bot.scan()
        self.assertTrue(self.store.has_recent_evaluation(TOKEN_A))

    def test_rpc_failure_is_retryable_but_risk_rejection_is_cached(self):
        self.score.return_value = (True, "Señal", 70)
        self.client.profiles = [TOKEN_A]
        data_client = bot.DataClient()
        with (
            mock.patch.object(data_client, "solana_rpc", side_effect=[bot.requests.Timeout("RPC"), {}]),
            mock.patch.object(self.client, "basic_token_risk", data_client.basic_token_risk),
        ):
            for _ in range(2):
                self.bot.scan()
                self.assertIsNone(self.cached(TOKEN_A))
                self.assertEqual(self.opportunities(), [])
                self.assertEqual(self.cycles()[-1]["rpc_errors"], 1)
                self.assertEqual(self.cycles()[-1]["status"], "DEGRADED")
        self.client.risk_result = (False, "Mint authority activa")
        self.bot.scan()
        self.assertEqual(self.cached(TOKEN_A)["decision"], "SKIPPED")

    def test_cached_tokens_still_receive_stop_loss_take_profit_and_rug_close(self):
        for address in (TOKEN_A, TOKEN_B, TOKEN_C, TOKEN_D):
            self.seed_cache(address)
            self.store.open_trade(make_pair(address), 10, 0)
        self.client.profiles = [TOKEN_A, TOKEN_B, TOKEN_C, TOKEN_D]
        self.client.results = {
            TOKEN_A: make_pair(TOKEN_A, 0.5),
            TOKEN_B: make_pair(TOKEN_B, 1.5),
            TOKEN_C: None,
            TOKEN_D: make_pair(TOKEN_D, 1.01),
        }
        with mock.patch.multiple(
            bot, MISSING_PRICE_CLOSE_CYCLES=1, STOP_LOSS_PCT=0.10, TAKE_PROFIT_PCT=0.20,
            MAX_HOLD_MINUTES=180,
        ):
            self.bot.cycle()
        rows = self.store.conn.execute("SELECT * FROM trades ORDER BY id").fetchall()
        self.assertTrue(rows[0]["exit_reason"].startswith("Stop-loss"))
        self.assertTrue(rows[1]["exit_reason"].startswith("Objetivo de ganancia"))
        self.assertEqual(rows[2]["exit_reason"], "Posible rug")
        self.assertEqual(rows[3]["last_price"], 1.01)
        self.assertEqual(self.cycles()[0]["candidates_evaluated"], 0)

    def test_healthcheck_token_never_generates_opportunities(self):
        self.client.profiles = [bot.DEX_HEALTHCHECK_TOKEN, TOKEN_A, bot.DEX_HEALTHCHECK_TOKEN]
        self.bot.cycle()
        self.assertEqual(self.client.pair_calls, [bot.DEX_HEALTHCHECK_TOKEN, TOKEN_A])
        self.assertEqual([row["token_address"] for row in self.opportunities()], [TOKEN_A])
        self.assertIsNone(self.cached(bot.DEX_HEALTHCHECK_TOKEN))

    def test_full_cycle_combines_scanner_and_position_metrics(self):
        self.seed_cache(TOKEN_A)
        self.store.open_trade(make_pair(TOKEN_D), 10, 0)
        self.client.profiles = [
            TOKEN_B, TOKEN_B, TOKEN_C, TOKEN_D, TOKEN_A, bot.DEX_HEALTHCHECK_TOKEN, "invalid",
        ]
        self.client.results = {
            TOKEN_C: bot.TokenPairResult(bot.ProviderStatus.MALFORMED),
            TOKEN_D: bot.TokenPairResult(bot.ProviderStatus.PROVIDER_ERROR),
        }
        self.score.return_value = (True, "Señal", 70)
        self.client.risk_result = bot.requests.Timeout("RPC")
        self.bot.cycle()
        self.assertEqual(len(self.cycles()), 1)
        cycle = self.cycles()[0]
        self.assertIsNotNone(cycle["finished_at"])
        expected = dict(
            profiles_count=7, unique_tokens=4, cache_hits=1, candidates_evaluated=2,
            provider_errors=2, rpc_errors=1, status="DEGRADED",
        )
        self.assertEqual({key: cycle[key] for key in expected}, expected)

    def test_invalid_ttl_is_rejected(self):
        for ttl in (0, -1, 1.5, "30", True):
            with self.subTest(ttl=ttl), mock.patch.object(bot, "TOKEN_CACHE_TTL_MINUTES", ttl):
                with self.assertRaisesRegex(ValueError, "TOKEN_CACHE_TTL_MINUTES"):
                    bot.validate_config()

    def test_cache_write_failure_rolls_back_opportunity_trade_and_cash(self):
        self.score.return_value = (True, "Señal", 70)
        self.client.profiles = [TOKEN_A]
        self.store.conn.execute(
            "CREATE TRIGGER fail_cache BEFORE INSERT ON detected_tokens "
            "BEGIN SELECT RAISE(ABORT, 'forced cache write failure'); END"
        )
        self.bot.scan()
        self.assertEqual(self.opportunities(), [])
        self.assertEqual(self.store.open_positions(), [])
        self.assertEqual(self.store.cash, 1000)
        self.assertIsNone(self.cached(TOKEN_A))
        self.assertEqual(self.cycles()[0]["status"], "INVALID")
        self.assertIsNotNone(self.cycles()[0]["finished_at"])
        self.store.conn.execute("DROP TRIGGER fail_cache")
        self.bot.scan()
        self.assertEqual(len(self.opportunities()), 1)
        self.assertEqual(len(self.store.open_positions()), 1)
        self.assertEqual(self.cached(TOKEN_A)["decision"], "PAPER_BUY")

    def test_cleanup_removes_only_expired_cache_rows(self):
        self.seed_cache(TOKEN_A)
        self.assertEqual(self.store.open_trade(make_pair(TOKEN_A), 10, 0), "opened")
        self.now += timedelta(minutes=1)
        self.seed_cache(TOKEN_B)
        trades = self.store.open_positions()
        opportunities = self.opportunities()
        self.now += timedelta(minutes=29)
        self.assertEqual(self.store.clear_expired_evaluations(), 1)
        self.assertIsNone(self.cached(TOKEN_A))
        self.assertTrue(self.store.has_recent_evaluation(TOKEN_B))
        self.assertEqual(self.opportunities(), opportunities)
        self.assertEqual(self.store.open_positions(), trades)

    def test_malformed_dex_pair_payload_does_not_create_cache(self):
        self.client.profiles = [TOKEN_A]
        data_client = bot.DataClient()
        with (
            mock.patch.object(data_client, "get_json", side_effect=[
                [{"baseToken": {"address": bot.DEX_HEALTHCHECK_TOKEN},
                  "pairAddress": "health-pair", "priceUsd": "1"}],
                [{}],
            ]),
            mock.patch.object(self.client, "token_pair", data_client.token_pair),
        ):
            self.bot.scan()
        self.assertIsNone(self.cached(TOKEN_A))
        self.assertEqual(self.opportunities(), [])
        self.assertEqual(self.cycles()[0]["provider_errors"], 1)

    def test_valid_dex_response_without_pairs_is_cached_as_filtered(self):
        self.client.profiles = [TOKEN_A]
        self.client.results[TOKEN_A] = bot.TokenPairResult(bot.ProviderStatus.NOT_FOUND)
        self.bot.scan()
        self.assertEqual(self.cached(TOKEN_A)["decision"], "FILTERED")
        self.assertEqual(self.opportunities()[0]["token_address"], TOKEN_A)
        self.assertEqual(self.cycles()[0]["status"], "OK")

    def test_unexpected_evaluation_failure_does_not_cache(self):
        self.client.profiles = [TOKEN_A]
        self.score.side_effect = RuntimeError("fallo inesperado")
        self.bot.scan()
        self.assertIsNone(self.cached(TOKEN_A))
        self.assertEqual(self.opportunities(), [])
        self.assertEqual(self.cycles()[0]["status"], "INVALID")

    def test_retry_after_another_connection_commits_does_not_duplicate(self):
        second_store = bot.Store(self.path)
        self.addCleanup(second_store.conn.close)
        self.assertFalse(second_store.has_recent_evaluation(TOKEN_A))
        self.seed_cache(TOKEN_A)
        self.assertIsNone(
            second_store.record_token_evaluation(
                TOKEN_A, make_pair(TOKEN_A), "FILTERED", "Liquidez baja", 0
            )
        )
        self.assertEqual(len(self.opportunities()), 1)

    def assert_buy_blocked(self, address=TOKEN_A):
        self.assertFalse(self.store.has_traded(address))
        self.assertIsNone(self.cached(address))
        self.assertNotIn(address, [row["token_address"] for row in self.opportunities()])

    def prepare_buy(self, *addresses):
        self.score.return_value = (True, "Señal", 70)
        self.client.profiles = list(addresses)

    def test_full_cycle_blocks_buy_after_failed_healthcheck_and_can_retry(self):
        self.prepare_buy(TOKEN_A)
        self.client.results[bot.DEX_HEALTHCHECK_TOKEN] = None
        self.bot.cycle()
        self.assertEqual(self.client.risk_calls, [TOKEN_A])
        self.assertEqual(self.client.pair_calls.count(bot.DEX_HEALTHCHECK_TOKEN), 1)
        self.assert_buy_blocked()
        self.assertEqual(self.cycles()[-1]["status"], "DEGRADED")
        del self.client.results[bot.DEX_HEALTHCHECK_TOKEN]
        self.bot.cycle()
        self.assertTrue(self.store.has_traded(TOKEN_A))

    def test_position_provider_error_blocks_buy_even_if_candidate_is_healthy(self):
        self.prepare_buy(TOKEN_A)
        self.store.open_trade(make_pair(TOKEN_D), 10, 0)
        self.client.results[TOKEN_D] = bot.TokenPairResult(bot.ProviderStatus.PROVIDER_ERROR)
        self.bot.cycle()
        self.assertEqual(self.client.risk_calls, [TOKEN_A])
        self.assert_buy_blocked()
        self.assertEqual(self.cycles()[-1]["status"], "DEGRADED")

    def test_late_429_blocks_earlier_buy(self):
        self.prepare_buy(TOKEN_A, TOKEN_B)
        response = bot.requests.Response()
        response.status_code = 429
        self.client.results[TOKEN_B] = bot.requests.HTTPError(response=response)
        self.bot.cycle()
        self.assertEqual(self.client.risk_calls, [TOKEN_A])
        self.assert_buy_blocked()
        self.assert_buy_blocked(TOKEN_B)
        self.assertEqual(self.cycles()[-1]["provider_errors"], 1)
        self.assertEqual(self.cycles()[-1]["status"], "DEGRADED")

    def test_late_rpc_error_blocks_earlier_buy(self):
        self.prepare_buy(TOKEN_A, TOKEN_B)
        with mock.patch.object(self.client, "basic_token_risk", side_effect=[
            (True, "Control aprobado"), bot.RpcEvaluationError("RPC incompleto"),
        ]) as risk:
            self.bot.cycle()
        self.assertEqual(risk.call_args_list, [mock.call(TOKEN_A), mock.call(TOKEN_B)])
        self.assert_buy_blocked()
        self.assert_buy_blocked(TOKEN_B)
        self.assertEqual(self.cycles()[-1]["rpc_errors"], 1)
        self.assertEqual(self.cycles()[-1]["status"], "DEGRADED")

    def test_late_unexpected_candidate_error_blocks_earlier_buy(self):
        self.prepare_buy(TOKEN_A, TOKEN_B)
        self.client.results[TOKEN_B] = ValueError("internal error")
        self.bot.cycle()
        self.assertEqual(self.client.risk_calls, [TOKEN_A])
        self.assert_buy_blocked()
        cycle = self.cycles()[-1]
        self.assertEqual(cycle["status"], "INVALID")
        self.assertEqual(cycle["provider_errors"], 0)

    def test_direct_scan_checks_health_and_blocks_buy(self):
        self.prepare_buy(TOKEN_A)
        self.client.results[bot.DEX_HEALTHCHECK_TOKEN] = bot.requests.Timeout()
        self.bot.scan()
        self.assertEqual(self.client.pair_calls, [bot.DEX_HEALTHCHECK_TOKEN, TOKEN_A])
        self.assertEqual(len(self.cycles()), 1)
        self.assert_buy_blocked()
        self.assertEqual(self.cycles()[0]["status"], "DEGRADED")

    def test_failed_healthcheck_does_not_block_verified_stop_loss(self):
        self.store.open_trade(make_pair(TOKEN_D), 10, 0)
        self.client.results = {bot.DEX_HEALTHCHECK_TOKEN: None, TOKEN_D: make_pair(TOKEN_D, 0.5)}
        self.bot.cycle()
        trade = self.store.conn.execute("SELECT * FROM trades").fetchone()
        self.assertTrue(trade["exit_reason"].startswith("Stop-loss"))
        self.assertEqual(trade["last_price"], 0.5)
        self.assertEqual(self.cycles()[0]["status"], "DEGRADED")

    def test_wrong_healthcheck_identity_is_malformed(self):
        self.prepare_buy(TOKEN_A)
        self.client.results[bot.DEX_HEALTHCHECK_TOKEN] = make_pair(TOKEN_D)
        self.bot.cycle()
        self.assert_buy_blocked()
        self.assertEqual(self.cycles()[0]["status"], "DEGRADED")
        self.assertEqual(self.cycles()[0]["provider_errors"], 1)

    def test_wrong_position_identity_does_not_mark_reset_or_close_trade(self):
        self.store.open_trade(make_pair(TOKEN_D), 10, 0)
        self.client.results[TOKEN_D] = None
        self.bot.update_positions()
        self.client.results[TOKEN_D] = make_pair(TOKEN_C, 0.1)
        self.bot.update_positions()
        trade = self.store.conn.execute("SELECT * FROM trades").fetchone()
        self.assertEqual(trade["status"], "OPEN")
        self.assertEqual(trade["price_status"], "MALFORMED")
        self.assertEqual(trade["last_price"], 1)
        self.assertIsNone(trade["last_price_at"])
        self.assertEqual(trade["missing_price_cycles"], 1)

    def test_wrong_candidate_identity_does_not_create_opportunity(self):
        self.prepare_buy(TOKEN_A)
        self.client.results[TOKEN_A] = make_pair(TOKEN_B)
        self.bot.scan()
        self.assert_buy_blocked()
        self.assert_buy_blocked(TOKEN_B)
        self.assertEqual(self.client.risk_calls, [])
        self.assertEqual(self.cycles()[0]["provider_errors"], 1)

    def test_invalid_dex_price_fields_are_malformed_and_retryable(self):
        self.client.profiles = [TOKEN_A]
        data_client = bot.DataClient()
        base = {"baseToken": {"address": TOKEN_A}, "pairAddress": "pair"}
        cases = [
            base,
            *[dict(base, priceUsd=value) for value in (True, False, None, [], {}, "bad")],
            {"baseToken": {"address": TOKEN_A}, "priceUsd": "1"},
            dict(base, priceUsd="1", volume=[]),
        ]
        for payload in cases:
            with (
                self.subTest(payload=payload),
                mock.patch.object(data_client, "get_json", return_value=[payload]),
                mock.patch.object(self.client, "token_pair", side_effect=lambda address: (
                    make_pair(address) if address == bot.DEX_HEALTHCHECK_TOKEN
                    else data_client.token_pair(address)
                )),
            ):
                self.bot.scan()
                self.assert_buy_blocked()
                self.assertEqual(self.cycles()[-1]["status"], "DEGRADED")
                self.assertEqual(self.cycles()[-1]["provider_errors"], 1)

    def test_invalid_rpc_authorities_are_technical_failures_without_cache(self):
        self.prepare_buy(TOKEN_A)
        data_client = bot.DataClient()
        for field in ("mintAuthority", "freezeAuthority"):
            for invalid in (False, True, 0, 7.5, {}, [], "", "bad"):
                authorities = {"mintAuthority": None, "freezeAuthority": None, field: invalid}
                payload = {"value": {"data": {"parsed": {"info": authorities}}}}
                with (
                    self.subTest(field=field, invalid=invalid),
                    mock.patch.object(data_client, "solana_rpc", return_value=payload) as rpc,
                    mock.patch.object(self.client, "basic_token_risk", data_client.basic_token_risk),
                ):
                    self.bot.scan()
                rpc.assert_called_once()
                self.assert_buy_blocked()
                self.assertEqual(self.cycles()[-1]["rpc_errors"], 1)
                self.assertEqual(self.cycles()[-1]["status"], "DEGRADED")

    def test_valid_active_rpc_authority_is_a_cacheable_rejection(self):
        self.prepare_buy(TOKEN_A)
        client = bot.DataClient()
        authorities = {"mintAuthority": TOKEN_B, "freezeAuthority": None}
        payload = {"value": {"data": {"parsed": {"info": authorities}}}}
        with (
            mock.patch.object(client, "solana_rpc", return_value=payload),
            mock.patch.object(self.client, "basic_token_risk", client.basic_token_risk),
        ):
            self.bot.scan()
        self.assertEqual(self.cached(TOKEN_A)["decision"], "SKIPPED")
        self.assertEqual(self.cycles()[0]["status"], "OK")

    def test_third_absence_only_closes_after_a_healthy_scan(self):
        self.store.open_trade(make_pair(TOKEN_D, 2.0), 10, 0)
        self.client.results[TOKEN_D] = None
        self.client.profiles = [TOKEN_A]
        with mock.patch.multiple(bot, MISSING_PRICE_CLOSE_CYCLES=3, RUG_EXIT_PRICE_FACTOR=0.10):
            for _ in range(2):
                self.bot.update_positions()
            cash = self.store.cash
            response = bot.requests.Response()
            response.status_code = 429
            for failure in (
                bot.TokenPairResult(bot.ProviderStatus.MALFORMED),
                bot.requests.HTTPError(response=response),
            ):
                with self.subTest(failure=failure):
                    self.client.results[TOKEN_A] = failure
                    self.bot.cycle()
                    trade, = self.store.open_positions()
                    self.assertEqual(trade["missing_price_cycles"], 2)
                    self.assertEqual(trade["price_status"], "DEGRADED")
                    self.assertIsNone(trade["closed_at"])
                    self.assertEqual(self.store.cash, cash)
                    cycle = self.cycles()[-1]
                    self.assertEqual(cycle["status"], "DEGRADED")
                    self.assertEqual(cycle["missing_prices"], 0)
            del self.client.results[TOKEN_A]
            self.bot.cycle()
        trade = self.store.conn.execute("SELECT * FROM trades").fetchone()
        self.assertEqual(trade["exit_reason"], "Posible rug")
        self.assertEqual(trade["missing_price_cycles"], 3)
        self.assertEqual(trade["last_price"], 2.0)
        self.assertAlmostEqual(trade["exit_price"], 0.2)
        self.assertEqual(trade["slippage_pct"], 0)
        cash = self.store.cash
        self.bot.cycle()
        self.assertEqual(self.store.cash, cash)

    def test_verified_recovery_resets_absence_even_in_degraded_cycle(self):
        self.store.open_trade(make_pair(TOKEN_D), 10, 0)
        self.client.results[TOKEN_D] = None
        self.bot.update_positions()
        self.client.results[TOKEN_D] = make_pair(TOKEN_D, 1.01)
        self.client.results[bot.DEX_HEALTHCHECK_TOKEN] = None
        self.bot.cycle()
        trade = self.store.open_positions()[0]
        self.assertEqual(trade["missing_price_cycles"], 0)
        self.assertIsNone(trade["missing_price_first_at"])
        self.assertEqual(trade["last_price"], 1.01)
        self.assertEqual(self.cycles()[-1]["status"], "DEGRADED")

    def test_unexpected_position_error_overrides_degradation_and_blocks_buy(self):
        self.store.open_trade(make_pair(TOKEN_D), 10, 0)
        self.prepare_buy(TOKEN_A)
        self.client.results = {
            TOKEN_D: ValueError("internal"),
            bot.DEX_HEALTHCHECK_TOKEN: bot.requests.Timeout(),
        }
        self.bot.cycle()
        self.assert_buy_blocked()
        cycle = self.cycles()[-1]
        self.assertEqual(cycle["status"], "INVALID")
        self.assertIsNotNone(cycle["finished_at"])
        self.assertEqual(cycle["provider_errors"], 1)

    def test_unexpected_healthcheck_error_is_invalid(self):
        self.prepare_buy(TOKEN_A)
        self.client.results[bot.DEX_HEALTHCHECK_TOKEN] = RuntimeError("internal")
        self.bot.scan()
        self.assert_buy_blocked()
        self.assertEqual(self.cycles()[0]["status"], "INVALID")
        self.assertEqual(self.cycles()[0]["provider_errors"], 0)

    def test_snapshot_failure_rolls_back_pending_buy_and_rug(self):
        self.store.open_trade(make_pair(TOKEN_D), 10, 0)
        cash = self.store.cash
        self.client.results[TOKEN_D] = None
        self.prepare_buy(TOKEN_A)
        with (
            mock.patch.object(bot, "MISSING_PRICE_CLOSE_CYCLES", 1),
            mock.patch.object(self.store, "snapshot", side_effect=RuntimeError("internal")),
        ):
            self.bot.cycle()
        self.assert_buy_blocked()
        self.assertEqual(self.store.open_positions()[0]["missing_price_cycles"], 0)
        self.assertEqual(self.store.cash, cash)
        self.assertEqual(self.cycles()[0]["status"], "INVALID")
        self.assertEqual(self.cycles()[0]["missing_prices"], 0)
        self.assertIsNotNone(self.cycles()[0]["finished_at"])
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 0)

    def test_cycle_rolls_back_when_cash_or_opportunity_write_fails(self):
        self.prepare_buy(TOKEN_A)
        attempted_writes = []
        self.store.conn.create_function("mark_failed_write", 0, lambda: attempted_writes.append(True))
        cash = self.store.cash
        for trigger_event in ("UPDATE ON bot_state WHEN NEW.key='cash'", "INSERT ON opportunities"):
            with self.subTest(trigger_event=trigger_event):
                self.store.conn.execute(
                    f"CREATE TEMP TRIGGER fail_cycle_write BEFORE {trigger_event} "
                    "BEGIN SELECT mark_failed_write(); SELECT RAISE(ABORT, 'forced failure'); END"
                )
                try:
                    self.bot.cycle()
                finally:
                    self.store.conn.execute("DROP TRIGGER fail_cycle_write")
                self.assertEqual(attempted_writes, [True])
                attempted_writes.clear()
                self.assert_buy_blocked()
                self.assertEqual(self.store.cash, cash)
                self.assertEqual(self.cycles()[-1]["status"], "INVALID")
                self.assertIsNotNone(self.cycles()[-1]["finished_at"])
        self.bot.cycle()
        self.assertEqual(len(self.opportunities()), 1)
        self.assertEqual(self.cached(TOKEN_A)["decision"], "PAPER_BUY")
        self.assertEqual(len(self.store.open_positions()), 1)

    def test_cycle_rolls_back_all_writes_when_sqlite_denies_commit(self):
        self.prepare_buy(TOKEN_A)
        cash = self.store.cash
        snapshot = self.store.snapshot
        denied_commits = []

        def deny_first_commit(action, operation, *_):
            if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT" and not denied_commits:
                denied_commits.append(operation)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def snapshot_and_deny_commit():
            # Install the failure after the trade, opportunity, cache and snapshot writes.
            snapshot()
            self.assertTrue(self.store.conn.in_transaction)
            self.assertTrue(self.store.has_traded(TOKEN_A))
            self.assertTrue(self.store.has_recent_evaluation(TOKEN_A))
            self.assertEqual(len(self.opportunities()), 1)
            self.assertLess(self.store.cash, cash)
            self.store.conn.set_authorizer(deny_first_commit)

        try:
            with mock.patch.object(self.store, "snapshot", side_effect=snapshot_and_deny_commit):
                self.bot.cycle()
        finally:
            self.store.conn.set_authorizer(None)
        self.assertEqual(denied_commits, ["COMMIT"])
        self.assertFalse(self.store.conn.in_transaction)
        self.assert_buy_blocked()
        self.assertEqual(self.store.cash, cash)
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 0)
        self.assertEqual(self.cycles()[-1]["status"], "INVALID")
        self.assertIsNotNone(self.cycles()[-1]["finished_at"])
        self.bot.cycle()
        self.assertEqual(len(self.opportunities()), 1)
        self.assertEqual(self.cached(TOKEN_A)["decision"], "PAPER_BUY")
        self.assertEqual(len(self.store.open_positions()), 1)

    def test_finish_cycle_retries_transient_sqlite_error(self):
        finish = self.store.finish_cycle
        with mock.patch.object(self.store, "finish_cycle", side_effect=[
            sqlite3.OperationalError("database is locked"), mock.DEFAULT,
        ], wraps=finish) as writer:
            self.bot.scan()
        self.assertEqual(writer.call_count, 2)
        self.assertEqual(self.cycles()[0]["status"], "OK")
        self.assertIsNotNone(self.cycles()[0]["finished_at"])

    def test_persistent_sqlite_lock_logs_safely_and_retry_is_bounded(self):
        error = sqlite3.OperationalError("sensitive text")
        error.sqlite_errorcode = sqlite3.SQLITE_LOCKED
        with (
            mock.patch.object(self.store, "finish_cycle", side_effect=error) as writer,
            self.assertLogs(bot.log, level="ERROR") as logs,
        ):
            self.bot.scan()
        self.assertEqual(writer.call_count, 3)
        self.assertEqual(self.cycles()[0]["status"], "RUNNING")
        self.assertIn("No se pudo finalizar el ciclo", logs.output[0])
        self.assertNotIn("sensitive text", logs.output[0])

    def test_cache_normalizes_offsets_and_never_extends_on_read(self):
        self.seed_cache(TOKEN_A)
        expiry = datetime.fromisoformat(self.cached(TOKEN_A)["expires_at"])
        zone = timezone(timedelta(hours=-5))
        initial = self.now
        for minutes in (1, 10, 29):
            self.now = initial + timedelta(minutes=minutes)
            before = self.now.astimezone(zone)
            self.assertTrue(self.store.has_recent_evaluation(TOKEN_A))
            self.assertTrue(self.store.has_recent_evaluation(TOKEN_A, now=before))
            self.assertEqual(self.cached(TOKEN_A)["expires_at"], expiry.isoformat())
        self.assertFalse(self.store.has_recent_evaluation(TOKEN_A, now=expiry.astimezone(zone).isoformat()))
        self.assertFalse(self.store.has_recent_evaluation(TOKEN_A, now=expiry.isoformat().replace("+00:00", "Z")))
        self.assertEqual(self.cached(TOKEN_A)["expires_at"], expiry.isoformat())
        with self.assertRaisesRegex(ValueError, "zona horaria"):
            self.store.has_recent_evaluation(TOKEN_A, now=expiry.replace(tzinfo=None))

    def test_cache_writes_and_cleanup_normalize_the_clock_to_utc(self):
        zone = timezone(timedelta(hours=5, minutes=45))
        detected = self.now
        self.now = detected.astimezone(zone)
        self.seed_cache(TOKEN_A)
        cached = self.cached(TOKEN_A)
        self.assertEqual(cached["first_detected_at"], detected.isoformat())
        self.assertEqual(cached["last_detected_at"], detected.isoformat())
        self.assertEqual(cached["expires_at"], (detected + timedelta(minutes=30)).isoformat())
        self.now += timedelta(minutes=30)
        self.assertFalse(self.store.has_recent_evaluation(TOKEN_A))
        self.assertEqual(self.store.clear_expired_evaluations(), 1)

    def test_public_open_trade_refuses_previously_closed_token(self):
        pair = make_pair(TOKEN_A)
        self.assertEqual(self.store.open_trade(pair, 10, 0), "opened")
        self.store.close_trade(self.store.open_positions()[0], 1, "manual", 0)
        cash = self.store.cash
        self.assertNotEqual(self.store.open_trade(pair, 10, 0), "opened")
        self.assertEqual(self.store.open_positions(), [])
        self.assertEqual(self.store.cash, cash)

    def test_concurrent_public_open_trade_commits_one_debit(self):
        start = Barrier(2, timeout=5)

        def buy():
            store = bot.Store(self.path)
            try:
                start.wait()
                return store.open_trade(make_pair(TOKEN_A), 10, 0)
            finally:
                store.conn.close()

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: buy(), range(2)))
        self.assertEqual(results.count("opened"), 1)
        trade, = self.store.open_positions()
        self.assertAlmostEqual(self.store.cash, 1000 - trade["notional"] - trade["entry_fee"])

    def test_concurrent_confirmations_commit_one_trade_and_debit(self):
        start = Barrier(2, timeout=5)

        def confirm():
            store = bot.Store(self.path)
            try:
                self.assertFalse(store.has_traded(TOKEN_A))
                start.wait()
                return store.record_token_evaluation(
                    TOKEN_A, make_pair(TOKEN_A), "PAPER_BUY", "Señal", 70
                )
            finally:
                store.conn.close()

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: confirm(), range(2)))
        self.assertCountEqual(results, ["PAPER_BUY", None])
        self.assertEqual(len(self.opportunities()), 1)
        trade, = self.store.open_positions()
        self.assertAlmostEqual(self.store.cash, 1000 - trade["notional"] - trade["entry_fee"])
