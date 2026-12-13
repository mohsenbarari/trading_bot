"""Stage 4 soft-shrinkage memory, staged calibration and watchdogs.

Pure Python standard library only.  Three independent capabilities live here:

* :class:`CanonicalMemoryEngine` -- causal, exact-settlement paired memory with
  explicit zero-support disabling, a prospective shadow-recovery gate and
  non-bypassable integrity/policy halts (a positive ``soft_floor`` never
  overrides a halt).
* :class:`StagedSessionCalibrator` -- session-count gated ``40``/``120`` staged
  calibration with an ``86400s`` embargo floor.  Stage 0 is bit-for-bit
  identity; Stage 1 bounds a global scale ``>= 1.0`` around a preserved ``P50``;
  Stage 2 adds regime-conditional ordered quantile recalibration.
* :class:`RegimeDispersionContext` and :class:`WatchdogEscalationEngine` -- a
  context-only diagnostic and a watchdog that may raise passive alerts / review
  escalation / integrity halts but can never attach a numeric quantile shift.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import math
from types import MappingProxyType
from typing import Any

from .arb_4b import PASSIVE_FAMILY_ID, PASSIVE_FAMILY_MEMBERS
from .contracts import (
    AuthorityKey,
    CapabilityGrant,
    ContractViolation,
    CycleSnapshot,
    DecisionSpec,
    PodMessage,
    QUANTILE_KEYS,
    resolve_capability_grant,
    validate_quantiles,
)

MEMORY_CHANNELS = ("slow", "fast", "clock")
SETTLEMENT_STATUS_EXACT = "EXACT"

STATUS_ACTIVE = "ACTIVE"
STATUS_ACTIVE_RECOVERED = "ACTIVE_RECOVERED"
STATUS_DISABLED_INSUFFICIENT = "DISABLED_INSUFFICIENT_SUPPORT"
STATUS_PAUSED = "PAUSED_DEGRADED"
STATUS_HALTED_INTEGRITY = "HALTED_INTEGRITY"
STATUS_HALTED_POLICY = "HALTED_POLICY"
STATUS_DISABLED = "DISABLED"

MEMORY_REQUIRED_PERMISSION = "center"
SCALE_REQUIRED_PERMISSION = "scale"
# ``CONTEXT``/``WATCHDOG`` are policy-only: they must never carry a numeric
# capability that could replace or shift a factor distribution.
POLICY_ONLY_PERMISSION = "decision_policy"

MIN_CALIBRATION_EMBARGO_SECONDS = 86400
STAGE1_MIN_SESSIONS = 40
STAGE2_MIN_SESSIONS = 120

CALIBRATION_STAGE_0 = "STAGE_0_IDENTITY_ONLY"
CALIBRATION_STAGE_1 = "STAGE_1_GLOBAL_SCALE"
CALIBRATION_STAGE_2 = "STAGE_2_REGIME_CONDITIONAL"
CALIBRATION_STAGE_DISABLED = "DISABLED_IDENTITY"
CALIBRATION_STAGES = (
    CALIBRATION_STAGE_0,
    CALIBRATION_STAGE_1,
    CALIBRATION_STAGE_2,
    CALIBRATION_STAGE_DISABLED,
)

WATCHDOG_OK = "WATCHDOG_OK"
WATCHDOG_ALERT_PASSIVE = "WATCHDOG_ALERT_PASSIVE"
WATCHDOG_ESCALATE_REVIEW = "WATCHDOG_ESCALATE_REVIEW"
WATCHDOG_HALT_INTEGRITY = "WATCHDOG_HALT_INTEGRITY"
WATCHDOG_STATES = (
    WATCHDOG_OK,
    WATCHDOG_ALERT_PASSIVE,
    WATCHDOG_ESCALATE_REVIEW,
    WATCHDOG_HALT_INTEGRITY,
)

CONTEXT_OUTPUT_KIND = "CONTEXT"
WATCHDOG_OUTPUT_KIND = "WATCHDOG"
POLICY_VERSION = "policy-v32-stage4"


def _require_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    return value


def _require_finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def _require_nonnegative(value: Any, name: str) -> float:
    result = _require_finite(value, name)
    if result < 0.0:
        raise ValueError(f"{name} must be >= 0")
    return result


def _mean(values: Sequence[float]) -> float:
    if not values:
        raise ValueError("mean of empty sequence")
    return math.fsum(values) / float(len(values))


def _quantile(values: Sequence[float], q: float) -> float:
    if not 0.0 <= q <= 1.0:
        raise ValueError("quantile q must be within [0, 1]")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    lower = int(math.floor(position))
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def _quantiles(values: Sequence[float]) -> Mapping[str, float]:
    mapping = {
        "P10": _quantile(values, 0.10),
        "P25": _quantile(values, 0.25),
        "P50": _quantile(values, 0.50),
        "P75": _quantile(values, 0.75),
        "P90": _quantile(values, 0.90),
    }
    previous = -math.inf
    ordered: dict[str, float] = {}
    for key in QUANTILE_KEYS:
        value = max(mapping[key], previous)
        ordered[key] = value
        previous = value
    return MappingProxyType(ordered)


@dataclass(frozen=True)
class PairedSettledOutcome:
    """One causally settled paired candidate/control outcome."""

    outcome_id: str
    channel: str
    origin_close_epoch: int
    target_close_epoch: int
    label_available_epoch: int
    settlement_status: str
    exact_eligible: bool
    tehran_session_id: str
    event_cluster_id: str
    candidate_loss: float
    control_loss: float
    raw_signal_bps: float

    def __post_init__(self) -> None:
        if not isinstance(self.outcome_id, str) or not self.outcome_id:
            raise ValueError("outcome_id must be a non-empty string")
        if self.channel not in MEMORY_CHANNELS:
            raise ValueError(f"channel must be one of {MEMORY_CHANNELS}")
        _require_int(self.origin_close_epoch, "origin_close_epoch", min_value=0)
        _require_int(self.target_close_epoch, "target_close_epoch", min_value=0)
        _require_int(self.label_available_epoch, "label_available_epoch", min_value=0)
        if not isinstance(self.settlement_status, str) or not self.settlement_status:
            raise ValueError("settlement_status must be a non-empty string")
        if not isinstance(self.exact_eligible, bool):
            raise TypeError("exact_eligible must be a bool")
        for name in ("tehran_session_id", "event_cluster_id"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise ValueError(f"{name} must be a non-empty string")
        for name in ("candidate_loss", "control_loss", "raw_signal_bps"):
            object.__setattr__(
                self, name, _require_finite(getattr(self, name), name)
            )

    @property
    def paired_improvement(self) -> float:
        """Positive when the candidate beats the matched control."""
        return self.control_loss - self.candidate_loss


@dataclass(frozen=True)
class MemoryDecision:
    """One channel's frozen memory state for a cutoff epoch."""

    channel: str
    enabled: bool
    reliability_weight: float
    status: str
    n_pairs: int
    independent_sessions: int
    event_clusters: int
    mean_lift: float
    mean_raw_signal_bps: float
    paused_at_epoch: int | None
    entered_pause: bool
    recovery_pairs: int

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise TypeError("enabled must be a bool")
        weight = _require_finite(self.reliability_weight, "reliability_weight")
        if not 0.0 <= weight <= 1.0:
            raise ValueError("reliability_weight must be within [0, 1]")
        object.__setattr__(self, "reliability_weight", weight)
        for name in (
            "n_pairs",
            "independent_sessions",
            "event_clusters",
            "recovery_pairs",
        ):
            _require_int(getattr(self, name), name, min_value=0)
        object.__setattr__(self, "mean_lift", _require_finite(self.mean_lift, "mean_lift"))
        object.__setattr__(
            self,
            "mean_raw_signal_bps",
            _require_finite(self.mean_raw_signal_bps, "mean_raw_signal_bps"),
        )
        if self.paused_at_epoch is not None:
            _require_int(self.paused_at_epoch, "paused_at_epoch", min_value=0)
        if not isinstance(self.entered_pause, bool):
            raise TypeError("entered_pause must be a bool")

