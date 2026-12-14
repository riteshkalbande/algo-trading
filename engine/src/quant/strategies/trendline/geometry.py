"""Swing pivots and trendlines: construction, the zero-intersection rule and touch scoring. Pure and deterministic.

A falling ("DOWN") line connects two swing highs, the second lower than the first: resistance in a downtrend. A rising
("UP") line connects two swing lows, the second higher: support in an uptrend. Lines live in (UTC seconds, price)
space, so a line from any timeframe has a value at any moment.

**Zero-intersection rule.** A line is valid only if no bar from its first anchor to now crosses it, wicks included:
high <= line for a DOWN line, low >= line for an UP line. It is checked on the finest bars available (the execution
timeframe), which is the strictest version: a weekly candle that crossed the line contains a daily one that did.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field

from .bars import OHLC

DOWN, UP = "DOWN", "UP"


def _eps(v: float) -> float:
    """Float tolerance for 'on the line' (the anchors sit exactly on it)."""
    return 1e-9 * (abs(v) + 1.0)


@dataclass(frozen=True)
class Pivot:
    kind: str  # "H" swing high | "L" swing low
    index: int  # bar index in its own timeframe's series
    x: float  # when the extreme printed (UTC seconds)
    price: float
    confirmed: int  # index of the bar whose close confirmed it (index + k)


class PivotFinder:
    """Fractal pivots: bar c is a swing high if its high is strictly above the k bars before it and at least as high
    as the k bars after it (lows mirrored). It is known only when bar c + k closes, so nothing peeks ahead."""

    def __init__(self, k: int = 3) -> None:
        if k < 1:
            raise ValueError("pivot window k must be >= 1")
        self.k = k
        self.bars: list[OHLC] = []
        self.highs: list[Pivot] = []
        self.lows: list[Pivot] = []

    def update(self, bar: OHLC) -> list[Pivot]:
        self.bars.append(bar)
        k, n = self.k, len(self.bars)
        c = n - 1 - k
        if c < k:
            return []
        b = self.bars
        left, right = b[c - k:c], b[c + 1:c + k + 1]
        found = []
        h = b[c].high
        if all(h > x.high for x in left) and all(h >= x.high for x in right):
            p = Pivot("H", c, b[c].x_high, h, n - 1)
            self.highs.append(p)
            found.append(p)
        lo = b[c].low
        if all(lo < x.low for x in left) and all(lo <= x.low for x in right):
            p = Pivot("L", c, b[c].x_low, lo, n - 1)
            self.lows.append(p)
            found.append(p)
        return found


@dataclass
class Trendline:
    tf: str
    kind: str  # DOWN | UP
    x1: float
    y1: float
    x2: float
    y2: float
    p2_index: int  # second anchor's index in its timeframe's series
    touches: int = 2
    created_x: float = 0.0
    parent_id: str | None = None  # the line it steepens ("continuation" anchored at that line's last pivot)

    @property
    def id(self) -> str:
        return f"{self.tf}:{self.kind}:{int(self.x1)}:{int(self.x2)}"

    @property
    def slope(self) -> float:
        return (self.y2 - self.y1) / (self.x2 - self.x1)

    def value(self, x: float) -> float:
        return self.y1 + self.slope * (x - self.x1)

    @property
    def side(self) -> int:
        """+1: breaking it is bullish (a DOWN line, price closes above); -1: bearish (an UP line, closes below)."""
        return 1 if self.kind == DOWN else -1

    def rank_key(self) -> tuple:
        """Most touches first, then the latest second anchor, the steepest, the latest first anchor."""
        return (-self.touches, -self.x2, -abs(self.slope), -self.x1)


def line_from(p1: Pivot, p2: Pivot, tf: str) -> Trendline | None:
    """The candidate through two pivots of the same kind, or None if it slopes the wrong way."""
    if p2.x <= p1.x:
        return None
    if p1.kind == "H" and p2.price < p1.price:
        return Trendline(tf, DOWN, p1.x, p1.price, p2.x, p2.price, p2.index)
    if p1.kind == "L" and p2.price > p1.price:
        return Trendline(tf, UP, p1.x, p1.price, p2.x, p2.price, p2.index)
    return None


class FineBars:
    """The execution-timeframe bars as parallel arrays, for fast zero-intersection scans."""

    def __init__(self) -> None:
        self.xs: list[float] = []
        self.highs: list[float] = []
        self.lows: list[float] = []

    def add(self, bar: OHLC) -> None:
        self.xs.append(bar.x)
        self.highs.append(bar.high)
        self.lows.append(bar.low)

    def crosses(self, line: Trendline, x_from: float) -> bool:
        """True if any bar closing at or after x_from (up to now) crosses the line, wicks included."""
        i = bisect.bisect_left(self.xs, x_from)
        xs, v1, s = self.xs, line.y1, line.slope
        if line.kind == DOWN:
            hs = self.highs
            for j in range(i, len(xs)):
                v = v1 + s * (xs[j] - line.x1)
                if hs[j] > v + _eps(v):
                    return True
        else:
            ls = self.lows
            for j in range(i, len(xs)):
                v = v1 + s * (xs[j] - line.x1)
                if ls[j] < v - _eps(v):
                    return True
        return False


def is_valid(line: Trendline, fine: FineBars) -> bool:
    """The zero-intersection rule from the first anchor to now. The anchor bars themselves sit on the line."""
    return not fine.crosses(line, line.x1)


def touches_bar(line: Trendline, b: OHLC, tol: float) -> bool:
    """Does this bar's wick or body edge come within `tol` of the line?"""
    if line.kind == DOWN:
        return abs(line.value(b.x_high) - b.high) <= tol or abs(line.value(b.x) - max(b.open, b.close)) <= tol
    return abs(line.value(b.x_low) - b.low) <= tol or abs(line.value(b.x) - min(b.open, b.close)) <= tol


