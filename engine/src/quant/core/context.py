"""Context handed to strategies. It carries no broker, no DB handle and no wall clock (principle P1)."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping

from .pit import PointInTimeView


@dataclass(frozen=True)
class Context:
    mode: str  # backtest | paper | live
    view: PointInTimeView
    session: dt.date
    nav: Decimal
    positions: Mapping[str, Decimal]

    @property
    def now(self) -> dt.datetime:
        return self.view.now
