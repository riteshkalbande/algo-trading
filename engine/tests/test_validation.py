"""Validation suite: Sharpe statistics, purged CV, CPCV, CSCV-PBO, walk-forward, and the promotion pipeline."""

from __future__ import annotations

import math
import random
import unittest

from quant.backtest.runner import count_trials
from quant.validation import cv
from quant.validation.promote import validate, write_report
from quant.validation.stats import deflated_sharpe, expected_max_sharpe, moments, psr, sharpe, sharpe_from_sums, t_stat

from .helpers import SYNTH_CONFIG, TempDir, synth_dataset


def _noise(rng: random.Random, n: int, mu: float = 0.0, sd: float = 0.01) -> list[float]:
    return [rng.gauss(mu, sd) for _ in range(n)]


class StatsTest(unittest.TestCase):
    def test_moments_and_sharpe(self) -> None:
        m, sd, sk, ku = moments([1.0, 2.0, 3.0, 4.0, 10.0])
        self.assertAlmostEqual(m, 4.0)
        self.assertAlmostEqual(sd, math.sqrt(12.5))
        self.assertGreater(sk, 0.0)
        rng = random.Random(1)
        x = _noise(rng, 20000)
        _, _, sk, ku = moments(x)
        self.assertAlmostEqual(sk, 0.0, delta=0.05)
        self.assertAlmostEqual(ku, 3.0, delta=0.1)
        self.assertAlmostEqual(sharpe(x), sharpe_from_sums(sum(x), sum(v * v for v in x), len(x)), places=10)
        self.assertAlmostEqual(t_stat(x), sharpe(x) * math.sqrt(len(x)))

    def test_psr_and_expected_max(self) -> None:
        self.assertAlmostEqual(psr(0.05, 0.05, 1000, 0.0, 3.0), 0.5, places=12)
        self.assertGreater(psr(0.1, 0.0, 1000, 0.0, 3.0), 0.99)
        # negative skew and fat tails widen the Sharpe estimate's error: lower PSR
        self.assertLess(psr(0.05, 0.0, 500, -2.0, 15.0), psr(0.05, 0.0, 500, 0.0, 3.0))
        self.assertAlmostEqual(expected_max_sharpe(1000, 1.0), 3.2533, delta=0.002)  # Bailey & López de Prado
        self.assertEqual(expected_max_sharpe(1, 1.0), 0.0)

    def test_dsr_deflates_with_trials(self) -> None:
        rng = random.Random(2)
        x = _noise(rng, 2500, mu=0.0004)  # ~0.6 annualised
        one = deflated_sharpe(x, 1, [])
        many = deflated_sharpe(x, 500, [])
        self.assertAlmostEqual(one["dsr"], one["psr_zero"])
        self.assertLess(many["dsr"], one["dsr"])
        self.assertGreater(many["sr_benchmark"], 0.0)
        strong = deflated_sharpe(_noise(rng, 2500, mu=0.002), 500, [])
        self.assertGreater(strong["dsr"], 0.99)


class CrossValidationTest(unittest.TestCase):
    def test_train_rows_purge_and_embargo(self) -> None:
        rows = cv.train_rows(100, [(40, 50)], purge=5, embargo=3)
        self.assertEqual(set(range(100)) - set(rows), set(range(35, 53)))
        folds = cv.purged_kfold(100, 5, purge=2, embargo=2)
        self.assertEqual(len(folds), 5)
        for tr, te in folds:
            self.assertFalse(set(tr) & set(te))
            for t in te:
                self.assertNotIn(t - 1, tr if t == te[0] else [])

    def test_cpcv_paths_cover_history(self) -> None:
        rng = random.Random(3)
        m = [_noise(rng, 1000) for _ in range(4)]
        res = cv.cpcv(m, n_groups=6, k_test=2, purge=5, embargo=5)
        self.assertEqual(res["n_splits"], 15)
        self.assertEqual(len(res["paths"]), 5)  # k/N · C(N,k)
        self.assertEqual(sum(res["selected_counts"]), 15)

    def test_cpcv_and_walk_forward_find_a_real_edge(self) -> None:
        rng = random.Random(4)
        m = [_noise(rng, 3000) for _ in range(5)]
        m.append(_noise(rng, 3000, mu=0.0015))
        res = cv.cpcv(m, 10, 2, purge=21, embargo=30)
        self.assertTrue(all(p["sharpe"] > 0 for p in res["paths"]))
        self.assertEqual(max(range(6), key=lambda j: res["selected_counts"][j]), 5)
        wf = cv.walk_forward(m, 750, 125)
        self.assertEqual(wf["steps"], math.ceil((3000 - 750) / 125))
        self.assertGreater(wf["oos_sharpe"], 0.0)
        self.assertEqual(len(wf["oos_returns"]), 3000 - 750)

    def test_pbo_noise_vs_signal(self) -> None:
        rng = random.Random(5)
        noise = [_noise(rng, 1600) for _ in range(8)]
        p_noise = cv.pbo_cscv(noise, 16)["pbo"]
        self.assertGreater(p_noise, 0.25)
        self.assertLess(p_noise, 0.8)
        sig = [_noise(rng, 1600) for _ in range(7)] + [_noise(rng, 1600, mu=0.002)]
        res = cv.pbo_cscv(sig, 16)
        self.assertEqual(res["n_combinations"], 12870)
        self.assertLess(res["pbo"], 0.05)


class PromotionTest(unittest.TestCase):
    def test_promotion_report_on_synthetic_trend(self) -> None:
        with TempDir() as root:
            data = synth_dataset(root, sessions=1100)
            out = root / "results"
            out.mkdir()
            rep = validate(SYNTH_CONFIG, out, log=lambda *_: None, overrides={"data_dir": str(data)})
            self.assertEqual(set(rep["gates"]), {"1_hypothesis", "2_in_sample", "3_cpcv", "4_walk_forward", "5_overfitting",
                                                 "6_robustness", "7_paper", "8_canary"})
            self.assertEqual(len(rep["variants"]), 11)  # base + 5 parameters x 2
            for g in list(rep["gates"].values())[:6]:
                self.assertIn(g["status"], ("PASS", "FAIL"))
            self.assertEqual(rep["gates"]["5_overfitting"]["n_trials"], 12)  # 11 variants + the 2x-cost run
            snap = rep["data_snapshot_hash"]
            self.assertEqual(count_trials(out, snap), 12)
            passed = all(rep["gates"][k]["status"] == "PASS" for k in rep["gate_rules"])
            self.assertEqual(rep["decision"].startswith("PROMOTE"), passed)
            md = write_report(rep, root / "report")
            text = md.read_text(encoding="utf-8")
            self.assertIn("| 5 | DSR / PBO |", text)
            # re-running adds no trials: the same configurations are counted once
            validate(SYNTH_CONFIG, out, log=lambda *_: None, overrides={"data_dir": str(data)})
            self.assertEqual(count_trials(out, snap), 12)


if __name__ == "__main__":
    unittest.main()
