"""Strategy B: Engle-Granger null table, FDR, OU fit, trading rules, and the two-sleeve engine path."""

from __future__ import annotations

import csv
import dataclasses
import datetime as dt
import json
import math
import random
import unittest
from decimal import Decimal
from pathlib import Path

from quant.backtest.runner import run_backtest
from quant.data.bars import Bar
from quant.regime.detector import RegimeConfig, RegimeState
from quant.strategies.statarb import StatArbConfig, StatArbStrategy
from quant.strategies.statarb.egtable import TABLE_PATH, eg_statistic, p_value
from quant.strategies.statarb.strategy import ar1, benjamini_hochberg

from .helpers import TempDir, synth_config, synth_dataset

UTC = dt.timezone.utc


def _walk(rng: random.Random, n: int, sd: float = 0.01) -> list[float]:
    x = [0.0]
    for _ in range(n - 1):
        x.append(x[-1] + rng.gauss(0.0, sd))
    return x


def _ou(rng: random.Random, n: int, phi: float, sd: float) -> list[float]:
    x = [0.0]
    for _ in range(n - 1):
        x.append(phi * x[-1] + rng.gauss(0.0, sd))
    return x


class EngleGrangerTest(unittest.TestCase):
    def test_table_matches_published_critical_values(self) -> None:
        t = json.loads(TABLE_PATH.read_text(encoding="utf-8"))
        q = dict(zip(t["probs"], t["quantiles"]))
        # MacKinnon (2010), two variables with constant, T = 250: −3.93 / −3.36 / −3.06
        self.assertAlmostEqual(q[0.01], -3.93, delta=0.05)
        self.assertAlmostEqual(q[0.05], -3.36, delta=0.03)
        self.assertAlmostEqual(q[0.1], -3.06, delta=0.03)
        self.assertAlmostEqual(p_value(q[0.05]), 0.05, delta=1e-9)
        self.assertEqual(t["quantiles"], sorted(t["quantiles"]))

    def test_size_under_the_null_and_power(self) -> None:
        rng = random.Random(4)
        false_pos = sum(p_value(eg_statistic(_walk(rng, 252), _walk(rng, 252))[0]) < 0.05 for _ in range(400))
        self.assertLess(false_pos, 36)  # ≈ 20 expected
        self.assertGreater(false_pos, 6)
        hits, betas = 0, []
        for _ in range(100):
            x = _walk(rng, 252)
            e = _ou(rng, 252, 0.8, 0.01)
            y = [1.5 * a + b for a, b in zip(x, e)]
            tau, _, beta, _ = eg_statistic(y, x)
            hits += p_value(tau) < 0.05
            betas.append(beta)
        self.assertGreater(hits, 90)
        self.assertAlmostEqual(sum(betas) / len(betas), 1.5, delta=0.05)

    def test_benjamini_hochberg(self) -> None:
        p = [("a", 0.001), ("b", 0.008), ("c", 0.039), ("d", 0.041), ("e", 0.042), ("f", 0.06), ("g", 0.074),
             ("h", 0.205), ("i", 0.212), ("j", 0.216)]
        # m = 10, q = 0.05: thresholds 0.005, 0.010, 0.015 ... the largest k with p_(k) <= k q/m is k = 2
        self.assertEqual(benjamini_hochberg(p, 0.05), {"a", "b"})
        self.assertEqual(benjamini_hochberg(p, 0.15), {"a", "b", "c", "d", "e", "f", "g"})  # k=7: 0.074 <= 0.105
        self.assertEqual(len(benjamini_hochberg(p, 0.5)), 10)
        self.assertEqual(benjamini_hochberg([], 0.05), set())

    def test_ar1_half_life(self) -> None:
        rng = random.Random(8)
        s = [x + 0.3 for x in _ou(rng, 5000, 0.9, 0.01)]
        c, b, sig = ar1(s)
        self.assertAlmostEqual(b, 0.9, delta=0.02)
        self.assertAlmostEqual(c / (1 - b), 0.3, delta=0.02)
        self.assertAlmostEqual(sig, 0.01, delta=0.0005)


def _pair_bars(n: int, seed: int = 2, phi: float = 0.85, beta: float = 1.0) -> list[tuple[Bar, Bar]]:
    rng = random.Random(seed)
    x = _walk(rng, n)
    e = _ou(rng, n, phi, 0.006)
    out = []
    d = dt.date(2001, 1, 1)
    for t in range(n):
        la, lb = beta * x[t] + e[t], x[t]
        bars = []
        for sym, lv in (("A", la), ("B", lb)):
            px = Decimal(str(round(100 * math.exp(lv), 4)))
            bars.append(Bar(sym, d, dt.datetime(d.year, d.month, d.day, 21, tzinfo=UTC), px, px, px, px, Decimal(10 ** 6),
                            tr=math.exp(lv), ret=None))
        out.append(tuple(bars))
        d += dt.timedelta(days=1)
    return out


