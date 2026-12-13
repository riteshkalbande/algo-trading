"""Strategy interface. A strategy sees bars and a Context and returns forecasts; it never sizes in cash,
touches a broker, or reads a clock (principles P1/P2). Sizing lives in quant.portfolio.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

from ..core.context import Context
from ..data.bars import Bar


@dataclass(frozen=True)
class Forecast:
    symbol: str
    value: float  # in [-20, +20]; 10 = an average-strength long
    sigma_ann: float  # the vol estimate the strategy used, so sizing is consistent with the signal
    sigma_daily: float
    features: Mapping[str, float] = field(default_factory=dict)
    # Weight-mode strategies (Strategy H) give a target share of NAV instead of a vol-scaled forecast, and
    # `hold` = keep the current position untouched (no rebalancing). None = the usual forecast sizing.
    target_weight: float | None = None
    hold: bool = False
    target_qty: float | None = None  # weight mode with an exact quantity (Strategy M); overrides target_weight


class Strategy:
    strategy_id: str = "base"

    def on_bar(self, bar: Bar) -> None:
        """Called once per bar, in time order, when the bar's close becomes visible."""

    def forecasts(self, ctx: Context) -> dict[str, Forecast]:  # pragma: no cover - interface
        """Called at the decision point. Return forecasts only for instruments that are ready."""
        raise NotImplementedError
