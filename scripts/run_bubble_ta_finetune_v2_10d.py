"""Isolated 10-day frozen-cutoff benchmark CLI for Forensic Fine-Tuning V2."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import tempfile

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.market_intelligence import bubble_lab_shadow as shadow  # noqa: E402
from core.market_intelligence import bubble_ta_finetune_v2 as ftv2  # noqa: E402

DEFAULT_DATA_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/data"
)
DEFAULT_TAIL_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab-shadow/tail_cache"
)
DEFAULT_OUT_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/finetune-v2-10d"
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run isolated Forensic Fine-Tuning V2 10-day cutoff benchmark"
    )
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    parser.add_argument("--tail-dir", default=str(DEFAULT_TAIL_DIR))
    parser.add_argument("--ohlcv-db", default=str(ftv2.DEFAULT_OHLCV_DB))
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--sync-tail", action="store_true")
    parser.add_argument("--lookback-days", type=int, default=12)
    parser.add_argument("--horizons", default=",".join(ftv2.SHADOW_PASS_HORIZONS))
    parser.add_argument("--joint-horizons", default="60m,240m")
    parser.add_argument("--test-days", type=int, default=10)
    parser.add_argument("--embargo-seconds", type=int, default=86_400)
    parser.add_argument("--n-jobs", type=int, default=8)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--quiet", action="store_true")
    return parser.parse_args(argv)


def _log(msg: str, *, quiet: bool = False) -> None:
    if not quiet:
        print(f"[finetune-v2-10d] {msg}", flush=True)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    quiet = bool(args.quiet)
    data_dir = Path(args.data_dir)
    tail_dir = Path(args.tail_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    bubble_horizons = tuple(h.strip() for h in args.horizons.split(",") if h.strip())
    joint_horizons = tuple(
        h.strip() for h in args.joint_horizons.split(",") if h.strip()
    )

    if args.sync_tail:
        tail_dir.mkdir(parents=True, exist_ok=True)
        shadow.sync_live_postgres_tail(tail_dir, lookback_days=int(args.lookback_days))

    if (tail_dir / "offers.parquet").exists() and (tail_dir / "quotes.parquet").exists():
        with tempfile.TemporaryDirectory(dir=out_dir, prefix=".merge_") as tmp_dir:
            m_offers, m_quotes, stats = shadow.merge_archive_and_tail(
                data_dir, tail_dir, tmp_dir
            )
            _log(
                f"merged archive+tail: offers={stats['archive_offers']}->{stats['merged_offers']} "
                f"quotes={stats['archive_quotes']}->{stats['merged_quotes']}",
                quiet=quiet,
            )
            report = ftv2.run_finetune_v2_10d_cutoff_benchmark(
                m_offers,
                m_quotes,
                args.ohlcv_db,
                bubble_horizons=bubble_horizons,
                joint_horizons=joint_horizons,
                test_days=int(args.test_days),
                embargo_seconds=int(args.embargo_seconds),
                n_jobs=int(args.n_jobs),
                seed=int(args.seed),
                progress=(lambda m: _log(m, quiet=quiet)),
            )
    else:
        report = ftv2.run_finetune_v2_10d_cutoff_benchmark(
            data_dir / "offers.parquet",
            data_dir / "quotes.parquet",
            args.ohlcv_db,
            bubble_horizons=bubble_horizons,
            joint_horizons=joint_horizons,
            test_days=int(args.test_days),
            embargo_seconds=int(args.embargo_seconds),
            n_jobs=int(args.n_jobs),
            seed=int(args.seed),
            progress=(lambda m: _log(m, quiet=quiet)),
        )

    json_path, md_path = ftv2.save_finetune_v2_report(out_dir, report)
    _log(f"saved {json_path} & {md_path}", quiet=quiet)
    if not quiet:
        print("\n=== PART B JOINT SUMMARY ===", flush=True)
        groups = report["part_b_joint"]["groups"]
        for sname, smap in [
            ("all", groups["all"]),
            ("intraday", groups["intraday"]),
            ("overnight", groups["overnight"]),
            ("nonoverlapping", groups["nonoverlapping"]),
            ("horizon:60m", groups["horizon"].get("60m", {})),
            ("horizon:240m", groups["horizon"].get("240m", {})),
            ("60m_intraday", groups["horizon_session"].get("60m_intraday", {})),
            ("240m_intraday", groups["horizon_session"].get("240m_intraday", {})),
            ("240m_overnight", groups["horizon_session"].get("240m_overnight", {})),
        ]:
            v1 = smap.get("current_joint_v1", {})
            v2e = smap.get("finetuned_joint_v2_ensemble", {})
            v2m = smap.get("finetuned_joint_v2_meta", {})
            v2d = smap.get("finetuned_joint_v2_direct_lgbm", {})
            print(
                f"  {sname:15s}: V1={v1.get('skill_pct')}% ({v1.get('mae_toman')}T) | "
                f"V2_meta={v2m.get('skill_pct')}% | V2_dir={v2d.get('skill_pct')}% | "
                f"V2_ens={v2e.get('skill_pct')}% ({v2e.get('mae_toman')}T, dir={v2e.get('dir_acc')})",
                flush=True,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
