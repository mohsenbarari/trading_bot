"""Deterministic scrubbing of private melted-gold headline price typos.

Two consumers share these rules:

* the offline historical scrubber classifies every archived offer against a
  bounded sliding-window reference and publishes a *new* scrubbed projection;
  ``market_data.market_facts`` lineage is never rewritten;
* the live ingress guard reuses the same arithmetic with a strictly causal
  window so a poisoned quote never reaches
  ``refresh_private_gold_paper_minutes`` or the coin estimator.

Nothing here logs, stores, or returns raw message text.  A description is
reduced to a small set of boolean/numeric signals before it leaves memory.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from statistics import median
import re
from typing import Sequence


SCRUBBER_VERSION = "private-gold-scrubber-v1"

# Status vocabulary shared by the offline scrubber and the live guard.
CLEAN = "CLEAN"
CORRECTED_DESCRIPTION_PRICE = "CORRECTED_DESCRIPTION_PRICE"
CORRECTED_MILLION_OFFSET = "CORRECTED_MILLION_OFFSET"
CORRECTED_SCALE_ZERO = "CORRECTED_SCALE_ZERO"
QUARANTINED_OUTLIER = "QUARANTINED_OUTLIER"
TAGGED_DEFERRED_SETTLEMENT = "TAGGED_DEFERRED_SETTLEMENT"
TAGGED_CONDITIONAL_OFFER = "TAGGED_CONDITIONAL_OFFER"

SCRUB_STATUSES = frozenset(
    {
        CLEAN,
        CORRECTED_DESCRIPTION_PRICE,
        CORRECTED_MILLION_OFFSET,
        CORRECTED_SCALE_ZERO,
        QUARANTINED_OUTLIER,
        TAGGED_DEFERRED_SETTLEMENT,
        TAGGED_CONDITIONAL_OFFER,
    }
)

# A mesghal quote outside this envelope is not an economic observation.
EXTREME_PRICE_FLOOR_TOMAN = 30_000_000
EXTREME_PRICE_CEILING_TOMAN = 250_000_000
# Live guard may see legendary stale magnitudes; Rule C stays inside these.
SCALE_CANDIDATE_FLOOR_TOMAN = 1_000_000
SCALE_CANDIDATE_CEILING_TOMAN = 1_000_000_000

SAME_BOOK_WINDOW_SECONDS = 600
SAME_BOOK_WINDOW_FALLBACK_SECONDS = 1_800
MAX_NEIGHBORS = 51
CROSS_BOOK_WINDOW_SECONDS = 3_600
CROSS_BOOK_MIN_SPREAD_SAMPLES = 5
CROSS_BOOK_MAX_JUMP_TOMAN = 350_000
ANCHOR_MAX_STALENESS_MINUTES = 15

PREFILTER_WINDOW_SECONDS = 600
PREFILTER_MIN_ITEMS = 3
PREFILTER_MAX_DEVIATION_TOMAN = 600_000

ANOMALY_THRESHOLD_FLOOR_TOMAN = 650_000
ANOMALY_MAD_MULTIPLE = 5.0
ANOMALY_MAD_FLOOR_TOMAN = 40_000
QUARANTINE_THRESHOLD_FLOOR_TOMAN = 800_000
QUARANTINE_MAD_MULTIPLE = 6.0
QUARANTINE_MAD_FLOOR_TOMAN = 45_000

DESCRIPTION_TOLERANCE_FLOOR_TOMAN = 180_000
DESCRIPTION_MAD_MULTIPLE = 3.0
MILLION_OFFSET_STEPS: tuple[int, ...] = tuple(range(-10, 0)) + tuple(range(1, 11))
MILLION_TOLERANCE_FLOOR_TOMAN = 175_000
MILLION_TOLERANCE_MAD_MULTIPLE = 2.5
MILLION_TOLERANCE_MAD_FLOOR_TOMAN = 35_000
MILLION_OFFSET_TOMAN = 1_000_000

# Live ingress uses slightly wider floors: a causal window has fewer samples.
INGRESS_ANOMALY_THRESHOLD_FLOOR_TOMAN = 650_000
INGRESS_QUARANTINE_THRESHOLD_FLOOR_TOMAN = 850_000
INGRESS_LOOKBACK_SECONDS = 900
INGRESS_SHORT_LOOKBACK_SECONDS = 900
# A 28-minute live lull emptied the 900s window on 2026-12-04 and two noisy
# opening quotes became the reference.  The ingress guard therefore also keeps a
# four-hour causal window (and pools the two sides of one submarket) before it
# ever falls back to "no reference at all".
INGRESS_EXTENDED_LOOKBACK_SECONDS = 14_400
# Bound the adaptive band: an unbounded MAD let ``5 * 300_000`` blind the
# million-offset detector to a real ``+1_000_000`` typo wave.
INGRESS_ANOMALY_MAD_CAP_TOMAN = 80_000
INGRESS_ANOMALY_THRESHOLD_CEILING_TOMAN = 650_000
# An intraday bid/ask offset of 230_000 around a +1M typo stayed inside 175_000
# and was accepted as CLEAN; the live ingress floor is therefore wider.
INGRESS_MILLION_TOLERANCE_FLOOR_TOMAN = 260_000
INGRESS_SIBLING_LOOKBACK_SECONDS = 3_600
INGRESS_SIBLING_RECENT_SECONDS = 180
INGRESS_SIBLING_MIN_JUMP_TOMAN = 550_000

ANCHOR_TRADE_FORM = "PAPER_NORMAL"
ANCHOR_SETTLEMENT_PREFERENCE = ("TOMORROW", "TODAY")
SIBLING_TRADE_FORMS = ("PAPER_NORMAL", "PHYSICAL")

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
# ``توضیحات ❗️ : ۵۰۰ گرم یکشنبه`` is a real template: the marker keyword and
# the colon are not adjacent, so a bounded gap is allowed before the colon.
_DESCRIPTION_SECTION = re.compile(
    r"(?:توضیحات|توضیح|شرایط|شرط)[^:：\n]{0,32}[:：]\s*(.*)",
    re.S,
)
_DEFERRED_DAY_TAGS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"پس\s*فردا"), "PASFARDA"),
    (re.compile(r"یک\s*شنبه"), "SUNDAY"),
    (re.compile(r"دو\s*شنبه"), "MONDAY"),
    (re.compile(r"سه\s*شنبه"), "TUESDAY"),
    (re.compile(r"چهار\s*شنبه"), "WEDNESDAY"),
    (re.compile(r"پنج\s*شنبه"), "THURSDAY"),
    (re.compile(r"شنبه"), "SATURDAY"),
    (re.compile(r"جمعه"), "FRIDAY"),
    (re.compile(r"هفته\s*(?:بعد|آینده)"), "NEXT_WEEK"),
)
_CONDITION_TAGS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"تک\s*فقره|یک\s*فقره|فیش|واریز|چک"), "PAYMENT_SLIP"),
    (re.compile(r"تعویض|\d+\s*(?:خط|خ\b)"), "SWAP_LINE"),
)
_PRICE_TOKEN = re.compile(r"(?<![\d,./])(\d{1,3}(?:[,./]\d{3})+|\d+)(?![\d,./])")
_PRICE_UNIT_SUFFIX = re.compile(
    r"^\s{0,6}(?:میلیارد|ملیارد|گرم|گ\b|کیلو|خط|خ\b|ساعت|تا\b|عدد|فقره)"
)
_PRICE_HOUR_PREFIX = re.compile(r"تا\s*ساعت\s*$")
EIGHT_DIGIT_PRICE = (30_000_000, 250_000_000)
SIX_DIGIT_PRICE = (30_000, 250_000)


@dataclass(frozen=True, slots=True)
class DescriptionSignals:
    """Privacy-minimized facts extracted from an offer description tail."""

    has_description: bool = False
    deferred_day_tag: str | None = None
    condition_tag: str | None = None
    explicit_price_toman: int | None = None


def normalize_scrubber_text(value: str | None) -> str:
    """Persian/Arabic digits to ASCII, ZWNJ and direction marks to spaces."""

    return (
        str(value or "")
        .translate(_DIGITS)
        .replace("\u200c", " ")
        .replace("\u200f", " ")
        .replace("\u200e", " ")
    )


def _deferred_day_tag(tail: str) -> str | None:
    for marker, tag in _DEFERRED_DAY_TAGS:
        if marker.search(tail):
            return tag
    return None


def _condition_tag(tail: str) -> str | None:
    for marker, tag in _CONDITION_TAGS:
        if marker.search(tail):
            return tag
    return None


def _explicit_price_toman(tail: str) -> int | None:
    """Return a plausible corrected mesghal price, never an amount or weight."""

    precise: int | None = None
    thousands: int | None = None
    for match in _PRICE_TOKEN.finditer(tail):
        digits = re.sub(r"\D", "", match.group(1))
        if not digits:
            continue
        value = int(digits)
        if _PRICE_UNIT_SUFFIX.match(tail[match.end(): match.end() + 10]):
            continue
        if _PRICE_HOUR_PREFIX.search(tail[max(0, match.start() - 12): match.start()]):
            continue
        if len(digits) in {8, 9}:
            if precise is None and EIGHT_DIGIT_PRICE[0] <= value <= EIGHT_DIGIT_PRICE[1]:
                precise = value
        elif len(digits) == 6:
            if thousands is None and SIX_DIGIT_PRICE[0] <= value <= SIX_DIGIT_PRICE[1]:
                thousands = value * 1_000
    return precise if precise is not None else thousands


def extract_description_signals(raw_text: str | None) -> DescriptionSignals:
    """Reduce a raw offer to deferred-day, condition, and price signals."""

    if not raw_text or not any(
        marker in raw_text for marker in ("توضیح", "شرایط", "شرط")
    ):
        return DescriptionSignals()
    text = normalize_scrubber_text(raw_text)
    if not text:
        return DescriptionSignals()
    section = _DESCRIPTION_SECTION.search(text)
    if section is None:
        return DescriptionSignals()
    tail = section.group(1).strip()
    if not tail:
        return DescriptionSignals()
    return DescriptionSignals(
        has_description=True,
        deferred_day_tag=_deferred_day_tag(tail),
        condition_tag=_condition_tag(tail),
        explicit_price_toman=_explicit_price_toman(tail),
    )


@dataclass(frozen=True, slots=True)
class ScrubOfferInput:
    """One archived offer; ``fact_id`` is opaque and never a raw identity."""

    fact_id: str
    occurred_epoch: float
    occurred_at_utc: str
    available_at_utc: str
    trade_form: str
    settlement: str
    side: str
    raw_price_toman: int
    quantity_value: str | None = None
    is_conditional_fact: bool = False
    desc_signals: DescriptionSignals = field(default_factory=DescriptionSignals)


@dataclass(frozen=True, slots=True)
class ScrubOfferResult:
    """Classification of one offer; ``clean_price_toman`` is None if quarantined."""

    fact_id: str
    occurred_at_utc: str
    available_at_utc: str
    trade_form: str
    settlement: str
    side: str
    quantity_value: str | None
    raw_price_toman: int
    clean_price_toman: int | None
    scrub_status: str
    offset_toman: int
    reference_price_toman: int | None
    confidence: float
    is_ml_spot_eligible: bool
    deferred_day_tag: str | None
    condition_tag: str | None


PartitionKey = tuple[str, str, str]


def _partition_key(offer: ScrubOfferInput) -> PartitionKey:
    return (offer.trade_form, offer.settlement, offer.side)


def _window_values(
    epochs: Sequence[float],
    values: Sequence[float],
    target: float,
    radius: float,
    *,
    limit: int = MAX_NEIGHBORS,
    exclude_index: int | None = None,
) -> list[float]:
    """Bound the window to ``limit`` nearest neighbors around ``target``.

    This is the O(limit) primitive that keeps the whole pass linear in the row
    count instead of rescanning every partition per row.
    """

    low = bisect_left(epochs, target - radius)
    high = bisect_right(epochs, target + radius)
    if high <= low:
        return []
    pivot = bisect_left(epochs, target, low, high)
    left, right = pivot - 1, pivot
    picked: list[float] = []
    while len(picked) < limit and (left >= low or right < high):
        if right >= high or (
            left >= low and target - epochs[left] <= epochs[right] - target
        ):
            index = left
            left -= 1
        else:
            index = right
            right += 1
        if index == exclude_index:
            continue
        picked.append(values[index])
    return picked


def _median_and_mad(values: Sequence[float]) -> tuple[float | None, float]:
    if not values:
        return None, 0.0
    center = float(median(values))
    deviation = float(median([abs(value - center) for value in values]))
    return center, deviation


def _anchor_curve(offers: Sequence[ScrubOfferInput]) -> "_AnchorCurve":
    """Minute anchor from clean ``PAPER_NORMAL`` quotes, TOMORROW then TODAY."""

    per_settlement: dict[str, dict[int, list[int]]] = {
        settlement: {} for settlement in ANCHOR_SETTLEMENT_PREFERENCE
    }
    for offer in offers:
        if offer.trade_form != ANCHOR_TRADE_FORM:
            continue
        buckets = per_settlement.get(offer.settlement)
        if buckets is None:
            continue
        buckets.setdefault(int(offer.occurred_epoch // 60), []).append(
            offer.raw_price_toman
        )
    minutes: dict[int, float] = {}
    for settlement in ANCHOR_SETTLEMENT_PREFERENCE:
        for minute, prices in per_settlement[settlement].items():
            if minute in minutes:
                continue
            minutes[minute] = float(median(prices))
    return _AnchorCurve(sorted(minutes), [minutes[minute] for minute in sorted(minutes)])


class _AnchorCurve:
    """Nearest-minute lookup over the cross-submarket anchor."""

    __slots__ = ("_minutes", "_values")

    def __init__(self, minutes: Sequence[int], values: Sequence[float]) -> None:
        self._minutes = tuple(minutes)
        self._values = tuple(values)

    @property
    def is_empty(self) -> bool:
        return not self._minutes

    def at(self, minute: int) -> float | None:
        if not self._minutes:
            return None
        position = bisect_left(self._minutes, minute)
        candidates = [index for index in (position, position - 1) if 0 <= index < len(self._minutes)]
        best = min(candidates, key=lambda index: (abs(self._minutes[index] - minute), self._minutes[index]))
        if abs(self._minutes[best] - minute) > ANCHOR_MAX_STALENESS_MINUTES:
            return None
        return self._values[best]


class _SpreadCurve:
    """Per-book rolling spread over the anchor, sampled nearest-first."""

    __slots__ = ("_epochs", "_spreads")

    def __init__(self, samples: Sequence[tuple[float, float]]) -> None:
        ordered = sorted(samples)
        self._epochs = [epoch for epoch, _ in ordered]
        self._spreads = [spread for _, spread in ordered]

    def reference(
        self,
        anchor: _AnchorCurve,
        target_epoch: float,
    ) -> float | None:
        anchor_price = anchor.at(int(target_epoch // 60))
        if anchor_price is None:
            return None
        spreads = _window_values(
            self._epochs,
            self._spreads,
            target_epoch,
            CROSS_BOOK_WINDOW_SECONDS,
        )
        if len(spreads) < CROSS_BOOK_MIN_SPREAD_SAMPLES:
            return None
        return anchor_price + float(median(spreads))


@dataclass(frozen=True, slots=True)
class PriceDecision:
    """Outcome of the shared Rule A/B/C/D engine."""

    scrub_status: str
    clean_price_toman: int | None
    offset_toman: int
    confidence: float


def classify_against_reference(
    *,
    raw_price_toman: int,
    reference_price_toman: float | None,
    mad_toman: float = 0.0,
    explicit_price_toman: int | None = None,
    cross_reference_toman: float | None = None,
    anomaly_floor_toman: float = ANOMALY_THRESHOLD_FLOOR_TOMAN,
    quarantine_floor_toman: float = QUARANTINE_THRESHOLD_FLOOR_TOMAN,
    scale_floor_toman: int = SCALE_CANDIDATE_FLOOR_TOMAN,
    scale_ceiling_toman: int = SCALE_CANDIDATE_CEILING_TOMAN,
    million_tolerance_floor_toman: float = MILLION_TOLERANCE_FLOOR_TOMAN,
) -> PriceDecision:
    """Apply the typo rules against one reference price.

    A cross-submarket disagreement wider than ``CROSS_BOOK_MAX_JUMP_TOMAN``
    blocks every *correction* (the books disagree, so the safe answer is to
    keep the quote) but never blocks quarantine of an impossible magnitude.

    ``million_tolerance_floor_toman`` defaults to the historical offline floor,
    so an archived replay is byte-identical; the live ingress guard passes the
    wider :data:`INGRESS_MILLION_TOLERANCE_FLOOR_TOMAN` because a causal window
    carries fewer samples and a real intraday bid/ask offset sits inside it.
    """

    raw = int(raw_price_toman)
    if reference_price_toman is None:
        return PriceDecision(CLEAN, raw, 0, 0.70)
    reference = float(reference_price_toman)
    mad = max(float(mad_toman), 0.0)
    deviation = abs(raw - reference)
    anomaly_threshold = max(
        float(anomaly_floor_toman),
        ANOMALY_MAD_MULTIPLE * max(mad, ANOMALY_MAD_FLOOR_TOMAN),
    )
    if deviation < anomaly_threshold:
        return PriceDecision(CLEAN, raw, 0, 0.99)
    cross_consistent = cross_reference_toman is None or (
        abs(reference - float(cross_reference_toman)) <= CROSS_BOOK_MAX_JUMP_TOMAN
    )
    if cross_consistent:
        description_tolerance = max(
            float(DESCRIPTION_TOLERANCE_FLOOR_TOMAN),
            DESCRIPTION_MAD_MULTIPLE * max(mad, ANOMALY_MAD_FLOOR_TOMAN),
        )
        if (
            explicit_price_toman is not None
            and abs(int(explicit_price_toman) - reference) <= description_tolerance
        ):
            clean = int(explicit_price_toman)
            return PriceDecision(
                CORRECTED_DESCRIPTION_PRICE,
                clean,
                raw - clean,
                0.97,
            )
        million_tolerance = max(
            float(million_tolerance_floor_toman),
            MILLION_TOLERANCE_MAD_MULTIPLE * max(mad, MILLION_TOLERANCE_MAD_FLOOR_TOMAN),
        )
        candidates = [
            (step, raw - step * MILLION_OFFSET_TOMAN)
            for step in MILLION_OFFSET_STEPS
            if EXTREME_PRICE_FLOOR_TOMAN
            <= raw - step * MILLION_OFFSET_TOMAN
            <= EXTREME_PRICE_CEILING_TOMAN
            and abs(raw - step * MILLION_OFFSET_TOMAN - reference) <= million_tolerance
        ]
        if len(candidates) == 1:
            step, clean = candidates[0]
            if cross_reference_toman is None or (
                abs(clean - float(cross_reference_toman)) <= CROSS_BOOK_MAX_JUMP_TOMAN
            ):
                return PriceDecision(
                    CORRECTED_MILLION_OFFSET,
                    clean,
                    step * MILLION_OFFSET_TOMAN,
                    0.96 if abs(step) == 1 else 0.90,
                )
        for scaled in (raw // 10, raw * 10):
            if (
                scale_floor_toman <= scaled <= scale_ceiling_toman
                and abs(scaled - reference) <= million_tolerance
            ):
                return PriceDecision(
                    CORRECTED_SCALE_ZERO,
                    scaled,
                    raw - scaled,
                    0.93,
                )
    quarantine_threshold = max(
        float(quarantine_floor_toman),
        QUARANTINE_MAD_MULTIPLE * max(mad, QUARANTINE_MAD_FLOOR_TOMAN),
    )
    if deviation >= quarantine_threshold:
        return PriceDecision(QUARANTINED_OUTLIER, None, 0, 0.95)
    return PriceDecision(CLEAN, raw, 0, 0.75)


def _clean_partitions(
    offers: Sequence[ScrubOfferInput],
) -> tuple[
    dict[PartitionKey, tuple[list[float], list[int], list[str]]],
    dict[str, tuple[PartitionKey, int]],
    list[ScrubOfferInput],
]:
    """Pass 1: bounded local-median pre-filter that builds the clean pool."""

    grouped: dict[PartitionKey, list[tuple[float, int, str, ScrubOfferInput]]] = {}
    for offer in offers:
        if (
            offer.desc_signals.deferred_day_tag is not None
            or offer.desc_signals.condition_tag is not None
            or offer.is_conditional_fact
        ):
            continue
        if not (
            EXTREME_PRICE_FLOOR_TOMAN
            <= int(offer.raw_price_toman)
            <= EXTREME_PRICE_CEILING_TOMAN
        ):
            continue
        grouped.setdefault(_partition_key(offer), []).append(
            (float(offer.occurred_epoch), int(offer.raw_price_toman), offer.fact_id, offer)
        )
    partitions: dict[PartitionKey, tuple[list[float], list[int], list[str]]] = {}
    index_of: dict[str, tuple[PartitionKey, int]] = {}
    clean_offers: list[ScrubOfferInput] = []
    for key, records in grouped.items():
        records.sort(key=lambda item: (item[0], item[2]))
        epochs = [record[0] for record in records]
        prices = [record[1] for record in records]
        kept_epochs: list[float] = []
        kept_prices: list[int] = []
        kept_ids: list[str] = []
        for index, record in enumerate(records):
            neighbors = _window_values(
                epochs,
                prices,
                epochs[index],
                PREFILTER_WINDOW_SECONDS,
                exclude_index=index,
            )
            if len(neighbors) >= PREFILTER_MIN_ITEMS:
                if (
                    abs(prices[index] - float(median(neighbors)))
                    > PREFILTER_MAX_DEVIATION_TOMAN
                ):
                    continue
            index_of[record[2]] = (key, len(kept_epochs))
            kept_epochs.append(epochs[index])
            kept_prices.append(prices[index])
            kept_ids.append(record[2])
            clean_offers.append(record[3])
        partitions[key] = (kept_epochs, kept_prices, kept_ids)
    return partitions, index_of, clean_offers


def scrub_private_gold_offers(
    offers: Sequence[ScrubOfferInput],
) -> list[ScrubOfferResult]:
    """Classify offers in input order with two bounded sliding-window passes."""

    items = list(offers)
    if not items:
        return []
    partitions, index_of, clean_offers = _clean_partitions(items)
    anchor = _anchor_curve(clean_offers)
    spread_samples: dict[PartitionKey, list[tuple[float, float]]] = {}
    if not anchor.is_empty:
        for offer in clean_offers:
            anchor_price = anchor.at(int(offer.occurred_epoch // 60))
            if anchor_price is None:
                continue
            spread_samples.setdefault(_partition_key(offer), []).append(
                (float(offer.occurred_epoch), offer.raw_price_toman - anchor_price)
            )
    spread_curves = {
        key: _SpreadCurve(samples) for key, samples in spread_samples.items()
    }
    return [
        _classify_offer(
            offer,
            partitions=partitions,
            index_of=index_of,
            anchor=anchor,
            spread_curves=spread_curves,
        )
        for offer in items
    ]


def _classify_offer(
    offer: ScrubOfferInput,
    *,
    partitions: dict[PartitionKey, tuple[list[float], list[int], list[str]]],
    index_of: dict[str, tuple[PartitionKey, int]],
    anchor: _AnchorCurve,
    spread_curves: dict[PartitionKey, _SpreadCurve],
) -> ScrubOfferResult:
    """Pass 2: two-sided classification of one offer."""

    signals = offer.desc_signals
    if signals.deferred_day_tag is not None:
        return _tagged_result(offer, status=TAGGED_DEFERRED_SETTLEMENT, confidence=0.98)
    if signals.condition_tag is not None or offer.is_conditional_fact:
        return _tagged_result(offer, status=TAGGED_CONDITIONAL_OFFER, confidence=0.95)
    key = _partition_key(offer)
    epochs, prices, _ = partitions.get(key, ([], [], []))
    own = index_of.get(offer.fact_id)
    own_index = own[1] if own is not None else None
    target = float(offer.occurred_epoch)
    neighbors = _window_values(
        epochs, prices, target, SAME_BOOK_WINDOW_SECONDS, exclude_index=own_index
    )
    if len(neighbors) < 3:
        neighbors = _window_values(
            epochs,
            prices,
            target,
            SAME_BOOK_WINDOW_FALLBACK_SECONDS,
            exclude_index=own_index,
        )
    same_median, same_mad = (
        _median_and_mad(neighbors) if len(neighbors) >= 2 else (None, 0.0)
    )
    curve = spread_curves.get(key)
    cross_reference = curve.reference(anchor, target) if curve is not None else None
    reference = same_median if same_median is not None else cross_reference
    decision = classify_against_reference(
        raw_price_toman=offer.raw_price_toman,
        reference_price_toman=reference,
        mad_toman=same_mad,
        explicit_price_toman=signals.explicit_price_toman,
        cross_reference_toman=cross_reference,
    )
    return ScrubOfferResult(
        fact_id=offer.fact_id,
        occurred_at_utc=offer.occurred_at_utc,
        available_at_utc=offer.available_at_utc,
        trade_form=offer.trade_form,
        settlement=offer.settlement,
        side=offer.side,
        quantity_value=offer.quantity_value,
        raw_price_toman=int(offer.raw_price_toman),
        clean_price_toman=decision.clean_price_toman,
        scrub_status=decision.scrub_status,
        offset_toman=decision.offset_toman,
        reference_price_toman=int(round(reference)) if reference is not None else None,
        confidence=decision.confidence,
        is_ml_spot_eligible=decision.scrub_status
        not in {
            QUARANTINED_OUTLIER,
            TAGGED_DEFERRED_SETTLEMENT,
            TAGGED_CONDITIONAL_OFFER,
        },
        deferred_day_tag=signals.deferred_day_tag,
        condition_tag=signals.condition_tag,
    )


def _tagged_result(
    offer: ScrubOfferInput,
    *,
    status: str,
    confidence: float,
) -> ScrubOfferResult:
    """Structural offer: keep the quote, exclude it from the spot curve."""

    return ScrubOfferResult(
        fact_id=offer.fact_id,
        occurred_at_utc=offer.occurred_at_utc,
        available_at_utc=offer.available_at_utc,
        trade_form=offer.trade_form,
        settlement=offer.settlement,
        side=offer.side,
        quantity_value=offer.quantity_value,
        raw_price_toman=int(offer.raw_price_toman),
        clean_price_toman=int(offer.raw_price_toman),
        scrub_status=status,
        offset_toman=0,
        reference_price_toman=None,
        confidence=confidence,
        is_ml_spot_eligible=False,
        deferred_day_tag=offer.desc_signals.deferred_day_tag,
        condition_tag=offer.desc_signals.condition_tag,
    )


__all__ = [
    "CLEAN",
    "CORRECTED_DESCRIPTION_PRICE",
    "CORRECTED_MILLION_OFFSET",
    "CORRECTED_SCALE_ZERO",
    "DescriptionSignals",
    "MAX_NEIGHBORS",
    "PriceDecision",
    "QUARANTINED_OUTLIER",
    "SCRUBBER_VERSION",
    "SCRUB_STATUSES",
    "ScrubOfferInput",
    "ScrubOfferResult",
    "TAGGED_CONDITIONAL_OFFER",
    "TAGGED_DEFERRED_SETTLEMENT",
    "classify_against_reference",
    "extract_description_signals",
    "normalize_scrubber_text",
    "scrub_private_gold_offers",
]
