#!/usr/bin/env python3
"""Weekly champion/challenger self-recalibration for the private gold V2 suite.

The command is the only supported way to *automatically* refresh the promoted
melted-gold bundle.  It is deliberately conservative:

1. optionally re-scrubs the archived channel history;
2. trains a fresh Challenger into ``research-models/private-gold-challenger-<ts>``
   (never into the live estimator model tree);
3. compares the Challenger against hard quality requirements **and** the
   currently promoted Champion, allowing at most a 5% MAE regression;
4. only then promotes atomically, prunes stale challengers, and writes a JSON
   audit receipt.

A rejected Challenger never touches the Champion: the previous bundle and its
ingress policy stay exactly as they were.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Sequence


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.promote_private_gold_intelligence_bundle import (  # noqa: E402
    DEFAULT_ESTIMATOR_BUNDLE_DIR,
    DEFAULT_PROCESSOR_BUNDLE_DIR,
    MANIFEST_FILENAME,
    REPORT_FILENAME,
    PromotionRefused,
    promote_bundle,
    resolve_promotion_path,
)


RECEIPT_SCHEMA = "private_gold_weekly_recalibration/v1"
DEFAULT_STAGING_ROOT = "/srv/trading-bot/market-data/research-models"
DEFAULT_RECEIPT_PATH = (
    "/srv/trading-bot/market-data/research-models/weekly-recalibration-receipt.json"
)
CHALLENGER_PREFIX = "private-gold-challenger-"
REQUIRED_FEATURE_VERSION = "private-gold-factor-v2"
MODEL_B_KEY = "model_b_nowcast_lgbm"
AR1_KEY = "baseline_ar1_lag5m"
# Rolling test windows are never identical, so a small amount of MAE variance is
# tolerated while a genuinely degraded model is still blocked.
MAE_REGRESSION_TOLERANCE = 1.05
DEFAULT_KEEP_CHALLENGERS = 3
STATUS_PROMOTED = "PROMOTED"
STATUS_REJECTED = "REJECTED_BY_GATE"
STATUS_TRAINING_FAILED = "TRAINING_FAILED"
STATUS_DRY_RUN = "DRY_RUN"


class RecalibrationRefused(RuntimeError):
    """Raised when a requested path or artefact fails a safety gate."""


def _iso_utc(moment: datetime | None = None) -> str:
    value = (moment or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


def _finite(value: object) -> float | None:
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _test_block(report: Mapping[str, Any], model_key: str) -> Mapping[str, Any]:
    models = _mapping(_mapping(report.get("evaluation")).get("models"))
    return _mapping(_mapping(models.get(model_key)).get("test"))


def model_b_test_mae_bps(report: Mapping[str, Any]) -> float | None:
    return _finite(_test_block(report, MODEL_B_KEY).get("mae_bps"))


def ar1_test_mae_bps(report: Mapping[str, Any]) -> float | None:
    value = _finite(_test_block(report, AR1_KEY).get("mae_bps"))
    if value is not None:
        return value
    return _finite(_mapping(report.get("summary")).get("ar1_mae_bps"))


def model_c_ic_spearman(report: Mapping[str, Any]) -> float | None:
    block = _mapping(report.get("model_c_forecast_15m"))
    value = _finite(block.get("ic_spearman"))
    if value is not None:
        return value
    return _finite(_test_block(report, "model_c_forecast_15m_lgbm").get("ic_spearman"))


def champion_model_b_mae_bps(champion: Mapping[str, Any] | None) -> float | None:
    """Champion MAE from a bundle manifest ``research`` block or a report."""

    if not isinstance(champion, Mapping):
        return None
    research = _mapping(champion.get("research"))
    value = _finite(research.get("model_b_test_mae_bps"))
    if value is not None:
        return value
    return model_b_test_mae_bps(champion)


def evaluate_challenger_gate(
    challenger_report: Mapping[str, Any],
    champion_manifest_or_report: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Decide whether a Challenger may replace the current Champion."""

    reasons: list[str] = []
    feature_version = str(challenger_report.get("feature_version") or "")
    if feature_version != REQUIRED_FEATURE_VERSION:
        reasons.append(
            f"feature_version must be {REQUIRED_FEATURE_VERSION}, "
            f"got {feature_version or 'missing'}"
        )
    summary = _mapping(challenger_report.get("summary"))
    if summary.get("model_b_beats_ar1") is not True:
        reasons.append("summary.model_b_beats_ar1 must be true")
    challenger_mae = model_b_test_mae_bps(challenger_report)
    ar1_mae = ar1_test_mae_bps(challenger_report)
    if challenger_mae is None:
        reasons.append("challenger model_b_nowcast_lgbm.test.mae_bps is missing")
    elif ar1_mae is not None and challenger_mae > ar1_mae:
        reasons.append("challenger Model B MAE is worse than the AR(1) baseline")
    champion_mae = champion_model_b_mae_bps(champion_manifest_or_report)
    limit: float | None = None
    if champion_mae is not None and champion_mae > 0.0:
        limit = champion_mae * MAE_REGRESSION_TOLERANCE
        if challenger_mae is not None and challenger_mae > limit:
            reasons.append(
                "challenger Model B MAE "
                f"{challenger_mae:.4f} bps exceeds the champion "
                f"{champion_mae:.4f} bps by more than "
                f"{(MAE_REGRESSION_TOLERANCE - 1.0) * 100:.0f}%"
            )
    return {
        "status": STATUS_REJECTED if reasons else STATUS_PROMOTED,
        "reasons": reasons,
        "feature_version": feature_version,
        "challenger_b_mae_bps": challenger_mae,
        "champion_b_mae_bps": champion_mae,
        "mae_regression_limit_bps": limit,
        "ar1_mae_bps": ar1_mae,
        "challenger_model_c_ic_spearman": model_c_ic_spearman(challenger_report),
        "model_b_beats_ar1": summary.get("model_b_beats_ar1"),
    }


