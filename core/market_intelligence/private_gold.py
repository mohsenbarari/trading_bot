"""Pure normalization for the private melted-gold offer feed.

The transport/staging layer may temporarily retain a message and its private
identifier for deduplication and edit reconciliation.  This module accepts that
transient input but emits only opaque-key, privacy-minimized Market Store facts.
It never starts a Telegram client or persists the input text itself.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import functools
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from statistics import median
from typing import Any, Callable, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from . import private_gold_scrubber
from .market_contracts import MarketObservation, derive_event_key, normalize_utc
from .market_store import upsert_observation


PRIVATE_GOLD_PARSER_VERSION = "private-gold-rules-v4-physical-3level-calendar"
PRIVATE_GOLD_SOURCE_CODE = "PRIVATE_GOLD_CHANNEL"
PRIVATE_GOLD_MINUTE_SOURCE_CODE = "PRIVATE_GOLD_PAPER_MINUTE"
PRIVATE_GOLD_TRADE_WEIGHT = Decimal("3")
PRIVATE_GOLD_OFFER_WEIGHT = Decimal("1")
PRIVATE_GOLD_CONDITIONAL_REFERENCE_SECONDS = 10 * 60
PRIVATE_GOLD_CONDITIONAL_MIN_REFERENCE_COUNT = 2
PRIVATE_GOLD_CONDITIONAL_MIN_TOLERANCE_RELATIVE = 0.0045
PRIVATE_GOLD_CONDITIONAL_MAX_TOLERANCE_RELATIVE = 0.0125

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_PRICE = re.compile(r"(?<!\d)(\d{2,3}(?:[,.]\d{3})+|\d{7,9})(?!\d)")
_QUANTITY = re.compile(r"(?<!\d)(\d{1,4})\s*(?:تا\b|عدد\b|تا\s*عدد)")
_DESCRIPTION = re.compile(r"(?:توضیحات?|شرایط?)[^:：\n]{0,32}[:：]\s*(.+)", re.S)
_CONDITIONAL_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ONE_PAYMENT_SLIP", re.compile(r"یک\s*فقره|تک\s*فقره")),
    (
        "PAYMENT_DEADLINE",
        re.compile(
            r"(?:فیش|واریز|تسویه|چک).{0,32}(?:تا\s*(?:ساعت|[0-2]?\d\s*[:.]?\s*[0-5]\d)|مهلت)"
            r"|(?:تا\s*(?:ساعت|[0-2]?\d\s*[:.]?\s*[0-5]\d)|مهلت).{0,32}(?:فیش|واریز|تسویه|چک)"
        ),
    ),
    (
        "REQUIRED_PAYMENT",
        re.compile(
            r"(?:فقط|حتما|حتماً|باید|مشروط(?:\s+به)?|به\s*شرط|در\s*صورت).{0,32}(?:فیش|واریز|تسویه|چک)"
            r"|(?:فیش|واریز|تسویه|چک).{0,32}(?:فقط|حتما|حتماً|باید|الزامی)"
        ),
    ),
    ("EXCHANGE_CONDITION", re.compile(r"تعویض")),
    ("EXPLICIT_CONDITION", re.compile(r"شرط")),
)
_AMBIGUOUS_PAYMENT_NOTE = re.compile(r"فیش|واریز|تسویه|چک")
# A weekday / ``پس‌فردا`` note inside the description is a deferred settlement
# term, not a spot quote: it must never move a standard TODAY/TOMORROW book.
_DESCRIPTION_CONDITIONAL_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "DEFERRED_SETTLEMENT_NOTE",
        re.compile(
            r"پس\s*فردا|یک\s*شنبه|دو\s*شنبه|سه\s*شنبه|چهار\s*شنبه|پنج\s*شنبه"
            r"|شنبه|جمعه|هفته\s*(?:بعد|آینده)"
        ),
    ),
)
_TEHRAN_TZ = ZoneInfo("Asia/Tehran")
_PHYSICAL_SWAP_RE = re.compile(
    r"اختلافی|احتلافی"
    r"|(?:^|[\s\d:،,./\-])خط(?:$|[\s:،,./\-])"
    r"|(?:میدم|می\s*دم|بدم).{0,36}(?:میگیرم|می\s*گیرم|بگیرم)"
    r"|(?:میگیرم|می\s*گیرم|بگیرم).{0,36}(?:میدم|می\s*دم|بدم)"
    r"|(?:^|[\s:،,./\-])یر(?:$|[\s:،,./\-])"
)
_PHYSICAL_TODAY_NOTE_RE = re.compile(
    r"حاضر\w*|مال\s*روز|(?:^|[\s:،,./\-])(?:امروز|نقدی)(?:$|[\s:،,./\-])"
)
_PHYSICAL_PASFARDA_RE = re.compile(
    r"پس\s*فردا|پسفردا|(?:^|[\s:،,./\-گم])(?:پ\s*ف|پس)(?=$|[\s:،,./\-])"
)
_PHYSICAL_FUTURE_WEEK_RE = re.compile(r"هفته\s*(?:بعد|آینده)")
_PHYSICAL_WEEKDAY_PATTERNS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"یک\s*شنبه"), 6),
    (re.compile(r"دو\s*شنبه"), 0),
    (re.compile(r"سه\s*شنبه"), 1),
    (re.compile(r"چهار\s*شنبه"), 2),
    (re.compile(r"پنج\s*شنبه"), 3),
    (re.compile(r"جمعه"), 4),
    (re.compile(r"(?:شنبه|شمبه|شنیه)"), 5),
)
_PHYSICAL_TOMORROW_WEEKDAY = frozenset(
    {(5, 6), (6, 0), (0, 1), (1, 2), (2, 5), (3, 5), (4, 5)}
)
_PHYSICAL_DAY_AFTER_WEEKDAY = frozenset(
    {(5, 0), (6, 1), (0, 2), (1, 3), (1, 5), (2, 6), (3, 6), (4, 6)}
)
_PHYSICAL_CONDITION_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "CONFIRMED",
        "ONE_PAYMENT_SLIP",
        re.compile(r"یک\s*فقره|تک\s*فقره|تک\s*فیش|تکفیش"),
    ),
    (
        "CONFIRMED",
        "PAYMENT_DEADLINE",
        re.compile(
            r"(?:فیش|واریز|تسویه|چک).{0,32}(?:تا\s*(?:ساعت|[0-2]?\d\s*[:.]?\s*[0-5]\d)|مهلت)"
            r"|(?:تا\s*(?:ساعت|[0-2]?\d\s*[:.]?\s*[0-5]\d)|مهلت).{0,32}(?:فیش|واریز|تسویه|چک)"
            r"|(?:فیش|واریز|تسویه|چک|پول)\s*(?:زود|فوری|قبل|تا\s*\d)"
            r"|تا\s*\d+(?:\s*[:.]\s*\d+)?\s*(?:صبح|ظهر|عصر)?\s*(?:فیش|پول|تسویه)"
        ),
    ),
    (
        "CONFIRMED",
        "REQUIRED_PAYMENT",
        re.compile(
            r"(?:فقط|حتما|حتماً|باید|مشروط(?:\s+به)?|به\s*شرط|در\s*صورت).{0,32}(?:فیش|واریز|تسویه|چک)"
            r"|(?:فیش|واریز|تسویه|چک).{0,32}(?:فقط|حتما|حتماً|باید|الزامی)"
        ),
    ),
    ("CONFIRMED", "EXCHANGE_CONDITION", re.compile(r"تعویض")),
    ("CONFIRMED", "EXPLICIT_CONDITION", re.compile(r"شرط|مشروط|الزامی")),
    ("CONFIRMED", "KESHIK_CONDITION", re.compile(r"کشیک")),
    (
        "CONFIRMED",
        "SAME_BANK_CONDITION",
        re.compile(
            r"(?:^|[\s:،,./\-])(?:ملت|ملتی|ملی|صادرات|تجارت|رفاه|سپه|سامان"
            r"|پاسارگاد|پارسیان|آینده|بلو|مهر|کشاورزی|مسکن|سینا|شهر)(?:$|[\s:،,./\-]|به)"
        ),
    ),
    (
        "CONFIRMED",
        "PAYMENT_RAIL_CONDITION",
        re.compile(r"پایا|ساتنا|سانتا|(?:^|[\s:،,./\-])چک(?:$|[\s:،,./\-])"),
    ),
    (
        "CONFIRMED",
        "SINGLE_ACCOUNT_CONDITION",
        re.compile(r"تک\s*حساب|تکحساب|تک\s*ح(?=$|[\s:،,./\-])"),
    ),
    (
        "CONFIRMED",
        "CORPORATE_PAYMENT_CONDITION",
        re.compile(r"از\s*شرکت|واریز\s*شرکت|شرکتی|شرکت"),
    ),
    (
        "CONFIRMED",
        "IMMEDIATE_ACCOUNT_CONDITION",
        re.compile(r"(?:حساب|شماره|(?:^|[\s:،,./\-])ح)\s*(?:فوری|اماده|آماده|درشت)"),
    ),
    (
        "AMBIGUOUS",
        "NIGHT_ACCOUNT_CONDITION",
        re.compile(
            r"شب\s*حساب|شبحساب|شب\s*ح(?=$|[\s:،,./\-])|ش\s*ح(?=$|[\s:،,./\-])"
            r"|شب\s*تا\s*\d|تا\s*\d+\s*شب|قبل\s*\d+\s*شب|حساب\s*تا\s*\d|تا\s*\d+\s*حساب"
        ),
    ),
    ("AMBIGUOUS", "AMBIGUOUS_PAYMENT_NOTE", _AMBIGUOUS_PAYMENT_NOTE),
)
_PRICE_SANITY_ATTRIBUTE_KEYS: tuple[str, ...] = (
    "price_sanity_action",
    "quoted_headline_price_toman",
    "price_offset_toman",
    "resolution_reason",
)
_PRIVATE_GOLD_CAUSAL_WINDOW_SECONDS = private_gold_scrubber.INGRESS_SHORT_LOOKBACK_SECONDS
_PRIVATE_GOLD_EXTENDED_WINDOW_SECONDS = (
    private_gold_scrubber.INGRESS_EXTENDED_LOOKBACK_SECONDS
)
_PRIVATE_GOLD_SIBLING_WINDOW_SECONDS = private_gold_scrubber.INGRESS_SIBLING_LOOKBACK_SECONDS
_PRIVATE_GOLD_SIBLING_RECENT_SECONDS = private_gold_scrubber.INGRESS_SIBLING_RECENT_SECONDS
_PRIVATE_GOLD_SIBLING_MIN_JUMP_TOMAN = private_gold_scrubber.INGRESS_SIBLING_MIN_JUMP_TOMAN
_CONSECUTIVE_REFERENCE_LIMIT = 400
# A busy book fills a 400-row limit within minutes, so causal cross-market and
# sibling queries cover the full 7,200s span explicitly instead of truncating.
_PRIVATE_GOLD_CROSS_QUERY_LIMIT = max(_CONSECUTIVE_REFERENCE_LIMIT, 2500)
_PRIVATE_GOLD_CROSS_FAST_WINDOW_SECONDS = 1_800
_PRIVATE_GOLD_CROSS_FAST_QUERY_LIMIT = 600
_PRIVATE_GOLD_CROSS_PARITY_FAST_LIMIT = 900
_PRIVATE_GOLD_SIBLING_QUERY_LIMIT = 120
_PRIVATE_GOLD_SIBLING_FRESH_RECENT_SECONDS = 300
_PRIVATE_GOLD_SIBLING_OLDER_SECONDS = 1_800
_PRIVATE_GOLD_SIBLING_MAGNITUDE_SLACK_TOMAN = 250_000.0
# A smooth 5-6 minute move must be followed within minutes, not 15.
_PRIVATE_GOLD_FAST_CAUSAL_WINDOW_SECONDS = 180
_PRIVATE_GOLD_FAST_REFERENCE_LIMIT = 15

# Multi-anchor self-healing guard (V2).  Every constant here is causal: it only
# ever looks backwards from the quote being classified.
_PRIVATE_GOLD_SAME_SIDE_MIN_SAMPLES = 4
_PRIVATE_GOLD_POOLED_MIN_SAMPLES = 3
_PRIVATE_GOLD_RECENT_REFERENCE_LIMIT = 35
_PRIVATE_GOLD_EXTENDED_REFERENCE_LIMIT = 25
# Both sides of one submarket quote the same level.  When they structurally
# diverge (a reverse book bid/ask) each side stays its own reference: opposite
# sides are never cross-compared.
_PRIVATE_GOLD_SIDE_POOL_MAX_DIVERGENCE_TOMAN = 550_000
# Public melted-gold / parity feeds used as an independent Toman anchor.
_PRIVATE_GOLD_CROSS_WINDOW_SECONDS = 7_200
_PRIVATE_GOLD_CROSS_RECENT_SECONDS = 1_800
_PRIVATE_GOLD_CROSS_FAST_RECENT_SECONDS = 300
_PRIVATE_GOLD_CROSS_MIN_RECENT = 2
_PRIVATE_GOLD_CROSS_MIN_SPREAD_SAMPLES = 3
_PRIVATE_GOLD_CROSS_AGREEMENT_TOMAN = 550_000
_PRIVATE_GOLD_CROSS_QUOTE_AGREEMENT_TOMAN = 450_000
_PRIVATE_GOLD_PUBLIC_AGGREGATE_SOURCE_CODE = "MELTED_AGGREGATE"
_PRIVATE_GOLD_PUBLIC_AGGREGATE_INSTRUMENTS: tuple[str, ...] = (
    "MELTED_GOLD_AGGREGATE",
    "MELTED_GOLD_UNION",
)
_PRIVATE_GOLD_OUNCE_INSTRUMENTS: tuple[str, ...] = ("XAUUSD", "PAXG_USD_PROXY")
_PRIVATE_GOLD_FX_INSTRUMENTS: tuple[str, ...] = ("USD_HERAT", "USDT_IRT")
_MESGHAL_750_TROY_OUNCE_FACTOR = (4.6083 * 0.705) / 31.1034768
# A single-submarket copycat wave is only blocked when no independent market
# moved; the public feeds are checked against these windows.
_PRIVATE_GOLD_PUBLIC_RECENT_SECONDS = 300
_PRIVATE_GOLD_PUBLIC_OLDER_SECONDS = 3_600
# Offline raw-unanimity escape hatch: an isolated store without any external
# feed can still follow a sustained (>3 minute) market regime shift.
_PRIVATE_GOLD_RAW_CONSENSUS_SAMPLES = 8
_PRIVATE_GOLD_RAW_CONSENSUS_SECONDS = 900
_PRIVATE_GOLD_RAW_CONSENSUS_MIN_SPAN_SECONDS = 180
_PRIVATE_GOLD_RAW_CONSENSUS_MAX_MAD_TOMAN = 120_000
_PRIVATE_GOLD_RAW_CONSENSUS_MAX_QUOTE_GAP_TOMAN = 250_000
_PRIVATE_GOLD_RAW_CONSENSUS_MIN_SHIFT_TOMAN = 600_000
# An uncorrectable sub-million typo must be quarantined, not accepted as CLEAN.
_PRIVATE_GOLD_STATIC_QUARANTINE_CEILING_TOMAN = 720_000.0


# Model-calibrated ingress policy published by the explicit promotion CLI.  The
# processor host mounts it read-only; a missing or malformed file keeps the
# historical static thresholds, so behaviour is 100% backward compatible.
INGRESS_POLICY_ENV = "PRIVATE_GOLD_INGRESS_MODEL_PATH"
DEFAULT_INGRESS_POLICY_PATH = (
    "/var/lib/market-data/state/market-processor/private-gold-intelligence/"
    "ingress-submarket-policy.json"
)
PAPER_NORMAL_TOMORROW_KEY = "PAPER_NORMAL_TOMORROW"
_INGRESS_POLICY_CACHE: dict[str, tuple[int | None, dict[str, Any] | None]] = {}


@dataclass(frozen=True, slots=True)
class PrivateGoldOfferInput:
    """Transient, transport-bound offer data; do not store this object.

    ``source_event_id`` and ``text`` are used only to derive opaque keys and
    economic fields. ``edited_at_utc`` is only the time of an independently
    verified trade; a generic edit is not transaction evidence.
    """

    source_event_id: str | int
    published_at_utc: datetime | str
    text: str
    available_at_utc: datetime | str
    edited_at_utc: datetime | str | None = None
    trade_detected_at_utc: datetime | str | None = None
    trade_status: str | None = None
    traded_quantity: int | None = None
    declared_side: str | None = None
    declared_quantity: int | None = None


@dataclass(frozen=True, slots=True)
class ParsedPrivateGoldOffer:
    """No-raw-text result of parsing one private-gold source event."""

    price_toman: int
    quantity: int
    side: str
    settlement_term: str
    trade_form: str
    paper_variant: str | None
    is_conditional: bool
    conditional_reason: str | None
    condition_class: str
    has_description: bool
    trade_event_time_utc: str | None
    trade_quantity: int | None
    parse_confidence: float


def _normalized_text(value: str) -> str:
    return (
        str(value or "")
        .translate(_DIGITS)
        .replace("ي", "ی")
        .replace("ك", "ک")
        .replace("ة", "ه")
        .replace("ـ", "")
        .replace("\u200c", " ")
        .replace("\u200f", " ")
        .replace("\u200e", " ")
    )


def _strict_utc(value: datetime | str | None, *, field_name: str) -> str | None:
    if value is None:
        return None
    return normalize_utc(value, field_name=field_name)


def _positive_int(value: object) -> int | None:
    try:
        normalized = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return normalized if normalized > 0 else None


def _side(text: str, declared_side: str | None) -> str | None:
    explicit = str(declared_side or "").strip().upper()
    if explicit in {"BUY", "SELL"}:
        return explicit
    if re.search(r"فروش|(?<!\w)ف(?!\w)", text):
        return "SELL"
    if re.search(r"خرید|(?<!\w)خ(?!\w)", text):
        return "BUY"
    return None


def _price_toman(text: str) -> int | None:
    # The verified channel template places the quoted unit price in the offer
    # header.  Free-form descriptions can contain totals, account balances, or
    # payment amounts that are not prices.  Never let those later numbers
    # override the headline quote.
    description = _DESCRIPTION.search(text)
    price_region = text[: description.start()] if description is not None else text
    values: list[int] = []
    for candidate in _PRICE.findall(price_region):
        try:
            parsed = int(re.sub(r"\D", "", candidate))
        except ValueError:
            continue
        # This feed expresses a mesghal price in Toman.  Small quantities and
        # clock values must never become prices.
        if 1_000_000 <= parsed <= 1_000_000_000:
            values.append(parsed)
    return values[0] if values else None


def _quantity(text: str, declared_quantity: int | None) -> int | None:
    declared = _positive_int(declared_quantity)
    if declared is not None:
        return declared
    match = _QUANTITY.search(text)
    return _positive_int(match.group(1)) if match else None


def _market_dimensions(text: str) -> tuple[str, str, str | None] | None:
    """Return form/settlement/variant without guessing physical from silence."""

    has_havale = bool(re.search(r"با\s*حواله", text))
    physical_today = bool(re.search(r"نقد\s*حاضر", text))
    physical_tomorrow = bool(re.search(r"بی\s*حواله|بدون\s*حواله", text))
    today = bool(re.search(r"روز", text))
    tomorrow = bool(re.search(r"فردا", text))
    if has_havale:
        return (
            "PAPER_" + _paper_variant(text),
            "TODAY" if today else "TOMORROW",
            _paper_variant(text),
        )
    if physical_today:
        return "PHYSICAL", "TODAY", None
    if physical_tomorrow:
        return "PHYSICAL", "TOMORROW", None
    # The verified source convention marks a bare "روز" as paper/today.  It
    # is intentionally not extended to unmarked text.
    if today:
        return "PAPER_" + _paper_variant(text), "TODAY", _paper_variant(text)
    if tomorrow:
        return "PAPER_" + _paper_variant(text), "TOMORROW", _paper_variant(text)
    return None


def _paper_variant(text: str) -> str:
    if "معکوس" in text:
        return "REVERSE"
    if "شنا" in text:
        return "SWIM"
    return "NORMAL"


def _tehran_weekday(published_at_utc: datetime | str | None) -> int | None:
    if published_at_utc is None:
        return None
    if isinstance(published_at_utc, datetime):
        dt = (
            published_at_utc.replace(tzinfo=timezone.utc)
            if published_at_utc.tzinfo is None
            else published_at_utc.astimezone(timezone.utc)
        )
    else:
        try:
            normalized = normalize_utc(
                published_at_utc, field_name="private_gold_published_at_utc"
            )
            dt = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    return dt.astimezone(_TEHRAN_TZ).weekday()


def _extract_physical_weekday(text: str) -> int | None:
    for pattern, weekday in _PHYSICAL_WEEKDAY_PATTERNS:
        if pattern.search(text):
            return weekday
    return None


def classify_physical_melted_description(
    header_settlement: str,
    description: str,
    *,
    published_at_utc: datetime | str | None = None,
    headline: str = "",
) -> tuple[str, str, str | None] | None:
    """Resolve physical 3-level settlement + empirically calibrated conditions.

    Returns ``None`` when the description describes a swap / roll / difference
    ("خط", "اختلافی", "میدم ... میگیرم") rather than an outright spot/forward
    offer.  Otherwise returns ``(settlement_term, condition_class, reason)``.
    """

    desc = _normalized_text(description).strip()
    head = _normalized_text(headline).strip()
    if desc and _PHYSICAL_SWAP_RE.search(desc):
        return None

    tehran_wd = _tehran_weekday(published_at_utc)
    target_wd = _extract_physical_weekday(desc) if desc else None
    forced_condition: tuple[str, str] | None = None

    base = str(header_settlement or "TOMORROW").upper()
    if base == "TODAY":
        settlement = "TODAY"
        if desc and (
            _PHYSICAL_PASFARDA_RE.search(desc)
            or re.search(r"فردا", desc)
            or _PHYSICAL_FUTURE_WEEK_RE.search(desc)
            or (
                target_wd is not None
                and (tehran_wd is None or target_wd != tehran_wd)
            )
        ):
            forced_condition = ("CONFIRMED", "DEFERRED_SETTLEMENT_NOTE")
    else:
        settlement = "TOMORROW"
        if desc and _PHYSICAL_TODAY_NOTE_RE.search(desc):
            settlement = "TODAY"
        elif desc and _PHYSICAL_PASFARDA_RE.search(desc):
            settlement = "DAY_AFTER_TOMORROW"
        elif not desc and head and re.search(r"پس\s*فردا|پسفردا", head):
            settlement = "DAY_AFTER_TOMORROW"
        elif desc and _PHYSICAL_FUTURE_WEEK_RE.search(desc):
            forced_condition = ("CONFIRMED", "DEFERRED_SETTLEMENT_NOTE")
        elif target_wd is not None:
            if tehran_wd is None or target_wd == 4:
                forced_condition = ("CONFIRMED", "DEFERRED_SETTLEMENT_NOTE")
            elif tehran_wd == 2 and target_wd == 3:
                # Owner rule: Wednesday "پنجشنبه" settlement is conditional,
                # separate from clean Wednesday -> Saturday TOMORROW.
                forced_condition = ("CONFIRMED", "HALF_HOLIDAY_THURSDAY_SETTLEMENT")
            elif target_wd == tehran_wd:
                settlement = "TODAY"
            elif (tehran_wd, target_wd) in _PHYSICAL_TOMORROW_WEEKDAY:
                settlement = "TOMORROW"
            elif (tehran_wd, target_wd) in _PHYSICAL_DAY_AFTER_WEEKDAY:
                settlement = "DAY_AFTER_TOMORROW"
            else:
                forced_condition = ("CONFIRMED", "DEFERRED_SETTLEMENT_NOTE")

    has_description = bool(desc)
    full_text = f"{head}\n{desc}".strip() if head else desc
    # Evaluate strict payment/deadline/swap/explicit rules in canonical order;
    # keep headline-level explicit markers gated as well.
    for cond_class, reason, marker in _PHYSICAL_CONDITION_RULES[:5]:
        if marker.search(full_text):
            return settlement, cond_class, reason
    if forced_condition is not None:
        return settlement, forced_condition[0], forced_condition[1]
    if desc:
        for cond_class, reason, marker in _PHYSICAL_CONDITION_RULES[5:]:
            if marker.search(desc):
                return settlement, cond_class, reason
    return settlement, ("NON_CONDITIONAL_NOTE" if has_description else "NONE"), None


def _condition_classification(text: str) -> tuple[str, str | None, bool]:
    """Classify economic conditions without retaining free-form text.

    A description field is common in physical offers and is not itself a
    condition. Clear payment/deadline/explicit-condition phrases are gated;
    a bare payment note is conservatively gated as ambiguous. Ordinary notes
    remain normal market observations.
    """

    description = _DESCRIPTION.search(text)
    has_description = bool(description and description.group(1).strip())
    for reason, marker in _CONDITIONAL_MARKERS:
        if marker.search(text):
            return "CONFIRMED", reason, has_description
    if has_description and description is not None:
        # Deferred weekday / پس‌فردا settlement notes are only meaningful inside
        # the description tail; the headline day word stays authoritative.
        for reason, marker in _DESCRIPTION_CONDITIONAL_MARKERS:
            if marker.search(description.group(1)):
                return "CONFIRMED", reason, True
    if has_description and _AMBIGUOUS_PAYMENT_NOTE.search(description.group(1)):
        return "AMBIGUOUS", "AMBIGUOUS_PAYMENT_NOTE", True
    return ("NON_CONDITIONAL_NOTE" if has_description else "NONE"), None, has_description


def _row_datetime(row: Mapping[str, object], key: str) -> datetime | None:
    try:
        value = row[key]
    except (IndexError, KeyError):
        return None
    if value is None:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _row_price(row: Mapping[str, object]) -> float | None:
    try:
        value = row["price_num"]
    except (IndexError, KeyError):
        return None
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return price if math.isfinite(price) and price > 0 else None


def filter_comparable_private_gold_physical_rows(
    rows: Sequence[sqlite3.Row],
) -> list[sqlite3.Row]:
    """Keep normal physical facts and only market-comparable gated facts.

    The caller must already limit rows to one physical book and one point in
    time. A condition is comparable only against at least two *earlier*,
    non-conditional facts known no later than that condition. This prevents
    both special settlement terms and future observations from moving a live
    price. The adaptive tolerance is bounded so a volatile minute is not a
    blanket permission for arbitrary conditional prices.
    """

    parsed_rows: list[tuple[datetime, int, datetime, float, bool, sqlite3.Row]] = []
    for row in rows:
        price = _row_price(row)
        event_time = _row_datetime(row, "event_time_utc")
        available_at = _row_datetime(row, "available_at_utc")
        if price is None or event_time is None or available_at is None:
            continue
        parsed_rows.append(
            (event_time, int(row["id"]), available_at, price, bool(row["is_conditional"]), row)
        )
    parsed_rows.sort(key=lambda item: (item[0], item[1]))
    accepted: list[tuple[datetime, int, sqlite3.Row]] = []
    normal_reference: list[tuple[datetime, datetime, float]] = []
    for event_time, row_id, available_at, price, is_conditional, row in parsed_rows:
        if not is_conditional:
            accepted.append((event_time, row_id, row))
            normal_reference.append((event_time, available_at, price))
            continue
        reference_prices: list[float] = []
        for ref_event_time, ref_available_at, ref_price in reversed(normal_reference):
            if (event_time - ref_event_time).total_seconds() > PRIVATE_GOLD_CONDITIONAL_REFERENCE_SECONDS:
                break
            if ref_event_time <= event_time and ref_available_at <= available_at:
                reference_prices.append(ref_price)
        if len(reference_prices) < PRIVATE_GOLD_CONDITIONAL_MIN_REFERENCE_COUNT:
            continue
        center = float(median(reference_prices))
        if center <= 0:
            continue
        mad = float(median([abs(candidate - center) for candidate in reference_prices]))
        tolerance = min(
            PRIVATE_GOLD_CONDITIONAL_MAX_TOLERANCE_RELATIVE,
            max(
                PRIVATE_GOLD_CONDITIONAL_MIN_TOLERANCE_RELATIVE,
                4.0 * mad / center,
            ),
        )
        if abs(price - center) / center <= tolerance:
            accepted.append((event_time, row_id, row))
    accepted.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in accepted]


def _trade_time_and_quantity(
    source: PrivateGoldOfferInput,
    *,
    quantity: int,
) -> tuple[str | None, int | None]:
    status = str(source.trade_status or "").strip().upper()
    # An explicit verifier result of no trade is authoritative.
    if status in {"NONE", "NO_TRADE"}:
        return None, None
    if status not in {"FULL", "PARTIAL", "COMPLETED", "TRADED"}:
        return None, None
    # The edit time wins only after an explicit verifier status; generic edits
    # include closure and correction events.
    trade_time = _strict_utc(source.edited_at_utc, field_name="private_gold_edited_at_utc")
    if trade_time is None:
        trade_time = _strict_utc(
            source.trade_detected_at_utc,
            field_name="private_gold_trade_detected_at_utc",
        )
    if trade_time is None:
        return None, None
    traded_quantity = _positive_int(source.traded_quantity)
    if traded_quantity is not None:
        return trade_time, min(traded_quantity, quantity)
    if status == "PARTIAL":
        # A partial confirmation without a quantity is preserved as offer
        # evidence only; inventing a full trade would overweight the price.
        return None, None
    if status in {"FULL", "COMPLETED", "TRADED"}:
        return trade_time, quantity
    return None, None


def parse_private_gold_offer(source: PrivateGoldOfferInput) -> ParsedPrivateGoldOffer | None:
    """Return a fully specified market event or abstain without a guess."""

    text = _normalized_text(source.text)
    dimensions = _market_dimensions(text)
    price_toman = _price_toman(text)
    quantity = _quantity(text, source.declared_quantity)
    side = _side(text, source.declared_side)
    if dimensions is None or price_toman is None or quantity is None or side is None:
        return None
    trade_form, settlement_term, paper_variant = dimensions
    description = _DESCRIPTION.search(text)
    desc_text = description.group(1).strip() if description is not None else ""
    if trade_form == "PHYSICAL":
        headline = text[: description.start()] if description is not None else text
        physical = classify_physical_melted_description(
            settlement_term,
            desc_text,
            published_at_utc=source.published_at_utc,
            headline=headline,
        )
        if physical is None:
            return None
        settlement_term, condition_class, conditional_reason = physical
        has_description = bool(desc_text)
    else:
        condition_class, conditional_reason, has_description = _condition_classification(text)
    trade_time, trade_quantity = _trade_time_and_quantity(source, quantity=quantity)
    return ParsedPrivateGoldOffer(
        price_toman=price_toman,
        quantity=quantity,
        side=side,
        settlement_term=settlement_term,
        trade_form=trade_form,
        paper_variant=paper_variant,
        is_conditional=condition_class in {"CONFIRMED", "AMBIGUOUS"},
        conditional_reason=conditional_reason,
        condition_class=condition_class,
        has_description=has_description,
        trade_event_time_utc=trade_time,
        trade_quantity=trade_quantity,
        parse_confidence=(
            0.94
            if condition_class == "CONFIRMED"
            else 0.96 if condition_class == "AMBIGUOUS" else 0.98
        ),
    )


def _label(parsed: ParsedPrivateGoldOffer) -> str:
    if parsed.trade_form == "PHYSICAL":
        return "PRIVATE_GOLD_PHYSICAL"
    return "PRIVATE_GOLD_PAPER_" + str(parsed.paper_variant)


def _event_key(source_event_id: str | int, role: str) -> bytes:
    return derive_event_key("private-gold-event-v1", source_event_id, role)


def private_gold_observations(source: PrivateGoldOfferInput) -> list[MarketObservation]:
    """Create raw economic offer/trade facts, never a raw text record."""

    parsed = parse_private_gold_offer(source)
    if parsed is None:
        return []
    published_at = _strict_utc(source.published_at_utc, field_name="private_gold_published_at_utc")
    available_at = _strict_utc(source.available_at_utc, field_name="private_gold_available_at_utc")
    assert published_at is not None and available_at is not None
    price_store = Decimal(parsed.price_toman)
    root_offer_event_key = _event_key(source.source_event_id, "OFFER")
    attributes: dict[str, object] = {
        "paper_variant": parsed.paper_variant or "NOT_APPLICABLE",
        "conditional_reason": parsed.conditional_reason or "NONE",
        "condition_class": parsed.condition_class,
        "has_description": parsed.has_description,
        "requires_market_comparability": parsed.is_conditional,
        "root_offer_event_key": root_offer_event_key.hex(),
    }
    observations = [
        MarketObservation(
            event_key=root_offer_event_key,
            source_code=PRIVATE_GOLD_SOURCE_CODE,
            source_family="TELEGRAM_PRIVATE",
            event_time_utc=published_at,
            available_at_utc=available_at,
            instrument="MELTED_GOLD_PRIVATE",
            market_label=_label(parsed),
            settlement_term=parsed.settlement_term,
            trade_form=parsed.trade_form,
            event_type="OFFER",
            side=parsed.side,
            price=price_store,
            price_unit="TOMAN_PER_MESGHAL_750",
            currency="TOMAN",
            quantity=parsed.quantity,
            quantity_unit="LOT_COUNT",
            parse_confidence=parsed.parse_confidence,
            parser_version=PRIVATE_GOLD_PARSER_VERSION,
            quality_state="ELIGIBLE",
            quality_policy_version="private-gold-v1",
            is_conditional=parsed.is_conditional,
            attributes=attributes,
        )
    ]
    if parsed.trade_event_time_utc is not None and parsed.trade_quantity is not None:
        trade_available = max(
            _strict_utc(parsed.trade_event_time_utc, field_name="private_gold_trade_time") or published_at,
            available_at,
        )
        observations.append(
            MarketObservation(
                event_key=_event_key(source.source_event_id, "TRADE"),
                source_code=PRIVATE_GOLD_SOURCE_CODE,
                source_family="TELEGRAM_PRIVATE",
                event_time_utc=parsed.trade_event_time_utc,
                available_at_utc=trade_available,
                instrument="MELTED_GOLD_PRIVATE",
                market_label=_label(parsed),
                settlement_term=parsed.settlement_term,
                trade_form=parsed.trade_form,
                event_type="TRADE",
                side=parsed.side,
                price=price_store,
                price_unit="TOMAN_PER_MESGHAL_750",
                currency="TOMAN",
                quantity=parsed.trade_quantity,
                quantity_unit="LOT_COUNT",
                parse_confidence=0.99 if source.edited_at_utc else 0.96,
                parser_version=PRIVATE_GOLD_PARSER_VERSION,
                quality_state="ELIGIBLE",
                quality_policy_version="private-gold-v1",
                is_conditional=parsed.is_conditional,
                attributes=attributes,
            )
        )
    return observations


def ingest_private_gold_offer(
    connection: sqlite3.Connection,
    source: PrivateGoldOfferInput,
    *,
    ingress_policy: Mapping[str, Any] | None = None,
) -> list[int]:
    """Upsert one sanity-checked offer and optional confirmed trade.

    ``ingress_policy`` is the model-calibrated submarket policy; when omitted the
    live guard loads it from ``PRIVATE_GOLD_INGRESS_MODEL_PATH`` (or its
    production default) and silently keeps the static thresholds when absent.
    """

    observations = apply_causal_private_gold_sanity(
        connection,
        private_gold_observations(source),
        source_text=source.text,
        ingress_policy=ingress_policy,
    )
    return [upsert_observation(connection, item) for item in observations]


def _minute_end(value: datetime) -> datetime:
    return value.replace(second=59, microsecond=0)


def _finite_price(value: object) -> float | None:
    try:
        price = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return price if math.isfinite(price) and price > 0 else None


def _shift_utc(value: str, seconds: int) -> str:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return normalize_utc(
        parsed + timedelta(seconds=seconds),
        field_name="private_gold_sanity_window",
    )


def _finite_toman(value: object) -> float | None:
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def resolve_ingress_policy_path(
    explicit_path: str | Path | None = None,
) -> Path:
    """Resolve the ingress policy path from argument, environment, or default."""

    if explicit_path:
        return Path(str(explicit_path)).expanduser()
    configured = os.environ.get(INGRESS_POLICY_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(DEFAULT_INGRESS_POLICY_PATH)


def _load_ingress_submarket_policy(
    explicit_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Load the model-calibrated ingress policy, cached by path and mtime.

    A missing, unreadable, or malformed file returns ``None`` so every caller
    keeps the historical static thresholds.
    """

    path = resolve_ingress_policy_path(explicit_path)
    key = str(path)
    try:
        mtime_ns: int | None = path.stat().st_mtime_ns
    except OSError:
        _INGRESS_POLICY_CACHE[key] = (None, None)
        return None
    cached = _INGRESS_POLICY_CACHE.get(key)
    if cached is not None and cached[0] == mtime_ns:
        return cached[1]
    payload: dict[str, Any] | None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = None
    else:
        submarkets = parsed.get("submarkets") if isinstance(parsed, Mapping) else None
        payload = dict(parsed) if isinstance(submarkets, Mapping) else None
    _INGRESS_POLICY_CACHE[key] = (mtime_ns, payload)
    return payload


