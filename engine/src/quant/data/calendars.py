"""Exchange calendars, rule-based and dependency-free (no tz database is needed, which Windows lacks).

XNYS: NYSE sessions with the standard holiday rules, known one-off closures, 13:00 early closes,
and US daylight-saving rules for the UTC offset. Early-close rules are the modern conventions;
a few historical exceptions may differ by a few hours of bar timestamp, which never changes ordering.

XNSE: NSE India, 09:15-15:30 IST (UTC+5:30, no DST). Indian holidays follow lunar calendars, so they
cannot be derived from rules: pass the published list (one date per line) or leave it empty, in which
case weekdays are sessions and the loader judges gaps against the other instruments' dates instead.
Weekend special sessions (Diwali Muhurat trading) are dropped and reported.

24x7: crypto. One UTC day per bar; 365 periods per year.
"""

from __future__ import annotations

import datetime as dt
from functools import lru_cache

UTC = dt.timezone.utc

_SPECIAL_CLOSURES = {
    dt.date(1994, 4, 27),  # Nixon funeral
    dt.date(2001, 9, 11), dt.date(2001, 9, 12), dt.date(2001, 9, 13), dt.date(2001, 9, 14),
    dt.date(2004, 6, 11),  # Reagan funeral
    dt.date(2007, 1, 2),  # Ford funeral
    dt.date(2012, 10, 29), dt.date(2012, 10, 30),  # Hurricane Sandy
    dt.date(2018, 12, 5),  # G.H.W. Bush funeral
    dt.date(2025, 1, 9),  # Carter funeral
}


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> dt.date:
    d = dt.date(year, month, 1)
    d += dt.timedelta(days=(weekday - d.weekday()) % 7)
    return d + dt.timedelta(weeks=n - 1)


def _last_weekday(year: int, month: int, weekday: int) -> dt.date:
    nxt = dt.date(year + (month == 12), month % 12 + 1, 1)
    d = nxt - dt.timedelta(days=1)
    return d - dt.timedelta(days=(d.weekday() - weekday) % 7)