class CanonicalMemoryEngine:
    """Causal soft-shrinkage memory with hard halts and shadow recovery."""

    def __init__(
        self,
        *,
        min_pairs: int = 20,
        min_sessions: int = 10,
        degrade_threshold: float = -5.0,
        recovery_min_pairs: int = 10,
        soft_floor: float = 0.0,
        enabled: bool = True,
        data_integrity_halt: bool = False,
        policy_halt: bool = False,
        capabilities: CapabilityGrant | None = None,
        required_permission: str = MEMORY_REQUIRED_PERMISSION,
    ) -> None:
        _require_int(min_pairs, "min_pairs", min_value=1)
        _require_int(min_sessions, "min_sessions", min_value=1)
        _require_int(recovery_min_pairs, "recovery_min_pairs", min_value=1)
        self.min_pairs = min_pairs
        self.min_sessions = min_sessions
        self.degrade_threshold = _require_finite(
            degrade_threshold, "degrade_threshold"
        )
        self.recovery_min_pairs = recovery_min_pairs
        floor = _require_nonnegative(soft_floor, "soft_floor")
        if floor > 1.0:
            raise ValueError("soft_floor must be within [0, 1]")
        self.soft_floor = floor
        for name, value in (
            ("enabled", enabled),
            ("data_integrity_halt", data_integrity_halt),
            ("policy_halt", policy_halt),
        ):
            if not isinstance(value, bool):
                raise TypeError(f"{name} must be a bool")
        self.enabled = enabled
        self.data_integrity_halt = data_integrity_halt
        self.policy_halt = policy_halt
        if capabilities is None:
            capabilities = resolve_capability_grant((), declared_capabilities=())
        if not isinstance(capabilities, CapabilityGrant):
            raise TypeError("capabilities must be a CapabilityGrant")
        self.capabilities = capabilities
        self.required_permission = required_permission
        self._paused_at_by_channel: dict[str, int] = {}

    @property
    def paused_at_epoch(self) -> int | None:
        if not self._paused_at_by_channel:
            return None
        return max(self._paused_at_by_channel.values())

    def force_pause(self, paused_at_epoch: int, channel: str | None = None) -> None:
        epoch = _require_int(paused_at_epoch, "paused_at_epoch", min_value=0)
        key = channel or "all"
        self._paused_at_by_channel[key] = epoch

    def clear_pause(self, channel: str | None = None) -> None:
        if channel is None:
            self._paused_at_by_channel.clear()
        else:
            self._paused_at_by_channel.pop(channel, None)

    def _support_weight(self, n_pairs: int) -> float:
        base = min(1.0, n_pairs / float(2 * self.min_pairs))
        return max(self.soft_floor, base)

    @staticmethod
    def _eligible_outcomes(
        outcomes: Iterable[PairedSettledOutcome],
        cutoff_epoch: int,
        *,
        strict: bool,
    ) -> tuple[PairedSettledOutcome, ...]:
        eligible: list[PairedSettledOutcome] = []
        unique: dict[str, PairedSettledOutcome] = {}
        for row in tuple(outcomes):
            if not isinstance(row, PairedSettledOutcome):
                raise TypeError("outcomes must be PairedSettledOutcome instances")
            ok = (
                row.settlement_status == SETTLEMENT_STATUS_EXACT
                and row.exact_eligible
                and row.target_close_epoch <= cutoff_epoch
                and row.label_available_epoch <= cutoff_epoch
            )
            if not ok:
                if strict:
                    raise ContractViolation(
                        "UNSETTLED_OR_FUTURE_MEMORY_INPUT",
                        f"{row.outcome_id}: status={row.settlement_status} "
                        f"exact_eligible={row.exact_eligible} "
                        f"target={row.target_close_epoch} label={row.label_available_epoch} "
                        f"cutoff={cutoff_epoch}",
                    )
                continue
            # ``P1-20``: one outcome id is one observation.  An identical
            # duplicate collapses; a conflicting duplicate is a data integrity
            # failure (or dropped when the caller explicitly asks for leniency).
            existing = unique.get(row.outcome_id)
            if existing is not None:
                if existing == row:
                    continue
                if strict:
                    raise ContractViolation(
                        "CONFLICTING_MEMORY_OUTCOME",
                        f"outcome {row.outcome_id!r} has conflicting duplicate rows",
                    )
                continue
            unique[row.outcome_id] = row
            eligible.append(row)
        return tuple(eligible)

    def evaluate(
        self,
        outcomes: Iterable[PairedSettledOutcome],
        *,
        cutoff_epoch: int,
        channel: str | None = None,
        strict: bool = True,
        paused_at_epoch: int | None = None,
    ) -> MemoryDecision:
        _require_int(cutoff_epoch, "cutoff_epoch", min_value=0)
        if channel is not None and channel not in MEMORY_CHANNELS:
            raise ValueError(f"channel must be one of {MEMORY_CHANNELS}")
        if paused_at_epoch is not None:
            _require_int(paused_at_epoch, "paused_at_epoch", min_value=0)
        eligible = self._eligible_outcomes(outcomes, cutoff_epoch, strict=strict)
        if channel is not None:
            eligible = tuple(row for row in eligible if row.channel == channel)
        n_pairs = len(eligible)
        independent_sessions = len({row.tehran_session_id for row in eligible})
        event_clusters = len({row.event_cluster_id for row in eligible})
        mean_lift = (
            _mean([row.paired_improvement for row in eligible]) if eligible else 0.0
        )
        mean_signal = (
            _mean([row.raw_signal_bps for row in eligible]) if eligible else 0.0
        )
        channel_label = channel or "all"

        def blocked(status: str) -> MemoryDecision:
            return MemoryDecision(
                channel=channel_label,
                enabled=False,
                reliability_weight=0.0,
                status=status,
                n_pairs=n_pairs,
                independent_sessions=independent_sessions,
                event_clusters=event_clusters,
                mean_lift=mean_lift,
                mean_raw_signal_bps=mean_signal,
                paused_at_epoch=self._paused_at_by_channel.get(channel_label),
                entered_pause=False,
                recovery_pairs=0,
            )

        # Halt precedence is absolute: a positive soft floor never bypasses it.
        if not self.enabled:
            return blocked(STATUS_DISABLED)
        if self.data_integrity_halt:
            return blocked(STATUS_HALTED_INTEGRITY)
        if self.policy_halt:
            return blocked(STATUS_HALTED_POLICY)
        if not self.capabilities.has(self.required_permission):
            return blocked(STATUS_DISABLED)

        active_pause = (
            paused_at_epoch
            if paused_at_epoch is not None
            else max(
                (
                    value
                    for value in (
                        self._paused_at_by_channel.get("all"),
                        self._paused_at_by_channel.get(channel_label),
                    )
                    if value is not None
                ),
                default=None,
            )
        )
        if active_pause is not None:
            post = tuple(
                row
                for row in eligible
                if row.target_close_epoch > active_pause
                and row.label_available_epoch > active_pause
            )
            post_pairs = len(post)
            post_lift = _mean([row.paired_improvement for row in post]) if post else 0.0
            post_sessions = len({row.tehran_session_id for row in post})
            if (
                post_pairs >= self.recovery_min_pairs
                and post_lift > 0.0
                and post_sessions >= min(self.min_sessions, 2)
            ):
                # A single-channel evaluation must never clear the global
                # ``all`` pause; only the channel's own pause is released.
                self._paused_at_by_channel.pop(channel_label, None)
                return MemoryDecision(
                    channel=channel_label,
                    enabled=True,
                    reliability_weight=self._support_weight(post_pairs),
                    status=STATUS_ACTIVE_RECOVERED,
                    n_pairs=n_pairs,
                    independent_sessions=independent_sessions,
                    event_clusters=event_clusters,
                    mean_lift=mean_lift,
                    mean_raw_signal_bps=mean_signal,
                    paused_at_epoch=None,
                    entered_pause=False,
                    recovery_pairs=post_pairs,
                )
            return MemoryDecision(
                channel=channel_label,
                enabled=False,
                reliability_weight=0.0,
                status=STATUS_PAUSED,
                n_pairs=n_pairs,
                independent_sessions=independent_sessions,
                event_clusters=event_clusters,
                mean_lift=mean_lift,
                mean_raw_signal_bps=mean_signal,
                paused_at_epoch=active_pause,
                entered_pause=False,
                recovery_pairs=post_pairs,
            )

        if (
            n_pairs == 0
            or n_pairs < self.min_pairs
            or independent_sessions < self.min_sessions
        ):
            return blocked(STATUS_DISABLED_INSUFFICIENT)
        if mean_lift < self.degrade_threshold:
            self._paused_at_by_channel[channel_label] = cutoff_epoch
            return MemoryDecision(
                channel=channel_label,
                enabled=False,
                reliability_weight=0.0,
                status=STATUS_PAUSED,
                n_pairs=n_pairs,
                independent_sessions=independent_sessions,
                event_clusters=event_clusters,
                mean_lift=mean_lift,
                mean_raw_signal_bps=mean_signal,
                paused_at_epoch=cutoff_epoch,
                entered_pause=True,
                recovery_pairs=0,
            )
        return MemoryDecision(
            channel=channel_label,
            enabled=True,
            reliability_weight=self._support_weight(n_pairs),
            status=STATUS_ACTIVE,
            n_pairs=n_pairs,
            independent_sessions=independent_sessions,
            event_clusters=event_clusters,
            mean_lift=mean_lift,
            mean_raw_signal_bps=mean_signal,
            paused_at_epoch=None,
            entered_pause=False,
            recovery_pairs=0,
        )

