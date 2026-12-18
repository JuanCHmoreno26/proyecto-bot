import sys
from pathlib import Path
from time import time
from unittest import TestCase

import dotenv

dotenv.load_dotenv = lambda *args, **kwargs: False

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot import MarketPair, score_pair


class StrategyTests(TestCase):
    def pair(self, **overrides):
        data = dict(
            token_address="mint", symbol="TEST", name="Test", pair_address="pair",
            price_usd=1.0, liquidity_usd=50000, volume_m5=2500, volume_h1=10000,
            buys_h1=80, sells_h1=40, price_change_h1=10,
            created_at=time() - 3600, url=""
        )
        data.update(overrides)
        return MarketPair(**data)

    def test_passes_signal_proxy(self):
        passed, reason, score = score_pair(self.pair())
        self.assertTrue(passed)
        self.assertIn("NO confirma", reason)
        self.assertGreater(score, 0)

    def test_rejects_low_liquidity(self):
        passed, reason, _ = score_pair(self.pair(liquidity_usd=100))
        self.assertFalse(passed)
        self.assertIn("Liquidez baja", reason)

    def test_rejects_low_volume_burst(self):
        passed, reason, _ = score_pair(self.pair(volume_m5=100))
        self.assertFalse(passed)
        self.assertIn("pico de volumen", reason)

    def test_rejects_unavailable_price(self):
        passed, reason, score = score_pair(self.pair(price_usd=0))
        self.assertFalse(passed)
        self.assertIn("Precio no disponible", reason)
        self.assertEqual(score, 0)

    def test_rejects_unknown_age(self):
        passed, reason, score = score_pair(self.pair(created_at=None))
        self.assertFalse(passed)
        self.assertIn("Antigüedad del par desconocida", reason)
        self.assertEqual(score, 0)

    def test_rejects_zero_sells(self):
        passed, reason, score = score_pair(self.pair(sells_h1=0))
        self.assertFalse(passed)
        self.assertIn("Sin ventas", reason)
        self.assertEqual(score, 0)
