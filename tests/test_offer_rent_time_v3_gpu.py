"""Focused unit and causal invariant tests for RentTime V3 GPU."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import shutil
import tempfile
import unittest

import numpy as np
import torch

from core.market_intelligence import offer_rent_time_v2 as rent_v2
from core.market_intelligence import offer_rent_time_v2_chart as chart
from core.market_intelligence import offer_rent_time_v3_gpu as gpu_v3
from tests.test_offer_rent_time_v2 import shared_fixture

REPO_ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_COLUMN = "lifetime" + "_seconds"


class ForbiddenConstantV3Tests(unittest.TestCase):
    def test_v3_modules_and_scripts_never_reference_forbidden_column(self) -> None:
        targets = (
            REPO_ROOT / "core" / "market_intelligence" / "offer_rent_time_v3_gpu.py",
            REPO_ROOT / "scripts" / "train_rent_time_v3_gpu.py",
            REPO_ROOT / "scripts" / "run_offer_rent_time_v3_gpu_10d.py",
        )
        for path in targets:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(FORBIDDEN_COLUMN, text.lower(), msg=str(path))
            tree = ast.parse(text, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertNotIn(FORBIDDEN_COLUMN, node.value.lower(), msg=str(path))


class GPUNetForwardTests(unittest.TestCase):
    def test_v3_nets_are_nan_free_for_zero_and_one_offer_prefixes(self) -> None:
        bsz, seq_len, n_h, snap_dim = 4, 32, 3, 24
        cont = torch.randn(bsz, seq_len, gpu_v3.SEQ_CONT_CHANNELS_V3)
        valid = torch.zeros(bsz, seq_len, dtype=torch.bool)
        # row 0: zero valid offers; row 1: one valid offer; rows 2-3: multi-offer prefixes
        valid[1, -1] = True
        valid[2, -8:] = True
        valid[3, :] = True
        ids = {
            "submarket": torch.zeros(bsz, seq_len, dtype=torch.long),
            "side": torch.zeros(bsz, seq_len, dtype=torch.long),
            "quantity": torch.zeros(bsz, seq_len, dtype=torch.long),
            "conditional": torch.zeros(bsz, seq_len, dtype=torch.long),
            "coded_ending": torch.zeros(bsz, seq_len, dtype=torch.long),
            "time_gap": torch.zeros(bsz, seq_len, dtype=torch.long),
        }
        time_ids = {
            "hour": torch.full((bsz,), 12, dtype=torch.long),
            "weekday": torch.full((bsz,), 2, dtype=torch.long),
            "jalali_day": torch.full((bsz,), 15, dtype=torch.long),
        }
        snap = torch.randn(bsz, snap_dim)
        stat = torch.randn(bsz, 12)

        net_v3 = gpu_v3.OfferRentTimeV3GPUNet(
            num_horizons=n_h, snapshot_dim=snap_dim, d_model=64, nhead=4, num_layers=2
        )
        out_v3 = net_v3(cont, ids, valid, time_ids, snap)
        self.assertEqual(tuple(out_v3.shape), (bsz, n_h, 2))
        self.assertTrue(bool(torch.isfinite(out_v3).all()))

        net_pure = gpu_v3.OfferSeqV3GPUNet(
            num_horizons=n_h, hybrid=False, d_model=64, nhead=4, num_layers=2
        )
        out_pure = net_pure(cont, ids, valid)
        self.assertEqual(tuple(out_pure.shape), (bsz, n_h, 2))
        self.assertTrue(bool(torch.isfinite(out_pure).all()))

        net_hyb = gpu_v3.OfferSeqV3GPUNet(
            num_horizons=n_h, hybrid=True, stationary_dim=12, d_model=64, nhead=4, num_layers=2
        )
        out_hyb = net_hyb(cont, ids, valid, time_ids=time_ids, stationary=stat)
        self.assertEqual(tuple(out_hyb.shape), (bsz, n_h, 2))
        self.assertTrue(bool(torch.isfinite(out_hyb).all()))


class SnapshotPromptAndEvalTests(unittest.TestCase):
    def test_snapshot_export_prompts_and_unified_evaluation(self) -> None:
        fixture = shared_fixture()
        tmp = Path(tempfile.mkdtemp(prefix="rent-v3-gpu-test-"))
        self.addCleanup(shutil.rmtree, tmp, True)

        snap_dir = tmp / "snapshot"
        written = gpu_v3.export_gpu_v3_snapshot(
            snap_dir,
            stream=fixture["stream"],
            ds_clean=fixture["ds_clean"],
            test_days=10,
            cutoff_epoch=None,
            embargo_seconds=3_600,
            seq_len=32,
        )
        self.assertTrue(written["snapshot"].exists())
        self.assertTrue(written["prompts"].exists())
        self.assertTrue(written["meta"].exists())

        import pyarrow.parquet as pq

        ptab = pq.read_table(written["prompts"])
        prompts = ptab["prompt"].to_pylist()
        self.assertEqual(len(prompts), fixture["ds_clean"].bar_end_epoch.size)
        self.assertTrue(all(FORBIDDEN_COLUMN not in p.lower() for p in prompts))
        self.assertTrue(all(len(p) < 1200 for p in prompts))

        # Run synthetic CPU V2 baseline to provide v2_result for comparison evaluator
        v2_res = rent_v2.run_rent_time_v2_10d_benchmark(
            stream=fixture["stream"],
            ds_clean=fixture["ds_clean"],
            tape_clean=fixture["tape"],
            test_days=10,
            embargo_seconds=3_600,
            include_baselines=False,
            neural_epochs=2,
            neural_d_model=16,
            neural_layers=1,
            neural_nhead=2,
            seq_len=16,
            n_jobs=1,
            seed=0,
        )

        # Write synthetic GPU model .npz outputs aligned to snapshot val/eval splits
        gpu_out = tmp / "gpu_outputs"
        gpu_out.mkdir(parents=True, exist_ok=True)
        with np.load(written["snapshot"], allow_pickle=False) as z:
            n_val = int(z["val_rows"].size)
            n_eval = int(z["eval_rows"].size)
            n_h = int(z["horizons"].size)
        for m_id in ("rent_neural_v3_gpu", "qwen3_17b_qlora_gpu"):
            np.savez_compressed(
                gpu_out / f"{m_id}.npz",
                pred_val=np.zeros((n_val, n_h), dtype=np.float32),
                pred_eval=np.full((n_eval, n_h), 0.5, dtype=np.float32),
                raw_val=np.zeros((n_val, n_h), dtype=np.float32),
                raw_eval=np.full((n_eval, n_h), 0.5, dtype=np.float32),
                meta_json=np.asarray(
                    [json.dumps({"status": "ok", "elapsed_sec": 1.2, "peak_vram_mib": 900.0})],
                    dtype=str,
                ),
            )

        res_v3 = gpu_v3.evaluate_rent_time_v3_gpu_vs_cpu(
            gpu_outputs_dir=gpu_out,
            stream=fixture["stream"],
            ds_clean=fixture["ds_clean"],
            v2_result=v2_res,
            ohlcv_fixture={},
            test_days=10,
            embargo_seconds=3_600,
            n_jobs=1,
            seed=0,
        )
        bub_key = next(iter(res_v3["bubble_leaderboards"]))
        bub_models = {r["model"] for r in res_v3["bubble_leaderboards"][bub_key]}
        self.assertIn("rent_neural_v3_gpu", bub_models)
        self.assertIn("qwen3_17b_qlora_gpu", bub_models)
        self.assertIn("rent_gpu_consensus", bub_models)

        out_files = gpu_v3.write_rent_time_v3_gpu_outputs(tmp / "report_out", res_v3)
        html_text = out_files["chart"].read_text(encoding="utf-8")
        self.assertIn('data-preset="gpu"', html_text)
        ok, msg = chart.validate_embedded_scripts(html_text)
        self.assertTrue(ok, msg=msg)


if __name__ == "__main__":
    unittest.main()
