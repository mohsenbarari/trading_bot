"""Duplicate-invariant single OOF combiner per desk (XAU/HERAT/BUBBLE).

One bounded, regularized out-of-fold combiner per desk.  Training is strictly
chronological and purged (24h embargo on both the target close and the label
availability).  Specialist signals are deduplicated into equivalence clusters
*before* the fit: identical lineage or identical training residual vectors are
one cluster, fitted with one bounded non-negative Ridge weight and averaged at
inference.  Cloning or renaming a signal therefore leaves the prediction,
scale, confidence and routing bit-for-bit identical.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from types import MappingProxyType
from typing import Any

from .contracts import (
    AuthorityKey,
    ContractViolation,
    CycleSnapshot,
    DecisionSpec,
    PodMessage,
    VALID_VALIDITY,
    canonical_json,
    resolve_capability_grant,
    validate_quantiles,
)

MIN_EMBARGO_SECONDS = 86400
DESKS: tuple[str, ...] = ("XAU", "HERAT", "BUBBLE")
DESK_TARGETS: Mapping[str, str] = MappingProxyType(
    {"XAU": "xau_ret", "HERAT": "herat_ret", "BUBBLE": "bubble_delta"}
)
BASELINE_VARIANTS: Mapping[str, str] = MappingProxyType(
    {"XAU": "X0", "HERAT": "H0", "BUBBLE": "B0_zero"}
)
QUANTILE_SCALE = (
    ("P10", -1.2815515655446004),
    ("P25", -0.6744897501960817),
    ("P75", 0.6744897501960817),
    ("P90", 1.2815515655446004),
)
ROUTING_UP = "CALL_UP"
ROUTING_DOWN = "CALL_DOWN"
ROUTING_RANGE = "CALL_RANGE"
ROUTING_ABSTAIN = "ABSTAIN"


def _require_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    return value


def _require_finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be numeric")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _clip(value: float, lower: float, upper: float) -> float:
    if not math.isfinite(value):
        return 0.0
    return max(lower, min(upper, value))


def _mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values) if values else 0.0


def _median(values: Sequence[float]) -> float:
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return 0.0
    middle = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[middle]
    return 0.5 * (ordered[middle - 1] + ordered[middle])


def _freeze_str_tuple(values: Any, name: str) -> tuple[str, ...]:
    frozen = tuple(str(item) for item in values)
    for item in frozen:
        if not item:
            raise ValueError(f"{name} entries must be non-empty strings")
    return frozen


@dataclass(frozen=True)
class SpecialistSpec:
    """One specialist's combiner identity and lineage."""

    name: str
    group: str = "core"
    participates_in_directional_vote: bool = True
    is_time: bool = False
    evidence_ids: tuple[str, ...] = ()
    common_cause_ids: tuple[str, ...] = ()
    downstream_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("specialist name must be a non-empty string")
        if not isinstance(self.group, str) or not self.group:
            raise ValueError("specialist group must be a non-empty string")
        for name in ("participates_in_directional_vote", "is_time"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be a bool")
        if self.is_time and self.participates_in_directional_vote:
            raise ContractViolation(
                "TIME_PILLAR_CANNOT_VOTE",
                f"time specialist {self.name!r} cannot join the directional vote",
            )
        object.__setattr__(
            self, "evidence_ids", _freeze_str_tuple(self.evidence_ids, "evidence_ids")
        )
        object.__setattr__(
            self,
            "common_cause_ids",
            _freeze_str_tuple(self.common_cause_ids, "common_cause_ids"),
        )
        object.__setattr__(
            self,
            "downstream_ids",
            _freeze_str_tuple(self.downstream_ids, "downstream_ids"),
        )


@dataclass(frozen=True)
class SpecialistTrainingRow:
    target_close_epoch: int
    label_available_epoch: int
    baseline_p50_bps: float
    realized_delta_bps: float
    specialist_signals: Mapping[str, float]
    fold_id: str | None = None
    producer_model_version: str | None = None
    train_end_epoch: int | None = None
    model_available_epoch: int | None = None

    def __post_init__(self) -> None:
        _require_int(self.target_close_epoch, "target_close_epoch", min_value=0)
        _require_int(self.label_available_epoch, "label_available_epoch", min_value=0)
        if self.label_available_epoch < self.target_close_epoch:
            raise ValueError(
                "label_available_epoch cannot precede target_close_epoch"
            )
        for name in ("fold_id", "producer_model_version"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value):
                raise ValueError(f"{name} must be None or a non-empty string")
        for name in ("train_end_epoch", "model_available_epoch"):
            value = getattr(self, name)
            if value is not None:
                _require_int(value, name, min_value=0)
        object.__setattr__(
            self,
            "baseline_p50_bps",
            _require_finite(self.baseline_p50_bps, "baseline_p50_bps"),
        )
        object.__setattr__(
            self,
            "realized_delta_bps",
            _require_finite(self.realized_delta_bps, "realized_delta_bps"),
        )
        signals = {
            str(name): _require_finite(value, f"specialist_signals[{name}]")
            for name, value in self.specialist_signals.items()
        }
        object.__setattr__(
            self,
            "specialist_signals",
            MappingProxyType(dict(sorted(signals.items()))),
        )


@dataclass(frozen=True)
class ClusterSpec:
    cluster_id: str
    member_names: tuple[str, ...]
    representative_vector: tuple[float, ...]
    group: str
    lineage: tuple[tuple[str, ...], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.cluster_id, str) or not self.cluster_id:
            raise ValueError("cluster_id must be a non-empty string")
        members = _freeze_str_tuple(self.member_names, "member_names")
        if not members:
            raise ValueError("a cluster must contain at least one member")
        object.__setattr__(self, "member_names", members)
        vector = tuple(
            _require_finite(value, "representative_vector")
            for value in self.representative_vector
        )
        object.__setattr__(self, "representative_vector", vector)
        object.__setattr__(
            self, "lineage", tuple(tuple(item) for item in self.lineage)
        )


@dataclass(frozen=True)
class FrozenDeskCombinerFit:
    """Frozen bounds, penalties, cluster map and caps from training rows only."""

    desk: str
    model_version: str
    fit_cutoff_epoch: int
    embargo_seconds: int
    lam: float
    total_weight_cap: float
    group_weight_caps: Mapping[str, float]
    clusters: tuple[ClusterSpec, ...]
    weights: tuple[float, ...]
    weight_bounds: tuple[float, float]
    clip_bounds: tuple[float, float]
    centering_medians: Mapping[str, float]
    fallback_masks: Mapping[str, bool]
    residual_intercept_bps: float
    residual_sigma_bps: float
    min_sigma_bps: float
    training_rows: int
    selection_rows: int
    specialist_meta: Mapping[str, SpecialistSpec]
    artifact_available_epoch: int | None = None

    def __post_init__(self) -> None:
        if self.desk not in DESKS:
            raise ValueError(f"unknown desk {self.desk!r}")
        if self.embargo_seconds < MIN_EMBARGO_SECONDS:
            raise ContractViolation(
                "EMBARGO_TOO_SHORT",
                f"embargo {self.embargo_seconds} < {MIN_EMBARGO_SECONDS}",
            )
        if len(self.weights) != len(self.clusters):
            raise ValueError("weights must align one-to-one with clusters")
        for weight in self.weights:
            value = _require_finite(weight, "weights")
            if value < 0.0:
                raise ValueError("weights must be non-negative")
        object.__setattr__(
            self, "weights", tuple(float(weight) for weight in self.weights)
        )
        object.__setattr__(
            self,
            "group_weight_caps",
            MappingProxyType(
                {
                    str(name): max(0.0, _require_finite(value, "group cap"))
                    for name, value in sorted(self.group_weight_caps.items())
                }
            ),
        )
        object.__setattr__(
            self,
            "centering_medians",
            MappingProxyType(
                {
                    str(name): _require_finite(value, "centering median")
                    for name, value in sorted(self.centering_medians.items())
                }
            ),
        )
        object.__setattr__(
            self,
            "fallback_masks",
            MappingProxyType(
                {str(name): bool(flag) for name, flag in self.fallback_masks.items()}
            ),
        )
        object.__setattr__(
            self,
            "specialist_meta",
            MappingProxyType(dict(sorted(self.specialist_meta.items()))),
        )
        for name in ("residual_intercept_bps", "residual_sigma_bps"):
            object.__setattr__(
                self, name, _require_finite(getattr(self, name), name)
            )
        if self.residual_sigma_bps < 0.0 or self.min_sigma_bps < 0.0:
            raise ValueError("sigma values must be >= 0")
        if self.training_rows < 0 or self.selection_rows < 0:
            raise ValueError("row counts must be >= 0")
        if self.artifact_available_epoch is not None:
            _require_int(
                self.artifact_available_epoch,
                "artifact_available_epoch",
                min_value=0,
            )

    def signature(self) -> str:
        return canonical_json(
            {
                "desk": self.desk,
                "model_version": self.model_version,
                "fit_cutoff_epoch": self.fit_cutoff_epoch,
                "embargo_seconds": self.embargo_seconds,
                "lam": self.lam,
                "total_weight_cap": self.total_weight_cap,
                "group_weight_caps": dict(self.group_weight_caps),
                "clusters": [
                    {
                        "cluster_id": cluster.cluster_id,
                        "members": list(cluster.member_names),
                        "group": cluster.group,
                    }
                    for cluster in self.clusters
                ],
                "weights": list(self.weights),
                "weight_bounds": list(self.weight_bounds),
                "clip_bounds": list(self.clip_bounds),
                "centering_medians": dict(self.centering_medians),
                "fallback_masks": dict(self.fallback_masks),
                "residual_intercept_bps": self.residual_intercept_bps,
                "residual_sigma_bps": self.residual_sigma_bps,
                "min_sigma_bps": self.min_sigma_bps,
                "training_rows": self.training_rows,
                "selection_rows": self.selection_rows,
            }
        )

    def cluster_for(self, specialist_name: str) -> ClusterSpec | None:
        for cluster in self.clusters:
            if specialist_name in cluster.member_names:
                return cluster
        return None

    def cluster_weight(self, cluster_id: str) -> float:
        for cluster, weight in zip(self.clusters, self.weights):
            if cluster.cluster_id == cluster_id:
                return weight
        raise KeyError(f"no cluster {cluster_id!r}")


@dataclass(frozen=True)
class SpecialistAttribution:
    """Raw vs consumed contribution for one specialist."""

    name: str
    raw_signal: float | None
    centered_signal: float | None
    cluster_id: str | None
    cluster_weight: float
    consumed_contribution: float
    authorized: bool
    available: bool
    availability_fallback: bool
    is_time: bool
    participates_in_directional_vote: bool
    counterfactual_deltas: Mapping[str, float]

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "counterfactual_deltas",
            MappingProxyType(
                {
                    str(mode): _require_finite(value, f"counterfactual[{mode}]")
                    for mode, value in sorted(self.counterfactual_deltas.items())
                }
            ),
        )


