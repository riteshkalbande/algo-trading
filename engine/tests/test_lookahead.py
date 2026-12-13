"""Look-ahead test: randomising every bar after t must not change any decision at or before t.

The control case (also randomising t itself) must change the decision at t, so the test cannot pass
vacuously.
"""

import datetime as dt
import random
import unittest
from decimal import ROUND_HALF_EVEN, Decimal

from quant.backtest.runner import run_backtest
from quant.core.hashing import canonical_json
from quant.data.bars import Bar, MarketData, with_returns
from quant.data.loader import load_market_data

from .helpers import TempDir, synth_config, synth_dataset

CENT = Decimal("0.01")


def perturb_after(data: MarketData, t: dt.date, seed: int, inclusive: bool = False) -> MarketData:
    rng = random.Random(seed)
    bars = {}
    for sym in data.symbols:
        raw = []
        for b in data.bars[sym]:
            if b.session > t or (inclusive and b.session == t):
                c = (b.close * Decimal(str(round(0.6 + 0.8 * rng.random(), 6)))).quantize(CENT, ROUND_HALF_EVEN)
                o = (c * Decimal(str(round(0.97 + 0.06 * rng.random(), 6)))).quantize(CENT, ROUND_HALF_EVEN)
                h, l = max(o, c) + CENT, max(min(o, c) - CENT, CENT)
                raw.append(Bar(sym, b.session, b.ts, o, h, l, c, Decimal(int(1000 + 5_000_000 * rng.random()))))
            else:
                raw.append(Bar(sym, b.session, b.ts, b.open, b.high, b.low, b.close, b.volume))
        bars[sym] = with_returns(raw, data.actions.get(sym, []))
    return MarketData(data.calendar_name, bars, dict(data.actions))


class LookAheadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = TempDir()
        root = cls._tmp.__enter__()
        cls.cfg = synth_config(synth_dataset(root))
        cls.data = load_market_data(cls.cfg.data_dir, cls.cfg.universe)
        sessions = cls.data.sessions()
        cls.cutoffs = [sessions[700], sessions[1100]]
        cls.base = run_backtest(cls.cfg, None, data=cls.data).result

    @classmethod
    def tearDownClass(cls):
        cls._tmp.__exit__(None, None, None)

    @staticmethod
    def _until(rows, t, key):
        return [canonical_json(r) for r in rows if key(r) <= t]

    def test_future_randomisation_does_not_change_past_decisions(self):
        for t in self.cutoffs:
            for seed in (1, 2):
                with self.subTest(t=t, seed=seed):
                    alt = run_backtest(self.cfg, None, data=perturb_after(self.data, t, seed)).result
                    past = self._until(self.base.decisions, t, lambda r: r["session"])
                    self.assertGreater(len(past), 100)
                    self.assertEqual(past, self._until(alt.decisions, t, lambda r: r["session"]))
                    iso = t.isoformat()
                    self.assertEqual(self._until(self.base.equity, iso, lambda r: r["session"]),
                                     self._until(alt.equity, iso, lambda r: r["session"]))
                    base_fills = [f for f in self.base.fills if f.session <= t]
                    self.assertEqual(base_fills, [f for f in alt.fills if f.session <= t])
                    # and the future really did change
                    self.assertNotEqual(canonical_json(self.base.decisions[-1]), canonical_json(alt.decisions[-1]))

    def test_control_changing_bar_t_changes_decision_t(self):
        t = self.cutoffs[0]
        alt = run_backtest(self.cfg, None, data=perturb_after(self.data, t, 3, inclusive=True)).result
        before = [d for d in self.base.decisions if d["session"] < t]
        self.assertEqual([canonical_json(d) for d in before], [canonical_json(d) for d in alt.decisions if d["session"] < t])
        at_t = lambda res: next(canonical_json(d) for d in res.decisions if d["session"] == t)  # noqa: E731
        self.assertNotEqual(at_t(self.base), at_t(alt))


class LookAheadCryptoVariantsTest(unittest.TestCase):
    """The same check with every opt-in Strategy A variant on: per-rule floor, 4/16 speed, breakouts, volume thrust."""

    def test_variants_are_causal(self):
        from dataclasses import replace

        with TempDir() as root:
            cfg = synth_config(synth_dataset(root))
            trend = replace(cfg.trend, speeds=((4, 16), (8, 32), (16, 64), (32, 128)), rule_floor=True,
                            breakouts=(20, 40), thrust=True, thrust_k=1.0, thrust_m=1.0, thrust_hold=5,
                            ewmac_scalars={**cfg.trend.ewmac_scalars, "4_16": 7.5})
            cfg = replace(cfg, trend=trend)
            data = load_market_data(cfg.data_dir, cfg.universe)
            t = data.sessions()[900]
            base = run_backtest(cfg, None, data=data).result
            self.assertTrue(any(d["instruments"].get(s, {}).get("features", {}).get("thrust.active")
                                for d in base.decisions for s in d["instruments"]), "thrust never fired: test is vacuous")
            alt = run_backtest(cfg, None, data=perturb_after(data, t, 5)).result
            until = lambda rows: [canonical_json(r) for r in rows if r["session"] <= t]  # noqa: E731
            self.assertEqual(until(base.decisions), until(alt.decisions))
            self.assertNotEqual(canonical_json(base.decisions[-1]), canonical_json(alt.decisions[-1]))


if __name__ == "__main__":
    unittest.main()
