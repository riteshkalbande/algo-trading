from __future__ import annotations

import datetime as dt
import shutil
import tempfile
from pathlib import Path

from quant.backtest.config import load_config
from quant.data.synthetic import generate

ENGINE = Path(__file__).resolve().parents[1]
SYNTH_CONFIG = ENGINE / "config" / "trend_synthetic.toml"
SYMBOLS = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]


class TempDir:
    def __enter__(self) -> Path:
        self.path = Path(tempfile.mkdtemp(prefix="quant-test-"))
        return self.path

    def __exit__(self, *exc) -> None:
        shutil.rmtree(self.path, ignore_errors=True)


def synth_dataset(root: Path, *, seed: int = 7, sessions: int = 1500, trend_strength: float = 1.0,
                  with_actions: bool = True) -> Path:
    data = root / f"synth_{seed}_{trend_strength}"
    generate(
        data, SYMBOLS, n_sessions=sessions, seed=seed, trend_strength=trend_strength,
        dividend_symbols=("BBB", "DDD") if with_actions else (),
        split=("CCC", dt.date(2002, 6, 3), 2) if with_actions else None,
    )
    return data


def synth_config(data_dir: Path, **overrides):
    return load_config(SYNTH_CONFIG, {"data_dir": str(data_dir), **overrides})