@dataclass(frozen=True)
class CalibrationRow:
    """One out-of-fold calibration residual row."""

    row_id: str
    horizon_minutes: int
    venue_state: str
    regime: str
    tehran_session_id: str
    target_close_epoch: int
    label_available_epoch: int
    predicted_bps: float
    realized_bps: float

    def __post_init__(self) -> None:
        if not isinstance(self.row_id, str) or not self.row_id:
            raise ValueError("row_id must be a non-empty string")
        _require_int(self.horizon_minutes, "horizon_minutes", min_value=0)
        for name in ("venue_state", "regime", "tehran_session_id"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise ValueError(f"{name} must be a non-empty string")
        _require_int(self.target_close_epoch, "target_close_epoch", min_value=0)
        _require_int(self.label_available_epoch, "label_available_epoch", min_value=0)
        object.__setattr__(
            self, "predicted_bps", _require_finite(self.predicted_bps, "predicted_bps")
        )
        object.__setattr__(
            self, "realized_bps", _require_finite(self.realized_bps, "realized_bps")
        )

    @property
    def residual_bps(self) -> float:
        return self.realized_bps - self.predicted_bps


CALIBRATION_GROUP_KEY = "(horizon_minutes, venue_state, regime)"


@dataclass(frozen=True)
class FrozenCalibrationFit:
    """Immutable staged-calibration fit over causally eligible OOF rows."""

    fit_cutoff_epoch: int
    embargo_seconds: int
    global_scale: float
    floor_sigma_bps: float
    group_sessions: Mapping[tuple[int, str, str], int]
    group_residual_quantiles: Mapping[tuple[int, str, str], Mapping[str, float]]
    n_rows: int
    n_sessions: int

    def sessions_for(self, key: tuple[int, str, str]) -> int:
        return int(self.group_sessions.get(key, 0))

    def residual_quantiles_for(
        self, key: tuple[int, str, str]
    ) -> Mapping[str, float] | None:
        return self.group_residual_quantiles.get(key)


@dataclass(frozen=True)
class CalibrationResult:
    """One calibration application with its explicit stage provenance."""

    stage: str
    session_count: int
    scale: float
    quantiles_bps: Mapping[str, float]
    enabled: bool

    def __post_init__(self) -> None:
        if self.stage not in CALIBRATION_STAGES:
            raise ValueError(f"unknown calibration stage {self.stage!r}")
        _require_int(self.session_count, "session_count", min_value=0)
        scale = _require_finite(self.scale, "scale")
        if scale < 1.0:
            raise ValueError("calibration scale must never shrink below 1.0")
        object.__setattr__(self, "scale", scale)
        if not isinstance(self.enabled, bool):
            raise TypeError("enabled must be a bool")
        validated = validate_quantiles(self.quantiles_bps)
        if validated is None:
            raise ValueError("calibration result requires quantiles")
        object.__setattr__(self, "quantiles_bps", validated)


class StagedSessionCalibrator:
    """Session-count gated ``40``/``120`` staged calibration."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        capabilities: CapabilityGrant | None = None,
        required_permission: str = SCALE_REQUIRED_PERMISSION,
        floor_sigma_bps: float = 1.0,
        max_scale: float = 4.0,
    ) -> None:
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a bool")
        self.enabled = enabled
        if capabilities is None:
            capabilities = resolve_capability_grant((), declared_capabilities=())
        if not isinstance(capabilities, CapabilityGrant):
            raise TypeError("capabilities must be a CapabilityGrant")
        self.capabilities = capabilities
        self.required_permission = required_permission
        self.floor_sigma_bps = _require_finite(floor_sigma_bps, "floor_sigma_bps")
        if self.floor_sigma_bps <= 0.0:
            raise ValueError("floor_sigma_bps must be > 0")
        max_scale_value = _require_finite(max_scale, "max_scale")
        if max_scale_value < 1.0:
            raise ValueError("max_scale must be >= 1.0")
        self.max_scale = max_scale_value

    @property
    def is_authorized(self) -> bool:
        return self.enabled and self.capabilities.has(self.required_permission)

    def fit(
        self,
        rows: Iterable[CalibrationRow],
        *,
        fit_cutoff_epoch: int,
        embargo_seconds: int = MIN_CALIBRATION_EMBARGO_SECONDS,
    ) -> FrozenCalibrationFit:
        _require_int(fit_cutoff_epoch, "fit_cutoff_epoch", min_value=0)
        _require_int(embargo_seconds, "embargo_seconds", min_value=0)
        if embargo_seconds < MIN_CALIBRATION_EMBARGO_SECONDS:
            raise ContractViolation(
                "EMBARGO_TOO_SHORT",
                f"embargo {embargo_seconds} < {MIN_CALIBRATION_EMBARGO_SECONDS}",
            )
        cutoff = fit_cutoff_epoch - embargo_seconds
        groups: dict[tuple[int, str, str], list[CalibrationRow]] = {}
        residuals: list[float] = []
        sessions: set[str] = set()
        eligible_rows = 0
        unique_rows: dict[str, CalibrationRow] = {}
        for row in tuple(rows):
            if not isinstance(row, CalibrationRow):
                raise TypeError("rows must be CalibrationRow instances")
            # ``P1-21``: one ``row_id`` is one OOF observation.
            existing = unique_rows.get(row.row_id)
            if existing is not None:
                if existing == row:
                    continue
                raise ContractViolation(
                    "CONFLICTING_CALIBRATION_ROW",
                    f"row {row.row_id!r} has conflicting duplicate rows",
                )
            unique_rows[row.row_id] = row
        for row in unique_rows.values():
            if (
                row.target_close_epoch > cutoff
                or row.label_available_epoch > cutoff
            ):
                continue
            eligible_rows += 1
            residuals.append(row.residual_bps)
            sessions.add(row.tehran_session_id)
            key = (row.horizon_minutes, row.venue_state, row.regime)
            groups.setdefault(key, []).append(row)

        rms = (
            math.sqrt(math.fsum(value * value for value in residuals) / len(residuals))
            if residuals
            else 0.0
        )
        global_scale = max(1.0, min(self.max_scale, rms / self.floor_sigma_bps))
        group_sessions = {
            key: len({row.tehran_session_id for row in group})
            for key, group in groups.items()
        }
        group_quantiles = {
            key: _quantiles([row.residual_bps for row in group])
            for key, group in groups.items()
        }
        return FrozenCalibrationFit(
            fit_cutoff_epoch=fit_cutoff_epoch,
            embargo_seconds=embargo_seconds,
            global_scale=global_scale,
            floor_sigma_bps=self.floor_sigma_bps,
            group_sessions=MappingProxyType(dict(sorted(group_sessions.items()))),
            group_residual_quantiles=MappingProxyType(
                dict(sorted(group_quantiles.items()))
            ),
            n_rows=eligible_rows,
            n_sessions=len(sessions),
        )

    def calibrate(
        self,
        quantiles_bps: Mapping[str, float],
        *,
        fit: FrozenCalibrationFit,
        horizon_minutes: int,
        venue_state: str,
        regime: str,
        origin_epoch: int | None = None,
    ) -> CalibrationResult:
        validated = validate_quantiles(quantiles_bps)
        if validated is None:
            raise ContractViolation("MISSING_QUANTILES", "calibration needs quantiles")
        if not isinstance(fit, FrozenCalibrationFit):
            raise TypeError("fit must be a FrozenCalibrationFit")
        _require_int(horizon_minutes, "horizon_minutes", min_value=0)
        for name, value in (("venue_state", venue_state), ("regime", regime)):
            if not isinstance(value, str) or not value:
                raise ValueError(f"{name} must be a non-empty string")
        if origin_epoch is not None:
            _require_int(origin_epoch, "origin_epoch", min_value=0)
            # ``P1-21``: a calibration fit may never postdate the origin.
            if fit.fit_cutoff_epoch > origin_epoch:
                raise ContractViolation(
                    "FUTURE_CALIBRATION_FIT",
                    f"fit cutoff {fit.fit_cutoff_epoch} > origin {origin_epoch}",
                )
        identity = MappingProxyType(dict(validated))
        if not self.is_authorized:
            return CalibrationResult(
                stage=CALIBRATION_STAGE_DISABLED,
                session_count=0,
                scale=1.0,
                quantiles_bps=identity,
                enabled=False,
            )
        key = (horizon_minutes, venue_state, regime)
        sessions = fit.sessions_for(key)
        if sessions < STAGE1_MIN_SESSIONS:
            # Even 500 bars across 15 sessions stay bit-for-bit identity.
            return CalibrationResult(
                stage=CALIBRATION_STAGE_0,
                session_count=sessions,
                scale=1.0,
                quantiles_bps=identity,
                enabled=True,
            )
        center = float(validated["P50"])
        # ``P1-21``: the left and right protective tails are independent; a
        # symmetric floor could let one side shrink after the other is fixed.
        left_90_floor = max(
            fit.floor_sigma_bps, center - float(validated["P10"])
        )
        right_90_floor = max(
            fit.floor_sigma_bps, float(validated["P90"]) - center
        )
        left_25_floor = max(0.0, center - float(validated["P25"]))
        right_75_floor = max(0.0, float(validated["P75"]) - center)
        if sessions < STAGE2_MIN_SESSIONS:
            scale = max(1.0, fit.global_scale)
            scaled = {
                key_name: center + scale * (float(validated[key_name]) - center)
                for key_name in QUANTILE_KEYS
            }
            return CalibrationResult(
                stage=CALIBRATION_STAGE_1,
                session_count=sessions,
                scale=scale,
                quantiles_bps=_enforce_floor_and_order(
                    scaled,
                    center,
                    left_90_floor,
                    right_90_floor,
                    left_25_floor,
                    right_75_floor,
                ),
                enabled=True,
            )
        residual_quantiles = fit.residual_quantiles_for(key) or validated
        residual_center = float(residual_quantiles["P50"])
        scale = max(1.0, fit.global_scale)
        recalibrated = {
            key_name: center
            + scale * (float(residual_quantiles[key_name]) - residual_center)
            for key_name in QUANTILE_KEYS
        }
        return CalibrationResult(
            stage=CALIBRATION_STAGE_2,
            session_count=sessions,
            scale=scale,
            quantiles_bps=_enforce_floor_and_order(
                recalibrated,
                center,
                left_90_floor,
                right_90_floor,
                left_25_floor,
                right_75_floor,
            ),
            enabled=True,
        )


def _enforce_floor_and_order(
    values: Mapping[str, float],
    center: float,
    left_90_floor: float,
    right_90_floor: float,
    left_25_floor: float = 0.0,
    right_75_floor: float = 0.0,
) -> Mapping[str, float]:
    """Preserve ``P50`` and each protective tail floor independently.

    ``P10 <= center - left_90_floor`` and ``P90 >= center + right_90_floor``
    are enforced separately so a widening on one side never hides a collapsed
    tail on the other; interior quantiles keep ``P10 <= P25 <= P50 <= P75 <=
    P90`` exactly.
    """

    p10 = min(float(values["P10"]), center - left_90_floor)
    p25 = min(float(values["P25"]), center, center - left_25_floor)
    p75 = max(float(values["P75"]), center, center + right_75_floor)
    p90 = max(float(values["P90"]), center + right_90_floor)
    # Keep strict ordering even when the pinned median and a floor collide.
    p10 = min(p10, p25)
    p90 = max(p90, p75)
    ordered = {
        "P10": p10,
        "P25": p25,
        "P50": center,
        "P75": p75,
        "P90": p90,
    }
    return validate_quantiles(ordered) or {}


@dataclass(frozen=True)
class RegimeDispersionContext:
    """Context-only regime dispersion diagnostic (zero numeric authority)."""

    regime: str
    n_rows: int
    n_sessions: int
    dispersion_bps: float
    iqr_bps: float
    entropy: float
    output_kind: str = CONTEXT_OUTPUT_KIND
    predicts_abshodeh_return: bool = False
    center_shift_bps: float = 0.0

    def __post_init__(self) -> None:
        for name in ("regime", "output_kind"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise ValueError(f"{name} must be a non-empty string")
        if self.output_kind != CONTEXT_OUTPUT_KIND:
            raise ValueError("regime dispersion is CONTEXT only")
        if self.predicts_abshodeh_return:
            raise ContractViolation(
                "TARGET_ASSERTION", "regime dispersion never predicts Abshodeh"
            )
        if _require_finite(self.center_shift_bps, "center_shift_bps") != 0.0:
            raise ContractViolation(
                "CONTEXT_NUMERIC_SHIFT_FORBIDDEN",
                "regime dispersion cannot shift the center",
            )
        for name in ("n_rows", "n_sessions"):
            _require_int(getattr(self, name), name, min_value=0)
        object.__setattr__(
            self, "dispersion_bps", _require_nonnegative(self.dispersion_bps, "dispersion_bps")
        )
        object.__setattr__(
            self, "iqr_bps", _require_nonnegative(self.iqr_bps, "iqr_bps")
        )
        entropy = _require_finite(self.entropy, "entropy")
        if not 0.0 <= entropy <= 1.0:
            raise ValueError("entropy must be within [0, 1]")
        object.__setattr__(self, "entropy", entropy)

    @classmethod
    def from_rows(
        cls, rows: Iterable[CalibrationRow], *, regime: str
    ) -> "RegimeDispersionContext":
        if not isinstance(regime, str) or not regime:
            raise ValueError("regime must be a non-empty string")
        selected = []
        for row in tuple(rows):
            if not isinstance(row, CalibrationRow):
                raise TypeError("rows must be CalibrationRow instances")
            if row.regime == regime:
                selected.append(row)
        if selected:
            residuals = [row.residual_bps for row in selected]
            center = _mean(residuals)
            variance = math.fsum((v - center) ** 2 for v in residuals) / len(residuals)
            dispersion = math.sqrt(variance)
            q = _quantiles(residuals)
            iqr = float(q["P75"]) - float(q["P25"])
        else:
            dispersion = 0.0
            iqr = 0.0
        return cls(
            regime=regime,
            n_rows=len(selected),
            n_sessions=len({row.tehran_session_id for row in selected}),
            dispersion_bps=dispersion,
            iqr_bps=max(iqr, 0.0),
            entropy=_bucket_entropy(
                [row.residual_bps for row in selected]
            ),
        )


def _bucket_entropy(values: Sequence[float]) -> float:
    if len(values) < 2:
        return 0.0
    ordered = sorted(values)
    lo, hi = ordered[0], ordered[-1]
    if hi - lo <= 0.0:
        return 0.0
    buckets = [0] * 5
    for value in ordered:
        index = int((value - lo) / (hi - lo) * 5.0)
        index = max(0, min(4, index))
        buckets[index] += 1
    total = float(len(ordered))
    entropy = 0.0
    for count in buckets:
        if count:
            p = count / total
            entropy -= p * math.log(p)
    return entropy / math.log(5.0)

@dataclass(frozen=True)
class WatchdogDecision:
    """Watchdog state with a structurally zero numeric quantile authority."""

    state: str
    halt_trading: bool
    escalate_review: bool
    passive_alert: bool
    alerts: tuple[str, ...]
    numeric_shift_bps: float = 0.0
    output_kind: str = WATCHDOG_OUTPUT_KIND
    predicts_abshodeh_return: bool = False

    def __post_init__(self) -> None:
        if self.state not in WATCHDOG_STATES:
            raise ValueError(f"unknown watchdog state {self.state!r}")
        for name in ("halt_trading", "escalate_review", "passive_alert"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be a bool")
        if self.output_kind != WATCHDOG_OUTPUT_KIND:
            raise ValueError("watchdog output is WATCHDOG only")
        if self.predicts_abshodeh_return:
            raise ContractViolation(
                "TARGET_ASSERTION", "watchdog never predicts Abshodeh return"
            )
        shift = _require_finite(self.numeric_shift_bps, "numeric_shift_bps")
        if shift != 0.0:
            raise ContractViolation(
                "WATCHDOG_NUMERIC_SHIFT_FORBIDDEN",
                "watchdog may not attach a numeric quantile shift",
            )
        alerts = tuple(self.alerts)
        for alert in alerts:
            if not isinstance(alert, str) or not alert:
                raise ValueError("alerts entries must be non-empty strings")
        object.__setattr__(self, "alerts", alerts)


class WatchdogEscalationEngine:
    """Integrity halt / review escalation / passive alert gate with zero shifts."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        latency_budget_ms: float = 250.0,
        passive_threshold_bps: float = 15.0,
        max_settlement_clock_drift_sec: float = 60.0,
        max_stale_feed_sec: float = 900.0,
        family_id: str = PASSIVE_FAMILY_ID,
    ) -> None:
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a bool")
        self.enabled = enabled
        self.latency_budget_ms = _require_nonnegative(
            latency_budget_ms, "latency_budget_ms"
        )
        self.passive_threshold_bps = _require_nonnegative(
            passive_threshold_bps, "passive_threshold_bps"
        )
        self.max_settlement_clock_drift_sec = _require_nonnegative(
            max_settlement_clock_drift_sec, "max_settlement_clock_drift_sec"
        )
        self.max_stale_feed_sec = _require_nonnegative(
            max_stale_feed_sec, "max_stale_feed_sec"
        )
        if family_id != PASSIVE_FAMILY_ID:
            raise ValueError(f"family_id must be {PASSIVE_FAMILY_ID!r}")
        self.family_id = family_id

    @property
    def family_members(self) -> tuple[str, ...]:
        return PASSIVE_FAMILY_MEMBERS

    def evaluate(
        self,
        *,
        nonfinite_inputs: bool = False,
        settlement_clock_drift_sec: float = 0.0,
        stale_feed_sec: float = 0.0,
        latency_ms: float = 0.0,
        passive_family_divergence_bps: float = 0.0,
    ) -> WatchdogDecision:
        if not isinstance(nonfinite_inputs, bool):
            raise TypeError("nonfinite_inputs must be a bool")
        drift = _require_nonnegative(
            settlement_clock_drift_sec, "settlement_clock_drift_sec"
        )
        stale = _require_nonnegative(stale_feed_sec, "stale_feed_sec")
        latency = _require_nonnegative(latency_ms, "latency_ms")
        divergence = _require_nonnegative(
            passive_family_divergence_bps, "passive_family_divergence_bps"
        )
        if not self.enabled:
            return WatchdogDecision(
                state=WATCHDOG_OK,
                halt_trading=False,
                escalate_review=False,
                passive_alert=False,
                alerts=(),
            )
        alerts: list[str] = []
        if nonfinite_inputs:
            alerts.append("NONFINITE_INPUTS")
        if drift > self.max_settlement_clock_drift_sec:
            alerts.append(f"SETTLEMENT_CLOCK_DRIFT:{drift}")
        if stale > self.max_stale_feed_sec:
            alerts.append(f"STALE_FEED:{stale}")
        if alerts:
            return WatchdogDecision(
                state=WATCHDOG_HALT_INTEGRITY,
                halt_trading=True,
                escalate_review=True,
                passive_alert=False,
                alerts=tuple(alerts),
            )
        if latency > self.latency_budget_ms:
            return WatchdogDecision(
                state=WATCHDOG_ESCALATE_REVIEW,
                halt_trading=False,
                escalate_review=True,
                passive_alert=False,
                alerts=(f"LATENCY_BUDGET:{latency}>{self.latency_budget_ms}",),
            )
        if divergence > self.passive_threshold_bps:
            return WatchdogDecision(
                state=WATCHDOG_ALERT_PASSIVE,
                halt_trading=False,
                escalate_review=True,
                passive_alert=True,
                alerts=(
                    f"PASSIVE_FAMILY_DIVERGENCE:{self.family_id}:"
                    f"{divergence}>{self.passive_threshold_bps}",
                ),
            )
        return WatchdogDecision(
            state=WATCHDOG_OK,
            halt_trading=False,
            escalate_review=False,
            passive_alert=False,
            alerts=(),
        )

    def apply_to_quantiles(
        self, quantiles_bps: Mapping[str, float]
    ) -> Mapping[str, float]:
        """Watchdogs never change 4A/4B numeric quantiles."""

        return MappingProxyType(dict(quantiles_bps))

    def attach_numeric_shift(
        self, decision: WatchdogDecision, numeric_shift_bps: float
    ) -> WatchdogDecision:
        value = _require_finite(numeric_shift_bps, "numeric_shift_bps")
        if value != 0.0:
            raise ContractViolation(
                "WATCHDOG_NUMERIC_SHIFT_FORBIDDEN",
                "watchdog may not attach a numeric quantile shift",
            )
        return decision