def _ingress_submarket_key(item: MarketObservation) -> str | None:
    """Map one private offer's dimensions to its modeled submarket key."""

    trade_form = str(item.trade_form or "").strip().upper()
    settlement = str(item.settlement_term or "").strip().upper()
    side = str(item.side or "").strip().upper()
    if trade_form == "PAPER_NORMAL":
        return (
            PAPER_NORMAL_TOMORROW_KEY
            if settlement == "TOMORROW"
            else f"PAPER_NORMAL_{settlement}"
        )
    if trade_form == "PHYSICAL":
        return f"PHYSICAL_{settlement}"
    if trade_form == "PAPER_SWIM" and settlement == "TOMORROW":
        return "PAPER_SWIM_TOMORROW"
    if trade_form == "PAPER_REVERSE" and settlement == "TOMORROW":
        if side == "BUY":
            return "PAPER_REVERSE_TOMORROW_BUY"
        if side == "SELL":
            return "PAPER_REVERSE_TOMORROW_SELL"
    return None


def _ingress_policy_entry(
    ingress_policy: Mapping[str, Any] | None,
    submarket_key: str | None,
) -> Mapping[str, Any] | None:
    if not isinstance(ingress_policy, Mapping) or not submarket_key:
        return None
    submarkets = ingress_policy.get("submarkets")
    if not isinstance(submarkets, Mapping):
        return None
    entry = submarkets.get(submarket_key)
    return entry if isinstance(entry, Mapping) else None