@dataclass(frozen=True)
class CombinerAttribution:
    """Full per-specialist attribution and cluster membership evidence."""

    desk: str
    specialists: tuple[SpecialistAttribution, ...]
    cluster_membership: Mapping[str, tuple[str, ...]]
    availability_fallbacks: tuple[str, ...]
    deleted_specialists: tuple[str, ...]
    deletion_mode: str | None
    time_scale_factor: float

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "cluster_membership",
            MappingProxyType(
                {
                    str(cluster_id): tuple(members)
                    for cluster_id, members in sorted(
                        self.cluster_membership.items()
                    )
                }
            ),
        )
        object.__setattr__(
            self,
            "availability_fallbacks",
            tuple(str(item) for item in self.availability_fallbacks),
        )
        object.__setattr__(
            self,
            "deleted_specialists",
            tuple(str(item) for item in self.deleted_specialists),
        )


@dataclass(frozen=True)
class CombinerResult:
    """Valid Stage 0 message plus complete combiner attribution telemetry."""

    desk: str
    message: PodMessage
    p50_bps: float
    sigma_bps: float
    confidence: float
    routing: str
    baseline_used: str
    baseline_p50_bps: float
    residual_sum_bps: float
    c_d_bps: float
    authority_count: int
    directional_vote_count: int
    time_scale_factor: float
    attribution: CombinerAttribution

    def __post_init__(self) -> None:
        if self.desk not in DESKS:
            raise ValueError(f"unknown desk {self.desk!r}")
        if not isinstance(self.message, PodMessage):
            raise TypeError("message must be a PodMessage")
        if self.message.predicts_abshodeh_return:
            raise ContractViolation(
                "COMBINER_TARGET_ASSERTION",
                "combiner output is a factor residual, never a total prediction",
            )
        for name in ("p50_bps", "sigma_bps", "confidence"):
            object.__setattr__(
                self, name, _require_finite(getattr(self, name), name)
            )
        if self.sigma_bps < 0.0:
            raise ValueError("sigma_bps must be >= 0")
        if not 0.0 <= self.confidence <= 1.0:
            raise ValueError("confidence must be within [0, 1]")
        if self.routing not in (
            ROUTING_UP,
            ROUTING_DOWN,
            ROUTING_RANGE,
            ROUTING_ABSTAIN,
        ):
            raise ValueError("unknown routing label")

    @property
    def signature(self) -> str:
        return canonical_json(
            {
                "desk": self.desk,
                "quantiles": dict(self.message.quantiles_bps or {}),
                "sigma": self.sigma_bps,
                "confidence": self.confidence,
                "routing": self.routing,
                "baseline": self.baseline_used,
                "residual": self.residual_sum_bps,
                "c_d": self.c_d_bps,
                "authority": self.authority_count,
                "votes": self.directional_vote_count,
            }
        )


