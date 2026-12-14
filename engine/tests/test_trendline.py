"""Strategy T (trendline break-and-retest): geometry, state machine, sizing, exits, timeframes, engine and paper.

unittest classes, so both `python -m unittest` and `pytest` collect them."""

import datetime as dt
import unittest
from decimal import Decimal
from pathlib import Path

from quant.backtest.config import load_config
from quant.backtest.runner import run_backtest
from quant.core.hashing import hash_obj
from quant.risk.stop_sizing import size_by_stop
from quant.strategies.trendline import ExitEvent, SignalEvent, SkipEvent, TrendlineBreakRetestStrategy, TrendlineConfig
from quant.strategies.trendline.bars import OHLC, MultiTimeframe, Resampler, epoch
from quant.strategies.trendline.exits import Level, TrendlineTrail, select_target, sr_levels
from quant.strategies.trendline.geometry import DOWN, UP, FineBars, Pivot, Trendline, is_valid
from quant.strategies.trendline.state import (BROKEN, CONFIRMED, EXPIRED, IDLE, INVALID, RETESTING,
                                              BreakRetestStateMachine, StateConfig, Transition)

from .helpers import ENGINE, TempDir, synth_dataset
from .trendline_fixtures import BREAK_DAY, RETEST_DAY, bar, day, scenario

UTC = dt.timezone.utc
CONFIG = ENGINE / "config" / "trendline_synthetic.toml"


def X(d: float) -> float:
    return epoch(day(0)) + d * 86400.0


def run(bars, **cfg_kw) -> tuple[TrendlineBreakRetestStrategy, list]:
    kw = {k: v for k, v in cfg_kw.items() if k in ("allow_short", "fill_at", "tick_size")}
    st = TrendlineBreakRetestStrategy(TrendlineConfig(**{k: v for k, v in cfg_kw.items() if k not in kw}), "X", **kw)
    events = []
    for b in bars:
        events += st.on_bar(b)
    return st, events


def main_line_id(kind="DOWN", a=20, b=50) -> str:
    return f"1D:{kind}:{int(X(a))}:{int(X(b))}"


def mirror(bars, c=200.0):
    """Price reflected around c/2: highs become lows. A falling-line breakout up becomes a rising-line breakdown."""
    return [OHLC(b.ts, c - b.open, c - b.low, c - b.high, c - b.close, b.volume, b.session) for b in bars]


# -- geometry: the zero-intersection rule -----------------------------------------------------------------
class ZeroIntersectionTest(unittest.TestCase):
    def fine(self, highs, lows):
        f = FineBars()
        for d, (h, lo) in enumerate(zip(highs, lows)):
            f.add(OHLC(day(d), (h + lo) / 2, h, lo, (h + lo) / 2))
        return f

    def test_wick_through_a_falling_line_invalidates_it(self):
        ln = Trendline("1D", DOWN, X(0), 110.0, X(10), 100.0, 10)  # 110 - d
        highs = [110.0 - d - 1.0 for d in range(13)]
        highs[0], highs[10] = 110.0, 100.0  # the anchors sit exactly on the line
        lows = [h - 3 for h in highs]
        self.assertTrue(is_valid(ln, self.fine(highs, lows)))
        highs[6] = 104.0 + 0.01  # line(6) = 104: a wick 0.01 through it, close still below
        self.assertFalse(is_valid(ln, self.fine(highs, lows)))
        highs[6] = 104.0  # touching exactly is not crossing
        self.assertTrue(is_valid(ln, self.fine(highs, lows)))
        highs[12] = 98.5  # line(12) = 98: a cross after the second anchor counts too (up to now)
        self.assertFalse(is_valid(ln, self.fine(highs, lows)))

    def test_wick_through_a_rising_line_invalidates_it(self):
        ln = Trendline("1D", UP, X(0), 100.0, X(10), 110.0, 10)
        lows = [100.0 + d + 1.0 for d in range(11)]
        lows[0], lows[10] = 100.0, 110.0
        highs = [lo + 3 for lo in lows]
        self.assertTrue(is_valid(ln, self.fine(highs, lows)))
        lows[4] = 103.9
        self.assertFalse(is_valid(ln, self.fine(highs, lows)))

    def test_a_pierced_line_is_dropped_and_never_rebuilt(self):
        st, events = run(scenario("valid", pierce_day=42))
        inval = [e for e in events if isinstance(e, Transition) and e.to == INVALID]
        self.assertIn(Transition(main_line_id(b=35), 42, IDLE, INVALID), inval)
        seen = {e.line_id for e in events if isinstance(e, Transition)} | {ln.id for ln in st.lines()}
        self.assertNotIn(main_line_id(), seen)  # 20-50 would pass through the day-42 wick

    def test_collinear_anchors_give_one_line(self):
        st, _ = run(scenario("valid")[:60])
        ids = [ln.id for ln in st.lines() if ln.kind == DOWN]
        self.assertEqual(ids, [main_line_id()])
        self.assertEqual(st.registry[main_line_id()].line.touches, 3)


