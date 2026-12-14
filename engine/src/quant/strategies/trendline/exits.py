"""Exit logic: horizontal support/resistance take-profit (SR_TARGET) and the opposing-trendline trailing stop
(TRENDLINE_TRAIL). Pure and deterministic."""

from __future__ import annotations

from dataclasses import dataclass

from .bars import OHLC
from .geometry import DOWN, UP, FineBars, Pivot, Trendline, is_valid

SR_TARGET, TRENDLINE_TRAIL = "SR_TARGET", "TRENDLINE_TRAIL"
EXIT_MODES = (SR_TARGET, TRENDLINE_TRAIL)


@dataclass(frozen=True)
class Level:
    price: float
    touches: int


def sr_levels(pivots: list[Pivot], tol: float, min_touches: int = 2) -> list[Level]:
    """Horizontal levels: swing highs and lows (both kinds) whose prices sit within `tol` of each other form a
    cluster; its level is their mean and its touch count their number. Clusters are grown in price order, each one
    starting at its lowest price, so the result does not depend on the order the pivots came in."""
    prices = sorted(p.price for p in pivots)
    out, cur = [], []
    for px in prices:
        if cur and px - cur[0] > tol:
            if len(cur) >= min_touches:
                out.append(Level(sum(cur) / len(cur), len(cur)))
            cur = []
        cur.append(px)
    if len(cur) >= min_touches:
        out.append(Level(sum(cur) / len(cur), len(cur)))
    return out


def select_target(side: int, entry: float, stop: float, levels: list[Level], min_rr: float,
                  buffer: float) -> tuple[float, Level, float] | None:
    """The nearest level beyond the entry whose take-profit (moved `buffer` inward, toward the entry, to front-run
    the level) still gives reward/risk >= min_rr. Returns (take_profit, level, reward/risk) or None."""
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    best = None
    for lv in levels:
        tp = lv.price - side * buffer
        rr = side * (tp - entry) / risk
        if side * (lv.price - entry) <= 0 or rr < min_rr:
            continue
        if best is None or side * (lv.price - best[1].price) < 0:
            best = (tp, lv, rr)
    return best


def initial_stop(side: int, x: float, retest_bar: OHLC, opposing: list[Trendline], last_pivot: Pivot | None,
                 buffer: float, entry: float) -> tuple[float, Trendline | None, str]:
    """Initial stop for a confirmed break-retest at time x (the retest bar's close).

    1. The nearest valid opposing line on the stop side: rising (UP) lines below the entry for a long, falling
       (DOWN) lines above it for a short, from any timeframe; the stop goes `buffer` beyond it.
    2. Otherwise an inner counter-trendline from the last swing pivot before the break to the retest bar's extreme,
       if it slopes the right way; at the retest bar it passes through that extreme, so the stop is the extreme
       ± buffer and the line is what the trailing stop follows.
    3. Otherwise the retest bar's extreme ± buffer, with no line.
    Returns (stop, line or None, which rule)."""
    want = UP if side > 0 else DOWN
    cands = [(ln.value(x), ln) for ln in opposing if ln.kind == want and side * (entry - ln.value(x)) > 0]
    if cands:
        v, ln = max(cands, key=lambda c: (side * c[0], c[1].id))  # nearest: highest below a long, lowest above a short
        return v - side * buffer, ln, "opposing_line"
    extreme = retest_bar.low if side > 0 else retest_bar.high
    x_ext = retest_bar.x_low if side > 0 else retest_bar.x_high
    if last_pivot is not None and last_pivot.x < x_ext and side * (extreme - last_pivot.price) > 0:
        kind = UP if side > 0 else DOWN
        ln = Trendline("counter", kind, last_pivot.x, last_pivot.price, x_ext, extreme, -1, created_x=x)
        return ln.value(x) - side * buffer, ln, "counter_line"
    return extreme - side * buffer, None, "retest_extreme"


class TrendlineTrail:
    """Trailing stop along the opposing trendline (TRENDLINE_TRAIL).

    Each bar the stop moves to line(x) ∓ wick_buffer and never loosens. When a new swing low is confirmed (a swing
    high for a short), the line is redrawn through it and the most recent earlier anchor (the stop line's anchors and
    every swing low since entry) that lies below it and gives a line no bar crosses. The redraw is kept only if it is
    at least as tight as the current line at this bar. A close across the line is an exit signal."""

    def __init__(self, side: int, stop: float, line: Trendline | None, wick_buffer: float) -> None:
        self.side, self.stop, self.line, self.wick_buffer = side, stop, line, wick_buffer
        self.anchors: list[tuple[float, float]] = [(line.x1, line.y1), (line.x2, line.y2)] if line is not None else []

    def closed_across(self, bar: OHLC) -> bool:
        if self.line is None:
            return False
        return self.side * (bar.close - self.line.value(bar.x)) < 0

    def update(self, bar: OHLC, new_pivots: list[Pivot], fine: FineBars, wick_buffer: float) -> None:
        self.wick_buffer = wick_buffer
        want = "L" if self.side > 0 else "H"
        kind = UP if self.side > 0 else DOWN
        for p in new_pivots:
            if p.kind != want:
                continue
            for ax, ay in reversed(self.anchors):
                if ax >= p.x or self.side * (p.price - ay) <= 0:  # needs a lower low (higher high) before it
                    continue
                ln = Trendline("trail", kind, ax, ay, p.x, p.price, p.index, created_x=bar.x)
                if not is_valid(ln, fine):
                    continue
                if self.line is None or self.side * (ln.value(bar.x) - self.line.value(bar.x)) >= 0:
                    self.line = ln
                break
            self.anchors.append((p.x, p.price))
        if self.line is not None:
            cand = self.line.value(bar.x) - self.side * self.wick_buffer
            if self.side * (cand - self.stop) > 0:
                self.stop = cand
