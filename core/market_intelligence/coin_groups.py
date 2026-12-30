"""Conservative first-pass normalization for private coin trading groups.

The input text and source message identifier are transient.  Market facts hold
only economic fields plus an opaque event digest.  A second, point-in-time
commodity-resolution/trade-linking stage is intentionally required before an
unnamed or price-conflicting offer becomes model-eligible.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import re
from statistics import median
from typing import Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from .coin_offer_conditions import (
    condition_exclusion_spans,
    is_takht_single_account,
    score_offer_condition_severity,
)
from .market_contracts import MarketObservation, derive_event_key, normalize_utc


COIN_GROUP_PARSER_VERSION = "coin-group-rules-v11-owner-calibrated"
_TEHRAN_TZ = ZoneInfo("Asia/Tehran")
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_ARABIC_LETTERS = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک"})
_ARABIC_DIACRITICS_RE = re.compile(r"[\u064b-\u065f\u0670]")
# Dot and slash are genuine thousands separators when they are attached to
# exactly three trailing digits.  Whitespace-delimited `/ 5 تا` remains two
# fields because it cannot match the grouped branch.
_NUMBER = re.compile(
    r"(?<!\d)(\d[٬،,./]\d{2}[٬،,./]\d{3}|"
    r"\d{1,3}(?:[٬،,./]\d{3})+|\d{2,3}[٬،,./]\d{1,2}|"
    r"\d{2,3}[٬،,./]\d{4,5}|\d{2,9})(?!\d)"
)
_SMALL_NUMBER = re.compile(r"(?<!\d)(\d{1,3})(?!\d)")
_QUANTITY = re.compile(
    r"(?<!\d)(\d{1,3})\s*(?:د?تا|عدد|دونه|دانه|ت(?=[خف]|\s+(?:ربع|ریع|رب|نیم|امام|بهار|گرمی|\d)))"
)
_SIDE = re.compile(r"خرید(?!ارم)|فروش(?!نده)|(?<![آ-ی])([خف]+)(?![آ-ی])")
_YEAR_TOKEN = re.compile(r"(?<!\d)(?:403|404|1403|1404)(?!\d)")
_LOW_DATE_FLOOR_TOKEN = re.compile(r"بالا(?:ی)?\s*(80)(?!\d)")
_IGNORE_BAHAM_OR_SWAP = re.compile(
    r"(?<![آ-ی])(?:با\s*هم|باهم)(?![آ-ی])|یا\s*تعویض\s*با|تعویض\s*(?:با|سال)|"
    r"می\s*دم.*می\s*گیرم|می\s*گیرم.*می\s*دم|تفاوت\s*سال"
)
_IGNORE_PAST_REPORT_OR_INQUIRY = re.compile(
    r"(?<![آ-ی])(?:دادم|فروختم|خریدم|برداشتم|معامله\s*شد|مع\s*شد)(?![آ-ی])|"
    r"(?:فروشنده|خریدار)\s*قیمت|فروشنده\s*[؟?]|کی\s*داره"
)
_NON_OFFER = re.compile(
    r"نحوه\s+گذاشتن|مثال|لینک\s+ارسالی|بات\s+تلگرامی|شروع\s+معاملات|"
    r"آماده\s*بکار|عضو\s+شدند"
)
_WEEKDAY_RE = re.compile(
    r"(?<![آ-ی])(پنج\s*شنبه|پنجشنبه|5\s*شنبه|چهار\s*شنبه|چهارشنبه|4\s*شنبه|"
    r"سه\s*شنبه|3\s*شنبه|دو\s*شنبه|دوشنبه|2\s*شنبه|یک\s*شنبه|یکشنبه|1\s*شنبه|جمعه|شنبه)(?![آ-ی])"
)
_WEEKDAY_TOKEN_TO_PY = {
    "دوشنبه": 0,
    "2شنبه": 0,
    "سهشنبه": 1,
    "3شنبه": 1,
    "چهارشنبه": 2,
    "4شنبه": 2,
    "پنجشنبه": 3,
    "5شنبه": 3,
    "جمعه": 4,
    "شنبه": 5,
    "یکشنبه": 6,
    "1شنبه": 6,
}
# Owner calendar rules R02 & R15: Thu is semi-holiday, Fri is closed.
_CALENDAR_SETTLEMENT_MAP: dict[tuple[int, int], str] = {
    (5, 6): "TOMORROW",            # Sat -> Sun
    (5, 0): "DAY_AFTER_TOMORROW",  # Sat -> Mon
    (6, 0): "TOMORROW",            # Sun -> Mon
    (6, 1): "DAY_AFTER_TOMORROW",  # Sun -> Tue
    (0, 1): "TOMORROW",            # Mon -> Tue
    (0, 2): "DAY_AFTER_TOMORROW",  # Mon -> Wed
    (1, 2): "TOMORROW",            # Tue -> Wed
    (1, 3): "DAY_AFTER_TOMORROW",  # Tue -> Thu
    (1, 5): "DAY_AFTER_TOMORROW",  # Tue -> Shanbe (R15)
    (2, 3): "TOMORROW",            # Wed -> Thu
    (2, 5): "TOMORROW",            # Wed -> Shanbe (R02)
    (2, 6): "DAY_AFTER_TOMORROW",  # Wed -> Yekshanbe (R02)
    (3, 5): "TOMORROW",            # Thu -> Shanbe (R02)
    (3, 6): "DAY_AFTER_TOMORROW",  # Thu -> Yekshanbe (R02)
    (4, 5): "TOMORROW",            # Fri -> Shanbe (R02)
    (4, 6): "DAY_AFTER_TOMORROW",  # Fri -> Yekshanbe (R02)
}

# These are deliberately broad family-level safety envelopes, not live market
# ranges.  Exact scale and unnamed commodity resolution use strictly-prior,
# same-book context at the message timestamp.
_PRICE_BOUNDS = {
    "IMAM": (130_000, 350_000),
    "BAHAR": (130_000, 350_000),
    "QUARTER_BAHAR": (30_000, 100_000),
    "HALF_BAHAR": (70_000, 180_000),
    "QUARTER_LOW_DATE": (30_000, 100_000),
    "HALF_LOW_DATE": (70_000, 180_000),
    "ONE_GRAM": (15_000, 60_000),
}
_GLOBAL_PRICE_LOW = min(low for low, _high in _PRICE_BOUNDS.values())
_GLOBAL_PRICE_HIGH = max(high for _low, high in _PRICE_BOUNDS.values())
_CONTEXTUAL_PRICE_MAXIMUM_RELATIVE_DISTANCE = 0.08
_CONTEXTUAL_PRICE_MINIMUM_RUNNER_MARGIN = 0.002

_PERSIAN_UNITS = {
    "یه": 1,
    "یک": 1,
    "دو": 2,
    "سه": 3,
    "چهار": 4,
    "پنج": 5,
    "شش": 6,
    "هفت": 7,
    "هشت": 8,
    "نه": 9,
}
_PERSIAN_TENS = {
    "ده": 10,
    "بیست": 20,
    "سی": 30,
    "چهل": 40,
    "پنجاه": 50,
    "شصت": 60,
    "هفتاد": 70,
    "هشتاد": 80,
    "نود": 90,
}
_WORD_QUANTITY = re.compile(
    r"(?<![آ-ی])((?:"
    + "|".join((*_PERSIAN_TENS, *_PERSIAN_UNITS))
    + r")(?:\s+و\s+(?:"
    + "|".join(_PERSIAN_UNITS)
    + r"))?|صد)\s*(?:د?تا|تت|عدد|دونه|دانه)(?![آ-ی])"
)
_QUANTITY_ALIASES = re.compile(
    r"(?<![آ-ی])(?:ی\s*دونه|یه\s*دونه|یک\s*دونه|دونه|دانه|یکی)(?![آ-ی])|"
    r"(?<![آ-ی])بیستا(?![آ-ی])|(?<![آ-ی])ا\s*عدد(?![آ-ی])|"
    r"(?<=\s)یک(?=\s*$)"
)


@dataclass(frozen=True, slots=True)
class CoinGroupMessageInput:
    """Transient private-group message; never persist text/ID in Market Store."""

    group_number: int
    source_event_id: str | int
    published_at_utc: datetime | str
    available_at_utc: datetime | str
    text: str


@dataclass(frozen=True, slots=True)
class ParsedCoinGroupOffer:
    """Economic output only; commodity may deliberately remain unresolved."""

    commodity_code: str | None
    price_project_thousand_toman: int
    quantity: int
    side: str
    settlement_term: str
    trade_form: str
    is_conditional: bool
    quality_state: str
    resolution_reason: str
    condition_severity_score: int = 0


def _text(value: str) -> str:
    normalized = str(value or "").translate(_DIGITS).translate(_ARABIC_LETTERS)
    normalized = _ARABIC_DIACRITICS_RE.sub("", normalized)
    normalized = normalized.replace("\u200c", " ").replace("\u200f", " ")
    # Recover common missing-space forms before tokenization.
    normalized = re.sub(
        r"((?:امام(?:ی)?|بهار|آزادی|ربع|رب|نیم)\s*40[34])(?=\d{5,6})",
        r"\1 ",
        normalized,
    )
    normalized = re.sub(
        r"(\d{2,3}[٬،,./]\d{3})(?=(?:0?[1-9]|[1-9]\d|100)\s*(?:د?تا|عدد|دونه|دانه))",
        r"\1 ",
        normalized,
    )
    return " ".join(normalized.split())


def _commodity(text: str) -> str | None:
    if re.search(r"(?:یک\s*گرمی|گرمی|(?<!بانک\s)مرکزی)", text):
        return "ONE_GRAM"
    low_date = bool(
        re.search(
            r"تاریخ\s*(?:پایین|پاین|پایبن)|تاریخ\s*پ(?![آ-ی])|سال\s*پایین|(?<![آ-ی])ت\s*\.?\s*پ(?![آ-ی])|"
            r"(?:(?<![آ-ی])|(?<=تا))(?<!خیلی\s)(?:پایین|پاین|پایبن)(?![آ-ی])|"
            r"(?<![آ-ی])پ(?![آ-ی])|"
            # Traders also describe old-date quarter/half coins by the
            # accepted mint-year floor, most commonly `ربع بالا 80` or `ربع زیر 62500`.
            r"(?<![آ-ی])بالا(?:ی)?\s*80(?!\d)|"
            r"(?:ربع|ریع|(?<![آ-ی])رب|نیم)\s*زیر\s*\d+",
            text,
        )
    )
    if re.search(r"(?:(?:(?<![آ-ی])|(?<=تا))(?:ربع|ریع)|(?<![آ-ی])رب)(?![آ-ی])", text):
        return "QUARTER_LOW_DATE" if low_date else "QUARTER_BAHAR"
    if re.search(r"نیم(?![آ-ی])(?!\s*(?:ساعت|ساعته|روز|درصد))", text):
        return "HALF_LOW_DATE" if low_date else "HALF_BAHAR"
    if low_date:
        return "BAHAR"
    if re.search(r"(?:بهار|آزادی|ازادی)(?![آ-ی])", text):
        return "BAHAR"
    if re.search(r"(?:امام(?:ی)?|تمام|سکه\s+جدید|سکه\s+بانکی)(?![آ-ی])", text):
        return "IMAM"
    return None


def _side(text: str) -> str | None:
    compact_historical = re.search(
        r"(?:^|\s|\d|تا|عدد|دونه)([خف])ن(?:ف)?(?=\s|\d|[.،,:؛]|$)", text
    )
    if compact_historical is not None:
        return "BUY" if compact_historical.group(1) == "خ" else "SELL"
    match = _SIDE.search(text)
    if match is not None:
        marker = match.group()
        return "BUY" if marker.startswith("خ") else "SELL"
    # Current group shorthand is frequently glued to a price, unit, or end punctuation.
    attached = re.search(r"(?:^|\s|\d|تا|عدد|دونه)([خف])(?=\s|\d|[.،,:؛]|$)", text)
    if attached is not None:
        marker = attached.group(1)
        return "BUY" if marker.startswith("خ") else "SELL"
    # Verbal intent fallbacks (Owner Rules allow میخرم / میدم with bank-transfer guards).
    if re.search(r"می\s*خرم|می\s*خوام|میخوام|خریدارم", text):
        return "BUY"
    if re.search(
        r"می\s*فروشم|فروشنده\s*ام(?!\s*[؟?])|"
        r"(?<!حساب\s)(?<!شرکت\s)(?<!فیش\s)(?<!چک\s)(?<!شماره\s)(?<![آ-ی])می\s*دم(?![آ-ی])",
        text,
    ):
        return "SELL"
    return None


def _word_quantity(text: str) -> tuple[int | None, list[tuple[int, int]]]:
    match = _WORD_QUANTITY.search(text)
    if match is None:
        return None, []
    words = match.group(1).split()
    if words == ["صد"]:
        return 100, [match.span(1)]
    parts = [word for word in words if word != "و"]
    value = sum(_PERSIAN_TENS.get(word, _PERSIAN_UNITS.get(word, 0)) for word in parts)
    return (value if 1 <= value <= 100 else None), [match.span(1)]


def _explicit_quantity(
    text: str,
    excluded_spans: Iterable[tuple[int, int]] = (),
    *,
    price_context: Mapping[str, Sequence[int]] | None = None,
) -> tuple[int | None, list[tuple[int, int]]]:
    for match in _QUANTITY.finditer(text):
        if _spans_overlap(match.span(1), excluded_spans):
            continue
        quantity = int(match.group(1))
        if not 1 <= quantity <= 999:
            continue
        if quantity > 100:
            unit_tail = match.group(0)[len(match.group(1)):].strip()
            if unit_tail == "تا":
                following = re.match(r"\s*(\d{3,6})(?!\d)", text[match.end():])
                if following is not None:
                    other = int(following.group(1))
                    if other > 0 and abs(quantity - other) / max(quantity, other) <= 0.04:
                        continue
        return quantity, [match.span(1)]
    glued_match = re.search(r"(?<!\d)(\d{1,3})\s?(?=[خف](?:\s|\d|[.،,:؛]|$)|کشیک)", text)
    if glued_match is not None and not _spans_overlap(glued_match.span(1), excluded_spans):
        # Do not treat standalone `<price>ف` (like `76ف`) as a quantity when no
        # other non-excluded number exists to serve as the offer price.
        is_keshik_glued = text[glued_match.end(1) :].lstrip().startswith("کشیک")
        other_non_excluded = [
            m
            for m in _NUMBER.finditer(text)
            if not _spans_overlap(m.span(1), (*excluded_spans, glued_match.span(1)))
        ]
        quantity = int(glued_match.group(1))
        has_separated_space = glued_match.group(0) != glued_match.group(1)
        has_full_other_price = any(
            len(re.sub(r"\D", "", m.group(1))) >= 5 or bool(re.search(r"[٬،,./]", m.group(1)))
            for m in other_non_excluded
        )
        # Guard against `<price>ف <qty>` inversion (e.g. `71ف 30`) when price_context
        # shows the glued number matches an active price far better than the other small number.
        glued_looks_like_price = False
        if (
            not has_separated_space
            and not is_keshik_glued
            and not has_full_other_price
            and 30 <= quantity <= 100
            and len(other_non_excluded) == 1
            and price_context
        ):
            other_digits = re.sub(r"\D", "", other_non_excluded[0].group(1))
            if other_digits.isdigit() and 1 <= int(other_digits) <= 100:
                other_val = int(other_digits) * 1000
                glued_val = quantity * 1000
                centers = [
                    float(median(tuple(int(item) for item in prices)))
                    for prices in price_context.values()
                    if prices
                ]
                if centers:
                    glued_dist = min(abs(glued_val - c) / c for c in centers if c > 0)
                    other_dist = min(abs(other_val - c) / c for c in centers if c > 0)
                    if glued_dist <= _CONTEXTUAL_PRICE_MAXIMUM_RELATIVE_DISTANCE and other_dist > _CONTEXTUAL_PRICE_MAXIMUM_RELATIVE_DISTANCE:
                        glued_looks_like_price = True
        if (
            1 <= quantity <= 100
            and not glued_looks_like_price
            and (
                (has_separated_space and has_full_other_price)
                or (not has_separated_space and (is_keshik_glued or len(other_non_excluded) >= 1))
            )
        ):
            return quantity, [glued_match.span(1)]
    word_value, word_spans = _word_quantity(text)
    if word_value is not None and not any(_spans_overlap(sp, excluded_spans) for sp in word_spans):
        return word_value, word_spans
    bare_one_match = re.search(r"(?<![آ-ی])(یه|یک)\s+(?=(?:امام|بهار|نیم|ربع|گرمی))", text)
    if bare_one_match is not None and not _spans_overlap(bare_one_match.span(1), excluded_spans):
        return 1, [bare_one_match.span(1)]
    alias = _QUANTITY_ALIASES.search(text)
    if alias is None or _spans_overlap(alias.span(), excluded_spans):
        return None, []
    return (20 if "بیست" in alias.group() else 1), [alias.span()]


def _spans_overlap(first: tuple[int, int], spans: Iterable[tuple[int, int]]) -> bool:
    return any(first[0] < end and first[1] > start for start, end in spans)


def _price_candidates(
    text: str,
    excluded_spans: Iterable[tuple[int, int]],
    *,
    commodity: str | None = None,
) -> list[tuple[int, float, tuple[int, int]]]:
    candidates: dict[tuple[int, tuple[int, int]], float] = {}
    for match in _NUMBER.finditer(text):
        if _spans_overlap(match.span(1), excluded_spans):
            continue
        digits = re.sub(r"\D", "", match.group(1))
        if not digits:
            continue
        raw = int(digits)
        length = len(digits)
        separated = bool(re.search(r"[٬،,./]", match.group(1)))
        values: list[tuple[int, float]] = []
        long_decimal = re.fullmatch(
            r"(\d{2,3})[٬،,./](\d{4,5})",
            match.group(1),
        )
        short_decimal = re.fullmatch(
            r"(\d{2,3})[٬،,./](\d{1,2})",
            match.group(1),
        )
        if (
            long_decimal is not None
            and set(long_decimal.group(2)[3:]) == {"0"}
        ):
            values.append(
                (
                    int(long_decimal.group(1)) * 1000
                    + int(long_decimal.group(2)[:3]),
                    0.82,
                )
            )
        elif short_decimal is not None:
            whole = int(short_decimal.group(1))
            fraction = int(short_decimal.group(2).ljust(3, "0"))
            values.append((whole * 1000 + fraction, 1.0))
        elif length in {8, 9} and raw % 1_000 == 0:
            # Some group clients paste the full Toman amount, e.g.
            # `188.750.000`; the project contract stores thousand Toman.
            values.append((raw // 1_000, 1.0 if separated else 0.92))
            if length == 8 and raw % 100 == 0:
                values.append((raw // 100, 0.72))
        elif length in {5, 6}:
            values.append((raw, 1.0 if separated else 0.96))
            # Missing/redundant terminal zeroes are common.  Keep the alternate
            # interpretation at a lower grammar score; an explicit family or
            # strictly-prior price context must make it unique.
            if length == 5:
                values.append((raw * 10, 0.80))
            elif raw % 10 == 0:
                values.append((raw // 10, 0.80))
        elif length == 7 and raw % 10 == 0:
            values.append((raw // 10, 0.72))
            if raw % 100 == 0 and commodity is not None:
                # A duplicated terminal zero also appears in otherwise
                # explicit low-price coin offers.  Keep this interpretation
                # weaker than the canonical scale so family bounds or causal
                # same-time context must disambiguate it.  An unnamed seven-
                # digit Imam quote must retain its canonical /10 scale rather
                # than becoming ambiguous with an unrelated low-price family.
                values.append((raw // 100, 0.70))
        elif length == 4:
            values.extend(((raw * 10, 0.72), (raw * 100, 0.70)))
        elif length == 3:
            values.append((raw * 1000, 0.90))
            # A named low-price coin may use a one-decimal shorthand such as
            # `458` for `45.8`; the explicit commodity band makes that scale
            # deterministic. Unnamed prices retain the canonical x1000 scale.
            values.append((raw * 100, 0.78))
        elif length == 2:
            values.append((raw * 1000, 0.78))
        for value, score in values:
            if _GLOBAL_PRICE_LOW <= value <= _GLOBAL_PRICE_HIGH:
                key = (value, match.span(1))
                candidates[key] = max(candidates.get(key, 0.0), score)
    return sorted(
        ((value, score, span) for (value, span), score in candidates.items()),
        key=lambda item: (-item[1], item[0], item[2]),
    )


def _price(
    text: str,
    excluded_spans: Iterable[tuple[int, int]],
    commodity: str | None,
    price_context: Mapping[str, Sequence[int]] | None = None,
) -> tuple[int | None, list[tuple[int, int]]]:
    candidates = _price_candidates(text, excluded_spans, commodity=commodity)
    context_codes = (commodity,) if commodity is not None else tuple(_PRICE_BOUNDS)
    context_centers = {
        code: float(median(tuple(int(item) for item in prices)))
        for code in context_codes
        if price_context is not None
        and (prices := price_context.get(code, ()))
    }
    # A bare ``500``/``100`` in price position can be the tail of the current
    # quote. Reconstruct it only against causal same-book context.
    for match in _NUMBER.finditer(text):
        if _spans_overlap(match.span(1), excluded_spans):
            continue
        digits = re.sub(r"\D", "", match.group(1))
        raw = int(digits)
        missing_hundreds = re.fullmatch(
            r"(\d{2})[٬،,./](\d{3})",
            match.group(1),
        )
        if missing_hundreds is not None:
            visible = (
                int(missing_hundreds.group(1)) * 1000
                + int(missing_hundreds.group(2))
            )
            for code, center in context_centers.items():
                base = int(center // 100_000) * 100_000
                for value in (
                    base - 100_000 + visible,
                    base + visible,
                    base + 100_000 + visible,
                ):
                    low, high = _PRICE_BOUNDS[code]
                    if low <= value <= high:
                        candidates.append((value, 0.70, match.span(1)))
        if len(digits) == 5 and (commodity is None or commodity == "IMAM"):
            imam_center = context_centers.get("IMAM")
            if imam_center is not None and imam_center >= 150_000:
                other_near = any(
                    abs(raw - oc) / oc <= _CONTEXTUAL_PRICE_MAXIMUM_RELATIVE_DISTANCE
                    for ocode, oc in context_centers.items()
                    if ocode != "IMAM" and oc > 0
                )
                if not other_near:
                    restored = int(imam_center // 100_000) * 100_000 + raw
                    low, high = _PRICE_BOUNDS["IMAM"]
                    if low <= restored <= high and abs(restored - imam_center) / imam_center <= 0.05:
                        candidates.append((restored, 0.72, match.span(1)))
        if len(digits) not in {3, 4} or raw % 50:
            continue
        for code, center in context_centers.items():
            scale = 1000 if len(digits) == 3 else 10_000
            base = int(center // scale) * scale
            for value in (base - scale + raw, base + raw, base + scale + raw):
                low, high = _PRICE_BOUNDS[code]
                if low <= value <= high:
                    candidates.append((value, 0.74, match.span(1)))
    if commodity is not None:
        low, high = _PRICE_BOUNDS[commodity]
        candidates = [item for item in candidates if low <= item[0] <= high]
    if not candidates:
        return None, []
    contextual: list[tuple[float, float, int, tuple[int, int]]] = []
    for value, grammar_score, span in candidates:
        codes = (commodity,) if commodity is not None else tuple(_PRICE_BOUNDS)
        centers = [
            float(median(prices))
            for code in codes
            if price_context is not None
            and (prices := tuple(int(item) for item in price_context.get(code, ())))
        ]
        if not centers:
            continue
        distance = min(abs(value - center) / center for center in centers if center > 0)
        if distance <= _CONTEXTUAL_PRICE_MAXIMUM_RELATIVE_DISTANCE:
            contextual.append((distance, -grammar_score, value, span))
    if contextual:
        contextual.sort()
        best = contextual[0]
        # Different representations that normalize to the same value are not
        # ambiguous.  Otherwise require a useful temporal-distance margin.
        runner = next((item for item in contextual[1:] if item[2] != best[2]), None)
        if (
            runner is None
            or runner[0] - best[0] >= _CONTEXTUAL_PRICE_MINIMUM_RUNNER_MARGIN
        ):
            return best[2], [best[3]]
    winner, score, span = candidates[0]
    if len(candidates) > 1 and candidates[1][0] != winner and score - candidates[1][1] < 0.08:
        return None, []
    return winner, [span]


def _bare_quantity(
    text: str,
    excluded_spans: Iterable[tuple[int, int]],
) -> tuple[int | None, list[tuple[int, int]]]:
    candidates = [
        match
        for match in _SMALL_NUMBER.finditer(text)
        if not _spans_overlap(match.span(1), excluded_spans)
        and 1 <= int(match.group(1)) <= 100
    ]
    if len(candidates) != 1:
        return None, []
    match = candidates[0]
    return int(match.group(1)), [match.span(1)]


def _tehran_weekday(value: datetime | str | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    elif isinstance(value, datetime):
        parsed = value
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(_TEHRAN_TZ).weekday()


def coin_group_settlement_markers(text: str) -> tuple[bool, bool]:
    """Return explicit cash/tomorrow markers for old and current group syntax."""

    normalized = _text(text)
    explicit_tomorrow = bool(
        re.search(r"فردا|فردایی|اولین\s*روز\s*کاری", normalized)
        or re.search(
            r"(?:^|\s|\d|تا|عدد|دونه)[خف]\s*(?:ن\s*)?ف(?=\s|\d|[.،,:؛]|$)",
            normalized,
        )
    )
    explicit_cash = bool(
        re.search(
            r"نقدی|نقد|نفد|(?<![آ-ی])نق(?![آ-ی])|حاضر|(?:^|\s)ن(?=\s|\d|[.،,:؛]|$)",
            normalized,
        )
        or re.search(r"[خف]\s*ن(?=\s|\d|[.،,:؛]|$)", normalized)
    )
    return explicit_cash, explicit_tomorrow


def resolve_coin_group_settlement(
    text: str,
    *,
    published_at_utc: datetime | str | None = None,
) -> str:
    """Resolve 4-level settlement (CASH / TODAY / TOMORROW / DAY_AFTER_TOMORROW)."""

    normalized = _text(text)
    if re.search(r"پس\s*فردا|پسفردا", normalized):
        return "DAY_AFTER_TOMORROW"

    explicit_cash, explicit_tomorrow = coin_group_settlement_markers(normalized)
    weekday_match = _WEEKDAY_RE.search(normalized)
    if weekday_match is not None:
        token = weekday_match.group(1).replace(" ", "")
        target_wd = _WEEKDAY_TOKEN_TO_PY.get(token)
        post_wd = _tehran_weekday(published_at_utc)
        if target_wd is not None and post_wd is not None:
            if target_wd == post_wd:
                return "CASH" if explicit_cash else "TODAY"
            mapped = _CALENDAR_SETTLEMENT_MAP.get((post_wd, target_wd))
            if mapped is not None:
                return mapped
            delta = (target_wd - post_wd) % 7
            return "TOMORROW" if delta <= 1 else "DAY_AFTER_TOMORROW"
        return "TOMORROW"

    if explicit_tomorrow:
        return "TOMORROW"
    if explicit_cash:
        return "CASH"
    if re.search(r"امروز|حساب\s*(?:همین\s*)?الان", normalized):
        return "TODAY"
    return "TOMORROW"


def coin_group_settlement_conflict_reason(text: str, settlement: str) -> str | None:
    """Return a deterministic exclusion reason for an opposite stored book."""

    normalized = _text(text)
    if not normalized:
        return None
    label = str(settlement or "").strip().upper()
    if label not in {"CASH", "TODAY", "TOMORROW", "DAY_AFTER_TOMORROW"}:
        return None
    resolved = resolve_coin_group_settlement(normalized)
    if resolved == label:
        return None
    return (
        "SETTLEMENT_LABEL_CASH_BUT_TEXT_TOMORROW"
        if label == "CASH"
        else "SETTLEMENT_LABEL_TOMORROW_BUT_TEXT_CASH"
    )


def _dimensions(
    text: str,
    *,
    published_at_utc: datetime | str | None = None,
) -> tuple[str, str]:
    paper = bool(re.search(r"کاغذی|حواله|غیررسمی", text))
    settlement = resolve_coin_group_settlement(text, published_at_utc=published_at_utc)
    if paper:
        paper_settlement = "TOMORROW" if settlement in {"TOMORROW", "DAY_AFTER_TOMORROW"} else "TODAY"
        if "معکوس" in text:
            return "PAPER_REVERSE", paper_settlement
        if "شنا" in text:
            return "PAPER_SWIM", paper_settlement
        return "PAPER_NORMAL", paper_settlement
    return "PHYSICAL", settlement


def coin_group_offer_field_evidence(
    text: str,
    parsed: ParsedCoinGroupOffer,
    *,
    published_at_utc: datetime | str | None = None,
) -> dict[str, tuple[str, ...]]:
    """Return redacted, field-level provenance for one parsed offer."""

    normalized = _text(text)
    explicit_cash, explicit_tomorrow = coin_group_settlement_markers(normalized)
    has_day_after = parsed.settlement_term == "DAY_AFTER_TOMORROW"
    has_weekday = _WEEKDAY_RE.search(normalized) is not None
    if has_day_after:
        settlement_evidence = (
            "WEEKDAY_CALENDAR_DAY_AFTER_TOMORROW"
            if has_weekday
            else "EXPLICIT_DAY_AFTER_TOMORROW_MARKER"
        )
    elif parsed.settlement_term == "TODAY":
        settlement_evidence = "EXPLICIT_TODAY_MARKER"
    elif explicit_tomorrow or (parsed.settlement_term == "TOMORROW" and has_weekday):
        settlement_evidence = "WEEKDAY_CALENDAR_TOMORROW" if has_weekday else "EXPLICIT_TOMORROW_MARKER"
    elif explicit_cash:
        settlement_evidence = "EXPLICIT_CASH_MARKER"
    else:
        settlement_evidence = "DEFAULT_TOMORROW_BOOK"
    return {
        "event_type": ("COMPLETE_OFFER_GRAMMAR",),
        "instrument": (
            "EXPLICIT_COMMODITY_TOKEN"
            if parsed.commodity_code is not None
            else "TEMPORAL_RESOLUTION_REQUIRED",
        ),
        "side": ("EXPLICIT_SIDE_MARKER",),
        "price": ("MESSAGE_NUMERIC_GRAMMAR",),
        "quantity": ("MESSAGE_QUANTITY_GRAMMAR",),
        "settlement": (settlement_evidence,),
        "trade_form": ("MESSAGE_FORM_GRAMMAR",),
        "conditional": (
            f"CONDITION_SEVERITY_{parsed.condition_severity_score}"
            if parsed.is_conditional
            else "MESSAGE_CONDITION_GRAMMAR",
        ),
    }


def _offer_segments(value: str) -> list[str]:
    """Split repeated explicit quantity clauses without inventing terms."""

    normalized = _text(value)
    starts = [match.start() for match in _QUANTITY.finditer(normalized)]
    if len(starts) < 2:
        return [normalized]
    prefix = normalized[: starts[0]].strip()
    segments = [
        " ".join(part for part in (prefix, normalized[start:end]) if part).strip()
        for start, end in zip(starts, (*starts[1:], len(normalized)), strict=True)
    ]
    # A second quantity may describe a payment/lot condition inside one offer
    # (`100 تا نیم ... نهایت 2 تا حساب`).  Split only when every clause carries
    # its own side signal.
    return (
        segments
        if all(_side(segment) is not None for segment in segments)
        else [normalized]
    )


def _can_collapse_offer_lines(lines: Sequence[str]) -> bool:
    """Allow only one incomplete offer to span visual lines."""

    normalized = tuple(_text(line) for line in lines if _text(line))
    if len(normalized) < 2:
        return False
    side_lines = sum(_side(line) is not None for line in normalized)
    quantity_lines = sum(
        _explicit_quantity(
            line,
            [m.span() for m in _YEAR_TOKEN.finditer(line)],
        )[0]
        is not None
        for line in normalized
    )
    commodity_lines = sum(_commodity(line) is not None for line in normalized)
    return side_lines == 1 and quantity_lines <= 1 and commodity_lines <= 1


def parse_coin_group_offers(
    source: CoinGroupMessageInput,
    *,
    price_context: Mapping[str, Sequence[int]] | None = None,
    allow_single_account: bool = False,
) -> list[ParsedCoinGroupOffer]:
    """Parse only self-contained offer lines; unrelated text or Owner-ignored forms yield no fact."""

    if int(source.group_number) not in {1, 2}:
        raise ValueError("coin_group_number_unsupported")
    whole = _text(source.text)
    if (
        not whole
        or _NON_OFFER.search(whole)
        or (not allow_single_account and is_takht_single_account(whole))
        or _IGNORE_BAHAM_OR_SWAP.search(whole)
        or _IGNORE_PAST_REPORT_OR_INQUIRY.search(whole)
    ):
        return []
    lines = [item for item in str(source.text).splitlines() if _text(item)] or [whole]
    batches = [[segment for line in lines for segment in _offer_segments(line)]]
    if _can_collapse_offer_lines(lines):
        batches.append(_offer_segments(whole))
    for segments in batches:
        results: list[ParsedCoinGroupOffer] = []
        for text in segments:
            if (
                (not allow_single_account and is_takht_single_account(text))
                or _IGNORE_BAHAM_OR_SWAP.search(text)
                or _IGNORE_PAST_REPORT_OR_INQUIRY.search(text)
            ):
                continue
            commodity = _commodity(text)
            side = _side(text)
            year_spans = [match.span() for match in _YEAR_TOKEN.finditer(text)]
            year_spans.extend(
                match.span(1) for match in _LOW_DATE_FLOOR_TOKEN.finditer(text)
            )
            cond_spans = list(condition_exclusion_spans(text))
            quantity, quantity_spans = _explicit_quantity(
                text,
                (*year_spans, *cond_spans),
                price_context=price_context,
            )
            remaining_numbers = [
                match
                for match in _NUMBER.finditer(text)
                if not _spans_overlap(match.span(1), (*quantity_spans, *year_spans, *cond_spans))
            ]
            if commodity is not None and len(remaining_numbers) >= 2:
                year_spans.extend(
                    match.span(1)
                    for match in remaining_numbers
                    if re.sub(r"\D", "", match.group(1)) == "86"
                )
            # Exclude short 2-3 digit account/card numbers glued after a bank name ONLY when
            # another genuine multi-digit price token exists (`ملتی ۱۲۳`, not `ملت 247`).
            has_full_price = any(
                len(re.sub(r"\D", "", m.group(1))) >= 5 or bool(re.search(r"[٬،,./]", m.group(1)))
                for m in remaining_numbers
            )
            if has_full_price:
                for bm in re.finditer(r"(?:ملتی|ملت|ملی|تجارت|سامان|صادرات)\s*(\d{2,4})(?!\d|[٬،,./])", text):
                    cond_spans.append(bm.span(1))
            price, price_spans = _price(
                text,
                (*quantity_spans, *year_spans, *cond_spans),
                commodity,
                price_context,
            )
            if quantity is None and price is not None:
                quantity, quantity_spans = _bare_quantity(
                    text,
                    (*year_spans, *price_spans, *cond_spans),
                )
            if side is None or quantity is None or price is None:
                continue
            trade_form, settlement = _dimensions(
                text,
                published_at_utc=source.published_at_utc,
            )
            is_conditional, severity_score, _cond_tags = score_offer_condition_severity(
                text,
                event_time_utc=source.published_at_utc,
                settlement_term=settlement,
                trade_form=trade_form,
            )
            quality_state = "ELIGIBLE" if commodity is not None else "PENDING_REVIEW"
            reason = (
                "UNNAMED_COMMODITY_REQUIRES_POINT_IN_TIME_PRICE_RESOLUTION"
                if commodity is None
                else "EXPLICIT_COMMODITY_PARSED_WITH_COMPLETE_REQUIRED_FIELDS"
            )
            results.append(
                ParsedCoinGroupOffer(
                    commodity_code=commodity,
                    price_project_thousand_toman=price,
                    quantity=quantity,
                    side=side,
                    settlement_term=settlement,
                    trade_form=trade_form,
                    is_conditional=is_conditional,
                    quality_state=quality_state,
                    resolution_reason=reason,
                    condition_severity_score=severity_score,
                )
            )
        if results:
            # Owner Rule R14: two-sided buy+sell offers in one post must be ignored.
            if len(results) >= 2 and {item.side for item in results} == {"BUY", "SELL"}:
                return []
            if len(results) == 1 and len(lines) > 1:
                only = results[0]
                is_cond_w, sev_w, _ = score_offer_condition_severity(
                    whole,
                    event_time_utc=source.published_at_utc,
                    settlement_term=only.settlement_term,
                    trade_form=only.trade_form,
                )
                if sev_w > only.condition_severity_score or (is_cond_w and not only.is_conditional):
                    results = [
                        ParsedCoinGroupOffer(
                            commodity_code=only.commodity_code,
                            price_project_thousand_toman=only.price_project_thousand_toman,
                            quantity=only.quantity,
                            side=only.side,
                            settlement_term=only.settlement_term,
                            trade_form=only.trade_form,
                            is_conditional=only.is_conditional or is_cond_w,
                            quality_state=only.quality_state,
                            resolution_reason=only.resolution_reason,
                            condition_severity_score=max(only.condition_severity_score, sev_w),
                        )
                    ]
            return results
    return []


def coin_group_offer_observations(source: CoinGroupMessageInput) -> list[MarketObservation]:
    """Project parsed offer facts; unresolved products remain non-eligible."""

    published = normalize_utc(source.published_at_utc, field_name="coin_group_published_at_utc")
    available = normalize_utc(source.available_at_utc, field_name="coin_group_available_at_utc")
    if available < published:
        raise ValueError("coin_group_available_before_published")
    observations: list[MarketObservation] = []
    for index, parsed in enumerate(parse_coin_group_offers(source)):
        commodity = parsed.commodity_code or "UNRESOLVED"
        observations.append(
            MarketObservation(
                event_key=derive_event_key(
                    "coin-group-offer-v1",
                    source.group_number,
                    source.source_event_id,
                    index,
                ),
                source_code=f"GROUP_{int(source.group_number)}",
                source_family="GROUP",
                event_time_utc=published,
                available_at_utc=available,
                instrument="COIN_" + commodity,
                market_label="GROUP_COIN_" + commodity,
                settlement_term=parsed.settlement_term,
                trade_form=parsed.trade_form,
                event_type="OFFER",
                side=parsed.side,
                price=Decimal(parsed.price_project_thousand_toman),
                price_unit="PROJECT_THOUSAND_TOMAN",
                currency="TOMAN",
                quantity=parsed.quantity,
                quantity_unit="COIN_COUNT",
                parse_confidence=0.96 if parsed.commodity_code else 0.72,
                parser_version=COIN_GROUP_PARSER_VERSION,
                quality_state=parsed.quality_state,
                quality_policy_version="coin-group-first-pass-v1",
                is_conditional=parsed.is_conditional,
                attributes={
                    "group_number": int(source.group_number),
                    "commodity_resolution": "EXPLICIT" if parsed.commodity_code else "UNRESOLVED",
                    "resolution_reason": parsed.resolution_reason,
                    "condition_severity_score": parsed.condition_severity_score,
                    "field_evidence": coin_group_offer_field_evidence(
                        source.text,
                        parsed,
                        published_at_utc=source.published_at_utc,
                    ),
                },
            )
        )
    return observations