def _coerce_row(row: Any) -> SpecialistTrainingRow:
    if isinstance(row, SpecialistTrainingRow):
        return row
    if isinstance(row, Mapping):
        return SpecialistTrainingRow(
            target_close_epoch=row["target_close_epoch"],
            label_available_epoch=row["label_available_epoch"],
            baseline_p50_bps=row.get("baseline_p50_bps", 0.0),
            realized_delta_bps=row["realized_delta_bps"],
            specialist_signals=row["specialist_signals"],
            fold_id=row.get("fold_id"),
            producer_model_version=row.get("producer_model_version"),
            train_end_epoch=row.get("train_end_epoch"),
            model_available_epoch=row.get("model_available_epoch"),
        )
    if isinstance(row, (tuple, list)) and len(row) == 5:
        return SpecialistTrainingRow(
            target_close_epoch=row[0],
            label_available_epoch=row[1],
            baseline_p50_bps=row[2],
            realized_delta_bps=row[3],
            specialist_signals=row[4],
        )
    raise TypeError("rows must be SpecialistTrainingRow, mappings or 5-tuples")


class _UnionFind:
    def __init__(self, names: Sequence[str]) -> None:
        self.parent = {name: name for name in names}

    def find(self, name: str) -> str:
        root = name
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[name] != root:
            self.parent[name], name = root, self.parent[name]
        return root

    def union(self, left: str, right: str) -> None:
        left_root, right_root = self.find(left), self.find(right)
        if left_root == right_root:
            return
        keeper, merged = sorted((left_root, right_root))
        self.parent[merged] = keeper


