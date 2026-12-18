import json
import os
import runpy
import sys
import tempfile
from pathlib import Path
from unittest import TestCase, mock

import dotenv

dotenv.load_dotenv = lambda *args, **kwargs: False

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bot


def pair_payload(token_address="mint-a", pair_address="pair-a", price_usd="1.5", liquidity=50000):
    return {
        "baseToken": {
            "address": token_address,
            "symbol": "TEST",
            "name": "Test Token",
        },
        "pairAddress": pair_address,
        "priceUsd": price_usd,
        "liquidity": {"usd": liquidity},
        "volume": {"m5": 2500, "h1": 10000},
        "txns": {"h1": {"buys": 80, "sells": 40}},
        "priceChange": {"h1": 10},
        "pairCreatedAt": 1767225600000,
        "url": "",
    }


class FakeResponse:
    def __init__(self, payload=None, status_code=200, json_error=None):
        self.payload = payload
        self.status_code = status_code
        self.json_error = json_error

    def raise_for_status(self):
        if self.status_code >= 400:
            raise bot.requests.HTTPError(
                f"HTTP {self.status_code}",
                response=self,
            )

    def json(self):
        if self.json_error is not None:
            raise self.json_error
        return self.payload


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.headers = {}

    def get(self, url, params=None, timeout=None):
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class ProviderStatusTests(TestCase):
    def client(self, response):
        client = bot.DataClient()
        client.session = FakeSession(response)
        return client

    def test_found_returns_pair(self):
        result = self.client(
            FakeResponse([pair_payload()])
        ).token_pair("mint-a")
        self.assertIs(result.status, bot.ProviderStatus.FOUND)
        self.assertIsNotNone(result.pair)
        self.assertEqual(result.pair.token_address, "mint-a")
        self.assertEqual(result.pair.pair_address, "pair-a")
        self.assertEqual(result.pair.price_usd, 1.5)

    def test_found_chooses_highest_liquidity(self):
        result = self.client(
            FakeResponse([
                pair_payload(pair_address="pair-low", liquidity=1000),
                pair_payload(pair_address="pair-high", liquidity=90000),
            ])
        ).token_pair("mint-a")
        self.assertIs(result.status, bot.ProviderStatus.FOUND)
        self.assertEqual(result.pair.pair_address, "pair-high")

    def test_found_chooses_matching_base_before_liquidity(self):
        response = FakeResponse([
            pair_payload(token_address="mint-A", pair_address="wrong-case", liquidity=999999),
            pair_payload(token_address="mint-a", pair_address="correct", liquidity=1000),
            pair_payload(token_address="mint-a", pair_address="small", liquidity=10),
        ])
        result = self.client(response).token_pair("mint-a")
        self.assertIs(result.status, bot.ProviderStatus.FOUND)
        self.assertEqual(result.pair.pair_address, "correct")

    def test_quote_match_and_wrong_case_are_not_base_matches(self):
        payload = pair_payload(token_address="mint-A")
        payload["quoteToken"] = {"address": "mint-a"}
        result = self.client(FakeResponse([payload])).token_pair("mint-a")
        self.assertIs(result.status, bot.ProviderStatus.MALFORMED)
        self.assertIsNone(result.pair)

    def test_empty_list_is_not_found(self):
        result = self.client(FakeResponse([])).token_pair("mint-a")
        self.assertIs(result.status, bot.ProviderStatus.NOT_FOUND)
        self.assertIsNone(result.pair)

    def test_list_without_usable_price_is_invalid_price(self):
        payload = [pair_payload(price_usd="0")]
        result = self.client(FakeResponse(payload)).token_pair("mint-a")
        self.assertIs(result.status, bot.ProviderStatus.INVALID_PRICE)
        self.assertIsNone(result.pair)

    def test_timeout_is_provider_error(self):
        result = self.client(bot.requests.Timeout("timeout")).token_pair("mint-a")
        self.assertIs(result.status, bot.ProviderStatus.PROVIDER_ERROR)
        self.assertIsNone(result.pair)

    def test_connection_error_is_provider_error(self):
        result = self.client(
            bot.requests.ConnectionError("offline")
        ).token_pair("mint-a")
        self.assertIs(result.status, bot.ProviderStatus.PROVIDER_ERROR)
        self.assertIsNone(result.pair)

    def test_http_429_and_500_are_provider_errors(self):
        for status_code in (429, 500):
            with self.subTest(status_code=status_code):
                result = self.client(
                    FakeResponse(status_code=status_code)
                ).token_pair("mint-a")
                self.assertIs(result.status, bot.ProviderStatus.PROVIDER_ERROR)
                self.assertIn(str(status_code), result.detail)

    def test_invalid_json_is_malformed(self):
        error = json.JSONDecodeError("bad json", "document", 0)
        result = self.client(
            FakeResponse(json_error=error)
        ).token_pair("mint-a")
        self.assertIs(result.status, bot.ProviderStatus.MALFORMED)
        self.assertIsNone(result.pair)

    def test_unexpected_object_is_malformed(self):
        result = self.client(
            FakeResponse({"error": "unexpected"})
        ).token_pair("mint-a")
        self.assertIs(result.status, bot.ProviderStatus.MALFORMED)
        self.assertIsNone(result.pair)

    def test_list_without_objects_is_malformed(self):
        result = self.client(
            FakeResponse(["unexpected"])
        ).token_pair("mint-a")
        self.assertIs(result.status, bot.ProviderStatus.MALFORMED)
        self.assertIsNone(result.pair)

    def test_non_finite_prices_are_invalid_price(self):
        for raw in ("NaN", "Infinity", "-Infinity", float("nan")):
            with self.subTest(raw=raw):
                result = self.client(
                    FakeResponse([pair_payload(price_usd=raw)])
                ).token_pair("mint-a")
                self.assertIs(result.status, bot.ProviderStatus.INVALID_PRICE)
                self.assertIsNone(result.pair)


