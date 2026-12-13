"""Message bus with Redis Streams semantics (blueprint §3.2).

Streams are persistent and ordered; consumers read through consumer groups and must ack. An unacked
message stays pending and is re-delivered (`claim_stale`) to a consumer that restarts, so delivery is
at-least-once and every consumer dedupes (client_order_id, event_id, exec_id, cmd_id).

* `SqliteBus` (default): standard library only, one file shared by the engine and gateway processes
  (WAL mode). Right for one home PC: no extra service to keep running.
* `RedisBus`: the same interface on Redis 7 Streams (`pip install redis`), for when the Node gateway
  arrives and needs to share the bus.
* `ChaosBus`: wraps either and publishes every message twice (chaos test: "duplicate every message").

Keys with a TTL (`set`/`get`) carry heartbeats and the engine lease, like Redis keys.

Streams used: cmd.orders (engine -> gateway), evt.orders / evt.account / evt.risk (gateway -> engine),
ctl.system (operator -> gateway).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, Protocol

CMD_ORDERS = "cmd.orders"
EVT_ORDERS = "evt.orders"
EVT_ACCOUNT = "evt.account"
EVT_RISK = "evt.risk"
CTL_SYSTEM = "ctl.system"
STREAMS = (CMD_ORDERS, EVT_ORDERS, EVT_ACCOUNT, EVT_RISK, CTL_SYSTEM)

Message = tuple[str, dict]


class Bus(Protocol):
    def ensure_group(self, stream: str, group: str, start: str = "0") -> None: ...
    def publish(self, stream: str, msg: dict) -> str: ...
    def read(self, stream: str, group: str, consumer: str, count: int = 100) -> list[Message]: ...
    def ack(self, stream: str, group: str, ids: list[str]) -> None: ...
    def claim_stale(self, stream: str, group: str, consumer: str, min_idle_s: float) -> list[Message]: ...
    def pending(self, stream: str, group: str) -> int: ...
    def tail(self, stream: str, n: int = 20) -> list[Message]: ...
    def set(self, key: str, value: dict, ttl_s: float | None = None) -> None: ...
    def get(self, key: str) -> dict | None: ...
    def delete(self, key: str) -> None: ...
    def close(self) -> None: ...


class SqliteBus:
    def __init__(self, path: Path | str, now: Callable[[], float] = time.time) -> None:
        self.path = str(path)
        self.now = now
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, timeout=30.0, isolation_level=None, check_same_thread=False)
        if self.path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS msgs (id INTEGER PRIMARY KEY AUTOINCREMENT, stream TEXT NOT NULL,
                                             body TEXT NOT NULL, ts REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS msgs_stream ON msgs (stream, id);
            CREATE TABLE IF NOT EXISTS groups (stream TEXT NOT NULL, grp TEXT NOT NULL, last_id INTEGER NOT NULL,
                                               PRIMARY KEY (stream, grp));
            CREATE TABLE IF NOT EXISTS pending (stream TEXT NOT NULL, grp TEXT NOT NULL, id INTEGER NOT NULL,
                                                consumer TEXT NOT NULL, delivered REAL NOT NULL, count INTEGER NOT NULL,
                                                PRIMARY KEY (stream, grp, id));
            CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL, expires REAL);
        """)

    def _tx(self):
        bus = self

        class _Tx:
            def __enter__(self):
                bus._lock.acquire()
                bus._db.execute("BEGIN IMMEDIATE")
                return bus._db

            def __exit__(self, exc_type, exc, tb):
                try:
                    bus._db.execute("ROLLBACK" if exc_type else "COMMIT")
                finally:
                    bus._lock.release()

        return _Tx()

    def ensure_group(self, stream: str, group: str, start: str = "0") -> None:
        with self._tx() as db:
            if db.execute("SELECT 1 FROM groups WHERE stream=? AND grp=?", (stream, group)).fetchone():
                return
            last = 0
            if start == "$":
                row = db.execute("SELECT MAX(id) FROM msgs WHERE stream=?", (stream,)).fetchone()
                last = row[0] or 0
            db.execute("INSERT INTO groups VALUES (?,?,?)", (stream, group, last))

    def publish(self, stream: str, msg: dict) -> str:
        body = json.dumps(msg, sort_keys=True, separators=(",", ":"))
        with self._tx() as db:
            cur = db.execute("INSERT INTO msgs (stream, body, ts) VALUES (?,?,?)", (stream, body, self.now()))
            return str(cur.lastrowid)

    def read(self, stream: str, group: str, consumer: str, count: int = 100) -> list[Message]:
        with self._tx() as db:
            row = db.execute("SELECT last_id FROM groups WHERE stream=? AND grp=?", (stream, group)).fetchone()
            if row is None:
                raise KeyError(f"no group {group!r} on {stream!r}")
            rows = db.execute("SELECT id, body FROM msgs WHERE stream=? AND id>? ORDER BY id LIMIT ?",
                              (stream, row[0], count)).fetchall()
            if rows:
                db.execute("UPDATE groups SET last_id=? WHERE stream=? AND grp=?", (rows[-1][0], stream, group))
                now = self.now()
                db.executemany("INSERT OR REPLACE INTO pending VALUES (?,?,?,?,?,1)",
                               [(stream, group, i, consumer, now) for i, _ in rows])
            return [(str(i), json.loads(body)) for i, body in rows]

    def ack(self, stream: str, group: str, ids: list[str]) -> None:
        if not ids:
            return
        with self._tx() as db:
            db.executemany("DELETE FROM pending WHERE stream=? AND grp=? AND id=?", [(stream, group, int(i)) for i in ids])

    def claim_stale(self, stream: str, group: str, consumer: str, min_idle_s: float) -> list[Message]:
        with self._tx() as db:
            now = self.now()
            rows = db.execute("SELECT p.id, m.body FROM pending p JOIN msgs m ON m.id = p.id "
                              "WHERE p.stream=? AND p.grp=? AND p.delivered <= ? ORDER BY p.id",
                              (stream, group, now - min_idle_s)).fetchall()
            db.executemany("UPDATE pending SET consumer=?, delivered=?, count=count+1 WHERE stream=? AND grp=? AND id=?",
                           [(consumer, now, stream, group, i) for i, _ in rows])
            return [(str(i), json.loads(body)) for i, body in rows]

    def pending(self, stream: str, group: str) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM pending WHERE stream=? AND grp=?", (stream, group)).fetchone()[0]

    def tail(self, stream: str, n: int = 20) -> list[Message]:
        with self._lock:
            rows = self._db.execute("SELECT id, body FROM msgs WHERE stream=? ORDER BY id DESC LIMIT ?", (stream, n)).fetchall()
        return [(str(i), json.loads(b)) for i, b in reversed(rows)]

    def set(self, key: str, value: dict, ttl_s: float | None = None) -> None:
        exp = self.now() + ttl_s if ttl_s is not None else None
        with self._tx() as db:
            db.execute("INSERT OR REPLACE INTO kv VALUES (?,?,?)", (key, json.dumps(value, sort_keys=True), exp))

    def get(self, key: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT value, expires FROM kv WHERE key=?", (key,)).fetchone()
        if row is None or (row[1] is not None and row[1] <= self.now()):
            return None
        return json.loads(row[0])

    def delete(self, key: str) -> None:
        with self._tx() as db:
            db.execute("DELETE FROM kv WHERE key=?", (key,))

    def close(self) -> None:
        with self._lock:
            self._db.close()


class RedisBus:
    """Redis 7 Streams. Optional: needs the `redis` package and a server (infra/docker-compose.yml)."""

    def __init__(self, url: str = "redis://127.0.0.1:6379/0", client=None) -> None:
        if client is None:
            import redis  # optional dependency

            client = redis.Redis.from_url(url, decode_responses=True)
        self.r = client

    def ensure_group(self, stream: str, group: str, start: str = "0") -> None:
        try:
            self.r.xgroup_create(stream, group, id=start, mkstream=True)
        except Exception as e:  # BUSYGROUP: exists already
            if "BUSYGROUP" not in str(e):
                raise

    def publish(self, stream: str, msg: dict) -> str:
        return self.r.xadd(stream, {"body": json.dumps(msg, sort_keys=True, separators=(",", ":"))})

    def read(self, stream: str, group: str, consumer: str, count: int = 100) -> list[Message]:
        resp = self.r.xreadgroup(group, consumer, {stream: ">"}, count=count)
        return [(mid, json.loads(f["body"])) for _, entries in (resp or []) for mid, f in entries]

    def ack(self, stream: str, group: str, ids: list[str]) -> None:
        if ids:
            self.r.xack(stream, group, *ids)

    def claim_stale(self, stream: str, group: str, consumer: str, min_idle_s: float) -> list[Message]:
        resp = self.r.xautoclaim(stream, group, consumer, int(min_idle_s * 1000), start_id="0-0")
        entries = resp[1] if resp else []
        return [(mid, json.loads(f["body"])) for mid, f in entries if f]

    def pending(self, stream: str, group: str) -> int:
        return int(self.r.xpending(stream, group)["pending"])

    def tail(self, stream: str, n: int = 20) -> list[Message]:
        return [(mid, json.loads(f["body"])) for mid, f in reversed(self.r.xrevrange(stream, count=n))]

    def set(self, key: str, value: dict, ttl_s: float | None = None) -> None:
        self.r.set(key, json.dumps(value, sort_keys=True), px=int(ttl_s * 1000) if ttl_s else None)

    def get(self, key: str) -> dict | None:
        v = self.r.get(key)
        return json.loads(v) if v is not None else None

    def delete(self, key: str) -> None:
        self.r.delete(key)

    def close(self) -> None:
        self.r.close()


class ChaosBus:
    """Publishes every message twice: consumers must dedupe."""

    def __init__(self, inner, duplicate: bool = True) -> None:
        self.inner = inner
        self.duplicate = duplicate

    def publish(self, stream: str, msg: dict) -> str:
        mid = self.inner.publish(stream, msg)
        if self.duplicate:
            self.inner.publish(stream, msg)
        return mid

    def __getattr__(self, name):
        return getattr(self.inner, name)