# -- the state machine --------------------------------------------------------------------------------------
class StateMachineTest(unittest.TestCase):
    """A falling line at 100 (side +1); ATR 2, so the retest zone is 100 + 0.5."""

    def m(self, **kw):
        return BreakRetestStateMachine("L", 1, StateConfig(**kw))

    def steps(self, m, bars):
        out = []
        for i, (h, lo, c) in enumerate(bars):
            out += [(t.frm, t.to) for t in m.on_close(i, h, lo, c, 100.0, 2.0)]
        return out

    def test_valid_break_and_retest(self):
        m = self.m()
        tr = self.steps(m, [(99.5, 97.0, 98.0), (103.0, 99.0, 102.0), (104.0, 101.0, 103.0), (103.5, 100.4, 101.0)])
        self.assertEqual(tr, [(IDLE, BROKEN), (BROKEN, RETESTING), (RETESTING, CONFIRMED)])
        self.assertEqual((m.state, m.break_index, m.retest_index, m.entries), (CONFIRMED, 1, 3, 1))
        self.assertTrue(m.terminal)
        self.assertEqual(self.steps(m, [(99.0, 90.0, 91.0)]), [])  # spent: one entry per line

    def test_fakeout_resets_to_idle(self):
        m = self.m()
        tr = self.steps(m, [(102.0, 99.0, 101.0), (101.0, 98.0, 99.5)])
        self.assertEqual(tr, [(IDLE, BROKEN), (BROKEN, RETESTING), (RETESTING, IDLE)])
        self.assertTrue(m.broken_before)
        # history now: a wick through it no longer invalidates it; a new close above breaks it again
        self.assertEqual(self.steps(m, [(100.5, 98.0, 99.0)]), [])
        self.assertEqual(self.steps(m, [(103.0, 99.0, 102.0)]), [(IDLE, BROKEN)])

    def test_no_retest_within_the_window_expires(self):
        m = self.m(max_retest_bars=3)
        bars = [(103.0, 99.0, 102.0)] + [(106.0, 103.0, 105.0)] * 3 + [(106.0, 100.2, 105.0)]
        self.assertEqual(self.steps(m, bars), [(IDLE, BROKEN), (BROKEN, EXPIRED)])

    def test_wick_through_a_pristine_line_is_invalid(self):
        self.assertEqual(self.steps(self.m(), [(100.3, 98.0, 99.0)]), [(IDLE, INVALID)])

    def test_break_bar_is_not_its_own_retest(self):
        m = self.m()
        self.assertEqual(self.steps(m, [(103.0, 99.5, 102.5)]), [(IDLE, BROKEN)])  # low in the zone, same bar
        self.assertEqual(m.state, BROKEN)

    def test_bearish_mirror(self):
        m = BreakRetestStateMachine("L", -1, StateConfig())
        out = []
        for i, (h, lo, c) in enumerate([(101.0, 97.0, 98.0), (99.6, 96.0, 99.0)]):
            out += [(t.frm, t.to) for t in m.on_close(i, h, lo, c, 100.0, 2.0)]
        self.assertEqual(out, [(IDLE, BROKEN), (BROKEN, RETESTING), (RETESTING, CONFIRMED)])


