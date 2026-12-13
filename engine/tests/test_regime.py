"""Regime module: deterministic math, HMM fit, forward-only filtering (the M2 look-ahead exit test), labels."""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import math
import random
import statistics
import unittest
from decimal import Decimal

from quant.backtest.runner import run_backtest
from quant.core import detmath
from quant.data.bars import Bar
from quant.regime import hmm
from quant.regime.detector import RegimeConfig, RegimeDetector, _RollingPercentile

from .helpers import TempDir, synth_config, synth_dataset

D0 = dt.date(2000, 1, 3)


class DetMathTest(unittest.TestCase):
    def test_exp_log_match_libm(self) -> None:
        rng = random.Random(1)
        for _ in range(4000):
            x = rng.uniform(-700, 700)
            self.assertLessEqual(abs(detmath.exp(x) / math.exp(x) - 1.0), 5e-16, x)
            y = math.exp(rng.uniform(-700, 700))
            self.assertLessEqual(abs(detmath.log(y) - math.log(y)), 5e-16 * max(1.0, abs(math.log(y))), y)
        self.assertEqual(detmath.log(1.0), 0.0)
        self.assertEqual(detmath.exp(0.0), 1.0)

    def test_norm_cdf_and_ppf(self) -> None:
        nd = statistics.NormalDist()
        for i in range(-800, 801):
            x = i / 100
            self.assertAlmostEqual(detmath.norm_cdf(x), nd.cdf(x), delta=1e-14)
        for p in (1e-10, 1e-6, 0.001, 0.025, 0.3, 0.5, 0.7, 0.975, 0.999, 1 - 1e-9):
            self.assertAlmostEqual(detmath.norm_ppf(p), nd.inv_cdf(p), delta=1e-9)
            self.assertAlmostEqual(detmath.norm_cdf(detmath.norm_ppf(p)), p, delta=1e-12 + 1e-9 * p)
        self.assertAlmostEqual(detmath.norm_ppf(0.975), 1.959963984540054, delta=1e-12)


def _two_regime_returns(n: int, seed: int = 3) -> list[float]:
    """Calm (1 %/day) and turbulent (3 %/day) blocks of random length."""
    rng = random.Random(seed)
    out, state = [], 0
    while len(out) < n:
        for _ in range(rng.randint(40, 160)):
            out.append(rng.gauss(0.0004, 0.01 if state == 0 else 0.03))
        state = 1 - state
    return out[:n]


class HMMTest(unittest.TestCase):
    def test_fit_recovers_ordered_variances(self) -> None:
        r = _two_regime_returns(1500)
        obs = [[x] for x in r]
        p = hmm.fit(obs, k=2, iters=60)
        sd = [math.sqrt(v[0]) for v in p.vars]
        self.assertLess(sd[0], sd[1])  # state 0 = calm by construction
        self.assertAlmostEqual(sd[0], 0.01, delta=0.002)
        self.assertAlmostEqual(sd[1], 0.03, delta=0.005)
        for i in range(2):
            self.assertGreater(p.trans[i][i], 0.95)
            self.assertAlmostEqual(sum(p.trans[i]), 1.0, places=12)

    def test_forward_filter_is_causal(self) -> None:
        r = _two_regime_returns(800, seed=5)
        obs = [[x] for x in r]
        p = hmm.fit(obs, k=2, iters=30)
        full = hmm.forward_filter(obs, p)
        for t in (10, 200, 555):
            self.assertEqual(hmm.forward_filter(obs[: t + 1], p), full[: t + 1])
        # the one-step update is the same recursion
        prev = full[300]
        self.assertEqual(hmm.filter_step(prev, obs[301], p), full[301])

    def test_fit_is_deterministic(self) -> None:
        obs = [[x] for x in _two_regime_returns(600, seed=9)]
        self.assertEqual(hmm.fit(obs, 2, 20), hmm.fit(obs, 2, 20))


def _bars(n: int, seed: int = 11) -> list[list[Bar]]:
    """Sessions of bars for a benchmark and three correlated assets with a turbulent middle section."""
    rng = random.Random(seed)
    tr = {s: 1.0 for s in ("BEN", "X1", "X2", "X3")}
    out = []
    d = D0
    for t in range(n):
        vol = 0.03 if n // 3 < t < n // 2 else 0.008
        common = rng.gauss(0.0, vol)
        day = []
        for s in sorted(tr):
            ret = common + rng.gauss(0.0, vol * 0.7) if s != "BEN" else common
            tr[s] *= 1.0 + ret
            px = Decimal(str(round(100 * tr[s], 4)))
            day.append(Bar(s, d, dt.datetime(d.year, d.month, d.day, 21, tzinfo=dt.timezone.utc), px, px, px, px,
                           Decimal(1000), ret=ret if t else None, tr=tr[s]))
        out.append(day)
        d += dt.timedelta(days=1)
    return out


SMALL = RegimeConfig(enabled=True, vol_window=20, vp_lookback=400, vp_min_obs=60, breadth_ma=50, corr_window=30,
                     corr_lookback=400, hmm_min_obs=150, hmm_window=300, hmm_refit=40, hmm_iters=20, hmm_refit_iters=5)


