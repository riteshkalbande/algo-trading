"""The 3-stage break-and-retest state machine, one per trendline, driven by execution-timeframe bar closes only.

    IDLE --close beyond the line--> BROKEN --wick back into the retest zone--> RETESTING --close holds--> CONFIRMED
                                       |                                          |
                                       +--no retest within max_retest_bars--> EXPIRED
                                                                                  +--close back across--> IDLE

For a falling (DOWN) line the break is bullish: a close above it; the retest zone is low <= line + tol. For a rising
(UP) line everything is mirrored. A line that has never been broken and is crossed by a wick without a close beyond it
fails the zero-intersection rule: the machine reports INVALID and the line is dropped. A line that was broken before (a
failed retest put it back to IDLE) is history, so wicks no longer invalidate it.

Every decision uses the bar's own close, high and low and the line's value at that bar's time: a state can't change
on a price the bar hasn't finished printing.
"""

from __future__ import annotations

from dataclasses import dataclass

IDLE, BROKEN, RETESTING, CONFIRMED, EXPIRED, INVALID = "IDLE", "BROKEN", "RETESTING", "CONFIRMED", "EXPIRED", "INVALID"


@dataclass(frozen=True)
class Transition:
    line_id: str
    index: int  # execution-timeframe bar index
    frm: str
    to: str


@dataclass
class StateConfig:
    max_retest_bars: int = 15
    retest_tol_atr: float = 0.25  # retest zone around the broken line, in execution-timeframe ATRs
    break_tol_atr: float = 0.0  # how far beyond the line a close must be to count as a break (0 = the spec's rule)
    max_entries: int = 1  # confirmations per line; after the last one the line stays CONFIRMED (history)


class BreakRetestStateMachine:
    def __init__(self, line_id: str, side: int, cfg: StateConfig) -> None:
        """side +1: a break is bullish (DOWN line); -1: bearish (UP line)."""
        self.line_id, self.side, self.cfg = line_id, side, cfg
        self.state = IDLE
        self.break_index: int | None = None
        self.retest_index: int | None = None
        self.broken_before = False
        self.entries = 0

    @property
    def terminal(self) -> bool:
        return self.state in (EXPIRED, INVALID) or (self.state == CONFIRMED and self.entries >= self.cfg.max_entries)

    def on_close(self, i: int, high: float, low: float, close: float, line: float, atr: float) -> list[Transition]:
        """Advance on bar i's close. `line` is the line's value at that bar's time."""
        if self.terminal:
            return []
        s, out = self.side, []

        def go(to: str) -> None:
            out.append(Transition(self.line_id, i, self.state, to))
            self.state = to

        eps = 1e-9 * (abs(line) + 1.0)
        beyond_close = s * (close - line)  # > 0: closed on the break side
        if self.state == CONFIRMED:  # max_entries > 1: wait for another retest from the confirmation bar
            self.state, self.break_index = BROKEN, i
            return out
        if self.state == IDLE:
            if beyond_close > self.cfg.break_tol_atr * atr + eps:
                go(BROKEN)
                self.break_index = i
                self.broken_before = True
            elif not self.broken_before and s * ((high if s > 0 else low) - line) > eps:
                go(INVALID)  # a wick crossed a pristine line: it fails the zero-intersection rule
            return out
        # BROKEN: the break bar itself is not a retest
        if i - self.break_index > self.cfg.max_retest_bars:
            go(EXPIRED)
            return out
        if i == self.break_index:
            return out
        extreme = low if s > 0 else high
        if s * (extreme - line) <= self.cfg.retest_tol_atr * atr + eps:  # pulled back into the zone
            go(RETESTING)
            self.retest_index = i
            if beyond_close >= -eps:
                go(CONFIRMED)
                self.entries += 1
            else:
                go(IDLE)  # closed back across: a fakeout, the setup is void
        return out
