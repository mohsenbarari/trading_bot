#!/usr/bin/env python3
"""Replay, train and infer the private-gold research lanes.

This offline command consumes local JSONL exports or a deterministic fixture
and writes a versioned report, a forecast audit log and a frozen artifact.

Examples
--------
Fit both parents and the blend from local exports::

    APP_ENV_FILE=config/unit-test.env.example PYTHONDONTWRITEBYTECODE=1 \\
    python scripts/private_gold_research.py fit \\
        --offers market_offers.jsonl --quotes external_quotes.jsonl \\
        --news news_releases.jsonl --output-dir research-out

Score the last closed origin from the frozen artifact::

    python scripts/private_gold_research.py infer \\
        --artifact research-out/private-gold-research-artifact-v1.json \\
        --offers market_offers.jsonl --quotes external_quotes.jsonl \\
        --news news_releases.jsonl --output research-out/infer.json

Run the whole path on controlled data with no input files::

    python scripts/private_gold_research.py fit --synthetic --output-dir research-out

Measure factors of the change in the melted-gold premium::

    python scripts/private_gold_research.py bubble \
        --offers market_offers.jsonl --quotes external_quotes.jsonl \
        --output-dir research-out

Score each feature family and the collinearity-pruned full set::

    python scripts/private_gold_research.py bubble-ablation \
        --offers market_offers.jsonl --quotes external_quotes.jsonl \
        --output-dir research-out
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.private_gold_research_core import (  # noqa: E402
    RESEARCH_HORIZONS,
)
from core.market_intelligence.private_gold_research_fixtures import (  # noqa: E402
    synthetic_replay,
)
from core.market_intelligence.private_gold_research_inputs import (  # noqa: E402
    MarketReplay,
    ResearchInputError,
    load_market_replay,
    load_news_releases,
)
from core.market_intelligence.private_gold_research_pipeline import (  # noqa: E402
    ResearchConfig,
    build_artifact,
    infer_last_closed_origin,
    load_artifact,
    run_research,
    write_artifact,
    write_json,
    write_oof,
    write_report,
)

LIVE_MODEL_ROOTS: tuple[Path, ...] = (Path("/srv/trading-bot/market-data/models"),)
LIVE_PATH_MARKER = "live"
DEFAULT_HORIZONS = tuple(spec.name for spec in RESEARCH_HORIZONS)


class OutputPathRejected(RuntimeError):
    """Raised when a requested research path is not isolated."""


def guard_output_path(path: Path) -> Path:
    """Refuse any destination that could collide with live estimator state."""

    resolved = Path(path).expanduser().resolve()
    if any(LIVE_PATH_MARKER in part.lower() for part in resolved.parts):
        raise OutputPathRejected("refusing an output path containing 'live'")
    for root in LIVE_MODEL_ROOTS:
        if resolved == root or root in resolved.parents:
            raise OutputPathRejected("refusing the live estimator model tree")
    if resolved.exists() and not resolved.is_dir():
        raise OutputPathRejected("output directory path is a file")
    return resolved


def _parse_cutoff(value: str | None) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SystemExit(f"not an ISO-8601 cutoff: {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise SystemExit("cutoff requires an explicit timezone")
    return int(parsed.astimezone(timezone.utc).timestamp())


def _load_inputs(args: argparse.Namespace) -> tuple[MarketReplay, list, dict]:
    if args.synthetic:
        replay, releases = synthetic_replay(
            bars=int(args.synthetic_bars), seed=int(args.synthetic_seed)
        )
        provenance = {"file": "synthetic_news_feed", "records": len(releases)}
        return replay, releases, provenance
    if args.offers is None or args.quotes is None:
        raise SystemExit("--offers and --quotes are required without --synthetic")
    replay = load_market_replay(
        Path(args.offers),
        Path(args.quotes),
        cutoff_epoch=_parse_cutoff(args.cutoff),
        gram_note_policy=args.gram_note_policy,
    )
    news_path = Path(args.news) if args.news is not None else None
    try:
        releases, provenance = load_news_releases(news_path)
    except (ResearchInputError, OSError) as exc:
        releases = []
        provenance = {
            "file": news_path.name if news_path is not None else None,
            "records": 0,
            "status": "NEWS_INPUT_REJECTED",
            "reason": str(exc) if isinstance(exc, ResearchInputError) else type(exc).__name__,
        }
    return replay, releases, provenance


def _config_from_args(args: argparse.Namespace) -> ResearchConfig:
    return ResearchConfig(
        horizons=tuple(args.horizons or DEFAULT_HORIZONS),
        n_estimators=int(args.n_estimators),
        folds=int(args.folds),
        min_fit_rows=int(args.min_fit_rows),
        min_eval_rows=int(args.min_eval_rows),
        interval_level=float(args.interval_level),
        evidence_permutations=int(args.evidence_permutations),
        run_evidence=not bool(args.no_evidence),
        news_min_fit_rows=int(args.news_min_fit_rows),
    )


def _summary(report: dict) -> dict:
    lanes = report.get("lanes", {})
    return {
        "schema_version": report.get("schema_version"),
        "real_world_acceptance": report.get("real_world_acceptance"),
        "safety": report.get("safety", {}).get("note"),
        "lanes": {
            lane: {
                "status": lanes.get(lane, {}).get("status"),
                "horizons": {
                    name: block.get("latest", {}).get("status")
                    if lane == "combined"
                    else block.get("status")
                    for name, block in lanes.get(lane, {})
                    .get("horizons", {})
                    .items()
                },
            }
            for lane in ("market", "news", "combined")
        },
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="private_gold_research.py",
        description=(
            "Research-only replay/train/infer for private melted-gold Toman-per-"
            "mesghal forecasts. No live write, no promotion, no network."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("fit", "replay, train both parents and the blend, write report+artifact"),
        ("infer", "score the last closed origin from a frozen artifact"),
    ):
        sub = subparsers.add_parser(name, help=help_text)
        sub.add_argument("--offers", help="normalized market offer JSONL export")
        sub.add_argument("--quotes", help="external quote JSONL export")
        sub.add_argument("--news", help="point-in-time news release JSONL export")
        sub.add_argument(
            "--cutoff",
            help="ISO-8601 instant; only facts available by then are replayed",
        )
        sub.add_argument(
            "--gram-note-policy",
            default="DISABLED",
            choices=("DISABLED", "PROVEN"),
            help="gram-note field policy applied identically in fit and serve",
        )
        sub.add_argument(
            "--horizons",
            nargs="+",
            default=list(DEFAULT_HORIZONS),
            help="subset of 15m 2h 24h 7d",
        )
        sub.add_argument("--n-estimators", type=int, default=90)
        sub.add_argument("--folds", type=int, default=3)
        sub.add_argument("--min-fit-rows", type=int, default=60)
        sub.add_argument("--min-eval-rows", type=int, default=8)
        sub.add_argument("--news-min-fit-rows", type=int, default=60)
        sub.add_argument("--interval-level", type=float, default=0.8)
        sub.add_argument("--evidence-permutations", type=int, default=3)
        sub.add_argument("--no-evidence", action="store_true")
        sub.add_argument(
            "--synthetic",
            action="store_true",
            help="use the deterministic controlled fixture instead of files",
        )
        sub.add_argument("--synthetic-bars", type=int, default=1_800)
        sub.add_argument("--synthetic-seed", type=int, default=20_260_805)
        if name == "fit":
            sub.add_argument("--output-dir", required=True)
            sub.add_argument(
                "--controlled-inputs", action="store_true",
                help="mark supplied JSONL files as controlled or simulated evaluation data",
            )
        else:
            sub.add_argument("--artifact", required=True)
            sub.add_argument("--output", help="optional JSON output path")
        sub.add_argument("--quiet", action="store_true")
    for name, defaults, help_text in (
        ("bubble", DEFAULT_HORIZONS, "evaluate factors of changes in the market premium"),
        ("bubble-direction", ("15m", "2h"), "compare direct and distribution-based bubble probabilities"),
    ):
        bubble = subparsers.add_parser(name, help=help_text)
        bubble.add_argument("--offers", required=True, help="normalized market offer JSONL export")
        bubble.add_argument("--quotes", required=True, help="external quote JSONL export")
        bubble.add_argument("--cutoff", help="timezone-aware ISO-8601 replay cutoff")
        bubble.add_argument("--horizons", nargs="+", default=list(defaults))
        bubble.add_argument("--output-dir", required=True)
        bubble.add_argument("--threads", type=int, default=4, help="LightGBM worker threads")
        bubble.add_argument("--forward-test-from", help="report held-out origins after this timezone-aware instant")
        bubble.add_argument("--controlled-inputs", action="store_true")
        bubble.add_argument("--quiet", action="store_true")
    ablation = subparsers.add_parser(
        "bubble-ablation", help="score each feature family and the pruned full set",
    )
    ablation.add_argument("--npz-cache", help="cached origins/basis/matrix/feature_names arrays")
    ablation.add_argument("--offers", help="normalized market offer JSONL export")
    ablation.add_argument("--quotes", help="external quote JSONL export")
    ablation.add_argument("--cutoff", help="timezone-aware ISO-8601 replay cutoff")
    ablation.add_argument("--horizons", nargs="+", default=list(DEFAULT_HORIZONS))
    ablation.add_argument("--output-dir", required=True)
    ablation.add_argument("--threads", type=int, default=4, help="LightGBM worker threads")
    ablation.add_argument("--max-corr", type=float, default=0.95, help="train-only collinearity limit")
    ablation.add_argument("--forward-test-from", help="report held-out origins after this timezone-aware instant")
    ablation.add_argument("--controlled-inputs", action="store_true")
    ablation.add_argument("--quiet", action="store_true")
    lean = subparsers.add_parser(
        "bubble-lean", help="compare lean quote/calendar variants with train-only top-K selection",
    )
    lean.add_argument("--npz-cache", help="cached origins/basis/matrix/feature_names arrays")
    lean.add_argument("--offers", help="normalized market offer JSONL export")
    lean.add_argument("--quotes", help="external quote JSONL export")
    lean.add_argument("--cutoff", help="timezone-aware ISO-8601 replay cutoff")
    lean.add_argument("--horizons", nargs="+", default=["15m", "2h"])
    lean.add_argument("--variants", nargs="+", default=None, help="subset of the lean variants")
    lean.add_argument("--output-dir", required=True)
    lean.add_argument("--threads", type=int, default=4, help="LightGBM worker threads")
    lean.add_argument("--max-corr", type=float, default=0.95, help="train-only collinearity limit")
    lean.add_argument("--forward-test-from", help="report held-out origins after this timezone-aware instant")
    lean.add_argument("--controlled-inputs", action="store_true")
    lean.add_argument("--quiet", action="store_true")
    freeze = subparsers.add_parser(
        "bubble-forward-freeze", help="freeze immutable lean bubble boosters and historical priors",
    )
    freeze.add_argument("--npz-cache", help="cached origins/basis/matrix/feature_names arrays")
    freeze.add_argument("--offers", help="normalized market offer JSONL export")
    freeze.add_argument("--quotes", help="external quote JSONL export")
    freeze.add_argument("--cutoff", help="timezone-aware ISO-8601 history cutoff")
    freeze.add_argument("--horizons", nargs="+", default=["15m", "2h"])
    freeze.add_argument("--variant", default="quote_spreads_only")
    freeze.add_argument("--max-corr", type=float, default=0.95, help="train-only collinearity limit")
    freeze.add_argument("--threads", type=int, default=4, help="LightGBM worker threads")
    freeze.add_argument("--output-dir", required=True)
    freeze.add_argument("--quiet", action="store_true")
    score = subparsers.add_parser(
        "bubble-forward-score", help="score frozen snapshots and reconcile an earlier report",
    )
    score.add_argument(
        "--snapshot-dir", action="append", required=True,
        help="frozen snapshot directory or label=/path (repeatable)",
    )
    score.add_argument("--offers", required=True, help="normalized market offer JSONL export")
    score.add_argument("--quotes", required=True, help="external quote JSONL export")
    score.add_argument("--session-start", required=True, help="timezone-aware ISO-8601 scoring start")
    score.add_argument("--cutoff", help="timezone-aware ISO-8601 replay cutoff")
    score.add_argument("--overlap-npz", help="optional cached overlap matrix for parity checks")
    score.add_argument("--existing-report", help="optional earlier forward score to reconcile")
    score.add_argument("--threads", type=int, default=4, help="LightGBM worker threads")
    score.add_argument("--output-dir", required=True)
    score.add_argument("--quiet", action="store_true")
    return parser


def _run_bubble_direction(args: argparse.Namespace) -> int:
    from core.market_intelligence.private_gold_bubble_direct import DIRECTION_REPORT_FILENAME, run_direction_benchmark

    if args.threads < 1:
        raise ResearchInputError("--threads must be positive")
    directory = guard_output_path(Path(args.output_dir))
    replay = load_market_replay(Path(args.offers), Path(args.quotes), cutoff_epoch=_parse_cutoff(args.cutoff))
    report = run_direction_benchmark(
        replay, horizons=args.horizons, controlled=args.controlled_inputs, threads=args.threads,
        forward_start=_parse_cutoff(args.forward_test_from),
    )
    path = write_json(report, directory / DIRECTION_REPORT_FILENAME, compact=True)
    if not args.quiet:
        print(json.dumps({
            "report": path.name,
            "horizons": {
                name: {"status": block["status"], "scores": block.get("scores", {})}
                for name, block in report["horizons"].items()
            },
        }))
    return 0


def _run_bubble(args: argparse.Namespace) -> int:
    from core.market_intelligence.private_gold_bubble_research import (
        BUBBLE_REPORT_FILENAME,
        run_bubble_study,
    )

    if args.threads < 1:
        raise ResearchInputError("--threads must be positive")
    directory = guard_output_path(Path(args.output_dir))
    replay = load_market_replay(
        Path(args.offers), Path(args.quotes), cutoff_epoch=_parse_cutoff(args.cutoff)
    )
    report = run_bubble_study(
        replay, horizons=args.horizons, controlled=args.controlled_inputs, discovery_threads=args.threads,
        forward_start=_parse_cutoff(args.forward_test_from),
    )
    path = write_json(report, directory / BUBBLE_REPORT_FILENAME, compact=True)
    if not args.quiet:
        print(json.dumps({
            "report": path.name,
            "coverage": report["coverage"],
            "candidate_columns": report["discovery"]["candidate_columns"],
            "horizons": {
                name: {
                    "status": block["status"],
                    "holdout_rows": block["holdout_rows"],
                    "primary_supported_factors": [
                        factor for factor in block["ranking"]
                        if block["families"][factor]["grade"] == "SUPPORTED"
                    ],
                    "robust_factors": [
                        factor for factor in block["ranking"]
                        if block["families"][factor]["robust_to_stricter_freshness"]
                    ],
                    "robust_transition_factors": [
                        factor for factor in block["transitions"].get("ranking", [])
                        if block["families"][factor]["transition_evidence"]["robust_to_stricter_freshness"]
                    ],
                    "replay_scenario": block["transitions"]["latest_replay_scenario"]["status"],
                    "patterns_tested": block["discovery"]["tested_rules"],
                    "distribution_patterns_tested": block["discovery"]["distribution"]["tested_rules"],
                    "distribution_patterns_supported": sum(
                        any(rule.get(metric, {}).get("supported", False)
                            for metric in ("transition", "sign", "interval"))
                        for rule in block["discovery"]["distribution"]["rules"]
                    ),
                    "patterns_supported": sum(
                        any(rule.get(metric, {}).get("supported", False) for metric in ("amount", "transition"))
                        for rule in block["discovery"]["rules"]
                    ),
                }
                for name, block in report["horizons"].items()
            },
        }, ensure_ascii=False))
    return 0


def _run_bubble_ablation(args: argparse.Namespace) -> int:
    from core.market_intelligence.private_gold_bubble_ablation import (
        ABLATION_REPORT_FILENAME,
        run_bubble_ablation,
        run_bubble_ablation_from_npz,
    )

    if args.threads < 1:
        raise ResearchInputError("--threads must be positive")
    if not 0.0 < float(args.max_corr) <= 1.0:
        raise ResearchInputError("--max-corr must be within (0, 1]")
    cached = args.npz_cache
    if cached is not None and (args.offers or args.quotes):
        raise ResearchInputError("--npz-cache cannot be combined with --offers/--quotes")
    if cached is None and not (args.offers and args.quotes):
        raise ResearchInputError("either --npz-cache or both --offers and --quotes are required")
    directory = guard_output_path(Path(args.output_dir))
    forward_start = _parse_cutoff(args.forward_test_from)
    if cached is not None:
        report = run_bubble_ablation_from_npz(
            Path(cached), horizons=args.horizons, threads=int(args.threads),
            max_corr=float(args.max_corr), forward_start=forward_start,
            controlled=bool(args.controlled_inputs),
        )
    else:
        replay = load_market_replay(
            Path(args.offers), Path(args.quotes), cutoff_epoch=_parse_cutoff(args.cutoff)
        )
        report = run_bubble_ablation(
            replay, horizons=args.horizons, threads=int(args.threads),
            max_corr=float(args.max_corr), forward_start=forward_start,
            controlled=bool(args.controlled_inputs),
        )
    path = write_json(report, directory / ABLATION_REPORT_FILENAME, compact=True)
    if not args.quiet:
        print(json.dumps({
            "report": path.name,
            "feature_columns": report["feature_columns"],
            "max_corr": report["max_corr"],
            "horizons": {
                name: {
                    "status": block.get("status"),
                    "holdout_rows": block.get("holdout_rows"),
                    "ranking": block.get("summary", {}).get("ranking", []),
                    "best_family": block.get("summary", {}).get("best_direct_transition_family"),
                    "supported_families": block.get("summary", {}).get("supported_families", []),
                    "pruned_all_columns": block.get("summary", {}).get("pruned_all_columns"),
                    "full_all_columns": block.get("summary", {}).get("full_all_columns"),
                }
                for name, block in report["horizons"].items()
            },
        }, ensure_ascii=False))
    return 0


def _run_bubble_lean(args: argparse.Namespace) -> int:
    from core.market_intelligence.private_gold_bubble_lean import (
        LEAN_REPORT_FILENAME,
        LEAN_VARIANTS,
        run_bubble_lean,
        run_bubble_lean_from_npz,
    )

    if args.threads < 1:
        raise ResearchInputError("--threads must be positive")
    if not 0.0 < float(args.max_corr) <= 1.0:
        raise ResearchInputError("--max-corr must be within (0, 1]")
    variants = tuple(args.variants) if args.variants else LEAN_VARIANTS
    unknown = [name for name in variants if name not in LEAN_VARIANTS]
    if unknown:
        raise ResearchInputError(f"unknown lean variants: {unknown}")
    cached = args.npz_cache
    if cached is not None and (args.offers or args.quotes):
        raise ResearchInputError("--npz-cache cannot be combined with --offers/--quotes")
    if cached is None and not (args.offers and args.quotes):
        raise ResearchInputError("either --npz-cache or both --offers and --quotes are required")
    directory = guard_output_path(Path(args.output_dir))
    forward_start = _parse_cutoff(args.forward_test_from)
    if cached is not None:
        report = run_bubble_lean_from_npz(
            Path(cached), horizons=args.horizons, variants=variants,
            threads=int(args.threads), max_corr=float(args.max_corr),
            forward_start=forward_start, controlled=bool(args.controlled_inputs),
        )
    else:
        replay = load_market_replay(
            Path(args.offers), Path(args.quotes), cutoff_epoch=_parse_cutoff(args.cutoff)
        )
        report = run_bubble_lean(
            replay, horizons=args.horizons, variants=variants,
            threads=int(args.threads), max_corr=float(args.max_corr),
            forward_start=forward_start, controlled=bool(args.controlled_inputs),
        )
    path = write_json(report, directory / LEAN_REPORT_FILENAME, compact=True)
    if not args.quiet:
        print(json.dumps({
            "report": path.name,
            "feature_columns": report["feature_columns"],
            "max_corr": report["max_corr"],
            "horizons": {
                name: {
                    "status": block.get("status"),
                    "holdout_rows": block.get("holdout_rows"),
                    "ranking": block.get("summary", {}).get("ranking", []),
                    "best_lean_variant": block.get("summary", {}).get("best_lean_variant"),
                    "supported_vs_past_state": block.get("summary", {}).get(
                        "supported_vs_past_state", []
                    ),
                    "supported_vs_full_all": block.get("summary", {}).get(
                        "supported_vs_full_all", []
                    ),
                }
                for name, block in report["horizons"].items()
            },
        }, ensure_ascii=False))
    return 0


def _run_bubble_forward_freeze(args: argparse.Namespace) -> int:
    from core.market_intelligence.private_gold_bubble_forward import (
        FORWARD_MANIFEST_FILENAME,
        freeze_bubble_forward_snapshot,
        freeze_bubble_forward_snapshot_from_npz,
    )

    if args.threads < 1:
        raise ResearchInputError("--threads must be positive")
    if not 0.0 < float(args.max_corr) <= 1.0:
        raise ResearchInputError("--max-corr must be within (0, 1]")
    cached = args.npz_cache
    if cached is not None and (args.offers or args.quotes):
        raise ResearchInputError("--npz-cache cannot be combined with --offers/--quotes")
    if cached is None and not (args.offers and args.quotes):
        raise ResearchInputError("either --npz-cache or both --offers and --quotes are required")
    directory = guard_output_path(Path(args.output_dir))
    cutoff = _parse_cutoff(args.cutoff)
    if cached is not None:
        manifest = freeze_bubble_forward_snapshot_from_npz(
            Path(cached), output_dir=directory, horizons=args.horizons,
            variant=args.variant, max_corr=float(args.max_corr),
            threads=int(args.threads), cutoff_epoch=cutoff,
        )
    else:
        replay = load_market_replay(
            Path(args.offers), Path(args.quotes), cutoff_epoch=cutoff
        )
        manifest = freeze_bubble_forward_snapshot(
            replay, output_dir=directory, horizons=args.horizons,
            variant=args.variant, max_corr=float(args.max_corr),
            threads=int(args.threads), cutoff_epoch=cutoff,
        )
    if not args.quiet:
        print(json.dumps({
            "manifest": FORWARD_MANIFEST_FILENAME,
            "variant": manifest["variant"],
            "cutoff_epoch": manifest["closed_bar_history_cutoff_epoch"],
            "horizons": {
                name: {
                    "train_rows": model["train_rows"],
                    "calibration_rows": model["calibration_rows"],
                    "feature_count": len(model["feature_names"]),
                    "model_probability_weight": model["model_probability_weight"],
                    "latest_training_label_maturity": model["latest_training_label_maturity"],
                    "latest_calibration_label_maturity": model["latest_calibration_label_maturity"],
                }
                for name, model in manifest["models"].items()
            },
        }, ensure_ascii=False))
    return 0


def _run_bubble_forward_score(args: argparse.Namespace) -> int:
    from core.market_intelligence.private_gold_bubble_forward import (
        FORWARD_SCORE_FILENAME,
        load_forward_snapshot,
        parse_snapshot_arg,
        score_forward_snapshots,
    )

    if args.threads < 1:
        raise ResearchInputError("--threads must be positive")
    session_start = _parse_cutoff(args.session_start)
    if session_start is None:
        raise ResearchInputError("--session-start is required")
    snapshots = []
    for raw in args.snapshot_dir:
        label, path = parse_snapshot_arg(raw)
        snapshots.append(load_forward_snapshot(path, label=label))
    directory = guard_output_path(Path(args.output_dir))
    replay = load_market_replay(
        Path(args.offers), Path(args.quotes), cutoff_epoch=_parse_cutoff(args.cutoff)
    )
    report = score_forward_snapshots(
        replay, snapshots, session_start_epoch=int(session_start),
        overlap_npz_path=Path(args.overlap_npz) if args.overlap_npz else None,
        existing_report_path=Path(args.existing_report) if args.existing_report else None,
        threads=int(args.threads),
    )
    path = write_json(report, directory / FORWARD_SCORE_FILENAME, compact=True)
    if not args.quiet:
        print(json.dumps({
            "report": path.name,
            "session_start_epoch": report["session_start_epoch"],
            "data_cutoff_epoch": report["data_cutoff_epoch"],
            "snapshots": [entry["label"] for entry in report["snapshots"]],
            "overlap_parity": report["overlap_parity"],
            "horizons": {
                name: {
                    "session_rows": block["session_rows"],
                    "matured_rows": block["matured_rows"],
                    "nonoverlapping_rows": block["nonoverlapping_rows"],
                }
                for name, block in report["horizons"].items()
            },
        }, ensure_ascii=False))
    return 0


def _run_fit(args: argparse.Namespace) -> int:
    output_dir = guard_output_path(Path(args.output_dir))
    config = _config_from_args(args)
    replay, releases, news_provenance = _load_inputs(args)
    started = time.time()
    run = run_research(
        replay,
        releases,
        config=config,
        news_provenance=news_provenance,
        synthetic=bool(args.synthetic or args.controlled_inputs),
    )
    artifact = build_artifact(run, config=config)
    report_path = write_report(run.report, output_dir)
    artifact_path = write_artifact(artifact, output_dir)
    oof_path = write_oof(run, output_dir)
    summary = _summary(run.report)
    summary["outputs"] = {
        "report": report_path.name,
        "artifact": artifact_path.name,
        "held_out_forecasts": oof_path.name,
    }
    summary["timing"] = {
        "seconds": float(time.time() - started),
        "report_seconds": run.report.get("timing", {}).get("seconds"),
    }
    if not args.quiet:
        print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def _run_infer(args: argparse.Namespace) -> int:
    artifact_path = Path(args.artifact)
    artifact = load_artifact(artifact_path)
    replay, releases, news_provenance = _load_inputs(args)
    report = infer_last_closed_origin(
        artifact, replay, releases, news_provenance=news_provenance
    )
    if args.output:
        output_path = Path(args.output).expanduser().resolve()
        guard_output_path(output_path.parent)
        if LIVE_PATH_MARKER in output_path.name.lower():
            raise OutputPathRejected("refusing an output filename containing 'live'")
        write_json(report, output_path)
        report["output"] = output_path.name
    if not args.quiet:
        print(json.dumps(report, indent=2, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "fit":
            return _run_fit(args)
        if args.command == "bubble":
            return _run_bubble(args)
        if args.command == "bubble-direction":
            return _run_bubble_direction(args)
        if args.command == "bubble-ablation":
            return _run_bubble_ablation(args)
        if args.command == "bubble-lean":
            return _run_bubble_lean(args)
        if args.command == "bubble-forward-freeze":
            return _run_bubble_forward_freeze(args)
        if args.command == "bubble-forward-score":
            return _run_bubble_forward_score(args)
        return _run_infer(args)
    except (OSError, OutputPathRejected, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