def easter(year: int) -> dt.date:
    """Anonymous Gregorian computus (integer arithmetic only)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return dt.date(year, month, day + 1)


def _observed(d: dt.date) -> dt.date:
    if d.weekday() == 5:
        return d - dt.timedelta(days=1)
    if d.weekday() == 6:
        return d + dt.timedelta(days=1)
    return d


@lru_cache(maxsize=None)
def nyse_holidays(year: int) -> frozenset[dt.date]:
    h: set[dt.date] = set()
    ny = dt.date(year, 1, 1)
    if ny.weekday() == 6:
        h.add(ny + dt.timedelta(days=1))
    elif ny.weekday() != 5:  # Saturday New Year is not observed on the Friday before
        h.add(ny)
    if year >= 1998:
        h.add(_nth_weekday(year, 1, 0, 3))  # MLK Day
    h.add(_nth_weekday(year, 2, 0, 3))  # Washington's Birthday
    h.add(easter(year) - dt.timedelta(days=2))  # Good Friday
    h.add(_last_weekday(year, 5, 0))  # Memorial Day
    if year >= 2022:
        h.add(_observed(dt.date(year, 6, 19)))  # Juneteenth
    h.add(_observed(dt.date(year, 7, 4)))
    h.add(_nth_weekday(year, 9, 0, 1))  # Labor Day
    h.add(_nth_weekday(year, 11, 3, 4))  # Thanksgiving
    h.add(_observed(dt.date(year, 12, 25)))
    h.update(d for d in _SPECIAL_CLOSURES if d.year == year)
    return frozenset(h)


def _us_dst(d: dt.date) -> bool:
    """True if US Eastern daylight time is in effect on date d (the switch happens at 02:00 Sunday)."""
    y = d.year
    if y >= 2007:
        start, end = _nth_weekday(y, 3, 6, 2), _nth_weekday(y, 11, 6, 1)
    else:
        start, end = _nth_weekday(y, 4, 6, 1), _last_weekday(y, 10, 6)
    return start <= d < end


class Calendar:
    name = "base"
    periods_per_year = 252  # used for annualising volatility, Sharpe and CAGR
    rules_complete = True  # False: holidays unknown, so gaps are judged against other instruments' data

    def is_session(self, d: dt.date) -> bool:  # pragma: no cover - interface
        raise NotImplementedError

    def open_utc(self, d: dt.date) -> dt.datetime:  # pragma: no cover
        raise NotImplementedError

    def close_utc(self, d: dt.date) -> dt.datetime:  # pragma: no cover
        raise NotImplementedError

    def sessions(self, start: dt.date, end: dt.date) -> list[dt.date]:
        out, d = [], start
        while d <= end:
            if self.is_session(d):
                out.append(d)
            d += dt.timedelta(days=1)
        return out


class XNYS(Calendar):
    name = "XNYS"

    def is_session(self, d: dt.date) -> bool:
        return d.weekday() < 5 and d not in nyse_holidays(d.year)

    def is_early_close(self, d: dt.date) -> bool:
        if not self.is_session(d):
            return False
        if d == _nth_weekday(d.year, 11, 3, 4) + dt.timedelta(days=1):  # day after Thanksgiving
            return True
        if d.month == 12 and d.day == 24 and d.weekday() < 4:
            return True
        if d.month == 7 and d.day == 3 and d.weekday() < 4:
            return True
        return False

    def _offset(self, d: dt.date) -> dt.timedelta:
        return dt.timedelta(hours=4 if _us_dst(d) else 5)

    def open_utc(self, d: dt.date) -> dt.datetime:
        local = dt.datetime(d.year, d.month, d.day, 9, 30)
        return (local + self._offset(d)).replace(tzinfo=UTC)

    def close_utc(self, d: dt.date) -> dt.datetime:
        hour = 13 if self.is_early_close(d) else 16
        local = dt.datetime(d.year, d.month, d.day, hour, 0)
        return (local + self._offset(d)).replace(tzinfo=UTC)


class XNSE(Calendar):
    name = "XNSE"
    _IST = dt.timedelta(hours=5, minutes=30)

    def __init__(self, holidays: frozenset[dt.date] = frozenset()) -> None:
        self.holidays = holidays
        self.rules_complete = bool(holidays)

    def is_session(self, d: dt.date) -> bool:
        return d.weekday() < 5 and d not in self.holidays

    def open_utc(self, d: dt.date) -> dt.datetime:
        return (dt.datetime(d.year, d.month, d.day, 9, 15) - self._IST).replace(tzinfo=UTC)

    def close_utc(self, d: dt.date) -> dt.datetime:
        return (dt.datetime(d.year, d.month, d.day, 15, 30) - self._IST).replace(tzinfo=UTC)


class AlwaysOpen(Calendar):
    """Seven-day calendar, one bar per UTC day (crypto)."""

    name = "24x7"
    periods_per_year = 365

    def is_session(self, d: dt.date) -> bool:
        return True

    def open_utc(self, d: dt.date) -> dt.datetime:
        return dt.datetime(d.year, d.month, d.day, tzinfo=UTC)

    def close_utc(self, d: dt.date) -> dt.datetime:
        return dt.datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=UTC)


CALENDARS: dict[str, type[Calendar]] = {"XNYS": XNYS, "XNSE": XNSE, "24x7": AlwaysOpen}


def get_calendar(name: str, holidays: frozenset[dt.date] | None = None) -> Calendar:
    try:
        cls = CALENDARS[name]
    except KeyError:
        raise ValueError(f"unknown calendar {name!r}; known: {sorted(CALENDARS)}") from None
    if holidays:
        if cls is not XNSE:
            raise ValueError(f"calendar {name} derives its own holidays; a holiday list is only for XNSE")
        return cls(holidays)
    return cls()


def read_holidays(path) -> frozenset[dt.date]:
    out = set()
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if line:
                out.add(dt.date.fromisoformat(line))
    return frozenset(out)
