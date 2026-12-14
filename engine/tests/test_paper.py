"""Paper runtime: the daily loop, nightly parity, the shadow backtest, and the run's safety checks."""

import datetime as dt
import unittest
from decimal import Decimal

from quant.backtest.runner import run_backtest
from quant.core.hashing import hash_obj
from quant.oms.ledger import Ledger
from quant.runtime.paper import AccountHistory, AccountRow, PaperConfig, PaperError
from quant.runtime.parity import run_parity

from .helpers import TempDir
from .paper_helpers import PaperLoop


class PaperLoopTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TempDir()
        root = cls.tmp.__enter__()
        cls.loop = PaperLoop(root)
        cls.days = cls.loop.paper_days(12)
        for d in cls.days:
            cls.loop.day(d)

    @classmethod
    def tearDownClass(cls):
        cls.loop.bus.close()
        cls.tmp.__exit__(None, None, None)

    def test_orders_flow_and_reconcile(self):
        L = self.loop
        self.assertTrue(any(r.commands for r in L.results))
        for r in L.results:
            self.assertTrue(r.account["reconciled"])
            for v in r.verdicts.values():
                self.assertEqual(v, "ACKED", r.session)
        self.assertEqual(L.gw.mismatches, {})
        self.assertEqual(L.gw.halts, set())
        # every order reached the venue exactly once
        sent = [c["client_order_id"] for r in L.results for c in r.commands]
        self.assertEqual(len(sent), len(set(sent)))
        self.assertEqual(set(L.gw.broker.orders), set(sent))
        L.runner.ledger.verify_all()

    def test_parity_is_exact(self):
        rep = run_parity(self.loop.pcfg, full=True, now=self.loop.clock())
        self.assertEqual((rep["checked"], rep["identical"], rep["mismatches"]), (12, 12, []))
        self.assertEqual(rep["parity_pct"], 100.0)
        again = run_parity(self.loop.pcfg, now=self.loop.clock())
        self.assertEqual((again["checked"], again["skipped"]), (0, 12))

    def test_paper_matches_shadow_backtest(self):
        """With the simulated venue charging the backtest's cost model, the paper decisions are byte-identical
        to a plain backtest started on the same day with the same capital: the strategy code is unchanged and
        nothing in the runtime moves a number."""
        L = self.loop
        cfg = L.pcfg.strategy(start=self.days[0], end=self.days[-1])
        bt = {r["session"]: r for r in run_backtest(cfg, decide_on_last=True).result.decisions}
        for r in L.results:
            self.assertEqual(hash_obj(bt[r.session]), hash_obj(r.record), r.session)

    def test_rerun_is_idempotent(self):
        """Running decide twice on the same session sends nothing new."""
        L = self.loop
        before = len(L.gw.broker.orders)
        res = L.runner.decide()
        for _ in range(3):
            L.wait(1)
        self.assertEqual(res.session, self.days[-1])
        self.assertEqual(len(L.gw.broker.orders), before)
        self.assertEqual(res.decision_id, L.results[-1].decision_id)


class PaperSafetyTest(unittest.TestCase):
    def test_config_change_is_refused(self):
        with TempDir() as root:
            L = PaperLoop(root, sessions=600)
            L.day(L.paper_days(1)[0])
            strat = L.pcfg.strategy_config
            strat.write_text(strat.read_text(encoding="utf-8").replace("vol_target = 0.15", "vol_target = 0.20"),
                             encoding="utf-8")
            with self.assertRaisesRegex(PaperError, "strategy config changed"):
                L.runner.decide()
            L.bus.close()

    def test_onedrive_state_dir_refused(self):
        with TempDir() as root:
            p = root / "p.toml"
            p.write_text('[paper]\nstrategy_config = "x.toml"\nstate_dir = "C:/Users/me/OneDrive/paper"\n', encoding="utf-8")
            with self.assertRaisesRegex(PaperError, "OneDrive"):
                PaperConfig.load(p)

    def test_missing_day_is_derived_from_fills(self):
        d1, d2, d3 = dt.date(2026, 1, 5), dt.date(2026, 1, 6), dt.date(2026, 1, 7)
        rows = [AccountRow(d1, Decimal(1000), {"SPY": Decimal(2)})]
        fills = [{"exec_id": "e1", "session": "2026-01-06", "side": "BUY", "symbol": "SPY", "qty": "3", "px": "10",
                  "fee": "1"},
                 {"exec_id": "e2", "session": "2026-01-08", "side": "SELL", "symbol": "SPY", "qty": "1", "px": "10",
                  "fee": "1"}]
        h = AccountHistory(rows, fills)
        st = h.state_at(d3)
        self.assertEqual(st.positions, {"SPY": Decimal(5)})
        self.assertEqual(st.cash, Decimal(969))
        self.assertIn(d3, h.derived)
        self.assertEqual(h.state_at(d1).cash, Decimal(1000))
        with self.assertRaises(PaperError):
            h.state_at(dt.date(2026, 1, 2))
        del d2

    def test_ledger_chains_after_a_run(self):
        with TempDir() as root:
            L = PaperLoop(root, sessions=600)
            for d in L.paper_days(3):
                L.day(d)
            counts = Ledger(L.pcfg.state_dir / "ledger").verify_all()
            self.assertEqual(counts["decisions"], 3)
            self.assertEqual(counts["accounts"], 3)
            self.assertGreater(counts["fills"], 0)
            L.bus.close()

    def test_forecast_table_shows_each_symbol_and_filters(self):
        import contextlib
        import io

        from quant.runtime.cli_paper import print_forecasts

        with TempDir() as root:
            L = PaperLoop(root, sessions=600)
            for d in L.paper_days(1):
                L.day(d)
            record = list(Ledger(L.pcfg.state_dir / "ledger").rows("decisions"))[-1]["record"]
            L.bus.close()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            n = print_forecasts(record)
        self.assertEqual(n, len(record["instruments"]))
        for sym in record["instruments"]:
            self.assertIn(sym, out.getvalue())
        one = sorted(record["instruments"])[0]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            n = print_forecasts(record, [one.lower(), "NOT_A_SYMBOL"])
        self.assertEqual(n, 1)
        self.assertIn("NOT_A_SYMBOL not in this strategy's universe", out.getvalue())


if __name__ == "__main__":
    unittest.main()
