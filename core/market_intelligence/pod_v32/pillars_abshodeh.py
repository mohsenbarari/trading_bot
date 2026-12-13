"""All four domestic Abshodeh (bubble) pillars.

Pure Python standard library only.  Every contribution targets
``bubble_delta`` and explicitly forbids ``predicts_abshodeh_return=True``.
The time pillar is hard-locked out of the directional vote.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from types import MappingProxyType
from typing import Any

from .contracts import ContractViolation
from .offer_engines import EngineAOutput, EngineBOutput, OfferEvidenceGroup
from .pillars_xau import (
    DELETE_FAMILY_AND_DESCENDANTS,
    DISABLE_FINAL_RESIDUAL_ONLY,
    PILLAR_VALIDITIES,
    TARGET_BUBBLE,
    VALIDITY_UNAVAILABLE,
    VALIDITY_VALID,
    PillarBundle,
    PillarContribution,
    _clip,
    _coerce_xau_bar,
    _freeze_str_tuple,
    _mean,
    _require_finite,
    _require_int,
    _resample,
    _std,
    _trim_common_causes,
    _validate_deletion_mode,
)
from .clock_calendar import (
    STATUS_CLOSED,
    STATUS_EARLY_CLOSE,
    STATUS_REOPEN_TRANSITION,
    classify_venue_instant,
)

ABSHODEH_TIMEFRAMES: Mapping[str, int] = MappingProxyType({"15m": 900, "1h": 3600})
MAX_ABSHODEH_PILLAR_BPS = 35.0
S_R_MULTI_LABELS: tuple[str, ...] = (
    "SUPPORT_HOLD",
    "SUPPORT_RETEST",
    "RESISTANCE_TEST",
    "RESISTANCE_RETEST",
    "BREAKOUT_CONFIRMED",
    "STRUCTURAL_BREAK",
    "CHANGE_POINT_WATCH",
)
LIFECYCLE_STATES: tuple[str, ...] = (
    "ANNOUNCED",
    "DELIVERED",
    "DENIED",
    "CANCELLED",
    "EXPIRED",
    "RUMOR",
)
VERIFIED_LIFECYCLE: tuple[str, ...] = ("ANNOUNCED", "DELIVERED")
DOMESTIC_NEWS_CATEGORIES: tuple[str, ...] = (
    "DOMESTIC_BULLION",
    "IR_GOLD_COIN_AUCTION",
    "GUILD_UNION",
    "BAZAAR_CLOSURE",
)
TIME_MODES: tuple[str, ...] = ("none", "center_only", "scale_only", "both")


@dataclass(frozen=True)
class AbshodehBar:
    bar_close_epoch: int
    published_epoch: int
    open: float
    high: float
    low: float
    close: float
    bar_seconds: int = 900

    def __post_init__(self) -> None:
        bar = _coerce_xau_bar(
            (
                self.bar_close_epoch,
                self.open,
                self.high,
                self.low,
                self.close,
                self.bar_seconds,
            )
        )
        _require_int(self.published_epoch, "published_epoch", min_value=0)
        for name in ("bar_close_epoch", "bar_seconds", "open", "high", "low", "close"):
            object.__setattr__(self, name, getattr(bar, name))


def _coerce_abshodeh_bar(bar: Any) -> AbshodehBar:
    if isinstance(bar, AbshodehBar):
        return bar
    if isinstance(bar, Mapping):
        return AbshodehBar(
            bar_close_epoch=bar["bar_close_epoch"],
            published_epoch=bar.get("published_epoch", bar["bar_close_epoch"]),
            open=bar.get("open", bar["close"]),
            high=bar.get("high", bar["close"]),
            low=bar.get("low", bar["close"]),
            close=bar["close"],
            bar_seconds=bar.get("bar_seconds", 900),
        )
    raise TypeError("Abshodeh bars must be AbshodehBar or mappings")


@dataclass(frozen=True)
class SrLevel:
    """One multi-label support/resistance state observation."""

    level_id: str
    price_toman: float
    touch_count: int = 0
    strength: float = 0.0
    age_sec: int = 0
    normalized_distance: float = 0.0
    rejection_count: int = 0
    breakout_confirmed: bool = False
    retest_confirmed: bool = False
    change_point_detected: bool = False
    structural_break_confirmed: bool = False
    sr_states: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.level_id, str) or not self.level_id:
            raise ValueError("level_id must be a non-empty string")
        object.__setattr__(
            self, "price_toman", _require_finite(self.price_toman, "price_toman")
        )
        for name in ("touch_count", "age_sec", "rejection_count"):
            _require_int(getattr(self, name), name, min_value=0)
        object.__setattr__(
            self, "strength", _require_finite(self.strength, "strength")
        )
        object.__setattr__(
            self,
            "normalized_distance",
            _require_finite(self.normalized_distance, "normalized_distance"),
        )
        for name in (
            "breakout_confirmed",
            "retest_confirmed",
            "change_point_detected",
            "structural_break_confirmed",
        ):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be a bool")
        if (
            self.change_point_detected
            and self.structural_break_confirmed
            and not (self.breakout_confirmed or self.retest_confirmed)
        ):
            raise ContractViolation(
                "STRUCTURAL_BREAK_REQUIRES_CONFIRMATION",
                "change_point_detected alone cannot set structural_break_confirmed",
            )
        states = _freeze_str_tuple(self.sr_states, "sr_states")
        for state in states:
            if state not in S_R_MULTI_LABELS:
                raise ValueError(f"unknown S/R label {state!r}")
        object.__setattr__(self, "sr_states", states)


def _coerce_sr_level(level: Any) -> SrLevel:
    if isinstance(level, SrLevel):
        return level
    if not isinstance(level, Mapping):
        raise TypeError("levels must be SrLevel or mappings")
    return SrLevel(
        level_id=level["level_id"],
        price_toman=level["price_toman"],
        touch_count=level.get("touch_count", 0),
        strength=level.get("strength", 0.0),
        age_sec=level.get("age_sec", 0),
        normalized_distance=level.get("normalized_distance", 0.0),
        rejection_count=level.get("rejection_count", 0),
        breakout_confirmed=level.get("breakout_confirmed", False),
        retest_confirmed=level.get("retest_confirmed", False),
        change_point_detected=level.get("change_point_detected", False),
        structural_break_confirmed=level.get("structural_break_confirmed", False),
        sr_states=level.get("sr_states", ()),
    )


class AbshodehTechnicalPillar:
    """Closed 15m/1h Abshodeh bars with strict publication-time gating."""

    PILLAR_ID = "abshodeh_technical"
    MODEL_VERSION = "abshodeh-technical-1"
    EMIT_MODES: tuple[str, ...] = ("RESIDUAL_SHIFT", "CONDITIONAL_SLOPE")

    def evaluate(
        self,
        *,
        cutoff_epoch: int,
        bars: Sequence[Any],
        levels: Sequence[Any] = (),
        emit_mode: str = "RESIDUAL_SHIFT",
        deletion_mode: str | None = None,
    ) -> PillarContribution:
        _require_int(cutoff_epoch, "cutoff_epoch", min_value=0)
        _validate_deletion_mode(deletion_mode)
        if emit_mode not in self.EMIT_MODES:
            raise ValueError(f"emit_mode must be one of {self.EMIT_MODES}")
        # Both the bar close and its publication must precede the cutoff.
        closed = sorted(
            (
                bar
                for bar in map(_coerce_abshodeh_bar, bars)
                if bar.bar_close_epoch <= cutoff_epoch
                and bar.published_epoch <= cutoff_epoch
            ),
            key=lambda bar: bar.bar_close_epoch,
        )
        coerced_levels = tuple(map(_coerce_sr_level, levels))
        evidence = [
            f"abshodeh_bar:{bar.bar_close_epoch}:{bar.published_epoch}"
            for bar in closed[-4:]
        ]
        evidence.extend(f"abshodeh_level:{level.level_id}" for level in coerced_levels)
        sr_states: set[str] = set()
        for level in coerced_levels:
            sr_states.update(level.sr_states)
        level_meta = tuple(
            (
                level.level_id,
                level.price_toman,
                level.touch_count,
                level.strength,
                level.age_sec,
                level.normalized_distance,
                level.rejection_count,
                level.breakout_confirmed,
                level.retest_confirmed,
                level.structural_break_confirmed,
            )
            for level in coerced_levels
        )
        if len(closed) < 3:
            unavailable = PillarContribution(
                pillar_id=self.PILLAR_ID,
                target=TARGET_BUBBLE,
                delta_bps=0.0,
                sigma_bps=10.0,
                evidence_ids=evidence,
                available=False,
                validity=VALIDITY_UNAVAILABLE,
                meta={
                    "missing": "UNKNOWN",
                    "emit_mode": emit_mode,
                    "sr_states": tuple(sorted(sr_states)),
                    "levels": level_meta,
                },
            )
            return unavailable.disabled(deletion_mode) if deletion_mode else unavailable
        base_seconds = max(1, closed[0].bar_seconds)
        generic = [
            _coerce_xau_bar(
                (
                    bar.bar_close_epoch,
                    bar.open,
                    bar.high,
                    bar.low,
                    bar.close,
                    bar.bar_seconds,
                )
            )
            for bar in closed
        ]
        signals: list[float] = []
        for seconds in ABSHODEH_TIMEFRAMES.values():
            frame = _resample(generic, max(seconds, base_seconds))
            if len(frame) < 3:
                continue
            closes = [bar.close for bar in frame]
            window = closes[-min(24, len(closes)) :]
            support, resistance = min(window), max(window)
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
            signals.append(_clip(momentum, -50.0, 50.0))
            signals.append((position - 0.5) * 30.0)
        level_signal = 0.0
        if coerced_levels:
            level_signal = _mean(
                [
                    -level.normalized_distance * 20.0
                    + (5.0 if level.structural_break_confirmed else 0.0)
                    for level in coerced_levels
                ]
            )
        closes = [bar.close for bar in generic]
        returns_bps = [
            (current - previous) / previous * 1.0e4
            for previous, current in zip(closes, closes[1:])
            if previous > 0.0
        ]
        sigma = _clip(_std(returns_bps[-48:]) * 1.3 + 7.0, 4.0, 80.0)
        delta = _clip(
            _mean(signals + [level_signal]) * 0.5,
            -MAX_ABSHODEH_PILLAR_BPS,
            MAX_ABSHODEH_PILLAR_BPS,
        )
        contribution = PillarContribution(
            pillar_id=self.PILLAR_ID,
            target=TARGET_BUBBLE,
            delta_bps=delta,
            sigma_bps=sigma,
            evidence_ids=evidence,
            participates_in_directional_vote=True,
            available=True,
            validity=VALIDITY_VALID,
            meta={
                "emit_mode": emit_mode,
                "output_kind": emit_mode,
                "missing": "UNKNOWN" if not coerced_levels else "NONE",
                "sr_states": tuple(sorted(sr_states)),
                "levels": level_meta,
                "model_version": self.MODEL_VERSION,
            },
        )
        return contribution.disabled(deletion_mode) if deletion_mode else contribution


class AbshodehPatternsPillar:
    """Combines Engine A (158), Engine B (128x26 + 6) and pattern evidence."""

    PILLAR_ID = "abshodeh_patterns"
    GROUP_ID = "abshodeh_offer_patterns"
    MODEL_VERSION = "abshodeh-patterns-1"

    def build_group(
        self,
        *,
        engine_a: EngineAOutput,
        engine_b: EngineBOutput,
        matched_origin_ids: Sequence[str],
        pattern_delta_bps: float = 0.0,
        pattern_sigma_bps: float = 8.0,
    ) -> OfferEvidenceGroup:
        if not isinstance(engine_a, EngineAOutput):
            raise TypeError("engine_a must be an EngineAOutput")
        if not isinstance(engine_b, EngineBOutput):
            raise TypeError("engine_b must be an EngineBOutput")
        selected = engine_b.features.selected_rows()
        signed_side = _mean([row[6] for row in selected]) if selected else 0.0
        ofi = engine_a.features.value("ofi_count_60s")
        engine_score = _clip(signed_side * 6.0 + ofi * 0.25, -12.0, 12.0)
        group_p50 = _clip(pattern_delta_bps + engine_score, -30.0, 30.0)
        group_sigma = _clip(
            pattern_sigma_bps
            + abs(engine_score) * 0.25
            + (engine_b.skipped_burst.skipped_burst_share_5m * 4.0),
            2.0,
            60.0,
        )
        return OfferEvidenceGroup(
            engine_a=engine_a,
            engine_b=engine_b,
            matched_origin_ids=tuple(matched_origin_ids),
            group_p50_bps=group_p50,
            group_sigma_bps=group_sigma,
        )

    def evaluate(
        self,
        *,
        engine_a: EngineAOutput,
        engine_b: EngineBOutput,
        matched_origin_ids: Sequence[str],
        pattern_delta_bps: float = 0.0,
        pattern_sigma_bps: float = 8.0,
        pattern_evidence_ids: Sequence[str] = (),
        deletion_mode: str | None = None,
    ) -> PillarContribution:
        _validate_deletion_mode(deletion_mode)
        group = self.build_group(
            engine_a=engine_a,
            engine_b=engine_b,
            matched_origin_ids=matched_origin_ids,
            pattern_delta_bps=pattern_delta_bps,
            pattern_sigma_bps=pattern_sigma_bps,
        )
        selected_ids = [
            event_id
            for event_id in engine_b.features.selected_event_ids
            if event_id
        ]
        evidence = list(selected_ids[-16:])
        evidence.extend(f"pattern:{item}" for item in pattern_evidence_ids)
        contribution = PillarContribution(
            pillar_id=self.PILLAR_ID,
            target=TARGET_BUBBLE,
            delta_bps=group.group_p50_bps,
            sigma_bps=group.group_sigma_bps,
            evidence_ids=evidence,
            participates_in_directional_vote=True,
            available=True,
            validity=VALIDITY_VALID,
            meta={
                "group_id": self.GROUP_ID,
                "engine_a_event_count": engine_a.event_count,
                "engine_b_event_count": engine_b.event_count,
                "engine_b_processed_before_truncation": engine_b.event_count,
                "skipped_burst": tuple(
                    sorted(engine_b.skipped_burst.as_dict().items())
                ),
                "matched_origin_ids": tuple(matched_origin_ids),
                "model_version": self.MODEL_VERSION,
            },
        )
        return contribution.disabled(deletion_mode) if deletion_mode else contribution


@dataclass(frozen=True)
class AbshodehNewsItem:
    """One domestic bullion / auction / guild / bazaar news observation."""

    item_id: str
    category: str
    effective_epoch: int
    observed_epoch: int
    direction_bps: float
    confidence: float = 0.5
    common_cause_ids: tuple[str, ...] = ()
    lifecycle_state: str = "ANNOUNCED"
    revisions: int = 0
    verified_relevance: bool = True
    weight: float = 0.0
    denied: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.item_id, str) or not self.item_id:
            raise ValueError("item_id must be a non-empty string")
        allowed = DOMESTIC_NEWS_CATEGORIES + ("FX",)
        if self.category not in allowed:
            raise ValueError(f"category must be one of {allowed}")
        _require_int(self.effective_epoch, "effective_epoch", min_value=0)
        _require_int(self.observed_epoch, "observed_epoch", min_value=0)
        object.__setattr__(
            self, "direction_bps", _require_finite(self.direction_bps, "direction_bps")
        )
        confidence = _require_finite(self.confidence, "confidence")
        if not 0.0 <= confidence <= 1.0:
            raise ValueError("confidence must be within [0, 1]")
        object.__setattr__(self, "confidence", confidence)
        if self.lifecycle_state not in LIFECYCLE_STATES:
            raise ValueError("unknown lifecycle_state")
        _require_int(self.revisions, "revisions", min_value=0)
        object.__setattr__(self, "weight", _require_finite(self.weight, "weight"))
        for name in ("verified_relevance", "denied"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be a bool")
        object.__setattr__(
            self,
            "common_cause_ids",
            _freeze_str_tuple(self.common_cause_ids, "common_cause_ids"),
        )


def _coerce_abshodeh_news(item: Any) -> AbshodehNewsItem:
    if isinstance(item, AbshodehNewsItem):
        return item
    if not isinstance(item, Mapping):
        raise TypeError("news items must be AbshodehNewsItem or mappings")
    return AbshodehNewsItem(
        item_id=item["item_id"],
        category=item["category"],
        effective_epoch=item["effective_epoch"],
        observed_epoch=item.get("observed_epoch", item["effective_epoch"]),
        direction_bps=item.get("direction_bps", 0.0),
        confidence=item.get("confidence", 0.5),
        common_cause_ids=item.get("common_cause_ids", ()),
        lifecycle_state=item.get("lifecycle_state", "ANNOUNCED"),
        revisions=item.get("revisions", 0),
        verified_relevance=item.get("verified_relevance", True),
        weight=item.get("weight", 0.0),
        denied=item.get("denied", False),
    )


class AbshodehNewsPillar:
    """Domestic bullion news routed before any FX-weight truncation."""

    PILLAR_ID = "abshodeh_news"
    MODEL_VERSION = "abshodeh-news-1"

    def route(
        self,
        items: Sequence[AbshodehNewsItem],
        *,
        fx_pool_weights: Mapping[str, float] | None = None,
        top_fx: int = 4,
    ) -> tuple[tuple[AbshodehNewsItem, ...], tuple[str, ...]]:
        """Route domestic items first, then truncate only the FX pool."""

        _require_int(top_fx, "top_fx", min_value=1)
        domestic = [
            item for item in items if item.category in DOMESTIC_NEWS_CATEGORIES
        ]
        fx_items = [item for item in items if item.category == "FX"]
        weights = dict(fx_pool_weights or {})
        scored = [
            (weights.get(item.item_id, item.weight), item.item_id, item)
            for item in fx_items
        ]
        scored.sort(key=lambda entry: (-entry[0], entry[1]))
        selected_fx = [entry[2] for entry in scored[:top_fx]]
        truncated = [entry[1] for entry in scored[top_fx:]]
        return tuple(domestic + selected_fx), tuple(truncated)

    def evaluate(
        self,
        *,
        cutoff_epoch: int,
        news_items: Sequence[Any] = (),
        fx_pool_weights: Mapping[str, float] | None = None,
        top_fx: int = 4,
        deletion_mode: str | None = None,
    ) -> PillarContribution:
        _require_int(cutoff_epoch, "cutoff_epoch", min_value=0)
        _validate_deletion_mode(deletion_mode)
        items = list(map(_coerce_abshodeh_news, news_items))
        as_of_items = [
            item
            for item in items
            if item.effective_epoch <= cutoff_epoch
            and item.observed_epoch <= cutoff_epoch
        ]
        routed, truncated = self.route(
            as_of_items, fx_pool_weights=fx_pool_weights, top_fx=top_fx
        )
        visible = list(routed)
        verified = [
            item
            for item in visible
            if item.verified_relevance
            and not item.denied
            and item.lifecycle_state in VERIFIED_LIFECYCLE
        ]
        cause_best: dict[str, float] = {}
        uncaused: list[float] = []
        causes: set[str] = set()
        cause_counts: dict[str, int] = {}
        for item in verified:
            weighted = _clip(item.direction_bps, -25.0, 25.0) * item.confidence
            if item.common_cause_ids:
                for cause in item.common_cause_ids:
                    causes.add(cause)
                    cause_counts[cause] = cause_counts.get(cause, 0) + 1
                    if abs(weighted) > abs(cause_best.get(cause, 0.0)):
                        cause_best[cause] = weighted
            else:
                uncaused.append(weighted)
        # Domestic items are never dropped by FX truncation.
        delta = math.fsum(cause_best.values()) + math.fsum(uncaused)
        delta = _clip(delta, -MAX_ABSHODEH_PILLAR_BPS, MAX_ABSHODEH_PILLAR_BPS)
        sigma = _clip(_std(list(cause_best.values()) + uncaused) + 9.0, 4.0, 60.0)
        joined_causes = [
            cause for cause, count in cause_counts.items() if count > 1
        ]
        if joined_causes:
            sigma = _clip(
                sigma * (1.0 + 0.1 * min(2, len(joined_causes))), 4.0, 80.0
            )
        if not verified:
            delta = 0.0
        evidence = [f"abshodeh_news:{item.item_id}" for item in visible]
        contribution = PillarContribution(
            pillar_id=self.PILLAR_ID,
            target=TARGET_BUBBLE,
            delta_bps=delta,
            sigma_bps=sigma,
            evidence_ids=evidence,
            common_cause_ids=tuple(sorted(causes)),
            participates_in_directional_vote=True,
            available=bool(visible),
            validity=VALIDITY_VALID if visible else VALIDITY_UNAVAILABLE,
            meta={
                "pre_fx_routed": True,
                "routed_categories": tuple(
                    sorted({item.category for item in routed})
                ),
                "selected_fx_ids": tuple(
                    item.item_id for item in routed if item.category == "FX"
                ),
                "truncated_fx_ids": truncated,
                "effective_epochs": tuple(
                    (item.item_id, item.effective_epoch) for item in visible
                ),
                "observed_epochs": tuple(
                    (item.item_id, item.observed_epoch) for item in visible
                ),
                "revisions": tuple(
                    (item.item_id, item.revisions) for item in visible
                ),
                "lifecycle_states": tuple(
                    (item.item_id, item.lifecycle_state) for item in visible
                ),
                "verified_count": len(verified),
                "future_filtered_count": len(items) - len(as_of_items),
                "joined_causes": tuple(joined_causes),
                "model_version": self.MODEL_VERSION,
            },
        )
        return contribution.disabled(deletion_mode) if deletion_mode else contribution


class AbshodehTimePillar:
    """Native Tehran Jalali schedule plus native causal bubble regime."""

    PILLAR_ID = "abshodeh_time"
    MODEL_VERSION = "abshodeh-time-1"
    participates_in_directional_vote = False
    is_time_pillar = True
    BUBBLE_REGIMES: tuple[str, ...] = ("RICH", "CHEAP", "NEUTRAL")

    def evaluate(
        self,
        *,
        origin_epoch: int,
        horizon_minutes: int = 60,
        time_mode: str = "none",
        oof_standardized_errors: Sequence[float] = (),
        base_sigma_bps: float = 14.0,
        time_of_day_bias_bps: float = 0.0,
        bubble_regime: str = "NEUTRAL",
        active_shock: bool = False,
        locked_floor_sigma_bps: float = 0.0,
        reopen_gap_sigma_bps: float = 0.0,
        shield_sigma_bps: float = 0.0,
        deletion_mode: str | None = None,
    ) -> PillarContribution:
        _require_int(origin_epoch, "origin_epoch", min_value=0)
        _require_int(horizon_minutes, "horizon_minutes", min_value=1)
        if time_mode not in TIME_MODES:
            raise ValueError(f"time_mode must be one of {TIME_MODES}")
        if bubble_regime not in self.BUBBLE_REGIMES:
            raise ValueError(f"bubble_regime must be one of {self.BUBBLE_REGIMES}")
        _validate_deletion_mode(deletion_mode)
        base_sigma = _require_finite(base_sigma_bps, "base_sigma_bps")
        if base_sigma < 0.0:
            raise ValueError("base_sigma_bps must be >= 0")
        floors = [
            max(0.0, _require_finite(value, name))
            for value, name in (
                (locked_floor_sigma_bps, "locked_floor_sigma_bps"),
                (reopen_gap_sigma_bps, "reopen_gap_sigma_bps"),
                (shield_sigma_bps, "shield_sigma_bps"),
            )
        ]
        errors = [
            _require_finite(value, "oof_standardized_errors")
            for value in oof_standardized_errors
        ]
        if not isinstance(active_shock, bool):
            raise TypeError("active_shock must be a bool")
        rms = (
            math.sqrt(math.fsum(error * error for error in errors) / len(errors))
            if errors
            else 1.0
        )
        scale_factor = max(1.0, rms)
        instant = classify_venue_instant("TEHRAN_ABSHODEH", origin_epoch)
        status = instant.status
        center = float(time_of_day_bias_bps)
        if status == STATUS_EARLY_CLOSE:
            center -= 1.5
        elif status == STATUS_REOPEN_TRANSITION:
            center += 2.0
        elif status == STATUS_CLOSED:
            center = 0.0
        if bubble_regime == "RICH":
            center -= 1.5
        elif bubble_regime == "CHEAP":
            center += 1.5
        center = _clip(center, -10.0, 10.0)
        if active_shock:
            center = 0.0
        delta = 0.0
        if time_mode in ("center_only", "both"):
            delta = center
        sigma = base_sigma
        if time_mode in ("scale_only", "both"):
            sigma = max(base_sigma, base_sigma * scale_factor)
        sigma = max([sigma, *floors])
        from datetime import datetime

        from .clock_calendar import TEHRAN_TZ, jalali_of_gregorian_date

        local_date = datetime.fromtimestamp(origin_epoch, tz=TEHRAN_TZ).date()
        jalali = jalali_of_gregorian_date(local_date)
        contribution = PillarContribution(
            pillar_id=self.PILLAR_ID,
            target=TARGET_BUBBLE,
            delta_bps=delta,
            sigma_bps=sigma,
            evidence_ids=(
                f"abshodeh_time:jalali:{jalali[0]:04d}-{jalali[1]:02d}-{jalali[2]:02d}",
                f"abshodeh_time:status:{status}",
            ),
            participates_in_directional_vote=False,
            available=True,
            validity=VALIDITY_VALID,
            meta={
                "time_mode": time_mode,
                "venue_status": status,
                "bubble_regime": bubble_regime,
                "active_shock": active_shock,
                "scale_factor": scale_factor,
                "base_sigma_bps": base_sigma,
                "center_bps": center,
                "horizon_minutes": horizon_minutes,
                "model_version": self.MODEL_VERSION,
            },
            is_time_pillar=True,
        )
        return contribution.disabled(deletion_mode) if deletion_mode else contribution


def evaluate_abshodeh_pillars(
    contributions: Sequence[PillarContribution],
    *,
    removals: Sequence[str] = (),
    deletion_mode: str | None = None,
) -> PillarBundle:
    """Combine the four Abshodeh pillars under both deletion semantics."""

    _validate_deletion_mode(deletion_mode)
    removed = tuple(str(item) for item in removals)
    if removed and deletion_mode is None:
        raise ContractViolation(
            "DELETION_MODE_REQUIRED", "removals require an explicit deletion_mode"
        )
    processed: list[PillarContribution] = []
    for contribution in contributions:
        if contribution.target != TARGET_BUBBLE:
            raise ContractViolation(
                "DESK_TARGET_MISMATCH",
                f"{contribution.pillar_id!r} is not a {TARGET_BUBBLE} pillar",
            )
        if contribution.pillar_id in removed:
            processed.append(contribution.disabled(deletion_mode))
        else:
            processed.append(contribution)
    trimmed = _trim_common_causes(processed)
    combined_delta = _clip(math.fsum(trimmed.values()), -60.0, 60.0)
    combined_sigma = _clip(
        math.sqrt(math.fsum(item.sigma_bps ** 2 for item in processed)),
        1.0,
        120.0,
    )
    return PillarBundle(
        desk="BUBBLE",
        target=TARGET_BUBBLE,
        contributions={item.pillar_id: item for item in processed},
        combined_delta_bps=combined_delta,
        combined_sigma_bps=combined_sigma,
        deletion_mode=deletion_mode,
        removed=removed,
        trim_applied=any(item.common_cause_ids for item in processed),
    )







