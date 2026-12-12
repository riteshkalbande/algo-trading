"""Run manifests: (code hash, config hash, data snapshot hash, seed, cost-model version) ⇒ results."""

from __future__ import annotations

import subprocess
from pathlib import Path

from ..core.hashing import code_hash, hash_obj, uuid_from
from ..execution.costs import VERSION as COST_VERSION

ENGINE_VERSION = "m1.0"
SRC_ROOT = Path(__file__).resolve().parents[1]  # .../src/quant


def git_sha(path: Path) -> str | None:
    """The algo-trading tree has no git repo of its own today; returns None in that case."""
    try:
        top = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=5)
        if top.returncode != 0 or Path(top.stdout.strip()).resolve() != path.resolve():
            return None
        out = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def build_manifest(config_hash: str, data_snapshot_hash: str, seed: int) -> dict:
    m = {
        "schema_version": 1,
        "code_hash": code_hash(SRC_ROOT),
        "git_sha": git_sha(SRC_ROOT.parents[2]),
        "config_hash": config_hash,
        "data_snapshot_hash": data_snapshot_hash,
        "seed": seed,
        "cost_model_version": COST_VERSION,
        "engine_version": ENGINE_VERSION,
    }
    identity = {k: m[k] for k in ("code_hash", "config_hash", "data_snapshot_hash", "seed", "cost_model_version", "engine_version")}
    m["run_id"] = uuid_from(hash_obj(identity))
    return m