def _row_attributes(attributes_json: object) -> dict[str, Any]:
    """Parse one row's ``attributes_json`` (JSON string or mapping)."""

    if isinstance(attributes_json, dict):
        return dict(attributes_json)
    if isinstance(attributes_json, Mapping):
        return dict(attributes_json)
    try:
        parsed = json.loads(str(attributes_json or "{}"))
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def _is_untouched_clean_observation(attributes_json: object) -> bool:
    """True only for a row the ingress guard never rewrote.

    A rewritten row (``CORRECTED_MILLION_OFFSET`` / ``CORRECTED_DESCRIPTION_PRICE``
    / ``CORRECTED_SCALE_ZERO``) records a past typo: it must never feed back as a
    clean reference price.  Doing so is what locked the 2026-12-04 incident at
    ``115.3M`` for fifteen minutes and then rejected the genuine ``114.05M``.
    """

    if attributes_json is None:
        return True
    if isinstance(attributes_json, str) and "price_sanity_action" not in attributes_json:
        return True
    if isinstance(attributes_json, dict):
        return not attributes_json.get("price_sanity_action")
    return not _row_attributes(attributes_json).get("price_sanity_action")


def _raw_headline_price_from_row(
    price_num: object, attributes_json: object
) -> float | None:
    """The price the channel actually published, before any rewrite."""

    headline = _finite_price(
        _row_attributes(attributes_json).get("quoted_headline_price_toman")
    )
    if headline is not None:
        return headline
    return _finite_price(price_num)