def _stage4_message(
    *,
    cycle: CycleSnapshot,
    decision: DecisionSpec,
    artifact_id: str,
    output_kind: str,
    target: str,
    variant: str,
    model_version: str,
    support: int,
) -> PodMessage:
    authority = AuthorityKey(
        source="POD_WAVE2",
        variant=variant,
        model_version=model_version,
        feature_version="stage4",
        output_kind=output_kind,
        target=target,
        horizon=str(decision.horizon_minutes),
        three_venue_state="TEHRAN_OPEN|HERAT_OPEN|XAU_OPEN",
        availability_mask="111",
        policy_version=POLICY_VERSION,
    )
    return PodMessage(
        artifact_id=artifact_id,
        cycle_id=cycle.cycle_id,
        decision_id=decision.decision_id,
        authority_key=authority,
        emitted_epoch=decision.origin_close_epoch,
        first_readable_epoch=decision.origin_close_epoch,
        expiry_epoch=decision.target_close_epoch,
        model_available=True,
        units="bps",
        validity="VALID",
        support=support,
        output_kind=output_kind,
        target=target,
        predicts_abshodeh_return=False,
        capabilities=resolve_capability_grant(
            (POLICY_ONLY_PERMISSION,),
            declared_capabilities=(POLICY_ONLY_PERMISSION,),
        ),
        quantiles_bps=None,
    )


