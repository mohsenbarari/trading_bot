"""CLI for Herat Pattern Discovery + TA Engine V2 + GPU/CPU 10-day Benchmark."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.market_intelligence import herat_pattern_ta_v2 as herat_v2  # noqa: E402
from core.market_intelligence import herat_pattern_ta_v2_chart as herat_chart  # noqa: E402


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export frozen Herat V2 GPU snapshot or evaluate CPU+GPU models"
    )
    parser.add_argument("--ohlcv-db", default=str(herat_v2.DEFAULT_OHLCV_DB))
    parser.add_argument("--output-dir", default=str(herat_v2.DEFAULT_OUTPUT_DIR))
    parser.add_argument("--snapshot-dir", default="")
    parser.add_argument("--gpu-outputs-dir", default="")
    parser.add_argument("--v2-results-dir", default=str(herat_v2.DEFAULT_V2_OUTPUT_DIR))
    parser.add_argument("--v3-results-dir", default=str(herat_v2.DEFAULT_V3_OUTPUT_DIR))
    parser.add_argument("--export-only", action="store_true")
    parser.add_argument("--eval-only", action="store_true")
    parser.add_argument("--n-jobs", type=int, default=12)
    parser.add_argument("--seed", type=int, default=0)
    return parser.parse_args(argv)


def _log(msg: str) -> None:
    print(f"[herat-ta-v2-10d] {msg}", flush=True)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out_dir = Path(args.output_dir)
    snap_dir = Path(args.snapshot_dir) if args.snapshot_dir else out_dir / "snapshot"
    gpu_dir = Path(args.gpu_outputs_dir) if args.gpu_outputs_dir else out_dir / "gpu_outputs"

    if args.export_only or not args.eval_only:
        _log("building causal Herat domain + TA V2 + pattern dataset for snapshot export…")
        written = herat_v2.export_herat_v2_snapshot(
            snap_dir,
            ohlcv_db_path=Path(args.ohlcv_db),
            cutoff_epoch=herat_v2.DEFAULT_CUTOFF_EPOCH,
            last_bar_epoch=herat_v2.DEFAULT_LAST_BAR_EPOCH,
            embargo_seconds=herat_v2.DEFAULT_EMBARGO_SECONDS,
            seq_len=herat_v2.SEQ_LEN_HERAT,
        )
        for k, p in written.items():
            _log(f"wrote {k}: {p} ({p.stat().st_size} B)")
        if args.export_only:
            return 0

    _log("evaluating Herat Patterns + TA V2 (CPU + GPU) + Joint V4 Abshodeh…")
    result = herat_v2.evaluate_herat_pattern_ta_v2_10d(
        ohlcv_db_path=Path(args.ohlcv_db),
        gpu_outputs_dir=gpu_dir,
        v2_results_dir=Path(args.v2_results_dir),
        v3_results_dir=Path(args.v3_results_dir),
        output_dir=out_dir,
        use_full_joint_v4=True,
        n_jobs=int(args.n_jobs),
        seed=int(args.seed),
        progress=_log,
    )
    paths = herat_chart.write_herat_ta_v2_outputs(result, out_dir)
    for k, p in paths.items():
        _log(f"wrote {k}: {p} ({p.stat().st_size} B)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
