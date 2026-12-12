"""Calendar, loader, total-return construction, snapshot hashing and the point-in-time view."""

import datetime as dt
import unittest
from decimal import Decimal
from pathlib import Path

from quant.core.clock import SimClock
from quant.core.pit import LookAheadError, PointInTimeView
from quant.data.bars import Bar, CorporateAction, MarketData, with_returns
from quant.data.calendars import XNYS, easter
from quant.data.loader import DataError, load_market_data
from quant.data.snapshot import snapshot_hash
from quant.data.universe import Instrument, Universe

from .helpers import TempDir

UTC = dt.timezone.utc


def _write(dirpath: Path, name: str, text: str) -> None:
    (dirpath / name).write_text(text, encoding="utf-8", newline="\n")


class CalendarTest(unittest.TestCase):
    cal = XNYS()

    def test_session_counts(self):
        for year, n in ((2022, 251), (2023, 250), (2024, 252)):
            self.assertEqual(len(self.cal.sessions(dt.date(year, 1, 1), dt.date(year, 12, 31))), n, year)

    def test_holidays_2024(self):
        for d in ("2024-01-01", "2024-01-15", "2024-02-19", "2024-03-29", "2024-05-27", "2024-06-19", "2024-07-04",
                  "2024-09-02", "2024-11-28", "2024-12-25"):
            self.assertFalse(self.cal.is_session(dt.date.fromisoformat(d)), d)
        self.assertTrue(self.cal.is_session(dt.date(2024, 12, 24)))

    def test_special_closures_and_observance(self):
        self.assertFalse(self.cal.is_session(dt.date(2001, 9, 11)))
        self.assertFalse(self.cal.is_session(dt.date(2012, 10, 29)))
        self.assertFalse(self.cal.is_session(dt.date(2021, 12, 24)))  # Christmas on Saturday -> Friday
        self.assertTrue(self.cal.is_session(dt.date(2021, 12, 31)))  # Saturday New Year is not observed

    def test_easter(self):
        self.assertEqual(easter(2024), dt.date(2024, 3, 31))
        self.assertEqual(easter(2008), dt.date(2008, 3, 23))

    def test_close_times_follow_dst_and_early_closes(self):
        self.assertEqual(self.cal.close_utc(dt.date(2024, 3, 8)), dt.datetime(2024, 3, 8, 21, tzinfo=UTC))  # EST
        self.assertEqual(self.cal.close_utc(dt.date(2024, 3, 11)), dt.datetime(2024, 3, 11, 20, tzinfo=UTC))  # EDT
        self.assertEqual(self.cal.close_utc(dt.date(2024, 11, 29)), dt.datetime(2024, 11, 29, 18, tzinfo=UTC))  # 13:00 EST
        self.assertEqual(self.cal.close_utc(dt.date(2024, 7, 3)), dt.datetime(2024, 7, 3, 17, tzinfo=UTC))  # 13:00 EDT
        self.assertEqual(self.cal.open_utc(dt.date(2006, 4, 3)), dt.datetime(2006, 4, 3, 13, 30, tzinfo=UTC))  # pre-2007 DST


class TotalReturnTest(unittest.TestCase):
    def _bar(self, day: int, close: str) -> Bar:
        d = dt.date(2024, 1, day)
        c = Decimal(close)
        return Bar("X", d, dt.datetime(2024, 1, day, 21, tzinfo=UTC), c, c, c, c, Decimal(100))

    def test_dividend_and_split(self):
        raw = [self._bar(2, "100"), self._bar(3, "101"), self._bar(4, "51")]
        acts = [CorporateAction("X", dt.date(2024, 1, 3), "dividend", Decimal("1")),
                CorporateAction("X", dt.date(2024, 1, 4), "split", Decimal("2"))]
        bars = with_returns(raw, acts)
        self.assertIsNone(bars[0].ret)
        self.assertAlmostEqual(bars[1].ret, 0.02, places=12)  # (101 + 1) / 100 - 1
        self.assertAlmostEqual(bars[2].ret, 51 / 50.5 - 1, places=12)  # 51 / (101 / 2) - 1
        self.assertAlmostEqual(bars[2].tr, 1.02 * (51 / 50.5), places=12)
        self.assertEqual(bars[1].dividend, Decimal(1))
        self.assertEqual(bars[2].split, Decimal(2))


class LoaderTest(unittest.TestCase):
    uni = Universe("t", "XNYS", "USD", (Instrument("X"),))

    def test_rejects_inconsistent_ohlc(self):
        with TempDir() as d:
            _write(d, "X.csv", "date,open,high,low,close,volume\n2024-01-02,10,9,8,9.5,100\n")
            with self.assertRaises(DataError):
                load_market_data(d, self.uni)

    def test_drops_non_sessions_and_reports_gaps(self):
        with TempDir() as d:
            _write(d, "X.csv", "date,open,high,low,close,volume\n"
                               "2024-01-01,10,11,9,10,100\n2024-01-02,10,11,9,10,100\n2024-01-04,10,11,9,10,100\n")
            data = load_market_data(d, self.uni)
            self.assertEqual([b.session for b in data.bars["X"]], [dt.date(2024, 1, 2), dt.date(2024, 1, 4)])
            self.assertTrue(any("not a XNYS session" in i for i in data.issues))
            self.assertTrue(any("missing sessions" in i for i in data.issues))

    def test_snapshot_hash_ignores_number_formatting(self):
        with TempDir() as d:
            a, b = d / "a", d / "b"
            a.mkdir()
            b.mkdir()
            _write(a, "X.csv", "date,open,high,low,close,volume\n2024-01-02,10.50,11.00,9.0,10.5,100\n")
            _write(b, "X.csv", "date,open,high,low,close,volume\n2024-01-02,10.5,11,9,10.50,100.0\n")
            self.assertEqual(snapshot_hash(load_market_data(a, self.uni)), snapshot_hash(load_market_data(b, self.uni)))
            _write(b, "X.csv", "date,open,high,low,close,volume\n2024-01-02,10.5,11,9,10.51,100\n")
            self.assertNotEqual(snapshot_hash(load_market_data(a, self.uni)), snapshot_hash(load_market_data(b, self.uni)))


class PointInTimeTest(unittest.TestCase):
    def test_future_bars_are_invisible_and_requests_raise(self):
        bars = [Bar("X", dt.date(2024, 1, d), dt.datetime(2024, 1, d, 21, tzinfo=UTC), *(Decimal(10),) * 4, Decimal(1))
                for d in (2, 3, 4)]
        data = MarketData("XNYS", {"X": bars})
        clock = SimClock(dt.datetime(2024, 1, 3, 21, tzinfo=UTC))
        view = PointInTimeView(data, clock)
        self.assertEqual([b.session.day for b in view.history("X")], [2, 3])
        self.assertEqual(view.latest("X").session.day, 3)
        with self.assertRaises(LookAheadError):
            view.bar_at("X", dt.datetime(2024, 1, 4, 21, tzinfo=UTC))
        clock.advance_to(dt.datetime(2024, 1, 4, 21, tzinfo=UTC))
        self.assertEqual(view.bar_at("X", dt.datetime(2024, 1, 4, 21, tzinfo=UTC)).session.day, 4)
        with self.assertRaises(RuntimeError):
            clock.advance_to(dt.datetime(2024, 1, 2, tzinfo=UTC))


if __name__ == "__main__":
    unittest.main()