def _run_detector(days: list[list[Bar]], cfg: RegimeConfig = SMALL) -> list:
    det = RegimeDetector(cfg, "BEN", ["BEN", "X1", "X2", "X3"])
    states = []
    for day in days:
        for b in day:
            det.on_bar(b)
        states.append(det.end_session(day[0].session))
    return states


class RegimeDetectorTest(unittest.TestCase):
    def test_no_look_ahead(self) -> None:
        """M2 exit criterion: removing every bar after session t leaves all states up to t unchanged, including
        across HMM refits (each refit uses only the trailing window available at the time)."""
        days = _bars(700)
        full = _run_detector(days)
        self.assertIsNotNone(full[-1].hmm_p_stress)
        for t in (149, 150, 151, 233, 389, 512):
            trunc = _run_detector(days[: t + 1])
            self.assertEqual(trunc, full[: t + 1], f"state differs at or before t={t}")

    def test_future_shock_does_not_move_the_past(self) -> None:
        days = _bars(500)
        base = _run_detector(days)
        shocked = [list(d) for d in days]
        for k in range(400, 500):  # a crash after t = 399
            shocked[k] = [dataclasses.replace(b, ret=-0.2, tr=b.tr * 0.5 ** (k - 399)) for b in shocked[k]]
        self.assertEqual(_run_detector(shocked)[:400], base[:400])

    def test_turbulence_is_labelled(self) -> None:
        days = _bars(900)
        states = _run_detector(days)
        mid = [s.label for s in states[330:450]]
        late = [s.label for s in states[700:]]
        self.assertGreater(sum(x in ("elevated", "stress") for x in mid) / len(mid), 0.7)
        self.assertLess(sum(x == "stress" for x in late) / len(late), 0.1)
        # HMM probabilities are proper probabilities
        for s in states:
            if s.hmm_p_stress is not None:
                self.assertTrue(0.0 <= s.hmm_p_stress <= 1.0)

    def test_hysteresis(self) -> None:
        det = RegimeDetector(dataclasses.replace(SMALL, hysteresis=3), "BEN", ["BEN"])
        seq = lambda ps: [det._confirm([1 - p, p]) for p in ps]  # noqa: E731
        # first filtered value sets the state; then 3 consecutive sessions above 0.7 are needed to switch
        self.assertEqual(seq([0.1, 0.9, 0.9, 0.6, 0.9, 0.9, 0.9]), [0, 0, 0, 0, 0, 0, 1])
        self.assertEqual(seq([0.2, 0.2, 0.25]), [1, 1, 0])
        self.assertEqual(seq([0.5, 0.95, 0.95, 0.95]), [0, 0, 0, 1])  # 0.5 is not > 0.7: no switch

    def test_rolling_percentile(self) -> None:
        rp = _RollingPercentile(3)
        self.assertEqual([rp.push(x) for x in (5, 1, 3, 4, 0, 9)], [1.0, 0.5, 2 / 3, 1.0, 1 / 3, 1.0])

    def test_config_validation(self) -> None:
        with self.assertRaises(ValueError):
            RegimeConfig.from_dict({"vp_elevated": 0.95, "vp_extreme": 0.9})
        with self.assertRaises(ValueError):
            RegimeConfig.from_dict({"nope": 1})
        self.assertEqual(RegimeConfig().multiplier("stress", "A_trend"), 1.0)
        self.assertEqual(RegimeConfig().multiplier("stress", "B_statarb"), 0.25)


def _fingerprint(run_dir) -> str:
    h = hashlib.sha256()
    for name in ("equity.csv", "fills.csv", "decisions.jsonl", "metrics.json"):
        h.update((run_dir / name).read_bytes())
    return h.hexdigest()


class RegimeEngineTest(unittest.TestCase):
    def test_engine_regime_is_causal_and_does_not_move_trend(self) -> None:
        """With the regime on, Strategy A's book is unchanged (A is never throttled) and the regime column for a run
        ending at T equals the full run's column up to T."""
        import csv
        with TempDir() as root:
            data = synth_dataset(root)
            base = synth_config(data)
            on = dataclasses.replace(base, regime=dataclasses.replace(SMALL, benchmark="AAA"))
            r_off = run_backtest(base, root / "off")
            r_on = run_backtest(on, root / "on")
            fills_off = (r_off.run_dir / "fills.csv").read_text()
            self.assertEqual((r_on.run_dir / "fills.csv").read_text(), fills_off)
            eq_on = list(csv.DictReader((r_on.run_dir / "equity.csv").read_text(encoding="utf-8").splitlines()))
            self.assertIn("regime", eq_on[0])
            cut = dt.date.fromisoformat(eq_on[900]["session"])
            short = dataclasses.replace(on, run=dataclasses.replace(on.run, end=cut))
            r_short = run_backtest(short, root / "short")
            eq_short = list(csv.DictReader((r_short.run_dir / "equity.csv").read_text(encoding="utf-8").splitlines()))
            self.assertEqual([r["regime"] for r in eq_short], [r["regime"] for r in eq_on[: len(eq_short)]])
            self.assertTrue({"calm", "normal"} & {r["regime"] for r in eq_on})


if __name__ == "__main__":
    unittest.main()