def _untouched_offer_rows(
    connection: sqlite3.Connection,
    *,
    trade_form: str,
    settlement_term: str,
    event_time_utc: str,
    available_at_utc: str,
    lookback_seconds: int,
    limit: int = _CONSECUTIVE_REFERENCE_LIMIT,
    before_utc: str | None = None,
) -> list[Any]:
    """Strictly causal, never-rewritten private offers of one submarket."""

    upper_clause = "event_time_utc <= ?" if before_utc is None else "event_time_utc < ?"
    upper_value = event_time_utc if before_utc is None else before_utc
    rows = connection.execute(
        f"""
        SELECT price_num, attributes_json, event_time_utc, side, trade_form,
               settlement_term
        FROM market_observations
        WHERE source_code = ?
          AND instrument = 'MELTED_GOLD_PRIVATE'
          AND event_type = 'OFFER'
          AND quality_state = 'ELIGIBLE'
          AND is_conditional = 0
          AND trade_form = ?
          AND settlement_term = ?
          AND {upper_clause}
          AND event_time_utc >= ?
          AND available_at_utc <= ?
        ORDER BY event_time_utc DESC
        LIMIT ?
        """,
        (
            PRIVATE_GOLD_SOURCE_CODE,
            trade_form,
            settlement_term,
            upper_value,
            _shift_utc(event_time_utc, -lookback_seconds),
            available_at_utc,
            limit,
        ),
    ).fetchall()
    return [
        row
        for row in rows
        if _is_untouched_clean_observation(row["attributes_json"])
    ]


def _causal_anchor_prices(
    connection: sqlite3.Connection,
    *,
    event_time_utc: str,
    available_at_utc: str,
) -> list[float]:
    """Causal untouched ``PAPER_NORMAL TOMORROW`` quotes for a cold book.

    The short window stays authoritative whenever it is populated.  A 28-minute
    live lull otherwise left a cold book with no anchor at all, so the four-hour
    window is the fallback instead of returning nothing.
    """

    rows = _untouched_offer_rows(
        connection,
        trade_form="PAPER_NORMAL",
        settlement_term="TOMORROW",
        event_time_utc=event_time_utc,
        available_at_utc=available_at_utc,
        lookback_seconds=_PRIVATE_GOLD_EXTENDED_WINDOW_SECONDS,
    )
    recent_floor = _shift_utc(event_time_utc, -_PRIVATE_GOLD_CAUSAL_WINDOW_SECONDS)
    recent: list[float] = []
    for row in rows:
        price = _finite_price(row["price_num"])
        if price is None:
            continue
        if str(row["event_time_utc"]) >= recent_floor:
            recent.append(price)
    if len(recent) >= 3:
        return recent[:_PRIVATE_GOLD_RECENT_REFERENCE_LIMIT]
    extended: list[float] = []
    for row in rows:
        price = _finite_price(row["price_num"])
        if price is None:
            continue
        extended.append(price)
        if len(extended) >= _PRIVATE_GOLD_EXTENDED_REFERENCE_LIMIT:
            break
    if len(extended) >= 2:
        return extended
    return recent


def _pooled_sides_compatible(
    own_side: str,
    side_prices: Mapping[str, list[float]],
    *,
    trade_form: str = "",
) -> bool:
    """Both sides of one submarket are poolable only while they agree.

    A reverse book quotes a structural bid/ask a few hundred thousand Toman
    apart; pooling those sides would turn a genuine quote into a "typo", so an
    opposite-side sample is only ever used as supporting evidence.
    """

    own = side_prices.get(own_side) or []
    if not own:
        return str(trade_form) != "PAPER_REVERSE"
    other: list[float] = []
    for side, prices in side_prices.items():
        if side != own_side:
            other.extend(prices)
    if not other:
        return True
    return (
        abs(float(median(own)) - float(median(other)))
        <= _PRIVATE_GOLD_SIDE_POOL_MAX_DIVERGENCE_TOMAN
    )


def _causal_same_book_prices(
    connection: sqlite3.Connection,
    item: MarketObservation,
    *,
    event_time_utc: str,
    available_at_utc: str,
) -> list[float]:
    """Strictly causal same-submarket quotes: nothing from the future, ever.

    The 2026-12-04 cold reopen had two noisy ``BUY`` quotes in an otherwise
    empty 900s window.  The reference therefore prefers a dense same-side
    window, then the pooled two sides of the same submarket, and finally the
    most recent pooled quotes of the four-hour window.
    """

    rows = _untouched_offer_rows(
        connection,
        trade_form=str(item.trade_form),
        settlement_term=str(item.settlement_term),
        event_time_utc=event_time_utc,
        available_at_utc=available_at_utc,
        lookback_seconds=_PRIVATE_GOLD_EXTENDED_WINDOW_SECONDS,
    )
    own_side = str(item.side)
    fast_floor = _shift_utc(
        event_time_utc, -_PRIVATE_GOLD_FAST_CAUSAL_WINDOW_SECONDS
    )
    fast_same_side: list[float] = []
    fast_pooled: list[float] = []
    fast_by_side: dict[str, list[float]] = {}
    recent_floor = _shift_utc(event_time_utc, -_PRIVATE_GOLD_CAUSAL_WINDOW_SECONDS)
    recent_same_side: list[float] = []
    recent_pooled: list[float] = []
    recent_by_side: dict[str, list[float]] = {}
    extended_pooled: list[float] = []
    extended_by_side: dict[str, list[float]] = {}
    for row in rows:
        price = _finite_price(row["price_num"])
        if price is None:
            continue
        side = str(row["side"])
        moment = str(row["event_time_utc"])
        extended_pooled.append(price)
        extended_by_side.setdefault(side, []).append(price)
        if moment < recent_floor:
            continue
        recent_pooled.append(price)
        recent_by_side.setdefault(side, []).append(price)
        if side == own_side:
            recent_same_side.append(price)
        if moment >= fast_floor:
            fast_pooled.append(price)
            fast_by_side.setdefault(side, []).append(price)
            if side == own_side:
                fast_same_side.append(price)
    # A smooth 5-6 minute move leaves a 900s median 600k-1M behind; follow the
    # freshest causal window first whenever it actually carries the book.
    own_form = str(item.trade_form)
    if len(fast_same_side) >= _PRIVATE_GOLD_SAME_SIDE_MIN_SAMPLES:
        return fast_same_side[:_PRIVATE_GOLD_FAST_REFERENCE_LIMIT]
    if (
        len(fast_pooled) >= _PRIVATE_GOLD_POOLED_MIN_SAMPLES
        and _pooled_sides_compatible(own_side, fast_by_side, trade_form=own_form)
    ):
        return fast_pooled[:_PRIVATE_GOLD_FAST_REFERENCE_LIMIT]
    if len(recent_same_side) >= _PRIVATE_GOLD_SAME_SIDE_MIN_SAMPLES:
        return recent_same_side[:_PRIVATE_GOLD_RECENT_REFERENCE_LIMIT]
    if (
        len(recent_pooled) >= _PRIVATE_GOLD_POOLED_MIN_SAMPLES
        and _pooled_sides_compatible(own_side, recent_by_side, trade_form=own_form)
    ):
        return recent_pooled[:_PRIVATE_GOLD_RECENT_REFERENCE_LIMIT]
    if _pooled_sides_compatible(own_side, extended_by_side, trade_form=own_form):
        extended = extended_pooled[:_PRIVATE_GOLD_EXTENDED_REFERENCE_LIMIT]
        if len(extended) >= 2:
            return extended
    return []


def _minute_medians(pairs: Sequence[tuple[str, float]]) -> dict[str, float]:
    """Group ``(event_time, price)`` pairs into one median per minute."""

    grouped: dict[str, list[float]] = {}
    for event_time, price in pairs:
        minute = str(event_time)[:16]
        grouped.setdefault(minute, []).append(float(price))
    return {minute: float(median(values)) for minute, values in grouped.items()}


@functools.lru_cache(maxsize=4096)
def _minute_epoch(minute: str) -> int | None:
    """Parse a ``YYYY-MM-DDTHH:MM`` minute into its UTC epoch-minute index."""

    s = str(minute)
    try:
        dt = datetime(
            int(s[0:4]),
            int(s[5:7]),
            int(s[8:10]),
            int(s[11:13]),
            int(s[14:16]),
            tzinfo=timezone.utc,
        )
    except (ValueError, IndexError, TypeError):
        return None
    return int(dt.timestamp()) // 60


def _minute_datetime(minute: str) -> datetime | None:
    try:
        return datetime.strptime(str(minute)[:16], "%Y-%m-%dT%H:%M").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return None


def _paired_spread(
    own_by_min: Mapping[str, float],
    src_by_min: Mapping[str, float],
    *,
    max_gap_minutes: int = 2,
    ratio: bool = False,
) -> float | None:
    """Timestamp-paired spread between two per-minute price series.

    Subtracting two whole-window medians during an intraday trend subtracts
    prices from completely different hours.  Pairing each own minute with the
    nearest source minute removes that time-travel entirely.
    """

    if not own_by_min or not src_by_min:
        return None
    src_by_epoch: dict[int, float] = {}
    for minute, value in src_by_min.items():
        epoch = _minute_epoch(minute)
        if epoch is not None:
            src_by_epoch[epoch] = float(value)
    if not src_by_epoch:
        return None
    offsets: list[int] = [0]
    for gap in range(1, max(0, max_gap_minutes) + 1):
        offsets.append(-gap)
        offsets.append(gap)
    spreads: list[float] = []
    matched_source_epochs: set[int] = set()
    for minute, own_value in own_by_min.items():
        epoch = _minute_epoch(minute)
        if epoch is None:
            continue
        nearest: float | None = None
        matched_epoch: int | None = None
        for offset in offsets:
            candidate_epoch = epoch + offset
            candidate = src_by_epoch.get(candidate_epoch)
            if candidate is not None:
                nearest = candidate
                matched_epoch = candidate_epoch
                break
        if nearest is None or matched_epoch is None:
            continue
        if ratio:
            if nearest <= 0.0:
                continue
            spreads.append(float(own_value) / nearest)
        else:
            spreads.append(float(own_value) - nearest)
        matched_source_epochs.add(matched_epoch)
    if (
        len(spreads) < _PRIVATE_GOLD_CROSS_MIN_SPREAD_SAMPLES
        or len(matched_source_epochs) < 2
    ):
        return None
    return float(median(spreads))