# -- the whole strategy on the hand-built path ------------------------------------------------------------
class StrategyScenarioTest(unittest.TestCase):
    def transitions(self, events, line_id):
        return [(e.index, e.frm, e.to) for e in events if isinstance(e, Transition) and e.line_id == line_id]

    def test_break_retest_confirmed_sr_target(self):
        st, events = run(scenario("valid"))
        self.assertEqual(self.transitions(events, main_line_id()),
                         [(BREAK_DAY, IDLE, BROKEN), (RETEST_DAY, BROKEN, RETESTING), (RETEST_DAY, RETESTING, CONFIRMED)])
        sigs = [e for e in events if isinstance(e, SignalEvent)]
        self.assertEqual(len(sigs), 1)
        s = sigs[0]
        self.assertEqual((s.index, s.side, s.line_id, s.entry_ref, s.stop_rule), (RETEST_DAY, 1, main_line_id(), 99.0,
                                                                                    "counter_line"))
        # stop: the counter-line through the day-62 swing low and the retest low, 0.25 ATR below it
        self.assertAlmostEqual(s.stop, 96.7 - 0.25 * self.atr_at(RETEST_DAY), places=9)
        # target: the double top (106.0, 106.1) -> level 106.05, front-run by 2 ticks of 0.01
        self.assertAlmostEqual(s.take_profit, 106.05 - 0.02, places=9)
        self.assertGreaterEqual(s.reward_risk, 1.5)
        exits = [e for e in events if isinstance(e, ExitEvent)]
        self.assertEqual([(e.index, e.reason, e.fill_hint) for e in exits], [(80, "TAKE_PROFIT", s.take_profit)])

    def atr_at(self, d):
        st, _ = run(scenario("valid")[: d + 1])
        return st.exec.atr.value

    def test_entry_fills_at_the_next_open(self):
        st, _ = run(scenario("valid")[: RETEST_DAY + 2])
        self.assertEqual((st.position.entry_index, st.position.entry_price), (RETEST_DAY + 1, 99.2))
        st, _ = run(scenario("valid")[: RETEST_DAY + 2], fill_at="close")
        self.assertEqual(st.position.entry_price, 100.2)

    def test_fakeout_gives_no_signal(self):
        _, events = run(scenario("fakeout"))
        self.assertEqual(self.transitions(events, main_line_id()),
                         [(BREAK_DAY, IDLE, BROKEN), (RETEST_DAY, BROKEN, RETESTING), (RETEST_DAY, RETESTING, IDLE)])
        self.assertFalse([e for e in events if isinstance(e, SignalEvent)])

    def test_no_state_change_before_the_break_close(self):
        _, events = run(scenario("valid")[:BREAK_DAY])
        self.assertFalse(self.transitions(events, main_line_id()))

    def test_trendline_trail(self):
        st, events = run(scenario("valid"), exit_mode="TRENDLINE_TRAIL")
        sig = next(e for e in events if isinstance(e, SignalEvent))
        self.assertIsNone(sig.take_profit)
        stops = []
        for d in range(RETEST_DAY + 1, 72):
            s, _ = run(scenario("valid")[: d + 1], exit_mode="TRENDLINE_TRAIL")
            stops.append(s.position.stop)
        self.assertEqual(stops, sorted(stops))  # never loosens
        self.assertGreater(stops[-1], sig.stop)  # and it did move up along the line
        ex = next(e for e in events if isinstance(e, ExitEvent))
        # day 72 closes at 100.6, below the counter-line through (62, 92.5) and (67, 96.7): 96.7 + 0.84 x 5 = 100.9
        line72 = 96.7 + (96.7 - 92.5) / 5 * 5
        self.assertEqual((ex.index, ex.reason, ex.fill_hint), (72, "TRAIL_CLOSE", None))
        self.assertAlmostEqual(ex.level, line72, places=9)

    def test_shorts_mirror_longs_and_respect_allow_short(self):
        _, long_ev = run(scenario("valid"))
        _, short_ev = run(mirror(scenario("valid")))
        ls = next(e for e in long_ev if isinstance(e, SignalEvent))
        ss = next(e for e in short_ev if isinstance(e, SignalEvent))
        self.assertEqual((ss.index, ss.side, ss.line_id.split(":")[1]), (ls.index, -1, UP))
        self.assertAlmostEqual(ss.stop, 200 - ls.stop, places=6)
        self.assertAlmostEqual(ss.take_profit, 200 - ls.take_profit, places=6)
        _, off = run(mirror(scenario("valid")), allow_short=False)
        self.assertFalse([e for e in off if isinstance(e, SignalEvent)])
        self.assertIn("short entries are off for this market", [e.reason for e in off if isinstance(e, SkipEvent)])

    def test_no_target_with_enough_reward_skips_the_trade(self):
        _, events = run(scenario("valid"), min_rr=5.0)
        self.assertFalse([e for e in events if isinstance(e, SignalEvent)])
        self.assertTrue(any(isinstance(e, SkipEvent) and "reward/risk" in e.reason for e in events))

    def test_deterministic(self):
        a = run(scenario("valid"), exit_mode="TRENDLINE_TRAIL")[1]
        b = run(scenario("valid"), exit_mode="TRENDLINE_TRAIL")[1]
        self.assertEqual(a, b)


