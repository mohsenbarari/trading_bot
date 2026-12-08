"""Isolated 10-day frozen-cutoff CLI for the offer-rent-time three-arm study."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import tempfile

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.market_intelligence import bubble_lab_shadow as shadow  # noqa: E402
from core.market_intelligence import offer_rent_time_chart as chart  # noqa: E402
from core.market_intelligence import offer_rent_time_models as models  # noqa: E402
from core.market_intelligence import offer_rent_time_stream as stream_mod  # noqa: E402

DEFAULT_DATA_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/data"
)
DEFAULT_TAIL_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab-shadow/tail_cache"
)
DEFAULT_OUT_DIR = chart.DEFAULT_OUTPUT_DIR
DEFAULT_LLM_CACHE = models.DEFAULT_LLM_CACHE_DIR


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run the isolated offer-by-offer coded-rent + Tehran-time three-arm "
            "10-day frozen-cutoff benchmark"
        )
    )
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    parser.add_argument("--tail-dir", default=str(DEFAULT_TAIL_DIR))
    parser.add_argument("--output-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument(
        "--cutoff-days", type=int, default=stream_mod.DEFAULT_CUTOFF_DAYS
    )
    parser.add_argument(
        "--horizons",
        default=",".join(str(value) for value in stream_mod.DEFAULT_HORIZON_MINUTES),
        help="comma separated trading-minute horizons (default: 30,60,240)",
    )
    parser.add_argument(
        "--step-minutes", type=int, default=stream_mod.DEFAULT_STEP_MINUTES
    )
    parser.add_argument("--seq-len", type=int, default=stream_mod.DEFAULT_SEQ_LEN)
    parser.add_argument("--max-llm-train-samples", type=int, default=4_000)
    parser.add_argument("--max-llm-epochs", type=int, default=2)
    parser.add_argument("--neural-epochs", type=int, default=8)
    parser.add_argument("--neural-d-model", type=int, default=48)
    parser.add_argument("--neural-layers", type=int, default=2)
    parser.add_argument("--n-jobs", type=int, default=12)
    parser.add_argument(
        "--llm-backend", default="smollm2", choices=("smollm2", "mock")
    )
    parser.add_argument("--llm-model", default=models.DEFAULT_LLM_MODEL)
    parser.add_argument("--llm-cache-dir", default=str(DEFAULT_LLM_CACHE))
    parser.add_argument(
        "--embargo-seconds", type=int, default=stream_mod.DEFAULT_EMBARGO_SECONDS
    )
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--quiet", action="store_true")
    return parser.parse_args(argv)


def _log(message: str, *, quiet: bool = False) -> None:
    if not quiet:
        print(f"[offer-rent-time-10d] {message}", flush=True)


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


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    quiet = bool(args.quiet)
    data_dir = Path(args.data_dir)
    tail_dir = Path(args.tail_dir)
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    horizons = tuple(
        int(value.strip()) for value in str(args.horizons).split(",") if value.strip()
    )
    if not horizons:
        raise SystemExit("--horizons must contain at least one trading-minute value")

    with tempfile.TemporaryDirectory(dir=out_dir, prefix=".merge_") as scratch:
        offers_parquet, quotes_parquet = _parquet_pair(
            data_dir, tail_dir, Path(scratch), quiet=quiet
        )
        _log("loading the offer stream and building the causal dataset...", quiet=quiet)
        stream, dataset = stream_mod.load_and_build_dataset(
            offers_parquet,
            quotes_parquet,
            step_minutes=int(args.step_minutes),
            horizons=horizons,
            seq_len=int(args.seq_len),
        )
        summary = stream_mod.dataset_summary(dataset)
        _log(
            f"dataset rows={summary['rows']} features={summary['features']} "
            f"offers={summary['offers'].get('rows_after_quality_filter')} "
            f"conditional={summary['offers'].get('conditional_rows')} "
            f"spot={summary['offers'].get('spot_rows')} "
            f"jalali={summary['first_jalali']}..{summary['last_jalali']}",
            quiet=quiet,
        )

        result = models.fit_parallel_three_arms(
            dataset,
            horizons=[stream_mod.horizon_key(value) for value in horizons],
            cutoff_days=int(args.cutoff_days),
            embargo_seconds=int(args.embargo_seconds),
            llm_backend=str(args.llm_backend),
            max_llm_train_samples=int(args.max_llm_train_samples),
            max_llm_epochs=int(args.max_llm_epochs),
            neural_epochs=int(args.neural_epochs),
            neural_d_model=int(args.neural_d_model),
            neural_layers=int(args.neural_layers),
            n_jobs=int(args.n_jobs),
            seed=int(args.seed),
            llm_model_name=str(args.llm_model),
            llm_cache_dir=Path(args.llm_cache_dir),
            progress=(lambda message: _log(message, quiet=quiet)),
        )

    written = chart.write_offer_rent_time_outputs(out_dir, result, write_parquet=True)
    for name, path in written.items():
        _log(f"wrote {name}: {path}", quiet=quiet)
    if not quiet:
        print("\n=== OFFER-RENT-TIME 10D · POST-CUTOFF (non-overlapping) ===", flush=True)
        for horizon, block in (result.get("metrics") or {}).items():
            for arm in chart.MODEL_ARMS:
                row = (block or {}).get(arm) or {}
                print(
                    f"  {horizon:5s} {arm:10s} "
                    f"mae={row.get('mae_bps')}bps ({row.get('mae_toman')} T) "
                    f"dir={row.get('dir_acc')} r2={row.get('r2_bps')} "
                    f"n={row.get('n')}",
                    flush=True,
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
