"""Append-only, hash-chained JSONL ledger (blueprint §2.6), the M3 default store (file-based, like run storage).

One file per table under `<state_dir>/ledger/`. Every row carries `prev_hash` and
`row_hash = sha256(prev_hash || canonical_json(row))`, so editing or deleting any row breaks the chain from
that row on (`verify`). Rows are flushed and fsynced before `append` returns: the OMS writes a transition
to the ledger before it acknowledges the message that caused it.

Each table has exactly one writer process (gateway: orders, order_events, fills, risk_events,
control_events; engine: decisions, accounts). Readers in other processes only read.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterator

from ..core.hashing import canonical_json, sha256_hex

GENESIS = "0" * 64
TABLES = ("orders", "order_events", "fills", "risk_events", "control_events", "decisions", "accounts")


class LedgerError(RuntimeError):
    pass


def row_hash(prev: str, row: dict) -> str:
    return sha256_hex(prev + canonical_json(row))


class Ledger:
    def __init__(self, root: Path, fsync: bool = True) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.fsync = fsync
        self._head: dict[str, str] = {}

    def path(self, table: str) -> Path:
        if table not in TABLES:
            raise LedgerError(f"unknown ledger table {table!r}")
        return self.root / f"{table}.jsonl"

    def head(self, table: str) -> str:
        if table not in self._head:
            last = GENESIS
            for row in self.rows(table):
                last = row["row_hash"]
            self._head[table] = last
        return self._head[table]

    def append(self, table: str, row: dict) -> dict:
        if "prev_hash" in row or "row_hash" in row:
            raise LedgerError("rows must not carry their own hashes")
        prev = self.head(table)
        body = json.loads(canonical_json(row))  # Decimals and datetimes as canonical strings
        out = {**body, "prev_hash": prev, "row_hash": row_hash(prev, body)}
        line = json.dumps(out, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
        with open(self.path(table), "a", encoding="utf-8", newline="\n") as f:
            f.write(line)
            f.flush()
            if self.fsync:
                os.fsync(f.fileno())
        self._head[table] = out["row_hash"]
        return out

    def rows(self, table: str) -> Iterator[dict]:
        p = self.path(table)
        if not p.exists():
            return iter(())
        return (json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip())

    def verify(self, table: str) -> int:
        """Check the whole chain; returns the row count, raises LedgerError at the first broken row."""
        prev = GENESIS
        n = 0
        for n, row in enumerate(self.rows(table), start=1):
            body = {k: v for k, v in row.items() if k not in ("prev_hash", "row_hash")}
            if row.get("prev_hash") != prev or row.get("row_hash") != row_hash(prev, body):
                raise LedgerError(f"{table}: hash chain broken at row {n}")
            prev = row["row_hash"]
        return n

    def verify_all(self) -> dict[str, int]:
        return {t: self.verify(t) for t in TABLES if self.path(t).exists()}
