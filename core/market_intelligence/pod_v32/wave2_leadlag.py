"""Stage 4 dual-endpoint lead-lag heads with a hard feed-outage guard.

Pure Python standard library only.  The module never imports an incumbent, never
touches a store, provider, model or feature flag.  It reuses only Stage 0
:mod:`clock_calendar` / :mod:`contracts` primitives.

Two strictly separate heads live here:

* :class:`UsdtHeratLeadLagHead` -- ``USDT_IRT`` leads ``HERAT_PAPER_TOMORROW`` and
  emits a residual shift for the ``herat_ret`` factor.
* :class:`ParityCatchup5mHead` -- the ``5m`` parity move catches up against the
  Abshodeh bubble move and emits a residual shift for ``bubble_delta``.

Neither head ever asserts a total Abshodeh return.  A ``48,900s`` stale-start
feed outage is masked as missing *and* excluded from reopen-jump estimation
instead of leaking a fake ``-99.5`` bps catch-up signal.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import math
from types import MappingProxyType
from typing import Any

from .clock_calendar import (
    VENUE_GLOBAL_XAU,
    VENUE_HERAT_FX,
    VENUE_TEHRAN_ABSHODEH,
    CalendarConfig,
    session_for_epoch,
)
from .contracts import (
    AuthorityKey,
    CapabilityGrant,
    COMPONENT_TARGETS,
    ContractViolation,
    CycleSnapshot,
    DecisionSpec,
    PodMessage,
    resolve_capability_grant,
)

DEFAULT_LOOKBACK_SEC = 300
DEFAULT_TOL_SEC = 300
DEFAULT_MAX_END_AGE_SEC = 300
DEFAULT_EXPECTED_STEP_SEC = 300

MISSING_END_ENDPOINT = "MISSING_END_ENDPOINT"
MISSING_STALE_END_ENDPOINT = "STALE_END_ENDPOINT"
MISSING_START_ENDPOINT = "MISSING_START_ENDPOINT"
MISSING_STALE_START_ENDPOINT = "STALE_START_ENDPOINT_OUTAGE"
MISSING_XAU_LEG = "MISSING_XAU_LEG"
UNSYNCHRONIZED_LEADLAG_ENDPOINTS = "UNSYNCHRONIZED_LEADLAG_ENDPOINTS"
CATCHUP_LEG_MISSING_PREFIX = "CATCHUP_LEG_MISSING:"

GAP_NORMAL = "NORMAL"
GAP_MID_SESSION_OUTAGE = "MID_SESSION_OUTAGE"
GAP_GENUINE_REOPEN = "GENUINE_REOPEN"
GAP_CLASSIFICATIONS = (GAP_NORMAL, GAP_MID_SESSION_OUTAGE, GAP_GENUINE_REOPEN)

LEADLAG_MODE_DISABLED = "disabled"
LEADLAG_MODE_TRIMMED_FUSION = "trimmed_fusion"
LEADLAG_MODE_REPLACEMENT = "replacement"
LEADLAG_MODES = (
    LEADLAG_MODE_DISABLED,
    LEADLAG_MODE_TRIMMED_FUSION,
    LEADLAG_MODE_REPLACEMENT,
)

CATCHUP_MODE_DISABLED = "disabled"
CATCHUP_MODE_ACTIVE = "active"
CATCHUP_MODES = (CATCHUP_MODE_DISABLED, CATCHUP_MODE_ACTIVE)

LEADLAG_TARGET = "herat_ret"
CATCHUP_TARGET = "bubble_delta"
CENTER_CAPABILITY = "center"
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


def _require_positive(value: Any, name: str) -> float:
    result = _require_finite(value, name)
    if result <= 0.0:
        raise ValueError(f"{name} must be > 0")
    return result


@dataclass(frozen=True)
class AssetBarPoint:
    """One causally visible closed bar for a single asset feed."""

    bar_close_epoch: int
    available_epoch: int
    close: float

    def __post_init__(self) -> None:
        _require_int(self.bar_close_epoch, "bar_close_epoch", min_value=0)
        _require_int(self.available_epoch, "available_epoch", min_value=0)
        if isinstance(self.close, bool) or not isinstance(self.close, (int, float)):
            raise ValueError("close must be a finite positive number")
        close = float(self.close)
        if not math.isfinite(close) or close <= 0.0:
            raise ValueError("close must be a finite positive number")
        object.__setattr__(self, "close", close)


@dataclass(frozen=True)
class DualEndpointReturn:
    """A ``5m`` dual-endpoint return with explicit missingness provenance."""

    return_bps: float | None
    is_missing: bool
    missing_reason: str | None
    query_epoch: int
    t_end: int | None
    t_start: int | None
    actual_elapsed_sec: int | None
    lookback_sec: int
    tol_sec: int
    n_visible_bars: int

    def __post_init__(self) -> None:
        _require_int(self.query_epoch, "query_epoch", min_value=0)
        _require_int(self.lookback_sec, "lookback_sec", min_value=0)
        _require_int(self.tol_sec, "tol_sec", min_value=0)
        _require_int(self.n_visible_bars, "n_visible_bars", min_value=0)
        if not isinstance(self.is_missing, bool):
            raise TypeError("is_missing must be a bool")
        for name in ("t_end", "t_start", "actual_elapsed_sec"):
            value = getattr(self, name)
            if value is not None:
                _require_int(value, name, min_value=0)
        if self.is_missing:
            if self.return_bps is not None:
                raise ValueError("missing return must not carry a numeric value")
            if not isinstance(self.missing_reason, str) or not self.missing_reason:
                raise ValueError("missing return requires a non-empty reason")
        else:
            if self.missing_reason is not None:
                raise ValueError("valid return must not carry a missing reason")
            if self.return_bps is None:
                raise ValueError("valid return requires return_bps")
            value = _require_finite(self.return_bps, "return_bps")
            object.__setattr__(self, "return_bps", value)

def _visible_bars(
    bars: Sequence[AssetBarPoint], information_cutoff_epoch: int
) -> tuple[AssetBarPoint, ...]:
    visible = [
        bar
        for bar in tuple(bars)
        if bar.bar_close_epoch <= information_cutoff_epoch
        and bar.available_epoch <= information_cutoff_epoch
    ]
    visible.sort(key=lambda bar: (bar.bar_close_epoch, bar.available_epoch))
    return tuple(visible)


def compute_dual_endpoint_return(
    bars: Sequence[AssetBarPoint],
    *,
    query_epoch: int,
    information_cutoff_epoch: int,
    lookback_sec: int = DEFAULT_LOOKBACK_SEC,
    tol_sec: int = DEFAULT_TOL_SEC,
    max_end_age_sec: int = DEFAULT_MAX_END_AGE_SEC,
) -> DualEndpointReturn:
    """Causal ``5m`` return with endpoint staleness and outage masking."""

    _require_int(query_epoch, "query_epoch", min_value=0)
    _require_int(
        information_cutoff_epoch, "information_cutoff_epoch", min_value=0
    )
    _require_int(lookback_sec, "lookback_sec", min_value=0)
    _require_int(tol_sec, "tol_sec", min_value=0)
    _require_int(max_end_age_sec, "max_end_age_sec", min_value=0)
    for bar in tuple(bars):
        if not isinstance(bar, AssetBarPoint):
            raise TypeError("bars must be AssetBarPoint instances")
    visible = _visible_bars(bars, information_cutoff_epoch)
    n_visible = len(visible)

    end_candidates = [
        bar
        for bar in visible
        if 0 <= query_epoch - bar.bar_close_epoch <= max_end_age_sec
    ]
    if not end_candidates:
        has_visible = bool(visible)
        reason = (
            MISSING_STALE_END_ENDPOINT if has_visible else MISSING_END_ENDPOINT
        )
        return DualEndpointReturn(
            return_bps=None,
            is_missing=True,
            missing_reason=reason,
            query_epoch=query_epoch,
            t_end=None,
            t_start=None,
            actual_elapsed_sec=None,
            lookback_sec=lookback_sec,
            tol_sec=tol_sec,
            n_visible_bars=n_visible,
        )
    end_bar = end_candidates[-1]
    t_end = end_bar.bar_close_epoch

    start_candidates = [
        bar for bar in visible if bar.bar_close_epoch <= t_end - lookback_sec
    ]
    if not start_candidates:
        return DualEndpointReturn(
            return_bps=None,
            is_missing=True,
            missing_reason=MISSING_START_ENDPOINT,
            query_epoch=query_epoch,
            t_end=t_end,
            t_start=None,
            actual_elapsed_sec=None,
            lookback_sec=lookback_sec,
            tol_sec=tol_sec,
            n_visible_bars=n_visible,
        )
    start_bar = start_candidates[-1]
    t_start = start_bar.bar_close_epoch
    actual_elapsed = t_end - t_start
    if not (lookback_sec - tol_sec <= actual_elapsed <= lookback_sec + tol_sec):
        return DualEndpointReturn(
            return_bps=None,
            is_missing=True,
            missing_reason=MISSING_STALE_START_ENDPOINT,
            query_epoch=query_epoch,
            t_end=t_end,
            t_start=t_start,
            actual_elapsed_sec=actual_elapsed,
            lookback_sec=lookback_sec,
            tol_sec=tol_sec,
            n_visible_bars=n_visible,
        )
    return_bps = 10000.0 * math.log(end_bar.close / start_bar.close)
    return DualEndpointReturn(
        return_bps=return_bps,
        is_missing=False,
        missing_reason=None,
        query_epoch=query_epoch,
        t_end=t_end,
        t_start=t_start,
        actual_elapsed_sec=actual_elapsed,
        lookback_sec=lookback_sec,
        tol_sec=tol_sec,
        n_visible_bars=n_visible,
    )


@dataclass(frozen=True)
class CatchupResult:
    """``5m`` parity catch-up versus the Abshodeh move with leg provenance."""

    catchup_bps: float | None
    is_missing: bool
    missing_reason: str | None
    parity_move_bps: float | None
    abshodeh_move_bps: float | None

    def __post_init__(self) -> None:
        if not isinstance(self.is_missing, bool):
            raise TypeError("is_missing must be a bool")
        if self.is_missing:
            if self.catchup_bps is not None:
                raise ValueError("missing catchup must not carry a numeric value")
            if not isinstance(self.missing_reason, str) or not self.missing_reason:
                raise ValueError("missing catchup requires a non-empty reason")
        else:
            if self.catchup_bps is None:
                raise ValueError("valid catchup requires catchup_bps")
            value = _require_finite(self.catchup_bps, "catchup_bps")
            object.__setattr__(self, "catchup_bps", value)
            object.__setattr__(
                self,
                "parity_move_bps",
                _require_finite(self.parity_move_bps, "parity_move_bps"),
            )
            object.__setattr__(
                self,
                "abshodeh_move_bps",
                _require_finite(self.abshodeh_move_bps, "abshodeh_move_bps"),
            )


def compute_catchup_usdt_minus_herat_5m(
    usdt_return: DualEndpointReturn,
    herat_return: DualEndpointReturn,
    abshodeh_return: DualEndpointReturn | None = None,
) -> CatchupResult:
    """``5m`` USDT-vs-Herat (``ret_usdt - ret_herat``); missing leg masks all."""

    for leg in (usdt_return, herat_return, abshodeh_return):
        if leg is not None and not isinstance(leg, DualEndpointReturn):
            raise TypeError("legs must be DualEndpointReturn instances")
    for leg in (usdt_return, herat_return):
        if leg.is_missing:
            return CatchupResult(
                catchup_bps=None,
                is_missing=True,
                missing_reason=f"{CATCHUP_LEG_MISSING_PREFIX}{leg.missing_reason}",
                parity_move_bps=None,
                abshodeh_move_bps=None,
            )
    usdt_minus_herat = float(usdt_return.return_bps) - float(herat_return.return_bps)
    if abshodeh_return is not None:
        if abshodeh_return.is_missing:
            return CatchupResult(
                catchup_bps=None,
                is_missing=True,
                missing_reason=(
                    f"{CATCHUP_LEG_MISSING_PREFIX}{abshodeh_return.missing_reason}"
                ),
                parity_move_bps=usdt_minus_herat,
                abshodeh_move_bps=None,
            )
        abshodeh_move = float(abshodeh_return.return_bps)
    else:
        abshodeh_move = 0.0
    return CatchupResult(
        catchup_bps=usdt_minus_herat - abshodeh_move,
        is_missing=False,
        missing_reason=None,
        parity_move_bps=usdt_minus_herat,
        abshodeh_move_bps=abshodeh_move,
    )


def compute_parity_catchup_5m(
    *,
    herat_return: DualEndpointReturn,
    abshodeh_return: DualEndpointReturn,
    xau_return: DualEndpointReturn | None = None,
    xau_closed: bool = False,
) -> CatchupResult:
    """True ``5m`` parity catch-up: ``(XAU + HERAT) - ABSHODEH`` (never USDT as XAU)."""

    for leg in (xau_return, herat_return, abshodeh_return):
        if leg is not None and not isinstance(leg, DualEndpointReturn):
            raise TypeError("legs must be DualEndpointReturn instances")
    if not isinstance(xau_closed, bool):
        raise TypeError("xau_closed must be a bool")
    legs = (
        (xau_return, herat_return, abshodeh_return)
        if xau_return is not None
        else (herat_return, abshodeh_return)
    )
    for leg in legs:
        if leg.is_missing:
            return CatchupResult(
                catchup_bps=None,
                is_missing=True,
                missing_reason=f"{CATCHUP_LEG_MISSING_PREFIX}{leg.missing_reason}",
                parity_move_bps=None,
                abshodeh_move_bps=None,
            )
    if xau_return is None and not xau_closed:
        # ``P1-19``: never silently fill a missing XAU leg with ``0.0`` while the
        # market is open; the caller must prove the venue is closed.
        return CatchupResult(
            catchup_bps=None,
            is_missing=True,
            missing_reason=MISSING_XAU_LEG,
            parity_move_bps=None,
            abshodeh_move_bps=None,
        )
    # Every active leg must share the exact same synchronized endpoint pair.
    end_epochs = {leg.t_end for leg in legs}
    if len(end_epochs) > 1:
        return CatchupResult(
            catchup_bps=None,
            is_missing=True,
            missing_reason=UNSYNCHRONIZED_LEADLAG_ENDPOINTS,
            parity_move_bps=None,
            abshodeh_move_bps=None,
        )
    start_epochs = {leg.t_start for leg in legs if leg.t_start is not None}
    if len(start_epochs) > 1:
        return CatchupResult(
            catchup_bps=None,
            is_missing=True,
            missing_reason=UNSYNCHRONIZED_LEADLAG_ENDPOINTS,
            parity_move_bps=None,
            abshodeh_move_bps=None,
        )
    xau_bps = 0.0 if xau_return is None else float(xau_return.return_bps)
    parity_move = xau_bps + float(herat_return.return_bps)
    abshodeh_move = float(abshodeh_return.return_bps)
    return CatchupResult(
        catchup_bps=parity_move - abshodeh_move,
        is_missing=False,
        missing_reason=None,
        parity_move_bps=parity_move,
        abshodeh_move_bps=abshodeh_move,
    )

@dataclass(frozen=True)
class GapEvent:
    """Classification of one timestamp gap against a native venue calendar."""

    venue: str
    t_prev: int
    t_curr: int
    gap_sec: int
    classification: str
    eligible_for_reopen_jump: bool
    prev_session_start_epoch: int | None
    curr_session_start_epoch: int | None

    def __post_init__(self) -> None:
        if not isinstance(self.venue, str) or not self.venue:
            raise ValueError("venue must be a non-empty string")
        _require_int(self.t_prev, "t_prev", min_value=0)
        _require_int(self.t_curr, "t_curr", min_value=0)
        _require_int(self.gap_sec, "gap_sec", min_value=0)
        if self.classification not in GAP_CLASSIFICATIONS:
            raise ValueError(f"unknown classification {self.classification!r}")
        if not isinstance(self.eligible_for_reopen_jump, bool):
            raise TypeError("eligible_for_reopen_jump must be a bool")
        for name in ("prev_session_start_epoch", "curr_session_start_epoch"):
            value = getattr(self, name)
            if value is not None:
                _require_int(value, name, min_value=0)


def classify_gap_event(
    venue: str,
    t_prev: int,
    t_curr: int,
    *,
    expected_step_sec: int = DEFAULT_EXPECTED_STEP_SEC,
    config: CalendarConfig | None = None,
) -> GapEvent:
    """Distinguish a mid-session feed outage from a cross-session reopen."""

    _require_int(t_prev, "t_prev", min_value=0)
    _require_int(t_curr, "t_curr", min_value=0)
    _require_int(expected_step_sec, "expected_step_sec", min_value=0)
    if t_curr < t_prev:
        raise ValueError("t_curr must be >= t_prev")
    gap = t_curr - t_prev
    prev_session = session_for_epoch(venue, t_prev, config)
    curr_session = session_for_epoch(venue, t_curr, config)
    prev_start = None if prev_session is None else prev_session.start_epoch
    curr_start = None if curr_session is None else curr_session.start_epoch
    if prev_session is None and curr_session is None:
        # ``P1-19``: two closed-market timestamps are never a reopen sample.
        classification = GAP_MID_SESSION_OUTAGE
        eligible = False
    elif gap <= expected_step_sec:
        classification = GAP_NORMAL
        eligible = True
    elif (
        prev_session is not None
        and curr_session is not None
        and prev_session.start_epoch == curr_session.start_epoch
    ):
        # Both endpoints sit inside the SAME open session: a feed gap, never a
        # reopen jump.  This sample must never estimate a reopen discontinuity.
        classification = GAP_MID_SESSION_OUTAGE
        eligible = False
    else:
        classification = GAP_GENUINE_REOPEN
        eligible = True
    return GapEvent(
        venue=venue,
        t_prev=t_prev,
        t_curr=t_curr,
        gap_sec=gap,
        classification=classification,
        eligible_for_reopen_jump=eligible,
        prev_session_start_epoch=prev_start,
        curr_session_start_epoch=curr_start,
    )


@dataclass(frozen=True)
class ReopenJumpSample:
    """One candidate reopen-jump observation with its return and gap class."""

    venue: str
    t_prev: int
    t_curr: int
    jump_bps: float | None
    gap_event: GapEvent | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.venue, str) or not self.venue:
            raise ValueError("venue must be a non-empty string")
        _require_int(self.t_prev, "t_prev", min_value=0)
        _require_int(self.t_curr, "t_curr", min_value=0)
        if self.jump_bps is not None:
            object.__setattr__(
                self, "jump_bps", _require_finite(self.jump_bps, "jump_bps")
            )
        if self.gap_event is not None and not isinstance(self.gap_event, GapEvent):
            raise TypeError("gap_event must be a GapEvent")

    @property
    def exclusion_reason(self) -> str | None:
        if self.gap_event is None:
            return "MISSING_GAP_CLASSIFICATION"
        # A normal intraday 300s bar is never a reopen-jump observation.
        if self.gap_event.classification == GAP_NORMAL:
            return GAP_NORMAL
        if (
            self.gap_event.prev_session_start_epoch is None
            and self.gap_event.curr_session_start_epoch is None
        ):
            return GAP_MID_SESSION_OUTAGE
        if not self.gap_event.eligible_for_reopen_jump:
            return self.gap_event.classification
        if self.jump_bps is None:
            return "MISSING_RETURN_DURING_OUTAGE"
        return None

    @property
    def is_usable(self) -> bool:
        return self.exclusion_reason is None


@dataclass(frozen=True)
class ReopenJumpSelection:
    """Partition of reopen-jump candidates into usable and excluded samples."""

    included: tuple[ReopenJumpSample, ...]
    excluded: tuple[ReopenJumpSample, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "included", tuple(self.included))
        object.__setattr__(self, "excluded", tuple(self.excluded))


def filter_reopen_jump_samples(
    samples: Iterable[ReopenJumpSample],
) -> ReopenJumpSelection:
    """Strictly exclude mid-session outage and missing-return samples."""

    included: list[ReopenJumpSample] = []
    excluded: list[ReopenJumpSample] = []
    for sample in tuple(samples):
        if not isinstance(sample, ReopenJumpSample):
            raise TypeError("samples must be ReopenJumpSample instances")
        (included if sample.is_usable else excluded).append(sample)
    return ReopenJumpSelection(included=tuple(included), excluded=tuple(excluded))

@dataclass(frozen=True)
class LeadLagHeadResult:
    """Output of one lead-lag head; never an Abshodeh total prediction."""

    head: str
    target: str
    mode: str
    enabled: bool
    delta_bps: float
    h0_center_bps: float
    baseline_preserved: bool
    benchmark_bps: Mapping[str, float]
    missing_reason: str | None
    predicts_abshodeh_return: bool = False

    def __post_init__(self) -> None:
        for name in ("head", "target", "mode"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise ValueError(f"{name} must be a non-empty string")
        if not isinstance(self.enabled, bool):
            raise TypeError("enabled must be a bool")
        object.__setattr__(
            self, "delta_bps", _require_finite(self.delta_bps, "delta_bps")
        )
        object.__setattr__(
            self, "h0_center_bps", _require_finite(self.h0_center_bps, "h0_center_bps")
        )
        if not isinstance(self.baseline_preserved, bool):
            raise TypeError("baseline_preserved must be a bool")
        if self.predicts_abshodeh_return:
            raise ContractViolation(
                "TARGET_ASSERTION", "Stage 4 lead-lag heads never predict Abshodeh"
            )
        benchmark = {
            str(key): _require_finite(value, f"benchmark_bps[{key}]")
            for key, value in dict(self.benchmark_bps).items()
        }
        object.__setattr__(
            self, "benchmark_bps", MappingProxyType(dict(sorted(benchmark.items())))
        )
        if self.missing_reason is not None and not isinstance(self.missing_reason, str):
            raise TypeError("missing_reason must be None or a string")


class UsdtHeratLeadLagHead:
    """``USDT_IRT`` -> ``HERAT_PAPER_TOMORROW`` residual lead-lag head."""

    def __init__(
        self,
        *,
        mode: str = LEADLAG_MODE_DISABLED,
        capabilities: CapabilityGrant | None = None,
        trim_bps: float = 25.0,
        fusion_weight: float = 0.5,
    ) -> None:
        if mode not in LEADLAG_MODES:
            raise ValueError(f"mode must be one of {LEADLAG_MODES}")
        self.mode = mode
        self.trim_bps = _require_positive(trim_bps, "trim_bps")
        weight = _require_finite(fusion_weight, "fusion_weight")
        if not 0.0 <= weight <= 1.0:
            raise ValueError("fusion_weight must be within [0, 1]")
        self.fusion_weight = weight
        if capabilities is None:
            capabilities = resolve_capability_grant((), declared_capabilities=())
        if not isinstance(capabilities, CapabilityGrant):
            raise TypeError("capabilities must be a CapabilityGrant")
        self.capabilities = capabilities

    @property
    def has_center(self) -> bool:
        return self.capabilities.has(CENTER_CAPABILITY)

    def evaluate(
        self,
        *,
        usdt_return: DualEndpointReturn,
        herat_return: DualEndpointReturn,
        h0_center_bps: float = 0.0,
    ) -> LeadLagHeadResult:
        if not isinstance(usdt_return, DualEndpointReturn):
            raise TypeError("usdt_return must be a DualEndpointReturn")
        if not isinstance(herat_return, DualEndpointReturn):
            raise TypeError("herat_return must be a DualEndpointReturn")
        center = _require_finite(h0_center_bps, "h0_center_bps")
        disabled = self.mode == LEADLAG_MODE_DISABLED or not self.has_center
        if disabled:
            return LeadLagHeadResult(
                head="usdt_herat_leadlag",
                target=LEADLAG_TARGET,
                mode=self.mode,
                enabled=False,
                delta_bps=0.0,
                h0_center_bps=center,
                baseline_preserved=True,
                benchmark_bps={"H0": 0.0},
                missing_reason=None,
            )
        missing = None
        for leg in (usdt_return, herat_return):
            if leg.is_missing:
                missing = leg.missing_reason
                break
        if missing is not None:
            return LeadLagHeadResult(
                head="usdt_herat_leadlag",
                target=LEADLAG_TARGET,
                mode=self.mode,
                enabled=True,
                delta_bps=0.0,
                h0_center_bps=center,
                baseline_preserved=True,
                benchmark_bps={self.mode: 0.0, "H0": 0.0},
                missing_reason=missing,
            )
        raw = float(usdt_return.return_bps)
        trimmed = math.copysign(
            min(abs(raw) * self.fusion_weight, self.trim_bps), raw
        )
        replacement = raw
        delta = (
            trimmed if self.mode == LEADLAG_MODE_TRIMMED_FUSION else replacement
        )
        return LeadLagHeadResult(
            head="usdt_herat_leadlag",
            target=LEADLAG_TARGET,
            mode=self.mode,
            enabled=True,
            delta_bps=delta,
            h0_center_bps=center,
            baseline_preserved=False,
            benchmark_bps={
                LEADLAG_MODE_TRIMMED_FUSION: trimmed,
                LEADLAG_MODE_REPLACEMENT: replacement,
                "H0": 0.0,
            },
            missing_reason=None,
        )


class ParityCatchup5mHead:
    """``5m`` parity catch-up versus Abshodeh bubble move (``bubble_delta``)."""

    def __init__(
        self,
        *,
        mode: str = CATCHUP_MODE_DISABLED,
        capabilities: CapabilityGrant | None = None,
    ) -> None:
        if mode not in CATCHUP_MODES:
            raise ValueError(f"mode must be one of {CATCHUP_MODES}")
        self.mode = mode
        if capabilities is None:
            capabilities = resolve_capability_grant((), declared_capabilities=())
        if not isinstance(capabilities, CapabilityGrant):
            raise TypeError("capabilities must be a CapabilityGrant")
        self.capabilities = capabilities

    @property
    def has_center(self) -> bool:
        return self.capabilities.has(CENTER_CAPABILITY)

    def evaluate(
        self,
        *,
        usdt_return: DualEndpointReturn,
        herat_return: DualEndpointReturn,
        abshodeh_return: DualEndpointReturn,
        xau_return: DualEndpointReturn | None = None,
        xau_closed: bool = False,
        b0_mr_center_bps: float = 0.0,
    ) -> LeadLagHeadResult:
        for name, leg in (
            ("usdt_return", usdt_return),
            ("herat_return", herat_return),
            ("abshodeh_return", abshodeh_return),
        ):
            if not isinstance(leg, DualEndpointReturn):
                raise TypeError(f"{name} must be a DualEndpointReturn")
        if xau_return is not None and not isinstance(xau_return, DualEndpointReturn):
            raise TypeError("xau_return must be a DualEndpointReturn")
        if not isinstance(xau_closed, bool):
            raise TypeError("xau_closed must be a bool")
        b0_mr = _require_finite(b0_mr_center_bps, "b0_mr_center_bps")
        if self.mode == CATCHUP_MODE_DISABLED or not self.has_center:
            return LeadLagHeadResult(
                head="parity_catchup_5m",
                target=CATCHUP_TARGET,
                mode=self.mode,
                enabled=False,
                delta_bps=0.0,
                h0_center_bps=0.0,
                baseline_preserved=True,
                benchmark_bps={"B0_mr": b0_mr, "B0_zero": 0.0},
                missing_reason=None,
            )
        # ``P1-19``: USDT is never an XAU substitute.  The parity catch-up only
        # needs XAU + Herat + Abshodeh, so a missing USDT leg on its own cannot
        # disable an otherwise valid parity estimate.
        catchup = compute_parity_catchup_5m(
            herat_return=herat_return,
            abshodeh_return=abshodeh_return,
            xau_return=xau_return,
            xau_closed=xau_closed,
        )
        if catchup.is_missing:
            return LeadLagHeadResult(
                head="parity_catchup_5m",
                target=CATCHUP_TARGET,
                mode=self.mode,
                enabled=True,
                delta_bps=0.0,
                h0_center_bps=0.0,
                baseline_preserved=True,
                benchmark_bps={
                    CATCHUP_MODE_ACTIVE: 0.0,
                    "B0_mr": b0_mr,
                    "B0_zero": 0.0,
                },
                missing_reason=catchup.missing_reason,
            )
        delta = float(catchup.catchup_bps)
        return LeadLagHeadResult(
            head="parity_catchup_5m",
            target=CATCHUP_TARGET,
            mode=self.mode,
            enabled=True,
            delta_bps=delta,
            h0_center_bps=0.0,
            baseline_preserved=False,
            benchmark_bps={
                CATCHUP_MODE_ACTIVE: delta,
                "B0_mr": b0_mr,
                "B0_zero": 0.0,
            },
            missing_reason=None,
        )

def build_residual_shift_message(
    *,
    cycle: CycleSnapshot,
    decision: DecisionSpec,
    artifact_id: str,
    target: str,
    variant: str,
    delta_bps: float,
    support: int = 1,
    evidence_ids: Sequence[str] = (),
    capabilities: CapabilityGrant | None = None,
) -> PodMessage:
    """Emit a valid Stage 0 ``RESIDUAL_SHIFT`` message for a factor target."""

    if not isinstance(cycle, CycleSnapshot):
        raise TypeError("cycle must be a CycleSnapshot")
    if not isinstance(decision, DecisionSpec):
        raise TypeError("decision must be a DecisionSpec")
    if target not in COMPONENT_TARGETS:
        raise ContractViolation(
            "TARGET_ASSERTION", f"factor target {target!r} required for residual shift"
        )
    _require_finite(delta_bps, "delta_bps")
    _require_int(support, "support", min_value=0)
    decision.validate_against_cycle(cycle)
    if capabilities is None:
        capabilities = resolve_capability_grant(
            (CENTER_CAPABILITY,), declared_capabilities=(CENTER_CAPABILITY,)
        )
    if not isinstance(capabilities, CapabilityGrant):
        raise TypeError("capabilities must be a CapabilityGrant")
    authority = AuthorityKey(
        source="POD_WAVE2",
        variant=variant,
        model_version="wave2-leadlag-1",
        feature_version="stage4",
        output_kind="RESIDUAL_SHIFT",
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
        output_kind="RESIDUAL_SHIFT",
        target=target,
        predicts_abshodeh_return=False,
        capabilities=capabilities,
        quantiles_bps=None,
        evidence_ids=tuple(evidence_ids),
        delta_bps=float(delta_bps),
    )


__all__ = [
    "AssetBarPoint",
    "CATCHUP_MODES",
    "CATCHUP_MODE_ACTIVE",
    "CATCHUP_MODE_DISABLED",
    "CATCHUP_TARGET",
    "CatchupResult",
    "DEFAULT_EXPECTED_STEP_SEC",
    "DEFAULT_LOOKBACK_SEC",
    "DEFAULT_MAX_END_AGE_SEC",
    "DEFAULT_TOL_SEC",
    "DualEndpointReturn",
    "GAP_CLASSIFICATIONS",
    "GAP_GENUINE_REOPEN",
    "GAP_MID_SESSION_OUTAGE",
    "GAP_NORMAL",
    "GapEvent",
    "LEADLAG_MODES",
    "LEADLAG_MODE_DISABLED",
    "LEADLAG_MODE_REPLACEMENT",
    "LEADLAG_MODE_TRIMMED_FUSION",
    "LEADLAG_TARGET",
    "LeadLagHeadResult",
    "MISSING_END_ENDPOINT",
    "MISSING_STALE_END_ENDPOINT",
    "MISSING_STALE_START_ENDPOINT",
    "MISSING_START_ENDPOINT",
    "MISSING_XAU_LEG",
    "UNSYNCHRONIZED_LEADLAG_ENDPOINTS",
    "ParityCatchup5mHead",
    "ReopenJumpSample",
    "ReopenJumpSelection",
    "UsdtHeratLeadLagHead",
    "build_residual_shift_message",
    "classify_gap_event",
    "compute_catchup_usdt_minus_herat_5m",
    "compute_dual_endpoint_return",
    "compute_parity_catchup_5m",
    "filter_reopen_jump_samples",
]
