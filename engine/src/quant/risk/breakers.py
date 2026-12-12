"""Simulated circuit breakers (blueprint §2.2), evaluated on each session's close after mark-to-market.

States, from least to most severe:
  ARMED         normal trading
  NO_NEW_RISK   daily soft breaker: only risk-reducing orders this session; re-arms next session
  HALT          weekly loss or max drawdown: only risk-reducing orders until re-armed
  FLATTEN_HALT  daily hard breaker: flatten every position, then HALT until re-armed

HALT and FLATTEN_HALT latch. Live, an operator re-arms with a written reason; in a backtest the
re-arm is simulated after `simulated_rearm_sessions` sessions, and the high-water mark and the
week's reference NAV are rebased to the NAV at re-arm (the operator accepted that loss).

Daily data only shows close-to-close losses: a breach during the session is seen at the close and
acted on at the next fill, so the simulated loss at trip can be larger than the threshold.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from .limits import RiskLimits

ARMED = "ARMED"
NO_NEW_RISK = "NO_NEW_RISK"
HALT = "HALT"
FLATTEN_HALT = "FLATTEN_HALT"

SEVERITY = {ARMED: 0, NO_NEW_RISK: 1, HALT: 2, FLATTEN_HALT: 3}


@dataclass(frozen=True)
class BreakerStatus:
    state: str
    trip: str | None  # breaker that tripped on this close: daily_soft | daily_hard | weekly | max_drawdown
    daily_return: float
    weekly_return: float
    drawdown: float  # <= 0, from the high-water mark
    rearmed: bool = False

    @property
    def allows_new_risk(self) -> bool:
        return self.state == ARMED

    @property
    def flatten(self) -> bool:
        return self.state == FLATTEN_HALT

    def to_dict(self) -> dict:
        return {"state": self.state, "trip": self.trip, "daily_return": self.daily_return,
                "weekly_return": self.weekly_return, "drawdown": self.drawdown, "rearmed": self.rearmed}


class CircuitBreakers:
    def __init__(self, limits: RiskLimits) -> None:
        self.limits = limits
        self.latched: str | None = None  # HALT while a latched breaker waits for re-arm
        self.latched_sessions = 0
        self.prev_nav: float | None = None
        self.hwm: float | None = None
        self.week: tuple[int, int] | None = None
        self.week_ref: float | None = None  # NAV at the last close of the previous week
        self.trips: dict[str, int] = {"daily_soft": 0, "daily_hard": 0, "weekly": 0, "max_drawdown": 0}
        self.sessions_halted = 0
        self.sessions_no_new_risk = 0

    def on_close(self, session: dt.date, nav: float) -> BreakerStatus:
        if self.prev_nav is None:
            self.prev_nav = self.hwm = self.week_ref = nav
            self.week = session.isocalendar()[:2]
        week = session.isocalendar()[:2]
        if week != self.week:
            self.week = week
            self.week_ref = self.prev_nav
        daily = nav / self.prev_nav - 1.0
        weekly = nav / self.week_ref - 1.0
        self.hwm = max(self.hwm, nav)
        dd = nav / self.hwm - 1.0
        self.prev_nav = nav

        lim = self.limits
        if self.latched is not None:
            self.latched_sessions += 1
            if self.latched_sessions < lim.simulated_rearm_sessions:
                self.sessions_halted += 1
                return BreakerStatus(HALT, None, daily, weekly, dd)
            # simulated operator re-arm: the loss so far is accepted, the references restart here
            self.latched = None
            self.latched_sessions = 0
            self.hwm = self.week_ref = nav
            return self._evaluate(daily, 0.0, 0.0, rearmed=True)
        return self._evaluate(daily, weekly, dd)

    def _evaluate(self, daily: float, weekly: float, dd: float, rearmed: bool = False) -> BreakerStatus:
        lim = self.limits
        if daily <= -lim.daily_hard_loss:
            return self._latch("daily_hard", FLATTEN_HALT, daily, weekly, dd, rearmed)
        if weekly <= -lim.weekly_loss:
            return self._latch("weekly", HALT, daily, weekly, dd, rearmed)
        if dd <= -lim.max_drawdown:
            return self._latch("max_drawdown", HALT, daily, weekly, dd, rearmed)
        if daily <= -lim.daily_soft_loss:
            self.trips["daily_soft"] += 1
            self.sessions_no_new_risk += 1
            return BreakerStatus(NO_NEW_RISK, "daily_soft", daily, weekly, dd, rearmed)
        return BreakerStatus(ARMED, None, daily, weekly, dd, rearmed)

    def _latch(self, trip: str, state: str, daily: float, weekly: float, dd: float, rearmed: bool) -> BreakerStatus:
        self.trips[trip] += 1
        self.latched = HALT
        self.latched_sessions = 0
        self.sessions_halted += 1
        return BreakerStatus(state, trip, daily, weekly, dd, rearmed)

    def summary(self) -> dict:
        return {"trips": dict(self.trips), "sessions_halted": self.sessions_halted,
                "sessions_no_new_risk": self.sessions_no_new_risk}
