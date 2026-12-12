"""Hand-computed fixtures for position sizing, buffering and cost model v1."""

import unittest
from decimal import Decimal

from quant.execution.costs import CostConfig, holding_cost, trade_cost
from quant.portfolio.sizing import average_position, buffer_bounds, buffered_target, gross_scale, ideal_position


class SizingTest(unittest.TestCase):
    def test_average_and_ideal_position(self):
        # 0.15 · 100000 · 0.25 · 2 / (0.3 · 50) = 7500 / 15 = 500
        self.assertAlmostEqual(average_position(100000, 0.15, 0.25, 2.0, 0.3, 50.0), 500.0, places=9)
        self.assertAlmostEqual(ideal_position(6.0, 100000, 0.15, 0.25, 2.0, 0.3, 50.0), 300.0, places=9)
        self.assertAlmostEqual(ideal_position(-20.0, 100000, 0.15, 0.25, 2.0, 0.3, 50.0), -1000.0, places=9)
        # a contract multiplier divides the share count
        self.assertAlmostEqual(average_position(100000, 0.15, 0.25, 2.0, 0.3, 50.0, 10.0), 50.0, places=9)

    def test_buffer(self):
        # width = 0.1 · 500 = 50 -> [250, 350]
        self.assertEqual(buffer_bounds(300.0, 500.0, 0.1), (250, 350))
        self.assertEqual(buffered_target(200, 300.0, 500.0, 0.1), 250)  # below: trade up to the lower edge
        self.assertEqual(buffered_target(400, 300.0, 500.0, 0.1), 350)  # above: trade down to the upper edge
        self.assertEqual(buffered_target(320, 300.0, 500.0, 0.1), 320)  # inside: no trade
        self.assertEqual(buffered_target(0, -300.0, 500.0, 0.1), -250)  # shorts are symmetric

    def test_gross_scale(self):
        self.assertAlmostEqual(gross_scale([150000.0, 100000.0], 100000.0, 2.0), 0.8, places=12)
        self.assertEqual(gross_scale([50000.0], 100000.0, 2.0), 1.0)
        self.assertEqual(gross_scale([], 100000.0, 2.0), 1.0)


class CostModelTest(unittest.TestCase):
    cfg = CostConfig()

    def test_commission_schedule(self):
        c = trade_cost(self.cfg, Decimal(1000), Decimal(50), False, None, 0.0, 1e9)
        self.assertEqual(c.commission, Decimal("5.000000"))  # 0.005 × 1000
        c = trade_cost(self.cfg, Decimal(10), Decimal(50), False, None, 0.0, 1e9)
        self.assertEqual(c.commission, Decimal("1.000000"))  # minimum
        c = trade_cost(self.cfg, Decimal(1), Decimal(5), False, None, 0.0, 1e9)
        self.assertEqual(c.commission, Decimal("0.050000"))  # capped at 1 % of notional

    def test_spread_impact_and_fees(self):
        # notional 50 000; half-spread 2 bps = 10; impact 0.7 · 0.01 · √(1000/100000) · 50000 = 35; SEC 1.39 on sells
        buy = trade_cost(self.cfg, Decimal(1000), Decimal(50), False, None, 0.01, 100000.0)
        self.assertEqual(buy.spread, Decimal("10.000000"))
        self.assertEqual(buy.impact, Decimal("35.000000"))
        self.assertEqual(buy.reg_fee, Decimal("0"))
        sell = trade_cost(self.cfg, Decimal(1000), Decimal(50), True, Decimal("0.5"), 0.01, 100000.0)
        self.assertEqual(sell.spread, Decimal("2.500000"))  # instrument-specific 0.5 bps
        self.assertEqual(sell.reg_fee, Decimal("1.390000"))
        self.assertEqual(sell.total, Decimal("5") + Decimal("2.5") + Decimal("35") + Decimal("1.39"))

    def test_participation_is_capped_and_zero_adv_is_conservative(self):
        a = trade_cost(self.cfg, Decimal(1000), Decimal(50), False, None, 0.01, 10.0)
        b = trade_cost(self.cfg, Decimal(1000), Decimal(50), False, None, 0.01, 0.0)
        self.assertEqual(a.impact, Decimal("350.000000"))  # √1 · 0.7 · 0.01 · 50 000
        self.assertEqual(a.impact, b.impact)

    def test_cost_multiplier_doubles_everything(self):
        one = trade_cost(self.cfg, Decimal(1000), Decimal(50), True, None, 0.01, 100000.0)
        two = trade_cost(CostConfig(multiplier=Decimal(2)), Decimal(1000), Decimal(50), True, None, 0.01, 100000.0)
        self.assertEqual(two.total, one.total * 2)

    def test_zero_qty_costs_nothing(self):
        self.assertEqual(trade_cost(self.cfg, Decimal(0), Decimal(50), False, None, 0.01, 1e6).total, Decimal(0))

    def test_holding_costs(self):
        borrow, interest = holding_cost(self.cfg, Decimal(10000), Decimal(-10000), 365)
        self.assertEqual(borrow, Decimal("30.000000"))  # 0.30 % of short notional
        self.assertEqual(interest, Decimal("550.000000"))  # 5.5 % margin rate
        borrow, interest = holding_cost(self.cfg, Decimal(0), Decimal(10000), 3)
        self.assertEqual((borrow, interest), (Decimal("0.000000"), Decimal("0.000000")))  # cash rate 0
        credited = holding_cost(CostConfig(cash_rate_annual=Decimal("0.0365")), Decimal(0), Decimal(10000), 1)[1]
        self.assertEqual(credited, Decimal("-1.000000"))  # negative = interest received


if __name__ == "__main__":
    unittest.main()