def _cluster_names(
    names: Sequence[str],
    vectors: Mapping[str, tuple[float, ...]],
    specs: Mapping[str, SpecialistSpec],
    clone_tol_bps: float,
    clone_corr_threshold: float = 0.995,
) -> list[tuple[str, ...]]:
    union = _UnionFind(names)
    for index, left in enumerate(names):
        for right in names[index + 1 :]:
            left_spec = specs.get(left)
            right_spec = specs.get(right)
            left_is_time = bool(left_spec is not None and left_spec.is_time)
            right_is_time = bool(right_spec is not None and right_spec.is_time)
            if left_is_time != right_is_time:
                continue
            lineage_equal = (
                left_spec is not None
                and right_spec is not None
                and (
                    (left_spec.evidence_ids or left_spec.common_cause_ids)
                    and left_spec.evidence_ids == right_spec.evidence_ids
                    and left_spec.common_cause_ids == right_spec.common_cause_ids
                )
            )
            vector_close = bool(vectors[left]) and bool(vectors[right]) and (
                max(
                    abs(a - b)
                    for a, b in zip(vectors[left], vectors[right])
                )
                <= clone_tol_bps
            )
            # ``P1-08``: a positively correlated affine clone is the same signal
            # even when its level differs.  Zero-variance constants are excluded
            # from the Pearson path so ``(1, 1)`` and ``(2, 2)`` stay distinct.
            positively_correlated = False
            left_vector = vectors[left]
            right_vector = vectors[right]
            if (
                not lineage_equal
                and not vector_close
                and len(left_vector) >= 2
                and len(left_vector) == len(right_vector)
            ):
                left_mean = _mean(left_vector)
                right_mean = _mean(right_vector)
                left_var = math.fsum(
                    (value - left_mean) ** 2 for value in left_vector
                ) / len(left_vector)
                right_var = math.fsum(
                    (value - right_mean) ** 2 for value in right_vector
                ) / len(right_vector)
                if left_var > 1e-12 and right_var > 1e-12:
                    covariance = math.fsum(
                        (a - left_mean) * (b - right_mean)
                        for a, b in zip(left_vector, right_vector)
                    ) / len(left_vector)
                    correlation = covariance / math.sqrt(left_var * right_var)
                    positively_correlated = correlation >= clone_corr_threshold
            if vector_close or positively_correlated:
                union.union(left, right)
    groups: dict[str, list[str]] = {}
    for name in names:
        groups.setdefault(union.find(name), []).append(name)
    return sorted((tuple(sorted(members)) for members in groups.values()))


def _solve_cluster_weights(
    representatives: Sequence[tuple[float, ...]],
    targets: Sequence[float],
    *,
    lam: float,
    upper: float,
    total_cap: float,
    groups: Sequence[str],
    group_caps: Mapping[str, float],
    lineage_keys: Sequence[tuple[str, ...]] = (),
    iterations: int = 4000,
) -> list[float]:
    """Order-invariant simultaneous projected gradient descent.

    Every coordinate is updated from the *previous* shared weights vector, so
    renaming or reordering clusters cannot change the optimum.  A fixed step
    ``1 / (sum(rep_sq) + lam)`` is guaranteed stable for the ridge objective.
    """

    count = len(representatives)
    if count == 0 or not targets:
        return [0.0] * count
    rep_sq = [math.fsum(value * value for value in rep) for rep in representatives]
    step = 1.0 / (math.fsum(rep_sq) + lam)
    weights = [0.0] * count
    target_count = len(targets)
    lineage_buckets: dict[str, tuple[list[int], float]] = {}
    for idx, keys in enumerate(lineage_keys):
        for lkey in keys:
            if not lkey:
                continue
            bucket = lineage_buckets.setdefault(lkey, ([], upper))
            bucket[0].append(idx)
            gcap = group_caps.get(groups[idx], upper)
            if gcap < bucket[1]:
                lineage_buckets[lkey] = (bucket[0], gcap)
    for _ in range(iterations):
        prediction = [
            math.fsum(
                weights[index] * representatives[index][row]
                for index in range(count)
            )
            for row in range(target_count)
        ]
        updated: list[float] = []
        for index in range(count):
            rep = representatives[index]
            gradient = (
                math.fsum(
                    rep[row] * (prediction[row] - targets[row])
                    for row in range(target_count)
                )
                + lam * weights[index]
            )
            updated.append(_clip(weights[index] - step * gradient, 0.0, upper))
        for group, cap in group_caps.items():
            members = [i for i, name in enumerate(groups) if name == group]
            group_total = math.fsum(updated[i] for i in members)
            if group_total > cap and group_total > 0.0:
                factor = cap / group_total
                for i in members:
                    updated[i] *= factor
        for members, lcap in lineage_buckets.values():
            if len(members) <= 1:
                continue
            lineage_total = math.fsum(updated[i] for i in members)
            if lineage_total > lcap and lineage_total > 0.0:
                factor = lcap / lineage_total
                for i in members:
                    updated[i] *= factor
        total = math.fsum(updated)
        if total > total_cap and total > 0.0:
            factor = total_cap / total
            updated = [weight * factor for weight in updated]
        max_delta = max(
            abs(updated[index] - weights[index]) for index in range(count)
        )
        weights = updated
        if max_delta < 1e-13:
            break
    return weights


DELETE_FAMILY_AND_DESCENDANTS = "DELETE_FAMILY_AND_DESCENDANTS"
DISABLE_FINAL_RESIDUAL_ONLY = "DISABLE_FINAL_RESIDUAL_ONLY"
DELETION_MODES: tuple[str, ...] = (
    DELETE_FAMILY_AND_DESCENDANTS,
    DISABLE_FINAL_RESIDUAL_ONLY,
)


def _three_venue_state(origin_epoch: int) -> tuple[str, str]:
    from .clock_calendar import classify_venue_instant

    parts: list[str] = []
    mask: list[str] = []
    for label, venue in (
        ("TEHRAN", "TEHRAN_ABSHODEH"),
        ("HERAT", "HERAT_FX"),
        ("XAU", "GLOBAL_XAU"),
    ):
        instant = classify_venue_instant(venue, origin_epoch)
        parts.append(f"{label}_{instant.status}")
        mask.append("1" if instant.is_open else "0")
    return "|".join(parts), "".join(mask)


def _default_spec(name: str) -> SpecialistSpec:
    return SpecialistSpec(name=name)


