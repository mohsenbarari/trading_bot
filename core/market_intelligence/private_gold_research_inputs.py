"""Research-only replay inputs for private melted gold.

The module accepts local, structured JSONL exports so a replay can run with no
production credential, database, SSH or network access:

* ``MARKET_OFFERS`` - normalized private offers, compatible with
  :class:`~core.market_intelligence.private_gold_factor_features.ScrubbedOfferTick`;
* ``EXTERNAL_QUOTES`` - ``XAUUSD`` / PAXG / Herat / USDT / coin quotes,
  compatible with ``ExternalQuoteTick``;
* ``NEWS_RELEASES`` - point-in-time economic releases and structured article
  assessments, with published *and* available times kept separate.

Every record is validated: malformed, non-finite, unit-mismatched and
untrusted-availability rows are rejected instead of silently zeroed.  Raw offer
prices are cleaned with a strictly causal reference (only offers that were
already knowable before the message), never with a two-sided archive scrub that
would backdate a later decision onto the original message.

The JSONL inputs accept timezone-aware ISO timestamps or epoch seconds. An
optional first-line HEADER declares the instrument, price unit and capture
policy. A local insert timestamp delays knowability beyond source availability.
News rows are revisions of a release with scheduled, published and available
timestamps. A known pre-release consensus is carried into a sparse actual.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
from statistics import median
from typing import Any, Iterable, Mapping, Sequence

from core.market_intelligence.private_gold_bubble_reference import (
    BubbleReference,
    REFERENCE_SERIES,
    latest_quotes_at,
)
from core.market_intelligence.private_gold_factor_features import (
    CausalBarDataset,
    EXTERNAL_PRICE_BOUNDS,
    TARGET_SETTLEMENT,
    TARGET_TRADE_FORM,
    ExternalQuoteTick,
    ScrubbedOfferTick,
    _ExternalCausalState,
    bar_end_epoch,
    build_causal_bar_dataset,
    parity_price_toman,
)
from core.market_intelligence.private_gold_scrubber import (
    INGRESS_SHORT_LOOKBACK_SECONDS,
    MILLION_OFFSET_TOMAN,
    QUARANTINED_OUTLIER,
    classify_against_reference,
)

INPUT_CONTRACT_VERSION = "private-gold-research-inputs-v1"

MARKET_INSTRUMENT_PREFIX = "MELTED_GOLD"
MARKET_PRICE_UNIT = "TOMAN_PER_MESGHAL_750"
DEFAULT_BAR_SECONDS = 300
MAX_REFERENCE_NEIGHBORS = 31

TRUSTED_AVAILABILITY_SOURCES = frozenset({"REPLAY_EXPORT", "ARCHIVE", "SOURCE"})
OFFER_RECORD_TYPES = frozenset({"OFFER", "PRIVATE_GOLD_OFFER"})
QUOTE_RECORD_TYPES = frozenset({"OFFER", "QUOTE", "REFERENCE", "EXTERNAL_QUOTE"})
GRAM_NOTE_POLICIES = frozenset({"DISABLED", "PROVEN"})
SETTLEMENT_TERMS = frozenset({"CASH", "TODAY", "TOMORROW", "SPOT", "UNKNOWN"})
TRADE_FORMS = frozenset(
    {
        "PHYSICAL",
        "PAPER_NORMAL",
        "PAPER_REVERSE",
        "PAPER_SWIM",
        "NOT_APPLICABLE",
        "UNKNOWN",
    }
)
SIDES = frozenset({"BUY", "SELL", "MID", "UNKNOWN"})
NEWS_TOPICS = frozenset(
    {
        "INFLATION",
        "RATES",
        "FX",
        "ENERGY",
        "METALS",
        "GROWTH",
        "LABOR",
        "GEOPOLITICS",
        "OTHER",
    }
)
_NEWS_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")

_HEADER_KEYS = frozenset(
    {
        "record_type",
        "instrument",
        "price_unit",
        "bar_seconds",
        "gram_note_capture",
        "contract_version",
        "timezone",
    }
)
_OFFER_KEYS = frozenset(
    {
        "record_type",
        "occurred_at_utc",
        "available_at_utc",
        "local_insert_utc",
        "availability_trust",
        "trade_form",
        "settlement",
        "side",
        "clean_price_toman",
        "raw_price_toman",
        "quantity",
        "scrub_status",
        "is_ml_spot_eligible",
        "deferred_day_tag",
        "gram_note",
    }
)
_QUOTE_KEYS = frozenset(
    {
        "record_type",
        "occurred_at_utc",
        "available_at_utc",
        "local_insert_utc",
        "availability_trust",
        "series",
        "price",
        "settlement_term",
    }
)
_NEWS_KEYS = frozenset(
    {
        "record_type",
        "release_id",
        "event_code",
        "topic",
        "scheduled_at_utc",
        "published_at_utc",
        "available_at_utc",
        "local_insert_utc",
        "revision",
        "consensus",
        "actual",
        "surprise_z",
        "sign",
        "confidence",
        "unit",
    }
)


class ResearchInputError(ValueError):
    """Raised when a replay row cannot be trusted for causal research."""


def _epoch(value: Any, *, field_name: str, line: int) -> float:
    if isinstance(value, bool) or value is None:
        raise ResearchInputError(f"line {line}: {field_name} invalid")
    if isinstance(value, (int, float)):
        parsed_value = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ResearchInputError(f"line {line}: {field_name} empty")
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ResearchInputError(
                f"line {line}: {field_name} not ISO-8601"
            ) from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ResearchInputError(
                f"line {line}: {field_name} timezone required"
            )
        parsed_value = parsed.astimezone(timezone.utc).timestamp()
    else:
        raise ResearchInputError(f"line {line}: {field_name} invalid type")
    if not math.isfinite(parsed_value):
        raise ResearchInputError(f"line {line}: {field_name} non-finite")
    return float(parsed_value)


def _finite(value: Any, *, field_name: str, line: int) -> float:
    if isinstance(value, bool) or value is None:
        raise ResearchInputError(f"line {line}: {field_name} invalid")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ResearchInputError(f"line {line}: {field_name} invalid") from exc
    if not math.isfinite(parsed):
        raise ResearchInputError(f"line {line}: {field_name} non-finite")
    return parsed


def _optional_finite(value: Any, *, field_name: str, line: int) -> float | None:
    if value is None:
        return None
    return _finite(value, field_name=field_name, line=line)


def _code(
    value: Any,
    *,
    field_name: str,
    line: int,
    allowed: frozenset[str] | None,
) -> str:
    normalized = str(value or "").strip().upper()
    if not normalized:
        raise ResearchInputError(f"line {line}: {field_name} required")
    if allowed is not None and normalized not in allowed:
        raise ResearchInputError(f"line {line}: {field_name} unsupported")
    return normalized


def _reject_unknown(
    payload: Mapping[str, Any], allowed: frozenset[str], line: int
) -> None:
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise ResearchInputError(f"line {line}: unknown keys {unknown}")


def _iter_jsonl(path: Path) -> Iterable[tuple[int, dict[str, Any], dict[str, Any]]]:
    """Yield ``(line, header, record)`` from a JSONL file with one header."""

    file_path = Path(path)
    if not file_path.is_file():
        raise ResearchInputError(f"input file not found: {file_path.name}")
    header: dict[str, Any] = {}
    started_records = False
    with file_path.open("r", encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            text = raw_line.strip()
            if not text:
                continue
            try:
                payload = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ResearchInputError(f"line {line_number}: not JSON") from exc
            if not isinstance(payload, dict):
                raise ResearchInputError(f"line {line_number}: object required")
            if payload.get("record_type") == "HEADER":
                _reject_unknown(payload, _HEADER_KEYS, line_number)
                if header or started_records:
                    raise ResearchInputError(f"line {line_number}: header must appear once at the start")
                header = dict(payload)
                continue
            started_records = True
            yield line_number, header, payload


def _effective_available(
    occurred: float,
    available: float,
    local_insert: float | None,
    *,
    line: int,
) -> tuple[float, bool]:
    """Availability gate: a later local insert delays knowability."""

    if available < occurred:
        raise ResearchInputError(f"line {line}: available_at before occurred_at")
    effective = max(available, local_insert) if local_insert is not None else available
    return effective, effective > available


def _trust_check(payload: Mapping[str, Any], *, line: int) -> None:
    trust = str(payload.get("availability_trust", "REPLAY_EXPORT")).strip().upper()
    if trust not in TRUSTED_AVAILABILITY_SOURCES:
        raise ResearchInputError(f"line {line}: untrusted availability source")


@dataclass(frozen=True, slots=True)
class OfferRecord:
    """One validated offer row, before any causal price decision."""

    occurred_epoch: float
    available_epoch: float
    trade_form: str
    settlement: str
    side: str
    price_toman: int
    price_is_clean: bool
    quantity: float
    scrub_status: str
    is_ml_spot_eligible: bool
    deferred_day_tag: str | None
    gram_note: int | None


@dataclass(frozen=True, slots=True)
class QuoteRecord:
    occurred_epoch: float
    available_epoch: float
    series: str
    price: float


@dataclass(frozen=True, slots=True)
class NewsRelease:
    """One point-in-time economic release or structured article assessment.

    ``published_epoch`` is when the release itself became public;
    ``available_epoch`` is when this replay could first act on it (ingest,
    replication delay, or a later revision).  Both are kept because they answer
    different questions.
    """

    release_id: str
    event_code: str
    topic: str
    scheduled_epoch: float
    published_epoch: float
    available_epoch: float
    revision: int
    consensus: float | None
    actual: float | None
    surprise_z: float | None
    sign: int
    confidence: float
    unit: str

    @property
    def matured_epoch(self) -> float:
        """Instant from which the actual/surprise may legally be used."""

        return max(float(self.published_epoch), float(self.available_epoch))


def _header_contract(
    header: Mapping[str, Any],
    *,
    expected_unit: str | None,
) -> tuple[int, str | None]:
    """Validate an optional file header and return ``(bar_seconds, gram)``."""

    bar_seconds = int(header.get("bar_seconds", DEFAULT_BAR_SECONDS))
    if bar_seconds != DEFAULT_BAR_SECONDS:
        raise ResearchInputError("only closed 5-minute bars are supported")
    price_unit = header.get("price_unit")
    if (
        expected_unit is not None
        and price_unit is not None
        and str(price_unit).strip().upper() != expected_unit
    ):
        raise ResearchInputError("price_unit does not match the research contract")
    instrument = header.get("instrument")
    if (
        expected_unit is not None
        and instrument is not None
        and not str(instrument).startswith(MARKET_INSTRUMENT_PREFIX)
    ):
        raise ResearchInputError("instrument is not a melted-gold series")
    gram = header.get("gram_note_capture")
    return bar_seconds, (str(gram).strip().upper() if gram is not None else None)


def load_offer_records(path: Path) -> tuple[list[OfferRecord], dict[str, Any]]:
    """Load and validate a normalized private-offer JSONL export."""

    records: list[OfferRecord] = []
    header_seen: dict[str, Any] = {}
    for line, header, payload in _iter_jsonl(path):
        header_seen = header
        _reject_unknown(payload, _OFFER_KEYS, line)
        if payload.get("record_type") is not None:
            _code(payload["record_type"], field_name="record_type", line=line, allowed=OFFER_RECORD_TYPES)
        _trust_check(payload, line=line)
        occurred = _epoch(
            payload.get("occurred_at_utc"), field_name="occurred_at_utc", line=line
        )
        available = _epoch(
            payload.get("available_at_utc"), field_name="available_at_utc", line=line
        )
        local_insert = (
            None
            if payload.get("local_insert_utc") is None
            else _epoch(
                payload.get("local_insert_utc"),
                field_name="local_insert_utc",
                line=line,
            )
        )
        effective, _gated = _effective_available(
            occurred, available, local_insert, line=line
        )
        clean_price = payload.get("clean_price_toman")
        raw_price = payload.get("raw_price_toman")
        if (clean_price is None) == (raw_price is None):
            raise ResearchInputError(
                f"line {line}: exactly one of clean_price_toman/raw_price_toman"
            )
        price_field = (
            "clean_price_toman" if clean_price is not None else "raw_price_toman"
        )
        price_value = _finite(
            payload.get(price_field), field_name=price_field, line=line
        )
        if price_value <= 0.0:
            raise ResearchInputError(f"line {line}: price must be positive")
        quantity = payload.get("quantity")
        quantity_value = (
            0.0
            if quantity is None
            else _finite(quantity, field_name="quantity", line=line)
        )
        if quantity_value < 0.0:
            raise ResearchInputError(f"line {line}: quantity must be non-negative")
        gram_note = payload.get("gram_note")
        gram_value: int | None = None
        if gram_note is not None:
            gram_value = int(_finite(gram_note, field_name="gram_note", line=line))
            if not 1 <= gram_value <= 10_000:
                raise ResearchInputError(f"line {line}: gram_note out of range")
        eligible = payload.get("is_ml_spot_eligible", True)
        if not isinstance(eligible, bool):
            raise ResearchInputError(f"line {line}: is_ml_spot_eligible must be boolean")
        records.append(
            OfferRecord(
                occurred_epoch=occurred,
                available_epoch=effective,
                trade_form=_code(
                    payload.get("trade_form"),
                    field_name="trade_form",
                    line=line,
                    allowed=TRADE_FORMS,
                ),
                settlement=_code(
                    payload.get("settlement"),
                    field_name="settlement",
                    line=line,
                    allowed=SETTLEMENT_TERMS,
                ),
                side=_code(
                    payload.get("side"),
                    field_name="side",
                    line=line,
                    allowed=SIDES,
                ),
                price_toman=int(round(price_value)),
                price_is_clean=clean_price is not None,
                quantity=quantity_value,
                scrub_status=str(
                    payload.get("scrub_status") or "CLEAN"
                ).strip().upper(),
                is_ml_spot_eligible=eligible,
                deferred_day_tag=(
                    str(payload["deferred_day_tag"]).strip().upper()
                    if payload.get("deferred_day_tag")
                    else None
                ),
                gram_note=gram_value,
            )
        )
    bar_seconds, gram_capture = _header_contract(
        header_seen, expected_unit=MARKET_PRICE_UNIT
    )
    provenance = {
        "file": Path(path).name,
        "records": len(records),
        "bar_seconds": bar_seconds,
        "price_unit": MARKET_PRICE_UNIT,
        "instrument": MARKET_INSTRUMENT_PREFIX,
        "gram_note_capture": gram_capture or "UNDECLARED",
    }
    return records, provenance


def load_quote_records(path: Path) -> tuple[list[QuoteRecord], dict[str, Any]]:
    """Load and validate the external-quote JSONL export."""

    records: list[QuoteRecord] = []
    header_seen: dict[str, Any] = {}
    for line, header, payload in _iter_jsonl(path):
        header_seen = header
        _reject_unknown(payload, _QUOTE_KEYS, line)
        if payload.get("record_type") is not None:
            _code(payload["record_type"], field_name="record_type", line=line, allowed=QUOTE_RECORD_TYPES)
        _trust_check(payload, line=line)
        occurred = _epoch(
            payload.get("occurred_at_utc"), field_name="occurred_at_utc", line=line
        )
        available = _epoch(
            payload.get("available_at_utc"), field_name="available_at_utc", line=line
        )
        local_insert = (
            None
            if payload.get("local_insert_utc") is None
            else _epoch(
                payload.get("local_insert_utc"),
                field_name="local_insert_utc",
                line=line,
            )
        )
        effective, _gated = _effective_available(
            occurred, available, local_insert, line=line
        )
        series = _code(
            payload.get("series"), field_name="series", line=line, allowed=None
        )
        if series in {"HERAT_TODAY", "HERAT_TOMORROW", "HERAT_UNSPECIFIED"} and "settlement_term" in payload:
            term = _code(
                payload["settlement_term"], field_name="settlement_term", line=line, allowed=SETTLEMENT_TERMS,
            )
            series = {"TODAY": "HERAT_TODAY", "TOMORROW": "HERAT_TOMORROW"}.get(term, "HERAT_UNSPECIFIED")
        bounds = EXTERNAL_PRICE_BOUNDS.get(series)
        if bounds is None:
            raise ResearchInputError(f"line {line}: unsupported external series")
        price = _finite(payload.get("price"), field_name="price", line=line)
        if not bounds[0] <= price <= bounds[1]:
            raise ResearchInputError(f"line {line}: price outside trusted bounds")
        records.append(
            QuoteRecord(
                occurred_epoch=occurred,
                available_epoch=effective,
                series=series,
                price=price,
            )
        )
    _header_contract(header_seen, expected_unit=None)
    provenance = {
        "file": Path(path).name,
        "records": len(records),
        "series": sorted({record.series for record in records}),
    }
    return records, provenance


def load_news_releases(path: Path | None) -> tuple[list[NewsRelease], dict[str, Any]]:
    """Load the point-in-time news export in arrival order.

    Revisions of the same release are ordered by ``available_epoch`` and then by
    ``revision``; a consumer that only knows an earlier arrival therefore sees
    the earlier value, never a later revision.
    """

    if path is None:
        return [], {"file": None, "records": 0, "revisions": 0}
    records: list[NewsRelease] = []
    seen: set[tuple[str, int]] = set()
    last_revision: dict[str, tuple[int, float]] = {}
    prior_consensuses: dict[str, float] = {}
    header_seen: dict[str, Any] = {}
    for line, header, payload in _iter_jsonl(path):
        header_seen = header
        _reject_unknown(payload, _NEWS_KEYS, line)
        release_id = str(payload.get("release_id") or "").strip().upper()
        if not _NEWS_CODE_PATTERN.fullmatch(release_id):
            raise ResearchInputError(f"line {line}: release_id invalid")
        event_code = _code(
            payload.get("event_code"),
            field_name="event_code",
            line=line,
            allowed=None,
        )
        if not _NEWS_CODE_PATTERN.fullmatch(event_code):
            raise ResearchInputError(f"line {line}: event_code invalid")
        topic = str(payload.get("topic") or "OTHER").strip().upper()
        if topic not in NEWS_TOPICS:
            raise ResearchInputError(f"line {line}: topic unsupported")
        scheduled = _epoch(
            payload.get("scheduled_at_utc"), field_name="scheduled_at_utc", line=line
        )
        published = _epoch(
            payload.get("published_at_utc"), field_name="published_at_utc", line=line
        )
        available = _epoch(
            payload.get("available_at_utc"), field_name="available_at_utc", line=line
        )
        if available < published:
            raise ResearchInputError(f"line {line}: available before published")
        if payload.get("local_insert_utc") is not None:
            local_insert = _epoch(
                payload["local_insert_utc"], field_name="local_insert_utc", line=line
            )
            available = max(available, local_insert)
        actual = _optional_finite(payload.get("actual"), field_name="actual", line=line)
        surprise = _optional_finite(payload.get("surprise_z"), field_name="surprise_z", line=line)
        if published < scheduled and (actual is not None or surprise is not None):
            raise ResearchInputError(f"line {line}: realized release published before scheduled")
        revision_value = _finite(
            payload.get("revision", 1), field_name="revision", line=line
        )
        revision = int(revision_value)
        if revision < 1 or float(revision) != revision_value:
            raise ResearchInputError(f"line {line}: revision must be a positive int")
        key = (release_id, revision)
        if key in seen:
            raise ResearchInputError(f"line {line}: duplicate revision")
        seen.add(key)
        previous = last_revision.get(release_id)
        if previous is not None and (revision <= previous[0] or available < previous[1]):
            raise ResearchInputError(f"line {line}: revision out of arrival order")
        last_revision[release_id] = (revision, available)
        consensus = _optional_finite(payload.get("consensus"), field_name="consensus", line=line)
        if consensus is not None and available <= scheduled and actual is None:
            prior_consensuses[release_id] = consensus
        if actual is not None:
            consensus = prior_consensuses.get(release_id, consensus)
        sign_value = _finite(payload.get("sign", 0), field_name="sign", line=line)
        if sign_value not in (-1, 0, 1):
            raise ResearchInputError(f"line {line}: sign must be -1, 0 or 1")
        confidence = _finite(
            payload.get("confidence", 0.0), field_name="confidence", line=line
        )
        if not 0.0 <= confidence <= 1.0:
            raise ResearchInputError(f"line {line}: confidence out of range")
        records.append(
            NewsRelease(
                release_id=release_id,
                event_code=event_code,
                topic=topic,
                scheduled_epoch=scheduled,
                published_epoch=published,
                available_epoch=available,
                revision=revision,
                consensus=consensus,
                actual=actual,
                surprise_z=surprise,
                sign=int(sign_value),
                confidence=confidence,
                unit=str(payload.get("unit") or "INDEX").strip().upper(),
            )
        )
    _header_contract(header_seen, expected_unit=None)
    records.sort(key=lambda item: (item.available_epoch, item.revision))
    provenance = {
        "file": Path(path).name,
        "records": len(records),
        "releases": len({record.release_id for record in records}),
        "revisions": sum(1 for record in records if record.revision > 1),
        "first_available_epoch": int(records[0].available_epoch) if records else None,
        "last_available_epoch": int(records[-1].available_epoch) if records else None,
    }
    return records, provenance


def _median_and_mad(values: Sequence[int]) -> tuple[float | None, float]:
    if not values:
        return None, 0.0
    center = float(median(values))
    deviation = float(median([abs(value - center) for value in values]))
    return center, deviation


def causal_clean_offers(
    records: Sequence[OfferRecord],
    *,
    external_quotes: Sequence[QuoteRecord] = (),
    gram_note_policy: str = "DISABLED",
    gram_note_capture: str | None = None,
) -> tuple[list[ScrubbedOfferTick], dict[str, Any]]:
    """Apply only a causal price decision and return ScrubbedOfferTicks.

    The reference for a raw price is the median of offers that were already
    knowable *before* this message; a later archive scrub decision is never
    backdated.  ``clean_price_toman`` rows are trusted as supplied, and a
    quarantined row is kept as flow with no price.
    """

    policy = str(gram_note_policy).strip().upper()
    if policy not in GRAM_NOTE_POLICIES:
        raise ResearchInputError(f"unknown gram_note_policy: {gram_note_policy}")
    capture = str(gram_note_capture or "").strip().upper()
    if policy == "PROVEN" and capture != "PROVEN":
        raise ResearchInputError(
            "gram_note_policy=PROVEN requires an explicit capture provenance"
        )
    ordered = sorted(records, key=lambda item: (item.available_epoch, item.occurred_epoch))
    history: dict[tuple[str, str, str], deque[tuple[float, float, int, float]]] = {}
    has_raw = any(not record.price_is_clean for record in ordered)
    quote_order = sorted(external_quotes, key=lambda quote: quote.available_epoch) if has_raw else ()
    quotes = iter(quote_order)
    next_quote = next(quotes, None)
    world = _ExternalCausalState()
    ticks: list[ScrubbedOfferTick] = []
    stats = {
        "input_rows": len(records),
        "clean_prices_supplied": 0,
        "causal_reference_decisions": 0,
        "corrected": 0,
        "quarantined": 0,
        "accepted": 0,
        "gram_note_used": 0,
        "gram_note_dropped": 0,
    }
    for record in ordered:
        while next_quote is not None and next_quote.available_epoch < record.available_epoch:
            world.ingest(next_quote.available_epoch, next_quote.series, next_quote.price)
            next_quote = next(quotes, None)
        parity = 0.0
        if quote_order:
            xau, _ = world.xau_effective(record.available_epoch)
            fx, _ = world.fx_effective(record.available_epoch)
            parity = parity_price_toman(xau, fx)
        partition = (record.trade_form, record.settlement, record.side)
        partition_history = history.get(partition)
        if partition_history is None:
            partition_history = deque(maxlen=MAX_REFERENCE_NEIGHBORS)
            history[partition] = partition_history
        price: int | None = record.price_toman
        status = record.scrub_status
        eligible = record.is_ml_spot_eligible
        if record.price_is_clean:
            stats["clean_prices_supplied"] += 1
            if status == QUARANTINED_OUTLIER:
                price = None
                eligible = False
        elif eligible and status == "CLEAN":
            references = [
                (value, parity_at_quote)
                for known, occurred, value, parity_at_quote in partition_history
                if known < record.available_epoch
                and 0 < record.occurred_epoch - occurred <= INGRESS_SHORT_LOOKBACK_SECONDS
            ]
            if len(references) >= 5:
                reference, mad = _median_and_mad([value for value, _ in references])
                ratios = [value / anchor for value, anchor in references if anchor > 0]
                repriced = parity * median(ratios) if parity > 0 and len(ratios) >= 5 else None
                if repriced is not None and reference is not None:
                    if abs(repriced - reference) >= MILLION_OFFSET_TOMAN / 2:
                        reference = repriced
                decision = classify_against_reference(
                    raw_price_toman=record.price_toman,
                    reference_price_toman=reference,
                    mad_toman=mad,
                )
                stats["causal_reference_decisions"] += 1
                price = decision.clean_price_toman
                status = decision.scrub_status
                eligible = price is not None
                if status == QUARANTINED_OUTLIER:
                    stats["quarantined"] += 1
                elif status.startswith("CORRECTED"):
                    stats["corrected"] += 1
        if record.gram_note is not None:
            if policy == "PROVEN":
                stats["gram_note_used"] += 1
            else:
                stats["gram_note_dropped"] += 1
        gram_note = record.gram_note if policy == "PROVEN" else None
        if price is not None and eligible:
            stats["accepted"] += 1
            if status == "CLEAN":
                partition_history.append((record.available_epoch, record.occurred_epoch, int(price), parity))
        ticks.append(
            ScrubbedOfferTick(
                occurred_epoch=record.occurred_epoch,
                available_epoch=record.available_epoch,
                trade_form=record.trade_form,
                settlement=record.settlement,
                side=record.side,
                clean_price_toman=price,
                quantity=record.quantity,
                scrub_status=status,
                is_ml_spot_eligible=bool(eligible),
                deferred_day_tag=record.deferred_day_tag,
                gram_weight_note=gram_note,
            )
        )
    stats["gram_note_policy"] = policy
    return ticks, stats


@dataclass(frozen=True, slots=True)
class MarketReplay:
    """Validated market facts plus the provenance a report must carry."""

    offers: tuple[ScrubbedOfferTick, ...]
    external_quotes: tuple[ExternalQuoteTick, ...]
    bar_seconds: int
    cutoff_epoch: int | None
    provenance: dict[str, Any]

    def bars(
        self, *, require_min_offers: int = 2, use_observed_bubble_reference: bool = False,
    ) -> tuple[CausalBarDataset, dict[str, Any]]:
        """Build causal 5-minute bars using only facts known by the cutoff."""

        cutoff = self.cutoff_epoch
        dropped_open_bars = 0
        if cutoff is None:
            offers = list(self.offers)
            quotes = list(self.external_quotes)
        else:
            closed = (cutoff // self.bar_seconds) * self.bar_seconds
            offers = [
                offer for offer in self.offers
                if offer.occurred_epoch < closed and offer.available_epoch <= closed
            ]
            quotes = [
                quote for quote in self.external_quotes if quote.available_epoch <= closed
            ]
            dropped_open_bars = int(sum(
                offer.is_ml_spot_eligible and offer.clean_price_toman is not None
                and offer.trade_form == TARGET_TRADE_FORM and offer.settlement == TARGET_SETTLEMENT
                and closed <= offer.occurred_epoch and offer.available_epoch <= cutoff
                for offer in self.offers
            ) >= require_min_offers)
        marks = None
        if use_observed_bubble_reference and offers:
            first = bar_end_epoch(min(offer.occurred_epoch for offer in offers), self.bar_seconds)
            last = bar_end_epoch(max(offer.occurred_epoch for offer in offers), self.bar_seconds)
            origins = range(first, last + self.bar_seconds, self.bar_seconds)
            marks = {}
            for epoch, latest in latest_quotes_at(origins, quotes, REFERENCE_SERIES):
                mark = BubbleReference.from_quotes(latest)
                marks[int(epoch)] = (mark.gold, mark.herat)
        dataset = build_causal_bar_dataset(
            offers,
            quotes,
            bar_seconds=self.bar_seconds,
            require_min_offers=require_min_offers,
            observed_bubble_marks=marks,
        )
        materialised = {
            "offers_used": len(offers),
            "external_quotes_used": len(quotes),
            "bars": len(dataset),
            "dropped_open_bars": int(dropped_open_bars),
            "closed_bar_cutoff_epoch": None if cutoff is None else closed,
            "require_min_offers": int(require_min_offers),
        }
        return dataset, materialised


def load_market_replay(
    offers_path: Path,
    quotes_path: Path,
    *,
    cutoff_epoch: float | None = None,
    gram_note_policy: str = "DISABLED",
) -> MarketReplay:
    """Load both market exports and apply only causal price cleaning."""

    offer_records, offer_provenance = load_offer_records(offers_path)
    quote_records, quote_provenance = load_quote_records(quotes_path)
    ticks, cleaning = causal_clean_offers(
        offer_records,
        external_quotes=quote_records,
        gram_note_policy=gram_note_policy,
        gram_note_capture=offer_provenance.get("gram_note_capture"),
    )
    quotes = [
        ExternalQuoteTick(
            occurred_epoch=record.occurred_epoch,
            available_epoch=record.available_epoch,
            series=record.series,
            price=record.price,
        )
        for record in quote_records
    ]
    provenance = {
        "contract_version": INPUT_CONTRACT_VERSION,
        "market_offers": offer_provenance,
        "external_quotes": quote_provenance,
        "causal_cleaning": cleaning,
        "gram_note_policy": cleaning["gram_note_policy"],
    }
    return MarketReplay(
        offers=tuple(ticks),
        external_quotes=tuple(quotes),
        bar_seconds=DEFAULT_BAR_SECONDS,
        cutoff_epoch=None if cutoff_epoch is None else int(cutoff_epoch),
        provenance=provenance,
    )
