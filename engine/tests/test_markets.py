"""NSE and crypto support: calendars, annualisation, fee schedules, TDS and fractional lots."""

import datetime as dt
import math
import unittest
from decimal import Decimal

from quant.backtest.config import RunConfig
from quant.backtest.engine import BacktestEngine
from quant.backtest.metrics import summarize
from quant.data.bars import Bar, MarketData, with_returns
from quant.data.calendars import XNSE, AlwaysOpen, get_calendar
from quant.data.loader import load_market_data
from quant.data.universe import Instrument, Universe
from quant.execution.costs import CostConfig, tds_withheld, trade_cost
from quant.execution.simbroker import Order, SimBroker
from quant.features.vol import EWMAVol
from quant.portfolio.sizing import SizingConfig

from .helpers import TempDir
from .test_engine import ZERO_COSTS, FixedForecast

UTC = dt.timezone.utc
NSE = CostConfig(schedule="nse_equity_delivery")
CRYPTO = CostConfig(schedule="crypto_spot")
EQUITY_ETF = {"stt_buy_rate": Decimal("0"), "stt_sell_rate": Decimal("0.00001")}


class CalendarTest(unittest.TestCase):
    def test_xnse_times_are_ist_without_dst(self):
        cal = XNSE()
        for d in (dt.date(2024, 1, 2), dt.date(2024, 7, 2)):
            self.assertEqual(cal.open_utc(d), dt.datetime(d.year, d.month, d.day, 3, 45, tzinfo=UTC))
            self.assertEqual(cal.close_utc(d), dt.datetime(d.year, d.month, d.day, 10, 0, tzinfo=UTC))
        self.assertFalse(cal.is_session(dt.date(2024, 11, 3)))  # Sunday (a Muhurat date in some years) is dropped
        self.assertFalse(cal.rules_complete)

    def test_xnse_holiday_list(self):
        cal = get_calendar("XNSE", frozenset({dt.date(2024, 1, 26)}))
        self.assertFalse(cal.is_session(dt.date(2024, 1, 26)))
        self.assertTrue(cal.rules_complete)
        with self.assertRaises(ValueError):
            get_calendar("XNYS", frozenset({dt.date(2024, 1, 26)}))

    def test_periods_per_year(self):
        self.assertEqual(get_calendar("XNYS").periods_per_year, 252)
        self.assertEqual(get_calendar("XNSE").periods_per_year, 252)
        self.assertEqual(AlwaysOpen().periods_per_year, 365)
        self.assertTrue(AlwaysOpen().is_session(dt.date(2024, 1, 6)))  # Saturday

    def test_xnse_gaps_are_judged_against_other_instruments(self):
        uni = Universe("n", "XNSE", "INR", (Instrument("A"), Instrument("B")))
        head = "date,open,high,low,close,volume\n"
        row = lambda d: f"{d},10,11,9,10,100\n"  # noqa: E731
        with TempDir() as d:
            # 2024-01-26 (Republic Day) missing for both: a holiday, not a gap. 2024-01-25 missing only for B: a gap.
            (d / "A.csv").write_text(head + "".join(row(x) for x in ("2024-01-24", "2024-01-25", "2024-01-29")), encoding="utf-8")
            (d / "B.csv").write_text(head + "".join(row(x) for x in ("2024-01-24", "2024-01-29")), encoding="utf-8")
            issues = load_market_data(d, uni).issues
        self.assertEqual(issues, ["B: 1 missing sessions (first 2024-01-25)"])


class AnnualisationTest(unittest.TestCase):
    def test_ewma_vol_uses_365_for_crypto(self):
        v = EWMAVol(span=2, periods_per_year=365)
        v.update(0.02)
        v.update(0.02)
        self.assertAlmostEqual(v.sigma_ann, 0.02 * math.sqrt(365), places=14)
        self.assertAlmostEqual(v.sigma_daily, 0.02, places=15)

    def test_metrics_annualise_with_periods(self):
        navs = [100.0, 101.0, 100.5, 102.0, 101.0, 103.0]
        eq = [{"session": f"2024-01-0{i + 1}", "nav": Decimal(str(x)), "gross": Decimal(0), "traded": Decimal(0),
               "trade_costs": Decimal(0), "holding_costs": Decimal(0)} for i, x in enumerate(navs)]
        m252 = summarize(eq, periods_per_year=252)
        m365 = summarize(eq, periods_per_year=365, calendar="24x7")
        self.assertAlmostEqual(m365["sharpe"] / m252["sharpe"], math.sqrt(365 / 252), places=6)
        self.assertAlmostEqual(m252["years"] / m365["years"], 365 / 252, places=2)  # years is rounded to 4 dp


