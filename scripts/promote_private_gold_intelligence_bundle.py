#!/usr/bin/env python3
"""Explicitly promote the private melted-gold V2 intelligence bundle.

The command is the *only* supported way to turn research artefacts into a live
runtime bundle.  It refuses the live coin-estimator model root, validates every
booster by parsing it with the stdlib evaluator, derives the model-calibrated
ingress policy, and then atomically publishes:

* ``bundle_manifest.json`` + verified ``*.txt`` boosters into
  ``--estimator-bundle-dir`` (read by the coin-estimator sidecar publisher);
* ``ingress-submarket-policy.json`` into ``--processor-bundle-dir`` (read by the
  live causal ingress guard) and into the estimator bundle directory.

Nothing is written unless ``--confirm-promotion`` is passed, and ``--dry-run``
performs the complete validation and prints the summary without writing.
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import shutil
import sys
from typing import Any, Mapping, Sequence


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.private_gold_factor_features import (  # noqa: E402
    EXOGENOUS_STRUCTURAL_FEATURE_NAMES,
    FULL_FEATURE_NAMES,
    SUBMARKET_KEYS,
)
from core.market_intelligence.private_gold_live_intelligence import (  # noqa: E402
    BUNDLE_SCHEMA,
    HORIZONS,
    INGRESS_POLICY_SCHEMA,
    PrivateGoldIntelligenceError,
    StdlibLightGbmBooster,
)


DEFAULT_SOURCE_DIR = "/srv/trading-bot/market-data/research-models/private-gold-factor-v2"
DEFAULT_ESTIMATOR_BUNDLE_DIR = (
    "/srv/trading-bot/market-data/state/coin-estimator/coin-estimator/"
    "private-gold-intelligence"
)
DEFAULT_PROCESSOR_BUNDLE_DIR = (
    "/srv/trading-bot/market-data/state/market-processor/market-processor/"
    "private-gold-intelligence"
)
LIVE_MODEL_ROOT = Path("/srv/trading-bot/market-data/models")
REPORT_FILENAME = "factor_discovery_report.json"
POLICY_FILENAME = "ingress-submarket-policy.json"
MANIFEST_FILENAME = "bundle_manifest.json"
BUNDLE_OWNER_UID = 10001
BUNDLE_OWNER_GID = 10001
REQUIRED_FEATURE_VERSION = "private-gold-factor-v2"

# Cold-book reference policy for the anchor book itself: it never needs a
# cross-book shift, so its own spread is exactly zero.
ANCHOR_SUBMARKET_KEY = "PAPER_NORMAL_TOMORROW"
ANCHOR_POLICY: dict[str, Any] = {
    "expected_spread_bps": 0.0,
    "anomaly_floor_toman": 420_000,
    "quarantine_floor_toman": 580_000,
    "model_mad_floor_toman": 45_000,
}


class PromotionRefused(RuntimeError):
    """Raised when a requested path or report fails a safety gate."""


def _iso_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def resolve_promotion_path(raw_path: str | Path, *, label: str) -> Path:
    """Resolve one destination/source path and refuse the live model tree."""

    text = str(raw_path or "").strip()
    if not text:
        raise PromotionRefused(f"{label} is required")
    resolved = Path(text).expanduser().resolve()
    live_root = LIVE_MODEL_ROOT.expanduser()
    try:
        live_resolved = live_root.resolve()
    except OSError:  # pragma: no cover - an unresolvable root cannot be matched
        live_resolved = live_root
    if resolved == live_resolved or live_resolved in resolved.parents:
        raise PromotionRefused(
            f"{label} resolves inside the live estimator model root and must "
            "never be read or written by this CLI"
        )
    return resolved


def load_research_report(source_dir: Path) -> dict[str, Any]:
    report_path = source_dir / REPORT_FILENAME
    try:
        payload = json.loads(report_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PromotionRefused(f"research report missing: {REPORT_FILENAME}") from exc
    except ValueError as exc:
        raise PromotionRefused(f"research report is not valid JSON: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise PromotionRefused("research report must be a JSON object")
    return dict(payload)


def validate_research_report(report: Mapping[str, Any]) -> list[str]:
    """Return every hard validation failure in the research report."""

    errors: list[str] = []
    feature_version = str(report.get("feature_version") or "")
    if feature_version != REQUIRED_FEATURE_VERSION:
        errors.append(
            "feature_version must be "
            f"{REQUIRED_FEATURE_VERSION}, got {feature_version or 'missing'}"
        )
    summary = report.get("summary")
    summary = summary if isinstance(summary, Mapping) else {}
    if summary.get("model_b_beats_ar1") is not True:
        errors.append("summary.model_b_beats_ar1 must be true")
    submarkets = report.get("submarket_spread_models")
    submarkets = submarkets if isinstance(submarkets, Mapping) else {}
    blocks = submarkets.get("submarkets")
    if not isinstance(blocks, Mapping) or not blocks:
        errors.append("submarket_spread_models.submarkets is missing")
    evaluation = report.get("evaluation")
    evaluation = evaluation if isinstance(evaluation, Mapping) else {}
    models = evaluation.get("models")
    models = models if isinstance(models, Mapping) else {}
    if not isinstance(models.get("model_b_nowcast_lgbm"), Mapping):
        errors.append("evaluation.models.model_b_nowcast_lgbm is missing")
    return errors


def verify_boosters(source_dir: Path) -> dict[str, dict[str, int]]:
    """Parse every booster in the research directory with the stdlib engine."""

    verified: dict[str, dict[str, int]] = {}
    errors: list[str] = []
    for path in sorted(source_dir.glob("*.txt")):
        try:
            booster = StdlibLightGbmBooster.from_file(path)
        except PrivateGoldIntelligenceError as exc:
            errors.append(f"{path.name}: {exc}")
            continue
        verified[path.name] = {
            "trees": booster.tree_count,
            "max_feature_idx": booster.max_feature_idx,
        }
    if errors:
        raise PromotionRefused("; ".join(errors))
    if not verified:
        raise PromotionRefused("no booster files found in the research directory")
    return verified


def _number(value: object, *, default: float = 0.0) -> float:
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return parsed if parsed == parsed and abs(parsed) != float("inf") else default


def _model_b_nowcast_mae_toman(report: Mapping[str, Any]) -> float | None:
    evaluation = report.get("evaluation")
    evaluation = evaluation if isinstance(evaluation, Mapping) else {}
    models = evaluation.get("models")
    models = models if isinstance(models, Mapping) else {}
    block = models.get("model_b_nowcast_lgbm")
    block = block if isinstance(block, Mapping) else {}
    test = block.get("test")
    test = test if isinstance(test, Mapping) else {}
    mae_toman = _number(test.get("mae_toman"), default=0.0)
    if mae_toman > 0.0:
        return mae_toman
    mae_bps = _number(test.get("mae_bps"), default=0.0)
    reference_price = _number(report.get("reference_price_toman"), default=0.0)
    if mae_bps > 0.0 and reference_price > 0.0:
        return mae_bps * reference_price / 10_000.0
    return None


def _model_b_test_mae_bps(report: Mapping[str, Any]) -> float | None:
    """Model B out-of-sample MAE in bps, for the weekly champion comparison."""

    evaluation = report.get("evaluation")
    evaluation = evaluation if isinstance(evaluation, Mapping) else {}
    models = evaluation.get("models")
    models = models if isinstance(models, Mapping) else {}
    block = models.get("model_b_nowcast_lgbm")
    block = block if isinstance(block, Mapping) else {}
    test = block.get("test")
    test = test if isinstance(test, Mapping) else {}
    mae_bps = _number(test.get("mae_bps"), default=0.0)
    return mae_bps if mae_bps > 0.0 else None


def _model_c_ic_spearman(report: Mapping[str, Any]) -> float | None:
    """Model C 15m ranking IC, published for champion/challenger auditing."""

    block = report.get("model_c_forecast_15m")
    block = block if isinstance(block, Mapping) else {}
    value = block.get("ic_spearman")
    if value is None:
        evaluation = report.get("evaluation")
        evaluation = evaluation if isinstance(evaluation, Mapping) else {}
        models = evaluation.get("models")
        models = models if isinstance(models, Mapping) else {}
        block = models.get("model_c_forecast_15m_lgbm")
        block = block if isinstance(block, Mapping) else {}
        test = block.get("test")
        test = test if isinstance(test, Mapping) else {}
        value = test.get("ic_spearman")
    if value is None:
        return None
    parsed = _number(value, default=0.0)
    return parsed if parsed == parsed else None


def derive_submarket_policy(
    report: Mapping[str, Any],
    *,
    generated_at_utc: str,
) -> dict[str, Any]:
    """Build the ingress policy from the submarket models and Model B error."""

    submarkets = report.get("submarket_spread_models")
    submarkets = submarkets if isinstance(submarkets, Mapping) else {}
    blocks = submarkets.get("submarkets")
    blocks = blocks if isinstance(blocks, Mapping) else {}
    fallback_mae_toman = _model_b_nowcast_mae_toman(report) or 120_000.0
    entries: dict[str, Any] = {
        ANCHOR_SUBMARKET_KEY: {
            **ANCHOR_POLICY,
            "mae_toman": round(float(fallback_mae_toman), 2),
            "source": "anchor_reference_book",
        }
    }
    for key in SUBMARKET_KEYS:
        block = blocks.get(key)
        block = block if isinstance(block, Mapping) else {}
        mae_toman = _number(block.get("mae_toman"), default=0.0)
        if mae_toman <= 0.0:
            mae_toman = fallback_mae_toman
        median_spread_bps = _number(block.get("median_spread_bps"), default=0.0)
        entries[key] = {
            "expected_spread_bps": round(float(median_spread_bps), 4),
            "mae_toman": round(float(mae_toman), 2),
            "anomaly_floor_toman": int(
                max(380_000, min(650_000, round(3.2 * mae_toman)))
            ),
            "quarantine_floor_toman": int(
                max(520_000, min(850_000, round(4.5 * mae_toman)))
            ),
            "model_mad_floor_toman": int(max(40_000, round(0.5 * mae_toman))),
            "source": str(block.get("model") or "model_b_nowcast_mae_fallback"),
        }
    return {
        "schema_version": INGRESS_POLICY_SCHEMA,
        "generated_at_utc": generated_at_utc,
        "feature_version": str(report.get("feature_version") or ""),
        "model_version": str(report.get("report_version") or ""),
        "model_b_nowcast_mae_toman": round(float(fallback_mae_toman), 2),
        "submarkets": entries,
    }


def build_bundle_manifest(
    report: Mapping[str, Any],
    *,
    promoted_at_utc: str,
    policy: Mapping[str, Any],
    verified: Mapping[str, Mapping[str, int]],
) -> dict[str, Any]:
    """Assemble the bundle manifest that the runtime publisher loads."""

    expected_names = ["model_b_nowcast"]
    expected_names += [f"model_forecast_{horizon}" for horizon in HORIZONS]
    expected_names += [f"model_price_ret_{horizon}" for horizon in HORIZONS]
    expected_names += [f"submarket_{key}" for key in SUBMARKET_KEYS]
    models = {
        name: f"{name}.txt" for name in expected_names if f"{name}.txt" in verified
    }
    dataset = report.get("dataset")
    dataset = dataset if isinstance(dataset, Mapping) else {}
    policy_submarkets = policy.get("submarkets")
    policy_submarkets = (
        policy_submarkets if isinstance(policy_submarkets, Mapping) else {}
    )
    blocks = report.get("submarket_spread_models")
    blocks = blocks if isinstance(blocks, Mapping) else {}
    block_map = blocks.get("submarkets")
    block_map = block_map if isinstance(block_map, Mapping) else {}
    submarkets: dict[str, Any] = {}
    for key in SUBMARKET_KEYS:
        entry = policy_submarkets.get(key)
        entry = entry if isinstance(entry, Mapping) else {}
        block = block_map.get(key)
        block = block if isinstance(block, Mapping) else {}
        submarkets[key] = {
            "model": str(block.get("model") or "model_b_nowcast_mae_fallback"),
            "median_spread_bps": _number(block.get("median_spread_bps"), default=0.0),
            "mae_bps": _number(block.get("mae_bps"), default=0.0),
            "mae_toman": _number(entry.get("mae_toman"), default=0.0),
            "carry_intercept": _number(block.get("carry_intercept"), default=0.0),
            "carry_slope": _number(block.get("carry_slope"), default=0.0),
            "ingress": dict(entry),
        }
    return {
        "schema_version": BUNDLE_SCHEMA,
        "feature_version": str(report.get("feature_version") or ""),
        "model_version": str(report.get("report_version") or ""),
        "promoted_at_utc": promoted_at_utc,
        "model_b_uses_ar1_init_score": True,
        "structural_feature_names": list(EXOGENOUS_STRUCTURAL_FEATURE_NAMES),
        "full_feature_names": list(FULL_FEATURE_NAMES),
        "submarket_feature_names": list(EXOGENOUS_STRUCTURAL_FEATURE_NAMES)
        + ["lagged_today_tmr_carry_bps"],
        "horizons": list(HORIZONS),
        "submarkets": submarkets,
        "models": models,
        "research": {
            "report_version": str(report.get("report_version") or ""),
            "generated_at_epoch": report.get("generated_at_epoch"),
            "bars": dataset.get("bars"),
            "first_bar_epoch": dataset.get("first_bar_epoch"),
            "last_bar_epoch": dataset.get("last_bar_epoch"),
            # Champion comparison inputs for the weekly challenger gate.
            "model_b_test_mae_bps": _model_b_test_mae_bps(report),
            "model_c_ic_spearman": _model_c_ic_spearman(report),
        },
        "validation": {
            "boosters": {name: dict(payload) for name, payload in verified.items()},
            "model_b_beats_ar1": True,
        },
    }


def _matches_bundle_owner(path: Path) -> bool:
    for candidate in (path, path.parent, path.parent.parent):
        try:
            stat = candidate.stat()
        except OSError:
            continue
        if stat.st_uid == BUNDLE_OWNER_UID:
            return True
    return False


def _ensure_bundle_directory(directory: Path, *, warnings: list[str]) -> None:
    preserve_owner = _matches_bundle_owner(directory)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o755)
    except OSError:
        pass
    if preserve_owner:
        try:
            os.chown(directory, BUNDLE_OWNER_UID, BUNDLE_OWNER_GID)
        except OSError as exc:
            warnings.append(
                f"could not preserve bundle ownership on {directory.name}: {exc.strerror}"
            )


def _preserve_bundle_ownership(path: Path, *, warnings: list[str]) -> None:
    """Keep ``10001:10001`` ownership when the parent directory uses it."""

    if not _matches_bundle_owner(path.parent):
        return
    try:
        os.chown(path, BUNDLE_OWNER_UID, BUNDLE_OWNER_GID)
    except OSError as exc:
        warnings.append(f"could not preserve bundle ownership on {path.name}: {exc.strerror}")


def _atomic_write_json(
    path: Path,
    payload: Mapping[str, Any],
    *,
    warnings: list[str],
) -> None:
    _ensure_bundle_directory(path.parent, warnings=warnings)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
            encoding="utf-8",
        )
        os.chmod(temp, 0o644)
        os.replace(temp, path)
    finally:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass
    _preserve_bundle_ownership(path, warnings=warnings)


def _atomic_copy(
    source: Path,
    destination: Path,
    *,
    warnings: list[str],
) -> None:
    _ensure_bundle_directory(destination.parent, warnings=warnings)
    temp = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    try:
        shutil.copyfile(source, temp)
        os.chmod(temp, 0o644)
        os.replace(temp, destination)
    finally:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass
    _preserve_bundle_ownership(destination, warnings=warnings)


def promote_bundle(
    *,
    source_dir: str | Path,
    estimator_bundle_dir: str | Path,
    processor_bundle_dir: str | Path,
    dry_run: bool = False,
    generated_at: datetime | None = None,
) -> dict[str, Any]:
    """Validate the research output and publish the runtime bundle."""

    source = resolve_promotion_path(source_dir, label="--source-dir")
    estimator_root = resolve_promotion_path(
        estimator_bundle_dir, label="--estimator-bundle-dir"
    )
    processor_root = resolve_promotion_path(
        processor_bundle_dir, label="--processor-bundle-dir"
    )
    report = load_research_report(source)
    errors = validate_research_report(report)
    if errors:
        raise PromotionRefused("; ".join(errors))
    verified = verify_boosters(source)
    promoted_at_utc = _iso_utc(generated_at or datetime.now(timezone.utc))
    policy = derive_submarket_policy(report, generated_at_utc=promoted_at_utc)
    manifest = build_bundle_manifest(
        report,
        promoted_at_utc=promoted_at_utc,
        policy=policy,
        verified=verified,
    )
    summary: dict[str, Any] = {
        "status": "DRY_RUN" if dry_run else "PROMOTED",
        "source_dir": str(source),
        "estimator_bundle_dir": str(estimator_root),
        "processor_bundle_dir": str(processor_root),
        "promoted_at_utc": promoted_at_utc,
        "feature_version": manifest["feature_version"],
        "models": dict(manifest["models"]),
        "boosters": sorted(verified),
        "submarkets": sorted(policy["submarkets"]),
        "warnings": [],
    }
    if dry_run:
        summary["manifest"] = manifest
        summary["ingress_submarket_policy"] = policy
        return summary
    warnings: list[str] = summary["warnings"]
    for name in summary["models"].values():
        _atomic_copy(source / name, estimator_root / name, warnings=warnings)
    _atomic_write_json(estimator_root / MANIFEST_FILENAME, manifest, warnings=warnings)
    _atomic_write_json(
        estimator_root / POLICY_FILENAME, policy, warnings=warnings
    )
    _atomic_write_json(
        processor_root / POLICY_FILENAME, policy, warnings=warnings
    )
    summary["written"] = {
        "estimator": sorted(
            [str(estimator_root / name) for name in summary["models"].values()]
            + [
                str(estimator_root / MANIFEST_FILENAME),
                str(estimator_root / POLICY_FILENAME),
            ]
        ),
        "processor": [str(processor_root / POLICY_FILENAME)],
    }
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Promote the private melted-gold V2 intelligence bundle from an "
            "isolated research directory into the runtime state directories."
        )
    )
    parser.add_argument(
        "--source-dir",
        default=DEFAULT_SOURCE_DIR,
        help=f"research output directory (default: {DEFAULT_SOURCE_DIR})",
    )
    parser.add_argument(
        "--estimator-bundle-dir",
        default=DEFAULT_ESTIMATOR_BUNDLE_DIR,
        help="coin-estimator bundle directory for the sidecar publisher",
    )
    parser.add_argument(
        "--processor-bundle-dir",
        default=DEFAULT_PROCESSOR_BUNDLE_DIR,
        help="market-processor directory for the ingress policy",
    )
    parser.add_argument(
        "--confirm-promotion",
        action="store_true",
        help="required to write the bundle; without it the CLI refuses to publish",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate everything and print the summary without writing",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.dry_run and not args.confirm_promotion:
        print(
            "refusing to publish without --confirm-promotion (use --dry-run to validate)",
            file=sys.stderr,
        )
        return 2
    try:
        summary = promote_bundle(
            source_dir=args.source_dir,
            estimator_bundle_dir=args.estimator_bundle_dir,
            processor_bundle_dir=args.processor_bundle_dir,
            dry_run=bool(args.dry_run),
        )
    except PromotionRefused as exc:
        print(f"promotion refused: {exc}", file=sys.stderr)
        return 2
    except PrivateGoldIntelligenceError as exc:
        print(f"promotion failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