def _recent_level(
    samples: Sequence[tuple[str, float]],
    event_time_utc: str,
    *,
    minute_precision: bool = False,
) -> float | None:
    """Median of the freshest causal window, falling back to the slow one."""

    def _at_or_after(moment: str, floor: str) -> bool:
        if minute_precision:
            return str(moment)[:16] >= str(floor)[:16]
        return str(moment) >= str(floor)

    fast_floor = _shift_utc(
        event_time_utc, -_PRIVATE_GOLD_CROSS_FAST_RECENT_SECONDS
    )
    fast = [price for moment, price in samples if _at_or_after(moment, fast_floor)]
    if len(fast) >= _PRIVATE_GOLD_CROSS_MIN_RECENT:
        return float(median(fast))
    slow_floor = _shift_utc(event_time_utc, -_PRIVATE_GOLD_CROSS_RECENT_SECONDS)
    slow = [price for moment, price in samples if _at_or_after(moment, slow_floor)]
    if len(slow) >= _PRIVATE_GOLD_CROSS_MIN_RECENT:
        return float(median(slow))
    return None


def _series_time_overlap(
    first: Sequence[tuple[str, float]],
    second: Sequence[tuple[str, float]],
    *,
    max_gap_seconds: int = 600,
) -> bool:
    """True when two timestamped series actually cover the same time span."""

    max_gap_minutes = max(0, max_gap_seconds // 60)
    first_epochs = [e for m, _ in first if (e := _minute_epoch(m)) is not None]
    second_epochs = [e for m, _ in second if (e := _minute_epoch(m)) is not None]
    if not first_epochs or not second_epochs:
        return False
    first_start = min(first_epochs)
    first_end = max(first_epochs)
    second_start = min(second_epochs)
    second_end = max(second_epochs)
    return (
        abs(first_start - second_start) <= max_gap_minutes
        and abs(first_end - second_end) <= max_gap_minutes
    )


def _is_scale_zero_close(quoted: float, reference: float) -> bool:
    """True when a decade-scaling slip of the quote lands on the reference."""

    tolerance = float(private_gold_scrubber.INGRESS_MILLION_TOLERANCE_FLOOR_TOMAN)
    for scaled in (quoted // 10, quoted * 10):
        if (
            private_gold_scrubber.EXTREME_PRICE_FLOOR_TOMAN
            <= scaled
            <= private_gold_scrubber.EXTREME_PRICE_CEILING_TOMAN
            and abs(scaled - reference) <= tolerance
        ):
            return True
    return False


def _direction_confirms(direction: int, jump: float, threshold: float) -> bool:
    if direction > 0 and jump >= threshold:
        return True
    if direction < 0 and jump <= -threshold:
        return True
    return False


def _sibling_jump_confirms(
    *,
    deviation: float | None,
    sib_jump: float,
    expected_own_level: float,
    quoted: float | None,
    cross_reference: float | None,
) -> bool:
    """A real market move must match the quote's magnitude and freshness.

    The old exemption let a stale move that the reference had already priced in
    excuse a brand-new +1M copycat wave.  The confirming sibling therefore has
    to (a) be large enough for this deviation and (b) sit near the quoted level
    whenever the independent cross-market reference disagrees with the quote.
    """

    if deviation is not None and abs(deviation) > max(
        1.35 * abs(sib_jump),
        abs(sib_jump) + _PRIVATE_GOLD_SIBLING_MAGNITUDE_SLACK_TOMAN,
    ):
        return False
    if (
        quoted is not None
        and cross_reference is not None
        and abs(quoted - cross_reference) >= _PRIVATE_GOLD_CROSS_AGREEMENT_TOMAN
        and abs(expected_own_level - quoted) > _PRIVATE_GOLD_CROSS_AGREEMENT_TOMAN
    ):
        return False
    return True


def _public_anchor_levels(
    connection: sqlite3.Connection,
    *,
    instruments: Sequence[str],
    event_time_utc: str,
    available_at_utc: str,
    lookback_seconds: int,
    limit: int = _CONSECUTIVE_REFERENCE_LIMIT,
    before_utc: str | None = None,
) -> list[tuple[str, str, float]]:
    """Causal ``(instrument, event_time, price)`` public reference quotes."""

    if not instruments:
        return []
    placeholders = ", ".join("?" for _ in instruments)
    upper_clause = "event_time_utc <= ?" if before_utc is None else "event_time_utc < ?"
    upper_value = event_time_utc if before_utc is None else before_utc
    rows = connection.execute(
        f"""
        SELECT instrument, event_time_utc, price_num
        FROM market_observations
        WHERE quality_state = 'ELIGIBLE'
          AND instrument IN ({placeholders})
          AND {upper_clause}
          AND event_time_utc >= ?
          AND available_at_utc <= ?
        ORDER BY event_time_utc DESC
        LIMIT ?
        """,
        (
            *instruments,
            upper_value,
            _shift_utc(event_time_utc, -lookback_seconds),
            available_at_utc,
            limit,
        ),
    ).fetchall()
    levels: list[tuple[str, str, float]] = []
    for row in rows:
        price = _finite_price(row["price_num"])
        if price is None:
            continue
        levels.append((str(row["instrument"]), str(row["event_time_utc"]), price))
    return levels


def _public_aggregate_levels(
    connection: sqlite3.Connection,
    *,
    instrument: str,
    event_time_utc: str,
    available_at_utc: str,
    lookback_seconds: int,
    limit: int = _CONSECUTIVE_REFERENCE_LIMIT,
    before_utc: str | None = None,
) -> list[tuple[str, float]]:
    """Causal public melted-gold aggregate quotes of one instrument."""

    upper_clause = "event_time_utc <= ?" if before_utc is None else "event_time_utc < ?"
    upper_value = event_time_utc if before_utc is None else before_utc
    rows = connection.execute(
        f"""
        SELECT event_time_utc, price_num
        FROM market_observations
        WHERE source_code = ?
          AND instrument = ?
          AND quality_state = 'ELIGIBLE'
          AND {upper_clause}
          AND event_time_utc >= ?
          AND available_at_utc <= ?
        ORDER BY event_time_utc DESC
        LIMIT ?
        """,
        (
            _PRIVATE_GOLD_PUBLIC_AGGREGATE_SOURCE_CODE,
            instrument,
            upper_value,
            _shift_utc(event_time_utc, -lookback_seconds),
            available_at_utc,
            limit,
        ),
    ).fetchall()
    return [
        (str(row["event_time_utc"]), price)
        for row in rows
        if (price := _finite_price(row["price_num"])) is not None
    ]


def _parity_levels(
    connection: sqlite3.Connection,
    *,
    event_time_utc: str,
    available_at_utc: str,
    lookback_seconds: int,
    limit: int = _CONSECUTIVE_REFERENCE_LIMIT,
    before_utc: str | None = None,
) -> list[tuple[str, float]]:
    """Causal implied Toman-per-Mesghal-750 parity, one value per minute."""

    levels = _public_anchor_levels(
        connection,
        instruments=(*_PRIVATE_GOLD_OUNCE_INSTRUMENTS, *_PRIVATE_GOLD_FX_INSTRUMENTS),
        event_time_utc=event_time_utc,
        available_at_utc=available_at_utc,
        lookback_seconds=lookback_seconds,
        limit=limit,
        before_utc=before_utc,
    )
    ounces: dict[str, list[float]] = {}
    fx: dict[str, list[float]] = {}
    for instrument, moment, price in levels:
        minute = moment[:16]
        if instrument in _PRIVATE_GOLD_OUNCE_INSTRUMENTS:
            ounces.setdefault(minute, []).append(price)
        elif instrument in _PRIVATE_GOLD_FX_INSTRUMENTS:
            fx.setdefault(minute, []).append(price)
    parity: list[tuple[str, float]] = []
    for minute in sorted(set(ounces) & set(fx), reverse=True):
        parity.append(
            (
                minute,
                float(median(ounces[minute]))
                * float(median(fx[minute]))
                * _MESGHAL_750_TROY_OUNCE_FACTOR,
            )
        )
    return parity


def _public_market_moved(
    connection: sqlite3.Connection,
    *,
    event_time_utc: str,
    available_at_utc: str,
    direction: int,
    deviation: float | None = None,
    quoted: float | None = None,
    cross_reference: float | None = None,
    already_priced: float = 0.0,
    reference_price: float | None = None,
    own_bps: float | None = None,
) -> bool:
    """True when a public gold/parity feed repriced the same way and distance.

    Recent and older windows are queried separately so a busy feed can never
    truncate the older baseline out of existence.
    """

    if direction == 0:
        return False
    threshold = _PRIVATE_GOLD_SIBLING_MIN_JUMP_TOMAN
    recent_floor = _shift_utc(
        event_time_utc, -_PRIVATE_GOLD_SIBLING_FRESH_RECENT_SECONDS
    )
    older_seconds = _PRIVATE_GOLD_SIBLING_OLDER_SECONDS

    def _series(
        *, before_utc: str | None, lookback_seconds: int
    ) -> list[list[tuple[str, float]]]:
        series: list[list[tuple[str, float]]] = []
        for instrument in _PRIVATE_GOLD_PUBLIC_AGGREGATE_INSTRUMENTS:
            series.append(
                _public_aggregate_levels(
                    connection,
                    instrument=instrument,
                    event_time_utc=event_time_utc,
                    available_at_utc=available_at_utc,
                    lookback_seconds=lookback_seconds,
                    before_utc=before_utc,
                )
            )
        series.append(
            _parity_levels(
                connection,
                event_time_utc=event_time_utc,
                available_at_utc=available_at_utc,
                lookback_seconds=lookback_seconds,
                before_utc=before_utc,
            )
        )
        return series

    recent_series = _series(
        before_utc=None, lookback_seconds=_PRIVATE_GOLD_SIBLING_FRESH_RECENT_SECONDS
    )
    older_series = _series(before_utc=recent_floor, lookback_seconds=older_seconds)
    extended_older_series: list[list[tuple[str, float]]] | None = None
    for index, recent_levels in enumerate(recent_series):
        recent = [price for _, price in recent_levels]
        if len(recent) < 2:
            continue
        recent_level = float(median(recent))
        older = [price for _, price in older_series[index]]
        if len(older) < 2:
            if extended_older_series is None:
                extended_older_series = _series(
                    before_utc=recent_floor,
                    lookback_seconds=_PRIVATE_GOLD_SIBLING_WINDOW_SECONDS,
                )
            older = [price for _, price in extended_older_series[index]]
        if len(older) < 2:
            continue
        jump = recent_level - float(median(older))
        effective_jump = jump - already_priced
        if not _direction_confirms(direction, effective_jump, threshold):
            continue
        if (
            index < len(_PRIVATE_GOLD_PUBLIC_AGGREGATE_INSTRUMENTS)
            and _PRIVATE_GOLD_PUBLIC_AGGREGATE_INSTRUMENTS[index]
            == "MELTED_GOLD_AGGREGATE"
            and own_bps is not None
        ):
            expected_own_level = recent_level * math.exp(own_bps / 10_000.0)
        elif reference_price is not None:
            expected_own_level = float(reference_price) + effective_jump
        else:
            expected_own_level = recent_level
        if not _sibling_jump_confirms(
            deviation=deviation,
            sib_jump=effective_jump,
            expected_own_level=expected_own_level,
            quoted=quoted,
            cross_reference=cross_reference,
        ):
            continue
        return True
    return False


def _clean_sibling_levels(
    rows: Sequence[Any], own_submarket: tuple[str, str]
) -> dict[tuple[str, str], list[float]]:
    grouped: dict[tuple[str, str], list[float]] = {}
    for row in rows:
        if not _is_untouched_clean_observation(row["attributes_json"]):
            continue
        submarket = (str(row["trade_form"]), str(row["settlement_term"]))
        if submarket == own_submarket:
            # Same submarket, opposite side: never a sibling market.
            continue
        price = _finite_price(row["price_num"])
        if price is None:
            continue
        grouped.setdefault(submarket, []).append(price)
    return grouped


def _sibling_market_rows(
    connection: sqlite3.Connection,
    *,
    sibling_form: str,
    event_time_utc: str,
    available_at_utc: str,
    start_floor: str,
    before_utc: str | None,
) -> list[Any]:
    upper_clause = "event_time_utc <= ?" if before_utc is None else "event_time_utc < ?"
    upper_value = event_time_utc if before_utc is None else before_utc
    return connection.execute(
        f"""
        SELECT trade_form,settlement_term,side,event_time_utc,price_num,
               attributes_json
        FROM market_observations
        WHERE source_code = ?
          AND instrument = 'MELTED_GOLD_PRIVATE'
          AND event_type = 'OFFER'
          AND quality_state = 'ELIGIBLE'
          AND is_conditional = 0
          AND trade_form = ?
          AND {upper_clause}
          AND event_time_utc >= ?
          AND available_at_utc <= ?
        ORDER BY event_time_utc DESC
        LIMIT ?
        """,
        (
            PRIVATE_GOLD_SOURCE_CODE,
            sibling_form,
            upper_value,
            start_floor,
            available_at_utc,
            _PRIVATE_GOLD_SIBLING_QUERY_LIMIT,
        ),
    ).fetchall()


def _sibling_market_moved(
    connection: sqlite3.Connection,
    item: MarketObservation,
    *,
    event_time_utc: str,
    available_at_utc: str,
    reference_price: float,
    direction: int,
    deviation: float | None = None,
    quoted: float | None = None,
    cross_reference: float | None = None,
    ingress_policy: Mapping[str, Any] | None = None,
) -> bool:
    """True when a *different* market independently moved the same way.

    A market-wide repricing is never a typo.  The check is causal: only quotes
    already stored with ``available_at_utc`` no later than this item can vote.
    It is also *fresh* and *magnitude-consistent*: a stale move the reference
    already priced in can never excuse a brand-new +1M copycat wave.

    The sibling key is ``(trade_form, settlement_term)`` and never includes the
    side: ``PAPER_NORMAL TOMORROW BUY`` and ``... SELL`` are one submarket, so a
    noisy side can never launder its neighbour's copycat wave.
    """

    if direction == 0:
        return False
    threshold = _PRIVATE_GOLD_SIBLING_MIN_JUMP_TOMAN
    recent_floor = _shift_utc(
        event_time_utc, -_PRIVATE_GOLD_SIBLING_FRESH_RECENT_SECONDS
    )
    older_floor = _shift_utc(event_time_utc, -_PRIVATE_GOLD_SIBLING_OLDER_SECONDS)
    extended_older_floor = _shift_utc(
        event_time_utc, -_PRIVATE_GOLD_SIBLING_WINDOW_SECONDS
    )
    own_submarket = (str(item.trade_form), str(item.settlement_term))
    own_older_prices: list[float] = []
    for row in _untouched_offer_rows(
        connection,
        trade_form=str(item.trade_form),
        settlement_term=str(item.settlement_term),
        event_time_utc=event_time_utc,
        available_at_utc=available_at_utc,
        lookback_seconds=_PRIVATE_GOLD_SIBLING_OLDER_SECONDS,
        limit=60,
        before_utc=recent_floor,
    ):
        if str(row["event_time_utc"]) < older_floor:
            continue
        price = _finite_price(row["price_num"])
        if price is not None:
            own_older_prices.append(price)
    already_priced = 0.0
    if len(own_older_prices) >= 2:
        own_older_level = float(median(own_older_prices))
        if direction > 0:
            already_priced = max(0.0, float(reference_price) - own_older_level)
        elif direction < 0:
            already_priced = min(0.0, float(reference_price) - own_older_level)
    own_bps = _policy_spread_bps(ingress_policy, _ingress_submarket_key(item))
    for sibling_form in private_gold_scrubber.SIBLING_TRADE_FORMS:
        recent_grouped = _clean_sibling_levels(
            _sibling_market_rows(
                connection,
                sibling_form=sibling_form,
                event_time_utc=event_time_utc,
                available_at_utc=available_at_utc,
                start_floor=recent_floor,
                before_utc=None,
            ),
            own_submarket,
        )
        older_grouped = _clean_sibling_levels(
            _sibling_market_rows(
                connection,
                sibling_form=sibling_form,
                event_time_utc=event_time_utc,
                available_at_utc=available_at_utc,
                start_floor=older_floor,
                before_utc=recent_floor,
            ),
            own_submarket,
        )
        extended_older_grouped: dict[tuple[str, str], list[float]] | None = None
        for submarket, recent in recent_grouped.items():
            if len(recent) < 2:
                continue
            recent_level = float(median(recent))
            older = older_grouped.get(submarket) or []
            if len(older) < 2:
                if extended_older_grouped is None:
                    extended_older_grouped = _clean_sibling_levels(
                        _sibling_market_rows(
                            connection,
                            sibling_form=sibling_form,
                            event_time_utc=event_time_utc,
                            available_at_utc=available_at_utc,
                            start_floor=extended_older_floor,
                            before_utc=recent_floor,
                        ),
                        own_submarket,
                    )
                older = extended_older_grouped.get(submarket) or []
            if len(older) >= 2:
                # Compare recent vs older within the SAME sibling submarket so
                # static TODAY/TOMORROW carry spreads never look like a jump.
                sib_jump = recent_level - float(median(older))
                effective_sib_jump = sib_jump - already_priced
                if _direction_confirms(direction, effective_sib_jump, threshold):
                    sib_bps = _policy_spread_bps(
                        ingress_policy, f"{submarket[0]}_{submarket[1]}"
                    )
                    if own_bps is not None and sib_bps is not None:
                        expected_own_level = recent_level * math.exp(
                            (own_bps - sib_bps) / 10_000.0
                        )
                    elif submarket[1] == str(item.settlement_term):
                        expected_own_level = recent_level
                    else:
                        expected_own_level = float(reference_price) + effective_sib_jump
                    if _sibling_jump_confirms(
                        deviation=deviation,
                        sib_jump=effective_sib_jump,
                        expected_own_level=expected_own_level,
                        quoted=quoted,
                        cross_reference=cross_reference,
                    ):
                        return True
            elif submarket[1] == str(item.settlement_term):
                # Cold-start fallback allowed only across equal settlement terms
                # (e.g. PHYSICAL TODAY vs PAPER_NORMAL TODAY), never across carry.
                level_gap = recent_level - float(reference_price)
                if _direction_confirms(direction, level_gap, threshold):
                    if _sibling_jump_confirms(
                        deviation=deviation,
                        sib_jump=level_gap,
                        expected_own_level=recent_level,
                        quoted=quoted,
                        cross_reference=cross_reference,
                    ):
                        return True
    return _public_market_moved(
        connection,
        event_time_utc=event_time_utc,
        available_at_utc=available_at_utc,
        direction=direction,
        deviation=deviation,
        quoted=quoted,
        cross_reference=cross_reference,
        already_priced=already_priced,
        reference_price=reference_price,
        own_bps=own_bps,
    )


def _policy_spread_bps(
    ingress_policy: Mapping[str, Any] | None, submarket_key: str | None
) -> float | None:
    """Modeled expected spread of one submarket over ``PAPER_NORMAL TOMORROW``."""

    entry = _ingress_policy_entry(ingress_policy, submarket_key)
    if entry is not None:
        val = _finite_toman(entry.get("expected_spread_bps"))
        if val is not None:
            return val
    if submarket_key == PAPER_NORMAL_TOMORROW_KEY:
        return 0.0
    return None


def _causal_cross_market_reference(
    connection: sqlite3.Connection,
    item: MarketObservation,
    *,
    event_time_utc: str,
    available_at_utc: str,
    ingress_policy: Mapping[str, Any] | None,
) -> float | None:
    """Independent Toman anchors for this submarket, strictly causal.

    Three independent families vote and the median of whatever exists wins:

    * the public melted-gold aggregate / union quote, shifted by its causal
      spread over the private book (or by the modeled spread);
    * an untouched sibling private submarket, shifted by its causal spread;
    * the implied ounce x FX parity, shifted by the causal basis.

    A single submarket can therefore never ratify its own copycat wave.
    """

    own_form = str(item.trade_form)
    own_settlement = str(item.settlement_term)

    def _load_own(
        lookback_seconds: int, limit: int
    ) -> list[tuple[str, float]]:
        pairs: list[tuple[str, float]] = []
        for row in _untouched_offer_rows(
            connection,
            trade_form=own_form,
            settlement_term=own_settlement,
            event_time_utc=event_time_utc,
            available_at_utc=available_at_utc,
            lookback_seconds=lookback_seconds,
            limit=limit,
        ):
            price = _finite_price(row["price_num"])
            if price is not None:
                pairs.append((str(row["event_time_utc"]), price))
        return pairs

    fast_own_pairs = _load_own(
        _PRIVATE_GOLD_CROSS_FAST_WINDOW_SECONDS,
        _PRIVATE_GOLD_CROSS_FAST_QUERY_LIMIT,
    )
    fast_own_prices = [price for _, price in fast_own_pairs]
    fast_own_by_min = _minute_medians(fast_own_pairs)
    fast_own_level = (
        float(median(fast_own_prices))
        if len(fast_own_prices) >= _PRIVATE_GOLD_CROSS_MIN_SPREAD_SAMPLES
        else None
    )
    full_own_state: dict[str, Any] = {}

    def get_full_own() -> tuple[
        list[tuple[str, float]], dict[str, float], float | None
    ]:
        if "pairs" not in full_own_state:
            pairs = _load_own(
                _PRIVATE_GOLD_CROSS_WINDOW_SECONDS,
                _PRIVATE_GOLD_CROSS_QUERY_LIMIT,
            )
            prices = [price for _, price in pairs]
            full_own_state["pairs"] = pairs
            full_own_state["by_min"] = _minute_medians(pairs)
            full_own_state["level"] = (
                float(median(prices))
                if len(prices) >= _PRIVATE_GOLD_CROSS_MIN_SPREAD_SAMPLES
                else None
            )
        return (
            full_own_state["pairs"],
            full_own_state["by_min"],
            full_own_state["level"],
        )

    own_bps = _policy_spread_bps(ingress_policy, _ingress_submarket_key(item))
    estimates: list[float] = []
    for instrument in _PRIVATE_GOLD_PUBLIC_AGGREGATE_INSTRUMENTS:
        fast_levels = _public_aggregate_levels(
            connection,
            instrument=instrument,
            event_time_utc=event_time_utc,
            available_at_utc=available_at_utc,
            lookback_seconds=_PRIVATE_GOLD_CROSS_FAST_WINDOW_SECONDS,
            limit=_PRIVATE_GOLD_CROSS_FAST_QUERY_LIMIT,
        )
        recent_level = _recent_level(fast_levels, event_time_utc)
        if recent_level is None:
            continue
        if len(fast_own_by_min) >= _PRIVATE_GOLD_CROSS_MIN_SPREAD_SAMPLES:
            paired_diff = _paired_spread(
                fast_own_by_min, _minute_medians(fast_levels)
            )
            if paired_diff is not None:
                estimates.append(recent_level + paired_diff)
                continue
        own_pairs, own_by_min, own_level = get_full_own()
        levels = _public_aggregate_levels(
            connection,
            instrument=instrument,
            event_time_utc=event_time_utc,
            available_at_utc=available_at_utc,
            lookback_seconds=_PRIVATE_GOLD_CROSS_WINDOW_SECONDS,
            limit=_PRIVATE_GOLD_CROSS_QUERY_LIMIT,
        )
        full_recent_level = _recent_level(levels, event_time_utc)
        if full_recent_level is not None:
            recent_level = full_recent_level
        paired_diff = _paired_spread(
            own_by_min, _minute_medians(levels)
        )
        if paired_diff is not None:
            estimates.append(recent_level + paired_diff)
            continue
        if own_level is None:
            if instrument == "MELTED_GOLD_AGGREGATE" and own_bps is not None:
                # The public aggregate tracks PAPER_NORMAL TOMORROW closely, so
                # the modeled spread is the only shift an isolated store can apply.
                estimates.append(recent_level * math.exp(own_bps / 10_000.0))
            continue
        if (
            len(levels) >= _PRIVATE_GOLD_CROSS_MIN_SPREAD_SAMPLES
            and _series_time_overlap(own_pairs, levels)
        ):
            source_level = float(median([price for _, price in levels]))
            estimates.append(recent_level + (own_level - source_level))
    return _cross_market_estimates_tail(
        connection,
        item,
        estimates=estimates,
        own_level=fast_own_level,
        own_bps=own_bps,
        own_pairs=fast_own_pairs,
        own_by_min=fast_own_by_min,
        get_full_own=get_full_own,
        ingress_policy=ingress_policy,
        recent_floor=_shift_utc(
            event_time_utc, -_PRIVATE_GOLD_CROSS_RECENT_SECONDS
        ),
        event_time_utc=event_time_utc,
        available_at_utc=available_at_utc,
    )


def _cross_market_estimates_tail(
    connection: sqlite3.Connection,
    item: MarketObservation,
    *,
    estimates: list[float],
    own_level: float | None,
    own_bps: float | None,
    own_pairs: Sequence[tuple[str, float]] = (),
    own_by_min: Mapping[str, float] | None = None,
    get_full_own: Callable[
        [], tuple[Sequence[tuple[str, float]], Mapping[str, float], float | None]
    ]
    | None = None,
    ingress_policy: Mapping[str, Any] | None,
    recent_floor: str,
    event_time_utc: str,
    available_at_utc: str,
) -> float | None:
    """Add the sibling-submarket and parity anchors, then vote."""

    own_submarket = (str(item.trade_form), str(item.settlement_term))
    if own_by_min is None:
        own_by_min = _minute_medians(own_pairs)

    def _resolve_full_own() -> tuple[
        Sequence[tuple[str, float]], Mapping[str, float], float | None
    ]:
        if get_full_own is not None:
            pairs, by_min, level = get_full_own()
            return pairs, by_min, level
        return own_pairs, own_by_min, own_level

    def _load_sib_pairs(
        form: str, term: str, lookback_seconds: int, limit: int
    ) -> list[tuple[str, float]]:
        pairs: list[tuple[str, float]] = []
        for row in _untouched_offer_rows(
            connection,
            trade_form=form,
            settlement_term=term,
            event_time_utc=event_time_utc,
            available_at_utc=available_at_utc,
            lookback_seconds=lookback_seconds,
            limit=limit,
        ):
            price = _finite_price(row["price_num"])
            if price is not None:
                pairs.append((str(row["event_time_utc"]), price))
        return pairs

    for sibling_form in ("PHYSICAL", "PAPER_NORMAL"):
        for settlement_term in dict.fromkeys(
            (str(item.settlement_term), "TOMORROW", "TODAY")
        ):
            if (sibling_form, settlement_term) == own_submarket:
                continue
            fast_sib_pairs = _load_sib_pairs(
                sibling_form,
                settlement_term,
                _PRIVATE_GOLD_CROSS_FAST_WINDOW_SECONDS,
                _PRIVATE_GOLD_CROSS_FAST_QUERY_LIMIT,
            )
            recent_level = _recent_level(fast_sib_pairs, event_time_utc)
            if recent_level is None:
                continue
            if len(own_by_min) >= _PRIVATE_GOLD_CROSS_MIN_SPREAD_SAMPLES:
                paired_diff = _paired_spread(
                    own_by_min, _minute_medians(fast_sib_pairs)
                )
                if paired_diff is not None:
                    estimates.append(recent_level + paired_diff)
                    continue
            full_own_pairs, full_own_by_min, full_own_level = _resolve_full_own()
            sib_pairs = _load_sib_pairs(
                sibling_form,
                settlement_term,
                _PRIVATE_GOLD_CROSS_WINDOW_SECONDS,
                _PRIVATE_GOLD_CROSS_QUERY_LIMIT,
            )
            full_recent_level = _recent_level(sib_pairs, event_time_utc)
            if full_recent_level is not None:
                recent_level = full_recent_level
            paired_diff = _paired_spread(
                full_own_by_min, _minute_medians(sib_pairs)
            )
            if paired_diff is not None:
                estimates.append(recent_level + paired_diff)
                continue
            if full_own_level is None:
                sib_bps = _policy_spread_bps(
                    ingress_policy, f"{sibling_form}_{settlement_term}"
                )
                if own_bps is not None and sib_bps is not None:
                    estimates.append(
                        recent_level * math.exp((own_bps - sib_bps) / 10_000.0)
                    )
                continue
            if (
                len(sib_pairs) >= _PRIVATE_GOLD_CROSS_MIN_SPREAD_SAMPLES
                and _series_time_overlap(full_own_pairs, sib_pairs)
            ):
                estimates.append(
                    recent_level
                    + (full_own_level - float(median([p for _, p in sib_pairs])))
                )
    parity = _parity_levels(
        connection,
        event_time_utc=event_time_utc,
        available_at_utc=available_at_utc,
        lookback_seconds=_PRIVATE_GOLD_CROSS_FAST_WINDOW_SECONDS,
        limit=_PRIVATE_GOLD_CROSS_PARITY_FAST_LIMIT,
    )
    if parity:
        parity_pairs = [(minute, level) for minute, level in parity]
        paired_ratio = _paired_spread(
            own_by_min, {minute: level for minute, level in parity}, ratio=True
        )
        if paired_ratio is not None:
            recent_parity_level = _recent_level(
                parity_pairs, event_time_utc, minute_precision=True
            )
            if recent_parity_level is not None:
                estimates.append(recent_parity_level * paired_ratio)
        else:
            full_own_pairs, full_own_by_min, full_own_level = _resolve_full_own()
            parity = _parity_levels(
                connection,
                event_time_utc=event_time_utc,
                available_at_utc=available_at_utc,
                lookback_seconds=_PRIVATE_GOLD_CROSS_WINDOW_SECONDS,
                limit=_PRIVATE_GOLD_CROSS_QUERY_LIMIT,
            )
            if parity:
                parity_pairs = [(minute, level) for minute, level in parity]
                paired_ratio = _paired_spread(
                    full_own_by_min,
                    {minute: level for minute, level in parity},
                    ratio=True,
                )
                if paired_ratio is not None:
                    recent_parity_level = _recent_level(
                        parity_pairs, event_time_utc, minute_precision=True
                    )
                    if recent_parity_level is not None:
                        estimates.append(recent_parity_level * paired_ratio)
                elif (
                    full_own_level is not None
                    and len(parity) >= _PRIVATE_GOLD_CROSS_MIN_SPREAD_SAMPLES
                    and _series_time_overlap(full_own_pairs, parity_pairs)
                ):
                    recent_parity = [
                        level
                        for minute, level in parity
                        if minute >= recent_floor[:16]
                    ]
                    parity_level = float(median([level for _, level in parity]))
                    if recent_parity and parity_level > 0.0:
                        estimates.append(
                            float(median(recent_parity))
                            * (full_own_level / parity_level)
                        )
    return float(median(estimates)) if estimates else None


def _raw_consensus_reference(
    connection: sqlite3.Connection,
    item: MarketObservation,
    *,
    event_time_utc: str,
    available_at_utc: str,
    same_book_reference: float,
    quoted: float,
) -> float | None:
    """Unanimous raw-headline regime shift for a store with no external feed.

    Eight raw quotes spanning at least three minutes that agree within 120k, sit
    near the incoming quote and at least 600k away from the (now stale) clean
    reference mean that the *market* moved.  Adopting their median lets an
    isolated database follow a sustained re-pricing instead of locking forever.
    """

    rows = connection.execute(
        """
        SELECT price_num, attributes_json, event_time_utc, quality_state
        FROM market_observations
        WHERE source_code = ?
          AND instrument = 'MELTED_GOLD_PRIVATE'
          AND event_type = 'OFFER'
          AND quality_state IN ('ELIGIBLE', 'REJECTED')
          AND is_conditional = 0
          AND trade_form = ?
          AND settlement_term = ?
          AND event_time_utc <= ?
          AND event_time_utc >= ?
          AND available_at_utc <= ?
        ORDER BY event_time_utc DESC
        LIMIT ?
        """,
        (
            PRIVATE_GOLD_SOURCE_CODE,
            str(item.trade_form),
            str(item.settlement_term),
            event_time_utc,
            _shift_utc(event_time_utc, -_PRIVATE_GOLD_RAW_CONSENSUS_SECONDS),
            available_at_utc,
            _PRIVATE_GOLD_RAW_CONSENSUS_SAMPLES * 2,
        ),
    ).fetchall()
    if len(rows) < _PRIVATE_GOLD_RAW_CONSENSUS_SAMPLES:
        return None
    prices: list[float] = []
    moments: list[datetime] = []
    for row in rows:
        qstate = str(row["quality_state"] or "").upper()
        attrs = _row_attributes(row["attributes_json"])
        if qstate != "ELIGIBLE" and attrs.get("price_sanity_action") != private_gold_scrubber.QUARANTINED_OUTLIER:
            continue
        price = _raw_headline_price_from_row(
            row["price_num"], attrs
        )
        if (
            price is None
            or price < private_gold_scrubber.EXTREME_PRICE_FLOOR_TOMAN
            or price > private_gold_scrubber.EXTREME_PRICE_CEILING_TOMAN
        ):
            continue
        prices.append(price)
        moment = _row_datetime(row, "event_time_utc")
        if moment is not None:
            moments.append(moment)
        if len(prices) >= _PRIVATE_GOLD_RAW_CONSENSUS_SAMPLES:
            break
    if len(prices) < _PRIVATE_GOLD_RAW_CONSENSUS_SAMPLES:
        return None
    if len(moments) >= 2:
        span = (max(moments) - min(moments)).total_seconds()
    else:
        span = float(_PRIVATE_GOLD_RAW_CONSENSUS_SECONDS)
    if span < _PRIVATE_GOLD_RAW_CONSENSUS_MIN_SPAN_SECONDS:
        return None
    center = float(median(prices))
    mad = float(median([abs(price - center) for price in prices]))
    if mad > _PRIVATE_GOLD_RAW_CONSENSUS_MAX_MAD_TOMAN:
        return None
    if abs(quoted - center) > _PRIVATE_GOLD_RAW_CONSENSUS_MAX_QUOTE_GAP_TOMAN:
        return None
    if (
        abs(center - same_book_reference)
        < _PRIVATE_GOLD_RAW_CONSENSUS_MIN_SHIFT_TOMAN
    ):
        return None
    return center


def _sanitize_private_gold_offer(
    connection: sqlite3.Connection,
    item: MarketObservation,
    *,
    signals: private_gold_scrubber.DescriptionSignals | None,
    ingress_policy: Mapping[str, Any] | None = None,
) -> MarketObservation:
    """Correct or reject one live offer against strictly causal quotes.

    Two model-backed behaviours extend the static guard, and both are inert
    until a promoted ``ingress-submarket-policy.json`` is present:

    * a cold/sparse own book borrows the causal ``PAPER_NORMAL TOMORROW``
      anchor and shifts it by the submarket's modeled expected spread;
    * the anomaly/quarantine floors come from that submarket's OOS MAE instead
      of one global constant.
    """

    quoted = _finite_price(item.price)
    if quoted is None:
        return item
    event_time_utc = normalize_utc(
        item.event_time_utc, field_name="private_gold_sanity_event_time"
    )
    available_at_utc = normalize_utc(
        item.available_at_utc, field_name="private_gold_sanity_available_at"
    )
    submarket_key = _ingress_submarket_key(item)
    policy_entry = _ingress_policy_entry(ingress_policy, submarket_key)
    anomaly_floor = private_gold_scrubber.INGRESS_ANOMALY_THRESHOLD_FLOOR_TOMAN
    quarantine_floor = private_gold_scrubber.INGRESS_QUARANTINE_THRESHOLD_FLOOR_TOMAN
    mad_floor = private_gold_scrubber.ANOMALY_MAD_FLOOR_TOMAN
    if policy_entry is not None:
        anomaly_floor = (
            _finite_toman(policy_entry.get("anomaly_floor_toman")) or anomaly_floor
        )
        quarantine_floor = (
            _finite_toman(policy_entry.get("quarantine_floor_toman"))
            or quarantine_floor
        )
        modelled_mad_floor = _finite_toman(policy_entry.get("model_mad_floor_toman"))
        if modelled_mad_floor is not None and modelled_mad_floor > 0.0:
            mad_floor = max(mad_floor, modelled_mad_floor)
    prices = _causal_same_book_prices(
        connection,
        item,
        event_time_utc=event_time_utc,
        available_at_utc=available_at_utc,
    )
    same_book_reference: float | None = None
    mad = 0.0
    if len(prices) >= 2:
        same_book_reference = float(median(prices))
        mad = float(median([abs(price - same_book_reference) for price in prices]))
    elif policy_entry is not None and submarket_key != PAPER_NORMAL_TOMORROW_KEY:
        # Cold/sparse book: the modeled spread over the causal anchor is the
        # only trustworthy reference, so a typo cannot slip through a thin book.
        anchor_prices = _causal_anchor_prices(
            connection,
            event_time_utc=event_time_utc,
            available_at_utc=available_at_utc,
        )
        if len(anchor_prices) >= 2:
            anchor_reference = float(median(anchor_prices))
            anchor_mad = float(
                median([abs(price - anchor_reference) for price in anchor_prices])
            )
            expected_spread_bps = (
                _finite_toman(policy_entry.get("expected_spread_bps")) or 0.0
            )
            same_book_reference = anchor_reference * math.exp(
                expected_spread_bps / 10_000.0
            )
            mad = max(anchor_mad, float(mad_floor))
    cross_reference = _causal_cross_market_reference(
        connection,
        item,
        event_time_utc=event_time_utc,
        available_at_utc=available_at_utc,
        ingress_policy=ingress_policy,
    )
    reference = same_book_reference
    cross_agreement_toman = (
        max(float(_PRIVATE_GOLD_CROSS_AGREEMENT_TOMAN), float(quarantine_floor))
        if policy_entry is not None
        else float(_PRIVATE_GOLD_CROSS_AGREEMENT_TOMAN)
    )
    if same_book_reference is None:
        if cross_reference is None:
            return item
        reference = cross_reference
        mad = float(mad_floor)
    elif cross_reference is None:
        consensus = _raw_consensus_reference(
            connection,
            item,
            event_time_utc=event_time_utc,
            available_at_utc=available_at_utc,
            same_book_reference=same_book_reference,
            quoted=quoted,
        )
        if consensus is not None:
            reference = consensus
            mad = float(mad_floor)
    elif (
        abs(same_book_reference - cross_reference) >= cross_agreement_toman
    ):
        quote_gap = abs(quoted - cross_reference)
        sibling_signal_allowed = (
            private_gold_scrubber.EXTREME_PRICE_FLOOR_TOMAN
            <= quoted
            <= private_gold_scrubber.EXTREME_PRICE_CEILING_TOMAN
            and not _is_scale_zero_close(quoted, same_book_reference)
        )
        copycat_wave = (
            quote_gap >= cross_agreement_toman
            and not (
                sibling_signal_allowed
                and _sibling_market_moved(
                    connection,
                    item,
                    event_time_utc=event_time_utc,
                    available_at_utc=available_at_utc,
                    reference_price=same_book_reference,
                    direction=1 if quoted > same_book_reference else -1,
                    deviation=quoted - same_book_reference,
                    quoted=quoted,
                    cross_reference=cross_reference,
                    ingress_policy=ingress_policy,
                )
            )
        )
        if quote_gap <= _PRIVATE_GOLD_CROSS_QUOTE_AGREEMENT_TOMAN or copycat_wave:
            # Either the quote already agrees with the rest of the market (the
            # own book is stale or poisoned, so self-heal) or the own book
            # drifted with a copycat wave that no other market joined.
            reference = cross_reference
            mad = float(mad_floor)
    if reference is None:
        return item
    deviation = quoted - reference
    bounded_mad = min(
        max(mad, float(mad_floor)),
        float(private_gold_scrubber.INGRESS_ANOMALY_MAD_CAP_TOMAN),
    )
    anomaly_threshold = min(
        float(private_gold_scrubber.INGRESS_ANOMALY_THRESHOLD_CEILING_TOMAN),
        max(
            float(anomaly_floor),
            private_gold_scrubber.ANOMALY_MAD_MULTIPLE * bounded_mad,
        ),
    )
    if abs(deviation) < anomaly_threshold:
        return item
    direction = 1 if deviation > 0 else -1
    sibling_signal_allowed = (
        private_gold_scrubber.EXTREME_PRICE_FLOOR_TOMAN
        <= quoted
        <= private_gold_scrubber.EXTREME_PRICE_CEILING_TOMAN
        and not _is_scale_zero_close(quoted, reference)
    )
    if sibling_signal_allowed and _sibling_market_moved(
        connection,
        item,
        event_time_utc=event_time_utc,
        available_at_utc=available_at_utc,
        reference_price=reference,
        direction=direction,
        deviation=deviation,
        quoted=quoted,
        cross_reference=cross_reference,
        ingress_policy=ingress_policy,
    ):
        # A sibling book repriced the same way: this is a market move, not a typo.
        return item
    if policy_entry is None:
        # No model band: still quarantine a sub-million typo that cannot be
        # corrected instead of publishing it as CLEAN.
        quarantine_floor = min(
            float(quarantine_floor),
            _PRIVATE_GOLD_STATIC_QUARANTINE_CEILING_TOMAN,
        )
    decision = private_gold_scrubber.classify_against_reference(
        raw_price_toman=int(round(quoted)),
        reference_price_toman=reference,
        mad_toman=bounded_mad,
        explicit_price_toman=(
            signals.explicit_price_toman if signals is not None else None
        ),
        anomaly_floor_toman=anomaly_floor,
        quarantine_floor_toman=quarantine_floor,
        million_tolerance_floor_toman=(
            private_gold_scrubber.INGRESS_MILLION_TOLERANCE_FLOOR_TOMAN
        ),
    )
    quoted_toman = int(round(quoted))
    if decision.scrub_status == private_gold_scrubber.QUARANTINED_OUTLIER:
        return replace(
            item,
            quality_state="REJECTED",
            attributes={
                **item.attributes,
                "price_sanity_action": private_gold_scrubber.QUARANTINED_OUTLIER,
                "quoted_headline_price_toman": quoted_toman,
                "resolution_reason": "PRICE_OUTLIER_QUARANTINED",
            },
        )
    clean_price = decision.clean_price_toman
    if clean_price is None or decision.scrub_status == private_gold_scrubber.CLEAN:
        return item
    return replace(
        item,
        price=Decimal(int(clean_price)),
        attributes={
            **item.attributes,
            "price_sanity_action": decision.scrub_status,
            "quoted_headline_price_toman": quoted_toman,
            "price_offset_toman": int(decision.offset_toman),
        },
    )


def _propagate_sanity_to_trade(
    item: MarketObservation,
    offers: Mapping[str, MarketObservation],
) -> MarketObservation:
    """Keep a confirmed TRADE row economically identical to its offer row."""

    if item.event_type != "TRADE":
        return item
    offer = offers.get(str(item.attributes.get("root_offer_event_key", "")))
    if offer is None:
        return item
    attributes = {**item.attributes}
    for key in _PRICE_SANITY_ATTRIBUTE_KEYS:
        if key in offer.attributes:
            attributes[key] = offer.attributes[key]
    return replace(
        item,
        price=offer.price,
        quality_state=offer.quality_state,
        attributes=attributes,
    )


def apply_causal_private_gold_sanity(
    connection: sqlite3.Connection,
    observations: Sequence[MarketObservation],
    *,
    source_text: str | None = None,
    ingress_policy: Mapping[str, Any] | None = None,
) -> list[MarketObservation]:
    """Reject or repair poisoned private-gold quotes before they are stored.

    The reference is built only from observations that were already stored and
    were available no later than this quote, so replaying a batch produces the
    same decision and no future quote can ever move a past price.

    ``ingress_policy`` defaults to the promoted model-calibrated policy file;
    when that file is absent the historical static thresholds apply unchanged.
    """

    items = list(observations)
    if not items:
        return []
    policy = (
        ingress_policy
        if ingress_policy is not None
        else _load_ingress_submarket_policy()
    )
    signals = (
        private_gold_scrubber.extract_description_signals(source_text)
        if source_text is not None
        else None
    )
    sanitized: list[MarketObservation] = []
    adjusted_by_root: dict[str, MarketObservation] = {}
    for item in items:
        if (
            item.event_type != "OFFER"
            or item.source_code != PRIVATE_GOLD_SOURCE_CODE
            or item.quality_state != "ELIGIBLE"
            or item.is_conditional
        ):
            sanitized.append(item)
            continue
        adjusted = _sanitize_private_gold_offer(
            connection,
            item,
            signals=signals,
            ingress_policy=policy,
        )
        if adjusted is not item:
            adjusted_by_root[
                str(item.attributes.get("root_offer_event_key", ""))
            ] = adjusted
        sanitized.append(adjusted)
    if not adjusted_by_root:
        return sanitized
    return [_propagate_sanity_to_trade(item, adjusted_by_root) for item in sanitized]


def refresh_private_gold_paper_minute(
    connection: sqlite3.Connection,
    *,
    settlement_term: str,
    paper_variant: str,
    minute_utc: datetime | str,
    available_at_utc: datetime | str,
) -> int | None:
    """Materialize one weighted paper-price minute from raw private facts.

    Physical offers are intentionally never passed through this function.  A
    confirmed paper trade gets weight 3 and an offer weight 1.  The aggregate
    is a derived quote and carries no input IDs or raw text.
    """

    minute_start = _strict_utc(minute_utc, field_name="private_gold_minute_utc")
    assert minute_start is not None
    key = (
        str(settlement_term).upper(),
        str(paper_variant).upper(),
        minute_start[:16] + ":00Z",
    )
    return refresh_private_gold_paper_minutes(
        connection,
        minute_books=(key,),
        available_at_utc=available_at_utc,
    ).get(key)


def ensure_private_minute_index(connection: sqlite3.Connection) -> None:
    """Add only a private-input lookup index; never commit the caller's work."""
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_market_private_minute_bucket "
        "ON market_observations(source_code,substr(event_time_utc,1,16),available_at_utc) "
        "WHERE source_code IN ('PRIVATE_GOLD_CHANNEL','PRIVATE_GOLD_PAPER_MINUTE')"
    )


def refresh_private_gold_paper_minutes(
    connection: sqlite3.Connection,
    *,
    minute_books: Iterable[tuple[str, str, datetime | str]],
    available_at_utc: datetime | str,
) -> dict[tuple[str, str, str], int]:
    """Materialize many paper minutes with one bounded source-fact read."""

    available_at = _strict_utc(
        available_at_utc,
        field_name="private_gold_minutes_available_at_utc",
    )
    assert available_at is not None
    available = datetime.fromisoformat(available_at.replace("Z", "+00:00"))
    requested: set[tuple[str, str, str]] = set()
    starts: list[datetime] = []
    for settlement_term, paper_variant, minute_utc in minute_books:
        minute_start = _strict_utc(
            minute_utc,
            field_name="private_gold_minute_utc",
        )
        assert minute_start is not None
        start = datetime.fromisoformat(minute_start.replace("Z", "+00:00")).replace(
            second=0,
            microsecond=0,
        )
        if available < _minute_end(start):
            raise ValueError("private_gold_minute_not_closed")
        requested.add(
            (
                str(settlement_term).upper(),
                str(paper_variant).upper(),
                normalize_utc(start, field_name="private_gold_minute_start"),
            )
        )
        starts.append(start)
    if not requested:
        return {}
    earliest = min(starts)
    latest = _minute_end(max(starts))
    ensure_private_minute_index(connection)
    minute_prefixes = sorted({key[2][:16] for key in requested})
    rows: list[sqlite3.Row] = []
    for offset in range(0, len(minute_prefixes), 500):
        chunk = minute_prefixes[offset:offset + 500]
        placeholders = ",".join("?" for _ in chunk)
        rows.extend(connection.execute(
        f"""
        SELECT price_num,event_type,settlement_term,trade_form,event_time_utc
        FROM market_observations INDEXED BY idx_market_private_minute_bucket
        WHERE source_code = ?
          AND source_code IN ('PRIVATE_GOLD_CHANNEL','PRIVATE_GOLD_PAPER_MINUTE')
          AND instrument = 'MELTED_GOLD_PRIVATE'
          AND trade_form IN ('PAPER_NORMAL','PAPER_REVERSE','PAPER_SWIM')
          AND event_type IN ('OFFER', 'TRADE')
          AND quality_state = 'ELIGIBLE'
          AND is_conditional = 0
          AND event_time_utc >= ?
          AND event_time_utc <= ?
          AND available_at_utc <= ?
          AND substr(event_time_utc,1,16) IN ({placeholders})
        """,
        (
            PRIVATE_GOLD_SOURCE_CODE,
            normalize_utc(earliest, field_name="private_gold_minutes_start"),
            normalize_utc(latest, field_name="private_gold_minutes_end"),
            available_at,
            *chunk,
        ),
        ).fetchall())
    grouped: dict[tuple[str, str, str], list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        key = (
            str(row["settlement_term"]),
            str(row["trade_form"]).removeprefix("PAPER_"),
            str(row["event_time_utc"])[:16] + ":00Z",
        )
        if key in requested:
            grouped[key].append(row)
    written: dict[tuple[str, str, str], int] = {}
    for key in sorted(requested):
        matching = grouped.get(key, [])
        if not matching:
            continue
        settlement_term, paper_variant, minute_start = key
        start = datetime.fromisoformat(minute_start.replace("Z", "+00:00"))
        event_time = normalize_utc(
            _minute_end(start),
            field_name="private_gold_minute_event_time",
        )
        weighted_total = Decimal("0")
        weights = Decimal("0")
        trade_count = 0
        for row in matching:
            weight = (
                PRIVATE_GOLD_TRADE_WEIGHT
                if row["event_type"] == "TRADE"
                else PRIVATE_GOLD_OFFER_WEIGHT
            )
            weighted_total += Decimal(str(row["price_num"])) * weight
            weights += weight
            trade_count += int(row["event_type"] == "TRADE")
        observation = MarketObservation(
            event_key=derive_event_key(
                "private-gold-paper-minute-v1",
                event_time,
                settlement_term,
                paper_variant,
            ),
            source_code=PRIVATE_GOLD_MINUTE_SOURCE_CODE,
            source_family="TELEGRAM_PRIVATE",
            event_time_utc=event_time,
            available_at_utc=available_at,
            instrument="MELTED_GOLD_PRIVATE",
            market_label="PRIVATE_GOLD_PAPER_" + paper_variant,
            settlement_term=settlement_term,
            trade_form="PAPER_" + paper_variant,
            event_type="QUOTE",
            side="MID",
            price=weighted_total / weights,
            price_unit="TOMAN_PER_MESGHAL_750",
            currency="TOMAN",
            parse_confidence=1.0,
            parser_version="private-gold-minute-v1",
            quality_state="ELIGIBLE",
            quality_policy_version="private-gold-minute-v1",
            attributes={
                "derived_quote": True,
                "input_count": len(matching),
                "trade_count": trade_count,
                "trade_weight": int(PRIVATE_GOLD_TRADE_WEIGHT),
            },
        )
        written[key] = upsert_observation(connection, observation)
    return written