class NseFeeTest(unittest.TestCase):
    def test_equity_etf_buy(self):
        c = trade_cost(NSE, Decimal(400), Decimal(250), False, Decimal(0), 0.0, 1e9, EQUITY_ETF)  # ₹1,00,000
        # exchange 0.00297 % = 2.97; SEBI 0.10; stamp 0.015 % = 15; GST 18 % of (0 + 2.97 + 0.10) = 0.5526; no STT on buys
        self.assertEqual(c.commission, Decimal("2.970000"))
        self.assertEqual(c.reg_fee, Decimal("15.652600"))

    def test_equity_etf_sell(self):
        c = trade_cost(NSE, Decimal(400), Decimal(250), True, Decimal(0), 0.0, 1e9, EQUITY_ETF)
        # DP 15.93 + exchange 2.97; STT 0.001 % = 1.00; SEBI 0.10; GST 0.5526
        self.assertEqual(c.commission, Decimal("18.900000"))
        self.assertEqual(c.reg_fee, Decimal("1.652600"))

    def test_shares_pay_full_stt_and_brokerage_is_capped(self):
        c = trade_cost(NSE, Decimal(400), Decimal(250), False, Decimal(0), 0.0, 1e9)
        self.assertEqual(c.reg_fee, Decimal("115.652600"))  # + 0.1 % STT on the buy
        capped = CostConfig(schedule="nse_equity_delivery", brokerage_rate=Decimal("0.0003"))
        c = trade_cost(capped, Decimal(4000), Decimal(250), False, Decimal(0), 0.0, 1e9, EQUITY_ETF)  # ₹10 lakh
        self.assertEqual(c.commission, Decimal("20") + Decimal("29.7"))  # brokerage capped at ₹20 + exchange

    def test_overrides_are_whitelisted_and_keys_are_schedule_specific(self):
        with self.assertRaises(ValueError):
            trade_cost(NSE, Decimal(1), Decimal(1), False, None, 0.0, 1.0, {"gst_rate": Decimal(0)})
        with self.assertRaises(ValueError):
            CostConfig.from_dict({"schedule": "crypto_spot", "commission_per_share": "0.01"})


class CryptoFeeTest(unittest.TestCase):
    def test_fee_gst_and_tds_treatments(self):
        sell = trade_cost(CRYPTO, Decimal("0.5"), Decimal(200000), True, Decimal(0), 0.0, 1e9, None, tds_applies=True)
        self.assertEqual((sell.commission, sell.reg_fee), (Decimal("200.000000"), Decimal("36.000000")))  # 0.2 % + 18 % GST
        self.assertEqual(tds_withheld(CRYPTO, Decimal(100000), True, True), Decimal("1000.000000"))
        self.assertEqual(tds_withheld(CRYPTO, Decimal(100000), False, True), Decimal(0))  # buys: none
        as_cost = CostConfig(schedule="crypto_spot", tds_treatment="cost")
        c = trade_cost(as_cost, Decimal("0.5"), Decimal(200000), True, Decimal(0), 0.0, 1e9, None, tds_applies=True)
        self.assertEqual(c.reg_fee, Decimal("1036.000000"))
        self.assertEqual(tds_withheld(as_cost, Decimal(100000), True, True), Decimal(0))

    def test_tds_effective_date(self):
        self.assertFalse(CRYPTO.tds_applies(dt.date(2022, 6, 30)))
        self.assertTrue(CRYPTO.tds_applies(dt.date(2022, 7, 1)))
        self.assertFalse(CostConfig().tds_applies(dt.date(2024, 1, 1)))  # US schedule never

    def test_receivable_lifecycle(self):
        zero_fee = CostConfig(schedule="crypto_spot", taker_fee_rate=Decimal(0), gst_rate=Decimal(0), default_half_spread_bps=Decimal(0),
                              impact_coeff=0.0)
        b = SimBroker(Decimal(1000000), zero_fee)
        b.positions["BTC"] = Decimal(1)
        ts = dt.datetime(2023, 1, 10, tzinfo=UTC)
        bar = Bar("BTC", dt.date(2023, 1, 10), ts, *(Decimal(100000),) * 4, Decimal(1))
        b.submit(Order("x", "d", "s", "BTC", "SELL", Decimal(1), "MARKET_ON_OPEN", 0.0, 1e9, None, ts))
        b.fill_pending("MARKET_ON_OPEN", dt.date(2023, 1, 10), {"BTC": bar}, ts)
        self.assertEqual(b.cash, Decimal("1099000.000000"))  # +100000 sale - 1000 TDS
        self.assertEqual(b.tds_receivable, {2023: Decimal("1000.000000")})  # FY 2022-23
        self.assertEqual(b.nav({}), Decimal("1100000.000000"))  # receivable is still the investor's
        self.assertEqual(b.refund_tds(dt.date(2023, 9, 30)), Decimal(0))
        self.assertEqual(b.refund_tds(dt.date(2023, 10, 1)), Decimal("1000.000000"))
        self.assertEqual(b.cash, Decimal("1100000.000000"))
        self.assertEqual(b.totals["tds_withheld"], b.totals["tds_refunded"])


