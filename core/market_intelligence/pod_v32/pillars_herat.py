"""All four domestic Herat pillars (technical, patterns, news, time).

Pure Python standard library only.  Every contribution targets ``herat_ret``
and explicitly forbids ``predicts_abshodeh_return=True``.  The time pillar is
hard-locked out of the directional vote and only adjusts the residual scale
from OOF standardized baseline errors with the time correction omitted.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from types import MappingProxyType
from typing import Any

from .contracts import ContractViolation
from .pillars_xau import (
    DELETE_FAMILY_AND_DESCENDANTS,
    DISABLE_FINAL_RESIDUAL_ONLY,
    DELETION_MODES,
    PILLAR_VALIDITIES,
    TARGET_HERAT,
    VALIDITY_UNAVAILABLE,
    VALIDITY_VALID,
    PillarBundle,
    PillarContribution,
    _aggregate_news_causes,
    _clip,
    _coerce_xau_bar,
    _expand_deletion_targets,
    _freeze_str_tuple,
    _mean,
    _require_finite,
    _require_int,
    _resample,
    _resolve_latest_news_items,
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

HERAT_TIMEFRAMES: Mapping[str, int] = MappingProxyType(
    {"15m": 900, "1h": 3600, "4h": 14400}
)
MAX_HERAT_PILLAR_BPS = 40.0
HERAT_H0_WEIGHTS: Mapping[str, float] = MappingProxyType(
    {"ta": 0.40, "pattern_usdt": 0.35, "news": 0.25}
)
HERAT_BRANCH_TO_PILLAR: Mapping[str, str] = MappingProxyType(
    {
        "ta": "herat_technical",
        "pattern_usdt": "herat_patterns",
        "news": "herat_news",
    }
)
TIME_MODES: tuple[str, ...] = ("none", "center_only", "scale_only", "both")


def _validate_time_mode(mode: str) -> str:
    if mode not in TIME_MODES:
        raise ValueError(f"time_mode must be one of {TIME_MODES}, got {mode!r}")
    return mode


@dataclass(frozen=True)
class HeratBar:
    bar_close_epoch: int
    open: float
    high: float
    low: float
    close: float
    bar_seconds: int = 300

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
        for name in ("bar_close_epoch", "bar_seconds", "open", "high", "low", "close"):
            object.__setattr__(self, name, getattr(bar, name))


def _coerce_herat_bar(bar: Any) -> HeratBar:
    if isinstance(bar, HeratBar):
        return bar
    coerced = _coerce_xau_bar(bar)
    return HeratBar(
        bar_close_epoch=coerced.bar_close_epoch,
        open=coerced.open,
        high=coerced.high,
        low=coerced.low,
        close=coerced.close,
        bar_seconds=coerced.bar_seconds,
    )


class HeratTechnicalPillar:
    """Closed ``HERAT_PAPER_TOMORROW`` multi-timeframe structure with gaps."""

    PILLAR_ID = "herat_technical"
    MODEL_VERSION = "herat-technical-1"

    def evaluate(
        self,
        *,
        cutoff_epoch: int,
        bars: Sequence[Any],
        deletion_mode: str | None = None,
    ) -> PillarContribution:
        _require_int(cutoff_epoch, "cutoff_epoch", min_value=0)
        _validate_deletion_mode(deletion_mode)
        closed = sorted(
            (
                bar
                for bar in (_coerce_herat_bar(item) for item in bars)
                if bar.bar_close_epoch <= cutoff_epoch
            ),
            key=lambda bar: bar.bar_close_epoch,
        )
        if len(closed) < 3:
            unavailable = PillarContribution(
                pillar_id=self.PILLAR_ID,
                target=TARGET_HERAT,
                delta_bps=0.0,
                sigma_bps=10.0,
                available=False,
                validity=VALIDITY_UNAVAILABLE,
                meta={"reason": "NO_CLOSED_HERAT_BARS"},
            )
            return unavailable.disabled(deletion_mode) if deletion_mode else unavailable
        base_seconds = max(1, closed[0].bar_seconds)
        ordered = [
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
        evidence: list[str] = []
        gap_index = 0
        last_gap_bps = 0.0
        for index in range(1, len(closed)):
            delta = closed[index].bar_close_epoch - closed[index - 1].bar_close_epoch
            if delta > base_seconds * 3 // 2:
                gap_index = index
                if closed[index - 1].close > 0.0:
                    last_gap_bps = (
                        (closed[index].close - closed[index - 1].close)
                        / closed[index - 1].close
                        * 1.0e4
                    )
        post_gap = ordered[gap_index:]
        for name, seconds in HERAT_TIMEFRAMES.items():
            frame = _resample(post_gap, max(seconds, base_seconds))
            if len(frame) < 3:
                continue
            closes = [bar.close for bar in frame]
            window = closes[-min(20, len(closes)) :]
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
            signals.append(_clip(momentum, -55.0, 55.0))
            signals.append((position - 0.5) * 30.0)
            evidence.append(f"herat_tf:{name}:{frame[-1].bar_close_epoch}")
        closes = [bar.close for bar in ordered]
        returns_bps = [
            (current - previous) / previous * 1.0e4
            for previous, current in zip(closes, closes[1:])
            if previous > 0.0
        ]
        sigma = _clip(_std(returns_bps[-48:]) * 1.4 + 6.0, 4.0, 80.0)
        if last_gap_bps != 0.0:
            sigma = _clip(sigma + abs(last_gap_bps) * 0.25, 4.0, 90.0)
        contribution = PillarContribution(
            pillar_id=self.PILLAR_ID,
            target=TARGET_HERAT,
            delta_bps=_clip(
                _mean(signals) * 0.55, -MAX_HERAT_PILLAR_BPS, MAX_HERAT_PILLAR_BPS
            ),
            sigma_bps=sigma,
            evidence_ids=evidence,
            participates_in_directional_vote=True,
            available=True,
            validity=VALIDITY_VALID,
            meta={
                "post_gap_start_index": gap_index,
                "last_gap_bps": last_gap_bps,
                "model_version": self.MODEL_VERSION,
            },
        )
        return contribution.disabled(deletion_mode) if deletion_mode else contribution


@dataclass(frozen=True)
class HeratFlowEvent:
    epoch: int
    side: str
    quantity: float
    price_toman: float = 0.0
    event_id: str = ""

    def __post_init__(self) -> None:
        _require_int(self.epoch, "epoch", min_value=0)
        if self.side not in ("BUY", "SELL"):
            raise ValueError("side must be BUY or SELL")
        object.__setattr__(
            self, "quantity", _require_finite(self.quantity, "quantity")
        )
        object.__setattr__(
            self, "price_toman", _require_finite(self.price_toman, "price_toman")
        )


@dataclass(frozen=True)
class HeratCarryQuote:
    epoch: int
    cash_toman: float
    today_toman: float | None = None
    tomorrow_toman: float | None = None
    quote_id: str = ""

    def __post_init__(self) -> None:
        _require_int(self.epoch, "epoch", min_value=0)
        object.__setattr__(
            self, "cash_toman", _require_finite(self.cash_toman, "cash_toman")
        )
        if self.cash_toman <= 0.0:
            raise ValueError("cash_toman must be positive")
        for name in ("today_toman", "tomorrow_toman"):
            value = getattr(self, name)
            if value is None:
                continue
            number = _require_finite(value, name)
            if number <= 0.0:
                raise ValueError(f"{name} must be positive")
            object.__setattr__(self, name, number)


@dataclass(frozen=True)
class HeratUsdtQuote:
    epoch: int
    price_toman: float
    quote_id: str = ""

    def __post_init__(self) -> None:
        _require_int(self.epoch, "epoch", min_value=0)
        price = _require_finite(self.price_toman, "price_toman")
        if price <= 0.0:
            raise ValueError("price_toman must be positive")
        object.__setattr__(self, "price_toman", price)


def _coerce_flow(item: Any) -> HeratFlowEvent:
    if isinstance(item, HeratFlowEvent):
        return item
    if isinstance(item, Mapping):
        return HeratFlowEvent(
            epoch=item["epoch"],
            side=item["side"],
            quantity=item["quantity"],
            price_toman=item.get("price_toman", 0.0),
            event_id=str(item.get("event_id", "")),
        )
    if isinstance(item, (tuple, list)) and len(item) >= 3:
        return HeratFlowEvent(
            epoch=item[0],
            side=item[1],
            quantity=item[2],
            price_toman=item[3] if len(item) > 3 else 0.0,
            event_id=str(item[4]) if len(item) > 4 else "",
        )
    raise TypeError("flow events must be HeratFlowEvent, mappings or tuples")


def _coerce_carry(item: Any) -> HeratCarryQuote:
    if isinstance(item, HeratCarryQuote):
        return item
    if isinstance(item, Mapping):
        return HeratCarryQuote(
            epoch=item["epoch"],
            cash_toman=item["cash_toman"],
            today_toman=item.get("today_toman"),
            tomorrow_toman=item.get("tomorrow_toman"),
            quote_id=str(item.get("quote_id", "")),
        )
    raise TypeError("carry quotes must be HeratCarryQuote or mappings")


def _coerce_usdt(item: Any) -> HeratUsdtQuote:
    if isinstance(item, HeratUsdtQuote):
        return item
    if isinstance(item, Mapping):
        return HeratUsdtQuote(
            epoch=item["epoch"],
            price_toman=item["price_toman"],
            quote_id=str(item.get("quote_id", "")),
        )
    if isinstance(item, (tuple, list)) and len(item) >= 2:
        return HeratUsdtQuote(
            epoch=item[0],
            price_toman=item[1],
            quote_id=str(item[2]) if len(item) > 2 else "",
        )
    raise TypeError("USDT quotes must be HeratUsdtQuote, mappings or tuples")


class HeratPatternsPillar:
    """Behavioral flow, carry spreads and overlapping USDT impulses."""

    PILLAR_ID = "herat_patterns"
    MODEL_VERSION = "herat-patterns-1"

    def evaluate(
        self,
        *,
        cutoff_epoch: int,
        flow_events: Sequence[Any] = (),
        carry_quotes: Sequence[Any] = (),
        usdt_quotes: Sequence[Any] = (),
        deletion_mode: str | None = None,
    ) -> PillarContribution:
        _require_int(cutoff_epoch, "cutoff_epoch", min_value=0)
        _validate_deletion_mode(deletion_mode)
        flows = sorted(
            (event for event in map(_coerce_flow, flow_events) if event.epoch <= cutoff_epoch),
            key=lambda event: event.epoch,
        )
        window_flows = [event for event in flows if cutoff_epoch - event.epoch <= 300]
        buy_qty = math.fsum(
            event.quantity for event in window_flows if event.side == "BUY"
        )
        sell_qty = math.fsum(
            event.quantity for event in window_flows if event.side == "SELL"
        )
        total_qty = buy_qty + sell_qty
        imbalance = (buy_qty - sell_qty) / total_qty if total_qty > 0.0 else 0.0

        carries = sorted(
            (
                quote
                for quote in map(_coerce_carry, carry_quotes)
                if quote.epoch <= cutoff_epoch
            ),
            key=lambda quote: quote.epoch,
        )[-5:]
        tomorrow_spreads: list[float] = []
        today_spreads: list[float] = []
        for quote in carries:
            if quote.tomorrow_toman is not None:
                tomorrow_spreads.append(
                    (quote.tomorrow_toman - quote.cash_toman)
                    / quote.cash_toman
                    * 1.0e4
                )
            if quote.today_toman is not None:
                today_spreads.append(
                    (quote.today_toman - quote.cash_toman) / quote.cash_toman * 1.0e4
                )
        tomorrow_spread = _mean(tomorrow_spreads)
        today_spread = _mean(today_spreads)

        usdt = sorted(
            (
                quote
                for quote in map(_coerce_usdt, usdt_quotes)
                if quote.epoch <= cutoff_epoch
            ),
            key=lambda quote: quote.epoch,
        )
        usdt_impulse_bps = 0.0
        if len(usdt) >= 2:
            reference = next(
                (
                    quote
                    for quote in reversed(usdt)
                    if cutoff_epoch - quote.epoch <= 900
                ),
                usdt[0],
            )
            if reference.price_toman > 0.0:
                usdt_impulse_bps = (
                    (usdt[-1].price_toman - reference.price_toman)
                    / reference.price_toman
                    * 1.0e4
                )
        causes: list[str] = []
        if (
            abs(usdt_impulse_bps) >= 3.0
            and imbalance != 0.0
            and (usdt_impulse_bps > 0.0) == (imbalance > 0.0)
        ):
            causes.append("USDT_IMPULSE")
        flow_component = _clip(imbalance * 15.0, -15.0, 15.0)
        carry_component = _clip(
            tomorrow_spread * 0.05 + today_spread * 0.02, -10.0, 10.0
        )
        usdt_component = _clip(usdt_impulse_bps * 0.2, -10.0, 10.0)
        evidence = [
            f"herat_flow:{event.event_id or event.epoch}"
            for event in window_flows[-8:]
        ]
        evidence.extend(
            f"herat_carry:{quote.quote_id or quote.epoch}" for quote in carries
        )
        evidence.extend(
            f"herat_usdt:{quote.quote_id or quote.epoch}" for quote in usdt[-4:]
        )
        components = [flow_component, carry_component, usdt_component]
        contribution = PillarContribution(
            pillar_id=self.PILLAR_ID,
            target=TARGET_HERAT,
            delta_bps=_clip(math.fsum(components), -30.0, 30.0),
            sigma_bps=_clip(_std(components) + 8.0, 4.0, 60.0),
            evidence_ids=evidence,
            common_cause_ids=tuple(causes),
            participates_in_directional_vote=True,
            available=bool(window_flows or carries or usdt),
            validity=VALIDITY_VALID,
            meta={
                "flow_imbalance": imbalance,
                "tomorrow_carry_bps": tomorrow_spread,
                "today_carry_bps": today_spread,
                "usdt_impulse_bps": usdt_impulse_bps,
                "model_version": self.MODEL_VERSION,
            },
        )
        return contribution.disabled(deletion_mode) if deletion_mode else contribution


@dataclass(frozen=True)
class HeratNewsItem:
    item_id: str
    effective_epoch: int
    observed_epoch: int
    direction_bps: float
    confidence: float = 0.5
    common_cause_ids: tuple[str, ...] = ()
    region: str = "IRAN"
    denied: bool = False
    lifecycle_state: str = "ANNOUNCED"
    revisions: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.item_id, str) or not self.item_id:
            raise ValueError("item_id must be a non-empty string")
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
        if self.region not in ("IRAN", "REGIONAL", "GLOBAL"):
            raise ValueError("region must be IRAN, REGIONAL or GLOBAL")
        if not isinstance(self.denied, bool):
            raise TypeError("denied must be a bool")
        _require_int(self.revisions, "revisions", min_value=0)


@dataclass(frozen=True)
class HeratTapeResponse:
    epoch: int
    channel: str
    move_bps: float
    common_cause_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_int(self.epoch, "epoch", min_value=0)
        if self.channel not in ("HERAT_DIRECT", "USDT_IRT"):
            raise ValueError("channel must be HERAT_DIRECT or USDT_IRT")
        object.__setattr__(
            self, "move_bps", _require_finite(self.move_bps, "move_bps")
        )
        object.__setattr__(
            self,
            "common_cause_ids",
            _freeze_str_tuple(self.common_cause_ids, "common_cause_ids"),
        )


def _coerce_herat_news(item: Any) -> HeratNewsItem:
    if isinstance(item, HeratNewsItem):
        return item
    if isinstance(item, Mapping):
        return HeratNewsItem(
            item_id=item["item_id"],
            effective_epoch=item["effective_epoch"],
            observed_epoch=item.get("observed_epoch", item["effective_epoch"]),
            direction_bps=item.get("direction_bps", 0.0),
            confidence=item.get("confidence", 0.5),
            common_cause_ids=item.get("common_cause_ids", ()),
            region=item.get("region", "IRAN"),
            denied=item.get("denied", False),
            lifecycle_state=item.get("lifecycle_state", "ANNOUNCED"),
            revisions=item.get("revisions", 0),
        )
    raise TypeError("news items must be HeratNewsItem or mappings")


def _coerce_tape(item: Any) -> HeratTapeResponse:
    if isinstance(item, HeratTapeResponse):
        return item
    if isinstance(item, Mapping):
        return HeratTapeResponse(
            epoch=item["epoch"],
            channel=item.get("channel", "HERAT_DIRECT"),
            move_bps=item.get("move_bps", 0.0),
            common_cause_ids=item.get("common_cause_ids", ()),
        )
    raise TypeError("tape responses must be HeratTapeResponse or mappings")


class HeratNewsPillar:
    """Iranian FX news with observed ``HERAT_DIRECT`` + ``USDT_IRT`` tape."""

    PILLAR_ID = "herat_news"
    MODEL_VERSION = "herat-news-1"

    def evaluate(
        self,
        *,
        cutoff_epoch: int,
        news_items: Sequence[Any] = (),
        tape_responses: Sequence[Any] = (),
        deletion_mode: str | None = None,
    ) -> PillarContribution:
        _require_int(cutoff_epoch, "cutoff_epoch", min_value=0)
        _validate_deletion_mode(deletion_mode)
        as_of: list[HeratNewsItem] = []
        for item in map(_coerce_herat_news, news_items):
            if item.effective_epoch > cutoff_epoch or item.observed_epoch > cutoff_epoch:
                continue
            as_of.append(item)

        def _is_denied(item: HeratNewsItem) -> bool:
            return item.denied or item.lifecycle_state in (
                "DENIED",
                "CANCELLED",
                "EXPIRED",
            )

        # ``P1-13``: latest revision per item wins; a denial cancels positives.
        resolved, denied_count = _resolve_latest_news_items(
            as_of, is_denied=_is_denied
        )
        visible = [item for item in resolved if not _is_denied(item)]
        tape = sorted(
            (
                response
                for response in map(_coerce_tape, tape_responses)
                if response.epoch <= cutoff_epoch
            ),
            key=lambda response: response.epoch,
        )
        herat_direct = next(
            (
                response.move_bps
                for response in reversed(tape)
                if response.channel == "HERAT_DIRECT"
                and cutoff_epoch - response.epoch <= 300
            ),
            0.0,
        )
        usdt_irt = next(
            (
                response.move_bps
                for response in reversed(tape)
                if response.channel == "USDT_IRT"
                and cutoff_epoch - response.epoch <= 300
            ),
            0.0,
        )
        entries = [
            (
                _clip(item.direction_bps, -30.0, 30.0) * item.confidence,
                item.common_cause_ids,
            )
            for item in visible
        ]
        delta, dispersion, causes, _ = _aggregate_news_causes(entries)
        if herat_direct != 0.0 and delta != 0.0:
            if (herat_direct > 0.0) == (delta > 0.0):
                delta *= 1.15
            else:
                delta *= 0.75
        delta += _clip(usdt_irt * 0.1, -5.0, 5.0)
        sigma = _clip(_std(dispersion) + 9.0, 4.0, 60.0)
        tape_causes: set[str] = set()
        for response in tape:
            tape_causes.update(response.common_cause_ids)
        causes_tuple = tuple(causes)
        protective = sorted(set(causes_tuple) & tape_causes)
        if protective:
            sigma = _clip(
                sigma * (1.0 + 0.15 * min(2, len(protective))), 4.0, 90.0
            )
        evidence = [f"herat_news:{item.item_id}" for item in visible]
        evidence.extend(
            f"herat_tape:{response.channel}:{response.epoch}"
            for response in tape[-4:]
        )
        contribution = PillarContribution(
            pillar_id=self.PILLAR_ID,
            target=TARGET_HERAT,
            delta_bps=_clip(delta, -MAX_HERAT_PILLAR_BPS, MAX_HERAT_PILLAR_BPS),
            sigma_bps=sigma,
            evidence_ids=evidence,
            common_cause_ids=causes_tuple,
            participates_in_directional_vote=True,
            available=bool(visible or tape),
            validity=VALIDITY_VALID if visible else VALIDITY_UNAVAILABLE,
            meta={
                "denied_count": denied_count,
                "herat_direct_bps": herat_direct,
                "usdt_irt_bps": usdt_irt,
                "protective_causes": tuple(protective),
                "model_version": self.MODEL_VERSION,
            },
        )
        return contribution.disabled(deletion_mode) if deletion_mode else contribution


class HeratTimePillar:
    """Native Jalali Herat schedule with a non-voting scale-only correction."""

    PILLAR_ID = "herat_time"
    MODEL_VERSION = "herat-time-1"
    participates_in_directional_vote = False
    is_time_pillar = True

    def evaluate(
        self,
        *,
        origin_epoch: int,
        horizon_minutes: int = 60,
        time_mode: str = "none",
        oof_standardized_errors: Sequence[float] = (),
        base_sigma_bps: float = 12.0,
        time_of_day_bias_bps: float = 0.0,
        active_shock: bool = False,
        locked_floor_sigma_bps: float = 0.0,
        reopen_gap_sigma_bps: float = 0.0,
        shield_sigma_bps: float = 0.0,
        deletion_mode: str | None = None,
    ) -> PillarContribution:
        _require_int(origin_epoch, "origin_epoch", min_value=0)
        _require_int(horizon_minutes, "horizon_minutes", min_value=1)
        _validate_time_mode(time_mode)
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
        instant = classify_venue_instant("HERAT_FX", origin_epoch)
        status = instant.status
        center = float(time_of_day_bias_bps)
        if status == STATUS_EARLY_CLOSE:
            center -= 1.5
        elif status == STATUS_REOPEN_TRANSITION:
            center += 1.5
        elif status == STATUS_CLOSED:
            center = 0.0
        center = _clip(center, -8.0, 8.0)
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
            target=TARGET_HERAT,
            delta_bps=delta,
            sigma_bps=sigma,
            evidence_ids=(
                f"herat_time:jalali:{jalali[0]:04d}-{jalali[1]:02d}-{jalali[2]:02d}",
                f"herat_time:status:{status}",
            ),
            participates_in_directional_vote=False,
            available=True,
            validity=VALIDITY_VALID,
            meta={
                "time_mode": time_mode,
                "venue_status": status,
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


@dataclass(frozen=True)
class HeratPillarBundle:
    """Four-pillar Herat combination with matched H0 branch ablations."""

    contributions: Mapping[str, PillarContribution]
    h0_p50_bps: float
    h0_sigma_bps: float
    combined_p50_bps: float
    combined_sigma_bps: float
    branch_removals: Mapping[str, float]
    deletion_mode: str | None = None
    removed: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        frozen = dict(self.contributions)
        for key, contribution in frozen.items():
            if key != contribution.pillar_id:
                raise ValueError(
                    f"key {key!r} != pillar_id {contribution.pillar_id!r}"
                )
            if contribution.target != TARGET_HERAT:
                raise ValueError(f"pillar {key!r} is not a {TARGET_HERAT} pillar")
        object.__setattr__(
            self, "contributions", MappingProxyType(dict(sorted(frozen.items())))
        )
        for name in (
            "h0_p50_bps",
            "h0_sigma_bps",
            "combined_p50_bps",
            "combined_sigma_bps",
        ):
            object.__setattr__(
                self, name, _require_finite(getattr(self, name), name)
            )
        if self.h0_sigma_bps < 0.0 or self.combined_sigma_bps < 0.0:
            raise ValueError("sigmas must be >= 0")
        object.__setattr__(
            self,
            "branch_removals",
            MappingProxyType(
                {
                    str(branch): _require_finite(
                        value, f"branch_removals[{branch}]"
                    )
                    for branch, value in sorted(self.branch_removals.items())
                }
            ),
        )
        object.__setattr__(
            self, "removed", _freeze_str_tuple(self.removed, "removed")
        )
        _validate_deletion_mode(self.deletion_mode)

    @property
    def directional_vote_count(self) -> int:
        return sum(
            1
            for contribution in self.contributions.values()
            if contribution.participates_in_directional_vote
            and contribution.available
            and contribution.delta_bps != 0.0
        )

    @property
    def time_pillar_votes(self) -> int:
        return sum(
            1
            for contribution in self.contributions.values()
            if contribution.is_time_pillar
            and contribution.participates_in_directional_vote
        )

    def contribution(self, pillar_id: str) -> PillarContribution:
        try:
            return self.contributions[pillar_id]
        except KeyError as exc:
            raise KeyError(f"no pillar {pillar_id!r} in bundle") from exc


def _h0_components(
    h0_components: Mapping[str, Any] | None,
) -> tuple[float, float]:
    if not h0_components:
        return 0.0, 0.0
    centers: list[float] = []
    sigmas: list[float] = []
    for branch, component in h0_components.items():
        if isinstance(component, Mapping):
            center = component.get("p50_bps", 0.0)
            sigma = component.get("sigma_bps", 0.0)
        elif hasattr(component, "p50_bps"):
            center = getattr(component, "p50_bps")
            sigma = getattr(component, "sigma_bps")
        else:
            center, sigma = component
        centers.append(_require_finite(center, f"h0_components[{branch}].p50"))
        sigmas.append(
            max(0.0, _require_finite(sigma, f"h0_components[{branch}].sigma"))
        )
    weights = [HERAT_H0_WEIGHTS.get(str(branch), 0.0) for branch in h0_components]
    total = math.fsum(weights)
    if total <= 0.0:
        p50 = _mean(centers)
    else:
        p50 = math.fsum(
            weight * center for weight, center in zip(weights, centers)
        ) / total
    sigma = math.sqrt(math.fsum(value ** 2 for value in sigmas))
    return p50, sigma


def evaluate_herat_pillars(
    contributions: Sequence[PillarContribution],
    *,
    h0_components: Mapping[str, Any] | None = None,
    remove_branches: Sequence[str] = (),
    removals: Sequence[str] = (),
    deletion_mode: str | None = None,
) -> HeratPillarBundle:
    """Combine Herat pillars with H0 branch ablations and both semantics."""

    _validate_deletion_mode(deletion_mode)
    removed_branches = tuple(str(branch) for branch in remove_branches)
    unknown = [
        branch for branch in removed_branches if branch not in HERAT_BRANCH_TO_PILLAR
    ]
    if unknown:
        raise ContractViolation("UNKNOWN_HERAT_BRANCH", f"unknown branches {unknown}")
    disabled = {str(item) for item in removals} | {
        HERAT_BRANCH_TO_PILLAR[branch] for branch in removed_branches
    }
    if disabled and deletion_mode is None:
        raise ContractViolation(
            "DELETION_MODE_REQUIRED", "removals require an explicit deletion_mode"
        )
    # ``P1-12``: family deletion also removes every transitive descendant.
    disabled = _expand_deletion_targets(contributions, disabled, deletion_mode)
    effective_removed_branches = set(removed_branches)
    if deletion_mode == DELETE_FAMILY_AND_DESCENDANTS:
        effective_removed_branches |= {
            branch
            for branch, pillar_id in HERAT_BRANCH_TO_PILLAR.items()
            if pillar_id in disabled
        }
    processed: list[PillarContribution] = []
    for contribution in contributions:
        if contribution.target != TARGET_HERAT:
            raise ContractViolation(
                "DESK_TARGET_MISMATCH",
                f"{contribution.pillar_id!r} is not a {TARGET_HERAT} pillar",
            )
        if contribution.pillar_id in disabled:
            processed.append(contribution.disabled(deletion_mode))
        else:
            processed.append(contribution)
    trimmed = _trim_common_causes(processed)
    # ``P1-11``/``P1-12``: H0 must drop the removed branches before weighting.
    active_h0 = {
        branch: component
        for branch, component in (h0_components or {}).items()
        if branch not in effective_removed_branches
    }
    h0_p50, h0_sigma = _h0_components(active_h0)
    combined_delta = _clip(math.fsum(trimmed.values()), -60.0, 60.0)
    active_sigmas = [
        item.sigma_bps
        for item in processed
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
    branch_removals: dict[str, float] = {}
    for branch, pillar_id in HERAT_BRANCH_TO_PILLAR.items():
        remaining = math.fsum(
            value for key, value in trimmed.items() if key != pillar_id
        )
        # Removing a branch must remove its H0 leg *and* its residual leg.
        branch_h0_p50, _ = _h0_components(
            {
                key: value
                for key, value in active_h0.items()
                if key != branch
            }
        )
        branch_removals[branch] = _clip(
            branch_h0_p50 + remaining, -120.0, 120.0
        )
    return HeratPillarBundle(
        contributions={item.pillar_id: item for item in processed},
        h0_p50_bps=h0_p50,
        h0_sigma_bps=h0_sigma,
        combined_p50_bps=h0_p50 + combined_delta,
        combined_sigma_bps=combined_sigma,
        branch_removals=branch_removals,
        deletion_mode=deletion_mode,
        removed=tuple(sorted(disabled)),
    )








