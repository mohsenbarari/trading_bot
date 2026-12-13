"""Signed settlement lag and synchronized multi-leg evaluation (Stage 0).

The lag law is strictly signed: ``lag = matched_close - target_close`` with no
``abs()``.  The exactness of a bar is decided by ``bar_close_epoch`` only; the
label knowledge time is carried separately as ``available_epoch`` so an exact
bar arriving late remains an exact mark with later label availability.

Every record is frozen.  Evaluation never mutates the input candidates or any
historical ledger.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
import math
from types import MappingProxyType
from typing import Any

from .clock_calendar import (
    VENUE_GLOBAL_XAU,
    VENUE_HERAT_FX,
    VENUE_TEHRAN_ABSHODEH,
    normalize_venue,
)

ABSHODEH = "ABSHODEH"
HERAT = "HERAT"
XAU = "XAU"
SETTLEMENT_VENUES = (ABSHODEH, HERAT, XAU)

_VENUE_TO_CALENDAR = {
    ABSHODEH: VENUE_TEHRAN_ABSHODEH,
    HERAT: VENUE_HERAT_FX,
    XAU: VENUE_GLOBAL_XAU,
}

LAG_TOLERANCE_SECONDS = 600

STATUS_EXACT = "EXACT"
STATUS_TOLERATED_DELAYED = "TOLERATED_DELAYED"
STATUS_EARLY = "EARLY"
STATUS_TOO_LATE = "TOO_LATE"
STATUS_MISSING = "MISSING"
STATUS_CLOSED = "CLOSED"
STATUS_PENDING = "PENDING"
STATUS_REVISED = "REVISED"
STATUS_UNSYNCHRONIZED = "UNSYNCHRONIZED"
STATUS_TARGET_MISMATCH = "TARGET_MISMATCH"


def normalize_settlement_venue(venue: str) -> str:
    try:
        calendar_venue = normalize_venue(venue)
    except ValueError as exc:
        raise ValueError(f"unknown settlement venue {venue!r}") from exc
    for name, mapped in _VENUE_TO_CALENDAR.items():
        if mapped == calendar_venue:
            return name
    raise ValueError(f"unknown settlement venue {venue!r}")


def _require_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}")
    return value


def classify_settlement_lag(lag: int | None) -> str:
    """Signed classification with no ``abs()``."""

    if lag is None:
        return STATUS_MISSING
    if isinstance(lag, bool) or not isinstance(lag, int):
        raise TypeError("lag must be an int or None")
    if lag < 0:
        return STATUS_EARLY
    if lag == 0:
        return STATUS_EXACT
    if lag <= LAG_TOLERANCE_SECONDS:
        return STATUS_TOLERATED_DELAYED
    return STATUS_TOO_LATE


@dataclass(frozen=True)
class ClosedBarCandidate:
    """A closed bar offered as settlement evidence for one venue."""

    venue: str
    bar_close_epoch: int
    price: float
    available_epoch: int
    revision: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "venue", normalize_settlement_venue(self.venue))
        _require_int(self.bar_close_epoch, "bar_close_epoch", min_value=0)
        _require_int(self.available_epoch, "available_epoch", min_value=0)
        _require_int(self.revision, "revision", min_value=0)
        if self.available_epoch < self.bar_close_epoch:
            raise ValueError(
                "available_epoch cannot precede bar_close_epoch for a closed bar"
            )
        if isinstance(self.price, bool) or not isinstance(self.price, (int, float)):
            raise TypeError("price must be numeric")
        if not math.isfinite(float(self.price)) or float(self.price) <= 0.0:
            raise ValueError("price must be a finite positive number")
        object.__setattr__(self, "price", float(self.price))


@dataclass(frozen=True)
class SettledLeg:
    """One venue's settlement outcome inside a synchronized record."""

    venue: str
    is_open: bool
    bar_close_epoch: int | None
    price: float | None
    available_epoch: int | None
    lag_seconds: int | None
    status: str
    label_available_epoch: int | None
    excluded_from_exact_denominator: bool
    revision: int
    reason: str


@dataclass(frozen=True)
class SettlementRecord:
    """Immutable settlement evaluation for one cycle horizon."""

    origin_close_epoch: int
    horizon_minutes: int
    target_close_epoch: int
    legs: Mapping[str, SettledLeg]
    common_matched_close_epoch: int | None
    settlement_status: str
    label_available_epoch: int | None
    exact_eligible: bool
    synchronized: bool
    delayed: bool
    reasons: tuple[str, ...]

    def leg(self, venue: str) -> SettledLeg:
        return self.legs[normalize_settlement_venue(venue)]

    def open_legs(self) -> tuple[SettledLeg, ...]:
        return tuple(
            leg for leg in self.legs.values() if leg.is_open
        )

    def exact_legs(self) -> tuple[SettledLeg, ...]:
        return tuple(
            leg for leg in self.legs.values() if leg.status == STATUS_EXACT
        )

    def delayed_legs(self) -> tuple[SettledLeg, ...]:
        return tuple(
            leg for leg in self.legs.values() if leg.status == STATUS_TOLERATED_DELAYED
        )