def load_report(directory: str | Path) -> dict[str, Any]:
    path = Path(directory) / REPORT_FILENAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RecalibrationRefused(f"research report missing: {path.name}") from exc
    except ValueError as exc:
        raise RecalibrationRefused("research report is not valid JSON") from exc
    if not isinstance(payload, Mapping):
        raise RecalibrationRefused("research report must be a JSON object")
    return dict(payload)


def load_champion_manifest(
    estimator_bundle_dir: str | Path, *, explicit: str | Path | None = None
) -> dict[str, Any] | None:
    path = (
        Path(explicit)
        if explicit is not None
        else Path(estimator_bundle_dir) / MANIFEST_FILENAME
    )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return dict(payload) if isinstance(payload, Mapping) else None


def resolve_staging_root(raw_path: str | Path) -> Path:
    """Staging may never resolve into the live estimator model tree."""

    return resolve_promotion_path(raw_path, label="--staging-root")


def resolve_receipt_path(raw_path: str | Path) -> Path:
    return resolve_promotion_path(raw_path, label="--receipt-path")


DEFAULT_ML_PYTHON = "/srv/trading-bot/market-data/ml-venv/bin/python"
MARKET_DB_CONTAINER = "market-private-pipeline-primary-market-database-1"


def _ml_python_executable() -> str:
    candidate = Path(DEFAULT_ML_PYTHON)
    return str(candidate) if candidate.is_file() else sys.executable


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    if not env.get("MARKET_POSTGRES_HOST"):
        try:
            probe = subprocess.run(
                [
                    "docker",
                    "inspect",
                    "-f",
                    "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                    MARKET_DB_CONTAINER,
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            ip_addr = (probe.stdout or "").strip()
            if probe.returncode == 0 and ip_addr:
                env["MARKET_POSTGRES_HOST"] = ip_addr
        except OSError:
            pass
    return env


def run_history_scrub(
    *, runner: Callable[..., Any] = subprocess.run
) -> dict[str, Any]:
    """Re-run the archive scrubber with ``--apply`` and return its exit status."""

    command = [_ml_python_executable(), "-m", "scripts.scrub_private_gold_history", "--apply"]
    completed = runner(
        command,
        cwd=str(REPO_ROOT),
        env=_subprocess_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    code = int(getattr(completed, "returncode", 1) or 0)
    return {"status": "APPLIED" if code == 0 else "FAILED", "exit_code": code}


def train_challenger(
    staging_dir: Path,
    *,
    n_estimators: int = 1_200,
    n_jobs: int = 4,
    with_raw_gram_codes: bool = True,
    min_date: str | None = None,
    max_date: str | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Train a fresh Challenger suite into ``staging_dir`` via the trainer CLI."""

    command = [
        _ml_python_executable(),
        "-m",
        "scripts.train_private_gold_factor_model",
        "--output-dir",
        str(staging_dir),
        "--quiet",
        "--n-estimators",
        str(int(n_estimators)),
        "--n-jobs",
        str(int(n_jobs)),
    ]
    if with_raw_gram_codes:
        command.append("--with-raw-gram-codes")
    if min_date:
        command += ["--min-date", str(min_date)]
    if max_date:
        command += ["--max-date", str(max_date)]
    completed = runner(
        command,
        cwd=str(REPO_ROOT),
        env=_subprocess_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    code = int(getattr(completed, "returncode", 1) or 0)
    if code != 0:
        raise RecalibrationRefused(f"challenger training exited with {code}")
    return load_report(staging_dir)


def prune_challengers(
    staging_root: str | Path,
    *,
    keep: int = DEFAULT_KEEP_CHALLENGERS,
    protect: str | Path | None = None,
) -> list[str]:
    """Delete stale ``private-gold-challenger-*`` copies, newest ``keep`` stay."""

    root = Path(staging_root)
    if not root.is_dir():
        return []
    protected = Path(protect).resolve() if protect is not None else None
    candidates = [path for path in root.glob(f"{CHALLENGER_PREFIX}*") if path.is_dir()]
    candidates.sort(
        key=lambda path: (path.stat().st_mtime, path.name), reverse=True
    )
    retained = max(int(keep), 1)
    removed: list[str] = []
    for index, path in enumerate(candidates):
        if index < retained or (protected is not None and path.resolve() == protected):
            continue
        try:
            shutil.rmtree(path)
        except OSError:
            continue
        removed.append(path.name)
    return removed


def write_receipt(path: str | Path, payload: Mapping[str, Any]) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{int(time.time() * 1_000_000)}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
            encoding="utf-8",
        )
        temporary.chmod(0o644)
        temporary.replace(target)
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass
    return target


def run_weekly_recalibration(
    *,
    staging_root: str | Path = DEFAULT_STAGING_ROOT,
    estimator_bundle_dir: str | Path = DEFAULT_ESTIMATOR_BUNDLE_DIR,
    processor_bundle_dir: str | Path = DEFAULT_PROCESSOR_BUNDLE_DIR,
    receipt_path: str | Path = DEFAULT_RECEIPT_PATH,
    keep_challengers: int = DEFAULT_KEEP_CHALLENGERS,
    dry_run: bool = False,
    skip_scrub: bool = False,
    challenger_trainer: Callable[[Path], Mapping[str, Any]] | None = None,
    scrub_runner: Callable[[], Mapping[str, Any]] | None = None,
    champion_manifest_path: str | Path | None = None,
    n_estimators: int = 1_200,
    n_jobs: int = 4,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run one weekly champion/challenger cycle and return the audit summary."""

    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    stamp = moment.strftime("%Y%m%dT%H%M%SZ")
    root = resolve_staging_root(staging_root)
    estimator_root = resolve_promotion_path(
        estimator_bundle_dir, label="--estimator-bundle-dir"
    )
    processor_root = resolve_promotion_path(
        processor_bundle_dir, label="--processor-bundle-dir"
    )
    receipt = None if dry_run else resolve_receipt_path(receipt_path)
    staging = root / f"{CHALLENGER_PREFIX}{stamp}"
    summary: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA,
        "status": STATUS_DRY_RUN if dry_run else STATUS_TRAINING_FAILED,
        "generated_at_utc": _iso_utc(moment),
        "dry_run": bool(dry_run),
        "staging_dir": str(staging),
        "estimator_bundle_dir": str(estimator_root),
        "processor_bundle_dir": str(processor_root),
        "scrub": {"status": "SKIPPED", "exit_code": None},
        "gate": None,
        "promotion": None,
        "pruned_challengers": [],
        "champion_b_mae_bps": None,
        "receipt_path": None if receipt is None else str(receipt),
    }
    if not skip_scrub:
        runner = scrub_runner or run_history_scrub
        try:
            summary["scrub"] = dict(runner() or {})
        except Exception as exc:  # noqa: BLE001 - a scrub failure must not leak secrets
            summary["scrub"] = {"status": "FAILED", "error": type(exc).__name__}
    champion = load_champion_manifest(
        estimator_root, explicit=champion_manifest_path
    )
    summary["champion_b_mae_bps"] = champion_model_b_mae_bps(champion)
    try:
        staging.mkdir(parents=True, exist_ok=True)
        if challenger_trainer is not None:
            report = dict(challenger_trainer(staging) or {})
            if not report:
                report = load_report(staging)
        else:
            report = train_challenger(
                staging, n_estimators=n_estimators, n_jobs=n_jobs
            )
    except Exception as exc:  # noqa: BLE001 - training failures are reported, not raised
        summary["status"] = STATUS_TRAINING_FAILED
        summary["training_error"] = type(exc).__name__
        if receipt is not None:
            write_receipt(receipt, summary)
        return summary
    gate = evaluate_challenger_gate(report, champion)
    summary["gate"] = gate
    if gate["status"] != STATUS_PROMOTED:
        summary["status"] = STATUS_REJECTED
        if receipt is not None:
            write_receipt(receipt, summary)
        return summary
    if dry_run:
        summary["status"] = STATUS_DRY_RUN
        return summary
    summary["promotion"] = promote_bundle(
        source_dir=staging,
        estimator_bundle_dir=estimator_root,
        processor_bundle_dir=processor_root,
        generated_at=moment,
    )
    summary["status"] = STATUS_PROMOTED
    summary["pruned_challengers"] = prune_challengers(
        root, keep=keep_challengers, protect=staging
    )
    if receipt is not None:
        write_receipt(receipt, summary)
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Weekly champion/challenger self-recalibration for the private "
            "melted-gold V2 intelligence bundle."
        )
    )
    parser.add_argument(
        "--staging-root",
        default=DEFAULT_STAGING_ROOT,
        help=f"research root for challenger artefacts (default: {DEFAULT_STAGING_ROOT})",
    )
    parser.add_argument(
        "--estimator-bundle-dir",
        default=DEFAULT_ESTIMATOR_BUNDLE_DIR,
        help="coin-estimator bundle directory that holds the Champion",
    )
    parser.add_argument(
        "--processor-bundle-dir",
        default=DEFAULT_PROCESSOR_BUNDLE_DIR,
        help="market-processor directory for the ingress policy",
    )
    parser.add_argument(
        "--receipt-path",
        default=DEFAULT_RECEIPT_PATH,
        help=f"JSON audit receipt path (default: {DEFAULT_RECEIPT_PATH})",
    )
    parser.add_argument(
        "--keep-challengers",
        type=int,
        default=DEFAULT_KEEP_CHALLENGERS,
        help="how many recent challenger directories to retain",
    )
    parser.add_argument(
        "--skip-scrub",
        action="store_true",
        help="skip the archive re-scrub (unit tests and dry runs)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="train and evaluate the gate without promoting or writing a receipt",
    )
    parser.add_argument("--n-estimators", type=int, default=1_200)
    parser.add_argument("--n-jobs", type=int, default=4)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        summary = run_weekly_recalibration(
            staging_root=args.staging_root,
            estimator_bundle_dir=args.estimator_bundle_dir,
            processor_bundle_dir=args.processor_bundle_dir,
            receipt_path=args.receipt_path,
            keep_challengers=int(args.keep_challengers),
            dry_run=bool(args.dry_run),
            skip_scrub=bool(args.skip_scrub),
            n_estimators=int(args.n_estimators),
            n_jobs=int(args.n_jobs),
        )
    except PromotionRefused as exc:
        print(f"recalibration refused: {exc}", file=sys.stderr)
        return 2
    except RecalibrationRefused as exc:
        print(f"recalibration failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if summary.get("status") in {STATUS_PROMOTED, STATUS_DRY_RUN} else 1


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
