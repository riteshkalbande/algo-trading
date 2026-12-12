"""Engine accounting on a hand-made dataset: t+1 execution, Decimal cash ledger, dividends, splits."""

import datetime as dt
import math
import unittest
from decimal import Decimal

from quant.backtest.config import RunConfig
from quant.backtest.engine import BacktestEngine
from quant.data.bars import Bar, CorporateAction, MarketData, with_returns
from quant.data.calendars import XNYS
from quant.data.universe import Instrument, Universe
from quant.execution.costs import CostConfig
from quant.execution.simbroker import SimBroker
from quant.portfolio.sizing import SizingConfig
from quant.strategies.base import Forecast, Strategy

ZERO_COSTS = CostConfig(
    commission_per_share=Decimal(0), commission_min=Decimal(0), default_half_spread_bps=Decimal(0), impact_coeff=0.0,
    sec_fee_rate=Decimal(0), borrow_rate_annual=Decimal(0), margin_rate_annual=Decimal(0),
)


class FixedForecast(Strategy):
    strategy_id = "fixed"

    def __init__(self, value: float, sigma_ann: float) -> None:
        self.value, self.sigma = value, sigma_ann

    def forecasts(self, ctx):
        return {s: Forecast(s, self.value, self.sigma, self.sigma / math.sqrt(252))
                for s in ctx.view.symbols if ctx.view.latest(s) is not None}


def _bar(cal, d: dt.date, o: str, c: str) -> Bar:
    o, c = Decimal(o), Decimal(c)
    return Bar("X", d, cal.close_utc(d), o, max(o, c), min(o, c), c, Decimal(1_000_000))


class EngineAccountingTest(unittest.TestCase):
    def setUp(self):
        cal = XNYS()
        d1, d2, d3, d4 = (dt.date(2024, 1, k) for k in (2, 3, 4, 5))
        raw = [_bar(cal, d1, "100", "100"), _bar(cal, d2, "101", "102"), _bar(cal, d3, "101", "101"), _bar(cal, d4, "50.5", "51")]
        acts = [CorporateAction("X", d3, "dividend", Decimal(1)), CorporateAction("X", d4, "split", Decimal(2))]
        data = MarketData("XNYS", {"X": with_returns(raw, acts)}, {"X": acts})
        uni = Universe("t", "XNYS", "USD", (Instrument("X"),))
        sizing = SizingConfig(vol_target=0.1, idm=1.0, buffer_frac=0.0, max_gross_leverage=10.0)
        run = RunConfig("t", d1, None, Decimal(100000), "next_open", 0, None, None)
        self.broker = SimBroker(Decimal(100000), ZERO_COSTS)
        self.result = BacktestEngine(data, uni, FixedForecast(10.0, 0.2), sizing, self.broker, run).run()

    def test_orders_execute_at_next_open(self):
        f = self.result.fills
        # d1 close: 0.1·100000/(0.2·100) = 500 shares, bought at the d2 OPEN (101), not the d1 close
        self.assertEqual((f[0].session, f[0].side, f[0].qty, f[0].px), (dt.date(2024, 1, 3), "BUY", Decimal(500), Decimal(101)))
        # d2 close: NAV 100500 at 102 -> 492.6 -> 493: sell 7 at the d3 open
        self.assertEqual((f[1].session, f[1].side, f[1].qty, f[1].px), (dt.date(2024, 1, 4), "SELL", Decimal(7), Decimal(101)))
        # d3 close: NAV 100500 at 101 -> 497.5 -> 498: buy 5, which the d4 2:1 split turns into 10, at 50.5
        self.assertEqual((f[2].session, f[2].side, f[2].qty, f[2].px), (dt.date(2024, 1, 5), "BUY", Decimal(10), Decimal("50.5")))
        self.assertEqual(len(f), 3)

    def test_cash_dividends_and_split_ledger(self):
        eq = {e["session"]: e for e in self.result.equity}
        self.assertEqual(eq["2024-01-02"]["nav"], Decimal("100000"))
        self.assertEqual(eq["2024-01-03"]["cash"], Decimal("49500"))  # 100000 - 500·101
        self.assertEqual(eq["2024-01-03"]["nav"], Decimal("100500"))  # + 500·102
        self.assertEqual(eq["2024-01-04"]["dividends"], Decimal("500"))  # 500 shares × $1 on the ex-date
        self.assertEqual(eq["2024-01-04"]["cash"], Decimal("50707"))  # 49500 + 500 + 7·101
        self.assertEqual(eq["2024-01-04"]["nav"], Decimal("100500"))  # + 493·101
        self.assertEqual(self.broker.positions["X"], Decimal(996))  # 493·2 + 10
        self.assertEqual(eq["2024-01-05"]["cash"], Decimal("50202"))
        self.assertEqual(eq["2024-01-05"]["nav"], Decimal("100998"))  # + 996·51
        self.assertEqual(len(self.result.decisions), 3)  # no decision on the final session

    def test_decision_ids_link_orders(self):
        ids = {d["decision_id"] for d in self.result.decisions}
        self.assertEqual(len(ids), 3)
        self.assertTrue(all(f.client_order_id for f in self.result.fills))


if __name__ == "__main__":
    unittest.main()
