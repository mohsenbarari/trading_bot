"""Observed gold and Herat marks for the melted-gold bubble."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
import math
from statistics import median

from core.market_intelligence.private_gold_factor_features import (
    BPS,
    DEFAULT_BAR_SECONDS,
    EXTERNAL_PRICE_BOUNDS,
    TARGET_SETTLEMENT,
    TARGET_TRADE_FORM,
    ExternalQuoteTick,
    ScrubbedOfferTick,
    bar_end_epoch,
    parity_price_toman,
)


BUBBLE_REFERENCE_POLICY = "last_xau_max_last_herat_today_tomorrow"
REFERENCE_SERIES = frozenset({"XAUUSD", "HERAT_TODAY", "HERAT_TOMORROW"})


@dataclass(frozen=True, slots=True)
class BubbleReference:
    gold: ExternalQuoteTick | None
    herat: ExternalQuoteTick | None

    @classmethod
    def from_quotes(cls, latest: Mapping[str, ExternalQuoteTick]) -> BubbleReference:
        today = latest.get("HERAT_TODAY")
        tomorrow = latest.get("HERAT_TOMORROW")
        selected = today if today is not None and (
            tomorrow is None or today.price > tomorrow.price
        ) else tomorrow
        return cls(latest.get("XAUUSD"), selected)

    @property
    def parity_toman(self) -> float:
        if self.gold is None or self.herat is None:
            return 0.0
        return parity_price_toman(self.gold.price, self.herat.price)


def _valid_quotes(
    quotes: Iterable[ExternalQuoteTick], series: Iterable[str],
) -> Iterator[ExternalQuoteTick]:
    bounds = {key: EXTERNAL_PRICE_BOUNDS[key] for key in series}
    for quote in quotes:
        limits = bounds.get(quote.series)
        if (
            limits is not None and limits[0] <= quote.price <= limits[1]
            and math.isfinite(quote.available_epoch) and math.isfinite(quote.occurred_epoch)
        ):
            yield quote


def _update_latest(latest: dict[str, ExternalQuoteTick], quote: ExternalQuoteTick) -> None:
    previous = latest.get(quote.series)
    if previous is None or (
        quote.occurred_epoch, quote.effective_known_epoch
    ) >= (
        previous.occurred_epoch, previous.effective_known_epoch
    ):
        latest[quote.series] = quote


def latest_quotes_at(
    origins: Iterable[float], quotes: Iterable[ExternalQuoteTick], series: Iterable[str],
) -> Iterator[tuple[float, Mapping[str, ExternalQuoteTick]]]:
    """Yield the last observations known at each ascending origin, without an age limit."""

    ordered = iter(sorted(_valid_quotes(quotes, series), key=lambda q: q.effective_known_epoch))
    latest: dict[str, ExternalQuoteTick] = {}
    pending = next(ordered, None)
    for origin in origins:
        while pending is not None and pending.effective_known_epoch <= origin:
            _update_latest(latest, pending)
            pending = next(ordered, None)
        yield origin, latest.copy()


def bubble_reference_at(origin: float, quotes: Iterable[ExternalQuoteTick]) -> BubbleReference:
    """Resolve a single bar origin directly from the live quote cache."""

    latest: dict[str, ExternalQuoteTick] = {}
    for quote in _valid_quotes(quotes, REFERENCE_SERIES):
        if quote.effective_known_epoch <= origin:
            _update_latest(latest, quote)
    return BubbleReference.from_quotes(latest)


def latest_observed_bubble(
    as_of: float, offers: Iterable[ScrubbedOfferTick], quotes: Iterable[ExternalQuoteTick],
) -> dict[str, float | int | str] | None:
    """Measure the last closed paper-tomorrow bar using the original quote marks."""

    buckets: dict[int, list[float]] = defaultdict(list)
    closed = int(as_of) // DEFAULT_BAR_SECONDS * DEFAULT_BAR_SECONDS
    for offer in offers:
        if (
            not offer.is_ml_spot_eligible or offer.clean_price_toman is None
            or offer.clean_price_toman <= 0 or offer.trade_form != TARGET_TRADE_FORM
            or offer.settlement != TARGET_SETTLEMENT
        ):
            continue
        origin = bar_end_epoch(offer.occurred_epoch)
        if offer.effective_known_epoch <= origin <= closed:
            buckets[origin].append(offer.clean_price_toman)
    origin = max((epoch for epoch, prices in buckets.items() if len(prices) >= 2), default=None)
    if origin is None:
        return None
    reference = bubble_reference_at(origin, quotes)
    if reference.gold is None or reference.herat is None:
        return None
    price = float(median(buckets[origin]))
    parity = reference.parity_toman
    return {
        "reference_policy": BUBBLE_REFERENCE_POLICY, "origin_epoch": origin,
        "channel_price_toman": price, "parity_toman": parity,
        "bubble_toman": price - parity, "bubble_bps": BPS * math.log(price / parity),
        "gold_usd": reference.gold.price, "gold_age_seconds": origin - reference.gold.occurred_epoch,
        "herat_toman": reference.herat.price, "herat_series": reference.herat.series,
        "herat_age_seconds": origin - reference.herat.occurred_epoch,
    }