# -- sizing --------------------------------------------------------------------------------------------------
class StopSizingTest(unittest.TestCase):
    def test_formula(self):
        r = size_by_stop(Decimal("100000"), 100, 98)  # 1.5 %: floor(1500 / 2) = 750
        self.assertEqual((r.qty, r.risk_amount, r.risk_pct, r.reason), (Decimal(750), Decimal(1500), Decimal("0.015"), None))
        r = size_by_stop(100000, 100, 98, risk_pct=0.01)
        self.assertEqual(r.qty, 500)
        r = size_by_stop(100000, 100, 102, risk_pct=0.02)  # a short: |entry - stop|
        self.assertEqual(r.qty, 1000)

    def test_multiplier_and_lots(self):
        r = size_by_stop(1_000_000, 4000, 3980, multiplier=50, max_notional_frac=None)  # 15000 / (20 x 50)
        self.assertEqual(r.qty, 15)
        r = size_by_stop(100000, 100, 98, lot_size=40)  # floor(1500 / (2 x 40)) = 18 lots
        self.assertEqual(r.qty, 720)
        r = size_by_stop(10, Decimal("4000000"), Decimal("3900000"), lot_size=Decimal("0.0001"), risk_pct=0.02,
                         max_notional_frac=None)  # crypto lots: 0.2 / 100000 = 0.000002 BTC -> below one lot
        self.assertFalse(r.accepted)

    def test_risk_pct_bounds(self):
        for bad in (0.005, 0.0201, 0.03):
            with self.assertRaises(ValueError):
                size_by_stop(100000, 100, 98, risk_pct=bad)
        for ok in (0.01, 0.015, 0.02):
            size_by_stop(100000, 100, 98, risk_pct=ok)
        with self.assertRaises(ValueError):
            TrendlineConfig.from_dict({"risk_pct": 0.025})

    def test_minimum_lot_within_two_percent_is_taken_else_rejected(self):
        r = size_by_stop(10000, 100, 90, lot_size=20)  # 1.5 % = 150 < one lot's 200 (2 %): take one lot
        self.assertEqual((r.qty, r.risk_pct), (Decimal(20), Decimal("0.02")))
        self.assertIn("rounded up to one lot", r.reason)
        r = size_by_stop(10000, 100, 90, lot_size=25)  # one lot risks 250 = 2.5 % > 2 %
        self.assertFalse(r.accepted)
        self.assertIn("rejected", r.reason)

    def test_notional_cap_and_degenerate_stops(self):
        r = size_by_stop(100000, 100, Decimal("99.9"))  # 15000 units would be 15x equity
        self.assertEqual(r.qty, 1000)
        self.assertIn("capped", r.reason)
        self.assertFalse(size_by_stop(100000, 100, 100).accepted)


