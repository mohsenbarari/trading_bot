"""Isolated 10-day frozen-cutoff ablation CLI for Adaptive Clock-Hour Memory."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import tempfile

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.market_intelligence import bubble_lab_clock_memory as clk  # noqa: E402
from core.market_intelligence import bubble_lab_shadow as shadow  # noqa: E402
from core.market_intelligence.bubble_lab_tape import (  # noqa: E402
    build_lab_bar_dataset,
    build_unified_event_tape,
)

DEFAULT_DATA_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/data"
)
DEFAULT_TAIL_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab-shadow/tail_cache"
)
DEFAULT_OUT_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/clock-memory-10d"
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run Adaptive Clock-Hour Memory 10-day frozen-cutoff ablation"
    )
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    parser.add_argument("--tail-dir", default=str(DEFAULT_TAIL_DIR))
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--sync-tail", action="store_true")
    parser.add_argument("--lookback-days", type=int, default=12)
    parser.add_argument("--horizons", default=",".join(clk.DEFAULT_BUBBLE_HORIZONS))
    parser.add_argument("--price-horizons", default=",".join(clk.DEFAULT_PRICE_HORIZONS))
    parser.add_argument("--test-days", type=int, default=10)
    parser.add_argument("--short-half-life-days", type=float, default=7.0)
    parser.add_argument("--long-half-life-days", type=float, default=45.0)
    parser.add_argument("--n-jobs", type=int, default=8)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--quiet", action="store_true")
    return parser.parse_args(argv)


def _log(msg: str, *, quiet: bool = False) -> None:
    if not quiet:
        print(f"[clock-memory-10d] {msg}", flush=True)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    quiet = bool(args.quiet)
    data_dir = Path(args.data_dir)
    tail_dir = Path(args.tail_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    bubble_horizons = tuple(h.strip() for h in args.horizons.split(",") if h.strip())
    price_horizons = tuple(h.strip() for h in args.price_horizons.split(",") if h.strip())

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
            tape = build_unified_event_tape(m_offers, m_quotes)
            dataset = build_lab_bar_dataset(tape)
    else:
        _log(f"loading archive parquet from {data_dir}", quiet=quiet)
        tape = build_unified_event_tape(
            data_dir / "offers.parquet", data_dir / "quotes.parquet"
        )
        dataset = build_lab_bar_dataset(tape)

    _log(
        f"loaded bars={dataset.n_bars}, running {args.test_days}d clock ablation "
        f"bubble={list(bubble_horizons)} price={list(price_horizons)}",
        quiet=quiet,
    )
    report = clk.run_clock_memory_10d_ablation(
        dataset,
        tape,
        bubble_horizons=bubble_horizons,
        price_horizons=price_horizons,
        test_days=int(args.test_days),
        short_clock_half_life_days=float(args.short_half_life_days),
        long_clock_half_life_days=float(args.long_half_life_days),
        n_jobs=int(args.n_jobs),
        seed=int(args.seed),
        progress=(lambda m: _log(m, quiet=quiet)),
    )
    json_path, md_path = clk.save_clock_memory_report(out_dir, report)
    _log(
        f"saved {json_path.name} & {md_path.name} overall_verdict={report['overall_verdict']}",
        quiet=quiet,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
