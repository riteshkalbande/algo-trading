"""Strategy H: hurdle maths, the Indian tax ledger, and engine behaviour (causal, trades only on signals)."""

import datetime as dt
import math
import unittest
from pathlib import Path
from types import SimpleNamespace

from quant.backtest.config import load_config
from quant.backtest.runner import run_backtest
from quant.backtest.tax import TaxConfig, after_tax, fy, realised, year_tax
from quant.core.hashing import canonical_json
from quant.data.loader import load_market_data
from quant.strategies.horizon import expected_positive_part, fire, tax_drag

from .helpers import SYNTH_CONFIG, TempDir, synth_dataset
from .test_lookahead import perturb_after

D = dt.date


class HurdleMathTest(unittest.TestCase):
    def test_expected_positive_part(self):
        self.assertAlmostEqual(expected_positive_part(0.0, 1.0), 1.0 / math.sqrt(2.0 * math.pi), places=9)
        self.assertEqual(expected_positive_part(0.05, 0.0), 0.05)
        self.assertEqual(expected_positive_part(-0.05, 0.0), 0.0)
        self.assertAlmostEqual(expected_positive_part(10.0, 1.0), 10.0, places=6)  # deep in the money: ≈ the mean

    def test_owner_example_is_skipped(self):
        # a predicted 0.15 % move on an asset with 0.20 % round-trip costs is not traded, with or without tax
        for regime in ("none", "equity_in", "crypto_in"):
            self.assertEqual(fire(0.0015, 0.01, 0.0020, 1.0, regime), 0)
        self.assertEqual(fire(0.0030, 0.01, 0.0020, 1.0, "none"), 1)

    def test_tax_makes_the_hurdle_stricter(self):
        # 0.25 % expected, 0.20 % costs: clears pre-tax, but 20.8 % STCG leaves 0.198 % -> skip
        self.assertEqual(fire(0.0025, 0.01, 0.0020, 1.0, "none"), 1)
        self.assertEqual(fire(0.0025, 0.01, 0.0020, 1.0, "equity_in"), 0)
        # no loss set-off taxes the gross upside: the drag exceeds the set-off drag at the same mean
        self.assertGreater(tax_drag(0.01, 0.05, "crypto_in"), tax_drag(0.01, 0.05, "foreign_in"))
        self.assertEqual(fire(0.03, 0.05, 0.0087, 1.0, "foreign_in"), 1)

    def test_exit_and_no_hurdle(self):
        self.assertEqual(fire(-0.0030, 0.01, 0.0020, 1.0, "crypto_in"), -1)
        self.assertEqual(fire(-0.0010, 0.01, 0.0020, 1.0, "crypto_in"), 0)  # small expected loss: not worth the trip
        self.assertEqual(fire(0.0001, 0.01, 0.0020, 0.0, "crypto_in"), 1)  # m = 0: any sign
        self.assertEqual(fire(-0.0001, 0.01, 0.0020, 0.0, "crypto_in"), -1)


class TaxLedgerTest(unittest.TestCase):
    def test_financial_year(self):
        self.assertEqual(fy(D(2024, 3, 31)), 2023)
        self.assertEqual(fy(D(2024, 4, 1)), 2024)

    def test_crypto_no_set_off(self):
        trades = [(D(2023, 5, 1), "BTC", "BUY", 2.0, 100.0, 0.0),
                  (D(2023, 6, 1), "BTC", "SELL", 1.0, 150.0, 0.0),  # +50
                  (D(2023, 7, 1), "BTC", "SELL", 1.0, 50.0, 0.0)]  # -50, cannot be set off
        self.assertAlmostEqual(year_tax(realised(trades), "crypto_in", {}, 0.0), 0.312 * 50.0)

    def test_equity_set_off_exemption_and_carry(self):
        trades = [(D(2022, 1, 1), "A", "BUY", 1.0, 100_000.0, 0.0),
                  (D(2023, 6, 1), "A", "SELL", 1.0, 400_000.0, 0.0),  # LT +300k
                  (D(2023, 5, 1), "B", "BUY", 1.0, 1000.0, 0.0)]
        trades.sort(key=lambda t: t[0])
        recs = realised(trades)
        self.assertAlmostEqual(year_tax(recs, "equity_in", {}, 125_000.0), 0.13 * (300_000.0 - 125_000.0))
        # ST loss offsets LT gain; LT loss does not offset ST gain and is carried forward
        st_loss_lt_gain = [(D(2024, 5, 1), 0, -50_000.0, 30), (D(2024, 6, 1), 1, 200_000.0, 400)]
        self.assertAlmostEqual(year_tax(st_loss_lt_gain, "equity_in", {}, 125_000.0), 0.13 * 25_000.0)
        carry: dict = {}
        lt_loss_st_gain = [(D(2024, 5, 1), 0, 10_000.0, 30), (D(2024, 6, 1), 1, -8_000.0, 400)]
        self.assertAlmostEqual(year_tax(lt_loss_st_gain, "equity_in", carry, 0.0), 0.208 * 10_000.0)
        self.assertAlmostEqual(carry["lt"], 8_000.0)
        next_year = [(D(2025, 6, 1), 0, 20_000.0, 500)]
        self.assertAlmostEqual(year_tax(next_year, "equity_in", carry, 0.0), 0.13 * 12_000.0)

    def test_after_tax_settles_at_year_end_and_on_liquidation(self):
        Fill = lambda d, side, qty, px: SimpleNamespace(session=d, symbol="BTC", side=side, qty=qty, px=px,  # noqa: E731
                                                       cost=SimpleNamespace(total=0.0))
        fills = [Fill(D(2023, 5, 1), "BUY", 1.0, 100.0), Fill(D(2023, 6, 1), "SELL", 1.0, 200.0),
                 Fill(D(2023, 7, 1), "BUY", 1.0, 200.0)]
        equity = [{"session": D(2023, 5, 1), "nav": 1000.0}, {"session": D(2024, 3, 29), "nav": 1100.0},
                  {"session": D(2024, 4, 1), "nav": 1100.0}, {"session": D(2024, 6, 1), "nav": 1300.0}]
        out = after_tax(equity, fills, {"BTC": 400.0}, TaxConfig("crypto_in"), 365)
        tax_y1 = 0.312 * 100.0  # paid on 2024-04-01
        factor = 1.0 - tax_y1 / 1100.0
        self.assertAlmostEqual(out["tax_paid"], round(tax_y1, 2), places=2)
        self.assertAlmostEqual(out["final_after_tax_held"], round(1300.0 * factor, 2), places=2)
        liq = 0.312 * 200.0  # the open lot bought at 200, sold at the last close 400
        self.assertAlmostEqual(out["final_after_tax_liquidated"], round((1300.0 - liq) * factor, 2), places=2)