# -- exits ---------------------------------------------------------------------------------------------------
class ExitTest(unittest.TestCase):
    def piv(self, prices):
        return [Pivot("H", i, float(i), p, i + 3) for i, p in enumerate(prices)]

    def test_sr_levels_cluster_pivots(self):
        lv = sr_levels(self.piv([110.1, 100.0, 105.0, 110.0, 100.2, 110.15]), tol=0.3, min_touches=2)
        self.assertEqual([(round(x.price, 6), x.touches) for x in lv], [(100.1, 2), (round((110 + 110.1 + 110.15) / 3, 6), 3)])

    def test_target_is_nearest_level_with_enough_reward_front_run(self):
        levels = [Level(100.1, 2), Level(104.0, 2), Level(110.0, 3)]
        tp, lv, rr = select_target(1, 101.0, 99.0, levels, min_rr=1.5, buffer=0.02)  # 104 gives (103.98-101)/2 = 1.49
        self.assertEqual((tp, lv.price), (110.0 - 0.02, 110.0))
        tp, lv, rr = select_target(1, 101.0, 99.0, levels, min_rr=1.0, buffer=0.02)
        self.assertEqual((tp, lv.price), (104.0 - 0.02, 104.0))
        self.assertAlmostEqual(rr, (103.98 - 101.0) / 2.0)
        tp, lv, _ = select_target(-1, 103.0, 105.0, levels, min_rr=1.0, buffer=0.02)  # short: front-run upward
        self.assertEqual((tp, lv.price), (100.1 + 0.02, 100.1))
        self.assertIsNone(select_target(1, 101.0, 99.0, levels, min_rr=10.0, buffer=0.02))

    def test_trail_follows_the_line_and_re_anchors_on_higher_lows(self):
        f = FineBars()
        bars = [OHLC(day(d), 101.0 + d * 0.5, 102.0 + d * 0.5, 100.5 + d * 0.5, 101.5 + d * 0.5) for d in range(8)]
        line = Trendline("counter", UP, X(0), 100.0, X(2), 100.5, -1)  # +0.25 a day
        tr = TrendlineTrail(1, 99.0, line, wick_buffer=0.1)
        for b in bars[:4]:
            f.add(b)
        tr.update(bars[3], [], f, 0.1)
        self.assertAlmostEqual(tr.stop, 100.75 - 0.1)
        f.add(bars[4])
        tr.update(bars[4], [Pivot("L", 4, X(4), 100.2, 7)], f, 0.1)  # lower than the anchor: ignored
        self.assertEqual(tr.line, line)
        f.add(bars[5])
        tr.update(bars[5], [Pivot("L", 4, X(4), 102.0, 7)], f, 0.1)  # higher low: steeper line from (2, 100.5)
        self.assertAlmostEqual(tr.line.slope * 86400, 0.75)
        self.assertAlmostEqual(tr.stop, 100.5 + 0.75 * 3 - 0.1)
        before = tr.stop
        tr.update(bars[5], [], f, 5.0)  # a wider buffer never loosens the stop
        self.assertEqual(tr.stop, before)
        self.assertTrue(tr.closed_across(OHLC(day(6), 104.0, 104.0, 103.0, 103.4)))  # line(6) = 103.5
        self.assertFalse(tr.closed_across(OHLC(day(6), 104.0, 104.2, 103.4, 103.6)))
        f.add(bars[6])
        f.add(OHLC(day(7), 103.0, 104.0, 102.0, 103.8))  # a low through the new line (104.25)
        tr2 = TrendlineTrail(1, 99.0, line, wick_buffer=0.1)
        tr2.update(bars[7], [Pivot("L", 4, X(4), 102.0, 7)], f, 0.1)  # a redraw a later wick crosses is refused
        self.assertEqual(tr2.line, line)


    def test_trail_re_anchors_after_a_failed_redraw(self):
        """A swing low whose redraw is crossed still becomes an anchor: the next higher low draws from it. (With a
        single fixed anchor the trail froze: a BTC long from 2020-04 kept its entry stop through 2022.)"""
        lows = [100.0, 100.8, 100.5, 101.0, 102.0, 102.6, 103.2, 103.5, 104.2]
        bars = [OHLC(day(d), lo + 0.5, lo + 1.5, lo, lo + 1.0) for d, lo in enumerate(lows)]
        f = FineBars()
        tr = TrendlineTrail(1, 99.0, Trendline("counter", UP, X(0), 100.0, X(2), 100.5, -1), wick_buffer=0.1)
        for d, b in enumerate(bars):
            f.add(b)
            piv = {6: [Pivot("L", 4, X(4), 102.0, 6)], 8: [Pivot("L", 7, X(7), 103.5, 8)]}.get(d, [])
            tr.update(b, piv, f, 0.1)
            if d == 6:
                self.assertEqual((tr.line.x1, tr.line.x2), (X(0), X(2)))  # day 3's low crosses both redraws
        self.assertEqual((tr.line.x1, tr.line.x2), (X(4), X(7)))
        self.assertAlmostEqual(tr.stop, 104.0 - 0.1)

