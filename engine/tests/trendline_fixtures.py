"""Hand-built daily OHLC paths for the trendline strategy tests.

The core path has a falling line L(d) = 130 - 0.5 d through three swing highs (days 20, 35, 50); every other high sits
2-4 below it, so the line is clean (zero intersections). A double top at 106 / 106.1 (days 5 and 12) gives a
horizontal resistance level above the later entry.

    day 65  closes 2 above the line          -> BROKEN
    day 67  dips to the line, closes above   -> RETESTING -> CONFIRMED (valid)  | closes below -> back to IDLE (fakeout)
    day 73  higher swing low (confirmed day 76), day 78 closes below the trailing line, day 80 rallies through 106
"""

from __future__ import annotations

import datetime as dt

from quant.strategies.trendline.bars import OHLC

UTC = dt.timezone.utc
T0 = dt.datetime(2024, 1, 1, tzinfo=UTC)  # a Monday
TOUCH_DAYS = (20, 35, 50)
BREAK_DAY, RETEST_DAY = 65, 67


def day(d: int) -> dt.datetime:
    return T0 + dt.timedelta(days=d)


def line(d: float) -> float:
    return 130.0 - 0.5 * d


def bar(d: int, o: float, h: float, lo: float, c: float) -> OHLC:
    return OHLC(day(d), o, h, lo, c, 1000.0, day(d).date())


def _range_bar(d: int, high: float, span: float = 2.5) -> OHLC:
    lo = high - span
    mid = (high + lo) / 2
    tilt = 0.3 if d % 2 else -0.3
    return bar(d, mid + tilt, high, lo, mid - tilt)


PREFIX_HIGHS = [99.0, 98.5, 99.2, 98.8, 99.0, 106.0, 99.0, 98.7, 99.1, 98.9, 99.0, 98.6, 106.1,
                102.0, 104.0, 106.0, 109.0, 112.0, 115.0, 117.5]

POST_VALID = [  # days 68..80
    (99.2, 100.6, 98.6, 100.2), (100.2, 101.6, 99.6, 101.2), (101.2, 102.6, 100.6, 102.2),
    (102.2, 102.8, 100.9, 101.4), (101.4, 101.8, 100.2, 100.6), (100.6, 101.0, 99.9, 100.8),
    (100.8, 102.0, 100.6, 101.8), (101.8, 103.0, 101.2, 102.7), (102.7, 104.0, 102.0, 103.6),
    (103.6, 104.2, 102.4, 103.0), (103.0, 103.2, 101.97, 102.0), (102.0, 104.0, 101.5, 103.8),
    (103.8, 107.0, 103.5, 106.5),
]
POST_FAKEOUT = [(96.0, 95.5, 93.0, 93.5), (93.5, 94.5, 92.5, 93.0), (93.0, 94.0, 92.0, 92.5)]  # o, h, l, c


def scenario(variant: str = "valid", pierce_day: int | None = None) -> list[OHLC]:
    """variant: "valid" (break, retest holds, trail/target path) | "fakeout" (the retest closes back below)."""
    bars = []
    for d, h in enumerate(PREFIX_HIGHS):
        bars.append(_range_bar(d, h, 2.0 if h < 105 else 7.0))
    for d in range(20, BREAK_DAY):
        h = line(d) if d in TOUCH_DAYS else line(d) - (2 + d % 3)
        if d == pierce_day:
            h = line(d) + 0.5  # a wick through the line; the close stays below
        bars.append(_range_bar(d, h))
    bars.append(bar(BREAK_DAY, 96.0, 100.0, 95.5, 99.5))
    bars.append(bar(66, 99.5, 101.5, 98.5, 101.0))
    if variant == "valid":
        bars.append(bar(RETEST_DAY, 100.5, 101.0, 96.7, 99.0))
        for k, (o, h, lo, c) in enumerate(POST_VALID):
            bars.append(bar(68 + k, o, h, lo, c))
    elif variant == "fakeout":
        bars.append(bar(RETEST_DAY, 99.5, 100.0, 95.5, 96.0))
        for k, (o, h, lo, c) in enumerate(POST_FAKEOUT):
            bars.append(bar(68 + k, o, h, lo, c))
    else:
        raise ValueError(variant)
    return bars
