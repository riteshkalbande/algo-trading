"""Order states and legal transitions, loaded from `contracts/oms_transitions.json` (shared with the Node OMS)."""

from __future__ import annotations

import json
from functools import lru_cache

from ..core.schema import CONTRACTS

PENDING_NEW = "PENDING_NEW"
UNKNOWN = "UNKNOWN"
ACKED = "ACKED"
PARTIALLY_FILLED = "PARTIALLY_FILLED"
FILLED = "FILLED"
PENDING_REPLACE = "PENDING_REPLACE"
PENDING_CANCEL = "PENDING_CANCEL"
CANCELED = "CANCELED"
REJECTED = "REJECTED"
EXPIRED = "EXPIRED"


class StateAnomaly(RuntimeError):
    """An order event the state machine does not allow. The OMS halts the symbol and raises a P1 risk event."""


@lru_cache(maxsize=1)
def table() -> dict:
    return json.loads((CONTRACTS / "oms_transitions.json").read_text(encoding="utf-8"))


def transitions() -> dict[str, frozenset[str]]:
    return {k: frozenset(v) for k, v in table()["transitions"].items()}


TERMINAL = frozenset(table()["terminal"])
_T = transitions()


def allowed(src: str, dst: str) -> bool:
    return dst in _T.get(src, frozenset())


def check(src: str, dst: str) -> None:
    if not allowed(src, dst):
        raise StateAnomaly(f"illegal transition {src} -> {dst}")


def is_terminal(state: str) -> bool:
    return state in TERMINAL
