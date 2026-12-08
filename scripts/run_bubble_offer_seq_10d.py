"""Isolated 10-day frozen-cutoff CLI for the Direct Offer-Sequence Shadow model."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import tempfile

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.market_intelligence import bubble_lab_shadow as shadow  # noqa: E402
from core.market_intelligence import bubble_offer_seq_shadow as offer_seq  # noqa: E402

DEFAULT_DATA_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/data"
)
DEFAULT_TAIL_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab-shadow/tail_cache"
)
DEFAULT_OUT_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/offer-seq-10d"
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run isolated Direct Offer-Sequence Shadow 10-day cutoff benchmark"
    )
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    parser.add_argument("--tail-dir", default=str(DEFAULT_TAIL_DIR))
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--seq-len", type=int, default=offer_seq.DEFAULT_OFFER_SEQ_LEN)
    parser.add_argument("--epochs", type=int, default=18)
    parser.add_argument("--test-days", type=int, default=offer_seq.DEFAULT_TEST_DAYS)
    parser.add_argument(
        "--embargo-seconds", type=int, default=offer_seq.DEFAULT_EMBARGO_SECONDS
    )
    parser.add_argument("--n-jobs", type=int, default=8)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--horizons", default=",".join(offer_seq.SHADOW_HORIZONS))
    parser.add_argument("--quiet", action="store_true")
    return parser.parse_args(argv)


def _log(msg: str, *, quiet: bool = False) -> None:
    if not quiet:
        print(f"[offer-seq-10d] {msg}", flush=True)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    quiet = bool(args.quiet)
    data_dir = Path(args.data_dir)
    tail_dir = Path(args.tail_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    horizons = tuple(h.strip() for h in args.horizons.split(",") if h.strip())

    benchmark_kwargs = {
        "horizons": horizons,
        "test_days": int(args.test_days),
        "embargo_seconds": int(args.embargo_seconds),
        "seq_len": int(args.seq_len),
        "epochs": int(args.epochs),
        "n_jobs": int(args.n_jobs),
        "seed": int(args.seed),
        "progress": (lambda message: _log(message, quiet=quiet)),
    }

    if (tail_dir / "offers.parquet").exists() and (tail_dir / "quotes.parquet").exists():
        with tempfile.TemporaryDirectory(dir=out_dir, prefix=".merge_") as tmp_dir:
            m_offers, m_quotes, stats = shadow.merge_archive_and_tail(
                data_dir, tail_dir, tmp_dir
            )
            _log(
                f"merged archive+tail: offers={stats['archive_offers']}->"
                f"{stats['merged_offers']} quotes={stats['archive_quotes']}->"
                f"{stats['merged_quotes']}",
                quiet=quiet,
            )
            report = offer_seq.run_offer_seq_10d_benchmark(
                m_offers, m_quotes, **benchmark_kwargs
            )
    else:
        _log("no tail cache parquets found; using the frozen archive exports", quiet=quiet)
        report = offer_seq.run_offer_seq_10d_benchmark(
            data_dir / "offers.parquet",
            data_dir / "quotes.parquet",
            **benchmark_kwargs,
        )

    json_path, md_path = offer_seq.save_offer_seq_report(out_dir, report)
    _log(f"saved {json_path} & {md_path}", quiet=quiet)
    if not quiet:
        overall = report["evaluation"]["overall"]
        print("\n=== DIRECT OFFER-SEQUENCE SHADOW · OVERALL (post-cutoff) ===", flush=True)
        for strat in offer_seq.STRATEGIES:
            metrics = overall.get(strat) or {}
            print(
                f"  {strat:20s}: skill={metrics.get('skill_pct')}% "
                f"mae={metrics.get('mae_bps')}bps ({metrics.get('mae_toman')}T) "
                f"dir={metrics.get('dir_acc')} n={metrics.get('n')}",
                flush=True,
            )
        latency = report.get("latency_ms") or {}
        for arm in ("offer_seq_pure", "offer_seq_hybrid"):
            entry = latency.get(arm) or {}
            print(
                f"  latency {arm}: 1bar={entry.get('bars_1')}ms "
                f"32bars={entry.get('bars_32')}ms",
                flush=True,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
