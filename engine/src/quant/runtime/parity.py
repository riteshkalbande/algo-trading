"""Nightly parity (blueprint M3 exit criterion: signals and targets 100 % identical to a shadow backtest).

Every paper decision is replayed from scratch in a fresh engine, on the exact data snapshot and the exact
account rows it used, and must reproduce the recorded decision byte for byte (canonical-JSON hash of the
whole record: forecasts, features, sizing, risk adjustments, targets, orders) and the same order ids.
A difference means non-determinism or code drift between the decision and now; the report names the
fields that moved. Decisions verified once are remembered (`parity/verified.json`), so a night replays only
what is new unless `full=True`.

The optional revision check replays every decision on today's data instead and lists the ones whose
outcome would differ: that measures vendor data revisions (it is informational, not a failure).
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from ..core.hashing import hash_obj, short_id
from ..oms.oms import iso
from .paper import AccountHistory, PaperConfig, PaperState, replay


def _latest_decisions(state: PaperState) -> list[dict]:
    by_session: dict[str, dict] = {}
    for row in state.ledger.rows("decisions"):
        by_session[row["session"]] = row  # the last decision recorded for a session is the one that traded
    return [by_session[k] for k in sorted(by_session)]


def _diff(a, b, path: str = "", out: list | None = None, limit: int = 20) -> list[str]:
    out = [] if out is None else out
    if len(out) >= limit:
        return out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            _diff(a.get(k), b.get(k), f"{path}.{k}", out, limit)
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)):
            _diff(x, y, f"{path}[{i}]", out, limit)
    elif a != b:
        out.append(f"{path}: recorded {a!r} vs replay {b!r}")
    return out


def run_parity(pcfg: PaperConfig, full: bool = False, revisions: bool = False,
               now: dt.datetime | None = None) -> dict:
    state = PaperState(pcfg.state_dir)
    st = state.load()
    pdir = pcfg.state_dir / "parity"
    pdir.mkdir(exist_ok=True)
    vfile = pdir / "verified.json"
    verified = json.loads(vfile.read_text(encoding="utf-8")) if vfile.exists() else {}
    base_cfg = pcfg.strategy()
    report = {"ts": iso(now or dt.datetime.now(dt.timezone.utc)), "strategy_identity": st["strategy_identity"],
              "checked": 0, "identical": 0, "skipped": 0, "mismatches": [], "revisions": []}
    for row in _latest_decisions(state):
        if not full and verified.get(row["decision_id"]) == row["record_hash"]:
            report["skipped"] += 1
            continue
        report["checked"] += 1
        snap = pcfg.state_dir / "snapshots" / row["data_snapshot"] / base_cfg.data_dir.name
        ok, detail = _replay_matches(pcfg, state, row, snap)
        if ok:
            report["identical"] += 1
            verified[row["decision_id"]] = row["record_hash"]
        else:
            report["mismatches"].append({"session": row["session"], "decision_id": row["decision_id"], "diff": detail})
    if revisions:
        for row in _latest_decisions(state):
            ok, detail = _replay_matches(pcfg, state, row, None)
            if not ok:
                report["revisions"].append({"session": row["session"], "diff": detail[:5]})
    vfile.write_text(json.dumps(verified, indent=1, sort_keys=True), encoding="utf-8", newline="\n")
    total = len(_latest_decisions(state))
    report["decisions"] = total
    report["parity_pct"] = 100.0 if not report["checked"] else 100.0 * report["identical"] / report["checked"]
    day = (now or dt.datetime.now(dt.timezone.utc)).date().isoformat()
    (pdir / f"{day}.json").write_text(json.dumps(report, indent=1, sort_keys=True), encoding="utf-8", newline="\n")
    return report


def _replay_matches(pcfg: PaperConfig, state: PaperState, row: dict, data_dir: Path | None) -> tuple[bool, list[str]]:
    session = dt.date.fromisoformat(row["session"])
    start = dt.date.fromisoformat(row["start"])
    cfg = pcfg.strategy(end=session, start=start, data_dir=data_dir)
    history = AccountHistory.from_ledger(state.ledger, until_row=row["account_row"])
    eng, res = replay(cfg, history, start, session)
    if not res.decisions or res.decisions[-1]["session"] != session:
        return False, ["replay took no decision on this session"]
    rec = res.decisions[-1]
    coids = [o.client_order_id if not row.get("retry") else short_id(o.client_order_id, "retry", row["retry"])
             for o in sorted(eng.broker.pending, key=lambda x: x.client_order_id)]
    if hash_obj(rec) == row["record_hash"] and coids == row["commands"]:
        return True, []
    detail = _diff(row["record"], json.loads(_canon(rec)))
    if coids != row["commands"]:
        detail.append(f"orders: recorded {row['commands']} vs replay {coids}")
    return False, detail or ["record hash differs"]


def _canon(rec: dict) -> str:
    from ..core.hashing import canonical_json

    return canonical_json(rec)
