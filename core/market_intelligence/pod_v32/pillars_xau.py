"""Pure XAU technical and global-news pillars plus shared pillar primitives.

This module is pure Python standard library.  It defines the immutable
``PillarContribution`` contract (residual shift only, never a total Abshodeh
prediction), the two explicit deletion semantics used by all three desks and
the XAU desk pillars.

Deletion semantics
------------------
``DELETE_FAMILY_AND_DESCENDANTS``
    Removes the pillar's evidence *and* its downstream consumers: the emitted
    residual collapses to zero and the contribution is marked unavailable.
``DISABLE_FINAL_RESIDUAL_ONLY``
    Zeros only the final residual shift while retaining structural upstream
    inputs (raw evidence, availability, sigma floor) for attribution.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import math
from types import MappingProxyType
from typing import Any

from .contracts import (
    COMPONENT_TARGETS,
    AuthorityKey,
    ContractViolation,
    CycleSnapshot,
    DecisionSpec,
    PodMessage,
    VALID_VALIDITY,
    resolve_capability_grant,
    validate_quantiles,
)

DELETE_FAMILY_AND_DESCENDANTS = "DELETE_FAMILY_AND_DESCENDANTS"
DISABLE_FINAL_RESIDUAL_ONLY = "DISABLE_FINAL_RESIDUAL_ONLY"
DELETION_MODES: tuple[str, ...] = (
    DELETE_FAMILY_AND_DESCENDANTS,
    DISABLE_FINAL_RESIDUAL_ONLY,
)

TARGET_XAU = "xau_ret"
TARGET_HERAT = "herat_ret"
TARGET_BUBBLE = "bubble_delta"

VALIDITY_VALID = "VALID"
VALIDITY_PARTIAL = "PARTIAL"
VALIDITY_STALE = "STALE"
VALIDITY_UNAVAILABLE = "UNAVAILABLE"
PILLAR_VALIDITIES: tuple[str, ...] = (
    VALIDITY_VALID,
    VALIDITY_PARTIAL,
    VALIDITY_STALE,
    VALIDITY_UNAVAILABLE,
)

QUANTILE_SCALE = (
    ("P10", -1.2815515655446004),
    ("P25", -0.6744897501960817),
    ("P75", 0.6744897501960817),
    ("P90", 1.2815515655446004),
)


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


def _std(values: Sequence[float]) -> float:
    if len(values) < 2:
        return 0.0
    center = _mean(values)
    return math.sqrt(
        math.fsum((value - center) ** 2 for value in values) / len(values)
    )


def _freeze_str_tuple(values: Iterable[Any], name: str) -> tuple[str, ...]:
    frozen = tuple(str(item) for item in values)
    for item in frozen:
        if not item:
            raise ValueError(f"{name} entries must be non-empty strings")
    return frozen


def _validate_deletion_mode(mode: str | None) -> str | None:
    if mode is None:
        return None
    if mode not in DELETION_MODES:
        raise ContractViolation(
            "UNKNOWN_DELETION_MODE", f"{mode!r} not in {DELETION_MODES}"
        )
    return mode


def _capabilities():
    return resolve_capability_grant(
        ("center", "scale"), declared_capabilities=("center", "scale")
    )


def _expand_deletion_targets(
    contributions: Sequence["PillarContribution"],
    initial: Iterable[str],
    deletion_mode: str | None,
) -> set[str]:
    """Transitive closure of deletion targets under family deletion.

    ``P1-12``: deleting a family must also delete every downstream consumer it
    feeds.  Other deletion modes return the explicit target set unchanged.
    """

    targets = {str(item) for item in initial}
    if deletion_mode != DELETE_FAMILY_AND_DESCENDANTS:
        return targets
    by_id = {contribution.pillar_id: contribution for contribution in contributions}
    changed = True
    while changed:
        changed = False
        for pillar_id in tuple(targets):
            contribution = by_id.get(pillar_id)
            if contribution is None:
                continue
            for downstream in contribution.downstream_ids:
                if downstream not in targets:
                    targets.add(downstream)
                    changed = True
    return targets


@dataclass(frozen=True)
class PillarContribution:
    """One typed pillar residual contribution convertible to a ``PodMessage``."""

    pillar_id: str
    target: str
    delta_bps: float
    sigma_bps: float
    evidence_ids: tuple[str, ...] = ()
    common_cause_ids: tuple[str, ...] = ()
    participates_in_directional_vote: bool = True
    available: bool = True
    validity: str = VALIDITY_VALID
    meta: Mapping[str, Any] = field(default_factory=dict)
    is_time_pillar: bool = False
    predicts_abshodeh_return: bool = False
    downstream_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.pillar_id, str) or not self.pillar_id:
            raise ValueError("pillar_id must be a non-empty string")
        if self.target not in COMPONENT_TARGETS:
            raise ContractViolation(
                "PILLAR_TARGET_ASSERTION",
                f"pillar target must be a component target, got {self.target!r}",
            )
        if self.predicts_abshodeh_return:
            raise ContractViolation(
                "PILLAR_TARGET_ASSERTION",
                "pillars are factor residuals and cannot predict abshodeh_total",
            )
        if not isinstance(self.participates_in_directional_vote, bool):
            raise TypeError("participates_in_directional_vote must be a bool")
        if not isinstance(self.is_time_pillar, bool):
            raise TypeError("is_time_pillar must be a bool")
        if not isinstance(self.available, bool):
            raise TypeError("available must be a bool")
        if self.is_time_pillar and self.participates_in_directional_vote:
            raise ContractViolation(
                "TIME_PILLAR_CANNOT_VOTE",
                "time pillars are hard-locked out of the directional vote",
            )
        if self.validity not in PILLAR_VALIDITIES:
            raise ContractViolation(
                "UNKNOWN_PILLAR_VALIDITY",
                f"{self.validity!r} not in {PILLAR_VALIDITIES}",
            )
        delta = _require_finite(self.delta_bps, "delta_bps")
        sigma = _require_finite(self.sigma_bps, "sigma_bps")
        if sigma < 0.0:
            raise ValueError("sigma_bps must be >= 0")
        if not isinstance(self.meta, Mapping):
            raise TypeError("meta must be a mapping")
        object.__setattr__(self, "delta_bps", delta)
        object.__setattr__(self, "sigma_bps", sigma)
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
        object.__setattr__(
            self, "meta", MappingProxyType(dict(sorted(self.meta.items())))
        )

    @property
    def effective_delta_bps(self) -> float:
        """Zero whenever the pillar carries no authority."""

        if not self.available or self.validity == VALIDITY_UNAVAILABLE:
            return 0.0
        return self.delta_bps

    def disabled(self, mode: str) -> "PillarContribution":
        """Apply one of the two explicit ablation semantics."""

        _validate_deletion_mode(mode)
        meta = dict(self.meta)
        meta["deletion_mode"] = mode
        if mode == DELETE_FAMILY_AND_DESCENDANTS:
            meta["evidence_removed"] = True
            meta["structural_retained"] = False
            return PillarContribution(
                pillar_id=self.pillar_id,
                target=self.target,
                delta_bps=0.0,
                # ``P1-12``: family deletion removes the structural scale too.
                sigma_bps=0.0,
                evidence_ids=(),
                common_cause_ids=(),
                participates_in_directional_vote=self.participates_in_directional_vote,
                available=False,
                validity=VALIDITY_UNAVAILABLE,
                meta=meta,
                is_time_pillar=self.is_time_pillar,
                predicts_abshodeh_return=self.predicts_abshodeh_return,
                downstream_ids=self.downstream_ids,
            )
        meta["evidence_removed"] = False
        meta["structural_retained"] = True
        meta["final_residual_zeroed"] = True
        return PillarContribution(
            pillar_id=self.pillar_id,
            target=self.target,
            delta_bps=0.0,
            sigma_bps=self.sigma_bps,
            evidence_ids=self.evidence_ids,
            common_cause_ids=self.common_cause_ids,
            participates_in_directional_vote=self.participates_in_directional_vote,
            available=True,
            validity=self.validity,
            meta=meta,
            is_time_pillar=self.is_time_pillar,
            predicts_abshodeh_return=self.predicts_abshodeh_return,
            downstream_ids=self.downstream_ids,
        )


    def to_pod_message(
        self,
        cycle: CycleSnapshot,
        decision: DecisionSpec,
        *,
        source: str,
        variant: str,
        model_version: str,
        policy_version: str = "v32-stage2-1",
    ) -> PodMessage:
        """Emit a valid Stage 0 residual-shift message inside the decision chain."""

        decision.validate_against_cycle(cycle)
        sigma = max(0.0, float(self.sigma_bps))
        p50 = 0.0 if not self.available else float(self.delta_bps)
        quantiles = {
            "P10": p50 + QUANTILE_SCALE[0][1] * sigma,
            "P25": p50 + QUANTILE_SCALE[1][1] * sigma,
            "P50": p50,
            "P75": p50 + QUANTILE_SCALE[2][1] * sigma,
            "P90": p50 + QUANTILE_SCALE[3][1] * sigma,
        }
        validate_quantiles(quantiles)
        authority = AuthorityKey(
            source=source,
            variant=variant,
            model_version=model_version,
            feature_version="stage2-pillar-1",
            output_kind="RESIDUAL_SHIFT",
            target=self.target,
            horizon=str(decision.horizon_minutes),
            three_venue_state="|".join(
                f"{venue}_UNKNOWN" for venue in ("TEHRAN", "HERAT", "XAU")
            ),
            availability_mask="1" if self.available else "0",
            policy_version=policy_version,
        )
        return PodMessage(
            artifact_id=(
                f"{source}:{variant}:{decision.decision_id}:{self.pillar_id}"
            ),
            cycle_id=decision.cycle_id,
            decision_id=decision.decision_id,
            authority_key=authority,
            emitted_epoch=decision.origin_close_epoch,
            first_readable_epoch=decision.origin_close_epoch,
            expiry_epoch=decision.decision_deadline_epoch,
            model_available=True,
            units="bps",
            validity=VALID_VALIDITY,
            support=max(0, len(self.evidence_ids)),
            output_kind="RESIDUAL_SHIFT",
            target=self.target,
            predicts_abshodeh_return=False,
            capabilities=_capabilities(),
            quantiles_bps=quantiles,
            evidence_ids=self.evidence_ids,
            common_cause_ids=self.common_cause_ids,
        )


def _trim_common_causes(
    contributions: Sequence[PillarContribution],
) -> dict[str, float]:
    """Trim shared-cause double counting without any ``if/elif`` blind spot.

    Every cause is attributed permutation-invariantly to the single pillar with
    the largest per-cause absolute magnitude (deterministic tie-break by
    ``pillar_id``).  A pillar keeps only the fraction of its own causes for
    which it is the strongest source.
    """

    best_owner: dict[str, tuple[float, str]] = {}
    for contribution in contributions:
        causes = contribution.common_cause_ids
        if not causes:
            continue
        magnitude = abs(contribution.effective_delta_bps) / len(causes)
        for cause in causes:
            candidate = (magnitude, contribution.pillar_id)
            current = best_owner.get(cause)
            if current is None or candidate > current:
                best_owner[cause] = candidate

    trimmed: dict[str, float] = {}
    for contribution in contributions:
        delta = contribution.effective_delta_bps
        causes = contribution.common_cause_ids
        if not causes:
            trimmed[contribution.pillar_id] = delta
            continue
        owned = sum(
            1
            for cause in causes
            if best_owner.get(cause, (0.0, ""))[1] == contribution.pillar_id
        )
        trimmed[contribution.pillar_id] = delta * (owned / len(causes))
    return trimmed


@dataclass(frozen=True)
class PillarBundle:
    """A combined set of pillar contributions for one desk and horizon."""

    desk: str
    target: str
    contributions: Mapping[str, PillarContribution]
    combined_delta_bps: float
    combined_sigma_bps: float
    deletion_mode: str | None = None
    removed: tuple[str, ...] = ()
    trim_applied: bool = False

    def __post_init__(self) -> None:
        frozen = dict(self.contributions)
        for key, contribution in frozen.items():
            if key != contribution.pillar_id:
                raise ValueError(
                    f"contribution key {key!r} != pillar_id "
                    f"{contribution.pillar_id!r}"
                )
            if contribution.target != self.target:
                raise ValueError(
                    f"pillar {key!r} target {contribution.target!r} != "
                    f"desk target {self.target!r}"
                )
        object.__setattr__(self, "contributions", MappingProxyType(dict(sorted(frozen.items()))))
        for name in ("combined_delta_bps", "combined_sigma_bps"):
            object.__setattr__(
                self, name, _require_finite(getattr(self, name), name)
            )
        if self.combined_sigma_bps < 0.0:
            raise ValueError("combined_sigma_bps must be >= 0")
        object.__setattr__(
            self, "removed", _freeze_str_tuple(self.removed, "removed")
        )
        _validate_deletion_mode(self.deletion_mode)

    def contribution(self, pillar_id: str) -> PillarContribution:
        try:
            return self.contributions[pillar_id]
        except KeyError as exc:
            raise KeyError(f"no pillar {pillar_id!r} in bundle") from exc


# ---------------------------------------------------------------------------
# XAU desk pillars
# ---------------------------------------------------------------------------

XAU_TIMEFRAMES: Mapping[str, int] = MappingProxyType(
    {"15m": 900, "1h": 3600, "4h": 14400}
)
MAX_XAU_PILLAR_BPS = 45.0


@dataclass(frozen=True)
class XauBar:
    bar_close_epoch: int
    open: float
    high: float
    low: float
    close: float
    bar_seconds: int = 900

    def __post_init__(self) -> None:
        _require_int(self.bar_close_epoch, "bar_close_epoch", min_value=0)
        _require_int(self.bar_seconds, "bar_seconds", min_value=1)
        for name in ("open", "high", "low", "close"):
            value = _require_finite(getattr(self, name), name)
            if value <= 0.0:
                raise ValueError(f"{name} must be positive")
            object.__setattr__(self, name, value)
        if self.high < self.low:
            raise ValueError("high must be >= low")


def _coerce_xau_bar(bar: Any) -> XauBar:
    if isinstance(bar, XauBar):
        return bar
    if isinstance(bar, Mapping):
        close = bar["close"]
        return XauBar(
            bar_close_epoch=bar["bar_close_epoch"],
            open=bar.get("open", close),
            high=bar.get("high", close),
            low=bar.get("low", close),
            close=close,
            bar_seconds=bar.get("bar_seconds", 900),
        )
    if isinstance(bar, (tuple, list)) and len(bar) in (2, 6):
        if len(bar) == 2:
            return XauBar(bar[0], bar[1], bar[1], bar[1], bar[1], 900)
        return XauBar(bar[0], bar[1], bar[2], bar[3], bar[4], bar[5])
    raise TypeError("bars must be XauBar, mappings or tuples")


def _resample(bars: Sequence[XauBar], seconds: int) -> tuple[XauBar, ...]:
    """Resample a closed-bar stream into a coarser timeframe deterministically.

    ``P1-14``: bars are deduplicated by close epoch and grouped by a fixed clock
    bucket.  A bucket that is missing any expected sub-bar is dropped instead of
    sliding subsequent hours across the data gap.
    """

    ordered = sorted(bars, key=lambda bar: bar.bar_close_epoch)
    if not ordered:
        return ()
    deduped: dict[int, XauBar] = {}
    for bar in ordered:
        deduped[bar.bar_close_epoch] = bar
    ordered = [deduped[stamp] for stamp in sorted(deduped)]
    base = max(1, ordered[0].bar_seconds)
    if base >= seconds:
        return tuple(ordered)
    chunk = max(1, seconds // base)
    if chunk == 1:
        return tuple(ordered)
    buckets: dict[int, list[XauBar]] = {}
    bucket_order: list[int] = []
    for bar in ordered:
        bucket = (
            (bar.bar_close_epoch - 1) // seconds
            if bar.bar_close_epoch > 0
            else 0
        )
        if bucket not in buckets:
            buckets[bucket] = []
            bucket_order.append(bucket)
        buckets[bucket].append(bar)
    resampled: list[XauBar] = []
    for bucket in bucket_order:
        group = buckets[bucket]
        if len(group) < chunk:
            # Incomplete bucket: drop it, never slide across the gap.
            continue
        resampled.append(
            XauBar(
                bar_close_epoch=group[-1].bar_close_epoch,
                open=group[0].open,
                high=max(bar.high for bar in group),
                low=min(bar.low for bar in group),
                close=group[-1].close,
                bar_seconds=seconds,
            )
        )
    return tuple(resampled)


def _closed_bars(bars: Iterable[Any], cutoff_epoch: int) -> tuple[XauBar, ...]:
    closed = [
        bar
        for bar in (_coerce_xau_bar(item) for item in bars)
        if bar.bar_close_epoch <= cutoff_epoch
    ]
    closed.sort(key=lambda bar: bar.bar_close_epoch)
    return tuple(closed)


class XauTechnicalPillar:
    """Pure XAU closed-bar technical evidence with multi-timeframe structure."""

    PILLAR_ID = "xau_technical"
    MODEL_VERSION = "xau-technical-1"

    def evaluate(
        self,
        *,
        cutoff_epoch: int,
        bars: Sequence[Any],
        deletion_mode: str | None = None,
    ) -> PillarContribution:
        _require_int(cutoff_epoch, "cutoff_epoch", min_value=0)
        _validate_deletion_mode(deletion_mode)
        closed = _closed_bars(bars, cutoff_epoch)
        base_seconds = closed[0].bar_seconds if closed else 900
        frames: dict[str, tuple[XauBar, ...]] = {}
        for name, seconds in XAU_TIMEFRAMES.items():
            frames[name] = _resample(closed, max(seconds, base_seconds))
        signals: list[float] = []
        evidence: list[str] = []
        sr_states: list[str] = []
        support_resistance: dict[str, tuple[float, float]] = {}
        for name, frame in frames.items():
            if len(frame) < 3:
                continue
            closes = [bar.close for bar in frame]
            lookback = min(20, len(closes))
            window = closes[-lookback:]
            support = min(window)
            resistance = max(window)
            support_resistance[name] = (support, resistance)
            momentum = (
                (closes[-1] - closes[-3]) / closes[-3] * 1.0e4
                if closes[-3] > 0.0
                else 0.0
            )
            position = (
                (closes[-1] - support) / (resistance - support)
                if resistance > support
                else 0.5
            )
            breakout = (position - 0.5) * 40.0
            signals.append(_clip(momentum, -60.0, 60.0))
            signals.append(breakout)
            evidence.append(f"xau_tf:{name}:{frame[-1].bar_close_epoch}")
            sr_states.append(f"{name}:{support:.2f}-{resistance:.2f}")
        if not signals:
            unavailable = PillarContribution(
                pillar_id=self.PILLAR_ID,
                target=TARGET_XAU,
                delta_bps=0.0,
                sigma_bps=8.0,
                evidence_ids=(),
                available=False,
                validity=VALIDITY_UNAVAILABLE,
                meta={"reason": "NO_CLOSED_XAU_BARS", "frames": tuple(sorted(frames))},
                downstream_ids=("xau_news_trim",),
            )
            return (
                unavailable.disabled(deletion_mode)
                if deletion_mode
                else unavailable
            )
        base_closes = [bar.close for bar in closed]
        returns_bps = [
            (current - previous) / previous * 1.0e4
            for previous, current in zip(base_closes, base_closes[1:])
            if previous > 0.0
        ]
        sigma = _clip(_std(returns_bps[-48:]) * 1.5 + 5.0, 4.0, 80.0)
        raw_delta = _mean(signals) * 0.6
        contribution = PillarContribution(
            pillar_id=self.PILLAR_ID,
            target=TARGET_XAU,
            delta_bps=_clip(raw_delta, -MAX_XAU_PILLAR_BPS, MAX_XAU_PILLAR_BPS),
            sigma_bps=sigma,
            evidence_ids=evidence,
            common_cause_ids=(),
            participates_in_directional_vote=True,
            available=True,
            validity=VALIDITY_VALID,
            meta={
                "frames": tuple(sorted(frames)),
                "sr_states": tuple(sr_states),
                "support_resistance": tuple(
                    (name, *value)
                    for name, value in sorted(support_resistance.items())
                ),
                "model_version": self.MODEL_VERSION,
            },
            downstream_ids=("xau_news_trim",),
        )
        return contribution.disabled(deletion_mode) if deletion_mode else contribution


@dataclass(frozen=True)
class XauNewsItem:
    """One calendar or breaking-news observation for the XAU news pillar."""

    item_id: str
    source: str
    effective_epoch: int
    observed_epoch: int
    direction_bps: float
    confidence: float = 0.5
    common_cause_ids: tuple[str, ...] = ()
    denied: bool = False
    priced_in: bool = False
    lifecycle_state: str = "ANNOUNCED"
    revisions: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.item_id, str) or not self.item_id:
            raise ValueError("item_id must be a non-empty string")
        if self.source not in ("CALENDAR", "NEWS"):
            raise ValueError("source must be CALENDAR or NEWS")
        _require_int(self.effective_epoch, "effective_epoch", min_value=0)
        _require_int(self.observed_epoch, "observed_epoch", min_value=0)
        object.__setattr__(
            self, "direction_bps", _require_finite(self.direction_bps, "direction_bps")
        )
        confidence = _require_finite(self.confidence, "confidence")
        if not 0.0 <= confidence <= 1.0:
            raise ValueError("confidence must be within [0, 1]")
        object.__setattr__(self, "confidence", confidence)
        object.__setattr__(
            self,
            "common_cause_ids",
            _freeze_str_tuple(self.common_cause_ids, "common_cause_ids"),
        )
        for name in ("denied", "priced_in"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be a bool")
        _require_int(self.revisions, "revisions", min_value=0)


def _resolve_latest_news_items(
    items: Sequence[Any], *, is_denied: Any
) -> tuple[list[Any], int]:
    """Keep only the latest revision of every ``item_id`` (input-order free).

    ``P1-13``: revisions, observation/effective clocks and denial status form a
    deterministic latest-wins tuple, so a newer ``DENIED``/``CANCELLED``/
    ``EXPIRED`` record for an ``item_id`` cancels every earlier positive record.
    """

    chosen: dict[str, tuple[tuple[Any, ...], Any]] = {}
    for item in items:
        item_id = str(getattr(item, "item_id", "") or "")
        key = (
            int(getattr(item, "revisions", 0) or 0),
            int(getattr(item, "observed_epoch", 0) or 0),
            int(getattr(item, "effective_epoch", 0) or 0),
            1 if is_denied(item) else 0,
            # Final deterministic tie-break keeps exact ties input-order free.
            str(getattr(item, "direction_bps", 0.0)),
            str(getattr(item, "confidence", 0.0)),
            tuple(str(cause) for cause in getattr(item, "common_cause_ids", ())),
        )
        current = chosen.get(item_id)
        if current is None or key > current[0]:
            chosen[item_id] = (key, item)
    resolved = [chosen[item_id][1] for item_id in sorted(chosen)]
    denied_count = sum(1 for item in resolved if is_denied(item))
    return resolved, denied_count


def _aggregate_news_causes(
    entries: Sequence[tuple[float, tuple[str, ...]]]
) -> tuple[float, list[float], tuple[str, ...], tuple[str, ...]]:
    """Union-Find cause clustering that can never double-count one news item.

    ``P1-13``: entries sharing any ``common_cause_id`` form one connected
    component.  An item carrying ``("C1", "C2")`` is a single cluster of size
    one, so its weight is counted exactly once.  Each component uses the largest
    positive plus the most negative weight, making the aggregate fully
    permutation-invariant:
    ``[+10, +10] -> 10``, ``[+10, -10] -> 0``, ``[-10, +10] -> 0``.
    """

    count = len(entries)
    if count == 0:
        return 0.0, [], (), ()
    parent = list(range(count))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        left_root = find(left)
        right_root = find(right)
        if left_root != right_root:
            parent[max(left_root, right_root)] = min(left_root, right_root)

    first_with_cause: dict[str, int] = {}
    all_causes: set[str] = set()
    cause_counts: dict[str, int] = {}
    for index, (_, causes) in enumerate(entries):
        for cause in causes:
            all_causes.add(cause)
            cause_counts[cause] = cause_counts.get(cause, 0) + 1
            if cause in first_with_cause:
                union(index, first_with_cause[cause])
            else:
                first_with_cause[cause] = index
    components: dict[int, list[int]] = {}
    for index in range(count):
        components.setdefault(find(index), []).append(index)
    comp_values: list[float] = []
    for root in sorted(components, key=lambda key: min(components[key])):
        weights = [entries[index][0] for index in components[root]]
        positive = max((weight for weight in weights if weight > 0.0), default=0.0)
        negative = min((weight for weight in weights if weight < 0.0), default=0.0)
        comp_values.append(positive + negative)
    joined = tuple(
        sorted(cause for cause, tally in cause_counts.items() if tally > 1)
    )
    return (
        math.fsum(comp_values),
        comp_values,
        tuple(sorted(all_causes)),
        joined,
    )


class XauNewsPillar:
    """Global macro calendar + cloud news fusion with cause-overlap trimming."""

    PILLAR_ID = "xau_news"
    MODEL_VERSION = "xau-news-1"

    @staticmethod
    def _coerce(item: Any) -> XauNewsItem:
        if isinstance(item, XauNewsItem):
            return item
        if not isinstance(item, Mapping):
            raise TypeError("news items must be XauNewsItem or mappings")
        return XauNewsItem(
            item_id=item["item_id"],
            source=item.get("source", "NEWS"),
            effective_epoch=item.get("effective_epoch", item.get("epoch", 0)),
            observed_epoch=item.get("observed_epoch", item.get("epoch", 0)),
            direction_bps=item.get("direction_bps", 0.0),
            confidence=item.get("confidence", 0.5),
            common_cause_ids=item.get("common_cause_ids", ()),
            denied=item.get("denied", False),
            priced_in=item.get("priced_in", False),
            lifecycle_state=item.get("lifecycle_state", "ANNOUNCED"),
            revisions=item.get("revisions", 0),
        )

    def evaluate(
        self,
        *,
        cutoff_epoch: int,
        macro_events: Sequence[Any] = (),
        news_items: Sequence[Any] = (),
        deletion_mode: str | None = None,
    ) -> PillarContribution:
        _require_int(cutoff_epoch, "cutoff_epoch", min_value=0)
        _validate_deletion_mode(deletion_mode)
        candidates: list[XauNewsItem] = []
        # Both channels are inspected independently; there is no if/elif shadow.
        for item in macro_events:
            candidates.append(self._coerce(item))
        for item in news_items:
            candidates.append(self._coerce(item))
        denied_count = 0
        priced_in_count = 0
        future_count = 0
        as_of: list[XauNewsItem] = []
        for item in candidates:
            if item.effective_epoch > cutoff_epoch or item.observed_epoch > cutoff_epoch:
                future_count += 1
                continue
            as_of.append(item)

        def _is_denied(item: XauNewsItem) -> bool:
            return item.denied or item.lifecycle_state in (
                "DENIED",
                "CANCELLED",
                "EXPIRED",
            )

        # ``P1-13``: resolve revisions first so a newer denial cancels earlier
        # positive records of the same ``item_id``.
        resolved, denied_count = _resolve_latest_news_items(
            as_of, is_denied=_is_denied
        )
        visible: list[XauNewsItem] = []
        for item in resolved:
            if _is_denied(item):
                continue
            if item.priced_in:
                priced_in_count += 1
                continue
            visible.append(item)
        entries = [
            (
                _clip(item.direction_bps, -30.0, 30.0) * item.confidence,
                item.common_cause_ids,
            )
            for item in visible
        ]
        delta, dispersion, causes, _ = _aggregate_news_causes(entries)
        sigma = _clip(_std(dispersion) + 8.0, 4.0, 60.0)
        evidence = tuple(f"xau_news:{item.source}:{item.item_id}" for item in visible)
        contribution = PillarContribution(
            pillar_id=self.PILLAR_ID,
            target=TARGET_XAU,
            delta_bps=_clip(delta, -MAX_XAU_PILLAR_BPS, MAX_XAU_PILLAR_BPS),
            sigma_bps=sigma,
            evidence_ids=evidence,
            common_cause_ids=causes,
            participates_in_directional_vote=True,
            available=bool(visible),
            validity=VALIDITY_VALID if visible else VALIDITY_UNAVAILABLE,
            meta={
                "denied_count": denied_count,
                "priced_in_count": priced_in_count,
                "future_visible_count": future_count,
                "visible_count": len(visible),
                "model_version": self.MODEL_VERSION,
            },
            downstream_ids=("xau_news_trim",),
        )
        return contribution.disabled(deletion_mode) if deletion_mode else contribution


def evaluate_xau_pillars(
    technical: PillarContribution,
    news: PillarContribution,
    *,
    removals: Sequence[str] = (),
    deletion_mode: str | None = None,
) -> PillarBundle:
    """Combine XAU pillars under either explicit deletion semantics."""

    _validate_deletion_mode(deletion_mode)
    removed = tuple(str(item) for item in removals)
    if removed and deletion_mode is None:
        raise ContractViolation(
            "DELETION_MODE_REQUIRED",
            "removals require an explicit deletion_mode",
        )
    contributions: list[PillarContribution] = []
    for contribution in (technical, news):
        if contribution.target != TARGET_XAU:
            raise ContractViolation(
                "DESK_TARGET_MISMATCH",
                f"{contribution.pillar_id!r} is not a {TARGET_XAU} pillar",
            )
    targets = _expand_deletion_targets(
        (technical, news), removed, deletion_mode
    )
    for contribution in (technical, news):
        if contribution.pillar_id in targets:
            contributions.append(contribution.disabled(deletion_mode))
        else:
            contributions.append(contribution)
    trimmed = _trim_common_causes(contributions)
    combined_delta = _clip(math.fsum(trimmed.values()), -60.0, 60.0)
    # ``P1-12``: only active contributions contribute structural scale.
    active_sigmas = [
        item.sigma_bps
        for item in contributions
        if item.available and item.validity != VALIDITY_UNAVAILABLE
    ]
    combined_sigma = (
        0.0
        if not active_sigmas
        else _clip(
            math.sqrt(math.fsum(sigma ** 2 for sigma in active_sigmas)),
            1.0,
            120.0,
        )
    )
    return PillarBundle(
        desk="XAU",
        target=TARGET_XAU,
        contributions={item.pillar_id: item for item in contributions},
        combined_delta_bps=combined_delta,
        combined_sigma_bps=combined_sigma,
        deletion_mode=deletion_mode,
        removed=removed,
        trim_applied=any(item.common_cause_ids for item in contributions),
    )






