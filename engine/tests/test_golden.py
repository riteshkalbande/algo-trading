"""Golden test: the same manifest gives byte-identical results, in-process, in a fresh interpreter,
and (via the stored golden fingerprint) on any other machine.

Regenerate the fingerprint after an intentional behaviour change:  QUANT_UPDATE_GOLDEN=1 python -m unittest tests.test_golden
"""

import hashlib
import os
import subprocess
import sys
import unittest
from pathlib import Path

from quant.backtest.runner import run_backtest

from .helpers import ENGINE, SYNTH_CONFIG, TempDir, synth_config, synth_dataset

GOLDEN = Path(__file__).resolve().parent / "golden" / "synthetic_trend.sha256"
# Behavioural content only. manifest.json is excluded because it carries the code hash, which
# changes on every edit even when behaviour does not.
CONTENT_FILES = ("equity.csv", "fills.csv", "decisions.jsonl", "metrics.json")


def content_hash(run_dir: Path) -> str:
    h = hashlib.sha256()
    for name in CONTENT_FILES:
        h.update(name.encode() + b"\0" + (run_dir / name).read_bytes() + b"\0")
    return h.hexdigest()


class GoldenTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = TempDir()
        cls.root = cls._tmp.__enter__()
        cls.data_dir = synth_dataset(cls.root)
        cls.cfg = synth_config(cls.data_dir)
        cls.first = run_backtest(cls.cfg, cls.root / "run1")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.__exit__(None, None, None)

    def test_two_runs_identical(self):
        second = run_backtest(synth_config(self.data_dir), self.root / "run2")
        self.assertEqual(self.first.manifest["run_id"], second.manifest["run_id"])
        self.assertEqual(self.first.results_hash, second.results_hash)
        for name in CONTENT_FILES + ("manifest.json", "config.resolved.json"):
            self.assertEqual((self.first.run_dir / name).read_bytes(), (second.run_dir / name).read_bytes(), name)

    def test_fresh_interpreter_identical(self):
        out = self.root / "run_subprocess"
        env = dict(os.environ, PYTHONPATH=str(ENGINE / "src"), PYTHONHASHSEED="12345")
        proc = subprocess.run(
            [sys.executable, "-m", "quant", "backtest", "--config", str(SYNTH_CONFIG), "--data-dir", str(self.data_dir), "--out", str(out)],
            capture_output=True, text=True, env=env, cwd=str(ENGINE), timeout=300,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        run_dir = out / self.first.manifest["run_id"]
        self.assertEqual((run_dir / "results_hash.txt").read_text(encoding="utf-8").strip(), self.first.results_hash)

    def test_matches_golden_fingerprint(self):
        got = content_hash(self.first.run_dir)
        if os.environ.get("QUANT_UPDATE_GOLDEN") == "1" or not GOLDEN.exists():
            GOLDEN.parent.mkdir(exist_ok=True)
            GOLDEN.write_text(got + "\n", encoding="utf-8", newline="\n")
            self.skipTest(f"golden fingerprint written: {got}")
        self.assertEqual(got, GOLDEN.read_text(encoding="utf-8").strip(),
                         "behaviour changed: if intended, regenerate with QUANT_UPDATE_GOLDEN=1")

    def test_different_cost_multiplier_changes_results(self):
        stressed = run_backtest(synth_config(self.data_dir, cost_multiplier=2.0), self.root / "run_2x")
        self.assertNotEqual(stressed.manifest["config_hash"], self.first.manifest["config_hash"])
        self.assertLess(stressed.metrics["full"]["sharpe"], self.first.metrics["full"]["sharpe"])


if __name__ == "__main__":
    unittest.main()