def _validate_deletion_mode(mode: str | None) -> str | None:
    if mode is None:
        return None
    if mode not in DELETION_MODES:
        raise ContractViolation(
            "UNKNOWN_DELETION_MODE", f"{mode!r} not in {DELETION_MODES}"
        )
    return mode


class DeskOOFCombiner:
    """One bounded, duplicate-invariant OOF combiner for a single desk."""
    MODEL_VERSION = "desk-oof-1"
    DEFAULT_CLIP_BOUNDS = (-250.0, 250.0)

    def __init__(self, desk: str, *, min_sigma_bps: float = 6.0) -> None:
        if desk not in DESKS:
            raise ValueError(f"desk must be one of {DESKS}, got {desk!r}")
        self.desk = desk
        self.min_sigma_bps = _require_finite(min_sigma_bps, "min_sigma_bps")
        if self.min_sigma_bps < 0.0:
            raise ValueError("min_sigma_bps must be >= 0")

    def fit(
        self,
        rows: Sequence[Any],
        *,
        fit_cutoff_epoch: int,
        specialists: Sequence[SpecialistSpec] | None = None,
        embargo_seconds: int = MIN_EMBARGO_SECONDS,
        lam: float = 36.0,
        total_weight_cap: float = 1.0,
        group_weight_caps: Mapping[str, float] | None = None,
        clone_tol_bps: float = 1e-12,
        selection_rows: int | None = None,
        artifact_available_epoch: int | None = None,
    ) -> FrozenDeskCombinerFit:
        _require_int(fit_cutoff_epoch, "fit_cutoff_epoch", min_value=0)
        _require_int(embargo_seconds, "embargo_seconds", min_value=0)
        if embargo_seconds < MIN_EMBARGO_SECONDS:
            raise ContractViolation(
                "EMBARGO_TOO_SHORT",
                f"embargo_seconds {embargo_seconds} < {MIN_EMBARGO_SECONDS}",
            )
        lam_value = _require_finite(lam, "lam")
        if lam_value <= 0.0:
            raise ValueError("lam must be > 0")
        upper = _require_finite(total_weight_cap, "total_weight_cap")
        if upper <= 0.0:
            raise ValueError("total_weight_cap must be > 0")
        tolerance = _require_finite(clone_tol_bps, "clone_tol_bps")
        if tolerance < 0.0:
            raise ValueError("clone_tol_bps must be >= 0")
        caps = {
            str(name): max(0.0, _require_finite(value, "group cap"))
            for name, value in (group_weight_caps or {}).items()
        }
        spec_map: dict[str, SpecialistSpec] = {}
        for spec in specialists or ():
            if not isinstance(spec, SpecialistSpec):
                raise TypeError("specialists must be SpecialistSpec instances")
            if spec.name in spec_map:
                raise ValueError(f"duplicate specialist {spec.name!r}")
            spec_map[spec.name] = spec

        coerced = [_coerce_row(row) for row in rows]
        usable = [
            row
            for row in coerced
            if row.target_close_epoch <= fit_cutoff_epoch - embargo_seconds
            and row.label_available_epoch <= fit_cutoff_epoch - embargo_seconds
            and (
                row.model_available_epoch is None
                or row.model_available_epoch <= fit_cutoff_epoch - embargo_seconds
            )
            and (
                row.train_end_epoch is None
                or row.train_end_epoch <= row.target_close_epoch
            )
        ]
        usable.sort(
            key=lambda row: (
                row.target_close_epoch,
                row.label_available_epoch,
                row.realized_delta_bps,
            )
        )
        targets = [
            row.realized_delta_bps - row.baseline_p50_bps for row in usable
        ]
        names = sorted(
            set(spec_map)
            | {name for row in usable for name in row.specialist_signals}
        )
        vectors: dict[str, tuple[float, ...]] = {}
        centering: dict[str, float] = {}
        fallback: dict[str, bool] = {}
        for name in names:
            present = [
                row.specialist_signals[name]
                for row in usable
                if name in row.specialist_signals
            ]
            fallback[name] = bool(usable) and len(present) == len(usable)
            fill = _median(present)
            centering[name] = fill
            vectors[name] = tuple(
                row.specialist_signals.get(name, fill) for row in usable
            )
        for name in spec_map:
            fallback.setdefault(name, False)

        clusters: list[ClusterSpec] = []
        provisional: list[
            tuple[
                tuple[float, ...],
                str,
                tuple[str, ...],
                tuple[tuple[tuple[str, ...], tuple[str, ...]], ...],
            ]
        ] = []
        for members in _cluster_names(names, vectors, spec_map, tolerance):
            representative = tuple(
                _mean([vectors[member][row] for member in members])
                for row in range(len(usable))
            )
            if any(member in spec_map for member in members):
                # ``P1-08``: pick the tightest capped group deterministically
                # instead of alphabetically favouring the first member.
                group = min(
                    (caps.get(spec_map[member].group, upper), spec_map[member].group)
                    for member in members
                    if member in spec_map
                )[1]
            else:
                group = "core"
            lineage = tuple(
                sorted(
                    {
                        (
                            spec_map[member].evidence_ids,
                            spec_map[member].common_cause_ids,
                        )
                        for member in members
                        if member in spec_map
                    }
                )
            )
            provisional.append((representative, group, members, lineage))
        # ``P1-08``: a canonical sort makes cluster order (and therefore the
        # solved weights) independent of the member names.
        provisional.sort(key=lambda item: (item[0], item[1]))
        for representative, group, members, lineage in provisional:
            clusters.append(
                ClusterSpec(
                    cluster_id=f"cluster_{len(clusters):02d}",
                    member_names=members,
                    representative_vector=representative,
                    group=group,
                    lineage=lineage,
                )
            )
        cluster_lineage_keys = [
            tuple(
                sorted(
                    {
                        str(key)
                        for m in cluster.member_names
                        if m in spec_map
                        for key in (
                            *spec_map[m].evidence_ids,
                            *spec_map[m].common_cause_ids,
                        )
                        if key
                    }
                )
            )
            for cluster in clusters
        ]
        weights = _solve_cluster_weights(
            [cluster.representative_vector for cluster in clusters],
            targets,
            lam=lam_value,
            upper=upper,
            total_cap=upper,
            groups=[cluster.group for cluster in clusters],
            group_caps=caps,
            lineage_keys=cluster_lineage_keys,
        )
        residuals = [
            target
            - math.fsum(
                weight * cluster.representative_vector[row]
                for weight, cluster in zip(weights, clusters)
            )
            for row, target in enumerate(targets)
        ]
        intercept = _median(residuals) if residuals else 0.0
        sigma = (
            math.sqrt(
                math.fsum((value - intercept) ** 2 for value in residuals)
                / len(residuals)
            )
            if residuals
            else 0.0
        )
        return FrozenDeskCombinerFit(
            desk=self.desk,
            model_version=self.MODEL_VERSION,
            fit_cutoff_epoch=fit_cutoff_epoch,
            embargo_seconds=embargo_seconds,
            lam=lam_value,
            total_weight_cap=upper,
            group_weight_caps=caps,
            clusters=tuple(clusters),
            weights=tuple(weights),
            weight_bounds=(0.0, upper),
            clip_bounds=self.DEFAULT_CLIP_BOUNDS,
            centering_medians=centering,
            fallback_masks=fallback,
            residual_intercept_bps=_clip(intercept, *self.DEFAULT_CLIP_BOUNDS),
            residual_sigma_bps=sigma,
            min_sigma_bps=self.min_sigma_bps,
            training_rows=len(usable),
            selection_rows=(
                len(usable) if selection_rows is None else max(0, selection_rows)
            ),
            specialist_meta=spec_map,
            artifact_available_epoch=artifact_available_epoch,
        )

    def predict(
        self,
        fit: FrozenDeskCombinerFit,
        *,
        origin_epoch: int,
        baseline_p50_bps: float,
        baseline_sigma_bps: float,
        specialist_signals: Mapping[str, float | None],
        authorized: Mapping[str, bool] | None = None,
        time_scale_factor: float = 1.0,
        removals: Sequence[str] = (),
        deletion_mode: str | None = None,
        cycle: CycleSnapshot,
        decision: DecisionSpec,
        support: int | None = None,
    ) -> CombinerResult:
        if not isinstance(fit, FrozenDeskCombinerFit):
            raise TypeError("fit must be a FrozenDeskCombinerFit")
        if fit.desk != self.desk:
            raise ContractViolation(
                "WRONG_DESK_FIT", f"fit desk {fit.desk!r} != combiner {self.desk!r}"
            )
        if not isinstance(cycle, CycleSnapshot) or not isinstance(
            decision, DecisionSpec
        ):
            raise TypeError("cycle and decision are required contract objects")
        decision.validate_against_cycle(cycle)
        # ``P1-10``: evaluating a fit frozen after the cycle cutoff peeks ahead.
        if fit.fit_cutoff_epoch > cycle.information_cutoff_epoch:
            raise ContractViolation(
                "FUTURE_FIT_CUTOFF",
                f"fit cutoff {fit.fit_cutoff_epoch} > cycle cutoff "
                f"{cycle.information_cutoff_epoch}",
            )
        if (
            fit.artifact_available_epoch is not None
            and fit.artifact_available_epoch > cycle.information_cutoff_epoch
        ):
            raise ContractViolation(
                "FUTURE_FIT_CUTOFF",
                f"artifact available {fit.artifact_available_epoch} > cycle cutoff "
                f"{cycle.information_cutoff_epoch}",
            )
        _require_int(origin_epoch, "origin_epoch", min_value=0)
        baseline = _require_finite(baseline_p50_bps, "baseline_p50_bps")
        baseline_sigma = _require_finite(
            baseline_sigma_bps, "baseline_sigma_bps"
        )
        if baseline_sigma < 0.0:
            raise ValueError("baseline_sigma_bps must be >= 0")
        scale = _require_finite(time_scale_factor, "time_scale_factor")
        if scale <= 0.0:
            raise ValueError("time_scale_factor must be > 0")
        _validate_deletion_mode(deletion_mode)
        removed = tuple(str(item) for item in removals)
        if removed and deletion_mode is None:
            raise ContractViolation(
                "DELETION_MODE_REQUIRED", "removals require an explicit deletion_mode"
            )
        if not isinstance(specialist_signals, Mapping):
            raise TypeError("specialist_signals must be a mapping")
        if authorized is not None and not isinstance(authorized, Mapping):
            raise TypeError("authorized must be a mapping or None")
        signals: dict[str, float | None] = {}
        for name, value in specialist_signals.items():
            if value is None:
                signals[str(name)] = None
            else:
                signals[str(name)] = _require_finite(
                    value, f"specialist_signals[{name}]"
                )
        authorized_map: dict[str, bool] = {}
        for name, flag in (authorized or {}).items():
            # ``P1-09``: string/int truthiness must never authorize authority.
            if not isinstance(flag, bool):
                raise TypeError(f"authorized[{name!r}] must be a bool")
            authorized_map[str(name)] = flag
        all_names = sorted(
            set(fit.centering_medians)
            | set(fit.specialist_meta)
            | set(signals)
            | set(authorized_map)
        )
        family = set(removed)
        for name in removed:
            spec = fit.specialist_meta.get(name)
            if spec is not None:
                family.update(spec.downstream_ids)
        member_cluster: dict[str, str] = {
            member: cluster.cluster_id
            for cluster in fit.clusters
            for member in cluster.member_names
        }
        known_fitted = set(member_cluster)
        cluster_removed: set[str] = set()
        if deletion_mode == DELETE_FAMILY_AND_DESCENDANTS:
            # Clones share the same family evidence: deleting any member deletes
            # the whole equivalence cluster, so clone count cannot change it.
            for cluster in fit.clusters:
                if any(member in family for member in cluster.member_names):
                    cluster_removed.add(cluster.cluster_id)
        effective: dict[str, float | None] = {}
        is_authorized: dict[str, bool] = {}
        disabled_residual: set[str] = set()
        for name in all_names:
            value = signals.get(name)
            if authorized is None:
                # No explicit map: only genuinely fitted specialists may carry
                # authority; an unknown injected name like ``alien`` is inert.
                allowed = name in known_fitted
            else:
                # Deny by default: omission revokes authority.
                allowed = authorized_map.get(name, False)
            if deletion_mode == DELETE_FAMILY_AND_DESCENDANTS and (
                name in family or member_cluster.get(name) in cluster_removed
            ):
                allowed = False
                value = None
            elif deletion_mode == DISABLE_FINAL_RESIDUAL_ONLY and name in removed:
                disabled_residual.add(name)
                value = 0.0
            effective[name] = value
            is_authorized[name] = allowed

        def _cluster_values(
            cluster: ClusterSpec,
            *,
            zero_member: str | None = None,
            force_zero: bool = False,
        ) -> list[float]:
            if force_zero:
                return []
            values: list[float] = []
            for member in cluster.member_names:
                value = effective.get(member)
                if not is_authorized.get(member, True) or value is None:
                    continue
                if zero_member is not None and member == zero_member:
                    values.append(0.0)
                    continue
                values.append(value)
            return values

        def _residual(
            *,
            skip_cluster: str | None = None,
            zero_member: str | None = None,
        ) -> float:
            total = 0.0
            for cluster, weight in zip(fit.clusters, fit.weights):
                if skip_cluster is not None and cluster.cluster_id == skip_cluster:
                    continue
                values = _cluster_values(cluster, zero_member=zero_member)
                if values:
                    total += weight * _mean(values)
            return _clip(total, *fit.clip_bounds)

        cluster_contributions: dict[str, float] = {}
        availability_fallbacks: list[str] = []
        for cluster, weight in zip(fit.clusters, fit.weights):
            values = _cluster_values(cluster)
            if values:
                cluster_contributions[cluster.cluster_id] = weight * _mean(values)
            else:
                cluster_contributions[cluster.cluster_id] = 0.0
                availability_fallbacks.append(cluster.cluster_id)
        residual_sum = _clip(
            math.fsum(cluster_contributions.values()), *fit.clip_bounds
        )
        voting_specs = [
            fit.specialist_meta.get(name, _default_spec(name))
            for name in all_names
        ]
        # ``P1-09``: authority covers any authorized fitted numeric specialist
        # (including a time specialist); the directional vote stays non-time.
        authority_count = sum(
            1
            for spec in voting_specs
            if spec.name in known_fitted
            and is_authorized.get(spec.name, False)
            and effective.get(spec.name) is not None
            and spec.name not in disabled_residual
        )
        zero_authority = authority_count == 0
        if zero_authority:
            # Restore the exact baseline: no residual intercept, no scale
            # inflation and no fitted sigma may survive zero authority.
            residual_sum = 0.0
            c_d = 0.0
            p50 = baseline
            sigma = baseline_sigma
        else:
            c_d = fit.residual_intercept_bps
            p50 = _clip(baseline + residual_sum + c_d, *fit.clip_bounds)
            sigma = _clip(
                max(
                    baseline_sigma,
                    fit.residual_sigma_bps,
                    baseline_sigma * scale,
                ),
                fit.min_sigma_bps,
                120.0,
            )
        voting_contributions = []
        for cluster, contribution in zip(fit.clusters, cluster_contributions.values()):
            if cluster.cluster_id in availability_fallbacks:
                continue
            cluster_specs = [
                fit.specialist_meta.get(member, _default_spec(member))
                for member in cluster.member_names
            ]
            if any(
                spec.participates_in_directional_vote
                and not spec.is_time
                and is_authorized.get(spec.name, True)
                and effective.get(spec.name) is not None
                and spec.name not in disabled_residual
                for spec in cluster_specs
            ):
                voting_contributions.append(contribution)
        votes = len(voting_contributions)
        directional_vote_count = votes
        agreement = (
            abs(
                math.fsum(
                    0.0
                    if abs(value) <= 1e-12
                    else (1.0 if value > 0 else -1.0)
                    for value in voting_contributions
                )
            )
            / votes
            if votes
            else 0.0
        )
        confidence = _clip(
            0.5
            + 0.25 * agreement
            + 0.05 * min(1.0, votes / 3.0)
            - 0.005 * max(0.0, sigma - 10.0),
            0.05,
            0.95,
        )
        shift = p50 - baseline
        if zero_authority:
            routing = ROUTING_ABSTAIN
        elif (sigma > 45.0 and abs(shift) < 8.0) or (
            agreement < 0.5 and abs(shift) < 3.0
        ):
            routing = ROUTING_ABSTAIN
        elif shift >= 2.0:
            routing = ROUTING_UP
        elif shift <= -2.0:
            routing = ROUTING_DOWN
        else:
            routing = ROUTING_RANGE

        specialist_rows: list[SpecialistAttribution] = []
        cluster_membership: dict[str, tuple[str, ...]] = {}
        evidence: list[str] = []
        causes: set[str] = set()
        for name in all_names:
            spec = fit.specialist_meta.get(name, _default_spec(name))
            cluster = fit.cluster_for(name)
            weight = fit.cluster_weight(cluster.cluster_id) if cluster else 0.0
            raw = signals.get(name)
            centered = (
                None
                if raw is None
                else raw - fit.centering_medians.get(name, 0.0)
            )
            valid_members: list[float] = []
            if cluster is not None:
                cluster_membership[cluster.cluster_id] = cluster.member_names
                valid_members = _cluster_values(cluster)
            consumed = 0.0
            if (
                cluster is not None
                and is_authorized.get(name, True)
                and effective.get(name) is not None
                and valid_members
            ):
                consumed = (
                    weight
                    * float(effective.get(name) or 0.0)
                    / len(valid_members)
                )
            base_residual = 0.0 if zero_authority else residual_sum
            if cluster is None or zero_authority:
                delete_delta = 0.0
                disable_delta = 0.0
            else:
                delete_delta = base_residual - _residual(
                    skip_cluster=cluster.cluster_id
                )
                disable_delta = base_residual - _residual(zero_member=name)
            if is_authorized.get(name, True):
                evidence.extend(spec.evidence_ids)
                causes.update(spec.common_cause_ids)
            specialist_rows.append(
                SpecialistAttribution(
                    name=name,
                    raw_signal=raw,
                    centered_signal=centered,
                    cluster_id=cluster.cluster_id if cluster else None,
                    cluster_weight=weight,
                    consumed_contribution=consumed,
                    authorized=is_authorized.get(name, True),
                    available=raw is not None,
                    availability_fallback=not fit.fallback_masks.get(name, True),
                    is_time=spec.is_time,
                    participates_in_directional_vote=(
                        spec.participates_in_directional_vote
                    ),
                    counterfactual_deltas={
                        DELETE_FAMILY_AND_DESCENDANTS: delete_delta,
                        DISABLE_FINAL_RESIDUAL_ONLY: disable_delta,
                    },
                )
            )
        attribution = CombinerAttribution(
            desk=self.desk,
            specialists=tuple(specialist_rows),
            cluster_membership=cluster_membership,
            availability_fallbacks=tuple(availability_fallbacks),
            deleted_specialists=tuple(sorted(removed)),
            deletion_mode=deletion_mode,
            time_scale_factor=scale,
        )
        state, mask = _three_venue_state(decision.origin_close_epoch)
        target = DESK_TARGETS[self.desk]
        quantiles = {
            "P10": p50 + QUANTILE_SCALE[0][1] * sigma,
            "P25": p50 + QUANTILE_SCALE[1][1] * sigma,
            "P50": p50,
            "P75": p50 + QUANTILE_SCALE[2][1] * sigma,
            "P90": p50 + QUANTILE_SCALE[3][1] * sigma,
        }
        validate_quantiles(quantiles)
        support_value = fit.training_rows if support is None else max(0, int(support))
        message = PodMessage(
            artifact_id=(
                f"{self.desk}:oof:{decision.decision_id}:{fit.model_version}"
            ),
            cycle_id=decision.cycle_id,
            decision_id=decision.decision_id,
            authority_key=AuthorityKey(
                source=self.desk,
                variant="oof_combiner",
                model_version=fit.model_version,
                feature_version="stage2-oof-1",
                output_kind="FULL_DISTRIBUTION",
                target=target,
                horizon=str(decision.horizon_minutes),
                three_venue_state=state,
                availability_mask=mask,
                policy_version="v32-stage2-1",
            ),
            emitted_epoch=decision.origin_close_epoch,
            first_readable_epoch=decision.origin_close_epoch,
            expiry_epoch=decision.decision_deadline_epoch,
            model_available=True,
            units="bps",
            validity=VALID_VALIDITY,
            support=support_value,
            output_kind="FULL_DISTRIBUTION",
            target=target,
            predicts_abshodeh_return=False,
            capabilities=resolve_capability_grant(
                ("center", "scale"), declared_capabilities=("center", "scale")
            ),
            quantiles_bps=quantiles,
            evidence_ids=tuple(sorted(set(evidence))),
            common_cause_ids=tuple(sorted(causes)),
        )
        return CombinerResult(
            desk=self.desk,
            message=message,
            p50_bps=p50,
            sigma_bps=sigma,
            confidence=confidence,
            routing=routing,
            baseline_used=BASELINE_VARIANTS[self.desk],
            baseline_p50_bps=baseline,
            residual_sum_bps=residual_sum,
            c_d_bps=c_d,
            authority_count=authority_count,
            directional_vote_count=directional_vote_count,
            time_scale_factor=scale,
            attribution=attribution,
        )









