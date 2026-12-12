"""Data snapshot hashing: the 'data' third of a run manifest."""

from __future__ import annotations

import hashlib

from ..core.money import dec_str
from .bars import MarketData


def snapshot_hash(data: MarketData) -> str:
    """sha256 over the canonical raw content (bars + corporate actions), symbol by symbol."""
    h = hashlib.sha256()
    h.update(f"calendar={data.calendar_name}\n".encode())
    for sym in data.symbols:
        h.update(f"#{sym}\n".encode())
        for b in data.bars[sym]:
            line = ",".join([b.session.isoformat(), dec_str(b.open), dec_str(b.high), dec_str(b.low), dec_str(b.close), dec_str(b.volume)])
            h.update(line.encode() + b"\n")
        for a in data.actions.get(sym, []):
            h.update(f"!{a.ex_date.isoformat()},{a.action},{dec_str(a.value)}\n".encode())
    return h.hexdigest()