class FractionalLotTest(unittest.TestCase):
    def test_crypto_targets_are_lot_multiples_on_a_24x7_calendar(self):
        cal = AlwaysOpen()
        days = [dt.date(2024, 1, 5) + dt.timedelta(days=k) for k in range(4)]  # Fri..Mon, weekend included
        raw = [Bar("BTC", d, cal.close_utc(d), Decimal(30000), Decimal(30000), Decimal(30000), Decimal(30000), Decimal(1e9))
               for d in days]
        data = MarketData("24x7", {"BTC": with_returns(raw, [])})
        uni = Universe("c", "24x7", "USD", (Instrument("BTC", lot_size=Decimal("0.001")),), "quote")
        broker = SimBroker(Decimal(100000), ZERO_COSTS)
        run = RunConfig("c", days[0], None, Decimal(100000), "next_open", 0, None, None)
        res = BacktestEngine(data, uni, FixedForecast(10.0, 0.6), SizingConfig(vol_target=0.15, idm=1.0, buffer_frac=0.0),
                             broker, run).run()
        # 0.15 · 100000 / (0.6 · 30000) = 0.8333 BTC -> 833 lots of 0.001, bought at Saturday's 00:00 UTC open
        self.assertEqual((res.fills[0].session, res.fills[0].qty), (days[1], Decimal("0.833")))
        self.assertEqual(len(res.equity), 4)
        for f in res.fills:
            self.assertEqual(f.qty % Decimal("0.001"), 0)


if __name__ == "__main__":
    unittest.main()


class RepairTest(unittest.TestCase):
    @staticmethod
    def rows(closes):
        return [[f"2019-12-{16 + i:02d}", Decimal(c), Decimal(c), Decimal(c), Decimal(c), 1000] for i, c in enumerate(closes)]

    def test_split_glitch_rescaled_only_where_ratio_matches(self):
        from quant.data.repair import repair_split_glitches

        rows = self.rows(["129.25", "13.02", "13.03", "129.93"])
        log = repair_split_glitches(rows, [{"date": "2019-12-17", "ratio": "10:1"}])
        self.assertEqual([r[4] for r in rows], [Decimal("129.25"), Decimal("130.2000"), Decimal("130.3000"), Decimal("129.93")])
        self.assertEqual(rows[1][5], 100)  # volume divided by the ratio
        self.assertEqual(len(log), 1)
        clean = self.rows(["129.25", "128.0", "129.0"])
        self.assertEqual(repair_split_glitches(clean, [{"date": "2019-12-17", "ratio": "10:1"}]), [])

    def test_reversal_spike_and_zero_open(self):
        from quant.data.repair import repair_reversal_spikes, repair_zero_prices

        rows = self.rows(["100", "120", "101", "130", "131"])  # 120 reverses (spike); 130 holds (real move)
        self.assertEqual(len(repair_reversal_spikes(rows)), 1)
        self.assertEqual([r[4] for r in rows], [Decimal(100), Decimal(100), Decimal(101), Decimal(130), Decimal(131)])
        z = self.rows(["50", "51"])
        z[1][1] = Decimal(0)
        repair_zero_prices(z)
        self.assertEqual((z[1][1], z[1][3]), (Decimal(50), Decimal(50)))  # open <- previous close; low <- min(open, close)

    def test_no_fill_on_zero_volume_session(self):
        b = SimBroker(Decimal(100000), ZERO_COSTS)
        ts = dt.datetime(2024, 1, 3, tzinfo=UTC)
        b.submit(Order("x", "d", "s", "X", "BUY", Decimal(10), "MARKET_ON_OPEN", 0.0, 1e6, None, ts))
        dead = Bar("X", dt.date(2024, 1, 3), ts, *(Decimal(10),) * 4, Decimal(0))
        self.assertEqual(b.fill_pending("MARKET_ON_OPEN", dt.date(2024, 1, 3), {"X": dead}, ts), [])
        self.assertEqual(len(b.expired), 1)
