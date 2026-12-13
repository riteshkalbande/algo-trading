"""Qualitative behaviour on synthetic data, calibration hygiene, and contract-schema conformance."""

import datetime as dt
import json
import unittest
from pathlib import Path

from quant.backtest.calibrate import calibrate, diversification_multiplier
from quant.backtest.runner import run_backtest

from .helpers import TempDir, synth_config, synth_dataset

SCHEMAS = Path(__file__).resolve().parents[2] / "contracts" / "schemas"


class TrendBehaviourTest(unittest.TestCase):
    def test_finds_trends_and_not_noise(self):
        with TempDir() as root:
            trending = run_backtest(synth_config(synth_dataset(root, seed=11, trend_strength=1.0))).metrics["full"]
            noise = run_backtest(synth_config(synth_dataset(root, seed=11, trend_strength=0.0))).metrics["full"]
        self.assertGreater(trending["sharpe"], 0.3)
        self.assertLess(noise["sharpe"], trending["sharpe"] - 0.3)
        # vol targeting keeps realised vol in a sane band around the 15 % target
        self.assertGreater(trending["ann_vol"], 0.05)
        self.assertLess(trending["ann_vol"], 0.30)
        self.assertLessEqual(trending["max_gross_leverage"], 2.05)


class CalibrationTest(unittest.TestCase):
    def test_uses_only_training_window(self):
        with TempDir() as root:
            cfg = synth_config(synth_dataset(root))
            train_end = dt.date(2004, 12, 31)
            cal = calibrate(cfg, train_end)
            self.assertEqual(cal["train_end"], "2004-12-31")
            for v in list(cal["ewmac_scalars"].values()) + [cal["tsmom_scalar"], cal["fdm"], cal["idm"]]:
                self.assertGreater(v, 0)
            self.assertLessEqual(cal["idm"], 2.5)
            # changing data after train_end cannot change the calibration
            for p in cfg.data_dir.glob("*.csv"):
                lines = p.read_text(encoding="utf-8").splitlines()
                kept = [ln for ln in lines if ln[:10] <= "2004-12-31" or not ln[:1].isdigit()]
                p.write_text("\n".join(kept) + "\n", encoding="utf-8", newline="\n")
            self.assertEqual(calibrate(cfg, train_end), cal)

    def test_diversification_multiplier(self):
        self.assertAlmostEqual(diversification_multiplier([[1, 0], [0, 1]]), 2 ** 0.5, places=12)
        self.assertAlmostEqual(diversification_multiplier([[1, 1], [1, 1]]), 1.0, places=12)
        self.assertAlmostEqual(diversification_multiplier([[1, -0.5], [-0.5, 1]]), 2 ** 0.5, places=12)  # floored at 0
        self.assertEqual(diversification_multiplier([[1, 0, 0, 0, 0, 0, 0, 0]] * 1 + [[0] * 8] * 7, cap=2.5), 2.5)


class ContractTest(unittest.TestCase):
    def test_schemas_are_well_formed(self):
        names = sorted(p.name for p in SCHEMAS.glob("*.json"))
        self.assertEqual(names, ["account_snapshot.json", "backtest_run.json", "bar.json", "control_command.json", "decision.json",
                                 "fill.json", "heartbeat.json", "order_command.json", "order_event.json", "risk_event.json",
                                 "risk_limits.json"])
        for p in SCHEMAS.glob("*.json"):
            s = json.loads(p.read_text(encoding="utf-8"))
            self.assertIn("title", s)
            self.assertTrue(set(s["required"]) <= set(s["properties"]), p.name)

    def test_engine_outputs_carry_contract_fields(self):
        decision = json.loads((SCHEMAS / "decision.json").read_text(encoding="utf-8"))
        manifest_schema = json.loads((SCHEMAS / "backtest_run.json").read_text(encoding="utf-8"))
        with TempDir() as root:
            out = run_backtest(synth_config(synth_dataset(root, sessions=600)), root / "runs")
            rec = out.result.decisions[-1]
            required = set(decision["required"]) - {"schema_version"}
            self.assertTrue(required <= set(rec), required - set(rec))
            inst_required = set(decision["properties"]["instruments"]["additionalProperties"]["required"])
            for sym, item in rec["instruments"].items():
                self.assertTrue(inst_required <= set(item), sym)
            self.assertTrue(set(manifest_schema["required"]) <= set(out.manifest))
            header = (out.run_dir / "fills.csv").read_text(encoding="utf-8").splitlines()[0].split(",")
            for field in ("exec_id", "client_order_id", "symbol", "side", "qty", "px", "commission", "spread", "impact", "reg_fee"):
                self.assertIn(field, header)


if __name__ == "__main__":
    unittest.main()