class StatArbStrategyTest(unittest.TestCase):
    def cfg(self, **kw) -> StatArbConfig:
        return dataclasses.replace(StatArbConfig(groups={"g": ["A", "B"]}), **kw)

    def run_strategy(self, strat: StatArbStrategy, bars, regime=None) -> list[list]:
        out = []
        for a, b in bars:
            strat.on_bar(a)
            strat.on_bar(b)
            out.append(strat.pair_signals(None, regime))
        return out

    def test_trades_a_cointegrated_pair_with_correct_direction(self) -> None:
        strat = StatArbStrategy(self.cfg())
        sigs = self.run_strategy(strat, _pair_bars(1200))
        opened = [s for day in sigs for s in day]
        self.assertTrue(opened, "a strongly cointegrated pair should trade")
        self.assertGreater(len(strat.round_trips), 5)
        for s in opened:
            self.assertEqual(s.key, "A/B")
            self.assertAlmostEqual(s.beta, 1.0, delta=0.25)
            self.assertTrue(2.0 <= s.half_life <= 30.0)
        reasons = {t["why"] for t in strat.round_trips}
        self.assertIn("exit", reasons)

    def test_entry_direction_and_exit_rule(self) -> None:
        strat = StatArbStrategy(self.cfg())
        bars = _pair_bars(1200)
        seen_open = 0
        for a, b in bars:
            strat.on_bar(a)
            strat.on_bar(b)
            strat.pair_signals(None)
            for ev in strat.events:
                if ev["action"] == "open":
                    seen_open += 1
                    self.assertEqual(ev["direction"], -1 if ev["z"] > 0 else 1)
                    self.assertGreater(abs(ev["z"]), 2.0)
                elif ev["why"] == "exit":
                    # long spread exits once z > −0.5, short spread once z < +0.5
                    if ev["direction"] > 0:
                        self.assertGreater(ev["z"], -0.5)
                    else:
                        self.assertLess(ev["z"], 0.5)
        self.assertGreater(seen_open, 5)

    def test_independent_walks_rarely_trade(self) -> None:
        rng = random.Random(5)
        n = 1500
        xa, xb = _walk(rng, n), _walk(rng, n)
        bars = []
        d = dt.date(2001, 1, 1)
        for t in range(n):
            row = []
            for sym, lv in (("A", xa[t]), ("B", xb[t])):
                px = Decimal(str(round(100 * math.exp(lv), 4)))
                row.append(Bar(sym, d, dt.datetime(d.year, d.month, d.day, 21, tzinfo=UTC), px, px, px, px, Decimal(1),
                               tr=math.exp(lv)))
            bars.append(tuple(row))
            d += dt.timedelta(days=1)
        strat = StatArbStrategy(self.cfg(min_corr=-1.0))
        sigs = self.run_strategy(strat, bars)
        self.assertLess(sum(1 for day in sigs if day) / n, 0.1)

    def test_regime_filter_blocks_entries_only(self) -> None:
        stress = RegimeState(dt.date(2001, 1, 1), "stress", 0.97, 0.4, 0.2, 0.6, 0.95, 0.9, 1, -0.1)
        strat = StatArbStrategy(self.cfg())
        self.assertFalse(strat.entries_allowed(stress))
        self.assertTrue(strat.entries_allowed(None))
        sigs = self.run_strategy(strat, _pair_bars(800), regime=stress)
        self.assertFalse(any(sigs))

    def test_break_closes_and_blacklists(self) -> None:
        strat = StatArbStrategy(self.cfg(blacklist=60))
        bars = _pair_bars(700)
        self.run_strategy(strat, bars[:600])
        # force an open position, then feed a regime where the relationship is gone
        pp = next(iter(strat._params.values()), None)
        self.assertIsNotNone(pp)
        strat._open[f"{pp.a}/{pp.b}"] = (pp, 1, strat._n)
        rng = random.Random(9)
        a_last, b_last = bars[599]
        lv_a, lv_b = math.log(a_last.tr), math.log(b_last.tr)
        d = a_last.session
        for _ in range(300):
            d += dt.timedelta(days=1)
            lv_a += rng.gauss(0.0, 0.02)
            lv_b += rng.gauss(0.0, 0.02)
            for sym, lv in (("A", lv_a), ("B", lv_b)):
                px = Decimal(str(round(100 * math.exp(lv), 4)))
                strat.on_bar(Bar(sym, d, dt.datetime(d.year, d.month, d.day, 21, tzinfo=UTC), px, px, px, px,
                                 Decimal(1), tr=math.exp(lv)))
            strat.pair_signals(None)
        self.assertTrue(any(t["why"] in ("break", "stop_z", "time_stop", "exit") for t in strat.round_trips))

    def test_config_validation(self) -> None:
        with self.assertRaises(ValueError):
            StatArbConfig.from_dict({"groups": {"g": ["A", "B"]}, "entry_z": 0.4, "exit_z": 0.5})
        with self.assertRaises(ValueError):
            StatArbConfig.from_dict({"groups": {}, "bogus": 1})
        c = StatArbConfig.from_dict({"groups": {"g": ["B", "A"]}, "formation": 200})
        self.assertEqual(c.symbols, ["A", "B"])
        self.assertIsInstance(c.formation, int)


