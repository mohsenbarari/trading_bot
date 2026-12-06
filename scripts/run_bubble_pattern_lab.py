"""Offline bubble pattern lab CLI: Step 1 tabular/rocket and Step 2 CPU AI.

Usage (isolated lab interpreter only)::

    /srv/trading-bot/market-data/bubble-lab-venv/bin/python \
        scripts/run_bubble_pattern_lab.py --work-dir /tmp/bubble_lab_smoke \
        --max-bars 1200 --step all

The script never touches Postgres, live SQLite stores or any production module:
it reads the two frozen research parquet exports and writes only inside
``--work-dir``.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import pickle
import time
from pathlib import Path
import sys

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.market_intelligence import bubble_lab_calendar as cal  # noqa: E402
from core.market_intelligence import bubble_lab_models as models  # noqa: E402
from core.market_intelligence import bubble_lab_patterns as patterns  # noqa: E402
from core.market_intelligence.bubble_lab_tape import (  # noqa: E402
    build_lab_bar_dataset,
    build_unified_event_tape,
)

DEFAULT_WORK_DIR = "/srv/trading-bot/market-data/research-models/bubble-pattern-lab"
DEFAULT_DATA_DIR = f"{DEFAULT_WORK_DIR}/data"
WARMUP_SECONDS = 3 * 86_400


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Offline bubble pattern discovery lab (Phase 1, Step 1 + Step 2)"
    )
    parser.add_argument("--work-dir", default=DEFAULT_WORK_DIR)
    parser.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    parser.add_argument("--max-bars", type=int, default=None)
    parser.add_argument("--step", choices=("all", "step1", "step2"), default="all")
    parser.add_argument("--horizons", default="", help="comma separated subset")
    parser.add_argument("--n-folds", type=int, default=3)
    parser.add_argument("--embargo-seconds", type=int, default=86_400)
    parser.add_argument("--min-support", type=int, default=30)
    parser.add_argument("--min-weeks", type=int, default=3)
    parser.add_argument("--min-t-stat", type=float, default=2.0)
    parser.add_argument(
        "--stumpy-backend", choices=("auto", "numpy", "stumpy"), default="auto"
    )
    parser.add_argument(
        "--rocket-kind", choices=("minirocket", "multirocket"), default="minirocket"
    )
    parser.add_argument("--rocket-kernels", type=int, default=504)
    parser.add_argument("--ttm-epochs", type=int, default=6)
    parser.add_argument("--ttm-max-windows", type=int, default=4_000)
    parser.add_argument("--tabicl-estimators", type=int, default=1)
    parser.add_argument(
        "--tabicl-horizons",
        default="15m,60m,180m",
        help="comma separated representative horizons for zero-shot TabICL (use 'all' for every horizon)",
    )
    parser.add_argument("--skip-rocket", action="store_true")
    parser.add_argument("--skip-tabicl", action="store_true")
    parser.add_argument("--skip-ttm", action="store_true")
    parser.add_argument("--n-jobs", type=int, default=12)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--quiet", action="store_true")
    return parser.parse_args(argv)


def log(message: str, *, quiet: bool = False) -> None:
    if not quiet:
        print(f"[bubble-lab] {message}", flush=True)


def _json_safe(value: object) -> object:
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (np.floating, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, (np.integer, int)) and not isinstance(value, bool):
        return int(value)
    if isinstance(value, np.bool_):
        return bool(value)
    if isinstance(value, np.ndarray):
        return _json_safe(value.tolist())
    return value


def _latest_offer_epoch(offers_parquet: Path) -> float:
    import duckdb

    con = duckdb.connect()
    try:
        row = con.execute(
            "SELECT max(occurred_epoch) FROM read_parquet(?)", [str(offers_parquet)]
        ).fetchone()
    finally:
        con.close()
    return float(row[0])


def _format_table(header: list[str], rows: list[list[str]]) -> str:
    widths = [len(cell) for cell in header]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    def line(cells: list[str]) -> str:
        return (
            "| "
            + " | ".join(cell.ljust(widths[index]) for index, cell in enumerate(cells))
            + " |"
        )

    separator = "|" + "|".join("-" * (width + 2) for width in widths) + "|"
    return "\n".join([line(header), separator, *[line(row) for row in rows]])


def _metric_cell(row: dict, key: str, digits: int = 2) -> str:
    value = row.get(key)
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return "n/a"
    return f"{float(value):.{digits}f}"


def render_markdown(report: dict) -> str:
    lines: list[str] = []
    lines.append("# Bubble Pattern Lab - Phase 1 report")
    lines.append("")
    lines.append(f"- generated_at_utc: `{report['generated_at_utc']}`")
    lines.append(f"- step: `{report['config']['step']}`")
    lines.append(f"- work_dir: `{report['config']['work_dir']}`")
    dataset = report["dataset"]
    lines.append(
        f"- bars: `{dataset['bars']}` | offers: `{dataset['offers']}` | "
        f"first bar: `{dataset['first_bar_epoch']}` | "
        f"last bar: `{dataset['last_bar_epoch']}`"
    )
    lines.append(
        f"- bubble bps: median `{dataset['bubble_bps_median']:.2f}` | "
        f"weekend share `{dataset['weekend_share']:.2f}`"
    )
    lines.append("")
    lines.append("## Pattern discovery")
    lines.append("")
    summary = report["pattern_summary"]
    states = summary["states"]
    lines.append(
        f"- tested patterns: `{summary['tested']}` | ACTIVE `{states.get('ACTIVE', 0)}` | "
        f"DECAYING `{states.get('DECAYING', 0)}` | "
        f"CANDIDATE `{states.get('CANDIDATE', 0)}`"
    )
    lines.append(f"- registry tables: `{summary['table_counts']}`")
    lines.append(f"- motif backends: `{summary['backends']}`")
    lines.append("")
    top = report["top_patterns"]
    if top:
        lines.append("### Top validated patterns (pooled non-overlapping OOS)")
        lines.append("")
        rows = [
            [
                item["pattern_id"],
                item["horizon"],
                item["lifecycle_state"],
                _metric_cell(item, "pooled_nonov_excess_bps"),
                _metric_cell(item, "oos_hit_rate", 3),
                _metric_cell(item, "q_value_fdr", 4),
                str(item.get("pooled_nonov_n", 0)),
            ]
            for item in top
        ]
        lines.append(
            _format_table(
                ["pattern", "horizon", "state", "pooled_bps", "hit_rate", "q_fdr", "n"],
                rows,
            )
        )
        lines.append("")
    for step_key, title in (
        ("step1", "Step 1 models"),
        ("step2", "Step 2 models"),
        ("ensemble", "Regime Ensemble (Phase 2A)"),
    ):
        metrics = report.get(step_key, {}).get("metrics", [])
        if not metrics:
            continue
        lines.append(f"## {title}")
        lines.append("")
        for slice_name in ("all", "nonoverlapping"):
            lines.append(f"### {slice_name} OOS")
            lines.append("")
            header = [
                "model",
                "horizon",
                "n",
                "mae_bps",
                "skill_pct",
                "dir_acc",
                "dir_n",
                "transition_brier",
                "sign_brier",
            ]
            rows = []
            for entry in metrics:
                block = entry.get(slice_name) or {}
                rows.append(
                    [
                        entry["model"],
                        entry["horizon"],
                        str(block.get("n", 0)),
                        _metric_cell(block, "mae_bps"),
                        _metric_cell(block, "skill_pct"),
                        _metric_cell(block, "directional_accuracy", 3),
                        str(block.get("directional_move_count", 0)),
                        _metric_cell(block, "transition_brier", 4),
                        _metric_cell(block, "exact_sign_brier", 4),
                    ]
                )
            lines.append(_format_table(header, rows))
            lines.append("")
    gate_rows = report.get("promotion_gate", [])
    if gate_rows:
        lines.append("## Automated Promotion Gate (`regime_ensemble_v2`)")
        lines.append("")
        rows = [
            [
                item["horizon"],
                item["status"],
                _metric_cell(item, "all_skill_pct"),
                _metric_cell(item, "nonov_skill_pct"),
                _metric_cell(item, "dir_acc", 3),
                _metric_cell(item, "champion_brier", 4),
                _metric_cell(item, "past_state_brier", 4),
                _metric_cell(item, "brier_gain", 4),
                _metric_cell(item, "nonov_brier", 4),
                _metric_cell(item, "past_nonov_brier", 4),
            ]
            for item in gate_rows
        ]
        lines.append(
            _format_table(
                [
                    "horizon",
                    "status",
                    "all_skill%",
                    "nonov_skill%",
                    "dir_acc",
                    "champ_brier",
                    "past_brier",
                    "brier_gain",
                    "nonov_brier",
                    "past_nonov_brier",
                ],
                rows,
            )
        )
        lines.append("")
    timing = report.get("timing", [])
    if timing:
        lines.append("## Timing")
        lines.append("")
        rows = [
            [
                item["model"],
                str(item.get("horizons", "")),
                f"{item.get('train_seconds', 0.0):.1f}",
                f"{item.get('inference_ms_per_bar', 0.0):.3f}",
            ]
            for item in timing
        ]
        lines.append(
            _format_table(["model", "horizons", "train_s", "infer_ms_bar"], rows)
        )
        lines.append("")
    return "\n".join(lines) + "\n"



def _pattern_summary(
    result: patterns.PatternDiscoveryResult, registry_path: Path
) -> dict:
    with patterns.PatternRegistry(registry_path) as registry:
        table_counts = registry.table_counts()
    states: dict[str, int] = {}
    for row in result.live_states:
        states[row["lifecycle_state"]] = states.get(row["lifecycle_state"], 0) + 1
    return {
        "tested": len({row["pattern_id"] for row in result.validation_rows}),
        "validation_rows": len(result.validation_rows),
        "live_states": len(result.live_states),
        "states": states,
        "table_counts": table_counts,
        "backends": result.backends,
        "fold_counts": result.fold_counts,
    }


def _top_patterns(
    result: patterns.PatternDiscoveryResult, limit: int = 20
) -> list[dict]:
    live = {row["pattern_id"]: row for row in result.live_states}
    pooled: dict[str, dict] = {}
    for row in result.validation_rows:
        bucket = pooled.setdefault(
            row["pattern_id"],
            {
                "pattern_id": row["pattern_id"],
                "horizon": row["horizon"],
                "weighted": 0.0,
                "n": 0,
                "q_value_fdr": 1.0,
                "hit_weighted": 0.0,
            },
        )
        n = int(row["oos_nonov_n"])
        bucket["weighted"] += float(row["oos_nonov_excess_mean_bps"]) * n
        bucket["hit_weighted"] += float(row["oos_hit_rate"]) * n
        bucket["n"] += n
        bucket["q_value_fdr"] = min(
            bucket["q_value_fdr"], float(row["q_value_fdr"])
        )
    items = []
    for bucket in pooled.values():
        if bucket["n"] <= 0:
            continue
        state = live.get(bucket["pattern_id"], {})
        items.append(
            {
                "pattern_id": bucket["pattern_id"],
                "horizon": bucket["horizon"],
                "pooled_nonov_n": bucket["n"],
                "pooled_nonov_excess_bps": bucket["weighted"] / bucket["n"],
                "oos_hit_rate": bucket["hit_weighted"] / bucket["n"],
                "q_value_fdr": bucket["q_value_fdr"],
                "lifecycle_state": state.get("lifecycle_state", "CANDIDATE"),
            }
        )
    order = {"ACTIVE": 0, "DECAYING": 1, "CANDIDATE": 2, "RETIRED": 3}
    items.sort(
        key=lambda item: (order.get(item["lifecycle_state"], 9), item["q_value_fdr"])
    )
    return items[: int(limit)]


def _timing_rows(metrics: Sequence[dict]) -> list[dict]:
    grouped: dict[str, dict] = {}
    for entry in metrics:
        bucket = grouped.setdefault(
            entry["model"],
            {"model": entry["model"], "horizons": set(), "train": 0.0, "infer": []},
        )
        bucket["horizons"].add(entry["horizon"])
        bucket["train"] += float(entry.get("train_seconds") or 0.0)
        value = entry.get("inference_ms_per_bar")
        if isinstance(value, float) and math.isfinite(value):
            bucket["infer"].append(value)
    rows = []
    for bucket in grouped.values():
        rows.append(
            {
                "model": bucket["model"],
                "horizons": len(bucket["horizons"]),
                "train_seconds": bucket["train"],
                "inference_ms_per_bar": float(np.mean(bucket["infer"]))
                if bucket["infer"]
                else 0.0,
            }
        )
    return sorted(rows, key=lambda row: row["model"])



def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    quiet = bool(args.quiet)
    work_dir = Path(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    data_dir = Path(args.data_dir)
    offers_parquet = data_dir / "offers.parquet"
    quotes_parquet = data_dir / "quotes.parquet"
    if not offers_parquet.exists() or not quotes_parquet.exists():
        raise SystemExit(f"missing frozen research exports in {data_dir}")

    horizon_names = (
        [name.strip() for name in args.horizons.split(",") if name.strip()]
        if args.horizons
        else list(cal.HORIZON_NAMES)
    )
    unknown = [name for name in horizon_names if name not in cal.HORIZON_NAMES]
    if unknown:
        raise SystemExit(f"unknown horizons: {unknown}")

    started_at = datetime.now(tz=timezone.utc)
    start_epoch = None
    if args.max_bars:
        latest = _latest_offer_epoch(offers_parquet)
        start_epoch = latest - (int(args.max_bars) * cal.BAR_SECONDS + WARMUP_SECONDS)
        log(
            f"smoke window start_epoch={start_epoch:.0f} (max_bars={args.max_bars})",
            quiet=quiet,
        )

    log("building unified event tape", quiet=quiet)
    tape_started = time.perf_counter()
    tape = build_unified_event_tape(
        offers_parquet, quotes_parquet, start_epoch=start_epoch
    )
    log(
        f"tape rows={len(tape)} in {time.perf_counter() - tape_started:.1f}s",
        quiet=quiet,
    )

    dataset_started = time.perf_counter()
    dataset = build_lab_bar_dataset(tape, max_bars=args.max_bars)
    log(
        f"bars={dataset.n_bars} in {time.perf_counter() - dataset_started:.1f}s",
        quiet=quiet,
    )
    if dataset.n_bars < 50:
        raise SystemExit("not enough causal bars to run the lab")

    labels = cal.label_trading_time_horizons(dataset.bar_end_epoch, dataset.bubble_bps)
    folds_by_horizon = {
        horizon: cal.purged_expanding_walk_forward_folds(
            dataset.bar_end_epoch,
            labels[horizon].maturity_epoch,
            n_folds=args.n_folds,
            embargo_seconds=args.embargo_seconds,
        )
        for horizon in horizon_names
    }
    usable = [horizon for horizon in horizon_names if folds_by_horizon[horizon]]
    if not usable:
        raise SystemExit("no horizon could build purged walk-forward folds")
    log(f"folds: { {h: len(folds_by_horizon[h]) for h in usable} }", quiet=quiet)

    registry_path = work_dir / "pattern_registry.sqlite3"
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{registry_path}{suffix}")
        if candidate.exists():
            candidate.unlink()
    discovery_started = time.perf_counter()
    pattern_result = patterns.run_pattern_discovery_pipeline(
        dataset,
        tape,
        labels,
        horizons=usable,
        n_folds=args.n_folds,
        embargo_seconds=args.embargo_seconds,
        registry_path=registry_path,
        min_support=args.min_support,
        min_weeks=args.min_weeks,
        min_t_stat=args.min_t_stat,
        stumpy_backend=args.stumpy_backend,
    )
    log(
        f"pattern discovery in {time.perf_counter() - discovery_started:.1f}s "
        f"({len(pattern_result.validation_rows)} validation rows)",
        quiet=quiet,
    )


    step1_predictions: dict[str, list] = {}
    step2_predictions: dict[str, list] = {}
    step1_metrics: list[dict] = []
    step2_metrics: list[dict] = []
    ensemble_metrics: list[dict] = []
    step1_details: dict = {}
    step2_details: dict = {}
    ensemble_details: dict = {}
    promotion_gate: list[dict] = []
    stepper = (lambda message: log(message, quiet=quiet)) if not quiet else None
    if args.step in ("all", "step1"):
        log("running Step 1 models", quiet=quiet)
        step1_started = time.perf_counter()
        step1_models = [
            name
            for name in models.STEP1_MODELS
            if not (
                args.skip_rocket
                and name in ("aeon_multirocket_offers", "hybrid_lgbm_multirocket")
            )
        ]
        step1_predictions = models.run_step1_models(
            dataset,
            labels,
            folds_by_horizon,
            pattern_result,
            horizons=usable,
            rocket_kind=args.rocket_kind,
            rocket_kernels=args.rocket_kernels,
            n_jobs=args.n_jobs,
            seed=args.seed,
            models=step1_models,
            progress=stepper,
        )
        step1_metrics = models.evaluate_all(
            dataset,
            labels,
            folds_by_horizon,
            step1_predictions,
            horizons=usable,
            models=step1_models,
        )
        step1_details = {
            "elapsed_seconds": time.perf_counter() - step1_started,
            "models": step1_models,
        }
        log(f"Step 1 finished in {step1_details['elapsed_seconds']:.1f}s", quiet=quiet)
    if args.step in ("all", "step2"):
        log("running Step 2 models", quiet=quiet)
        step2_started = time.perf_counter()
        step2_models = [
            name
            for name in models.STEP2_MODELS
            if not (name == "granite_ttm_finetuned" and args.skip_ttm)
            and not (name == "tabicl_zero_shot" and args.skip_tabicl)
        ]
        tabicl_horizons_arg = str(args.tabicl_horizons).strip()
        if not tabicl_horizons_arg or tabicl_horizons_arg.lower() == "all":
            tabicl_horizons = usable
        else:
            requested = [item.strip() for item in tabicl_horizons_arg.split(",") if item.strip()]
            tabicl_horizons = [h for h in requested if h in usable]
        step2_predictions, step2_details = models.run_step2_models(
            dataset,
            labels,
            folds_by_horizon,
            pattern_result,
            horizons=usable,
            tabicl_horizons=tabicl_horizons,
            models=step2_models,
            ttm_kwargs={
                "max_epochs": args.ttm_epochs,
                "max_train_windows": args.ttm_max_windows,
            },
            tabicl_kwargs={"n_estimators": args.tabicl_estimators},
            seed=args.seed,
            n_jobs=args.n_jobs,
            progress=stepper,
        )
        step2_metrics = models.evaluate_all(
            dataset,
            labels,
            folds_by_horizon,
            step2_predictions,
            horizons=usable,
            models=step2_models,
        )
        step2_details["elapsed_seconds"] = time.perf_counter() - step2_started
        log(f"Step 2 finished in {step2_details['elapsed_seconds']:.1f}s", quiet=quiet)

    combined_predictions = {**step1_predictions, **step2_predictions}
    if combined_predictions:
        try:
            with (work_dir / "predictions_cache.pkl").open("wb") as handle:
                pickle.dump(combined_predictions, handle, protocol=pickle.HIGHEST_PROTOCOL)
        except Exception as exc:  # pragma: no cover - defensive cache save
            log(f"warning: could not save predictions_cache.pkl: {exc}", quiet=quiet)
    if combined_predictions:
        ens_started = time.perf_counter()
        ensemble_predictions = models.build_regime_ensemble_predictions(
            dataset,
            labels,
            folds_by_horizon,
            combined_predictions,
            horizons=usable,
        )
        ensemble_metrics = models.evaluate_all(
            dataset,
            labels,
            folds_by_horizon,
            ensemble_predictions,
            horizons=usable,
            models=models.ENSEMBLE_MODELS,
        )
        promotion_gate = models.promotion_gate_summary(
            step1_metrics + step2_metrics + ensemble_metrics
        )
        ensemble_details = {
            "elapsed_seconds": time.perf_counter() - ens_started,
            "fold_weights": [
                {
                    "horizon": pred.horizon,
                    "fold_index": pred.fold_index,
                    **pred.notes,
                }
                for pred in ensemble_predictions.get("regime_ensemble_v2", [])
            ],
        }
        pass_count = sum(1 for item in promotion_gate if item["status"] == "PASS")
        watch_count = sum(1 for item in promotion_gate if item["status"] == "WATCH")
        log(
            f"Regime Ensemble finished in {ensemble_details['elapsed_seconds']:.1f}s "
            f"(gate PASS={pass_count}, WATCH={watch_count}, total={len(promotion_gate)})",
            quiet=quiet,
        )

    report = {
        "generated_at_utc": started_at.isoformat(timespec="seconds"),
        "config": {
            "step": args.step,
            "work_dir": str(work_dir),
            "data_dir": str(data_dir),
            "max_bars": args.max_bars,
            "start_epoch": start_epoch,
            "horizons": usable,
            "n_folds": args.n_folds,
            "embargo_seconds": args.embargo_seconds,
            "min_support": args.min_support,
            "min_weeks": args.min_weeks,
            "min_t_stat": args.min_t_stat,
            "stumpy_backend": args.stumpy_backend,
            "rocket_kind": args.rocket_kind,
            "rocket_kernels": args.rocket_kernels,
            "ttm_epochs": args.ttm_epochs,
            "ttm_max_windows": args.ttm_max_windows,
            "tabicl_estimators": args.tabicl_estimators,
            "seed": args.seed,
        },
        "dataset": {
            "bars": dataset.n_bars,
            "offers": int(len(tape)),
            "first_bar_epoch": int(dataset.bar_end_epoch[0]),
            "last_bar_epoch": int(dataset.bar_end_epoch[-1]),
            "bubble_bps_median": float(np.nanmedian(dataset.bubble_bps)),
            "parity_median_toman": float(np.nanmedian(dataset.parity_price_toman)),
            "weekend_share": float(np.mean(dataset.crosses_xau_weekend)),
            "features": len(dataset.feature_names),
            "folds": {horizon: len(folds_by_horizon[horizon]) for horizon in usable},
        },
        "pattern_summary": _pattern_summary(pattern_result, registry_path),
        "top_patterns": _top_patterns(pattern_result),
        "step1": {"metrics": step1_metrics, **step1_details},
        "step2": {"metrics": step2_metrics, **step2_details},
        "ensemble": {"metrics": ensemble_metrics, **ensemble_details},
        "promotion_gate": promotion_gate,
        "timing": _timing_rows(step1_metrics + step2_metrics + ensemble_metrics),
    }
    report = _json_safe(report)

    (work_dir / "step1_report.json").write_text(
        json.dumps(
            {
                "generated_at_utc": report["generated_at_utc"],
                "config": report["config"],
                "dataset": report["dataset"],
                "pattern_summary": report["pattern_summary"],
                "metrics": _json_safe(step1_metrics),
                "details": _json_safe(step1_details),
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (work_dir / "step2_report.json").write_text(
        json.dumps(
            {
                "generated_at_utc": report["generated_at_utc"],
                "config": report["config"],
                "metrics": _json_safe(step2_metrics),
                "details": _json_safe(step2_details),
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (work_dir / "bubble_lab_full_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (work_dir / "bubble_lab_report.md").write_text(
        render_markdown(report), encoding="utf-8"
    )
    log(f"reports written to {work_dir}", quiet=quiet)
    log(f"registry: {report['pattern_summary']['table_counts']}", quiet=quiet)
    best: tuple[float, str, str] | None = None
    for entry in step1_metrics:
        skill = (entry.get("all") or {}).get("skill_pct")
        if isinstance(skill, float) and math.isfinite(skill):
            if best is None or skill > best[0]:
                best = (skill, entry["model"], entry["horizon"])
    if best is not None:
        log(f"best Step 1 skill: {best[1]} {best[2]} {best[0]:.2f}%", quiet=quiet)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

