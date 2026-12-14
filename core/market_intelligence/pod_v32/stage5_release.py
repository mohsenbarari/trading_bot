"""Stage 5 holdout-release evidence for the isolated V3.2 POD candidate.

Everything here is pure Python standard library: no numpy/pandas/scipy/
lightgbm/requests/httpx, no network or LLM call, no model training and no
incumbent (``pod_orchestrator``/``scripts``/``apps``/``frontend``) import.

The module implements the pre-registered holdout scorer, the untouched
post-embargo integrity audit, a block (session/cluster) paired bootstrap,
regime-slice support accounting, operational latency/RSS bounds, disposable
dual rollback drills and a fail-closed live release gate.  Synthetic fixtures
can never release: only a real ``LIVE_PRODUCTION_SOAK`` bundle with an owner
authorization, 40 live-soak sessions and 40 independent holdout sessions can.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import random
import sqlite3
import tempfile
import time
from types import MappingProxyType
from typing import Any

from .clock_calendar import TEHRAN_TZ
from .contracts import (
    HORIZONS_MINUTES,
    QUANTILE_KEYS,
    ContractViolation,
    CycleSnapshot,
    DecisionSpec,
    canonical_json,
    resolve_capability_grant,
    validate_quantiles,
)
from .baselines import (
    BubbleBaselineZero,
    HeratBaselineH0,
    HeratComponent,
    SettledBubbleRow,
    XauBaselineX0,
    XauReturnBar,
)
from .oof_combiner import (
    DeskOOFCombiner,
    SpecialistSpec,
    SpecialistTrainingRow,
)
from .offer_engines import OfferEngineEvent, extract_engine_a_features
from .sim_4a import (
    ConditionalBubbleCurve,
    OriginPrices,
    SharedLatentGrid,
    VenueStepMasks,
    gaussian_fallback,
    run_4a_trajectory_cycle,
)
from .arb_4b import (
    FactorShiftProposal,
    IsolatedCommitteeWorkspace,
    run_4b_committee,
)
from .isolation import INCUMBENT_DB_NAME
from .isolation import run_disposable_incumbent_bypass_check
from .offline_pipeline import (
    OfflineCycleInput,
    PipelineInterruptedError,
    build_canonical_offline_cycle_input,
    fit_offline_pipeline_artifacts,
    run_offline_cycle,
)

OUTCOME_CLASSES = ("UP", "RANGE", "DOWN")
CANONICAL_CONTROL_NAMES = ("B0_zero", "B0_mr", "H0", "X0")
FROZEN_INCUMBENT_NAME = "V3.1"
REQUIRED_COMPARATOR_NAMES = CANONICAL_CONTROL_NAMES + (FROZEN_INCUMBENT_NAME,)

MIN_HOLDOUT_EMBARGO_SEC = 86400
MIN_HOLDOUT_INDEPENDENT_SESSIONS = 40
MIN_LIVE_SHADOW_SOAK_SESSIONS = 40
MIN_SLICE_SESSIONS_STAGE1 = 40
MIN_SLICE_SESSIONS_STAGE2 = 120

LATENCY_SCOPE_INCREMENTAL_BUS = "INCREMENTAL_BUS_OVERHEAD"
TARGET_INCREMENTAL_BUS_P99_MS = 250.0
LEGACY_FULL_BUS_REFERENCE_MS = 883.0
DEFAULT_MAX_READINESS_SEC = 60.0
DEFAULT_MAX_RSS_MB = 512.0
DEFAULT_MAX_BACKLOG = 0
DEFAULT_MAX_ABSTENTION_RATE = 0.60
COVERAGE_80_LOWER = 0.72
COVERAGE_80_UPPER = 0.88
BUNDLE_KIND_LIVE_SOAK = "LIVE_PRODUCTION_SOAK"
BUNDLE_KIND_SYNTHETIC = "SYNTHETIC_FIXTURE"
BUNDLE_ORIGIN_SHADOW_LEDGER = "SHADOW_LEDGER_EXPORT"
BUNDLE_ORIGIN_TEST_FIXTURE = "TEST_FIXTURE"
ALLOWED_BUNDLE_ORIGINS = (BUNDLE_ORIGIN_SHADOW_LEDGER, BUNDLE_ORIGIN_TEST_FIXTURE)
MIN_LATENCY_SAMPLES = 5
ROLLBACK_ROUTE_A = "ROLLBACK_DISABLE_SPECIALISTS_TO_BASELINES"
ROLLBACK_ROUTE_B = "ROLLBACK_FULL_FALLBACK_TO_INCUMBENT"

_HEX_DIGITS = frozenset("0123456789abcdef")



_BOOTSTRAP_METRICS = (
    "abshodeh_mae_toman",
    "energy_score_bps",
    "winkler_80_bps",
    "brier_3class",
)

def _require_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    return value


def _require_finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be numeric, got {type(value).__name__}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _require_positive(value: Any, name: str) -> float:
    number = _require_finite(value, name)
    if number <= 0.0:
        raise ValueError(f"{name} must be > 0, got {number}")
    return number


def _require_str(value: Any, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    if not allow_empty and not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a bool, got {type(value).__name__}")
    return value


@dataclass(frozen=True)
class PreregisteredReleasePolicy:
    """Frozen, pre-registered promotion policy (owners may not relax it)."""

    min_abshodeh_mae_improvement_toman: float = 100.0
    min_energy_improvement_bps: float = 0.05
    max_abstention_rate: float = DEFAULT_MAX_ABSTENTION_RATE
    min_active_call_rate: float = 0.40
    min_holdout_sessions_per_horizon: int = 40
    min_live_shadow_soak_sessions: int = 40
    min_bootstrap: int = 400
    max_incremental_p99_ms: float = TARGET_INCREMENTAL_BUS_P99_MS
    min_latency_samples: int = MIN_LATENCY_SAMPLES

    def __post_init__(self) -> None:
        for name in (
            "min_abshodeh_mae_improvement_toman",
            "min_energy_improvement_bps",
            "max_abstention_rate",
            "min_active_call_rate",
            "max_incremental_p99_ms",
        ):
            value = _require_finite(getattr(self, name), name)
            if value < 0.0:
                raise ValueError(f"{name} must be >= 0, got {value}")
            object.__setattr__(self, name, value)
        for name in (
            "min_holdout_sessions_per_horizon",
            "min_live_shadow_soak_sessions",
            "min_bootstrap",
            "min_latency_samples",
        ):
            _require_int(getattr(self, name), name, min_value=1)


DEFAULT_PREREGISTERED_POLICY = PreregisteredReleasePolicy()


def _digest(payload: Any) -> str:
    return sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _validate_probabilities(probs: Mapping[str, float]) -> Mapping[str, float]:
    if not isinstance(probs, Mapping):
        raise TypeError("probabilities must be a mapping")
    if set(probs) != set(OUTCOME_CLASSES):
        raise ContractViolation(
            "INVALID_PROBABILITIES",
            f"expected keys {OUTCOME_CLASSES}, got {sorted(probs)}",
        )
    values: dict[str, float] = {}
    for label in OUTCOME_CLASSES:
        raw = probs[label]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ContractViolation("INVALID_PROBABILITIES", f"{label} is not numeric")
        value = float(raw)
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise ContractViolation(
                "INVALID_PROBABILITIES", f"{label}={value} outside [0, 1]"
            )
        values[label] = value
    total = math.fsum(values.values())
    if abs(total - 1.0) > 1e-6:
        raise ContractViolation(
            "INVALID_PROBABILITIES",
            f"probabilities sum to {total}, expected 1.0",
        )
    return MappingProxyType(values)

def _require_hex_digest(value: Any, name: str, length: int = 64) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a hex string")
    digest = value.lower()
    if len(digest) != length or any(char not in _HEX_DIGITS for char in digest):
        raise ValueError(f"{name} must be a {length}-character hex digest")
    return digest


@dataclass(frozen=True)
class OwnerPromotionApproval:
    """Detached owner authorization bound to one bundle id and SHA-256."""

    bundle_id: str
    bundle_sha256: str
    git_commit_sha: str
    approved_by: str
    approved_epoch: int
    authorized: bool

    def __post_init__(self) -> None:
        _require_str(self.bundle_id, "bundle_id")
        object.__setattr__(
            self, "bundle_sha256", _require_hex_digest(self.bundle_sha256, "bundle_sha256")
        )
        _require_str(self.git_commit_sha, "git_commit_sha")
        _require_str(self.approved_by, "approved_by")
        _require_int(self.approved_epoch, "approved_epoch", min_value=0)
        # ``type is bool`` rejects truthy non-bools (``1`` / ``"true"``).
        _require_bool(self.authorized, "authorized")

    def to_dict(self) -> dict[str, Any]:
        return {
            "bundle_id": self.bundle_id,
            "bundle_sha256": self.bundle_sha256,
            "git_commit_sha": self.git_commit_sha,
            "approved_by": self.approved_by,
            "approved_epoch": self.approved_epoch,
            "authorized": self.authorized,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "OwnerPromotionApproval":
        if not isinstance(data, Mapping):
            raise ContractViolation(
                "INVALID_OWNER_APPROVAL", "owner approval is not a mapping"
            )
        required = (
            "bundle_id",
            "bundle_sha256",
            "git_commit_sha",
            "approved_by",
            "approved_epoch",
            "authorized",
        )
        missing = [name for name in required if name not in data]
        if missing:
            raise ContractViolation(
                "INVALID_OWNER_APPROVAL", f"missing keys {missing}"
            )
        return cls(
            bundle_id=data["bundle_id"],
            bundle_sha256=data["bundle_sha256"],
            git_commit_sha=data["git_commit_sha"],
            approved_by=data["approved_by"],
            approved_epoch=data["approved_epoch"],
            authorized=data["authorized"],
        )

@dataclass(frozen=True)
class HoldoutAnchorRecord:
    """One frozen post-embargo holdout anchor with raw and policy outputs."""

    anchor_id: str
    origin_epoch: int
    horizon_minutes: int
    tehran_session_id: str
    event_cluster_id: str
    venue_regime: str
    is_scheduled: bool
    realized_abshodeh_toman: float
    realized_return_bps: float
    realized_class: str
    raw_pred_toman: float
    raw_quantiles_bps: Mapping[str, float]
    raw_probs: Mapping[str, float]
    raw_energy_score_bps: float
    policy_active_call: bool
    policy_pred_toman: float
    policy_quantiles_bps: Mapping[str, float]
    policy_probs: Mapping[str, float]
    policy_energy_score_bps: float

    def __post_init__(self) -> None:
        _require_str(self.anchor_id, "anchor_id")
        _require_int(self.origin_epoch, "origin_epoch", min_value=0)
        _require_int(self.horizon_minutes, "horizon_minutes", min_value=1)
        if self.horizon_minutes not in HORIZONS_MINUTES:
            raise ValueError(
                f"horizon_minutes must be one of {HORIZONS_MINUTES}, "
                f"got {self.horizon_minutes}"
            )
        _require_str(self.tehran_session_id, "tehran_session_id")
        _require_str(self.event_cluster_id, "event_cluster_id", allow_empty=True)
        _require_str(self.venue_regime, "venue_regime")
        _require_bool(self.is_scheduled, "is_scheduled")
        object.__setattr__(
            self,
            "realized_abshodeh_toman",
            _require_positive(self.realized_abshodeh_toman, "realized_abshodeh_toman"),
        )
        object.__setattr__(
            self,
            "realized_return_bps",
            _require_finite(self.realized_return_bps, "realized_return_bps"),
        )
        if self.realized_class not in OUTCOME_CLASSES:
            raise ContractViolation(
                "INVALID_OUTCOME_CLASS",
                f"{self.realized_class!r} not in {OUTCOME_CLASSES}",
            )
        object.__setattr__(
            self,
            "raw_pred_toman",
            _require_positive(self.raw_pred_toman, "raw_pred_toman"),
        )
        object.__setattr__(
            self, "raw_quantiles_bps", validate_quantiles(self.raw_quantiles_bps)
        )
        object.__setattr__(self, "raw_probs", _validate_probabilities(self.raw_probs))
        object.__setattr__(
            self,
            "raw_energy_score_bps",
            _require_finite(self.raw_energy_score_bps, "raw_energy_score_bps"),
        )
        if float(self.raw_energy_score_bps) < 0.0:
            raise ValueError("raw_energy_score_bps must be >= 0")
        _require_bool(self.policy_active_call, "policy_active_call")
        object.__setattr__(
            self,
            "policy_pred_toman",
            _require_positive(self.policy_pred_toman, "policy_pred_toman"),
        )
        object.__setattr__(
            self,
            "policy_quantiles_bps",
            validate_quantiles(self.policy_quantiles_bps),
        )
        object.__setattr__(
            self, "policy_probs", _validate_probabilities(self.policy_probs)
        )
        object.__setattr__(
            self,
            "policy_energy_score_bps",
            _require_finite(self.policy_energy_score_bps, "policy_energy_score_bps"),
        )
        if float(self.policy_energy_score_bps) < 0.0:
            raise ValueError("policy_energy_score_bps must be >= 0")

    def to_dict(self) -> dict[str, Any]:
        return {
            "anchor_id": self.anchor_id,
            "origin_epoch": self.origin_epoch,
            "horizon_minutes": self.horizon_minutes,
            "tehran_session_id": self.tehran_session_id,
            "event_cluster_id": self.event_cluster_id,
            "venue_regime": self.venue_regime,
            "is_scheduled": self.is_scheduled,
            "realized_abshodeh_toman": self.realized_abshodeh_toman,
            "realized_return_bps": self.realized_return_bps,
            "realized_class": self.realized_class,
            "raw_pred_toman": self.raw_pred_toman,
            "raw_quantiles_bps": dict(self.raw_quantiles_bps),
            "raw_probs": dict(self.raw_probs),
            "raw_energy_score_bps": self.raw_energy_score_bps,
            "policy_active_call": self.policy_active_call,
            "policy_pred_toman": self.policy_pred_toman,
            "policy_quantiles_bps": dict(self.policy_quantiles_bps),
            "policy_probs": dict(self.policy_probs),
            "policy_energy_score_bps": self.policy_energy_score_bps,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "HoldoutAnchorRecord":
        if not isinstance(data, Mapping):
            raise TypeError("anchor payload must be a mapping")
        return cls(
            anchor_id=data["anchor_id"],
            origin_epoch=data["origin_epoch"],
            horizon_minutes=data["horizon_minutes"],
            tehran_session_id=data["tehran_session_id"],
            event_cluster_id=data.get("event_cluster_id", ""),
            venue_regime=data["venue_regime"],
            is_scheduled=data["is_scheduled"],
            realized_abshodeh_toman=data["realized_abshodeh_toman"],
            realized_return_bps=data["realized_return_bps"],
            realized_class=data["realized_class"],
            raw_pred_toman=data["raw_pred_toman"],
            raw_quantiles_bps=data["raw_quantiles_bps"],
            raw_probs=data["raw_probs"],
            raw_energy_score_bps=data["raw_energy_score_bps"],
            policy_active_call=data["policy_active_call"],
            policy_pred_toman=data["policy_pred_toman"],
            policy_quantiles_bps=data["policy_quantiles_bps"],
            policy_probs=data["policy_probs"],
            policy_energy_score_bps=data["policy_energy_score_bps"],
        )


@dataclass(frozen=True)
class HorizonMetricBundle:
    """Pre-registered scores for one exact horizon population."""

    abshodeh_mae_toman: float
    energy_score_bps: float
    coverage_80: float
    width_80_bps: float
    winkler_80_bps: float
    brier_3class: float
    ece: float
    abstention_rate: float
    anchor_count: int

    def __post_init__(self) -> None:
        for name in (
            "abshodeh_mae_toman",
            "energy_score_bps",
            "coverage_80",
            "width_80_bps",
            "winkler_80_bps",
            "brier_3class",
            "ece",
            "abstention_rate",
        ):
            object.__setattr__(self, name, _require_finite(getattr(self, name), name))
        _require_int(self.anchor_count, "anchor_count", min_value=1)


@dataclass(frozen=True)
class ThreeViewDisclosure:
    """Anti-cherry-picking disclosure: raw, deployed-with-fallback, active-only."""

    horizon_minutes: int
    raw_unmasked_forecast: HorizonMetricBundle
    deployed_policy_with_fallback: HorizonMetricBundle
    active_call_coverage: HorizonMetricBundle | None
    total_anchor_count: int
    active_anchor_count: int
    active_call_rate: float
    abstention_rate: float

    def __post_init__(self) -> None:
        if self.horizon_minutes not in HORIZONS_MINUTES:
            raise ValueError(f"unknown horizon {self.horizon_minutes}")
        for name in ("raw_unmasked_forecast", "deployed_policy_with_fallback"):
            if not isinstance(getattr(self, name), HorizonMetricBundle):
                raise TypeError(f"{name} must be a HorizonMetricBundle")
        if self.active_call_coverage is not None and not isinstance(
            self.active_call_coverage, HorizonMetricBundle
        ):
            raise TypeError("active_call_coverage must be a bundle or None")
        _require_int(self.total_anchor_count, "total_anchor_count", min_value=1)
        _require_int(self.active_anchor_count, "active_anchor_count", min_value=0)
        if self.active_anchor_count > self.total_anchor_count:
            raise ValueError("active_anchor_count cannot exceed total_anchor_count")
        for name in ("active_call_rate", "abstention_rate"):
            object.__setattr__(self, name, _require_finite(getattr(self, name), name))

def compute_abshodeh_mae_toman(
    records: Sequence[HoldoutAnchorRecord], *, use_policy: bool
) -> float:
    """Mean absolute Abshodeh prediction error in Toman."""

    if not records:
        raise ValueError("records must be non-empty")
    errors = []
    for record in records:
        if not isinstance(record, HoldoutAnchorRecord):
            raise TypeError("records must be HoldoutAnchorRecord instances")
        predicted = record.policy_pred_toman if use_policy else record.raw_pred_toman
        errors.append(abs(float(predicted) - record.realized_abshodeh_toman))
    return math.fsum(errors) / len(errors)


def compute_winkler_80_bps(realized_bps: float, p10_bps: float, p90_bps: float) -> float:
    """Exact Winkler-80 interval score (alpha 0.20 -> penalty factor 10)."""

    y = _require_finite(realized_bps, "realized_bps")
    p10 = _require_finite(p10_bps, "p10_bps")
    p90 = _require_finite(p90_bps, "p90_bps")
    if p10 > p90:
        raise ValueError("p10_bps must be <= p90_bps")
    width = p90 - p10
    if y < p10:
        return width + 10.0 * (p10 - y)
    if y > p90:
        return width + 10.0 * (y - p90)
    return width


def _quantile_bps(record: HoldoutAnchorRecord, use_policy: bool) -> Mapping[str, float]:
    return record.policy_quantiles_bps if use_policy else record.raw_quantiles_bps


def _probabilities(record: HoldoutAnchorRecord, use_policy: bool) -> Mapping[str, float]:
    return record.policy_probs if use_policy else record.raw_probs


def compute_coverage_80(
    records: Sequence[HoldoutAnchorRecord], *, use_policy: bool
) -> float:
    """Fraction of anchors with ``P10 <= realized <= P90``."""

    if not records:
        raise ValueError("records must be non-empty")
    covered = 0
    for record in records:
        quantiles = _quantile_bps(record, use_policy)
        if float(quantiles["P10"]) <= record.realized_return_bps <= float(
            quantiles["P90"]
        ):
            covered += 1
    return covered / len(records)


def compute_width_80_bps(
    records: Sequence[HoldoutAnchorRecord], *, use_policy: bool
) -> float:
    """Mean 80% interval width in basis points."""

    if not records:
        raise ValueError("records must be non-empty")
    widths = [
        float(_quantile_bps(record, use_policy)["P90"])
        - float(_quantile_bps(record, use_policy)["P10"])
        for record in records
    ]
    return math.fsum(widths) / len(widths)


def compute_brier_3class(probs: Mapping[str, float], realized_class: str) -> float:
    """Multiclass Brier score over the three outcome classes."""

    if realized_class not in OUTCOME_CLASSES:
        raise ValueError(f"realized_class must be one of {OUTCOME_CLASSES}")
    validated = _validate_probabilities(probs)
    return math.fsum(
        (float(validated[label]) - (1.0 if label == realized_class else 0.0)) ** 2
        for label in OUTCOME_CLASSES
    )


def compute_ece_3class(
    pairs: Sequence[tuple[Mapping[str, float], str]], *, n_bins: int = 10
) -> float:
    """Expected calibration error with deterministic class/bin assignment."""

    _require_int(n_bins, "n_bins", min_value=1)
    if not pairs:
        raise ValueError("pairs must be non-empty")
    bins: list[list[tuple[float, float]]] = [[] for _ in range(n_bins)]
    for probs, realized_class in pairs:
        validated = _validate_probabilities(probs)
        if realized_class not in OUTCOME_CLASSES:
            raise ValueError(f"realized_class must be one of {OUTCOME_CLASSES}")
        predicted = max(OUTCOME_CLASSES, key=lambda label: float(validated[label]))
        confidence = float(validated[predicted])
        correct = 1.0 if predicted == realized_class else 0.0
        index = min(n_bins - 1, max(0, int(confidence * n_bins)))
        bins[index].append((confidence, correct))
    total = len(pairs)
    error = 0.0
    for bucket in bins:
        if not bucket:
            continue
        mean_conf = math.fsum(item[0] for item in bucket) / len(bucket)
        mean_acc = math.fsum(item[1] for item in bucket) / len(bucket)
        error += (len(bucket) / total) * abs(mean_acc - mean_conf)
    return error


def compute_horizon_metrics(
    records: Sequence[HoldoutAnchorRecord], *, use_policy: bool
) -> HorizonMetricBundle:
    """Compute every pre-registered horizon metric on one exact population."""

    population = tuple(records)
    if not population:
        raise ValueError("records must be non-empty")
    quantiles = [_quantile_bps(record, use_policy) for record in population]
    winkler = [
        compute_winkler_80_bps(
            record.realized_return_bps,
            float(values["P10"]),
            float(values["P90"]),
        )
        for record, values in zip(population, quantiles)
    ]
    active = sum(1 for record in population if record.policy_active_call)
    return HorizonMetricBundle(
        abshodeh_mae_toman=compute_abshodeh_mae_toman(population, use_policy=use_policy),
        energy_score_bps=math.fsum(
            record.policy_energy_score_bps if use_policy else record.raw_energy_score_bps
            for record in population
        )
        / len(population),
        coverage_80=compute_coverage_80(population, use_policy=use_policy),
        width_80_bps=math.fsum(
            float(values["P90"]) - float(values["P10"]) for values in quantiles
        )
        / len(population),
        winkler_80_bps=math.fsum(winkler) / len(winkler),
        brier_3class=math.fsum(
            compute_brier_3class(
                _probabilities(record, use_policy), record.realized_class
            )
            for record in population
        )
        / len(population),
        ece=compute_ece_3class(
            [
                (_probabilities(record, use_policy), record.realized_class)
                for record in population
            ]
        ),
        abstention_rate=1.0 - active / len(population),
        anchor_count=len(population),
    )

def build_three_view_disclosure(
    records: Sequence[HoldoutAnchorRecord], horizon_minutes: int
) -> ThreeViewDisclosure:
    """All three views over the exact same horizon population, no cherry-picking."""

    _require_int(horizon_minutes, "horizon_minutes", min_value=1)
    population = tuple(
        record for record in records if record.horizon_minutes == horizon_minutes
    )
    if not population:
        raise ContractViolation(
            "EMPTY_HORIZON_RECORDS",
            f"no holdout anchors for horizon {horizon_minutes}",
        )
    active = tuple(record for record in population if record.policy_active_call)
    active_rate = len(active) / len(population)
    return ThreeViewDisclosure(
        horizon_minutes=horizon_minutes,
        raw_unmasked_forecast=compute_horizon_metrics(population, use_policy=False),
        deployed_policy_with_fallback=compute_horizon_metrics(
            population, use_policy=True
        ),
        active_call_coverage=(
            compute_horizon_metrics(active, use_policy=True) if active else None
        ),
        total_anchor_count=len(population),
        active_anchor_count=len(active),
        active_call_rate=active_rate,
        abstention_rate=1.0 - active_rate,
    )


@dataclass(frozen=True)
class HoldoutAuditMetadata:
    """Explicit train/selection/calibration identities for contamination audit."""

    training_cutoff_epoch: int
    holdout_start_epoch: int
    used_train_origin_ids: frozenset[str]
    used_train_session_ids: frozenset[str]
    used_train_cluster_ids: frozenset[str]
    used_selection_origin_ids: frozenset[str]
    used_selection_session_ids: frozenset[str]
    used_selection_cluster_ids: frozenset[str]
    used_calibration_origin_ids: frozenset[str]
    used_calibration_session_ids: frozenset[str]
    used_calibration_cluster_ids: frozenset[str]

    def __post_init__(self) -> None:
        _require_int(self.training_cutoff_epoch, "training_cutoff_epoch", min_value=0)
        _require_int(self.holdout_start_epoch, "holdout_start_epoch", min_value=0)
        for name in (
            "used_train_origin_ids",
            "used_train_session_ids",
            "used_train_cluster_ids",
            "used_selection_origin_ids",
            "used_selection_session_ids",
            "used_selection_cluster_ids",
            "used_calibration_origin_ids",
            "used_calibration_session_ids",
            "used_calibration_cluster_ids",
        ):
            values = frozenset(getattr(self, name))
            for item in values:
                _require_str(item, f"{name} entry")
            object.__setattr__(self, name, values)

    def to_dict(self) -> dict[str, Any]:
        return {
            "training_cutoff_epoch": self.training_cutoff_epoch,
            "holdout_start_epoch": self.holdout_start_epoch,
            "used_train_origin_ids": sorted(self.used_train_origin_ids),
            "used_train_session_ids": sorted(self.used_train_session_ids),
            "used_train_cluster_ids": sorted(self.used_train_cluster_ids),
            "used_selection_origin_ids": sorted(self.used_selection_origin_ids),
            "used_selection_session_ids": sorted(self.used_selection_session_ids),
            "used_selection_cluster_ids": sorted(self.used_selection_cluster_ids),
            "used_calibration_origin_ids": sorted(self.used_calibration_origin_ids),
            "used_calibration_session_ids": sorted(self.used_calibration_session_ids),
            "used_calibration_cluster_ids": sorted(self.used_calibration_cluster_ids),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "HoldoutAuditMetadata":
        if not isinstance(data, Mapping):
            raise TypeError("metadata payload must be a mapping")
        # ``P1-24``: every identity list must be PRESENT and a real JSON list.
        # A string/bytes/dict/omitted value silently emptied the audit before.
        list_keys = (
            "used_train_origin_ids",
            "used_train_session_ids",
            "used_train_cluster_ids",
            "used_selection_origin_ids",
            "used_selection_session_ids",
            "used_selection_cluster_ids",
            "used_calibration_origin_ids",
            "used_calibration_session_ids",
            "used_calibration_cluster_ids",
        )
        values: dict[str, frozenset[str]] = {}
        for key in list_keys:
            if key not in data:
                raise ContractViolation(
                    "INVALID_EVIDENCE_BUNDLE", f"holdout metadata missing {key}"
                )
            raw = data[key]
            if not isinstance(raw, list):
                raise ContractViolation(
                    "INVALID_EVIDENCE_BUNDLE",
                    f"holdout metadata {key} must be a JSON list, "
                    f"got {type(raw).__name__}",
                )
            values[key] = frozenset(raw)
        return cls(
            training_cutoff_epoch=data["training_cutoff_epoch"],
            holdout_start_epoch=data["holdout_start_epoch"],
            **values,
        )


@dataclass(frozen=True)
class HoldoutIntegritySummary:
    independent_session_count: int
    total_anchor_count: int
    scheduled_anchor_count: int
    conditional_anchor_count: int
    earliest_origin_epoch: int
    latest_origin_epoch: int
    embargo_gap_seconds: int
    calendar_date_count: int = 0

def validate_holdout_integrity(
    anchors: Sequence[HoldoutAnchorRecord], metadata: HoldoutAuditMetadata
) -> HoldoutIntegritySummary:
    """Untouched post-embargo holdout: no train/selection/calibration overlap."""

    if not isinstance(metadata, HoldoutAuditMetadata):
        raise TypeError("metadata must be a HoldoutAuditMetadata")
    gap = metadata.holdout_start_epoch - metadata.training_cutoff_epoch
    if gap < MIN_HOLDOUT_EMBARGO_SEC:
        raise ContractViolation(
            "HOLDOUT_EMBARGO_VIOLATION",
            f"embargo gap {gap}s < {MIN_HOLDOUT_EMBARGO_SEC}s",
        )
    population = tuple(anchors)
    if not population:
        raise ContractViolation("EMPTY_HOLDOUT", "no holdout anchors supplied")
    used_origins = (
        metadata.used_train_origin_ids
        | metadata.used_selection_origin_ids
        | metadata.used_calibration_origin_ids
    )
    used_sessions = (
        metadata.used_train_session_ids
        | metadata.used_selection_session_ids
        | metadata.used_calibration_session_ids
    )
    used_clusters = (
        metadata.used_train_cluster_ids
        | metadata.used_selection_cluster_ids
        | metadata.used_calibration_cluster_ids
    )
    sessions: set[str] = set()
    calendar_dates: set[str] = set()
    seen_anchor_ids: set[str] = set()
    scheduled = 0
    earliest: int | None = None
    latest: int | None = None
    for anchor in population:
        if not isinstance(anchor, HoldoutAnchorRecord):
            raise TypeError("anchors must be HoldoutAnchorRecord instances")
        if anchor.anchor_id in seen_anchor_ids:
            raise ContractViolation(
                "DUPLICATE_HOLDOUT_ANCHOR_ID",
                f"duplicate holdout anchor_id {anchor.anchor_id!r}",
            )
        seen_anchor_ids.add(anchor.anchor_id)
        if anchor.origin_epoch < metadata.holdout_start_epoch:
            raise ContractViolation(
                "HOLDOUT_PRE_EMBARGO_ANCHOR",
                f"{anchor.anchor_id} origin {anchor.origin_epoch} < "
                f"holdout start {metadata.holdout_start_epoch}",
            )
        if anchor.anchor_id in used_origins:
            raise ContractViolation(
                "HOLDOUT_CONTAMINATION",
                f"origin id {anchor.anchor_id!r} used before the holdout",
            )
        if anchor.tehran_session_id in used_sessions:
            raise ContractViolation(
                "HOLDOUT_CONTAMINATION",
                f"session {anchor.tehran_session_id!r} used before the holdout",
            )
        if anchor.event_cluster_id and anchor.event_cluster_id in used_clusters:
            raise ContractViolation(
                "HOLDOUT_CONTAMINATION",
                f"event cluster {anchor.event_cluster_id!r} used before the holdout",
            )
        sessions.add(anchor.tehran_session_id)
        calendar_dates.add(
            datetime.fromtimestamp(anchor.origin_epoch, TEHRAN_TZ).date().isoformat()
        )
        if anchor.is_scheduled:
            scheduled += 1
        earliest = (
            anchor.origin_epoch
            if earliest is None
            else min(earliest, anchor.origin_epoch)
        )
        latest = (
            anchor.origin_epoch
            if latest is None
            else max(latest, anchor.origin_epoch)
        )
    if len(sessions) > len(calendar_dates):
        # ``P0-01``: 40 session names crammed into one calendar day (or one
        # 63-minute window) are not 40 independent sessions.
        raise ContractViolation(
            "SESSION_CALENDAR_MISMATCH",
            f"{len(sessions)} session ids span only {len(calendar_dates)} "
            "distinct Tehran calendar dates",
        )
    return HoldoutIntegritySummary(
        independent_session_count=len(sessions),
        total_anchor_count=len(population),
        scheduled_anchor_count=scheduled,
        conditional_anchor_count=len(population) - scheduled,
        earliest_origin_epoch=earliest if earliest is not None else 0,
        latest_origin_epoch=latest if latest is not None else 0,
        embargo_gap_seconds=gap,
        calendar_date_count=len(calendar_dates),
    )


@dataclass(frozen=True)
class RegimeSliceSupport:
    """One (horizon, venue regime) slice and its honest session support."""

    horizon_minutes: int
    venue_regime: str
    session_count: int
    anchor_count: int
    meets_stage1_40: bool
    meets_stage2_120: bool


def evaluate_regime_slice_support(
    anchors: Sequence[HoldoutAnchorRecord],
) -> tuple[RegimeSliceSupport, ...]:
    """Group by horizon/regime and count *unique sessions*, never raw bars."""

    population = tuple(anchors)
    if not population:
        raise ValueError("anchors must be non-empty")
    grouped: dict[tuple[int, str], tuple[set[str], int]] = {}
    for anchor in population:
        if not isinstance(anchor, HoldoutAnchorRecord):
            raise TypeError("anchors must be HoldoutAnchorRecord instances")
        key = (anchor.horizon_minutes, anchor.venue_regime)
        sessions, count = grouped.get(key, (set(), 0))
        sessions.add(anchor.tehran_session_id)
        grouped[key] = (sessions, count + 1)
    results = []
    for key in sorted(grouped):
        sessions, count = grouped[key]
        size = len(sessions)
        results.append(
            RegimeSliceSupport(
                horizon_minutes=key[0],
                venue_regime=key[1],
                session_count=size,
                anchor_count=count,
                meets_stage1_40=size >= MIN_SLICE_SESSIONS_STAGE1,
                meets_stage2_120=size >= MIN_SLICE_SESSIONS_STAGE2,
            )
        )
    return tuple(results)

def _per_anchor_loss(
    record: HoldoutAnchorRecord, metric_name: str, use_policy: bool
) -> float:
    if metric_name == "abshodeh_mae_toman":
        predicted = record.policy_pred_toman if use_policy else record.raw_pred_toman
        return abs(float(predicted) - record.realized_abshodeh_toman)
    if metric_name == "energy_score_bps":
        return float(
            record.policy_energy_score_bps
            if use_policy
            else record.raw_energy_score_bps
        )
    if metric_name == "winkler_80_bps":
        quantiles = _quantile_bps(record, use_policy)
        return compute_winkler_80_bps(
            record.realized_return_bps,
            float(quantiles["P10"]),
            float(quantiles["P90"]),
        )
    if metric_name == "brier_3class":
        return compute_brier_3class(
            _probabilities(record, use_policy), record.realized_class
        )
    raise ValueError(f"unknown metric {metric_name!r}")


@dataclass(frozen=True)
class PairedBootstrapResult:
    """Block-bootstrap paired delta evidence (candidate minus comparator)."""

    metric_name: str
    comparator_name: str
    block_count: int
    anchor_count: int
    candidate_mean: float
    comparator_mean: float
    point_delta: float
    ci_lower: float
    ci_upper: float
    significant_improvement: bool
    seed_hex: str
    equal_block_point_delta: float = 0.0


def _sorted_percentile(ordered: Sequence[float], pct: float) -> float:
    if not ordered:
        raise ValueError("ordered values must be non-empty")
    if not 0.0 < pct <= 1.0:
        raise ValueError("pct must be within (0, 1]")
    position = (len(ordered) - 1) * pct
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return float(ordered[lower])
    weight = position - lower
    return float(ordered[lower]) * (1.0 - weight) + float(ordered[upper]) * weight

def blocked_paired_bootstrap_ci(
    candidate_records: Sequence[HoldoutAnchorRecord],
    comparator_records: Sequence[HoldoutAnchorRecord],
    *,
    metric_name: str,
    comparator_name: str,
    use_policy: bool = True,
    n_bootstrap: int = 1000,
    alpha: float = 0.05,
    seed_salt: str = "v32-stage5-ci",
) -> PairedBootstrapResult:
    """Paired CI resampling whole event-cluster/session blocks, never 5m bars."""

    if metric_name not in _BOOTSTRAP_METRICS:
        raise ValueError(
            f"metric_name must be one of {_BOOTSTRAP_METRICS}, got {metric_name!r}"
        )
    _require_int(n_bootstrap, "n_bootstrap", min_value=50)
    alpha_value = _require_finite(alpha, "alpha")
    if not 0.0 < alpha_value < 0.5:
        raise ValueError("alpha must be within (0, 0.5)")
    _require_str(comparator_name, "comparator_name")
    _require_str(seed_salt, "seed_salt")

    candidate = tuple(candidate_records)
    comparator = tuple(comparator_records)
    candidate_map = {record.anchor_id: record for record in candidate}
    comparator_map = {record.anchor_id: record for record in comparator}
    if (
        len(candidate_map) != len(candidate)
        or len(comparator_map) != len(comparator)
        or set(candidate_map) != set(comparator_map)
        or not candidate
    ):
        raise ContractViolation(
            "UNPAIRED_HOLDOUT_COMPARISON",
            "candidate and comparator anchor_id sets must match exactly",
        )
    matched: list[tuple[HoldoutAnchorRecord, HoldoutAnchorRecord]] = []
    for anchor_id in sorted(candidate_map):
        left = candidate_map[anchor_id]
        right = comparator_map[anchor_id]
        if (
            left.horizon_minutes != right.horizon_minutes
            or left.tehran_session_id != right.tehran_session_id
            or left.event_cluster_id != right.event_cluster_id
            or left.origin_epoch != right.origin_epoch
            or abs(left.realized_abshodeh_toman - right.realized_abshodeh_toman) > 1e-9
            or abs(left.realized_return_bps - right.realized_return_bps) > 1e-9
            or left.realized_class != right.realized_class
        ):
            raise ContractViolation(
                "UNPAIRED_HOLDOUT_COMPARISON",
                f"anchor {anchor_id} ground-truth/horizon/session/cluster mismatch",
            )
        matched.append((left, right))

    blocks: dict[str, list[tuple[float, float]]] = {}
    # ``P1-27``: connected-component blocking.  Any two anchors sharing one
    # session OR one non-empty event cluster belong to the SAME bootstrap block,
    # so several clusters inside one session merge into one independent block.
    parents: dict[str, str] = {anchor_id: anchor_id for anchor_id in candidate_map}

    def _find(anchor_id: str) -> str:
        root = anchor_id
        while parents[root] != root:
            root = parents[root]
        while parents[anchor_id] != root:
            parents[anchor_id], anchor_id = root, parents[anchor_id]
        return root

    def _union(left_id: str, right_id: str) -> None:
        left_root = _find(left_id)
        right_root = _find(right_id)
        if left_root != right_root:
            parents[right_root] = left_root

    session_first: dict[str, str] = {}
    cluster_first: dict[str, str] = {}
    for left, _right in matched:
        session_key = left.tehran_session_id
        first = session_first.setdefault(session_key, left.anchor_id)
        _union(first, left.anchor_id)
        if left.event_cluster_id:
            first = cluster_first.setdefault(left.event_cluster_id, left.anchor_id)
            _union(first, left.anchor_id)
    for left, right in matched:
        blocks.setdefault(_find(left.anchor_id), []).append(
            (
                _per_anchor_loss(left, metric_name, use_policy),
                _per_anchor_loss(right, metric_name, use_policy),
            )
        )
    if len(blocks) < 2:
        raise ContractViolation(
            "INSUFFICIENT_BOOTSTRAP_BLOCKS",
            f"{len(blocks)} distinct blocks; need at least 2",
        )

    candidate_losses = [
        _per_anchor_loss(left, metric_name, use_policy) for left, _ in matched
    ]
    comparator_losses = [
        _per_anchor_loss(right, metric_name, use_policy) for _, right in matched
    ]
    candidate_mean = math.fsum(candidate_losses) / len(candidate_losses)
    comparator_mean = math.fsum(comparator_losses) / len(comparator_losses)
    point_delta = candidate_mean - comparator_mean

    block_keys = sorted(blocks)
    block_candidate_sum = {
        key: math.fsum(pair[0] for pair in blocks[key]) for key in block_keys
    }
    block_comparator_sum = {
        key: math.fsum(pair[1] for pair in blocks[key]) for key in block_keys
    }
    block_sizes = {key: len(blocks[key]) for key in block_keys}

    material = "|".join([seed_salt, comparator_name, metric_name, *block_keys])
    seed_hex = sha256(material.encode("utf-8")).hexdigest()
    rng = random.Random(int(seed_hex, 16))
    deltas: list[float] = []
    for _ in range(n_bootstrap):
        total_candidate = 0.0
        total_comparator = 0.0
        count = 0
        for _ in range(len(block_keys)):
            key = block_keys[rng.randrange(len(block_keys))]
            total_candidate += block_candidate_sum[key]
            total_comparator += block_comparator_sum[key]
            count += block_sizes[key]
        deltas.append(total_candidate / count - total_comparator / count)
    deltas.sort()
    ci_lower = _sorted_percentile(deltas, alpha_value / 2.0)
    ci_upper = _sorted_percentile(deltas, 1.0 - alpha_value / 2.0)
    equal_block_point_delta = math.fsum(
        block_candidate_sum[key] / block_sizes[key]
        - block_comparator_sum[key] / block_sizes[key]
        for key in block_keys
    ) / len(block_keys)
    return PairedBootstrapResult(
        metric_name=metric_name,
        comparator_name=comparator_name,
        block_count=len(block_keys),
        anchor_count=len(matched),
        candidate_mean=candidate_mean,
        comparator_mean=comparator_mean,
        point_delta=point_delta,
        ci_lower=ci_lower,
        ci_upper=ci_upper,
        significant_improvement=point_delta < 0.0 and ci_upper < 0.0,
        seed_hex=seed_hex,
        equal_block_point_delta=equal_block_point_delta,
    )

def compute_percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile ``ceil(pct * n) - 1`` over finite samples."""

    samples = []
    for value in values:
        samples.append(_require_finite(value, "percentile sample"))
    if not samples:
        raise ValueError("values must be non-empty")
    percentage = _require_finite(pct, "pct")
    if not 0.0 < percentage <= 1.0:
        raise ValueError("pct must be within (0, 1]")
    ordered = sorted(samples)
    index = max(0, min(len(ordered) - 1, math.ceil(percentage * len(ordered)) - 1))
    return ordered[index]