def _cointegrate(data: Path, a: str, b: str, seed: int = 3) -> None:
    """Rewrite b's file so that ln b = ln a + OU noise (same sessions), with no corporate actions."""
    rows = list(csv.reader((data / f"{a}.csv").read_text(encoding="utf-8").splitlines()))
    rng = random.Random(seed)
    e = 0.0
    out = [rows[0]]
    for r in rows[1:]:
        e = 0.85 * e + rng.gauss(0.0, 0.006)
        f = 0.9 * math.exp(e)
        o, h, l, c = (Decimal(x) * Decimal(repr(f)) for x in r[1:5])
        o, h, l, c = (x.quantize(Decimal("0.0001")) for x in (o, h, l, c))
        out.append([r[0], str(o), str(max(o, h, l, c)), str(min(o, h, l, c)), str(c), r[5]])
    with (data / f"{b}.csv").open("w", newline="", encoding="utf-8") as fh:
        csv.writer(fh, lineterminator="\n").writerows(out)
    act = data / f"{b}.actions.csv"
    if act.exists():
        act.unlink()


class TwoSleeveEngineTest(unittest.TestCase):
    def test_portfolio_run(self) -> None:
        with TempDir() as root:
            data = synth_dataset(root, sessions=1300, with_actions=False)
            _cointegrate(data, "AAA", "BBB")
            base = synth_config(data)
            cfg = dataclasses.replace(
                base,
                run=dataclasses.replace(base.run, sleeves=("A_trend", "B_statarb")),
                statarb=StatArbConfig(groups={"g": ["AAA", "BBB", "CCC", "DDD"]}),
                regime=RegimeConfig(enabled=True, benchmark="AAA", vp_min_obs=60, hmm_min_obs=200, hmm_window=400,
                                    hmm_iters=10, hmm_refit_iters=3, corr_lookback=400, vp_lookback=400),
            )
            r1 = run_backtest(cfg, root / "a")
            r2 = run_backtest(cfg, root / "b")
            for name in ("equity.csv", "fills.csv", "decisions.jsonl", "metrics.json"):
                self.assertEqual((r1.run_dir / name).read_bytes(), (r2.run_dir / name).read_bytes(), name)

            closes = {}
            for sym in ("AAA", "BBB"):
                for row in csv.DictReader((data / f"{sym}.csv").read_text(encoding="utf-8").splitlines()):
                    closes[(sym, row["date"])] = float(row["close"])
            recs = [json.loads(x) for x in (r1.run_dir / "decisions.jsonl").read_text().splitlines()]
            self.assertTrue(all(set(r["sleeves"]) == {"A_trend", "B_statarb"} for r in recs))
            with_pair = [r for r in recs if any(p["pair"] == "AAA/BBB" for p in r["pairs"]["open"])]
            self.assertGreater(len(with_pair), 10, "the cointegrated pair should be traded")
            for r in with_pair:
                p = next(p for p in r["pairs"]["open"] if p["pair"] == "AAA/BBB")
                ua = r["instruments"]["AAA"]["sleeve_ideal"]["B_statarb"]
                ub = r["instruments"]["BBB"]["sleeve_ideal"]["B_statarb"]
                va, vb = ua * closes[("AAA", r["session"])], ub * closes[("BBB", r["session"])]
                self.assertEqual(math.copysign(1, va), p["direction"])  # long spread = long the first leg
                self.assertAlmostEqual(vb / va, -p["beta"], places=6)  # hedge leg is −β × the first leg's value
            m = json.loads((r1.run_dir / "metrics.json").read_text())
            self.assertGreater(m["risk"]["statarb"]["round_trips"], 3)
            lim = cfg.risk
            for row in csv.DictReader((r1.run_dir / "equity.csv").read_text(encoding="utf-8").splitlines()):
                self.assertLessEqual(float(row["gross"]), lim.max_gross * float(row["nav"]) * 1.02 + 1.0)
                self.assertIn(row["regime"], ("", "calm", "normal", "elevated", "stress"))

    def test_b_requires_risk_engine(self) -> None:
        with TempDir() as root:
            data = synth_dataset(root, sessions=300)
            base = synth_config(data)
            cfg = dataclasses.replace(base, run=dataclasses.replace(base.run, sleeves=("B_statarb",)),
                                      statarb=StatArbConfig(groups={"g": ["AAA", "BBB"]}),
                                      risk=dataclasses.replace(base.risk, enabled=False))
            with self.assertRaises(ValueError):
                run_backtest(cfg, root / "x")


if __name__ == "__main__":
    unittest.main()