def build_context_message(
    *,
    cycle: CycleSnapshot,
    decision: DecisionSpec,
    artifact_id: str,
    context: RegimeDispersionContext,
) -> PodMessage:
    """Emit a ``CONTEXT`` message with no numeric shift of any kind."""

    if not isinstance(context, RegimeDispersionContext):
        raise TypeError("context must be a RegimeDispersionContext")
    if context.center_shift_bps != 0.0:
        raise ContractViolation(
            "CONTEXT_NUMERIC_SHIFT_FORBIDDEN", "context cannot shift the center"
        )
    return _stage4_message(
        cycle=cycle,
        decision=decision,
        artifact_id=artifact_id,
        output_kind=CONTEXT_OUTPUT_KIND,
        target="bubble_delta",
        variant="regime_dispersion",
        model_version="wave2-context-1",
        support=context.n_rows,
    )


def build_watchdog_message(
    *,
    cycle: CycleSnapshot,
    decision: DecisionSpec,
    artifact_id: str,
    decision_result: WatchdogDecision,
) -> PodMessage:
    """Emit a ``WATCHDOG`` message whose numeric authority is always zero."""

    if not isinstance(decision_result, WatchdogDecision):
        raise TypeError("decision_result must be a WatchdogDecision")
    if decision_result.numeric_shift_bps != 0.0:
        raise ContractViolation(
            "WATCHDOG_NUMERIC_SHIFT_FORBIDDEN",
            "watchdog message cannot carry a numeric shift",
        )
    return _stage4_message(
        cycle=cycle,
        decision=decision,
        artifact_id=artifact_id,
        output_kind=WATCHDOG_OUTPUT_KIND,
        target="bubble_delta",
        variant="watchdog_escalation",
        model_version="wave2-watchdog-1",
        support=len(decision_result.alerts),
    )


