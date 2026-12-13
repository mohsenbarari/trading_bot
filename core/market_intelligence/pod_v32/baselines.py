"""Causal canonical baselines ``X0``, ``H0``, ``B0_zero`` and ``B0_mr`` (Stage 1).

Every baseline emits a fully valid Stage 0 :class:`~.contracts.PodMessage` with
``predicts_abshodeh_return=False``, ordered finite quantiles and an explicit
10-field authority key.  Fits are strictly causal: only rows whose target and
label were settled before the fit cutoff can ever change a frozen fit.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields
import math
from types import MappingProxyType
from typing import Any

from .clock_calendar import (
    STATUS_CLOSED,
    STATUS_REOPEN_TRANSITION,
    classify_venue_instant,
    classify_venue_window,
)
from .contracts import (
    AuthorityKey,
    ContractViolation,
    DecisionSpec,
    CycleSnapshot,
    PodMessage,
    VALID_VALIDITY,
    canonical_json,
    resolve_capability_grant,
)

QUANTILE_SCALE = (
    ("P10", -1.2815515655446004),
    ("P25", -0.6744897501960817),
    ("P75", 0.6744897501960817),
    ("P90", 1.2815515655446004),
)

POLICY_VERSION = "v32-stage1-1"
FEATURE_VERSION = "stage1-causal-1"


def _require_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}")
    return value


def _require_finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be numeric")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _clip(value: float, lower: float, upper: float) -> float:
    return max(lower, min(upper, value))


def _mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values) if values else 0.0


def _sigma(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    center = _mean(values)
    return math.sqrt(math.fsum((value - center) ** 2 for value in values) / len(values))


def _quantiles(p50: float, sigma: float) -> dict[str, float]:
    sigma = max(0.0, float(sigma))
    return {
        "P10": p50 + QUANTILE_SCALE[0][1] * sigma,
        "P25": p50 + QUANTILE_SCALE[1][1] * sigma,
        "P50": p50,
        "P75": p50 + QUANTILE_SCALE[2][1] * sigma,
        "P90": p50 + QUANTILE_SCALE[3][1] * sigma,
    }


def _capabilities():
    return resolve_capability_grant(
        ("center", "scale"), declared_capabilities=("center", "scale")
    )


def _three_venue_state(origin_close_epoch: int) -> tuple[str, str]:
    parts: list[str] = []
    mask: list[str] = []
    for label, venue in (
        ("TEHRAN", "TEHRAN_ABSHODEH"),
        ("HERAT", "HERAT_FX"),
        ("XAU", "GLOBAL_XAU"),
    ):
        instant = classify_venue_instant(venue, origin_close_epoch)
        parts.append(f"{label}_{instant.status}")
        mask.append("1" if instant.is_open else "0")
    return "|".join(parts), "".join(mask)


@dataclass(frozen=True)
class BaselineOutput(PodMessage):
    """An emitted Stage 0 message that also carries decision telemetry.

    ``BaselineOutput`` *is* a :class:`PodMessage` (so ``isinstance`` and all
    message fields work directly) and additionally exposes ``telemetry`` plus a
    ``message`` identity property for callers that prefer the explicit form.
    """

    telemetry: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        PodMessage.__post_init__(self)
        if not isinstance(self.telemetry, Mapping):
            raise TypeError("telemetry must be a mapping")
        object.__setattr__(
            self, "telemetry", MappingProxyType(dict(sorted(self.telemetry.items())))
        )

    @classmethod
    def from_message(
        cls, message: PodMessage, telemetry: Mapping[str, Any]
    ) -> "BaselineOutput":
        payload = {
            item.name: getattr(message, item.name) for item in fields(PodMessage)
        }
        return cls(**payload, telemetry=telemetry)

    @property
    def message(self) -> PodMessage:
        return self

    def signature(self) -> str:
        """Bit-level identity of the emitted prediction for invariance checks."""

        return canonical_json(
            {
                "quantiles": dict(self.quantiles_bps or {}),
                "emitted": self.emitted_epoch,
                "first_readable": self.first_readable_epoch,
                "expiry": self.expiry_epoch,
                "support": self.support,
                "telemetry": dict(self.telemetry),
            }
        )


def _emit(
    *,
    source: str,
    variant: str,
    model_version: str,
    target: str,
    decision: DecisionSpec,
    cycle: CycleSnapshot,
    p50_bps: float,
    sigma_bps: float,
    support: int,
    telemetry: Mapping[str, Any],
) -> BaselineOutput:
    """Build the exact Stage 0 message inside the decision temporal chain."""

    decision.validate_against_cycle(cycle)
    state, mask = _three_venue_state(decision.origin_close_epoch)
    authority = AuthorityKey(
        source=source,
        variant=variant,
        model_version=model_version,
        feature_version=FEATURE_VERSION,
        output_kind="FULL_DISTRIBUTION",
        target=target,
        horizon=str(decision.horizon_minutes),
        three_venue_state=state,
        availability_mask=mask,
        policy_version=POLICY_VERSION,
    )
    quantiles = _quantiles(float(p50_bps), float(sigma_bps))
    message = PodMessage(
        artifact_id=f"{source}:{variant}:{decision.decision_id}:{model_version}",
        cycle_id=decision.cycle_id,
        decision_id=decision.decision_id,
        authority_key=authority,
        # A close is readable at its own epoch; expiry is the decision deadline.
        emitted_epoch=decision.origin_close_epoch,
        first_readable_epoch=decision.origin_close_epoch,
        expiry_epoch=decision.decision_deadline_epoch,
        model_available=True,
        units="bps",
        validity=VALID_VALIDITY,
        support=max(0, int(support)),
        output_kind="FULL_DISTRIBUTION",
        target=target,
        predicts_abshodeh_return=False,
        capabilities=_capabilities(),
        quantiles_bps=quantiles,
        common_cause_ids=(),
    )
    return BaselineOutput.from_message(
        message,
        {
            **dict(telemetry),
            "source": source,
            "variant": variant,
            "model_version": model_version,
            "target": target,
            "horizon_minutes": decision.horizon_minutes,
            "origin_close_epoch": decision.origin_close_epoch,
        },
    )



# ---------------------------------------------------------------------------
# X0 - causal random walk with EWMA scale and native XAU schedule handling
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class XauReturnBar:
    """One prior closed XAU bar return in basis points."""

    bar_close_epoch: int
    return_bps: float

    def __post_init__(self) -> None:
        _require_int(self.bar_close_epoch, "bar_close_epoch", min_value=0)
        object.__setattr__(
            self, "return_bps", _require_finite(self.return_bps, "return_bps")
        )


def _coerce_xau_bar(bar: Any) -> XauReturnBar:
    if isinstance(bar, XauReturnBar):
        return bar
    if isinstance(bar, Mapping):
        return XauReturnBar(
            bar["bar_close_epoch"],
            bar.get("return_bps", bar.get("return")),
        )
    if isinstance(bar, (tuple, list)) and len(bar) == 2:
        return XauReturnBar(bar[0], bar[1])
    raise TypeError("bars must be XauReturnBar, mappings or 2-tuples")


@dataclass(frozen=True)
class FrozenXauScale:
    """Frozen causal EWMA scale evidence for X0."""

    sigma_bps: float
    bars_used: int
    last_used_epoch: int | None
    cutoff_epoch: int
    ewma_lambda: float


class XauBaselineX0:
    """``X0`` random walk: ``p50 = 0`` with a strictly causal EWMA sigma."""

    MODEL_VERSION = "x0-random-walk-1"

    def __init__(
        self,
        *,
        ewma_lambda: float = 0.94,
        min_sigma_bps: float = 1.0,
        warmup_sigma_bps: float = 8.0,
        reopen_sigma_bps: float = 12.0,
    ) -> None:
        decay = _require_finite(ewma_lambda, "ewma_lambda")
        if not 0.0 < decay < 1.0:
            raise ValueError("ewma_lambda must be in (0, 1)")
        self.ewma_lambda = decay
        self.min_sigma_bps = _require_finite(min_sigma_bps, "min_sigma_bps")
        self.warmup_sigma_bps = _require_finite(
            warmup_sigma_bps, "warmup_sigma_bps"
        )
        self.reopen_sigma_bps = _require_finite(
            reopen_sigma_bps, "reopen_sigma_bps"
        )

    def fit_scale(
        self,
        bars: Sequence[XauReturnBar],
        information_cutoff_epoch: int,
    ) -> FrozenXauScale:
        """Fit on prior closed bars only; future rows are ignored, never peeked."""

        _require_int(
            information_cutoff_epoch, "information_cutoff_epoch", min_value=0
        )
        usable = sorted(
            (
                bar
                for bar in (_coerce_xau_bar(item) for item in bars)
                if bar.bar_close_epoch <= information_cutoff_epoch
            ),
            key=lambda bar: bar.bar_close_epoch,
        )
        if not usable:
            return FrozenXauScale(
                sigma_bps=self.warmup_sigma_bps,
                bars_used=0,
                last_used_epoch=None,
                cutoff_epoch=information_cutoff_epoch,
                ewma_lambda=self.ewma_lambda,
            )
        variance = usable[0].return_bps ** 2
        for bar in usable[1:]:
            variance = (
                self.ewma_lambda * variance
                + (1.0 - self.ewma_lambda) * bar.return_bps ** 2
            )
        sigma = max(math.sqrt(variance), self.min_sigma_bps)
        return FrozenXauScale(
            sigma_bps=sigma,
            bars_used=len(usable),
            last_used_epoch=usable[-1].bar_close_epoch,
            cutoff_epoch=information_cutoff_epoch,
            ewma_lambda=self.ewma_lambda,
        )


    def predict(
        self,
        cycle: CycleSnapshot,
        decision: DecisionSpec,
        bars: Sequence[XauReturnBar],
    ) -> BaselineOutput:
        fit = self.fit_scale(bars, cycle.information_cutoff_epoch)
        window = classify_venue_window(
            "XAU", decision.origin_close_epoch, decision.horizon_minutes
        )
        status = window.status
        telemetry: dict[str, Any] = {
            "venue_status": status,
            "origin_status": window.origin_status,
            "target_status": window.target_status,
            "open_leg_required": window.open_leg_required,
            "bars_used": fit.bars_used,
            "last_used_epoch": fit.last_used_epoch,
            "fit_cutoff_epoch": fit.cutoff_epoch,
            "ewma_lambda": fit.ewma_lambda,
        }
        if status == STATUS_CLOSED:
            telemetry.update(
                status="CLOSED_ZERO", sigma_bps=0.0, closure_forced_zero=True
            )
            return _emit(
                source="XAU",
                variant="X0",
                model_version=self.MODEL_VERSION,
                target="xau_ret",
                decision=decision,
                cycle=cycle,
                p50_bps=0.0,
                sigma_bps=0.0,
                support=fit.bars_used,
                telemetry=telemetry,
            )
        if status == STATUS_REOPEN_TRANSITION or (
            window.origin_status == STATUS_REOPEN_TRANSITION
        ):
            sigma = self.reopen_sigma_bps
            telemetry.update(
                status="REOPEN_FALLBACK",
                sigma_bps=sigma,
                reopen_fallback=True,
            )
        else:
            sigma = fit.sigma_bps
            telemetry.update(status="CAUSAL_EWMA", sigma_bps=sigma)
        return _emit(
            source="XAU",
            variant="X0",
            model_version=self.MODEL_VERSION,
            target="xau_ret",
            decision=decision,
            cycle=cycle,
            p50_bps=0.0,
            sigma_bps=sigma,
            support=fit.bars_used,
            telemetry=telemetry,
        )



# ---------------------------------------------------------------------------
# H0 - Herat baseline separating venue schedule state from fusion mode
# ---------------------------------------------------------------------------

HERAT_COMPONENTS: tuple[str, ...] = ("ta", "pattern_usdt", "news")
HERAT_BASE_WEIGHTS: Mapping[str, float] = MappingProxyType(
    {"ta": 0.40, "pattern_usdt": 0.35, "news": 0.25}
)
HERAT_TRIMMED_WEIGHTS: Mapping[str, float] = MappingProxyType(
    {"ta": 0.45, "pattern_usdt": 0.20, "news": 0.25}
)

FUSION_ALL_BRANCHES = "ALL_BRANCHES"
FUSION_SHARED_USDT_TRIMMED = "FUSED_SHARED_USDT_TRIMMED"
FUSION_SINGLE_BRANCH = "SINGLE_BRANCH_FALLBACK"
FUSION_CLOSED_ZERO = "CLOSED_ZERO"
FUSION_UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True)
class HeratComponent:
    """One Herat fusion branch with its own center and scale."""

    p50_bps: float
    sigma_bps: float
    available: bool = True
    uses_shared_usdt: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "p50_bps", _require_finite(self.p50_bps, "p50_bps")
        )
        object.__setattr__(
            self, "sigma_bps", _require_finite(self.sigma_bps, "sigma_bps")
        )
        if self.sigma_bps < 0.0:
            raise ValueError("sigma_bps must be >= 0")
        if not isinstance(self.available, bool):
            raise TypeError("available must be a bool")
        if not isinstance(self.uses_shared_usdt, bool):
            raise TypeError("uses_shared_usdt must be a bool")


def _normalized_weights(
    consumed: Sequence[str], template: Mapping[str, float]
) -> dict[str, float]:
    raw = {name: float(template[name]) for name in consumed}
    total = math.fsum(raw.values())
    if total <= 0.0:
        return {name: 1.0 / len(consumed) for name in consumed}
    return {name: raw[name] / total for name in consumed}



class HeratBaselineH0:
    """``H0`` with orthogonal venue schedule state and fusion mode."""

    MODEL_VERSION = "h0-fused-baseline-1"

    def __init__(self, *, min_sigma_bps: float = 1.0) -> None:
        self.min_sigma_bps = _require_finite(min_sigma_bps, "min_sigma_bps")

    def predict(
        self,
        cycle: CycleSnapshot,
        decision: DecisionSpec,
        components: Mapping[str, HeratComponent],
        *,
        exclude_components: frozenset[str] = frozenset(),
    ) -> BaselineOutput:
        if not isinstance(components, Mapping):
            raise TypeError("components must be a mapping")
        unknown = sorted(set(components) - set(HERAT_COMPONENTS))
        if unknown:
            raise ValueError(f"unknown Herat components {unknown}")
        excluded = frozenset(exclude_components)
        if not excluded <= frozenset(HERAT_COMPONENTS):
            raise ValueError(
                f"exclude_components must be a subset of {HERAT_COMPONENTS}"
            )
        window = classify_venue_window(
            "HERAT", decision.origin_close_epoch, decision.horizon_minutes
        )
        consumed = tuple(
            name
            for name in HERAT_COMPONENTS
            if name in components
            and components[name].available
            and name not in excluded
        )
        telemetry: dict[str, Any] = {
            "venue_status": window.status,
            "origin_status": window.origin_status,
            "target_status": window.target_status,
            "open_leg_required": window.open_leg_required,
            "consumed_components": consumed,
            "excluded_components": tuple(sorted(excluded)),
            "structural_weights": {},
            "shared_usdt_branches": (),
        }
        if window.status == STATUS_CLOSED:
            telemetry.update(
                fusion_mode=FUSION_CLOSED_ZERO,
                sigma_bps=0.0,
                status=FUSION_CLOSED_ZERO,
            )
            return _emit(
                source="HERAT",
                variant="H0",
                model_version=self.MODEL_VERSION,
                target="herat_ret",
                decision=decision,
                cycle=cycle,
                p50_bps=0.0,
                sigma_bps=0.0,
                support=0,
                telemetry=telemetry,
            )
        if not consumed:
            telemetry.update(
                fusion_mode=FUSION_UNAVAILABLE,
                sigma_bps=0.0,
                status=FUSION_UNAVAILABLE,
            )
            return _emit(
                source="HERAT",
                variant="H0",
                model_version=self.MODEL_VERSION,
                target="herat_ret",
                decision=decision,
                cycle=cycle,
                p50_bps=0.0,
                sigma_bps=0.0,
                support=0,
                telemetry=telemetry,
            )
        # ``P1-11``: any two consumed branches that share the USDT impulse must
        # be trimmed, not just the literal ``ta + pattern_usdt`` pair.
        shared_usdt_branches = tuple(
            name for name in consumed if components[name].uses_shared_usdt
        )
        shared_overlap = len(shared_usdt_branches) >= 2
        if len(consumed) == 1:
            mode = FUSION_SINGLE_BRANCH
            weights = {consumed[0]: 1.0}
        elif shared_overlap:
            mode = FUSION_SHARED_USDT_TRIMMED
            weights = _normalized_weights(consumed, HERAT_TRIMMED_WEIGHTS)
        else:
            mode = FUSION_ALL_BRANCHES
            weights = _normalized_weights(consumed, HERAT_BASE_WEIGHTS)
        p50 = math.fsum(
            weights[name] * components[name].p50_bps for name in consumed
        )
        variance = math.fsum(
            (weights[name] * components[name].sigma_bps) ** 2
            for name in consumed
        )
        sigma = max(math.sqrt(variance), self.min_sigma_bps)
        telemetry.update(
            fusion_mode=mode,
            sigma_bps=sigma,
            structural_weights={name: weights[name] for name in consumed},
            shared_usdt_overlap=shared_overlap,
            shared_usdt_branches=shared_usdt_branches,
            status=mode,
        )
        return _emit(
            source="HERAT",
            variant="H0",
            model_version=self.MODEL_VERSION,
            target="herat_ret",
            decision=decision,
            cycle=cycle,
            p50_bps=p50,
            sigma_bps=sigma,
            support=len(consumed),
            telemetry=telemetry,
        )



# ---------------------------------------------------------------------------
# B0_zero - separately versioned zero-change bubble baseline
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SettledBubbleRow:
    """One settled bubble-delta observation with both knowledge times."""

    target_close_epoch: int
    label_available_epoch: int
    realized_delta_bps: float
    origin_bubble_bps: float = 0.0
    tehran_session_id: str | None = None

    def __post_init__(self) -> None:
        _require_int(self.target_close_epoch, "target_close_epoch", min_value=0)
        _require_int(
            self.label_available_epoch, "label_available_epoch", min_value=0
        )
        if self.label_available_epoch < self.target_close_epoch:
            raise ValueError(
                "label_available_epoch cannot precede target_close_epoch"
            )
        object.__setattr__(
            self,
            "realized_delta_bps",
            _require_finite(self.realized_delta_bps, "realized_delta_bps"),
        )
        object.__setattr__(
            self,
            "origin_bubble_bps",
            _require_finite(self.origin_bubble_bps, "origin_bubble_bps"),
        )
        if self.tehran_session_id is not None and not isinstance(
            self.tehran_session_id, str
        ):
            raise TypeError("tehran_session_id must be a string or None")




def _coerce_bubble_row(
    row: Any, *, require_origin: bool = False
) -> SettledBubbleRow:
    if isinstance(row, SettledBubbleRow):
        return row
    if isinstance(row, Mapping):
        # ``P1-10``: B0_mr cannot fit mean reversion without a real origin level.
        if (
            require_origin
            and row.get("origin_bubble_bps") is None
            and row.get("origin_bps") is None
        ):
            raise ValueError("origin_bubble_bps is required")
        origin = row.get(
            "origin_bubble_bps", row.get("origin_bps", 0.0)
        )
        return SettledBubbleRow(
            target_close_epoch=row["target_close_epoch"],
            label_available_epoch=row["label_available_epoch"],
            realized_delta_bps=row["realized_delta_bps"],
            origin_bubble_bps=origin,
            tehran_session_id=row.get("tehran_session_id"),
        )
    if isinstance(row, (tuple, list)) and len(row) in (3, 4, 5):
        if require_origin and len(row) == 3:
            raise ValueError("origin_bubble_bps is required")
        target, label, realized = row[:3]
        origin = row[3] if len(row) >= 4 else 0.0
        session = row[4] if len(row) == 5 else None
        return SettledBubbleRow(
            target_close_epoch=target,
            label_available_epoch=label,
            realized_delta_bps=realized,
            origin_bubble_bps=origin,
            tehran_session_id=session,
        )
    raise TypeError("rows must be SettledBubbleRow, mappings or tuples")

class BubbleBaselineZero:
    """``B0_zero``: zero median with a floor-protected settled scale."""

    MODEL_VERSION = "b0-zero-1"

    def __init__(self, *, min_sigma_bps: float = 4.0) -> None:
        self.min_sigma_bps = _require_finite(min_sigma_bps, "min_sigma_bps")

    def fit_scale(
        self,
        rows: Sequence[SettledBubbleRow],
        information_cutoff_epoch: int,
    ) -> tuple[float, int]:
        _require_int(
            information_cutoff_epoch, "information_cutoff_epoch", min_value=0
        )
        usable = [
            row.realized_delta_bps
            for row in (_coerce_bubble_row(item) for item in rows)
            if row.target_close_epoch <= information_cutoff_epoch
            and row.label_available_epoch <= information_cutoff_epoch
        ]
        if not usable:
            return self.min_sigma_bps, 0
        # A zero-change model is centered at 0, so its scale is the RMS
        # magnitude of settled deltas, never a drift-removed sample stdev.
        root_mean_square = math.sqrt(
            math.fsum(value * value for value in usable) / len(usable)
        )
        sigma = max(root_mean_square, self.min_sigma_bps)
        return sigma, len(usable)

    def predict(
        self,
        cycle: CycleSnapshot,
        decision: DecisionSpec,
        rows: Sequence[SettledBubbleRow],
    ) -> BaselineOutput:
        sigma, used = self.fit_scale(rows, cycle.information_cutoff_epoch)
        return _emit(
            source="BUBBLE",
            variant="B0_zero",
            model_version=self.MODEL_VERSION,
            target="bubble_delta",
            decision=decision,
            cycle=cycle,
            p50_bps=0.0,
            sigma_bps=sigma,
            support=used,
            telemetry={
                "status": "ZERO_CHANGE",
                "sigma_bps": sigma,
                "settled_rows_used": used,
                "fit_cutoff_epoch": cycle.information_cutoff_epoch,
                "cacheable_by_artifact_id": True,
            },
        )



# ---------------------------------------------------------------------------
# B0_mr - separately versioned causal mean-reversion bubble baseline
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BubbleMrRecord(SettledBubbleRow):
    """Settled record carrying the origin bubble level for B0_mr fitting."""


@dataclass(frozen=True)
class FrozenB0MrFit:
    """Frozen B0_mr parameters; only causally settled rows may shape them."""

    eq_center_bps: float
    k: float
    sigma_bps: float
    fit_cutoff_epoch: int
    embargo_seconds: int
    n_rows: int
    uses_session_identity: bool
    min_sigma_bps: float

    def __post_init__(self) -> None:
        if self.k < 0.0:
            raise ValueError("k must be clamped >= 0.0")
        if self.sigma_bps < 0.0:
            raise ValueError("sigma_bps must be >= 0")
        if self.embargo_seconds < 0:
            raise ValueError("embargo_seconds must be >= 0")

    def signature(self) -> str:
        return canonical_json(
            {
                "eq_center_bps": self.eq_center_bps,
                "k": self.k,
                "sigma_bps": self.sigma_bps,
                "fit_cutoff_epoch": self.fit_cutoff_epoch,
                "embargo_seconds": self.embargo_seconds,
                "n_rows": self.n_rows,
                "uses_session_identity": self.uses_session_identity,
                "min_sigma_bps": self.min_sigma_bps,
            }
        )


class BubbleBaselineMeanReversion:
    """``B0_mr``: ``p50 = clip(-k * (origin - eq_center), -cap, cap)``."""

    MODEL_VERSION = "b0-mr-1"

    def __init__(
        self, *, min_sigma_bps: float = 4.0, cap_bps: float = 45.0
    ) -> None:
        self.min_sigma_bps = _require_finite(min_sigma_bps, "min_sigma_bps")
        self.cap_bps = _require_finite(cap_bps, "cap_bps")
        if self.cap_bps <= 0.0:
            raise ValueError("cap_bps must be > 0")

    def fit(
        self,
        records: Sequence[BubbleMrRecord],
        *,
        fit_cutoff_epoch: int,
        embargo_seconds: int = 86400,
    ) -> FrozenB0MrFit:
        """Fit only on rows fully settled at ``fit_cutoff - embargo``."""

        _require_int(fit_cutoff_epoch, "fit_cutoff_epoch", min_value=0)
        _require_int(embargo_seconds, "embargo_seconds", min_value=0)
        effective_cutoff = fit_cutoff_epoch - embargo_seconds
        usable = sorted(
            (
                row
                for row in (
                    _coerce_bubble_row(item, require_origin=True) for item in records
                )
                if row.target_close_epoch <= effective_cutoff
                and row.label_available_epoch <= effective_cutoff
            ),
            key=lambda row: (row.target_close_epoch, row.label_available_epoch),
        )
        if not usable:
            return FrozenB0MrFit(
                eq_center_bps=0.0,
                k=0.0,
                sigma_bps=self.min_sigma_bps,
                fit_cutoff_epoch=fit_cutoff_epoch,
                embargo_seconds=embargo_seconds,
                n_rows=0,
                uses_session_identity=False,
                min_sigma_bps=self.min_sigma_bps,
            )
        origin = [row.origin_bubble_bps for row in usable]
        realized = [row.realized_delta_bps for row in usable]
        eq_center = _mean(origin)
        deviations = [value - eq_center for value in origin]
        denominator = math.fsum(dev * dev for dev in deviations)
        if denominator <= 1e-12:
            k = 0.0
        else:
            covariance = math.fsum(
                dev * outcome for dev, outcome in zip(deviations, realized)
            )
            # ``p50 = -k * deviation``; a positive slope means mean reversion.
            k = max(0.0, -covariance / denominator)
        residual = [
            outcome + k * dev for dev, outcome in zip(deviations, realized)
        ]
        sigma = max(_sigma(residual), self.min_sigma_bps)
        return FrozenB0MrFit(
            eq_center_bps=eq_center,
            k=k,
            sigma_bps=sigma,
            fit_cutoff_epoch=fit_cutoff_epoch,
            embargo_seconds=embargo_seconds,
            n_rows=len(usable),
            uses_session_identity=any(row.tehran_session_id for row in usable),
            min_sigma_bps=self.min_sigma_bps,
        )


    def predict(
        self,
        fit: FrozenB0MrFit,
        cycle: CycleSnapshot,
        decision: DecisionSpec,
        *,
        origin_bubble_bps: float,
        cap_bps: float | None = None,
    ) -> BaselineOutput:
        if not isinstance(fit, FrozenB0MrFit):
            raise TypeError("fit must be a FrozenB0MrFit")
        # ``P1-10``: a fit frozen after the cycle cutoff is a future leak.
        if fit.fit_cutoff_epoch > cycle.information_cutoff_epoch:
            raise ContractViolation(
                "FUTURE_FIT_CUTOFF",
                f"fit cutoff {fit.fit_cutoff_epoch} > cycle cutoff "
                f"{cycle.information_cutoff_epoch}",
            )
        origin = _require_finite(origin_bubble_bps, "origin_bubble_bps")
        cap = self.cap_bps if cap_bps is None else _require_finite(cap_bps, "cap_bps")
        if cap <= 0.0:
            raise ValueError("cap_bps must be > 0")
        p50 = _clip(-fit.k * (origin - fit.eq_center_bps), -cap, cap)
        if p50 == 0.0:
            p50 = 0.0  # never emit negative zero
        return _emit(
            source="BUBBLE",
            variant="B0_mr",
            model_version=self.MODEL_VERSION,
            target="bubble_delta",
            decision=decision,
            cycle=cycle,
            p50_bps=p50,
            sigma_bps=fit.sigma_bps,
            support=fit.n_rows,
            telemetry={
                "status": "MEAN_REVERSION",
                "eq_center_bps": fit.eq_center_bps,
                "k": fit.k,
                "sigma_bps": fit.sigma_bps,
                "origin_bubble_bps": origin,
                "cap_bps": cap,
                "fit_cutoff_epoch": fit.fit_cutoff_epoch,
                "embargo_seconds": fit.embargo_seconds,
                "n_rows": fit.n_rows,
                "uses_session_identity": fit.uses_session_identity,
                "fit_signature": fit.signature(),
            },
        )


# Short aliases mirroring the canonical baseline names used in the design.
X0 = XauBaselineX0
H0 = HeratBaselineH0
B0Zero = BubbleBaselineZero
B0Mr = BubbleBaselineMeanReversion

