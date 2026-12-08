"""Isolated 10-day frozen-cutoff CLI for the RentTime V2 coded-rent study."""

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

DEFAULT_DATA_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/data"
)
DEFAULT_TAIL_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab-shadow/tail_cache"
)
DEFAULT_OUT_DIR = chart.DEFAULT_OUTPUT_DIR
TOP_ROWS = 12


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run the isolated offer-by-offer coded-rent + Tehran-time V2 "
            "10-day frozen-cutoff benchmark"
        )
    )
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    parser.add_argument("--tail-dir", default=str(DEFAULT_TAIL_DIR))
    parser.add_argument("--ohlcv-db", default=str(rent_v2.DEFAULT_OHLCV_DB))
    parser.add_argument("--output-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--test-days", type=int, default=10)
    parser.add_argument(
        "--horizons",
        default=",".join(rent_v2.DEFAULT_HORIZONS),
        help="comma separated horizon labels (default: 30m,60m,240m)",
    )
    parser.add_argument(
        "--price-horizons",
        default=",".join(rent_v2.DEFAULT_PRICE_HORIZONS),
        help="comma separated horizons scored as final price (default: 60m,240m)",
    )
    parser.add_argument("--seq-len", type=int, default=rent_v2.SEQ_LEN)
    parser.add_argument("--neural-epochs", type=int, default=8)
    parser.add_argument("--n-jobs", type=int, default=12)
    parser.add_argument(
        "--embargo-seconds", type=int, default=rent_v2.DEFAULT_EMBARGO_SECONDS
    )
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument(
        "--no-baselines",
        action="store_true",
        help="skip every comparison baseline (fast smoke run)",
    )
    return parser.parse_args(argv)


def _log(message: str, *, quiet: bool = False) -> None:
    if not quiet:
        print(f"[offer-rent-time-v2-10d] {message}", flush=True)


def _parquet_pair(
    data_dir: Path, tail_dir: Path, scratch: Path, *, quiet: bool
) -> tuple[Path, Path]:
    """Merge the frozen archive with the live tail cache when it exists."""

    archive_offers = data_dir / "offers.parquet"
    archive_quotes = data_dir / "quotes.parquet"
    if not archive_offers.exists() or not archive_quotes.exists():
        raise SystemExit(f"missing research parquet exports under {data_dir}")
    has_tail = (tail_dir / "offers.parquet").exists() and (
        tail_dir / "quotes.parquet"
    ).exists()
    if has_tail:
        merged_offers, merged_quotes, stats = shadow.merge_archive_and_tail(
            data_dir, tail_dir, scratch
        )
        _log(
            f"merged archive+tail: offers={stats.get('archive_offers')}->"
            f"{stats.get('merged_offers')} quotes={stats.get('archive_quotes')}->"
            f"{stats.get('merged_quotes')}",
            quiet=quiet,
        )
        return Path(merged_offers), Path(merged_quotes)
    _log("no tail cache parquets found; using the frozen archive exports", quiet=quiet)
    return archive_offers, archive_quotes


def _print_leaderboard(title: str, rows: list[dict], *, value_key: str) -> None:
    print(f"\n=== {title} (best -> worst) ===", flush=True)
    for row in rows[:TOP_ROWS]:
        print(
            f"  {int(row.get('rank') or 0):2d}. {str(row.get('model')):34s} "
            f"{value_key}={row.get(value_key)} skill={row.get('skill_pct')}% "
            f"dir={row.get('dir_acc')} n={row.get('n')}",
            flush=True,
        )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    quiet = bool(args.quiet)
    data_dir = Path(args.data_dir)
    tail_dir = Path(args.tail_dir)
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    horizons = tuple(
        value.strip() for value in str(args.horizons).split(",") if value.strip()
    )
    price_horizons = tuple(
        value.strip() for value in str(args.price_horizons).split(",") if value.strip()
    )
    if not horizons:
        raise SystemExit("--horizons must contain at least one horizon label")

    with tempfile.TemporaryDirectory(dir=out_dir, prefix=".merge_") as scratch:
        offers_parquet, quotes_parquet = _parquet_pair(
            data_dir, tail_dir, Path(scratch), quiet=quiet
        )
        result = rent_v2.run_rent_time_v2_10d_benchmark(
            offers_parquet,
            quotes_parquet,
            str(args.ohlcv_db),
            horizons=horizons,
            price_horizons=price_horizons,
            test_days=int(args.test_days),
            embargo_seconds=int(args.embargo_seconds),
            n_jobs=int(args.n_jobs),
            seed=int(args.seed),
            include_baselines=not bool(args.no_baselines),
            seq_len=int(args.seq_len),
            neural_epochs=int(args.neural_epochs),
            progress=(lambda message: _log(message, quiet=quiet)),
        )

    written = chart.write_offer_rent_time_v2_outputs(
        out_dir, result, write_parquet=True
    )
    for name, path in written.items():
        _log(f"wrote {name}: {path}", quiet=quiet)

    gate = result.get("promotion_gate") or {}
    if not quiet:
        print("\n=== PROMOTION GATE ===", flush=True)
        print(f"  verdict: {gate.get('verdict')}", flush=True)
        print(
            "  single_mode_bubble_positive="
            f"{gate.get('single_mode_bubble_positive')} "
            f"combined_price_beats_bubble_v2_ta="
            f"{gate.get('combined_price_beats_bubble_v2_ta')} "
            f"fast_cpu_runtime={gate.get('fast_cpu_runtime')} "
            f"({gate.get('rent_time_seconds')}s)",
            flush=True,
        )
        price_key = next(iter(result.get("price_leaderboards") or {}), None)
        bubble_key = next(iter(result.get("bubble_leaderboards") or {}), None)
        if price_key:
            _print_leaderboard(
                f"FINAL PRICE · {price_key}",
                list(result["price_leaderboards"][price_key]),
                value_key="mae_toman",
            )
        if bubble_key:
            _print_leaderboard(
                f"PURE BUBBLE · {bubble_key}",
                list(result["bubble_leaderboards"][bubble_key]),
                value_key="mae_bps",
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
