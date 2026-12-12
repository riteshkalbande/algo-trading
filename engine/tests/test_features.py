"""Hand-computed fixtures for EWMA vol, EMA, EWMAC, TSMOM, forecast scaling and combination."""

import math
import unittest

from quant.features.trend import EMA, Lagged, combine, ewmac_raw, scale_and_cap, tsmom_raw
from quant.features.vol import EWMAVol, ewma_lambda


class EWMAVolTest(unittest.TestCase):
    def test_lambda_from_span(self):
        self.assertEqual(ewma_lambda(3), 0.5)  # 1 - 2/4
        self.assertAlmostEqual(ewma_lambda(32), 1 - 2 / 33, places=15)

    def test_seed_then_recursion(self):
        v = EWMAVol(span=3)
        v.update(0.01)
        v.update(-0.02)
        self.assertFalse(v.ready)
        v.update(0.03)
        self.assertTrue(v.ready)
        seed = (0.0001 + 0.0004 + 0.0009) / 3
        self.assertAlmostEqual(v.sigma_daily_raw, math.sqrt(seed), places=15)
        v.update(0.01)  # σ² = 0.5·seed + 0.5·0.0001
        expected = math.sqrt(0.5 * seed + 0.5 * 0.0001)
        self.assertAlmostEqual(v.sigma_daily_raw, expected, places=15)
        self.assertAlmostEqual(v.sigma_ann, expected * math.sqrt(252), places=14)

    def test_long_run_blend(self):
        v = EWMAVol(span=2, blend_long_run=True, long_run_window=3)
        for r in (0.01, 0.01):  # seed: σ_daily = 0.01 -> ann s1
            v.update(r)
        s1 = 0.01 * math.sqrt(252)
        self.assertAlmostEqual(v.sigma_ann, 0.7 * s1 + 0.3 * s1, places=14)
        v.update(0.04)  # λ = 1/3: σ² = (1/3)·1e-4 + (2/3)·16e-4
        s2 = math.sqrt((1 / 3) * 0.0001 + (2 / 3) * 0.0016) * math.sqrt(252)
        self.assertAlmostEqual(v.sigma_ann, 0.7 * s2 + 0.3 * (s1 + s2) / 2, places=13)

    def test_not_ready_raises(self):
        with self.assertRaises(RuntimeError):
            EWMAVol(span=5).sigma_ann


class TrendFeatureTest(unittest.TestCase):
    def test_ema(self):
        e = EMA(3)  # α = 0.5
        self.assertEqual([e.update(x) for x in (10.0, 12.0, 11.0, 15.0)], [10.0, 11.0, 11.0, 13.0])

    def test_ewmac_raw(self):
        # (11 - 10.5) / (11 · 0.01)
        self.assertAlmostEqual(ewmac_raw(11.0, 10.5, 11.0, 0.01), 0.5 / 0.11, places=12)

    def test_tsmom_raw(self):
        self.assertAlmostEqual(tsmom_raw(110.0, 100.0, 0.2), 0.5, places=12)
        self.assertAlmostEqual(tsmom_raw(90.0, 100.0, 0.25), -0.4, places=12)

    def test_scale_and_cap(self):
        self.assertEqual(scale_and_cap(2.0, 3.75), 7.5)
        self.assertEqual(scale_and_cap(10.0, 3.75), 20.0)
        self.assertEqual(scale_and_cap(-10.0, 3.75), -20.0)

    def test_combine(self):
        # mean(10, 20, -5) = 25/3; × FDM 1.2 = 10
        self.assertAlmostEqual(combine([10.0, 20.0, -5.0], [1 / 3] * 3, 1.2), 10.0, places=12)
        self.assertEqual(combine([20.0, 20.0], [0.5, 0.5], 1.5), 20.0)  # capped after the FDM

    def test_lagged(self):
        lag = Lagged(2)
        for x in (1.0, 2.0):
            lag.update(x)
        self.assertFalse(lag.ready)
        lag.update(3.0)
        self.assertTrue(lag.ready)
        self.assertEqual(lag.value_lagged(), 1.0)
        lag.update(4.0)
        self.assertEqual(lag.value_lagged(), 2.0)


if __name__ == "__main__":
    unittest.main()