# -- timeframes: closed bars only ---------------------------------------------------------------------------
class TimeframeTest(unittest.TestCase):
    def daily(self, d0: dt.date, n: int, hour=23, minute=59, second=59, weekdays_only=False):
        out, d = [], d0
        while len(out) < n:
            if not weekdays_only or d.weekday() < 5:
                ts = dt.datetime(d.year, d.month, d.day, hour, minute, second, tzinfo=UTC)
                k = len(out)
                out.append(OHLC(ts, 100 + k, 101 + k + (5 if k == 2 else 0), 99 + k, 100.5 + k, 1.0, d))
            d += dt.timedelta(days=1)
        return out

    def test_weekly_bar_released_only_when_the_week_ends_24x7(self):
        rs = Resampler("1W")
        bars = self.daily(dt.date(2024, 1, 1), 9)  # Monday .. next Tuesday, closes at 23:59:59
        emitted = [(i, rs.update(b)) for i, b in enumerate(bars)]
        self.assertEqual([i for i, e in emitted if e], [6])  # Sunday's close completes the week
        wk = emitted[6][1][0]
        self.assertEqual((wk.open, wk.high, wk.low, wk.close), (100, 108, 99, 106.5))
        self.assertEqual(wk.x_high, bars[2].x)  # the high is placed where it printed
        self.assertEqual(wk.ts, bars[6].ts)

    def test_weekly_and_monthly_release_on_a_weekday_calendar(self):
        bars = self.daily(dt.date(2024, 1, 22), 12, hour=10, minute=0, second=0, weekdays_only=True)
        mtf = MultiTimeframe("1D", ("1W", "1M"))
        out = [mtf.update(b) for b in bars]
        wk_at = [bars[i].session for i, o in enumerate(out) if o["1W"]]
        mo_at = [bars[i].session for i, o in enumerate(out) if o["1M"]]
        # Friday's bar never releases its week (a Saturday session could still come): the next Monday's bar does
        self.assertEqual(wk_at, [dt.date(2024, 1, 29), dt.date(2024, 2, 5)])
        self.assertEqual(mo_at, [dt.date(2024, 2, 1)])
        self.assertEqual(out[5]["1W"][0].session, dt.date(2024, 1, 26))

    def test_intraday_buckets(self):
        rs = Resampler("4H")
        t0 = dt.datetime(2024, 1, 1, tzinfo=UTC)
        bars = [OHLC(t0 + dt.timedelta(hours=h), 1, 2, 0.5, 1.5) for h in range(1, 10)]  # hourly closes 01:00..09:00
        got = [i for i, b in enumerate(bars) if rs.update(b)]
        self.assertEqual(got, [3, 7])  # the bars closing at 04:00 and 08:00 complete their 4-hour buckets

    def test_higher_timeframes_must_be_coarser(self):
        with self.assertRaises(ValueError):
            MultiTimeframe("1D", ("4H",))
        with self.assertRaises(ValueError):
            TrendlineConfig.from_dict({"exec_tf": "1W", "higher_tfs": ["1D"]})