class NormalizeResultTests(TestCase):
    def pair(self, price_usd=1.0):
        return bot.MarketPair(
            token_address="mint-a",
            symbol="TEST",
            name="Test Token",
            pair_address="pair-a",
            price_usd=price_usd,
            liquidity_usd=50000,
            volume_m5=2500,
            volume_h1=10000,
            buys_h1=80,
            sells_h1=40,
            price_change_h1=10,
            created_at=1767225600,
            url="",
        )

    def test_valid_found_pair_is_kept(self):
        pair = self.pair()
        result = bot.PaperBot._normalize_pair_result(
            bot.TokenPairResult(bot.ProviderStatus.FOUND, pair)
        )
        self.assertIs(result.status, bot.ProviderStatus.FOUND)
        self.assertIs(result.pair, pair)

    def test_found_requires_pair_and_classifies_unusable_numeric_price(self):
        cases = [
            (None, bot.ProviderStatus.MALFORMED),
            (self.pair(float("nan")), bot.ProviderStatus.INVALID_PRICE),
            (self.pair(0.0), bot.ProviderStatus.INVALID_PRICE),
        ]
        for pair, status in cases:
            with self.subTest(pair=pair):
                normalized = bot.PaperBot._normalize_pair_result(
                    bot.TokenPairResult(bot.ProviderStatus.FOUND, pair)
                )
                self.assertIs(normalized.status, status)
                self.assertIsNone(normalized.pair)

    def test_raw_market_pair_is_normalized(self):
        normalized = bot.PaperBot._normalize_pair_result(self.pair(1.0))
        self.assertIs(normalized.status, bot.ProviderStatus.FOUND)
        invalid = bot.PaperBot._normalize_pair_result(self.pair(-1.0))
        self.assertIs(invalid.status, bot.ProviderStatus.INVALID_PRICE)
        self.assertIs(
            bot.PaperBot._normalize_pair_result(None).status,
            bot.ProviderStatus.NOT_FOUND,
        )
        self.assertIs(
            bot.PaperBot._normalize_pair_result(object()).status,
            bot.ProviderStatus.MALFORMED,
        )


class NumericSanitizationTests(TestCase):
    def test_safe_float_rejects_non_finite_values(self):
        for value in ("NaN", "Infinity", "-Infinity", float("nan"), float("inf")):
            with self.subTest(value=value):
                self.assertEqual(bot.safe_float(value, 7.0), 7.0)
        self.assertEqual(bot.safe_float("not-a-number", 7.0), 7.0)
        self.assertEqual(bot.safe_float("1.5", 7.0), 1.5)

    def test_sanitize_error_hides_query_and_secret_values(self):
        cleaned = bot.sanitize_error(
            "GET https://api.example.test/path?api-key=SECRET&x=1 api_key=SECRET2"
        )
        self.assertNotIn("SECRET", cleaned)
        self.assertIn("https://api.example.test/path", cleaned)


class TokenAddressTests(TestCase):
    def test_base58_address_requires_exactly_32_decoded_bytes(self):
        # Repeated 'z' encodes 58**n - 1. These input lengths are all within
        # the usual address range, so the check has to inspect decoded length.
        for address, byte_count in (
            ("z" * 42, 31), ("z" * 43, 32), ("z" * 44, 33),
            ("1" * 31 + "2", 32), ("1" * 32 + "2", 33),
        ):
            with self.subTest(byte_count=byte_count, address=address):
                self.assertEqual(bot.is_valid_token_address(address), byte_count == 32)

    def test_base58_address_rejects_forbidden_characters(self):
        for character in "0OIl \t":
            with self.subTest(character=character):
                self.assertFalse(bot.is_valid_token_address("1" * 31 + character))


class HealthcheckCycleTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = bot.Store(Path(self._tmp.name) / "health.sqlite3")
        self.addCleanup(self.store.conn.close)
        self.store.set_state("cash", 1000.0)
        self.store.set_state("initial_cash", 1000.0)

    def run_with(self, response):
        client = bot.DataClient()
        client.session = FakeSession(response)
        bot.PaperBot(self.store, client).update_positions()
        return self.store.conn.execute(
            "SELECT * FROM cycles ORDER BY id DESC LIMIT 1"
        ).fetchone()

    def test_healthcheck_failures_degrade_cycle_and_finalize(self):
        cases = [
            ("timeout", bot.requests.Timeout("t")),
            ("http_429", FakeResponse(status_code=429)),
            ("http_500", FakeResponse(status_code=500)),
            (
                "invalid_json",
                FakeResponse(
                    json_error=json.JSONDecodeError("bad json", "document", 0)
                ),
            ),
            ("malformed", FakeResponse({"error": "unexpected"})),
            ("empty", FakeResponse([])),
            ("invalid_price", FakeResponse([pair_payload(bot.DEX_HEALTHCHECK_TOKEN, price_usd="0")])),
        ]
        for name, response in cases:
            with self.subTest(case=name):
                cycle = self.run_with(response)
                self.assertEqual(cycle["status"], "DEGRADED")
                self.assertIsNotNone(cycle["finished_at"])

    def test_healthy_healthcheck_leaves_cycle_ok(self):
        cycle = self.run_with(FakeResponse([pair_payload(bot.DEX_HEALTHCHECK_TOKEN)]))
        self.assertEqual(cycle["status"], "OK")
        self.assertIsNotNone(cycle["finished_at"])

    def test_scan_skips_healthcheck_control_token(self):
        class ScanClient:
            def __init__(self):
                self.calls = []

            def latest_profiles(self):
                return [
                    {
                        "chainId": "solana",
                        "tokenAddress": bot.DEX_HEALTHCHECK_TOKEN,
                    }
                ]

            def token_pair(self, address):
                self.calls.append(address)
                return bot.TokenPairResult(bot.ProviderStatus.FOUND)

        client = ScanClient()
        bot.PaperBot(self.store, client).scan()
        self.assertEqual(client.calls, [bot.DEX_HEALTHCHECK_TOKEN])
        count = self.store.conn.execute(
            "SELECT COUNT(*) FROM opportunities"
        ).fetchone()[0]
        self.assertEqual(count, 0)


class ConfigValidationTests(TestCase):
    def test_token_cache_ttl_is_loaded_and_validated_from_environment(self):
        with mock.patch.dict(os.environ), mock.patch("dotenv.load_dotenv", return_value=False):
            # Use a non-main module name to exercise only import-time configuration.
            os.environ.pop("TOKEN_CACHE_TTL_MINUTES", None)
            defaults = runpy.run_path(bot.__file__, run_name="token_cache_config_test")
            self.assertEqual(defaults["TOKEN_CACHE_TTL_MINUTES"], 30)

            os.environ["TOKEN_CACHE_TTL_MINUTES"] = "45"
            configured = runpy.run_path(bot.__file__, run_name="token_cache_config_test")
            self.assertEqual(configured["TOKEN_CACHE_TTL_MINUTES"], 45)

            for raw in ("0", "-3", "1.5", "abc", ""):
                with self.subTest(raw=raw), self.assertRaises(ValueError):
                    os.environ["TOKEN_CACHE_TTL_MINUTES"] = raw
                    runpy.run_path(bot.__file__, run_name="token_cache_config_test")

    def test_invalid_config_values_raise(self):
        with mock.patch.object(bot, "MISSING_PRICE_CLOSE_CYCLES", 0):
            with self.assertRaises(ValueError):
                bot.validate_config()
        for factor in (-0.1, 1.1):
            with self.subTest(factor=factor):
                with mock.patch.object(bot, "RUG_EXIT_PRICE_FACTOR", factor):
                    with self.assertRaises(ValueError):
                        bot.validate_config()
        with mock.patch.object(bot, "DEX_HEALTHCHECK_TOKEN", "  "):
            with self.assertRaises(ValueError):
                bot.validate_config()

    def test_valid_config_values_pass(self):
        with mock.patch.object(bot, "MISSING_PRICE_CLOSE_CYCLES", 1), \
                mock.patch.object(bot, "RUG_EXIT_PRICE_FACTOR", 0.0), \
                mock.patch.object(bot, "DEX_HEALTHCHECK_TOKEN", "So111"):
            bot.validate_config()