def _h_config(root: Path, data_dir: Path, mult: float = 1.0) -> Path:
    text = SYNTH_CONFIG.read_text(encoding="utf-8")
    uni = (SYNTH_CONFIG.parent / "universe_synthetic.toml").as_posix()
    text = text.replace('universe = "universe_synthetic.toml"', f'universe = "{uni}"')
    text = text.replace('data_dir = "../../data/synthetic"', f'data_dir = "{data_dir.as_posix()}"')
    text = text.replace('start = "2001-03-01"', 'start = "2002-07-01"\nsleeves = ["H_horizon"]')
    text = text.replace("[sizing]\n", f'[strategy.horizon]\ntrain_end = "2002-06-28"\nhurdle_mult = {mult}\n\n'
                                      '[tax]\nregime = "equity_in"\n\n[sizing]\nmax_gross_leverage = 1.0\nallow_short = false\n', 1)
    path = root / f"h_{mult}.toml"
    path.write_text(text.replace("enabled = true", "enabled = false", 1), encoding="utf-8")
    return path


class HorizonEngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = TempDir()
        root = cls._tmp.__enter__()
        cls.data_dir = synth_dataset(root, sessions=1800)
        cls.root = root
        cls.cfg = load_config(_h_config(root, cls.data_dir))
        cls.data = load_market_data(cls.cfg.data_dir, cls.cfg.universe)
        cls.base = run_backtest(cls.cfg, None, data=cls.data)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.__exit__(None, None, None)

    def test_trades_only_on_signals_within_slots(self):
        res = self.base.result
        self.assertGreater(len(res.fills), 0)
        traded = {(f.session, f.symbol) for f in res.fills}
        acted = set()
        decisions = res.decisions
        for d in decisions:
            gross = 0.0
            for sym, ins in d["instruments"].items():
                f = ins["features"]
                self.assertLessEqual(f["hz.slot"], 0.98 / 6 + 1e-12)
                if f["hz.action"] != 0.0:
                    acted.add((d["session"], sym))
                else:
                    self.assertEqual(ins["order_qty"], 0)  # hold: never rebalanced
        # every fill comes from an action decided on the previous session
        sessions = [d["session"] for d in decisions]
        nxt = {a: b for a, b in zip(sessions, sessions[1:])}
        self.assertEqual(traded, {(nxt[s], sym) for s, sym in acted if s in nxt})
        self.assertIn("after_tax", self.base.metrics)
        self.assertIn("buy_and_hold", self.base.metrics)

    def test_causal(self):
        t = self.data.sessions()[1300]
        alt = run_backtest(self.cfg, None, data=perturb_after(self.data, t, 11)).result
        until = lambda rows: [canonical_json(r) for r in rows if r["session"] <= t]  # noqa: E731
        self.assertEqual(until(self.base.result.decisions), until(alt.decisions))
        self.assertNotEqual(canonical_json(self.base.result.decisions[-1]), canonical_json(alt.decisions[-1]))

    def test_higher_hurdle_trades_less(self):
        strict = run_backtest(load_config(_h_config(self.root, self.data_dir, 3.0)), None, data=self.data).result
        loose = run_backtest(load_config(_h_config(self.root, self.data_dir, 0.0)), None, data=self.data).result
        self.assertLessEqual(len(strict.fills), len(self.base.result.fills))
        self.assertLess(len(self.base.result.fills), len(loose.fills))

    def test_train_end_must_precede_start(self):
        bad = _h_config(self.root, self.data_dir)
        bad.write_text(bad.read_text(encoding="utf-8").replace('train_end = "2002-06-28"', 'train_end = "2003-01-01"'),
                       encoding="utf-8")
        with self.assertRaises(ValueError):
            run_backtest(load_config(bad), None, data=self.data)


if __name__ == "__main__":
    unittest.main()