__all__ = [
    "CALIBRATION_STAGES",
    "CALIBRATION_STAGE_0",
    "CALIBRATION_STAGE_1",
    "CALIBRATION_STAGE_2",
    "CALIBRATION_STAGE_DISABLED",
    "CONTEXT_OUTPUT_KIND",
    "CalibrationResult",
    "CalibrationRow",
    "CanonicalMemoryEngine",
    "FrozenCalibrationFit",
    "MEMORY_CHANNELS",
    "MEMORY_REQUIRED_PERMISSION",
    "POLICY_ONLY_PERMISSION",
    "MIN_CALIBRATION_EMBARGO_SECONDS",
    "MemoryDecision",
    "PairedSettledOutcome",
    "RegimeDispersionContext",
    "SCALE_REQUIRED_PERMISSION",
    "STAGE1_MIN_SESSIONS",
    "STAGE2_MIN_SESSIONS",
    "STATUS_ACTIVE",
    "STATUS_ACTIVE_RECOVERED",
    "STATUS_DISABLED",
    "STATUS_DISABLED_INSUFFICIENT",
    "STATUS_HALTED_INTEGRITY",
    "STATUS_HALTED_POLICY",
    "STATUS_PAUSED",
    "StagedSessionCalibrator",
    "WATCHDOG_ALERT_PASSIVE",
    "WATCHDOG_ESCALATE_REVIEW",
    "WATCHDOG_HALT_INTEGRITY",
    "WATCHDOG_OK",
    "WATCHDOG_OUTPUT_KIND",
    "WATCHDOG_STATES",
    "WatchdogDecision",
    "WatchdogEscalationEngine",
    "build_context_message",
    "build_watchdog_message",
]