# -- engine, look-ahead and paper ---------------------------------------------------------------------------
class EngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TempDir()
        cls.data = synth_dataset(cls.tmp.__enter__(), sessions=1200)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.__exit__(None, None, None)

    def cfg(self, **ov):
        return load_config(CONFIG, {"data_dir": str(self.data), **ov})

    def test_backtest_runs_sizes_by_stop_and_is_deterministic(self):
        for mode in ("SR_TARGET", "TRENDLINE_TRAIL"):
            a = run_backtest(self.cfg(trendline_exit_mode=mode))
            b = run_backtest(self.cfg(trendline_exit_mode=mode))
            self.assertEqual(hash_obj(a.result.decisions), hash_obj(b.result.decisions))
            self.assertEqual(hash_obj(a.result.equity), hash_obj(b.result.equity))
            entries = [i["features"] for d in a.result.decisions for i in d["instruments"].values()
                       if "tl.risk_pct" in i["features"]]
            self.assertGreater(len(entries), 10, mode)
            self.assertTrue(all(0 < f["tl.risk_pct"] <= 0.015 + 1e-12 for f in entries))
            self.assertTrue(any(f["tl.risk_pct"] > 0.0149 for f in entries))
            self.assertGreater(len(a.result.fills), 10)

    def test_weekly_lines_are_built(self):
        cfg = self.cfg()
        from quant.data.loader import load_market_data
        from quant.strategies.trendline.adapter import TrendlineEngineStrategy

        data = load_market_data(cfg.data_dir, cfg.universe)
        s = TrendlineEngineStrategy(cfg.trendline, cfg.universe, True, "next_open")
        tfs = set()
        for b in data.bars["AAA"]:
            s.on_bar(b)
            tfs |= {ln.tf for ln in s._s["AAA"].lines()}
        self.assertTrue({"1D", "1W"} <= tfs, tfs)

    def test_no_look_ahead_truncated_run_matches(self):
        full = run_backtest(self.cfg()).result.decisions
        cut = full[len(full) // 2]["session"]
        part = run_backtest(self.cfg(end=cut.isoformat())).result.decisions
        self.assertEqual(hash_obj(part[:-1]), hash_obj([d for d in full if d["session"] < cut][: len(part) - 1]))

    def test_config_guards(self):
        with self.assertRaises(ValueError):
            load_config(CONFIG, {"data_dir": str(self.data), "risk_enabled": True})
        with self.assertRaises(ValueError):
            TrendlineConfig.from_dict({"no_such_key": 1})
        with self.assertRaises(ValueError):
            TrendlineConfig.from_dict({"exit_mode": "MOON"})
        self.assertNotIn("T_trendline", load_config(ENGINE / "config" / "trend_synthetic.toml").resolved()["strategy"])


PAPER_STRATEGY = """
[run]
name = "T_trendline_synthetic_paper"
universe = "{universe}"
data_dir = "{data}"
start = "2001-03-01"
initial_capital = "100000"
fill = "next_open"
seed = 7
sleeves = ["T_trendline"]

[sizing]
allow_short = true
max_gross_leverage = 1.0

[costs]
borrow_rate_annual = "0"
margin_rate_annual = "0"

[risk]
enabled = false

[strategy.trendline]
exit_mode = "SR_TARGET"
"""


# The gateway's independent gate starts from the strategy's [risk] defaults (15 % a symbol, 30 % an order), which a
# stop-sized entry (up to 100 % of NAV in one name) exceeds. Paper-trading T needs the owner to set these.
PAPER_LIMITS = """
[limits]
max_gross = 1.0
max_net = 1.0
max_symbol_gross = 1.0
max_sector_gross = 1.0
max_order_notional = 1.0
max_position_risk = 1.0
fat_finger_mult = 1000.0
max_adv_frac = 1.0
"""


class PaperTest(unittest.TestCase):
    def test_default_gate_limits_reject_stop_sized_orders(self):
        from .paper_helpers import PaperLoop

        with TempDir() as root:
            L = PaperLoop(root, sessions=700, strategy_toml=PAPER_STRATEGY)
            for d in L.paper_days(3):
                L.day(d)
            verdicts = [v for r in L.results for v in r.verdicts.values()]
            self.assertTrue(verdicts)
            self.assertTrue(all(v.startswith("REJECTED") for v in verdicts), verdicts)
            L.bus.close()

    def test_paper_parity_and_shadow_backtest(self):
        from quant.runtime.parity import run_parity

        from .paper_helpers import PaperLoop

        with TempDir() as root:
            L = PaperLoop(root, sessions=700, strategy_toml=PAPER_STRATEGY, paper_extra=PAPER_LIMITS)
            days = L.paper_days(15)
            for d in days:
                L.day(d)
            self.assertTrue(any(r.commands for r in L.results))
            rep = run_parity(L.pcfg, full=True, now=L.clock())
            self.assertEqual((rep["checked"], rep["identical"], rep["mismatches"]), (15, 15, []))
            bt = {r["session"]: r for r in run_backtest(L.pcfg.strategy(start=days[0], end=days[-1]),
                                                        decide_on_last=True).result.decisions}
            for r in L.results:
                self.assertEqual(hash_obj(bt[r.session]), hash_obj(r.record), r.session)
            L.bus.close()


if __name__ == "__main__":
    unittest.main()
