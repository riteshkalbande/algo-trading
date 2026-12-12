"""PostgreSQL/Timescale persistence (optional: `pip install -e .[db]`). Backtests never need it;
it stores reference data, bar snapshots and the backtest-run registry.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from ..core.hashing import canonical_json
from ..core.money import dec_str
from ..data.bars import MarketData
from ..data.snapshot import snapshot_hash
from ..data.universe import Universe

DEFAULT_DSN = "postgresql://migrator:algo_dev_only@127.0.0.1:55432/algo"  # local dev default, matches infra/docker-compose.yml
MIGRATIONS_DIR = Path(__file__).resolve().parents[4] / "infra" / "migrations"


def _connect(dsn: str | None):
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - depends on optional extra
        raise SystemExit("psycopg is not installed: pip install -e .[db]") from exc
    return psycopg.connect(dsn or os.environ.get("ALGO_DB_DSN", DEFAULT_DSN))


def migrate(dsn: str | None = None, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    applied = []
    with _connect(dsn) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())")
        done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        conn.commit()
        for path in sorted(migrations_dir.glob("*.sql")):
            if path.stem in done:
                continue
            with conn.transaction():
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (path.stem,))
            applied.append(path.stem)
    return applied


def load_snapshot(data: MarketData, universe: Universe, source: str, description: str, dsn: str | None = None) -> int:
    """Insert instruments (if new), one data snapshot and all its bars + actions. Idempotent on content hash."""
    content = snapshot_hash(data)
    with _connect(dsn) as conn, conn.transaction():
        row = conn.execute("SELECT snapshot_id FROM data_snapshots WHERE content_hash = %s", (content,)).fetchone()
        if row:
            return row[0]
        snap_id = conn.execute(
            "INSERT INTO data_snapshots (content_hash, description) VALUES (%s, %s) RETURNING snapshot_id", (content, description)
        ).fetchone()[0]
        for sym in data.symbols:
            inst = universe.get(sym)
            first = data.bars[sym][0]
            r = conn.execute("SELECT instrument_id FROM instruments WHERE symbol = %s AND venue = %s", (sym, universe.calendar)).fetchone()
            if r:
                iid = r[0]
            else:
                iid = conn.execute(
                    "INSERT INTO instruments (symbol, venue, asset_class, currency, multiplier, tick_size, lot_size, sector, valid_from) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING instrument_id",
                    (sym, universe.calendar, inst.asset_class, inst.currency, inst.multiplier, inst.tick_size, inst.lot_size, inst.sector,
                     first.ts),
                ).fetchone()[0]
            with conn.cursor().copy(
                "COPY bars (instrument_id, timeframe, ts, session, open, high, low, close, volume, source, snapshot_id) FROM STDIN"
            ) as copy:
                for b in data.bars[sym]:
                    copy.write_row((iid, "1d", b.ts, b.session, b.open, b.high, b.low, b.close, b.volume, source, snap_id))
            for a in data.actions.get(sym, []):
                conn.execute(
                    "INSERT INTO corporate_actions (instrument_id, ex_date, action, ratio, cash, snapshot_id) VALUES (%s,%s,%s,%s,%s,%s)",
                    (iid, a.ex_date, a.action, a.value if a.action == "split" else None, a.value if a.action == "dividend" else None, snap_id),
                )
        return snap_id


def save_run(manifest: dict, resolved_config: dict, metrics: dict, results_hash: str, dsn: str | None = None) -> bool:
    """Insert into backtest_runs. Returns False if this run_id is already registered (same manifest)."""
    with _connect(dsn) as conn, conn.transaction():
        snap = conn.execute("SELECT snapshot_id FROM data_snapshots WHERE content_hash = %s", (manifest["data_snapshot_hash"],)).fetchone()
        cur = conn.execute(
            "INSERT INTO backtest_runs (run_id, code_hash, git_sha, config_hash, data_snapshot_hash, snapshot_id, seed, cost_model_version, "
            "engine_version, config, metrics, results_hash) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s) "
            "ON CONFLICT (run_id) DO NOTHING",
            (manifest["run_id"], manifest["code_hash"], manifest["git_sha"], manifest["config_hash"], manifest["data_snapshot_hash"],
             snap[0] if snap else None, manifest["seed"], manifest["cost_model_version"], manifest["engine_version"],
             canonical_json(resolved_config), json.dumps(metrics, sort_keys=True), results_hash),
        )
        return cur.rowcount == 1


__all__ = ["migrate", "load_snapshot", "save_run", "dec_str"]