def touches(line: Trendline, bars: list[OHLC], start: int, tol: float) -> int:
    """Bars from `start` that touch the line (each bar counts once; the two anchors always do)."""
    return sum(touches_bar(line, b, tol) for b in bars[start:])


@dataclass
class DetectorConfig:
    pivot_k: int = 3
    max_pivots: int = 8  # candidates use the last N confirmed pivots of each kind
    min_separation: int = 5  # bars between the two anchors, on the line's own timeframe
    touch_tol_atr: float = 0.1  # touch band, in ATRs of the line's own timeframe
    max_lines_per_side: int = 3  # pristine (never-broken) lines kept per timeframe and kind


@dataclass
class TimeframeSeries:
    """One timeframe's closed bars, pivots and ATR, plus its best valid lines (pristine: never broken)."""

    tf: str
    pivots: PivotFinder
    atr: object
    lines: dict[str, list[Trendline]] = field(default_factory=lambda: {DOWN: [], UP: []})


class TrendlineDetector:
    """Builds candidate lines on one timeframe whenever a new pivot is confirmed and keeps the best valid ones.

    Candidates pair the new pivot with each of the last `max_pivots` pivots of its kind (and with the last anchor of
    the current best line, so a steeper line can continue from it). Each must pass the zero-intersection rule; the
    survivors and the lines already held are ranked together and the best `max_lines_per_side` are kept.
    """

    def __init__(self, series: TimeframeSeries, cfg: DetectorConfig) -> None:
        self.s = series
        self.cfg = cfg

    def on_pivots(self, new: list[Pivot], fine: FineBars, now_x: float) -> list[Trendline]:
        """Returns the lines that were added."""
        atr = self.s.atr.value
        if atr is None or not new:
            return []
        added = []
        for p in new:
            kind = DOWN if p.kind == "H" else UP
            pool = self.s.pivots.highs if p.kind == "H" else self.s.pivots.lows
            recent = pool[-self.cfg.max_pivots:]
            held = self.s.lines[kind]
            anchors = {q.x: q for q in recent if q.x != p.x}
            parent = held[0] if held else None
            if parent is not None:  # the best line's last anchor, even if it is older than the recent window
                for q in pool:
                    if q.x == parent.x2:
                        anchors.setdefault(q.x, q)
            cands = []
            for x in sorted(anchors):
                q = anchors[x]
                if p.index - q.index < self.cfg.min_separation:
                    continue
                ln = line_from(q, p, self.s.tf)
                if ln is None or not is_valid(ln, fine):
                    continue
                ln.created_x = now_x
                ln.touches = touches(ln, self.s.pivots.bars, q.index, self.cfg.touch_tol_atr * atr)
                if parent is not None and q.x == parent.x2 and abs(ln.slope) > abs(parent.slope):
                    ln.parent_id = parent.id
                cands.append(ln)
            known = {ln.id for ln in held}
            merged = self._dedupe(held + [c for c in cands if c.id not in known], self.cfg.touch_tol_atr * atr)
            merged.sort(key=Trendline.rank_key)
            keep = merged[: self.cfg.max_lines_per_side]
            kept_ids = {ln.id for ln in keep}
            added += [c for c in cands if c.id in kept_ids and c.id not in known]
            self.s.lines[kind] = keep
        return added

    @staticmethod
    def _dedupe(lines: list[Trendline], tol: float) -> list[Trendline]:
        """Three anchors on one line give three candidates (A-B, A-C, B-C) with the same geometry. Keep the longest
        (earliest first anchor) of each set of lines that agree within `tol` at both ends of the longer one."""
        out: list[Trendline] = []
        for ln in sorted(lines, key=lambda x: (x.x1, -x.x2, x.id)):
            if any(abs(o.value(ln.x1) - ln.y1) <= tol and abs(o.value(ln.x2) - ln.y2) <= tol for o in out):
                continue
            out.append(ln)
        return out

    def on_bar(self, bar: OHLC) -> None:
        """Count a new bar's touches on the held lines (ranking uses them)."""
        atr = self.s.atr.value
        if atr is None:
            return
        tol = self.cfg.touch_tol_atr * atr
        for kind in (DOWN, UP):
            for ln in self.s.lines[kind]:
                if bar.x > ln.created_x and touches_bar(ln, bar, tol):
                    ln.touches += 1
            self.s.lines[kind].sort(key=Trendline.rank_key)

    def drop(self, line_id: str) -> None:
        for kind in (DOWN, UP):
            self.s.lines[kind] = [ln for ln in self.s.lines[kind] if ln.id != line_id]
