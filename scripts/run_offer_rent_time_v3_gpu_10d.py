"""Server-side CLI for RentTime V3 GPU snapshot export and unified CPU-vs-GPU evaluation."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import tempfile

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.market_intelligence import bubble_lab_shadow as shadow  # noqa: E402
from core.market_intelligence import offer_rent_time_v2 as rent_v2  # noqa: E402
from core.market_intelligence import offer_rent_time_v2_chart as chart  # noqa: E402
from core.market_intelligence import offer_rent_time_v3_gpu as gpu_v3  # noqa: E402

DEFAULT_DATA_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/data"
)
DEFAULT_TAIL_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab-shadow/tail_cache"
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export frozen GPU snapshot or evaluate GPU outputs against CPU V2"
    )
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    parser.add_argument("--tail-dir", default=str(DEFAULT_TAIL_DIR))
    parser.add_argument("--ohlcv-db", default=str(rent_v2.DEFAULT_OHLCV_DB))
    parser.add_argument("--v2-results-dir", default=str(gpu_v3.DEFAULT_V2_OUTPUT_DIR))
    parser.add_argument("--output-dir", default=str(gpu_v3.DEFAULT_V3_OUTPUT_DIR))
    parser.add_argument("--snapshot-dir", default="")
    parser.add_argument("--gpu-outputs-dir", default="")
    parser.add_argument("--export-only", action="store_true")
    parser.add_argument("--eval-only", action="store_true")
    parser.add_argument("--n-jobs", type=int, default=12)
    parser.add_argument("--seed", type=int, default=0)
    return parser.parse_args(argv)


def _log(msg: str) -> None:
    print(f"[offer-rent-time-v3-gpu-10d] {msg}", flush=True)


def _stage_merged_parquets(data_dir: Path, tail_dir: Path, work_dir: Path) -> tuple[Path, Path]:
    has_tail = (tail_dir / "offers.parquet").exists() and (tail_dir / "quotes.parquet").exists()
    if has_tail:
        merged_offers, merged_quotes, stats = shadow.merge_archive_and_tail(
            data_dir, tail_dir, work_dir
        )
        _log(
            "merged archive+tail: "
            f"offers={stats.get('archive_offers')}->{stats.get('merged_offers')} "
            f"quotes={stats.get('archive_quotes')}->{stats.get('merged_quotes')}"
        )
        return Path(merged_offers), Path(merged_quotes)
    _log("no tail cache parquets found; using the frozen archive exports")
    return data_dir / "offers.parquet", data_dir / "quotes.parquet"


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out_dir = Path(args.output_dir)
    snap_dir = Path(args.snapshot_dir) if args.snapshot_dir else out_dir / "snapshot"
    gpu_dir = Path(args.gpu_outputs_dir) if args.gpu_outputs_dir else out_dir / "gpu_outputs"

    with tempfile.TemporaryDirectory(prefix="rent-time-v3-merged-") as tmp:
        offers_pq, quotes_pq = _stage_merged_parquets(
            Path(args.data_dir), Path(args.tail_dir), Path(tmp)
        )
        if args.export_only or not args.eval_only:
            _log(f"exporting frozen GPU snapshot (cutoff={gpu_v3.DEFAULT_CUTOFF_EPOCH}, seq_len={gpu_v3.SEQ_LEN_V3})…")
            written = gpu_v3.export_gpu_v3_snapshot(
                snap_dir,
                offers_parquet=offers_pq,
                quotes_parquet=quotes_pq,
                cutoff_epoch=gpu_v3.DEFAULT_CUTOFF_EPOCH,
                embargo_seconds=gpu_v3.DEFAULT_EMBARGO_SECONDS,
                seq_len=gpu_v3.SEQ_LEN_V3,
            )
            for k, p in written.items():
                _log(f"wrote {k}: {p} ({p.stat().st_size} B)")
            if args.export_only:
                return 0

        _log("evaluating GPU V3 outputs side-by-side against all 22 CPU V2 models…")
        result = gpu_v3.evaluate_rent_time_v3_gpu_vs_cpu(
            gpu_outputs_dir=gpu_dir,
            v2_results_dir=Path(args.v2_results_dir),
            snapshot_dir=snap_dir,
            offers_parquet=offers_pq,
            quotes_parquet=quotes_pq,
            ohlcv_db_path=Path(args.ohlcv_db),
            n_jobs=int(args.n_jobs),
            seed=int(args.seed),
            progress=_log,
        )
        paths = gpu_v3.write_rent_time_v3_gpu_outputs(out_dir, result)
        html_text = paths["chart"].read_text(encoding="utf-8")
        ok, js_msg = chart.validate_embedded_scripts(html_text)
        _log(f"chart node --check: ok={ok} ({js_msg})")
        if not ok:
            raise SystemExit(js_msg)
        for name, p in paths.items():
            _log(f"wrote {name}: {p}")

        gate = result.get("promotion_gate") or {}
        _log(f"PROMOTION GATE: verdict={gate.get('verdict')} best={gate.get('best_combined_model')} ({gate.get('best_combined_mae_toman')} T vs CPU {gate.get('cpu_champion_mae_toman')} T)")
        price_key = next(iter(result.get("price_leaderboards") or {}), None)
        if price_key:
            _log(f"TOP 12 PRICE [{price_key}] (best -> worst):")
            for r in (result["price_leaderboards"][price_key] or [])[:12]:
                _log(f"  {r.get('rank'):2d}. {r.get('model'):30s} mae={r.get('mae_toman')} skill={r.get('skill_pct')}% dir={r.get('dir_acc')}")
        bub_key = next(iter(result.get("bubble_leaderboards") or {}), None)
        if bub_key:
            _log(f"TOP 12 PURE BUBBLE [{bub_key}] (best -> worst):")
            for r in (result["bubble_leaderboards"][bub_key] or [])[:12]:
                _log(f"  {r.get('rank'):2d}. {r.get('model'):30s} mae_bps={r.get('mae_bps')} skill={r.get('skill_pct')}% dir={r.get('dir_acc')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
