"""Bars, timeframes and closed-bar-only multi-timeframe alignment for the trendline strategy.

Everything here is pure and deterministic: no clock, no I/O, float math limited to + - * / and comparisons.

Time is measured in UTC epoch seconds (`x`), so a trendline drawn on weekly bars has one value at any moment and can
be checked against daily or hourly bars. A higher-timeframe (HTF) bar is released only once its period has ended:
when a base bar at or after the period's last second arrives, or when the next period starts. A decision taken at
time t therefore never sees an HTF bar that was still forming at t (no look-ahead).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

UTC = dt.timezone.utc
EPOCH = dt.datetime(1970, 1, 1, tzinfo=UTC)

# Finest to coarsest. Intraday timeframes are fixed UTC buckets; 1D / 1W (ISO, Monday start) / 1M are calendar ones.
TIMEFRAMES = ("15m", "1H", "4H", "1D", "1W", "1M")
INTRADAY_SECONDS = {"15m": 900, "1H": 3600, "4H": 14400}


def rank(tf: str) -> int:
    if tf not in TIMEFRAMES:
        raise ValueError(f"unknown timeframe {tf!r}; use one of {TIMEFRAMES}")
    return TIMEFRAMES.index(tf)


def epoch(ts: dt.datetime) -> float:
    if ts.tzinfo is None:
        raise ValueError("bar timestamps must be timezone-aware (UTC)")
    d = ts - EPOCH
    return d.days * 86400.0 + d.seconds + d.microseconds / 1e6


@dataclass(frozen=True)
class OHLC:
    """One bar. `ts` is its close time (UTC). x_high / x_low: when its high / low printed (for an HTF bar, the time of
    the base bar that made it); they default to the close time, which is exact for the finest timeframe in use."""

    ts: dt.datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    session: dt.date | None = None
    xh: float | None = None
    xl: float | None = None
    x: float = field(init=False, repr=False, compare=False)  # close time in UTC seconds (cached)

    def __post_init__(self) -> None:
        object.__setattr__(self, "x", epoch(self.ts))

    @property
    def x_high(self) -> float:
        return self.xh if self.xh is not None else self.x

    @property
    def x_low(self) -> float:
        return self.xl if self.xl is not None else self.x


def bucket(tf: str, bar: OHLC) -> tuple[object, dt.datetime]:
    """(period key, the period's last instant) of the `tf` period that contains `bar`."""
    if tf in INTRADAY_SECONDS:
        sec = INTRADAY_SECONDS[tf]
        xs = int(epoch(bar.ts))
        start = ((xs - 1) // sec) * sec  # a bar closing exactly on a boundary belongs to the period before it
        return start, EPOCH + dt.timedelta(seconds=start + sec)
    day = bar.session or (bar.ts - dt.timedelta(microseconds=1)).date()
    if tf == "1D":
        first, nxt = day, day + dt.timedelta(days=1)
    elif tf == "1W":
        first = day - dt.timedelta(days=day.weekday())
        nxt = first + dt.timedelta(days=7)
    elif tf == "1M":
        first = day.replace(day=1)
        nxt = (first + dt.timedelta(days=32)).replace(day=1)
    else:
        raise ValueError(f"unknown timeframe {tf!r}")
    end = dt.datetime(nxt.year, nxt.month, nxt.day, tzinfo=UTC) - dt.timedelta(seconds=1)
    return first, end


class Resampler:
    """Builds `tf` bars from finer base bars and releases each one only when its period has ended."""

    def __init__(self, tf: str) -> None:
        self.tf = tf
        self._key: object = None
        self._end: dt.datetime | None = None
        self._cur: list[float] | None = None  # open, high, low, close, volume, xh, xl
        self._last: OHLC | None = None

    def update(self, bar: OHLC) -> list[OHLC]:
        out = []
        key, end = bucket(self.tf, bar)
        if self._cur is not None and key != self._key:
            out.append(self._emit())
        if self._cur is None:
            self._key, self._end = key, end
            self._cur = [bar.open, bar.high, bar.low, bar.close, bar.volume, bar.x_high, bar.x_low]
        else:
            c = self._cur
            if bar.high > c[1]:
                c[1], c[5] = bar.high, bar.x_high
            if bar.low < c[2]:
                c[2], c[6] = bar.low, bar.x_low
            c[3] = bar.close
            c[4] += bar.volume
        self._last = bar
        if bar.ts >= self._end:  # the period's last instant has passed: it is complete now
            out.append(self._emit())
        return out

    def _emit(self) -> OHLC:
        c, last = self._cur, self._last
        self._cur = None
        return OHLC(last.ts, c[0], c[1], c[2], c[3], c[4], last.session, c[5], c[6])


class ATR:
    """Wilder's average true range: the mean of the first n true ranges, then atr = (atr * (n - 1) + tr) / n."""

    def __init__(self, n: int = 14) -> None:
        self.n = n
        self.value: float | None = None
        self._prev_close: float | None = None
        self._seed: list[float] = []

    def update(self, bar: OHLC) -> float | None:
        tr = bar.high - bar.low
        if self._prev_close is not None:
            tr = max(tr, abs(bar.high - self._prev_close), abs(bar.low - self._prev_close))
        self._prev_close = bar.close
        if self.value is None:
            self._seed.append(tr)
            if len(self._seed) == self.n:
                self.value = sum(self._seed) / self.n
        else:
            self.value = (self.value * (self.n - 1) + tr) / self.n
        return self.value


class MultiTimeframe:
    """Feeds execution-timeframe bars to one Resampler per higher timeframe; returns the HTF bars that closed."""

    def __init__(self, exec_tf: str, higher: tuple[str, ...]) -> None:
        r = rank(exec_tf)
        for tf in higher:
            if rank(tf) <= r:
                raise ValueError(f"higher timeframe {tf} must be coarser than the execution timeframe {exec_tf}")
        self.exec_tf = exec_tf
        self.higher = tuple(sorted(higher, key=rank, reverse=True))  # top-down: 1M, 1W, 1D, 4H
        self._rs = {tf: Resampler(tf) for tf in self.higher}

    def update(self, bar: OHLC) -> dict[str, list[OHLC]]:
        return {tf: self._rs[tf].update(bar) for tf in self.higher}
