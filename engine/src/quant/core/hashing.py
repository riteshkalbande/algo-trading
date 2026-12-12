"""Canonical JSON and hashing, used for config hashes, manifests, ids and result fingerprints."""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

from .money import dec_str


def _default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return dec_str(obj)
    if isinstance(obj, dt.datetime):
        if obj.tzinfo is None:
            raise ValueError("naive datetime in canonical JSON")
        return obj.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(obj, dt.date):
        return obj.isoformat()
    if isinstance(obj, Path):
        return obj.as_posix()
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    raise TypeError(f"not canonicalizable: {type(obj).__name__}")


def canonical_json(obj: Any) -> str:
    """Sorted keys, no whitespace, Decimals as canonical strings, floats as repr (shortest round-trip)."""
    return json.dumps(obj, default=_default, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def sha256_hex(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def hash_obj(obj: Any) -> str:
    return sha256_hex(canonical_json(obj))


def uuid_from(*parts: str) -> str:
    """Deterministic UUID-shaped id from its inputs."""
    return str(uuid.UUID(hex=sha256_hex("|".join(parts))[:32]))


def short_id(*parts: str, n: int = 24) -> str:
    return sha256_hex("|".join(parts))[:n]


def code_hash(root: Path) -> str:
    """sha256 over every .py file under root (sorted relative paths, CRLF normalised to LF),
    so a Windows checkout and a Linux checkout of the same code agree."""
    h = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts):
        rel = path.relative_to(root).as_posix()
        body = path.read_bytes().replace(b"\r\n", b"\n")
        h.update(rel.encode("utf-8") + b"\0" + body + b"\0")
    return h.hexdigest()