def _normalize_open_venues(
    open_venues: Iterable[str] | Mapping[str, bool],
) -> frozenset[str]:
    if isinstance(open_venues, Mapping):
        values = [venue for venue, is_open in open_venues.items() if is_open]
    else:
        if isinstance(open_venues, (str, bytes)):
            raise TypeError("open_venues must be an iterable of venue names")
        values = list(open_venues)
    return frozenset(normalize_settlement_venue(venue) for venue in values)


def _select_candidate(
    candidates: Sequence[ClosedBarCandidate], target_close_epoch: int
) -> ClosedBarCandidate | None:
    """Prefer the earliest post-target bar before falling back to early bars.

    Using signed offsets ensures an older pre-target bar (e.g. ``-300s``)
    never hides a valid post-target ``[0, +600s]`` match, while streams
    containing *only* pre-target bars still surface ``EARLY`` cleanly.
    """
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda candidate: (
            candidate.bar_close_epoch < target_close_epoch,
            (
                candidate.bar_close_epoch - target_close_epoch
                if candidate.bar_close_epoch >= target_close_epoch
                else target_close_epoch - candidate.bar_close_epoch
            ),
            -candidate.revision,
            candidate.available_epoch,
        ),
    )


def evaluate_settlement(
    *,
    origin_close_epoch: int,
    horizon_minutes: int,
    target_close_epoch: int,
    candidates: Sequence[ClosedBarCandidate] = (),
    open_venues: Iterable[str] | Mapping[str, bool] = (),
    now_epoch: int | None = None,
) -> SettlementRecord:
    """Evaluate one horizon's settlement across all currently open legs."""

    _require_int(origin_close_epoch, "origin_close_epoch", min_value=0)
    _require_int(horizon_minutes, "horizon_minutes")
    if horizon_minutes not in (30, 60, 240):
        raise ValueError("horizon_minutes must be 30, 60 or 240")
    _require_int(target_close_epoch, "target_close_epoch", min_value=0)
    if now_epoch is not None:
        _require_int(now_epoch, "now_epoch", min_value=0)
    expected_target = origin_close_epoch + 60 * horizon_minutes

    grouped: dict[str, list[ClosedBarCandidate]] = {
        venue: [] for venue in SETTLEMENT_VENUES
    }
    for candidate in candidates:
        if not isinstance(candidate, ClosedBarCandidate):
            raise TypeError("candidates must be ClosedBarCandidate instances")
        grouped[candidate.venue].append(candidate)
    open_set = _normalize_open_venues(open_venues)
    reasons: list[str] = []
    legs: dict[str, SettledLeg] = {}

    if target_close_epoch != expected_target:
        for venue in SETTLEMENT_VENUES:
            is_open = venue in open_set
            legs[venue] = SettledLeg(
                venue=venue,
                is_open=is_open,
                bar_close_epoch=None,
                price=None,
                available_epoch=None,
                lag_seconds=None,
                status=STATUS_TARGET_MISMATCH if is_open else STATUS_CLOSED,
                label_available_epoch=None,
                excluded_from_exact_denominator=True,
                revision=0,
                reason=(
                    f"TARGET_MISMATCH:{target_close_epoch}!={expected_target}"
                    if is_open
                    else "VENUE_CLOSED_AT_TARGET"
                ),
            )
        return SettlementRecord(
            origin_close_epoch=origin_close_epoch,
            horizon_minutes=horizon_minutes,
            target_close_epoch=target_close_epoch,
            legs=MappingProxyType(legs),
            common_matched_close_epoch=None,
            settlement_status=STATUS_TARGET_MISMATCH,
            label_available_epoch=None,
            exact_eligible=False,
            synchronized=False,
            delayed=False,
            reasons=(
                f"TARGET_MISMATCH:{target_close_epoch}!={expected_target}",
            ),
        )

    for venue in SETTLEMENT_VENUES:
        is_open = venue in open_set
        # ``P0-06``: a revision that only becomes available after ``now_epoch``
        # cannot retroactively change an earlier settlement snapshot.
        visible_candidates = [
            candidate
            for candidate in grouped[venue]
            if now_epoch is None or candidate.available_epoch <= now_epoch
        ]
        selected = _select_candidate(visible_candidates, target_close_epoch)
        if not is_open:
            legs[venue] = SettledLeg(
                venue=venue,
                is_open=False,
                bar_close_epoch=None,
                price=None,
                available_epoch=None,
                lag_seconds=None,
                status=STATUS_CLOSED,
                label_available_epoch=None,
                excluded_from_exact_denominator=True,
                revision=0,
                reason="VENUE_CLOSED_AT_TARGET",
            )
            continue
        if now_epoch is not None and now_epoch < target_close_epoch:
            legs[venue] = SettledLeg(
                venue=venue,
                is_open=True,
                bar_close_epoch=None,
                price=None,
                available_epoch=None,
                lag_seconds=None,
                status=STATUS_PENDING,
                label_available_epoch=None,
                excluded_from_exact_denominator=True,
                revision=0,
                reason="NOW_BEFORE_TARGET_CLOSE",
            )
            continue
        if selected is None:
            legs[venue] = SettledLeg(
                venue=venue,
                is_open=True,
                bar_close_epoch=None,
                price=None,
                available_epoch=None,
                lag_seconds=None,
                status=STATUS_MISSING,
                label_available_epoch=None,
                excluded_from_exact_denominator=True,
                revision=0,
                reason="NO_CLOSED_BAR",
            )
            continue
        lag = selected.bar_close_epoch - target_close_epoch
        if selected.revision > 0:
            status = STATUS_REVISED
            reason = f"BAR_REVISION_AFTER_SETTLEMENT:{selected.revision}"
        else:
            status = classify_settlement_lag(lag)
            reason = f"SIGNED_LAG:{lag}"
        legs[venue] = SettledLeg(
            venue=venue,
            is_open=True,
            bar_close_epoch=selected.bar_close_epoch,
            price=selected.price,
            available_epoch=selected.available_epoch,
            lag_seconds=lag,
            status=status,
            label_available_epoch=selected.available_epoch,
            excluded_from_exact_denominator=status != STATUS_EXACT,
            revision=selected.revision,
            reason=reason,
        )

    # Synchronized open legs must share the identical common matched close.
    participants = [
        leg
        for leg in legs.values()
        if leg.is_open
        and leg.bar_close_epoch is not None
        and leg.status != STATUS_REVISED
    ]
    unsynchronized = False
    common_matched_close: int | None = None
    if participants:
        reference = legs[ABSHODEH]
        if (
            reference.is_open
            and reference.bar_close_epoch is not None
            and reference.status != STATUS_REVISED
        ):
            reference_close = reference.bar_close_epoch
        else:
            reference_close = participants[0].bar_close_epoch
        if all(leg.bar_close_epoch == reference_close for leg in participants):
            common_matched_close = reference_close
        else:
            unsynchronized = True
            observed = sorted(
                {leg.bar_close_epoch for leg in participants if leg.bar_close_epoch}
            )
            reasons.append(f"UNSYNCHRONIZED_CLOSES:{observed}")
            for leg in participants:
                if leg.bar_close_epoch != reference_close:
                    legs[leg.venue] = replace(
                        leg,
                        status=STATUS_UNSYNCHRONIZED,
                        excluded_from_exact_denominator=True,
                        reason=(
                            f"UNSYNCHRONIZED:{leg.bar_close_epoch}!={reference_close}"
                        ),
                    )

    open_legs = [leg for leg in legs.values() if leg.is_open]
    statuses = {leg.status for leg in open_legs}
    if not open_legs:
        settlement_status = STATUS_CLOSED
    elif STATUS_PENDING in statuses:
        settlement_status = STATUS_PENDING
    elif unsynchronized or STATUS_UNSYNCHRONIZED in statuses:
        settlement_status = STATUS_UNSYNCHRONIZED
    elif STATUS_EARLY in statuses:
        settlement_status = STATUS_EARLY
    elif STATUS_TOO_LATE in statuses:
        settlement_status = STATUS_TOO_LATE
    elif STATUS_REVISED in statuses:
        settlement_status = STATUS_REVISED
    elif STATUS_MISSING in statuses:
        settlement_status = STATUS_MISSING
    elif statuses <= {STATUS_EXACT}:
        settlement_status = STATUS_EXACT
    elif statuses <= {STATUS_EXACT, STATUS_TOLERATED_DELAYED}:
        settlement_status = STATUS_TOLERATED_DELAYED
    else:
        settlement_status = STATUS_MISSING

    for leg in open_legs:
        if leg.status != STATUS_EXACT and leg.reason:
            reasons.append(f"{leg.venue}:{leg.reason}")
    available = [
        leg.available_epoch for leg in open_legs if leg.available_epoch is not None
    ]
    label_available_epoch = max(available) if available else None
    return SettlementRecord(
        origin_close_epoch=origin_close_epoch,
        horizon_minutes=horizon_minutes,
        target_close_epoch=target_close_epoch,
        legs=MappingProxyType(legs),
        common_matched_close_epoch=common_matched_close,
        settlement_status=settlement_status,
        label_available_epoch=label_available_epoch,
        exact_eligible=settlement_status == STATUS_EXACT,
        synchronized=bool(not unsynchronized and common_matched_close is not None),
        delayed=settlement_status == STATUS_TOLERATED_DELAYED,
        reasons=tuple(dict.fromkeys(reasons)),
    )


def is_label_visible_at_cutoff(
    record: SettlementRecord, cutoff_epoch: int
) -> bool:
    """A label is visible only when both the target and the label are known."""

    if not isinstance(record, SettlementRecord):
        raise TypeError("record must be a SettlementRecord")
    _require_int(cutoff_epoch, "cutoff_epoch", min_value=0)
    if record.label_available_epoch is None:
        return False
    return (
        record.target_close_epoch <= cutoff_epoch
        and record.label_available_epoch <= cutoff_epoch
    )