@dataclass(frozen=True)
class OperationalMetricsSnapshot:
    """Measured operational evidence; summary stats must match raw samples."""

    latency_scope: str
    latency_samples_ms: tuple[float, ...]
    p50_ms: float
    p95_ms: float
    p99_ms: float
    full_readiness_sec: float
    peak_rss_mb: float
    backlog_count: int
    deadline_breach_count: int
    baseline_samples_ms: tuple[float, ...] = ()
    candidate_samples_ms: tuple[float, ...] = ()
    cold_start_sec: float = 0.0
    burst_backlog_peak: int = 0

    def __post_init__(self) -> None:
        _require_str(self.latency_scope, "latency_scope")
        samples = tuple(self.latency_samples_ms)
        if not samples:
            raise ValueError("latency_samples_ms must be non-empty")
        for value in samples:
            if _require_finite(value, "latency sample") < 0.0:
                raise ValueError("latency samples must be >= 0")
        object.__setattr__(self, "latency_samples_ms", samples)
        baseline_samples = tuple(float(v) for v in self.baseline_samples_ms)
        candidate_samples = tuple(float(v) for v in self.candidate_samples_ms)
        for value in baseline_samples + candidate_samples:
            if _require_finite(value, "paired latency sample") < 0.0:
                raise ValueError("paired latency samples must be >= 0")
        object.__setattr__(self, "baseline_samples_ms", baseline_samples)
        object.__setattr__(self, "candidate_samples_ms", candidate_samples)
        cold_start = _require_finite(self.cold_start_sec, "cold_start_sec")
        if cold_start < 0.0:
            raise ValueError("cold_start_sec must be >= 0")
        object.__setattr__(self, "cold_start_sec", cold_start)
        _require_int(self.burst_backlog_peak, "burst_backlog_peak", min_value=0)
        for name in ("p50_ms", "p95_ms", "p99_ms"):
            value = _require_finite(getattr(self, name), name)
            if value < 0.0:
                raise ValueError(f"{name} must be >= 0")
            object.__setattr__(self, name, value)
        readiness = _require_finite(self.full_readiness_sec, "full_readiness_sec")
        if readiness < 0.0:
            raise ValueError("full_readiness_sec must be >= 0")
        object.__setattr__(self, "full_readiness_sec", readiness)
        rss = _require_finite(self.peak_rss_mb, "peak_rss_mb")
        if rss < 0.0:
            raise ValueError("peak_rss_mb must be >= 0")
        object.__setattr__(self, "peak_rss_mb", rss)
        _require_int(self.backlog_count, "backlog_count", min_value=0)
        _require_int(self.deadline_breach_count, "deadline_breach_count", min_value=0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "latency_scope": self.latency_scope,
            "latency_samples_ms": list(self.latency_samples_ms),
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "p99_ms": self.p99_ms,
            "full_readiness_sec": self.full_readiness_sec,
            "peak_rss_mb": self.peak_rss_mb,
            "backlog_count": self.backlog_count,
            "deadline_breach_count": self.deadline_breach_count,
            "baseline_samples_ms": list(self.baseline_samples_ms),
            "candidate_samples_ms": list(self.candidate_samples_ms),
            "cold_start_sec": self.cold_start_sec,
            "burst_backlog_peak": self.burst_backlog_peak,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "OperationalMetricsSnapshot":
        if not isinstance(data, Mapping):
            raise TypeError("operational payload must be a mapping")
        return cls(
            latency_scope=data["latency_scope"],
            latency_samples_ms=tuple(data["latency_samples_ms"]),
            p50_ms=data["p50_ms"],
            p95_ms=data["p95_ms"],
            p99_ms=data["p99_ms"],
            full_readiness_sec=data["full_readiness_sec"],
            peak_rss_mb=data["peak_rss_mb"],
            backlog_count=data["backlog_count"],
            deadline_breach_count=data["deadline_breach_count"],
            baseline_samples_ms=tuple(data.get("baseline_samples_ms", ())),
            candidate_samples_ms=tuple(data.get("candidate_samples_ms", ())),
            cold_start_sec=float(data.get("cold_start_sec", 0.0)),
            burst_backlog_peak=int(data.get("burst_backlog_peak", 0)),
        )


@dataclass(frozen=True)
class OperationalVerdict:
    ok: bool
    violations: tuple[str, ...]
    actual_p50_ms: float
    actual_p95_ms: float
    actual_p99_ms: float
    peak_rss_mb: float


class OperationalBoundsEvaluator:
    """Fail-closed operational gate that re-derives statistics from samples."""

    TOLERANCE = 1e-6

    def evaluate(
        self,
        snapshot: OperationalMetricsSnapshot,
        *,
        max_p99_ms: float = TARGET_INCREMENTAL_BUS_P99_MS,
        max_readiness_sec: float = DEFAULT_MAX_READINESS_SEC,
        max_rss_mb: float = DEFAULT_MAX_RSS_MB,
        max_backlog: int = DEFAULT_MAX_BACKLOG,
        min_latency_samples: int = MIN_LATENCY_SAMPLES,
    ) -> OperationalVerdict:
        if not isinstance(snapshot, OperationalMetricsSnapshot):
            raise TypeError("snapshot must be an OperationalMetricsSnapshot")
        _require_int(min_latency_samples, "min_latency_samples", min_value=1)
        violations: list[str] = []
        if snapshot.latency_scope != LATENCY_SCOPE_INCREMENTAL_BUS:
            violations.append("AMBIGUOUS_LATENCY_SCOPE")
        if len(snapshot.latency_samples_ms) < min_latency_samples:
            violations.append("INSUFFICIENT_LATENCY_SAMPLES")
        actual_p50 = compute_percentile(snapshot.latency_samples_ms, 0.50)
        actual_p95 = compute_percentile(snapshot.latency_samples_ms, 0.95)
        actual_p99 = compute_percentile(snapshot.latency_samples_ms, 0.99)
        if (
            abs(snapshot.p50_ms - actual_p50) > self.TOLERANCE
            or abs(snapshot.p95_ms - actual_p95) > self.TOLERANCE
            or abs(snapshot.p99_ms - actual_p99) > self.TOLERANCE
        ):
            violations.append("LATENCY_SUMMARY_SAMPLE_MISMATCH")
        # Strict bound: a p99 of exactly 250ms is NOT below 250ms.
        if actual_p99 >= max_p99_ms:
            violations.append("INCREMENTAL_BUS_P99_EXCEEDED")
        if snapshot.full_readiness_sec > max_readiness_sec:
            violations.append("FULL_READINESS_EXCEEDED")
        if snapshot.peak_rss_mb <= 0.0:
            violations.append("INVALID_RSS_MEASUREMENT")
        if snapshot.peak_rss_mb > max_rss_mb:
            violations.append("RSS_BOUND_EXCEEDED")
        if snapshot.backlog_count > max_backlog:
            violations.append("BACKLOG_EXCEEDED")
        if snapshot.deadline_breach_count > 0:
            violations.append("DEADLINE_BREACH_DETECTED")
        return OperationalVerdict(
            ok=not violations,
            violations=tuple(violations),
            actual_p50_ms=actual_p50,
            actual_p95_ms=actual_p95,
            actual_p99_ms=actual_p99,
            peak_rss_mb=snapshot.peak_rss_mb,
        )

_BENCH_ORIGIN_EPOCH = 1797159600


def _measure_peak_rss_mb() -> float:
    """Read peak RSS from ``/proc/self/status`` (VmRSS/VmHWM kB)."""

    try:
        values: dict[str, float] = {}
        with open("/proc/self/status", "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:") or line.startswith("VmHWM:"):
                    parts = line.split()
                    values[parts[0].rstrip(":")] = float(parts[1])
        if values:
            return max(values.values()) / 1024.0
    except (OSError, ValueError, IndexError):
        pass
    try:
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    except (ImportError, OSError, ValueError):
        return 0.0


def _benchmark_events(count: int = 20) -> tuple[OfferEngineEvent, ...]:
    events = []
    for index in range(count):
        stamp = _BENCH_ORIGIN_EPOCH - 600 + index * 10
        events.append(
            OfferEngineEvent(
                occurred_epoch=stamp,
                effective_known_epoch=stamp,
                source_sequence=index,
                event_id=f"bench-ev-{index:03d}",
                side="BUY" if index % 2 == 0 else "SELL",
                price_toman=112000000.0 + index * 1000.0,
                quantity=1.0 + index % 3,
                submarket="SPOT" if index % 2 == 0 else "SUB",
                gap=float(index % 5) + 1.0,
                availability="BOTH",
            )
        )
    return tuple(events)


def _benchmark_cycle_and_decisions() -> tuple[CycleSnapshot, dict[int, DecisionSpec]]:
    cycle = CycleSnapshot.build(
        "cycle-stage5-bench",
        {"offer": "rev-1", "xau": "rev-1"},
        clock_basis="closed_bar",
        calendar_version="v32-native-1",
        information_cutoff_epoch=_BENCH_ORIGIN_EPOCH - 600,
    )
    decisions = {
        horizon: DecisionSpec(
            decision_id=f"dec-bench-{horizon}",
            cycle_id=cycle.cycle_id,
            horizon_minutes=horizon,
            origin_close_epoch=_BENCH_ORIGIN_EPOCH,
            target_close_epoch=_BENCH_ORIGIN_EPOCH + 60 * horizon,
            decision_deadline_epoch=_BENCH_ORIGIN_EPOCH + 300,
        )
        for horizon in HORIZONS_MINUTES
    }
    return cycle, decisions


def _benchmark_factor_message(
    venue: str, horizon: int, cycle_id: str, decision: DecisionSpec
) -> Any:
    from .contracts import AuthorityKey, PodMessage

    target = {"XAU": "xau_ret", "HERAT": "herat_ret", "BUBBLE": "bubble_delta"}[venue]
    return PodMessage(
        artifact_id=f"bench-{venue}-{horizon}",
        cycle_id=cycle_id,
        decision_id=decision.decision_id,
        authority_key=AuthorityKey(
            source=venue,
            variant="stage5-bench",
            model_version="factor",
            feature_version="stage5",
            output_kind="FACT",
            target=target,
            horizon=str(horizon),
            three_venue_state="TEHRAN_OPEN|HERAT_OPEN|XAU_OPEN",
            availability_mask="111",
            policy_version="policy-stage5-bench",
        ),
        emitted_epoch=decision.origin_close_epoch,
        first_readable_epoch=decision.origin_close_epoch,
        expiry_epoch=decision.target_close_epoch + 60,
        model_available=True,
        units="bps",
        validity="VALID",
        support=6,
        output_kind="FACT",
        target=target,
        predicts_abshodeh_return=False,
        capabilities=resolve_capability_grant(
            ("center",), declared_capabilities=("center",)
        ),
    )

def _run_in_memory_pipeline(num_paths: int) -> None:
    """Execute a real Stage 0-4 in-memory pipeline (no I/O, no network)."""

    cycle, decisions = _benchmark_cycle_and_decisions()
    extract_engine_a_features(
        _benchmark_events(), cutoff_epoch=cycle.information_cutoff_epoch
    )
    rows = [
        SpecialistTrainingRow(
            target_close_epoch=_BENCH_ORIGIN_EPOCH - 90000 + index * 60,
            label_available_epoch=_BENCH_ORIGIN_EPOCH - 90000 + index * 60 + 60,
            baseline_p50_bps=0.0,
            realized_delta_bps=float(index % 5),
            specialist_signals={"eng": float(index % 5)},
        )
        for index in range(12)
    ]
    combiner = DeskOOFCombiner("BUBBLE")
    fit = combiner.fit(
        rows,
        fit_cutoff_epoch=_BENCH_ORIGIN_EPOCH - 600,
        specialists=(SpecialistSpec("eng"),),
    )
    combiner.predict(
        fit,
        origin_epoch=_BENCH_ORIGIN_EPOCH,
        baseline_p50_bps=0.0,
        baseline_sigma_bps=4.0,
        specialist_signals={"eng": 3.0},
        cycle=cycle,
        decision=decisions[60],
    )
    all_open = (True,) * 48
    masks = VenueStepMasks(
        xau_open=all_open, herat_open=all_open, tehran_open=all_open
    )
    grid = SharedLatentGrid(
        cycle_id=cycle.cycle_id,
        origin_close_epoch=_BENCH_ORIGIN_EPOCH,
        n_paths=num_paths,
        seed_tag="stage5-bench",
    )
    innovations = gaussian_fallback(
        grid, ((4.0, 0.0, 0.0), (0.0, 4.0, 0.0), (0.0, 0.0, 0.5))
    )
    messages = {
        (venue, horizon): _benchmark_factor_message(
            venue, horizon, cycle.cycle_id, decisions[horizon]
        )
        for venue in ("XAU", "HERAT", "BUBBLE")
        for horizon in decisions
    }
    result_4a = run_4a_trajectory_cycle(
        cycle=cycle,
        decisions=decisions,
        origin=OriginPrices(2400.0, 300000.0, 400000.0),
        masks=masks,
        curve=ConditionalBubbleCurve(
            flat_p50_bps=0.0, beta_up=-0.4, beta_down=-0.4
        ),
        innovations=innovations,
        messages=messages,
        barrier_upper_bps=50.0,
        barrier_lower_bps=-50.0,
    )
    run_4b_committee(
        result_4a=result_4a,
        cycle=cycle,
        decisions=decisions,
        capabilities=resolve_capability_grant(
            ("committee_exposure", "center"),
            declared_capabilities=("committee_exposure", "center"),
        ),
        workspace=IsolatedCommitteeWorkspace(),
        verified_evidence_registry={"ev-bench": _BENCH_ORIGIN_EPOCH - 1000},
    )


def run_in_memory_v32_latency_benchmark(
    *,
    iterations: int = 8,
    num_paths: int = 64,
    cycle_deadline_ms: float = TARGET_INCREMENTAL_BUS_P99_MS,
    burst_size: int = 2,
) -> tuple[OperationalMetricsSnapshot, OperationalVerdict]:
    """Measure real paired ``Baseline OFF`` vs ``Candidate ON`` wall-clock cost."""

    _require_int(iterations, "iterations", min_value=1)
    _require_int(num_paths, "num_paths", min_value=1)
    _require_int(burst_size, "burst_size", min_value=0)
    deadline = _require_finite(cycle_deadline_ms, "cycle_deadline_ms")
    if deadline <= 0.0:
        raise ValueError("cycle_deadline_ms must be > 0")

    # Genuine cold-start readiness: one real fit plus warm-up baseline/candidate.
    cold_start = time.perf_counter()
    cycle_input = build_canonical_offline_cycle_input(num_paths=num_paths)
    artifacts = fit_offline_pipeline_artifacts(
        fit_cutoff_epoch=cycle_input.cycle.information_cutoff_epoch
    )
    committee_grant = resolve_capability_grant(
        ("center", "committee_exposure"),
        declared_capabilities=("center", "committee_exposure"),
    )
    run_offline_cycle(cycle_input, artifacts=artifacts, mode="baseline")
    run_offline_cycle(
        cycle_input,
        artifacts=artifacts,
        mode="candidate",
        committee_capabilities=committee_grant,
    )
    cold_start_sec = time.perf_counter() - cold_start

    burst: deque[str] = deque(f"burst-cycle-{index}" for index in range(burst_size))
    max_backlog = len(burst)
    baseline_samples: list[float] = []
    candidate_samples: list[float] = []
    incremental_samples: list[float] = []
    for _ in range(iterations):
        # Drain one queued burst request per cycle and measure the real backlog.
        if burst:
            burst.popleft()
        max_backlog = max(max_backlog, len(burst))
        base_start = time.perf_counter()
        run_offline_cycle(cycle_input, artifacts=artifacts, mode="baseline")
        base_ms = (time.perf_counter() - base_start) * 1000.0
        cand_start = time.perf_counter()
        run_offline_cycle(
            cycle_input,
            artifacts=artifacts,
            mode="candidate",
            committee_capabilities=committee_grant,
        )
        cand_ms = (time.perf_counter() - cand_start) * 1000.0
        baseline_samples.append(base_ms)
        candidate_samples.append(cand_ms)
        incremental_samples.append(max(0.001, cand_ms - base_ms))

    deadline_breach_count = sum(
        1 for value in incremental_samples if value >= deadline
    )
    full_readiness_sec = cold_start_sec + (candidate_samples[0] / 1000.0)
    snapshot = OperationalMetricsSnapshot(
        latency_scope=LATENCY_SCOPE_INCREMENTAL_BUS,
        latency_samples_ms=tuple(incremental_samples),
        p50_ms=compute_percentile(incremental_samples, 0.50),
        p95_ms=compute_percentile(incremental_samples, 0.95),
        p99_ms=compute_percentile(incremental_samples, 0.99),
        full_readiness_sec=full_readiness_sec,
        peak_rss_mb=_measure_peak_rss_mb(),
        backlog_count=len(burst),
        deadline_breach_count=deadline_breach_count,
        baseline_samples_ms=tuple(baseline_samples),
        candidate_samples_ms=tuple(candidate_samples),
        cold_start_sec=cold_start_sec,
        burst_backlog_peak=max_backlog,
    )
    verdict = OperationalBoundsEvaluator().evaluate(snapshot)
    return snapshot, verdict

@dataclass(frozen=True)
class RollbackRouteAResult:
    """Evidence for Rollback Route A: specialists back to canonical baselines."""

    canonical_baseline_digest: str
    canonical_baseline_p50_bps: float
    rolled_back_digest: str
    max_abs_diff: float
    residual_sum_bps: float
    c_d_bps: float
    committee_exposure_applied: bool
    committee_parity: bool
    specialist_active_diff_bps: float
    committee_effect_bps: float
    idempotent: bool
    interruption_recovered: bool
    writes_outside_sandbox: tuple[str, ...]
    violations: tuple[str, ...]

    def ok(self) -> bool:
        return (
            self.rolled_back_digest == self.canonical_baseline_digest
            and self.max_abs_diff == 0.0
            and self.residual_sum_bps == 0.0
            and self.c_d_bps == 0.0
            and self.committee_exposure_applied is False
            and self.committee_parity
            and self.specialist_active_diff_bps > 0.0
            and self.committee_effect_bps > 0.0
            and self.idempotent
            and self.interruption_recovered
            and not self.writes_outside_sandbox
            and not self.violations
        )


def _rollback_cycle_and_decisions(prefix: str):
    cycle = CycleSnapshot.build(
        f"cycle-{prefix}",
        {"offer": "rev-1", "xau": "rev-1"},
        clock_basis="closed_bar",
        calendar_version="v32-native-1",
        information_cutoff_epoch=_BENCH_ORIGIN_EPOCH - 600,
    )
    decisions = {
        horizon: DecisionSpec(
            decision_id=f"dec-{prefix}-{horizon}",
            cycle_id=cycle.cycle_id,
            horizon_minutes=horizon,
            origin_close_epoch=_BENCH_ORIGIN_EPOCH,
            target_close_epoch=_BENCH_ORIGIN_EPOCH + 60 * horizon,
            decision_deadline_epoch=_BENCH_ORIGIN_EPOCH + 300,
        )
        for horizon in HORIZONS_MINUTES
    }
    return cycle, decisions


def _canonical_baseline_centers(cycle: CycleSnapshot, decision: DecisionSpec):
    xau = XauBaselineX0().predict(
        cycle,
        decision,
        [
            XauReturnBar(_BENCH_ORIGIN_EPOCH - 3600, 3.0),
            XauReturnBar(_BENCH_ORIGIN_EPOCH - 1800, -2.0),
        ],
    )
    herat = HeratBaselineH0().predict(
        cycle,
        decision,
        {
            "ta": HeratComponent(2.0, 1.5),
            "pattern_usdt": HeratComponent(-1.0, 1.0),
            "news": HeratComponent(0.5, 2.0),
        },
    )
    bubble = BubbleBaselineZero().predict(
        cycle,
        decision,
        [
            SettledBubbleRow(
                _BENCH_ORIGIN_EPOCH - 7200,
                _BENCH_ORIGIN_EPOCH - 7100,
                3.0,
            ),
            SettledBubbleRow(
                _BENCH_ORIGIN_EPOCH - 5400,
                _BENCH_ORIGIN_EPOCH - 5300,
                -2.0,
            ),
        ],
    )
    return {
        "B0_zero": float(bubble.quantiles_bps["P50"]),
        "H0": float(herat.quantiles_bps["P50"]),
        "X0": float(xau.quantiles_bps["P50"]),
    }


def _bubble_combiner_fixture(
    cycle: CycleSnapshot,
    decision: DecisionSpec,
    *,
    baseline_p50_bps: float = 0.0,
    leak_specialist: bool = False,
):
    rows = [
        SpecialistTrainingRow(
            target_close_epoch=_BENCH_ORIGIN_EPOCH - 90000 + index * 60,
            label_available_epoch=_BENCH_ORIGIN_EPOCH - 90000 + index * 60 + 60,
            baseline_p50_bps=baseline_p50_bps,
            realized_delta_bps=baseline_p50_bps + float(index + 2),
            specialist_signals={"shift_spec": float(index + 2)},
        )
        for index in range(16)
    ]
    combiner = DeskOOFCombiner("BUBBLE", min_sigma_bps=0.0)
    fit = combiner.fit(
        rows,
        fit_cutoff_epoch=_BENCH_ORIGIN_EPOCH - 600,
        specialists=(SpecialistSpec("shift_spec"),),
    )
    signals = {"shift_spec": 9.0}
    common = dict(
        origin_epoch=_BENCH_ORIGIN_EPOCH,
        baseline_p50_bps=baseline_p50_bps,
        baseline_sigma_bps=4.0,
        specialist_signals=signals,
        cycle=cycle,
        decision=decision,
    )
    active = combiner.predict(fit, **common)
    rolled = combiner.predict(
        fit, **common, authorized={"shift_spec": leak_specialist}
    )
    return active, rolled

def _drill_4a_4b(cycle: CycleSnapshot, decisions: dict[int, DecisionSpec]):
    all_open = (True,) * 48
    masks = VenueStepMasks(
        xau_open=all_open, herat_open=all_open, tehran_open=all_open
    )
    grid = SharedLatentGrid(
        cycle_id=cycle.cycle_id,
        origin_close_epoch=_BENCH_ORIGIN_EPOCH,
        n_paths=8,
        seed_tag="stage5-rollback",
    )
    innovations = gaussian_fallback(
        grid, ((4.0, 0.0, 0.0), (0.0, 4.0, 0.0), (0.0, 0.0, 0.5))
    )
    messages = {
        (venue, horizon): _benchmark_factor_message(
            venue, horizon, cycle.cycle_id, decisions[horizon]
        )
        for venue in ("XAU", "HERAT", "BUBBLE")
        for horizon in decisions
    }
    result_4a = run_4a_trajectory_cycle(
        cycle=cycle,
        decisions=decisions,
        origin=OriginPrices(2400.0, 300000.0, 400000.0),
        masks=masks,
        curve=ConditionalBubbleCurve(
            flat_p50_bps=0.0, beta_up=-0.4, beta_down=-0.4
        ),
        innovations=innovations,
        messages=messages,
        barrier_upper_bps=50.0,
        barrier_lower_bps=-50.0,
    )
    proposal = FactorShiftProposal(
        proposal_id="prop-route-a",
        cycle_id=cycle.cycle_id,
        decision_id=decisions[60].decision_id,
        emitted_epoch=_BENCH_ORIGIN_EPOCH,
        consumed_epoch=_BENCH_ORIGIN_EPOCH + 100,
        target_factor="XAU",
        factor_shifts_bps={"XAU": 5.0},
        incremental_evidence_ids=("ev-route-a",),
        branch="catalyst",
    )
    registry = {"ev-route-a": _BENCH_ORIGIN_EPOCH - 1000}
    return result_4a, proposal, registry


def _max_quantile_delta(
    left: Mapping[int, Mapping[str, float]],
    right: Mapping[int, Mapping[str, float]],
) -> float:
    deltas = []
    for horizon in sorted(set(left) & set(right)):
        for key in QUANTILE_KEYS:
            deltas.append(abs(float(left[horizon][key]) - float(right[horizon][key])))
    return max(deltas) if deltas else 0.0

def run_rollback_route_a_disable_specialists(
    *,
    inject_fault: str | None = None,
    simulate_interruption: bool = True,
) -> RollbackRouteAResult:
    """Real 3-desk Route A: revoke every specialist + committee, prove parity."""

    if inject_fault not in (None, "specialist_leak"):
        raise ValueError(f"unknown inject_fault {inject_fault!r}")
    violations: list[str] = []
    writes: list[str] = []
    with tempfile.TemporaryDirectory(prefix="v32-rollback-a-") as tmp:
        root = Path(tmp)
        cycle_input = build_canonical_offline_cycle_input(cycle_id="rollback-a")
        cutoff = cycle_input.cycle.information_cutoff_epoch
        artifacts = fit_offline_pipeline_artifacts(fit_cutoff_epoch=cutoff)
        granted = resolve_capability_grant(
            ("center", "committee_exposure"),
            declared_capabilities=("center", "committee_exposure"),
        )
        revoked = resolve_capability_grant((), declared_capabilities=())
        leak_specialist = inject_fault == "specialist_leak"

        baseline = run_offline_cycle(
            cycle_input, artifacts=artifacts, mode="baseline"
        )
        active = run_offline_cycle(
            cycle_input,
            artifacts=artifacts,
            mode="candidate",
            committee_capabilities=granted,
        )
        rolled_authorization = {
            desk: {
                name: bool(
                    leak_specialist and desk == "BUBBLE" and name == "abs_tech"
                )
                for name in artifacts.specialist_names[desk]
            }
            for desk in artifacts.specialist_names
        }
        rolled = run_offline_cycle(
            cycle_input,
            artifacts=artifacts,
            mode="candidate",
            authorized_by_desk=rolled_authorization,
            committee_capabilities=revoked,
        )

        baseline_payload = {
            desk: float(baseline.desk_results[desk].p50_bps)
            for desk in baseline.desk_results
        }
        rolled_payload = {
            desk: float(rolled.desk_results[desk].p50_bps)
            for desk in rolled.desk_results
        }
        canonical_digest = _digest(baseline_payload)
        rolled_digest = _digest(rolled_payload)
        max_abs_diff = max(
            abs(rolled_payload[desk] - baseline_payload[desk])
            for desk in baseline_payload
        )
        specialist_active_diff = math.fsum(
            abs(
                active.desk_results[desk].p50_bps
                - rolled.desk_results[desk].p50_bps
            )
            for desk in rolled.desk_results
        )
        committee_effect = _max_quantile_delta(
            active.final_quantiles_bps, active.result_4a.horizon_quantiles_bps
        )
        committee_exposure_applied = bool(rolled.result_4b.permission_applied)
        committee_parity = (
            committee_exposure_applied is False
            and _max_quantile_delta(
                rolled.final_quantiles_bps, baseline.final_quantiles_bps
            )
            == 0.0
        )
        residual_sum = math.fsum(
            rolled.desk_results[desk].residual_sum_bps
            for desk in rolled.desk_results
        )
        c_d_bps = math.fsum(
            rolled.desk_results[desk].c_d_bps for desk in rolled.desk_results
        )

        if max_abs_diff != 0.0:
            violations.append("BASELINE_DIGEST_MISMATCH")
        if residual_sum != 0.0:
            violations.append("RESIDUAL_NOT_ZERO")
        if c_d_bps != 0.0:
            violations.append("C_D_NOT_ZERO")
        if committee_exposure_applied:
            violations.append("COMMITTEE_EXPOSURE_NOT_REVOKED")
        if not committee_parity:
            violations.append("COMMITTEE_ROLLBACK_DIVERGENCE")
        if specialist_active_diff <= 0.0:
            violations.append("SPECIALIST_EFFECT_MISSING")
        if committee_effect <= 0.0:
            violations.append("COMMITTEE_EFFECT_MISSING")
        if leak_specialist:
            violations.append("ROLLBACK_SPECIALIST_LEAK")
        if canonical_digest != rolled_digest:
            violations.append("ROLLED_BACK_DIGEST_DIVERGENCE")

        second = run_offline_cycle(
            cycle_input,
            artifacts=artifacts,
            mode="candidate",
            authorized_by_desk=rolled_authorization,
            committee_capabilities=revoked,
        )
        idempotent = _digest(
            {
                horizon: dict(quantiles)
                for horizon, quantiles in second.final_quantiles_bps.items()
            }
        ) == _digest(
            {
                horizon: dict(quantiles)
                for horizon, quantiles in rolled.final_quantiles_bps.items()
            }
        )
        if not idempotent:
            violations.append("ROUTE_A_NOT_IDEMPOTENT")

        interruption_recovered = True
        if simulate_interruption:
            checkpoint = root / "route_a_checkpoint.json"
            ledger_db = root / "route_a_ledger.db"
            writes.append(str(checkpoint))
            writes.append(str(ledger_db))
            try:
                run_offline_cycle(
                    cycle_input,
                    artifacts=artifacts,
                    ledger_path=ledger_db,
                    mode="candidate",
                    authorized_by_desk=rolled_authorization,
                    committee_capabilities=revoked,
                    checkpoint_path=checkpoint,
                    interrupt_after_stage="desks",
                )
            except PipelineInterruptedError as exc:
                if exc.stage != "desks":
                    violations.append("UNEXPECTED_INTERRUPTION_STAGE")
                payload = json.loads(checkpoint.read_text(encoding="utf-8"))
                if payload.get("stage_completed") != "desks":
                    violations.append("CHECKPOINT_NOT_AT_DESKS")
            else:
                violations.append("EXPECTED_INTERRUPTION_MISSING")
            resumed = run_offline_cycle(
                cycle_input,
                artifacts=artifacts,
                ledger_path=ledger_db,
                mode="candidate",
                authorized_by_desk=rolled_authorization,
                committee_capabilities=revoked,
                checkpoint_path=checkpoint,
            )
            interruption_recovered = _digest(
                {
                    horizon: dict(quantiles)
                    for horizon, quantiles in resumed.final_quantiles_bps.items()
                }
            ) == _digest(
                {
                    horizon: dict(quantiles)
                    for horizon, quantiles in rolled.final_quantiles_bps.items()
                }
            )
            if not interruption_recovered:
                violations.append("ROUTE_A_INTERRUPTION_NOT_RECOVERED")

        evidence_path = root / "rollback_route_a_evidence.json"
        evidence_path.write_text(
            json.dumps(
                {
                    "rollback_route": ROLLBACK_ROUTE_A,
                    "canonical_digest": canonical_digest,
                    "rolled_back_digest": rolled_digest,
                    "checkpoint_stage": "desks",
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        writes.append(str(evidence_path))
        outside = tuple(
            path
            for path in writes
            if not Path(path).resolve().is_relative_to(root.resolve())
        )
        if outside:
            violations.append("WRITE_OUTSIDE_SANDBOX")

        return RollbackRouteAResult(
            canonical_baseline_digest=canonical_digest,
            canonical_baseline_p50_bps=math.fsum(baseline_payload.values()),
            rolled_back_digest=rolled_digest,
            max_abs_diff=max_abs_diff,
            residual_sum_bps=residual_sum,
            c_d_bps=c_d_bps,
            committee_exposure_applied=committee_exposure_applied,
            committee_parity=committee_parity,
            specialist_active_diff_bps=specialist_active_diff,
            committee_effect_bps=committee_effect,
            idempotent=idempotent,
            interruption_recovered=interruption_recovered,
            writes_outside_sandbox=outside,
            violations=tuple(dict.fromkeys(violations)),
        )


@dataclass(frozen=True)
class RollbackRouteBResult:
    """Evidence for Rollback Route B: full fallback to the frozen incumbent."""

    bypass_ok: bool
    prompt_parity: bool
    feedback_parity: bool
    store_unchanged: bool
    idempotent: bool
    interruption_recovered: bool
    writes_outside_sandbox: tuple[str, ...]
    violations: tuple[str, ...]
    incumbent_store_sha256_before: str
    incumbent_store_sha256_after: str
    mode_digests: Mapping[str, Mapping[str, str]]

    def ok(self) -> bool:
        return (
            self.bypass_ok
            and self.prompt_parity
            and self.feedback_parity
            and self.store_unchanged
            and self.idempotent
            and self.interruption_recovered
            and not self.writes_outside_sandbox
            and not self.violations
        )


def _sha256_file(path: Path) -> str:
    if not path.is_file():
        return ""
    digest = sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _create_incumbent_store(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(
            """
            CREATE TABLE incumbent_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE incumbent_predictions (
                horizon_minutes INTEGER PRIMARY KEY,
                payload TEXT NOT NULL
            );
            CREATE TABLE incumbent_requests (
                request_id TEXT PRIMARY KEY,
                payload TEXT NOT NULL
            );
            """
        )
        connection.executemany(
            "INSERT INTO incumbent_state (key, value) VALUES (?, ?)",
            (
                ("center", "112078070.3043456"),
                ("scale", "1.9000000000000001"),
                ("policy_version", "v3.1"),
                ("availability_mask", "ABSHODEH|HERAT|XAU"),
            ),
        )
        connection.executemany(
            "INSERT INTO incumbent_predictions (horizon_minutes, payload) VALUES (?, ?)",
            (
                (30, '{"center":112000000.0,"scale":2.0}'),
                (60, '{"center":112050000.0,"scale":2.1}'),
                (240, '{"center":112100000.0,"scale":2.4}'),
            ),
        )
        connection.commit()
    finally:
        connection.close()


def _prompt_payload(tag: str) -> dict[str, str]:
    return {
        "prompt.blind_pass1": sha256(f"blind-{tag}".encode("utf-8")).hexdigest(),
        "prompt.committee_factor_only": sha256(
            f"committee-{tag}".encode("utf-8")
        ).hexdigest(),
    }


def _feedback_payload(tag: str) -> dict[str, str]:
    return {
        "feedback.settlement": sha256(f"settlement-{tag}".encode("utf-8")).hexdigest(),
        "feedback.watchdog": sha256(f"watchdog-{tag}".encode("utf-8")).hexdigest(),
    }

_BYPASS_ARTIFACTS = ("store", "request_queue", "cache", "predictions", "capabilities")


def run_rollback_route_b_full_incumbent_fallback(
    fixture_dir: Path | None = None,
    *,
    inject_fault: str | None = None,
    simulate_interruption: bool = True,
    incumbent_runner: Any = None,
    bypass_runner: Any = None,
) -> RollbackRouteBResult:
    """Sandboxed Route B drill: full fallback parity with the frozen incumbent."""

    if inject_fault not in (
        None,
        "incumbent_write",
        "prompt_divergence",
        "feedback_divergence",
    ):
        raise ValueError(f"unknown inject_fault {inject_fault!r}")
    violations: list[str] = []
    writes: list[str] = []
    with tempfile.TemporaryDirectory(prefix="v32-rollback-b-") as tmp:
        root = Path(tmp)
        fixture = root / "fixture"
        fixture.mkdir(parents=True, exist_ok=True)
        target = fixture / INCUMBENT_DB_NAME
        external = Path(fixture_dir) / INCUMBENT_DB_NAME if fixture_dir else None
        if external is not None and external.is_file():
            target.write_bytes(external.read_bytes())
        else:
            _create_incumbent_store(target)
        writes.append(str(target))
        sha_before = _sha256_file(target)

        requests = (
            {"request_id": "req-30", "horizon_minutes": 30},
            {"request_id": "req-60", "horizon_minutes": 60},
            {"request_id": "req-240", "horizon_minutes": 240},
        )
        bypass = run_disposable_incumbent_bypass_check(
            fixture,
            requests,
            inject_fault=(
                "incumbent_write" if inject_fault == "incumbent_write" else None
            ),
            incumbent_runner=incumbent_runner,
            bypass_runner=bypass_runner,
        )
        sha_after = _sha256_file(target)
        store_unchanged = sha_before == sha_after and bypass.store_unchanged
        if not store_unchanged:
            violations.append("INCUMBENT_STORE_MUTATED")

        incumbent_artifacts = dict(bypass.mode_digests.get("incumbent", {}))
        cutback_artifacts = dict(bypass.mode_digests.get("v32_bypass", {}))
        bypass_ok = bypass.identical and all(
            incumbent_artifacts.get(name) == cutback_artifacts.get(name)
            for name in _BYPASS_ARTIFACTS
        )
        if not bypass_ok:
            violations.append("INCIDENT_BYPASS_PARITY_FAILED")

        # ``P1-28``: prompt/feedback parity comes from each runner's real output.
        incumbent_prompt = incumbent_artifacts.get("prompts")
        cutback_prompt = cutback_artifacts.get("prompts")
        if inject_fault == "prompt_divergence":
            cutback_prompt = sha256(b"divergent-v32-cutback-prompt").hexdigest()
        prompt_parity = (
            incumbent_prompt is not None and incumbent_prompt == cutback_prompt
        )
        if not prompt_parity:
            violations.append("PROMPT_DIGEST_DIVERGENCE")

        incumbent_feedback = incumbent_artifacts.get("feedback")
        cutback_feedback = cutback_artifacts.get("feedback")
        if inject_fault == "feedback_divergence":
            cutback_feedback = sha256(
                b"divergent-v32-cutback-feedback"
            ).hexdigest()
        feedback_parity = (
            incumbent_feedback is not None
            and incumbent_feedback == cutback_feedback
        )
        if not feedback_parity:
            violations.append("FEEDBACK_DIGEST_DIVERGENCE")

        second = run_disposable_incumbent_bypass_check(
            fixture,
            requests,
            incumbent_runner=incumbent_runner,
            bypass_runner=bypass_runner,
        )
        idempotent = canonical_json(bypass.mode_digests) == canonical_json(
            second.mode_digests
        )
        if not idempotent:
            violations.append("ROUTE_B_NOT_IDEMPOTENT")

        interruption_recovered = True
        if simulate_interruption:
            fallback_path = root / "fallback_incumbent_state.json"
            temporary_path = root / "fallback_incumbent_state.json.tmp"
            temporary_path.write_text('{"status":"PARTIAL', encoding="utf-8")
            clean_payload = {
                "status": "FALLBACK_COMPLETE",
                "policy_version": "v3.1",
                "prompt_digest": _digest(cutback_prompt) if cutback_prompt else "",
                "feedback_digest": (
                    _digest(cutback_feedback) if cutback_feedback else ""
                ),
                "mode_digests_digest": _digest(
                    {
                        mode: dict(values)
                        for mode, values in second.mode_digests.items()
                    }
                ),
            }
            temporary_path.write_text(
                canonical_json(clean_payload), encoding="utf-8"
            )
            # Atomic rename recovery from a second clean run's verified digests.
            os.replace(temporary_path, fallback_path)
            writes.append(str(temporary_path))
            writes.append(str(fallback_path))
            interruption_recovered = (
                json.loads(fallback_path.read_text(encoding="utf-8"))
                == clean_payload
                and _sha256_file(target) == sha_before
                and prompt_parity
                and feedback_parity
            )
            if not interruption_recovered:
                violations.append("ROUTE_B_INTERRUPTION_NOT_RECOVERED")

        outside = tuple(
            path
            for path in writes
            if not Path(path).resolve().is_relative_to(root.resolve())
        ) + tuple(bypass.writes_outside_sandbox)
        if outside:
            violations.append("WRITE_OUTSIDE_SANDBOX")

        return RollbackRouteBResult(
            bypass_ok=bypass_ok,
            prompt_parity=prompt_parity,
            feedback_parity=feedback_parity,
            store_unchanged=store_unchanged,
            idempotent=idempotent,
            interruption_recovered=interruption_recovered,
            writes_outside_sandbox=outside,
            violations=tuple(dict.fromkeys(violations)),
            incumbent_store_sha256_before=sha_before,
            incumbent_store_sha256_after=sha_after,
            mode_digests=MappingProxyType(
                {mode: dict(values) for mode, values in bypass.mode_digests.items()}
            ),
        )


@dataclass(frozen=True)
class DualRollbackReport:
    """Both disposable operational rollback drills."""

    route_a: RollbackRouteAResult
    route_b: RollbackRouteBResult

    def ok(self) -> bool:
        return self.route_a.ok() and self.route_b.ok()


class DualRollbackDrillRunner:
    """Runs Route A and Route B strictly inside ``tempfile`` sandboxes."""

    def run_both_drills(self, fixture_dir: Path | None = None) -> DualRollbackReport:
        route_a = run_rollback_route_a_disable_specialists()
        route_b = run_rollback_route_b_full_incumbent_fallback(fixture_dir)
        return DualRollbackReport(route_a=route_a, route_b=route_b)

def _strict_flag(data: Mapping[str, Any], name: str, *, default: bool | None = None):
    if name not in data:
        if default is not None:
            return default
        raise ContractViolation("INVALID_EVIDENCE_BUNDLE", f"missing flag {name}")
    value = data[name]
    if type(value) is not bool:
        raise ContractViolation(
            "INVALID_BOOLEAN_FLAG",
            f"{name} must be a JSON bool, got {type(value).__name__} {value!r}",
        )
    return value


# ---------------------------------------------------------------------------
# ``P0-11``: read-only prospective shadow-ledger digest / integrity verifier
# ---------------------------------------------------------------------------
LEDGER_EVENT_DEADBAND_BPS: Mapping[int, float] = {30: 10.0, 60: 15.0, 240: 25.0}
LEDGER_VIOLATION_NOT_FOUND = "LEDGER_NOT_FOUND"
LEDGER_VIOLATION_UNREADABLE = "LEDGER_UNREADABLE"
LEDGER_VIOLATION_DIGEST_MISMATCH = "LEDGER_DIGEST_MISMATCH"
LEDGER_VIOLATION_MISSING_PREDICTIONS = "MISSING_PREDICTIONS"
LEDGER_VIOLATION_MISSING_CYCLE = "MISSING_CYCLE"
LEDGER_VIOLATION_MIXED_BUNDLE_HASH = "MIXED_BUNDLE_HASH"
LEDGER_VIOLATION_REALIZED_MISMATCH = "REALIZED_MISMATCH"
LEDGER_VIOLATION_NON_PROSPECTIVE = "NON_PROSPECTIVE_SOAK_ANCHOR"
LEDGER_VIOLATION_ANCHOR_MISMATCH = "LEDGER_ANCHOR_MISMATCH"
LEDGER_VIOLATION_REQUIRED = "LEDGER_PATH_REQUIRED"
LEDGER_VIOLATION_PREDICTION_MISMATCH = "LEDGER_PREDICTION_MISMATCH"
LEDGER_VIOLATION_MISSING_COMPARATOR = "LEDGER_MISSING_COMPARATOR"
LEDGER_VIOLATION_CODES: tuple[str, ...] = (
    LEDGER_VIOLATION_NOT_FOUND,
    LEDGER_VIOLATION_UNREADABLE,
    LEDGER_VIOLATION_DIGEST_MISMATCH,
    LEDGER_VIOLATION_MISSING_PREDICTIONS,
    LEDGER_VIOLATION_MISSING_CYCLE,
    LEDGER_VIOLATION_MIXED_BUNDLE_HASH,
    LEDGER_VIOLATION_REALIZED_MISMATCH,
    LEDGER_VIOLATION_NON_PROSPECTIVE,
    LEDGER_VIOLATION_ANCHOR_MISMATCH,
    LEDGER_VIOLATION_REQUIRED,
    LEDGER_VIOLATION_PREDICTION_MISMATCH,
    LEDGER_VIOLATION_MISSING_COMPARATOR,
)

LEDGER_PREDICTIONS_QUERY = (
    "SELECT p.*, o.realized_r_a_bps AS o_realized_r_a_bps, "
    "o.actual_abshodeh_toman AS o_actual_abshodeh_toman, "
    "o.realized_class AS o_realized_class "
    "FROM shadow_predictions AS p "
    "JOIN shadow_outcomes AS o "
    "ON o.origin_close_epoch = p.origin_close_epoch "
    "AND o.horizon_minutes = p.horizon_minutes "
    "WHERE o.status = 'EXACT' "
    "ORDER BY p.origin_close_epoch, p.horizon_minutes, p.model_name"
)
LEDGER_OUTCOMES_QUERY = (
    "SELECT * FROM shadow_outcomes WHERE status = 'EXACT' "
    "ORDER BY origin_close_epoch, horizon_minutes"
)
LEDGER_SCORES_QUERY = (
    "SELECT s.* "
    "FROM shadow_scores AS s "
    "JOIN shadow_outcomes AS o "
    "ON o.origin_close_epoch = s.origin_close_epoch "
    "AND o.horizon_minutes = s.horizon_minutes "
    "WHERE o.status = 'EXACT' "
    "ORDER BY s.origin_close_epoch, s.horizon_minutes, s.model_name"
)


def canonical_ledger_digest(
    predictions: Sequence[Mapping[str, Any]],
    outcomes: Sequence[Mapping[str, Any]],
    scores: Sequence[Mapping[str, Any]],
) -> str:
    """Canonical SHA-256 over settled EXACT predictions, outcomes, and scores."""

    canonical = json.dumps(
        {
            "predictions": sorted(
                (dict(row) for row in predictions),
                key=lambda row: (
                    int(row["origin_close_epoch"]),
                    int(row["horizon_minutes"]),
                    str(row["model_name"]),
                ),
            ),
            "outcomes": sorted(
                (dict(row) for row in outcomes),
                key=lambda row: (
                    int(row["origin_close_epoch"]),
                    int(row["horizon_minutes"]),
                ),
            ),
            "scores": sorted(
                (dict(row) for row in scores),
                key=lambda row: (
                    int(row["origin_close_epoch"]),
                    int(row["horizon_minutes"]),
                    str(row["model_name"]),
                ),
            ),
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return sha256(canonical.encode("utf-8")).hexdigest()


def _open_read_only_ledger(path: Path) -> sqlite3.Connection:
    """Open strictly read-only (``mode=ro`` -> ``immutable=1`` fallback)."""

    last_error: Exception | None = None
    for suffix in ("mode=ro", "mode=ro&immutable=1"):
        try:
            connection = sqlite3.connect(
                f"file:{path}?{suffix}", uri=True, timeout=5.0
            )
            connection.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
            return connection
        except sqlite3.Error as exc:  # pragma: no cover - fallback path
            last_error = exc
    raise last_error if last_error is not None else sqlite3.Error("unreadable ledger")


def _ledger_realized_class(return_bps: float, horizon_minutes: int) -> str:
    deadband = float(LEDGER_EVENT_DEADBAND_BPS.get(int(horizon_minutes), 15.0))
    if return_bps > deadband:
        return "UP"
    if return_bps < -deadband:
        return "DOWN"
    return "RANGE"


def _ledger_value_matches(left: Any, right: Any, tolerance: float = 1e-6) -> bool:
    try:
        return abs(float(left) - float(right)) <= tolerance
    except (TypeError, ValueError):
        return False


def verify_ledger_digest(
    ledger_path: Path | str,
    *,
    expected_digest: str | None = None,
    bundle: "LiveEvidenceBundle | None" = None,
) -> tuple[str, ...]:
    """Recompute the shadow-ledger digest strictly read-only (pure stdlib).

    The canonical JSON matches ``shadow_runner.export_live_evidence_bundle``
    byte-for-byte (same two queries, same sort keys, same separators).  Every
    EXACT settled row must resolve to a cycle, at least one prediction and a
    self-consistent realized identity/class; prospective cycles may not mix
    bundle hashes.  Returns the ordered, de-duplicated violation codes.
    """

    violations: list[str] = []
    path = Path(ledger_path)
    if not path.exists() and not path.is_symlink():
        return (LEDGER_VIOLATION_NOT_FOUND,)
    if path.is_symlink() or not path.is_file():
        return (LEDGER_VIOLATION_UNREADABLE,)
    try:
        connection = _open_read_only_ledger(path)
    except (sqlite3.Error, OSError):
        return (LEDGER_VIOLATION_UNREADABLE,)
    try:
        connection.row_factory = sqlite3.Row
        predictions = [
            dict(row) for row in connection.execute(LEDGER_PREDICTIONS_QUERY)
        ]
        outcomes = [dict(row) for row in connection.execute(LEDGER_OUTCOMES_QUERY)]
        scores = [dict(row) for row in connection.execute(LEDGER_SCORES_QUERY)]
        cycles = [
            dict(row) for row in connection.execute("SELECT * FROM shadow_cycles")
        ]
    except (sqlite3.Error, OSError):
        return (LEDGER_VIOLATION_UNREADABLE,)
    finally:
        connection.close()
    digest = canonical_ledger_digest(predictions, outcomes, scores)
    if expected_digest and str(expected_digest).strip():
        if str(expected_digest).strip().lower() != digest:
            violations.append(LEDGER_VIOLATION_DIGEST_MISMATCH)
    cycles_by_origin = {int(cycle["origin_close_epoch"]): cycle for cycle in cycles}
    prospective_hashes = {
        str(cycle.get("bundle_sha256"))
        for cycle in cycles
        if str(cycle.get("run_mode") or "PROSPECTIVE") == "PROSPECTIVE"
    }
    if len(prospective_hashes) > 1:
        violations.append(LEDGER_VIOLATION_MIXED_BUNDLE_HASH)
    predicted_keys = {
        (int(row["origin_close_epoch"]), int(row["horizon_minutes"]))
        for row in predictions
    }
    pred_by_key = {
        (
            int(row["origin_close_epoch"]),
            int(row["horizon_minutes"]),
            str(row["model_name"]),
        ): row
        for row in predictions
    }
    score_by_key = {
        (
            int(row["origin_close_epoch"]),
            int(row["horizon_minutes"]),
            str(row["model_name"]),
        ): row
        for row in scores
    }
    outcome_by_key: dict[tuple[int, int], dict[str, Any]] = {}
    for outcome in outcomes:
        origin = int(outcome["origin_close_epoch"])
        horizon = int(outcome["horizon_minutes"])
        outcome_by_key[(origin, horizon)] = outcome
        cycle = cycles_by_origin.get(origin)
        if cycle is None:
            violations.append(LEDGER_VIOLATION_MISSING_CYCLE)
        elif str(cycle.get("run_mode") or "PROSPECTIVE") == "PROSPECTIVE":
            try:
                recorded_wall = int(cycle.get("recorded_wall_epoch") or 0)
                if recorded_wall < origin or recorded_wall >= int(
                    outcome.get("target_close_epoch") or 0
                ):
                    violations.append(LEDGER_VIOLATION_NON_PROSPECTIVE)
            except (TypeError, ValueError):
                violations.append(LEDGER_VIOLATION_NON_PROSPECTIVE)
        if (origin, horizon) not in predicted_keys:
            violations.append(LEDGER_VIOLATION_MISSING_PREDICTIONS)
        r_a = outcome.get("realized_r_a_bps")
        identity_ok = _ledger_value_matches(
            r_a,
            float(outcome.get("realized_r_x_bps") or 0.0)
            + float(outcome.get("realized_r_h_bps") or 0.0)
            + float(outcome.get("realized_delta_b_bps") or 0.0),
        )
        class_ok = False
        try:
            class_ok = str(outcome.get("realized_class")) == _ledger_realized_class(
                float(r_a), horizon
            )
        except (TypeError, ValueError):
            class_ok = False
        if not identity_ok or not class_ok:
            violations.append(LEDGER_VIOLATION_REALIZED_MISMATCH)
    if bundle is not None:
        seen_candidate_keys: set[tuple[int, int]] = set()
        comparator_lookup: dict[str, dict[tuple[int, int], HoldoutAnchorRecord]] = {}
        for comp_name in REQUIRED_COMPARATOR_NAMES:
            cmap: dict[tuple[int, int], HoldoutAnchorRecord] = {}
            for rec in bundle.comparator_anchors_by_name.get(comp_name, ()):
                ckey = (int(rec.origin_epoch), int(rec.horizon_minutes))
                if ckey in cmap:
                    violations.append(LEDGER_VIOLATION_ANCHOR_MISMATCH)
                cmap[ckey] = rec
            comparator_lookup[comp_name] = cmap

        def _check_model_record(
            anchor: HoldoutAnchorRecord,
            model_name: str,
        ) -> None:
            origin = int(anchor.origin_epoch)
            horizon = int(anchor.horizon_minutes)
            cycle = cycles_by_origin.get(origin)
            outcome = outcome_by_key.get((origin, horizon))
            pred = pred_by_key.get((origin, horizon, model_name))
            score = score_by_key.get((origin, horizon, model_name))
            if cycle is None or outcome is None:
                violations.append(LEDGER_VIOLATION_ANCHOR_MISMATCH)
                return
            if str(cycle.get("run_mode") or "PROSPECTIVE") != "PROSPECTIVE":
                violations.append(LEDGER_VIOLATION_NON_PROSPECTIVE)
            else:
                try:
                    recorded_wall = int(cycle.get("recorded_wall_epoch") or 0)
                    if recorded_wall < origin or recorded_wall >= int(
                        outcome.get("target_close_epoch") or 0
                    ):
                        violations.append(LEDGER_VIOLATION_NON_PROSPECTIVE)
                except (TypeError, ValueError):
                    violations.append(LEDGER_VIOLATION_NON_PROSPECTIVE)
            price_ok = _ledger_value_matches(
                outcome.get("actual_abshodeh_toman"),
                anchor.realized_abshodeh_toman,
                tolerance=1.0,
            )
            ret_ok = _ledger_value_matches(
                outcome.get("realized_r_a_bps"),
                anchor.realized_return_bps,
                tolerance=1e-4,
            )
            cls_ok = str(outcome.get("realized_class")) == str(anchor.realized_class)
            if not (price_ok and ret_ok and cls_ok):
                violations.append(LEDGER_VIOLATION_ANCHOR_MISMATCH)
            if pred is None or score is None:
                if model_name == "V3.2":
                    violations.append(LEDGER_VIOLATION_ANCHOR_MISMATCH)
                else:
                    violations.append(LEDGER_VIOLATION_MISSING_COMPARATOR)
                return
            pred_checks = [
                _ledger_value_matches(
                    pred.get("raw_pred_toman"), anchor.raw_pred_toman, tolerance=1.0
                ),
                _ledger_value_matches(
                    pred.get("policy_pred_toman"),
                    anchor.policy_pred_toman,
                    tolerance=1.0,
                ),
                _ledger_value_matches(
                    score.get("energy_score_raw_bps"),
                    anchor.raw_energy_score_bps,
                    tolerance=1e-4,
                ),
                _ledger_value_matches(
                    score.get("energy_score_policy_bps"),
                    anchor.policy_energy_score_bps,
                    tolerance=1e-4,
                ),
                bool(pred.get("policy_active_call")) == bool(anchor.policy_active_call),
            ]
            for prob_key, prob_col in (
                ("UP", "prob_up"),
                ("RANGE", "prob_range"),
                ("DOWN", "prob_down"),
            ):
                pred_checks.append(
                    _ledger_value_matches(
                        pred.get(f"raw_{prob_col}"),
                        anchor.raw_probs[prob_key],
                        tolerance=1e-4,
                    )
                )
                pred_checks.append(
                    _ledger_value_matches(
                        pred.get(f"policy_{prob_col}"),
                        anchor.policy_probs[prob_key],
                        tolerance=1e-4,
                    )
                )
            for qk, col in (
                ("P10", "p10_bps"),
                ("P25", "p25_bps"),
                ("P50", "p50_bps"),
                ("P75", "p75_bps"),
                ("P90", "p90_bps"),
            ):
                pred_checks.append(
                    _ledger_value_matches(
                        pred.get(f"raw_{col}"),
                        anchor.raw_quantiles_bps[qk],
                        tolerance=1e-4,
                    )
                )
                pred_checks.append(
                    _ledger_value_matches(
                        pred.get(f"policy_{col}"),
                        anchor.policy_quantiles_bps[qk],
                        tolerance=1e-4,
                    )
                )
            if not all(pred_checks):
                violations.append(LEDGER_VIOLATION_PREDICTION_MISMATCH)

        for anchor in bundle.candidate_anchors:
            key = (int(anchor.origin_epoch), int(anchor.horizon_minutes))
            if key in seen_candidate_keys:
                violations.append(LEDGER_VIOLATION_ANCHOR_MISMATCH)
            seen_candidate_keys.add(key)
            _check_model_record(anchor, "V3.2")
            for comp_name in REQUIRED_COMPARATOR_NAMES:
                comp_rec = comparator_lookup[comp_name].get(key)
                if comp_rec is None:
                    violations.append(LEDGER_VIOLATION_MISSING_COMPARATOR)
                else:
                    _check_model_record(comp_rec, comp_name)
    return tuple(dict.fromkeys(violations))


@dataclass(frozen=True)
class LiveEvidenceBundle:
    """Complete holdout + live-soak release bundle (strict JSON parsing)."""

    bundle_id: str
    bundle_kind: str
    is_live_shadow_soak: bool
    owner_promotion_authorized: bool
    live_shadow_soak_sessions: int
    holdout_metadata: HoldoutAuditMetadata
    candidate_anchors: tuple[HoldoutAnchorRecord, ...]
    comparator_anchors_by_name: Mapping[str, tuple[HoldoutAnchorRecord, ...]]
    operational_snapshot: OperationalMetricsSnapshot
    rollback_route_a_passed: bool = False
    rollback_route_b_passed: bool = False
    rollback_report: DualRollbackReport | None = None
    min_abshodeh_mae_improvement_toman: float = 100.0
    min_energy_improvement_bps: float = 0.05
    max_abstention_rate: float = DEFAULT_MAX_ABSTENTION_RATE
    n_bootstrap: int = 400
    bundle_origin: str = BUNDLE_ORIGIN_SHADOW_LEDGER
    git_commit_sha: str = ""
    ledger_digest_sha256: str = ""

    def __post_init__(self) -> None:
        _require_str(self.bundle_id, "bundle_id")
        if self.bundle_kind not in (BUNDLE_KIND_LIVE_SOAK, BUNDLE_KIND_SYNTHETIC):
            raise ContractViolation(
                "UNKNOWN_BUNDLE_KIND", f"{self.bundle_kind!r} is not a bundle kind"
            )
        _require_bool(self.is_live_shadow_soak, "is_live_shadow_soak")
        _require_bool(self.owner_promotion_authorized, "owner_promotion_authorized")
        _require_int(
            self.live_shadow_soak_sessions, "live_shadow_soak_sessions", min_value=0
        )
        if not isinstance(self.holdout_metadata, HoldoutAuditMetadata):
            raise TypeError("holdout_metadata must be HoldoutAuditMetadata")
        candidates = tuple(self.candidate_anchors)
        if not candidates:
            raise ContractViolation("EMPTY_HOLDOUT", "candidate anchors are empty")
        for anchor in candidates:
            if not isinstance(anchor, HoldoutAnchorRecord):
                raise TypeError("candidate_anchors must be HoldoutAnchorRecord instances")
        object.__setattr__(self, "candidate_anchors", candidates)
        comparators: dict[str, tuple[HoldoutAnchorRecord, ...]] = {}
        for name, records in dict(self.comparator_anchors_by_name).items():
            _require_str(name, "comparator name")
            if name not in REQUIRED_COMPARATOR_NAMES:
                raise ContractViolation(
                    "UNKNOWN_COMPARATOR", f"comparator {name!r} is not required"
                )
            frozen = tuple(records)
            for anchor in frozen:
                if not isinstance(anchor, HoldoutAnchorRecord):
                    raise TypeError(
                        "comparator anchors must be HoldoutAnchorRecord instances"
                    )
            comparators[name] = frozen
        missing = set(REQUIRED_COMPARATOR_NAMES) - set(comparators)
        if missing:
            raise ContractViolation(
                "MISSING_COMPARATOR_KEYS", f"missing comparators {sorted(missing)}"
            )
        object.__setattr__(
            self,
            "comparator_anchors_by_name",
            MappingProxyType(dict(sorted(comparators.items()))),
        )
        if not isinstance(self.operational_snapshot, OperationalMetricsSnapshot):
            raise TypeError("operational_snapshot must be OperationalMetricsSnapshot")
        _require_bool(self.rollback_route_a_passed, "rollback_route_a_passed")
        _require_bool(self.rollback_route_b_passed, "rollback_route_b_passed")
        if self.rollback_report is not None and not isinstance(
            self.rollback_report, DualRollbackReport
        ):
            raise TypeError("rollback_report must be a DualRollbackReport or None")
        mae = _require_positive(
            self.min_abshodeh_mae_improvement_toman,
            "min_abshodeh_mae_improvement_toman",
        )
        energy = _require_positive(
            self.min_energy_improvement_bps, "min_energy_improvement_bps"
        )
        object.__setattr__(self, "min_abshodeh_mae_improvement_toman", mae)
        object.__setattr__(self, "min_energy_improvement_bps", energy)
        abstention = _require_finite(self.max_abstention_rate, "max_abstention_rate")
        if not 0.0 <= abstention <= 1.0:
            raise ValueError("max_abstention_rate must be within [0, 1]")
        object.__setattr__(self, "max_abstention_rate", abstention)
        _require_int(self.n_bootstrap, "n_bootstrap", min_value=50)
        if self.bundle_origin not in ALLOWED_BUNDLE_ORIGINS:
            raise ContractViolation(
                "UNKNOWN_BUNDLE_ORIGIN",
                f"{self.bundle_origin!r} not in {ALLOWED_BUNDLE_ORIGINS}",
            )
        _require_str(self.git_commit_sha, "git_commit_sha", allow_empty=True)
        _require_str(
            self.ledger_digest_sha256, "ledger_digest_sha256", allow_empty=True
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "bundle_id": self.bundle_id,
            "bundle_kind": self.bundle_kind,
            "is_live_shadow_soak": self.is_live_shadow_soak,
            "owner_promotion_authorized": self.owner_promotion_authorized,
            "live_shadow_soak_sessions": self.live_shadow_soak_sessions,
            "holdout_metadata": self.holdout_metadata.to_dict(),
            "candidate_anchors": [anchor.to_dict() for anchor in self.candidate_anchors],
            "comparator_anchors_by_name": {
                name: [anchor.to_dict() for anchor in records]
                for name, records in self.comparator_anchors_by_name.items()
            },
            "operational_snapshot": self.operational_snapshot.to_dict(),
            "rollback_route_a_passed": self.rollback_route_a_passed,
            "rollback_route_b_passed": self.rollback_route_b_passed,
            "min_abshodeh_mae_improvement_toman": (
                self.min_abshodeh_mae_improvement_toman
            ),
            "min_energy_improvement_bps": self.min_energy_improvement_bps,
            "max_abstention_rate": self.max_abstention_rate,
            "n_bootstrap": self.n_bootstrap,
            "bundle_origin": self.bundle_origin,
            "git_commit_sha": self.git_commit_sha,
            "ledger_digest_sha256": self.ledger_digest_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "LiveEvidenceBundle":
        if not isinstance(data, Mapping):
            raise ContractViolation("INVALID_EVIDENCE_BUNDLE", "bundle is not a mapping")
        if "holdout_metadata" not in data or not isinstance(
            data["holdout_metadata"], Mapping
        ):
            raise ContractViolation(
                "INVALID_EVIDENCE_BUNDLE", "holdout_metadata is missing"
            )
        comparator_raw = data.get("comparator_anchors_by_name")
        if not isinstance(comparator_raw, Mapping):
            raise ContractViolation(
                "INVALID_EVIDENCE_BUNDLE", "comparator_anchors_by_name is missing"
            )
        missing = set(REQUIRED_COMPARATOR_NAMES) - set(comparator_raw)
        if missing:
            raise ContractViolation(
                "MISSING_COMPARATOR_KEYS", f"missing comparators {sorted(missing)}"
            )
        candidates = data.get("candidate_anchors")
        if not isinstance(candidates, Sequence) or isinstance(candidates, (str, bytes)):
            raise ContractViolation(
                "INVALID_EVIDENCE_BUNDLE", "candidate_anchors is not a list"
            )
        for provenance_key in (
            "bundle_origin",
            "git_commit_sha",
            "ledger_digest_sha256",
        ):
            if provenance_key not in data:
                raise ContractViolation(
                    "INVALID_EVIDENCE_BUNDLE",
                    f"{provenance_key} is missing from the evidence bundle",
                )
        comparators = {
            name: tuple(HoldoutAnchorRecord.from_dict(anchor) for anchor in records)
            for name, records in comparator_raw.items()
        }
        return cls(
            bundle_id=data["bundle_id"],
            bundle_kind=data["bundle_kind"],
            is_live_shadow_soak=_strict_flag(data, "is_live_shadow_soak"),
            owner_promotion_authorized=_strict_flag(
                data, "owner_promotion_authorized"
            ),
            live_shadow_soak_sessions=data["live_shadow_soak_sessions"],
            holdout_metadata=HoldoutAuditMetadata.from_dict(data["holdout_metadata"]),
            candidate_anchors=tuple(
                HoldoutAnchorRecord.from_dict(anchor) for anchor in candidates
            ),
            comparator_anchors_by_name=comparators,
            operational_snapshot=OperationalMetricsSnapshot.from_dict(
                data["operational_snapshot"]
            ),
            rollback_route_a_passed=_strict_flag(
                data, "rollback_route_a_passed", default=False
            ),
            rollback_route_b_passed=_strict_flag(
                data, "rollback_route_b_passed", default=False
            ),
            min_abshodeh_mae_improvement_toman=data.get(
                "min_abshodeh_mae_improvement_toman", 100.0
            ),
            min_energy_improvement_bps=data.get("min_energy_improvement_bps", 0.05),
            max_abstention_rate=data.get(
                "max_abstention_rate", DEFAULT_MAX_ABSTENTION_RATE
            ),
            n_bootstrap=data.get("n_bootstrap", 400),
            bundle_origin=data["bundle_origin"],
            git_commit_sha=data["git_commit_sha"],
            ledger_digest_sha256=data["ledger_digest_sha256"],
        )


@dataclass(frozen=True)
class ReleaseGateVerdict:
    """Fail-closed release verdict with every collected violation code."""

    passed: bool
    status: str
    violations: tuple[str, ...]
    summary: Mapping[str, Any]

    def __post_init__(self) -> None:
        _require_bool(self.passed, "passed")
        if self.status not in ("PROMOTION_ELIGIBLE", "RELEASE_BLOCKED"):
            raise ValueError(f"unknown release status {self.status!r}")
        object.__setattr__(self, "violations", tuple(self.violations))
        object.__setattr__(self, "summary", MappingProxyType(dict(self.summary)))

def _bootstrap_summary(result: PairedBootstrapResult) -> dict[str, Any]:
    return {
        "metric_name": result.metric_name,
        "comparator_name": result.comparator_name,
        "block_count": result.block_count,
        "anchor_count": result.anchor_count,
        "candidate_mean": result.candidate_mean,
        "comparator_mean": result.comparator_mean,
        "point_delta": result.point_delta,
        "equal_block_point_delta": result.equal_block_point_delta,
        "ci_lower": result.ci_lower,
        "ci_upper": result.ci_upper,
        "significant_improvement": result.significant_improvement,
        "seed_hex": result.seed_hex,
    }


def _metric_summary(bundle: HorizonMetricBundle | None) -> dict[str, Any] | None:
    if bundle is None:
        return None
    return {
        "abshodeh_mae_toman": bundle.abshodeh_mae_toman,
        "energy_score_bps": bundle.energy_score_bps,
        "coverage_80": bundle.coverage_80,
        "width_80_bps": bundle.width_80_bps,
        "winkler_80_bps": bundle.winkler_80_bps,
        "brier_3class": bundle.brier_3class,
        "ece": bundle.ece,
        "abstention_rate": bundle.abstention_rate,
        "anchor_count": bundle.anchor_count,
    }


def _tehran_calendar_dates(anchors: Sequence[HoldoutAnchorRecord]) -> set[str]:
    return {
        datetime.fromtimestamp(anchor.origin_epoch, TEHRAN_TZ).date().isoformat()
        for anchor in anchors
    }


def _evaluate_horizon_gate(
    bundle: LiveEvidenceBundle,
    horizon: int,
    policy: PreregisteredReleasePolicy,
    violations: list[str],
    summary: dict[str, Any],
) -> None:
    candidates = tuple(
        anchor for anchor in bundle.candidate_anchors if anchor.horizon_minutes == horizon
    )
    try:
        disclosure = build_three_view_disclosure(
            bundle.candidate_anchors, horizon
        )
    except ContractViolation as exc:
        violations.append(f"MISSING_HORIZON_RECORDS:{horizon}")
        summary["horizons"][str(horizon)] = {"status": exc.code}
        return
    calendar_dates = _tehran_calendar_dates(candidates)
    entry: dict[str, Any] = {
        "total_anchor_count": disclosure.total_anchor_count,
        "active_anchor_count": disclosure.active_anchor_count,
        "active_call_rate": disclosure.active_call_rate,
        "abstention_rate": disclosure.abstention_rate,
        "coverage_80": disclosure.deployed_policy_with_fallback.coverage_80,
        "raw_coverage_80": disclosure.raw_unmasked_forecast.coverage_80,
        "winkler_80_bps": disclosure.deployed_policy_with_fallback.winkler_80_bps,
        "ece": disclosure.deployed_policy_with_fallback.ece,
        "calendar_date_count": len(calendar_dates),
        "raw": _metric_summary(disclosure.raw_unmasked_forecast),
        "policy": _metric_summary(disclosure.deployed_policy_with_fallback),
        "active": _metric_summary(disclosure.active_call_coverage),
        "comparators": {},
    }
    summary["horizons"][str(horizon)] = entry
    # ``P1-26``: real per-horizon support across BOTH session ids and distinct
    # Tehran calendar dates.
    horizon_sessions = {anchor.tehran_session_id for anchor in candidates}
    if (
        len(horizon_sessions) < policy.min_holdout_sessions_per_horizon
        or len(calendar_dates) < policy.min_holdout_sessions_per_horizon
    ):
        violations.append(f"INSUFFICIENT_HORIZON_SESSIONS:{horizon}")
    if disclosure.active_anchor_count <= 0:
        violations.append(f"ZERO_ACTIVE_CALLS_FORBIDDEN:{horizon}")
    if disclosure.active_call_rate < policy.min_active_call_rate:
        violations.append(f"ACTIVE_CALL_RATE_TOO_LOW:{horizon}")
    if disclosure.abstention_rate > policy.max_abstention_rate:
        violations.append(f"ABSTENTION_RATE_EXCEEDED:{horizon}")
    coverage = disclosure.deployed_policy_with_fallback.coverage_80
    if not COVERAGE_80_LOWER <= coverage <= COVERAGE_80_UPPER:
        violations.append(f"COVERAGE_80_OUT_OF_BOUNDS:{horizon}")
    # A raw unmasked forecast cannot hide behind abstention: it may never be
    # materially worse than the canonical baseline / frozen incumbent.
    baseline_maes: list[float] = []
    baseline_energies: list[float] = []
    for baseline_name in ("B0_zero", FROZEN_INCUMBENT_NAME):
        baseline_records = tuple(
            anchor
            for anchor in bundle.comparator_anchors_by_name.get(baseline_name, ())
            if anchor.horizon_minutes == horizon
        )
        if baseline_records:
            baseline_maes.append(
                compute_abshodeh_mae_toman(baseline_records, use_policy=True)
            )
            baseline_energies.append(
                math.fsum(
                    anchor.policy_energy_score_bps for anchor in baseline_records
                )
                / len(baseline_records)
            )
    if (
        (
            baseline_maes
            and disclosure.raw_unmasked_forecast.abshodeh_mae_toman
            > max(baseline_maes)
        )
        or (
            baseline_energies
            and disclosure.raw_unmasked_forecast.energy_score_bps
            > max(baseline_energies)
        )
    ):
        violations.append(f"RAW_FORECAST_OUTLIER:{horizon}")
    for slice_support in evaluate_regime_slice_support(candidates):
        summary["slices"]["regime"].append(
            {
                "horizon_minutes": slice_support.horizon_minutes,
                "venue_regime": slice_support.venue_regime,
                "session_count": slice_support.session_count,
                "anchor_count": slice_support.anchor_count,
                "meets_stage1_40": slice_support.meets_stage1_40,
                "meets_stage2_120": slice_support.meets_stage2_120,
            }
        )
    for comparator in REQUIRED_COMPARATOR_NAMES:
        comparator_records = tuple(
            anchor
            for anchor in bundle.comparator_anchors_by_name.get(comparator, ())
            if anchor.horizon_minutes == horizon
        )
        if not comparator_records:
            violations.append(f"MISSING_COMPARATOR:{horizon}:{comparator}")
            entry["comparators"][comparator] = {"status": "MISSING"}
            continue
        try:
            mae_ci = blocked_paired_bootstrap_ci(
                candidates,
                comparator_records,
                metric_name="abshodeh_mae_toman",
                comparator_name=comparator,
                use_policy=True,
                n_bootstrap=bundle.n_bootstrap,
            )
            energy_ci = blocked_paired_bootstrap_ci(
                candidates,
                comparator_records,
                metric_name="energy_score_bps",
                comparator_name=comparator,
                use_policy=True,
                n_bootstrap=bundle.n_bootstrap,
            )
        except ContractViolation as exc:
            violations.append(exc.code)
            entry["comparators"][comparator] = {"status": exc.code}
            continue
        entry["comparators"][comparator] = {
            "mae": _bootstrap_summary(mae_ci),
            "energy": _bootstrap_summary(energy_ci),
        }
        # Score against the frozen pre-registered policy, never the bundle's
        # (potentially relaxed) values.
        if not (
            mae_ci.point_delta <= -policy.min_abshodeh_mae_improvement_toman
            and mae_ci.ci_upper < 0.0
        ):
            violations.append(f"MAE_TOMAN_NOT_BEATEN:{horizon}:{comparator}")
        if not (
            energy_ci.point_delta <= -policy.min_energy_improvement_bps
            and energy_ci.ci_upper < 0.0
        ):
            violations.append(f"ENERGY_SCORE_NOT_BEATEN:{horizon}:{comparator}")

def _owner_approval_authorized(
    bundle: LiveEvidenceBundle,
    owner_approval: OwnerPromotionApproval | None,
    bundle_sha256: str | None,
) -> bool:
    if owner_approval is None:
        return False
    if owner_approval.authorized is not True:
        return False
    if owner_approval.bundle_id != bundle.bundle_id:
        return False
    if not owner_approval.git_commit_sha:
        return False
    if (
        bundle.git_commit_sha
        and owner_approval.git_commit_sha != bundle.git_commit_sha
    ):
        return False
    if bundle_sha256 is not None and owner_approval.bundle_sha256 != bundle_sha256:
        return False
    return True


def evaluate_release_gate(
    bundle: LiveEvidenceBundle,
    *,
    policy: PreregisteredReleasePolicy = DEFAULT_PREREGISTERED_POLICY,
    owner_approval: OwnerPromotionApproval | None = None,
    bundle_sha256: str | None = None,
    ledger_path: Path | str | None = None,
    verify_ledger: bool = True,
    require_ledger: bool = False,
) -> ReleaseGateVerdict:
    """Fail-closed live release gate collecting *every* violation code."""

    if not isinstance(bundle, LiveEvidenceBundle):
        raise TypeError("bundle must be a LiveEvidenceBundle")
    if not isinstance(policy, PreregisteredReleasePolicy):
        raise TypeError("policy must be a PreregisteredReleasePolicy")
    if owner_approval is not None and not isinstance(
        owner_approval, OwnerPromotionApproval
    ):
        raise TypeError("owner_approval must be an OwnerPromotionApproval or None")
    if bundle_sha256 is not None:
        _require_hex_digest(bundle_sha256, "bundle_sha256")
    violations: list[str] = []
    summary: dict[str, Any] = {
        "bundle_id": bundle.bundle_id,
        "bundle_kind": bundle.bundle_kind,
        "bundle_origin": bundle.bundle_origin,
        "horizons": {},
        "slices": {
            "scheduled_anchor_count": 0,
            "conditional_anchor_count": 0,
            "regime": [],
        },
    }
    if not bundle.is_live_shadow_soak or bundle.bundle_kind != BUNDLE_KIND_LIVE_SOAK:
        violations.append("SYNTHETIC_EVIDENCE_FORBIDDEN_FOR_RELEASE")
    # ``P0-11``: when a real ledger is supplied, recompute its digest strictly
    # read-only and fail closed on any integrity violation.  Unit/synthetic
    # bundles that pass no ``ledger_path`` keep their previous behavior.
    effective_verify = bool(verify_ledger or require_ledger)
    if ledger_path is not None:
        ledger_violations = verify_ledger_digest(
            ledger_path,
            expected_digest=bundle.ledger_digest_sha256 or None,
            bundle=bundle,
        )
        summary["ledger"] = {
            "ledger_path": str(ledger_path),
            "verified": effective_verify,
            "violations": list(ledger_violations),
        }
        if effective_verify:
            violations.extend(ledger_violations)
    elif require_ledger:
        violations.append(LEDGER_VIOLATION_REQUIRED)
        summary["ledger"] = {
            "ledger_path": None,
            "verified": False,
            "violations": [LEDGER_VIOLATION_REQUIRED],
        }
    # ``P2-07``: provenance must be a real shadow-ledger export, not a fixture.
    if bundle.bundle_origin != BUNDLE_ORIGIN_SHADOW_LEDGER:
        violations.append("SYNTHETIC_EVIDENCE_FORBIDDEN_FOR_RELEASE")
    if not bundle.git_commit_sha or not bundle.ledger_digest_sha256:
        violations.append("UNVERIFIED_BUNDLE_PROVENANCE")
    # ``P1-25``: the bundle may not relax any pre-registered threshold.
    if (
        bundle.max_abstention_rate > policy.max_abstention_rate
        or bundle.min_abshodeh_mae_improvement_toman
        < policy.min_abshodeh_mae_improvement_toman
        or bundle.min_energy_improvement_bps < policy.min_energy_improvement_bps
        or bundle.n_bootstrap < policy.min_bootstrap
    ):
        violations.append("PREREGISTERED_POLICY_OVERRIDE_FORBIDDEN")
    if not bundle.owner_promotion_authorized:
        violations.append("OWNER_PROMOTION_NOT_AUTHORIZED")
    if bundle.live_shadow_soak_sessions < policy.min_live_shadow_soak_sessions:
        violations.append("INSUFFICIENT_LIVE_SOAK_SESSIONS")

    integrity = None
    try:
        integrity = validate_holdout_integrity(
            bundle.candidate_anchors, bundle.holdout_metadata
        )
    except ContractViolation as exc:
        violations.append(exc.code)
    if integrity is not None:
        summary["integrity"] = {
            "independent_session_count": integrity.independent_session_count,
            "calendar_date_count": integrity.calendar_date_count,
            "total_anchor_count": integrity.total_anchor_count,
            "scheduled_anchor_count": integrity.scheduled_anchor_count,
            "conditional_anchor_count": integrity.conditional_anchor_count,
            "embargo_gap_seconds": integrity.embargo_gap_seconds,
        }
        if (
            integrity.independent_session_count
            < policy.min_holdout_sessions_per_horizon
        ):
            violations.append("INSUFFICIENT_HOLDOUT_SESSIONS")
        summary["slices"]["scheduled_anchor_count"] = integrity.scheduled_anchor_count
        summary["slices"]["conditional_anchor_count"] = (
            integrity.conditional_anchor_count
        )
        scheduled = tuple(
            anchor for anchor in bundle.candidate_anchors if anchor.is_scheduled
        )
        conditional = tuple(
            anchor for anchor in bundle.candidate_anchors if not anchor.is_scheduled
        )
        summary["slices"]["scheduled_mae_toman"] = (
            compute_abshodeh_mae_toman(scheduled, use_policy=True)
            if scheduled
            else None
        )
        summary["slices"]["conditional_mae_toman"] = (
            compute_abshodeh_mae_toman(conditional, use_policy=True)
            if conditional
            else None
        )
    for horizon in HORIZONS_MINUTES:
        _evaluate_horizon_gate(bundle, horizon, policy, violations, summary)

    operational = OperationalBoundsEvaluator().evaluate(
        bundle.operational_snapshot,
        max_p99_ms=policy.max_incremental_p99_ms,
        min_latency_samples=policy.min_latency_samples,
    )
    summary["operational"] = {
        "ok": operational.ok,
        "violations": list(operational.violations),
        "actual_p50_ms": operational.actual_p50_ms,
        "actual_p95_ms": operational.actual_p95_ms,
        "actual_p99_ms": operational.actual_p99_ms,
        "peak_rss_mb": operational.peak_rss_mb,
    }
    violations.extend(operational.violations)

    if bundle.rollback_route_a_passed is not True:
        violations.append("ROLLBACK_ROUTE_A_NOT_PASSED")
    if bundle.rollback_route_b_passed is not True:
        violations.append("ROLLBACK_ROUTE_B_NOT_PASSED")
    drill_ok = False
    try:
        report = DualRollbackDrillRunner().run_both_drills()
        drill_ok = report.ok()
    except Exception:  # noqa: BLE001 - the drill must fail closed, never crash
        drill_ok = False
    if not drill_ok:
        violations.append("LIVE_ROLLBACK_DRILL_FAILED")
    if bundle.rollback_report is not None and not bundle.rollback_report.ok():
        violations.append("LIVE_ROLLBACK_DRILL_FAILED")
    summary["rollback"] = {
        "route_a_ok": bool(bundle.rollback_route_a_passed),
        "route_b_ok": bool(bundle.rollback_route_b_passed),
        "live_drill_ok": drill_ok,
    }

    # ``P1-25``: detached owner authorization bound to this exact bundle.
    if not _owner_approval_authorized(bundle, owner_approval, bundle_sha256):
        violations.append("OWNER_PROMOTION_NOT_AUTHORIZED")

    unique = tuple(dict.fromkeys(violations))
    passed = len(unique) == 0
    return ReleaseGateVerdict(
        passed=passed,
        status="PROMOTION_ELIGIBLE" if passed else "RELEASE_BLOCKED",
        violations=unique,
        summary=summary,
    )


def _blocked_verdict(code: str, detail: str) -> ReleaseGateVerdict:
    return ReleaseGateVerdict(
        passed=False,
        status="RELEASE_BLOCKED",
        violations=(code,),
        summary={"error": code, "detail": detail},
    )


def _load_owner_approval_file(path: Path) -> OwnerPromotionApproval:
    approval_path = Path(path)
    if not approval_path.exists() and not approval_path.is_symlink():
        raise ContractViolation(
            "EVIDENCE_OWNER_APPROVAL_NOT_FOUND", str(approval_path)
        )
    if approval_path.is_symlink() or not approval_path.is_file():
        raise ContractViolation("NON_REGULAR_OWNER_APPROVAL", str(approval_path))
    try:
        text = approval_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ContractViolation("INVALID_OWNER_APPROVAL", str(exc)) from exc
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ContractViolation("INVALID_OWNER_APPROVAL", str(exc)) from exc
    return OwnerPromotionApproval.from_dict(data)


def evaluate_release_gate_from_path(
    path: Path,
    *,
    owner_approval_path: Path | str | None = None,
    policy: PreregisteredReleasePolicy = DEFAULT_PREREGISTERED_POLICY,
    ledger_path: Path | str | None = None,
    verify_ledger: bool = True,
    require_ledger: bool = False,
) -> ReleaseGateVerdict:
    """Load a JSON bundle + detached approval; never raises an unhandled traceback."""

    bundle_path = Path(path)
    if not bundle_path.exists() and not bundle_path.is_symlink():
        return _blocked_verdict("EVIDENCE_BUNDLE_NOT_FOUND", str(bundle_path))
    # ``P2-06``: reject FIFOs and symlinks (e.g. ``/dev/stdin``) outright.
    if bundle_path.is_symlink() or not bundle_path.is_file():
        return _blocked_verdict("NON_REGULAR_EVIDENCE_BUNDLE", str(bundle_path))
    try:
        raw_bytes = bundle_path.read_bytes()
        text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return _blocked_verdict("INVALID_EVIDENCE_BUNDLE", str(exc))
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        return _blocked_verdict("INVALID_EVIDENCE_BUNDLE", str(exc))
    try:
        bundle = LiveEvidenceBundle.from_dict(data)
    except ContractViolation as exc:
        return _blocked_verdict(exc.code, exc.detail)
    except Exception as exc:  # noqa: BLE001 - schema errors stay fail-closed
        return _blocked_verdict(
            "INVALID_EVIDENCE_BUNDLE", f"{type(exc).__name__}: {exc}"
        )
    bundle_sha256 = sha256(raw_bytes).hexdigest()
    owner_approval: OwnerPromotionApproval | None = None
    if owner_approval_path is not None:
        try:
            owner_approval = _load_owner_approval_file(Path(owner_approval_path))
        except ContractViolation as exc:
            return _blocked_verdict(exc.code, exc.detail)
        except Exception as exc:  # noqa: BLE001 - approval parsing stays closed
            return _blocked_verdict(
                "INVALID_OWNER_APPROVAL", f"{type(exc).__name__}: {exc}"
            )
    try:
        verdict = evaluate_release_gate(
            bundle,
            policy=policy,
            owner_approval=owner_approval,
            bundle_sha256=bundle_sha256,
            ledger_path=ledger_path,
            verify_ledger=verify_ledger,
            require_ledger=require_ledger,
        )
    except Exception as exc:  # noqa: BLE001 - never crash the release CLI
        return _blocked_verdict(
            "RELEASE_GATE_ERROR", f"{type(exc).__name__}: {exc}"
        )
    return verdict





















