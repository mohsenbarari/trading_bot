"""Unified conversational + standard Persian coin offer parser service.

Single source of truth for Telegram Bot, WebApp (`POST /api/offers/parse`), and
any future input surface (e.g. voice transcript).

Key product rules enforced here:
- When settlement is omitted and a message matches both standard and
  conversational syntax, conversational precedence wins -> ``tomorrow``.
- Explicit cash markers (``نقد`` / ``نقدی`` / ``امروز`` / ``امروزی`` / ``حاضر`` /
  ``خ ن`` / ``ف ن`` / ``خن`` / ``فن`` / ``نق``) yield ``cash``.
- Explicit day-after-tomorrow markers (``خ پف`` / ``ف پف`` / ``خ پس`` / ``ف پس`` /
  ``پف`` / ``پس`` / ``پس فردا`` / ``پسفردا``) yield ``day_after_tomorrow``.
- Explicit weekdays (``شنبه..پنج‌شنبه``, ``1..5 شنبه``, ``شنیه``) resolve using
  ``coin_groups._CALENDAR_SETTLEMENT_MAP`` (Tehran calendar, Fri closed, Thu
  semi-holiday).
- Lotting:
  - Explicit manual lot sizes -> respected, ``auto_floating_lots=False``
    (instant trade, no owner approval).
  - Explicit whole-only keywords (``یکجا`` / ``یجا`` / ...) OR ``pack_hint`` OR
    ``quantity == 1`` -> ``is_wholesale=True, lot_sizes=None, auto_floating_lots=False``.
  - Neither -> ``compute_floating_lot_sizes(qty, qty)`` (20% floor),
    ``auto_floating_lots=True`` (partial lot requires owner approval + re-lots).
- Single offer per message, digits only (Persian/Arabic/English + half-thousand
  shorthands like ``255/5``, ``255.5``, ``255/500``, ``255 و نیم``).
- Progressive slot-filling: when an ingress candidate has >=2 strong signals
  and misses exactly one core field, return ``status="INCOMPLETE"`` with
  ``partial_draft``, ``missing_field``, and a concise Persian prompt.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import re
from typing import Any, Callable, Coroutine, Mapping, Optional
from zoneinfo import ZoneInfo

from core.enums import SettlementType
from core.market_intelligence.coin_groups import (
    _CALENDAR_SETTLEMENT_MAP,
    _WEEKDAY_RE,
    _WEEKDAY_TOKEN_TO_PY,
)
from core.market_intelligence.coin_offer_conditions import (
    condition_exclusion_spans,
    extract_offer_conditions,
    has_whole_only_quantity_restriction,
    normalize_offer_text,
    score_offer_condition_severity,
)
from core.pack_commodities import PACK_OFFER_SHAPE_ERROR, PACK_QUANTITY
from core.services.trade_service import (
    compute_floating_lot_sizes,
    normalize_offer_price_input,
    validate_price,
)
from core.trading_settings import get_trading_settings


_TEHRAN_TZ = ZoneInfo("Asia/Tehran")
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_ARABIC_LETTERS = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک"})
_ARABIC_DIACRITICS_RE = re.compile(r"[\u064b-\u065f\u0670]")

_MAX_OFFER_TEXT_LENGTH = 400
_MAX_NOTES_LENGTH = 200
_COIN_YEARS = frozenset({"80", "86", "403", "404", "1403", "1404"})
_YEAR_PHRASE_RE = re.compile(
    r"(?:بالا(?:ی)?\s*80|زیر\s*80|(?:سال|مدل|ضرب)\s*(?:80|86|403|404|1403|1404)|"
    r"(?<!\d)(?:403|404|1403|1404)(?!\d))"
)

_CANCEL_WORDS = frozenset({"نشد", "لغو", "انصراف", "کنسل"})
_URL_OR_MENTION_RE = re.compile(r"https?://|t\.me/|@[A-Za-z0-9_]{3,}|www\.", re.I)
_QUESTION_RE = re.compile(r"[؟?]")
_PHONE_OR_CARD_RE = re.compile(r"(?<!\d)(?:09\d{9}|\d{11,16})(?!\d)")
_CLOCK_HMS_RE = re.compile(r"(?<!\d)\d{1,2}:\d{2}:\d{2}(?!\d)")
_BULLION_RE = re.compile(
    r"(?<![آ-ی])(?:آبشده|ابشده|مثقال|دلار|هرات|درهم|اونس)(?![آ-ی])|(?<!یک\s)(?<!1\s)(?<![آ-ی])گرم(?!ی)(?![آ-ی])"
)
_COMPLETION_CHAT_RE = re.compile(
    r"(?<![آ-ی])(?:برکت|مع\s*شد|معامله\s*شد|خریدم|فروختم|برداشتم|دادم|"
    r"قبول(?:ه)?|اوکی(?:ه)?|حله|برای\s+من|مال\s+من|واسه\s+من|میتونم|می\s*تونم)(?![آ-ی])|"
    r"(?<![آ-ی0-9])ب(?![آ-ی0-9])"
)
_SWAP_OR_BAHAM_MULTI_RE = re.compile(r"یا\s*تعویض\s*با|تعویض\s*(?:با|سال)|تفاوت\s*سال")
_MULTI_OFFER_CONNECTOR_RE = re.compile(r"می\s*دم.*می\s*گیرم|می\s*گیرم.*می\s*دم")

# Glued token separation helpers (order matters!)
_GLUED_UNIT_BEFORE_WORD_RE = re.compile(r"(\d\s*(?:تا|عدد|دونه|دانه))(?=[آ-ی])")
_GLUED_NUM_BEFORE_UNIT_RE = re.compile(r"(\d)(?=(?:تا|عدد|دونه|دانه)(?:[^آ-ی]|$|[آ-ی]))")
_GLUED_QTY_SIDE_RE = re.compile(r"(?<![آ-ی])(\d{1,3})\s*ت\s*([خف])(?![آ-ی])")
_GLUED_PREFIX_COMPACT_RE = re.compile(
    r"(?<![آ-ی])([خف])(نقدی|نقد|فردایی|فردا|امروزی|امروز|حاضر|پسفردایی|پسفردا|پف|پس|ف|ن)(?![آ-ی])"
)
_GLUED_FULLWORD_PREFIX_RE = re.compile(
    r"(?<![آ-ی])(خرید|فروش)(نقدی|نقد|فردایی|فردا|امروزی|امروز|حاضر|پسفردایی|پسفردا|پف|پس)(?![آ-ی])"
)
_GLUED_SIDE_BEFORE_NUM_RE = re.compile(r"(?<![آ-ی])([خف])(?=\d)")
_GLUED_NUM_BEFORE_SIDE_RE = re.compile(r"(\d)(?=[خف](?![آ-ی]))")
_GLUED_COMMODITY_BEFORE_NUM_RE = re.compile(
    r"(امام|امامی|تمام|بهار|آزادی|ازادی|نیم|ربع|رب|گرمی|پایین|پاین|پک|نقدی|نقد|فردایی|فردا)(?=\d)"
)
_GLUED_NUM_BEFORE_COMMODITY_RE = re.compile(
    r"(\d)(?=(?:امام|امامی|تمام|بهار|آزادی|ازادی|نیم|ربع|رب|گرمی|پایین|پاین|پک)(?![آ-ی]))"
)
_GLUED_SHORT_QTY_SIDE_PREFIX_RE = re.compile(r"(?<![آ-ی])(\d{1,3})\s*تا\s*د([خف])(?![آ-ی])")
_GLUED_TYPO_WEEKDAY_RE = re.compile(r"(?<![آ-ی])شنیه(?![آ-ی])")
_GLUED_TYPO_QUARTER_RE = re.compile(r"(?<![آ-ی])ریع(?![آ-ی])")

# Explicit settlement markers (after glued separation!)
_IMPOSSIBLE_SETTLEMENT_COMBO_RE = re.compile(r"(?<![آ-ی])[خف]\s*(?:ن\s*ف|ف\s*ن)(?![آ-ی])")
_DAY_AFTER_PATTERNS = (
    # Longest full forms first so `ف پس فردا` claims the whole phrase instead of
    # claiming `ف پس` and leaving `فردا` to look like a conflicting tomorrow token!
    re.compile(r"(?<![آ-ی])[خف]\s*پس\s*(?:فردایی|فردا)(?![آ-ی])"),
    re.compile(r"(?<![آ-ی])پس\s*(?:فردایی|فردا)(?![آ-ی])"),
    re.compile(r"(?<![آ-ی])[خف]\s*پسفردا(?:یی)?(?![آ-ی])"),
    re.compile(r"(?<![آ-ی])پسفردا(?:یی)?(?![آ-ی])"),
    re.compile(r"(?<![آ-ی])[خف]\s*پ\s*ف(?![آ-ی])"),
    re.compile(r"(?<![آ-ی])[خف]\s*پ\s*س(?![آ-ی])"),
    re.compile(r"(?<![آ-ی])پف(?![آ-ی])"),
    re.compile(r"(?<![آ-ی])پس(?![آ-ی])"),
)
_CASH_PATTERNS = (
    re.compile(r"(?<![آ-ی])[خف]\s*ن(?![آ-ی])"),
    re.compile(r"(?<![آ-ی])(?:نقدی|نقد|نق|امروزی|امروز|حاضر)(?![آ-ی])"),
    re.compile(r"(?<![آ-ی])ن(?![آ-ی])"),
)
_TOMORROW_PATTERNS = (
    re.compile(r"(?<![آ-ی])[خف]\s*ف(?![آ-ی])"),
    re.compile(r"(?<![آ-ی])(?:فردایی|فردا|حواله)(?![آ-ی])"),
)
_SIDE_PAIR_PATTERNS = (
    (re.compile(r"(?<![آ-ی])خ\s*(?:پ\s*ف|پ\s*س|ف|ن)(?![آ-ی])"), "buy"),
    (re.compile(r"(?<![آ-ی])ف\s*(?:پ\s*ف|پ\s*س|ف|ن)(?![آ-ی])"), "sell"),
    (re.compile(r"(?<![آ-ی])(?:خرید|خریدارم|خریدار)(?![آ-ی])"), "buy"),
    (re.compile(r"(?<![آ-ی])(?:فروش|فروشندم|فروشنده)(?![آ-ی])"), "sell"),
    (re.compile(r"(?<![آ-ی])خ(?![آ-ی])"), "buy"),
    (re.compile(r"(?<![آ-ی])ف(?![آ-ی])"), "sell"),
)

# Commodity keywords (conversational + canonical)
_PACK_RE = re.compile(r"(?<![آ-ی])پک(?![آ-ی])")
_PACK_PHYSICAL_SPEC_RE = re.compile(
    r"(?:بانکی[؛،,.\s]+پک|پک[؛،,.\s]+بانکی|وکیوم[؛،,.\s]+پک|پک[؛،,.\s]+وکیوم|به\s+شرط[^:]*پک)"
)
_RESIDUAL_CONDITION_PHRASES_RE = re.compile(
    r"(?:بدون\s*چونه|شب\s*حساب|شب\s*ح|ش\s*ح|ح\s*درشت|ح\s*درش|تکح|"
    r"حساب\s*به\s*حساب|ملت\s*به\s*ملت|فیش\s*خوب|فیش\s*زود|فیش\s*تا\s*\d+|"
    r"تک\s*حساب|اول\s*وقت|توحساب|کیشیک|کشیک|نقد\s*ی|برای|تایجا|یجا)"
)
_TA_PA_ALIAS_RE = re.compile(r"(?<![آ-ی])ت\s*\.?\s*پ(?![آ-ی.])")
_LOW_DATE_MARKER_RE = re.compile(r"(?<![آ-ی.])پ(?![آ-ی])")
_LOW_DATE_PHRASE_RE = re.compile(r"(?<![آ-ی])(?:تاریخ\s*پایین|تاریخ\s*پاین|سال\s*پایین|پایین|پاین)(?![آ-ی])")
_WHOLE_ONLY_CLEAN_RE = re.compile(r"(?<![آ-ی])(?:یک\s*جا|یکجا|یه\s*جا|ی\s*جا|یه\s*ج|ی\s*ج|یجا|همه\s*با\s*هم|با\s*هم|باهم|کلش|کلا)(?![آ-ی])")
_CONVERSATIONAL_COMMODITY_RE = re.compile(
    r"(?<![آ-ی])(?:تمام\s*امام|سکه\s*امام|امامی|امام|تمام|طرح\s*جدید|"
    r"بهار\s*آزادی|بهار\s*ازادی|طرح\s*قدیم|بهار|آزادی|ازادی|قدیم|"
    r"نیم\s*بهار|نیم\s*تاریخ\s*پایین|نیم\s*پایین|نیم\s*پاین|نیم|"
    r"ربع\s*بهار|ربع\s*تاریخ\s*پایین|ربع\s*پایین|ربع\s*پاین|ربع|رب|"
    r"یک\s*گرمی|۱\s*گرمی|گرمی|پک)(?![آ-ی])"
)

# Price patterns
_COMMA_PRICE_RE = re.compile(r"(?<!\d)(\d{2,3}[,٬،]\d{3})(?!\d)")
_HALF_THOUSAND_TEXT_RE = re.compile(r"(?<!\d)(\d{2,3})\s*و\s*نیم(?![آ-ی])")
_HALF_THOUSAND_SEP_RE = re.compile(r"(?<!\d)(\d{2,3})[/.,،٫](\d{1,3})(?!\d)")
_FULL_PRICE_RE = re.compile(r"(?<!\d)(\d{5,6})(?!\d)")
_FOUR_DIGIT_RE = re.compile(r"(?<!\d)(\d{4})(?!\d)")
_SMALL_NUM_RE = re.compile(r"(?<!\d)(\d{1,3})(?!\d)")
_QTY_UNIT_RE = re.compile(r"(?<!\d)(\d{1,3})\s*(?:تا|عدد|دونه|دانه)(?![آ-ی])")
_ONE_QTY_WORD_RE = re.compile(r"(?<![آ-ی])(?:یدونه|یه\s*دونه|یکی)(?![آ-ی])")

# Non-condition core tokens allowed to disappear silently when extracting notes
_CORE_NOISE_WORDS = frozenset(
    {
        "خ", "ف", "ن", "پ", "تا", "عدد", "دونه", "دانه", "خرید", "فروش",
        "خریدار", "خریدارم", "فروشنده", "فروشندم", "نقد", "نقدی", "نق",
        "امروز", "امروزی", "حاضر", "فردا", "فردایی", "پس", "پف", "پسفردا",
        "پسفردایی", "حواله", "فی", "قیمت", "سکه", "امام", "امامی", "تمام",
        "طرح", "جدید", "قدیم", "بهار", "آزادی", "ازادی", "نیم", "ربع", "رب",
        "گرمی", "یک", "تاریخ", "پایین", "پاین", "پک", "بالا", "بالای", "زیر",
        "سال", "مدل", "ضرب", "و", "به", "از", "در", "با", "فقط", "میخوام",
        "میخواهم", "شنبه", "یکشنبه", "دوشنبه", "چهارشنبه", "پنجشنبه",
        "جمعه", "سه", "چهار", "پنج", "دو", "تومان", "تومن", "هزار", "پله",
    }
)


@dataclass(frozen=True, slots=True)
class IngressDecision:
    is_candidate: bool
    reason: str


@dataclass(frozen=True, slots=True)
class UnifiedParseOutcome:
    status: str  # "COMPLETE" | "INCOMPLETE" | "NOT_OFFER" | "ERROR"
    offer: Any | None = None
    partial_draft: Optional[dict[str, Any]] = None
    missing_field: Optional[str] = None
    prompt: Optional[str] = None
    error: Optional[str] = None
    parse_mode: str = "conversational"


def _clean_text(text: str) -> str:
    value = str(text or "").translate(_DIGITS).translate(_ARABIC_LETTERS)
    value = _ARABIC_DIACRITICS_RE.sub("", value)
    # Preserve solid compact day-after-tomorrow tokens across ZWNJ cleanup,
    # without collapsing `ت پ ف ف` or `ت پ` into `پف`.
    value = re.sub(r"(?<!ت\s)(?<!ت)پ\u200cف", "پف", value)
    value = re.sub(r"(?<!ت\s)(?<!ت)پ\u200cس", "پس", value)
    value = re.sub(r"پس\u200cفردا(یی)?", r"پس فردا\1", value)
    value = value.replace("\u200c", " ").replace("\u200f", " ").replace("\u200e", " ")
    value = value.replace("\u2066", " ").replace("\u2067", " ").replace("\u2069", " ")
    value = _GLUED_TYPO_WEEKDAY_RE.sub("شنبه", value)
    value = _GLUED_TYPO_QUARTER_RE.sub("ربع", value)
    value = re.sub(r"(?<![آ-ی])نقد\s+ی(?![آ-ی])", "نقدی", value)
    value = re.sub(r"(\d\s*تا)(یجا|یکجا)", r"\1 \2", value)
    return re.sub(r"[ \t]+", " ", value).strip()


def _separate_glued_tokens(text: str) -> str:
    """Insert spaces at unambiguous glued coin-group boundaries."""
    s = _clean_text(text)
    s = s.replace("\n", " ")
    # Normalize `۵تادخ` / `۵۰تادف` typo shapes seen in real groups (`د` before `خ/ف`)
    s = _GLUED_SHORT_QTY_SIDE_PREFIX_RE.sub(r"\1 تا \2", s)
    s = _GLUED_QTY_SIDE_RE.sub(r"\1 تا \2", s)
    s = _GLUED_FULLWORD_PREFIX_RE.sub(r"\1 \2", s)
    s = _GLUED_PREFIX_COMPACT_RE.sub(r"\1 \2", s)
    s = _GLUED_NUM_BEFORE_UNIT_RE.sub(r"\1 ", s)
    s = _GLUED_UNIT_BEFORE_WORD_RE.sub(r"\1 ", s)
    s = _GLUED_COMMODITY_BEFORE_NUM_RE.sub(r"\1 ", s)
    s = _GLUED_NUM_BEFORE_COMMODITY_RE.sub(r"\1 ", s)
    # Only split side letter touching digits when not part of a word
    s = _GLUED_SIDE_BEFORE_NUM_RE.sub(r"\1 ", s)
    s = _GLUED_NUM_BEFORE_SIDE_RE.sub(r"\1 ", s)
    return re.sub(r"\s+", " ", s).strip()


def _mask_spans(text: str, spans: list[tuple[int, int]] | tuple[tuple[int, int], ...]) -> str:
    if not spans:
        return text
    chars = list(text)
    for start, end in spans:
        for i in range(max(0, start), min(len(chars), end)):
            chars[i] = " "
    return re.sub(r"\s+", " ", "".join(chars)).strip()


def _blank_spans_keep_len(text: str, spans: list[tuple[int, int]] | tuple[tuple[int, int], ...]) -> str:
    if not spans:
        return text
    chars = list(text)
    for start, end in spans:
        for i in range(max(0, start), min(len(chars), end)):
            chars[i] = " "
    return "".join(chars)


def _strip_condition_and_year_digits(text: str) -> str:
    """Remove numeric clauses belonging to conditions, weekdays, or coin years before scanning numbers."""
    spans = list(condition_exclusion_spans(text))
    for m in _YEAR_PHRASE_RE.finditer(text):
        spans.append(m.span())
    for m in _WEEKDAY_RE.finditer(text):
        spans.append(m.span())
    # Also strip bare `تا <hour>` clock deadlines and `حساب <500>`
    for m in re.finditer(r"تا\s*(?:ساعت\s*|راس\s*)?\d{1,2}(?::\d{2})?(?=\s*(?:صبح|ظهر|عصر|شب|فیش|پول|واریز|تسویه|$))", text):
        spans.append(m.span())
    return _mask_spans(text, spans)


def _extract_prices_from_masked(masked_text: str) -> tuple[list[tuple[int, tuple[int, int], str]], list[tuple[int, tuple[int, int], str]]]:
    """Return (full_or_decimal_prices, short_prices) as lists of (value, span, raw)."""
    used_spans: list[tuple[int, int]] = []

    def _overlaps(span: tuple[int, int]) -> bool:
        return any(span[0] < b and a < span[1] for a, b in used_spans)

    strong_prices: list[tuple[int, tuple[int, int], str]] = []

    # 1) Comma-separated thousands: 255,000 -> 255000
    for m in _COMMA_PRICE_RE.finditer(masked_text):
        if _overlaps(m.span()):
            continue
        raw = m.group(1)
        val = int(re.sub(r"[,٬،]", "", raw))
        ok, _ = validate_price(str(val))
        if ok:
            strong_prices.append((val, m.span(), raw))
            used_spans.append(m.span())

    # 2) Half-thousand Persian phrase: `255 و نیم` -> 255500
    for m in _HALF_THOUSAND_TEXT_RE.finditer(masked_text):
        if _overlaps(m.span()):
            continue
        whole = int(m.group(1))
        if 10 <= whole <= 999:
            val = whole * 1_000 + 500
            strong_prices.append((val, m.span(), m.group(0)))
            used_spans.append(m.span())

    # 3) Separator price: `255/5` -> 255500, `255/500` -> 255500, `255.25` -> 255250
    for m in _HALF_THOUSAND_SEP_RE.finditer(masked_text):
        if _overlaps(m.span()):
            continue
        whole_s, frac_s = m.group(1), m.group(2)
        whole = int(whole_s)
        if not (10 <= whole <= 999):
            continue
        if len(frac_s) == 1:
            frac = int(frac_s) * 100
        elif len(frac_s) == 2:
            frac = int(frac_s) * 10
        else:
            frac = int(frac_s)
        val = whole * 1_000 + frac
        if validate_price(str(val))[0]:
            strong_prices.append((val, m.span(), m.group(0)))
            used_spans.append(m.span())

    # 4) Canonical 5-6 digit prices
    for m in _FULL_PRICE_RE.finditer(masked_text):
        if _overlaps(m.span()):
            continue
        val = int(m.group(1))
        if validate_price(str(val))[0]:
            strong_prices.append((val, m.span(), m.group(1)))
            used_spans.append(m.span())

    # 5) Short 2-3 digit prices (x1000) — only considered valid candidates if >= 10
    short_prices: list[tuple[int, tuple[int, int], str]] = []
    qty_spans = [m.span(1) for m in _QTY_UNIT_RE.finditer(masked_text)]
    for m in _SMALL_NUM_RE.finditer(masked_text):
        sp = m.span()
        if _overlaps(sp) or any(sp[0] < b and a < sp[1] for a, b in qty_spans):
            continue
        raw = m.group(1)
        if raw in _COIN_YEARS:
            continue
        if len(raw) not in (2, 3):
            continue
        norm_val, err = normalize_offer_price_input(raw)
        if not err and norm_val is not None:
            short_prices.append((norm_val, sp, raw))

    return strong_prices, short_prices


def _extract_sides(text: str) -> tuple[list[str], list[tuple[int, int]]]:
    matches: list[tuple[int, int, str]] = []
    for pat, side in _SIDE_PAIR_PATTERNS:
        for m in pat.finditer(text):
            sp = m.span()
            if any(sp[0] < b and a < sp[1] for a, b, _ in matches):
                continue
            matches.append((sp[0], sp[1], side))
    matches.sort(key=lambda item: item[0])
    sides = [s for _, _, s in matches]
    spans = [(a, b) for a, b, _ in matches]
    return sides, spans


def _extract_settlement_with_weekday(
    text: str,
    *,
    now_utc: datetime,
) -> tuple[Optional[str], bool, Optional[str], list[tuple[int, int]]]:
    """Return (settlement_value_or_None, explicit_flag, error_message, matched_spans)."""
    if _IMPOSSIBLE_SETTLEMENT_COMBO_RE.search(text):
        return None, True, "❌ نشانگرهای تسویه متناقض در لفظ وجود دارد", []

    # Protect `ت پ` / `ت.پ` alias before scanning settlement tokens
    ta_pa_spans = [m.span() for m in _TA_PA_ALIAS_RE.finditer(text)]
    scan = _blank_spans_keep_len(text, ta_pa_spans)

    matched_families: set[str] = set()
    matched_spans: list[tuple[int, int]] = []
    used_spans: list[tuple[int, int]] = []

    def _claim(span: tuple[int, int], family: str) -> None:
        matched_families.add(family)
        matched_spans.append(span)
        used_spans.append(span)

    # 1) Day-after-tomorrow first (mask so `پف`/`پس` don't also match `ف`)
    for pat in _DAY_AFTER_PATTERNS:
        for m in pat.finditer(scan):
            sp = m.span()
            if not any(sp[0] < b and a < sp[1] for a, b in used_spans):
                _claim(sp, SettlementType.DAY_AFTER_TOMORROW.value)
    scan_after_dat = _blank_spans_keep_len(scan, used_spans)

    # 2) Weekday settlement
    wd_match = _WEEKDAY_RE.search(scan_after_dat)
    if wd_match:
        token = re.sub(r"\s+", "", wd_match.group(1))
        target_py = _WEEKDAY_TOKEN_TO_PY.get(token)
        if target_py is not None:
            today_py = now_utc.astimezone(_TEHRAN_TZ).weekday()
            if target_py == today_py:
                _claim(wd_match.span(), SettlementType.CASH.value)
            else:
                mapped = _CALENDAR_SETTLEMENT_MAP.get((today_py, target_py))
                if mapped == "TOMORROW":
                    _claim(wd_match.span(), SettlementType.TOMORROW.value)
                elif mapped == "DAY_AFTER_TOMORROW":
                    _claim(wd_match.span(), SettlementType.DAY_AFTER_TOMORROW.value)
                else:
                    return None, True, "❌ تسویه فقط برای نقدی، فردایی و پس‌فردایی پشتیبانی می‌شود.", [wd_match.span()]

    # 3) Cash markers
    scan_after_wd = _blank_spans_keep_len(scan_after_dat, used_spans)
    for pat in _CASH_PATTERNS:
        for m in pat.finditer(scan_after_wd):
            sp = m.span()
            if not any(sp[0] < b and a < sp[1] for a, b in used_spans):
                _claim(sp, SettlementType.CASH.value)

    # 4) Tomorrow markers
    scan_after_cash = _blank_spans_keep_len(scan_after_wd, used_spans)
    for pat in _TOMORROW_PATTERNS:
        for m in pat.finditer(scan_after_cash):
            sp = m.span()
            if not any(sp[0] < b and a < sp[1] for a, b in used_spans):
                _claim(sp, SettlementType.TOMORROW.value)

    if len(matched_families) > 1:
        return None, True, "❌ نشانگرهای تسویه متناقض در لفظ وجود دارد", matched_spans
    if len(matched_families) == 1:
        return next(iter(matched_families)), True, None, matched_spans
    # Omitted -> conversational precedence wins -> TOMORROW
    return SettlementType.TOMORROW.value, False, None, []


def _is_multi_offer(raw_text: str, masked_text: str, strong_prices: list[tuple[int, tuple[int, int], str]]) -> bool:
    distinct_strong = {val for val, _, _ in strong_prices}
    if len(distinct_strong) >= 2:
        return True
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if len(lines) >= 2:
        offer_lines = 0
        for line in lines:
            l_sep = _separate_glued_tokens(line)
            l_mask = _strip_condition_and_year_digits(l_sep)
            lp_strong, lp_short = _extract_prices_from_masked(l_mask)
            lsides, _ = _extract_sides(l_sep)
            lqty = bool(_QTY_UNIT_RE.search(l_mask))
            if (lp_strong or (lp_short and (lsides or lqty))) and (lsides or lqty):
                offer_lines += 1
        if offer_lines >= 2:
            return True
    if _SWAP_OR_BAHAM_MULTI_RE.search(masked_text) or _MULTI_OFFER_CONNECTOR_RE.search(masked_text):
        return True
    return False


def classify_text_offer_ingress(text: str) -> IngressDecision:
    """Fast deterministic anti-noise pre-filter for Telegram Bot chat.

    Only admits complete offers or incomplete offers with >=2 strong offer
    signals (never greetings, questions, URLs, phones, completed trades,
    bullion quotes, or single-token fragments).
    """
    raw = str(text or "").strip()
    if not raw or len(raw) > _MAX_OFFER_TEXT_LENGTH:
        return IngressDecision(False, "empty_or_too_long")
    cleaned = _clean_text(raw)
    if not cleaned:
        return IngressDecision(False, "empty")
    if cleaned in _CANCEL_WORDS or cleaned.startswith("/"):
        return IngressDecision(False, "command")
    if _URL_OR_MENTION_RE.search(cleaned):
        return IngressDecision(False, "url_or_mention")
    if _QUESTION_RE.search(cleaned):
        return IngressDecision(False, "question")
    if _PHONE_OR_CARD_RE.search(cleaned) or _CLOCK_HMS_RE.search(cleaned):
        return IngressDecision(False, "phone_card_or_timestamp")

    offer_part = cleaned.split(":", 1)[0].strip()
    if _BULLION_RE.search(offer_part):
        return IngressDecision(False, "bullion")
    if _COMPLETION_CHAT_RE.search(offer_part):
        return IngressDecision(False, "completion_or_chat")

    sep = _separate_glued_tokens(offer_part)
    masked = _strip_condition_and_year_digits(sep)

    sides, _ = _extract_sides(sep)
    strong_prices, short_prices = _extract_prices_from_masked(masked)
    has_side = bool(sides)
    has_qty = bool(_QTY_UNIT_RE.search(masked)) or bool(_ONE_QTY_WORD_RE.search(sep))
    has_commodity = bool(_CONVERSATIONAL_COMMODITY_RE.search(sep))
    has_pack = bool(_PACK_RE.search(sep))
    has_price = bool(strong_prices) or (
        bool(short_prices)
        and (has_side or has_commodity)
    )

    if has_price and (has_side or has_qty or has_commodity):
        return IngressDecision(True, "price_plus_signal")
    if has_side and has_qty and has_commodity:
        return IngressDecision(True, "side_qty_commodity_missing_price")
    if has_pack and (has_price or has_side):
        return IngressDecision(True, "pack_candidate")
    return IngressDecision(False, "insufficient_signals")


def _settlement_label_fa(value: str | None) -> str:
    if value == SettlementType.CASH.value:
        return "نقدی"
    if value == SettlementType.DAY_AFTER_TOMORROW.value:
        return "پس‌فردایی"
    return "فردایی"


def _format_partial_prompt(draft: Mapping[str, Any], missing_field: str) -> str:
    parts: list[str] = []
    if draft.get("trade_type") == "buy":
        parts.append("خرید")
    elif draft.get("trade_type") == "sell":
        parts.append("فروش")
    if draft.get("commodity_name"):
        parts.append(str(draft["commodity_name"]))
    elif draft.get("pack_hint"):
        parts.append("پک")
    elif draft.get("low_date_hint"):
        parts.append("تاریخ پایین")
    if draft.get("quantity"):
        parts.append(f"{int(draft['quantity'])} عدد")
    if draft.get("settlement_type"):
        parts.append(_settlement_label_fa(str(draft["settlement_type"])))
    if draft.get("price"):
        parts.append(f"{int(draft['price']):,}")
    summary = " · ".join(parts)
    ask_map = {
        "quantity": "لطفاً تعداد را وارد کنید (مثال: 10 یا 10 یکجا یا 10 4 6):",
        "price": "لطفاً قیمت را وارد کنید (مثال: 255000 یا 255/5):",
        "trade_type": "لطفاً نوع معامله را وارد کنید (خ / خرید یا ف / فروش):",
        "commodity": "لطفاً نام کالا را وارد کنید (مثال: امام، بهار، نیم بهار، ربع بهار، یک گرمی):",
    }
    question = ask_map.get(missing_field, "لطفاً مقدار جاافتاده را وارد کنید:")
    if summary:
        return f"تشخیص‌داده‌شده: {summary}\n{question}"
    return question


def _find_standalone_pack_spans(text: str) -> list[tuple[int, int]]:
    """Return spans of standalone ``پک`` outside physical-spec phrases (e.g. ``بانکی پک``)."""
    spec_spans = [m.span() for m in _PACK_PHYSICAL_SPEC_RE.finditer(text)]
    masked = _blank_spans_keep_len(text, spec_spans)
    return [m.span() for m in _PACK_RE.finditer(masked)]


def _find_standalone_low_date_spans(text: str) -> list[tuple[int, int]]:
    """Return spans of standalone ``پ`` not part of ``ت پ`` / ``ت.پ`` alias."""
    ta_pa_spans = [m.span() for m in _TA_PA_ALIAS_RE.finditer(text)]
    masked = _blank_spans_keep_len(text, ta_pa_spans)
    return [m.span() for m in _LOW_DATE_MARKER_RE.finditer(masked)]


def _has_unknown_residual_words(text: str) -> bool:
    """True when non-structural Persian tokens remain (e.g. unknown alias ``ربغ``)."""
    cleaned = _WHOLE_ONLY_CLEAN_RE.sub(" ", text)
    cleaned = _RESIDUAL_CONDITION_PHRASES_RE.sub(" ", cleaned)
    cleaned = _LOW_DATE_PHRASE_RE.sub(" ", cleaned)
    cleaned = _PACK_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\d+", " ", cleaned)
    cleaned = re.sub(r"[./,،٫\-]+", " ", cleaned)
    tokens = re.findall(r"[آ-ی]+", cleaned)
    unknown = [tok for tok in tokens if tok not in _CORE_NOISE_WORDS]
    return bool(unknown)


def _strip_pack_marker_for_conditions(text: str) -> str:
    spans = _find_standalone_pack_spans(text)
    if not spans:
        return text
    return _mask_spans(text, spans)


def _resolve_commodity_from_catalog(
    text: str,
    find_commodity_fn: Callable[..., Coroutine[Any, Any, Any]],
    *,
    raw_for_errors: Optional[str] = None,
) -> Coroutine[Any, Any, tuple[Optional[int], Optional[str], str, bool, bool, Optional[str]]]:
    """Resolve explicit/synonym commodity, preserving low-date & pack hints cleanly."""

    async def _run() -> tuple[Optional[int], Optional[str], str, bool, bool, Optional[str]]:
        pack_spans = _find_standalone_pack_spans(text)
        if len(pack_spans) > 1:
            return None, None, "ERROR", False, False, "❌ عبارت «پک» فقط یک بار در لفظ مجاز است"
        has_pack = bool(pack_spans)

        low_date_spans = _find_standalone_low_date_spans(text)
        if len(low_date_spans) > 1:
            return None, None, "ERROR", False, False, "❌ نشانگر «پ» فقط یک بار در لفظ مجاز است"
        has_low_date = bool(low_date_spans)

        if has_pack:
            if has_low_date:
                return None, None, "ERROR", True, True, "❌ نشانگر تاریخ پایین برای آفر پک مجاز نیست"
            return None, None, "PACK_HINT", False, True, None

        # Direct catalog match first (respects custom DB aliases!)
        cid, cname, res = await find_commodity_fn(text, include_resolution=True)
        if res == "EXPLICIT" and cid is not None:
            if has_low_date:
                stripped_no_p = _mask_spans(text, low_date_spans)
                scid, scname, sres = await find_commodity_fn(stripped_no_p, include_resolution=True)
                # Preserve catalog-level low-date alias such as `ربع پ` (id=5 != id=3).
                if sres == "EXPLICIT" and scid is not None and scid != cid:
                    return cid, cname, "EXPLICIT", True, False, None
                if sres != "EXPLICIT":
                    return cid, cname, "EXPLICIT", True, False, None
                # Bare `پ` beside an ordinary name (e.g. `پ ... نیم`): upgrade via
                # low-date synonym if present, otherwise keep as LOW_DATE_HINT.
                for pat, canonical_name in (
                    (r"(?<![آ-ی])نیم(?![آ-ی])", "نیم تاریخ پایین"),
                    (r"(?<![آ-ی])(?:ربع|رب)(?![آ-ی])", "ربع تاریخ پایین"),
                ):
                    if re.search(pat, stripped_no_p):
                        lcid, lcname, lres = await find_commodity_fn(canonical_name, include_resolution=True)
                        if lres == "EXPLICIT" and lcid is not None:
                            return lcid, lcname, "EXPLICIT", True, False, None
                return None, None, "LOW_DATE_HINT", True, False, None
            return cid, cname, "EXPLICIT", bool(_LOW_DATE_PHRASE_RE.search(text)), False, None

        # Conversational synonym expansion -> check against catalog
        synonym_checks: list[tuple[str, str]] = [
            (r"(?<![آ-ی])نیم\s*(?:تاریخ\s*پایین|تاریخ\s*پاین|پایین|پاین)(?![آ-ی])", "نیم تاریخ پایین"),
            (r"(?<![آ-ی])(?:ربع|رب)\s*(?:تاریخ\s*پایین|تاریخ\s*پاین|پایین|پاین)(?![آ-ی])", "ربع تاریخ پایین"),
            (r"(?<![آ-ی])(?:تمام\s*امام|امامی|تمام|طرح\s*جدید)(?![آ-ی])", "امام"),
            (r"(?<![آ-ی])(?:بهار\s*آزادی|بهار\s*ازادی|آزادی|ازادی|طرح\s*قدیم|قدیم)(?![آ-ی])", "بهار"),
            (r"(?<![آ-ی])نیم(?![آ-ی])", "نیم بهار"),
            (r"(?<![آ-ی])(?:ربع|رب)(?![آ-ی])", "ربع بهار"),
            (r"(?<![آ-ی])(?:یک\s*گرمی|1\s*گرمی|گرمی)(?![آ-ی])", "یک گرمی"),
        ]
        for pat, canonical_name in synonym_checks:
            if re.search(pat, text):
                scid, scname, sres = await find_commodity_fn(canonical_name, include_resolution=True)
                if sres == "EXPLICIT" and scid is not None:
                    if has_low_date and "پایین" not in canonical_name:
                        return None, None, "LOW_DATE_HINT", True, False, None
                    return scid, scname, "EXPLICIT", has_low_date, False, None

        if has_low_date:
            return None, None, "LOW_DATE_HINT", True, False, None
        if _has_unknown_residual_words(text):
            return None, None, "UNRESOLVED", False, False, None
        return None, None, "OMITTED", False, False, None

    del raw_for_errors
    return _run()


def _runtime_settings():
    from bot.utils import offer_parser as _op

    return _op.get_trading_settings()


def _finalize_lotting(
    *,
    raw_text: str,
    quantity: int,
    manual_lots: Optional[list[int]],
    pack_hint: bool,
) -> tuple[bool, Optional[list[int]], bool, Optional[str]]:
    """Apply User Rule #2: manual -> instant; whole-only/pack/1 -> wholesale; else auto floating."""
    ts = _runtime_settings()
    if pack_hint:
        if quantity != PACK_QUANTITY:
            return True, None, False, PACK_OFFER_SHAPE_ERROR
        return True, None, False, None

    if quantity < ts.offer_min_quantity:
        return True, None, False, f"❌ حداقل تعداد باید {ts.offer_min_quantity} باشد"
    if quantity > ts.offer_max_quantity:
        return True, None, False, f"❌ حداکثر تعداد می‌تواند {ts.offer_max_quantity} باشد"

    if manual_lots:
        if len(manual_lots) > ts.lot_max_count:
            return False, None, False, f"❌ حداکثر {ts.lot_max_count} بخش مجاز است (تعداد فعلی: {len(manual_lots)})"
        for lot in manual_lots:
            if lot < ts.lot_min_size:
                return False, None, False, f"❌ حداقل تعداد باید {ts.lot_min_size} باشد (بخش نامعتبر: {lot})"
        if sum(manual_lots) != quantity:
            return False, None, False, f"❌ جمع بخش‌ها ({sum(manual_lots)}) با تعداد کل ({quantity}) برابر نیست"
        return False, manual_lots, False, None

    if quantity <= 1 or has_whole_only_quantity_restriction(raw_text):
        return True, None, False, None

    floating = compute_floating_lot_sizes(quantity, quantity)
    if floating:
        return False, floating, True, None
    return True, None, False, None


def _combine_notes(
    *,
    explicit_notes: Optional[str],
    condition_text: str,
    residual_words: str,
    commodity_explicit: bool,
) -> Optional[str]:
    pieces: list[str] = []
    if explicit_notes and explicit_notes.strip():
        pieces.append(explicit_notes.strip())
    if condition_text:
        for frag in condition_text.split(" | "):
            f = frag.strip()
            if f and f not in " ".join(pieces):
                pieces.append(f)
    if commodity_explicit and residual_words:
        words = residual_words.split()
        if 1 <= len(words) <= 5 and len(residual_words) <= 40:
            joined_existing = " ".join(pieces)
            if residual_words not in joined_existing:
                pieces.append(residual_words)
    if not pieces:
        return None
    combined = " · ".join(pieces)
    return combined[:_MAX_NOTES_LENGTH]


def _extract_residual_extra_words(text: str) -> str:
    tokens = re.findall(r"[آ-ی]+", text)
    extras = [tok for tok in tokens if tok not in _CORE_NOISE_WORDS and len(tok) >= 2]
    return " ".join(dict.fromkeys(extras)).strip()


async def _default_find_commodity(text: str, *, include_resolution: bool = True):
    from bot.utils.offer_parser import find_commodity
    return await find_commodity(text, include_resolution=include_resolution)


async def _apply_missing_field_reply(
    text: str,
    partial_draft: Mapping[str, Any],
    *,
    find_commodity_fn: Callable[..., Coroutine[Any, Any, Any]],
    now_utc: datetime,
) -> UnifiedParseOutcome:
    from bot.utils.offer_parser import ParsedOffer

    draft = dict(partial_draft)
    cleaned = _clean_text(text)
    if cleaned in _CANCEL_WORDS:
        return UnifiedParseOutcome(status="NOT_OFFER", prompt="ثبت لفظ لغو شد.")

    missing = str(draft.get("missing_field") or "")
    if not missing:
        if not draft.get("trade_type"):
            missing = "trade_type"
        elif not draft.get("price"):
            missing = "price"
        elif not draft.get("quantity"):
            missing = "quantity"
        else:
            missing = "commodity"

    sep = _separate_glued_tokens(cleaned)
    masked = _strip_condition_and_year_digits(sep)

    if missing == "quantity":
        qty_m = _QTY_UNIT_RE.search(masked)
        nums = [int(m.group(1)) for m in _SMALL_NUM_RE.finditer(masked)]
        if qty_m:
            qty = int(qty_m.group(1))
            rest_nums = [int(m.group(1)) for m in _SMALL_NUM_RE.finditer(masked) if m.span(1) != qty_m.span(1)]
            draft["quantity"] = qty
            if rest_nums:
                draft["_manual_lots"] = rest_nums
        elif nums:
            draft["quantity"] = nums[0]
            if len(nums) > 1:
                draft["_manual_lots"] = nums[1:]
        elif _ONE_QTY_WORD_RE.search(sep):
            draft["quantity"] = 1
        else:
            return UnifiedParseOutcome(
                status="INCOMPLETE",
                partial_draft=draft,
                missing_field="quantity",
                prompt=_format_partial_prompt(draft, "quantity"),
            )
        if has_whole_only_quantity_restriction(cleaned):
            draft["_whole_only"] = True

    elif missing == "price":
        strong_p, short_p = _extract_prices_from_masked(masked)
        if strong_p:
            draft["price"] = strong_p[0][0]
        elif short_p:
            draft["price"] = short_p[0][0]
        else:
            if _FOUR_DIGIT_RE.search(masked):
                return UnifiedParseOutcome(
                    status="ERROR",
                    error="❌ قیمت چهاررقمی کوتاه‌شده معتبر نیست؛ قیمت کامل را وارد کنید (مثال: 255000).",
                )
            return UnifiedParseOutcome(
                status="INCOMPLETE",
                partial_draft=draft,
                missing_field="price",
                prompt=_format_partial_prompt(draft, "price"),
            )

    elif missing == "trade_type":
        sides, _ = _extract_sides(sep)
        if len(set(sides)) != 1:
            return UnifiedParseOutcome(
                status="INCOMPLETE",
                partial_draft=draft,
                missing_field="trade_type",
                prompt=_format_partial_prompt(draft, "trade_type"),
            )
        draft["trade_type"] = sides[0]

    elif missing == "commodity":
        cid, cname, res, low_hint, pack_hint, comm_err = await _resolve_commodity_from_catalog(
            sep, find_commodity_fn
        )
        if comm_err:
            return UnifiedParseOutcome(status="ERROR", error=comm_err)
        if cid is None and not pack_hint:
            return UnifiedParseOutcome(
                status="INCOMPLETE",
                partial_draft=draft,
                missing_field="commodity",
                prompt=_format_partial_prompt(draft, "commodity"),
            )
        draft["commodity_id"] = cid
        draft["commodity_name"] = cname
        draft["commodity_resolution"] = res
        draft["low_date_hint"] = bool(low_hint)
        draft["pack_hint"] = bool(pack_hint)
        if pack_hint and not draft.get("quantity"):
            draft["quantity"] = PACK_QUANTITY

    # Re-check if still missing anything core
    for field in ("trade_type", "price", "quantity"):
        if not draft.get(field):
            draft["missing_field"] = field
            return UnifiedParseOutcome(
                status="INCOMPLETE",
                partial_draft=draft,
                missing_field=field,
                prompt=_format_partial_prompt(draft, field),
            )

    raw_for_whole = f"{draft.get('_raw_text', '')} {cleaned}".strip()
    if draft.get("_whole_only"):
        raw_for_whole += " یکجا"
    is_wholesale, lot_sizes, auto_floating, lot_err = _finalize_lotting(
        raw_text=raw_for_whole,
        quantity=int(draft["quantity"]),
        manual_lots=draft.get("_manual_lots"),
        pack_hint=bool(draft.get("pack_hint", False)),
    )
    if lot_err:
        return UnifiedParseOutcome(status="ERROR", error=lot_err)

    offer = ParsedOffer(
        trade_type=str(draft["trade_type"]),
        commodity_id=draft.get("commodity_id"),
        commodity_name=draft.get("commodity_name"),
        quantity=int(draft["quantity"]),
        price=int(draft["price"]),
        is_wholesale=is_wholesale,
        lot_sizes=lot_sizes,
        notes=draft.get("notes"),
        settlement_type=str(draft.get("settlement_type") or SettlementType.TOMORROW.value),
        commodity_resolution=str(draft.get("commodity_resolution") or "OMITTED"),
        low_date_hint=bool(draft.get("low_date_hint", False)),
        pack_hint=bool(draft.get("pack_hint", False)),
        auto_floating_lots=auto_floating,
        is_conditional=bool(draft.get("is_conditional", False)),
        condition_severity_score=int(draft.get("condition_severity_score", 0) or 0),
    )
    return UnifiedParseOutcome(status="COMPLETE", offer=offer, parse_mode="conversational")


async def parse_unified_offer_text(
    text: str,
    *,
    partial_draft: Optional[dict[str, Any]] = None,
    now_utc: Optional[datetime] = None,
    find_commodity_fn: Optional[Callable[..., Coroutine[Any, Any, Any]]] = None,
) -> UnifiedParseOutcome:
    """Parse standard or conversational Persian coin offer text into one unified outcome."""
    from bot.utils.offer_parser import ParsedOffer

    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    finder = find_commodity_fn or _default_find_commodity

    raw = str(text or "").strip()
    if not raw:
        return UnifiedParseOutcome(status="NOT_OFFER")

    if partial_draft:
        # If the user sends a fresh full offer instead of answering the missing field, replace!
        fresh_check = classify_text_offer_ingress(raw)
        raw_clean = _clean_text(raw)
        if raw_clean in _CANCEL_WORDS:
            return UnifiedParseOutcome(status="NOT_OFFER", prompt="ثبت لفظ لغو شد.")
        if fresh_check.is_candidate and fresh_check.reason in {"price_plus_signal", "pack_candidate"}:
            sep_chk = _separate_glued_tokens(raw_clean.split(":", 1)[0])
            sides_chk, _ = _extract_sides(sep_chk)
            mask_chk = _strip_condition_and_year_digits(sep_chk)
            qty_chk = bool(_QTY_UNIT_RE.search(mask_chk)) or bool(_ONE_QTY_WORD_RE.search(sep_chk))
            strong_chk, _ = _extract_prices_from_masked(mask_chk)
            if sides_chk and qty_chk and strong_chk:
                partial_draft = None
        if partial_draft:
            return await _apply_missing_field_reply(
                raw,
                partial_draft,
                find_commodity_fn=finder,
                now_utc=now,
            )

    cleaned = _clean_text(raw)
    if not cleaned:
        return UnifiedParseOutcome(status="NOT_OFFER")

    # Separate explicit `:` notes
    explicit_notes: Optional[str] = None
    offer_part_raw = cleaned
    if ":" in cleaned:
        head, tail = cleaned.split(":", 1)
        # Do not split clock times like `14:30` in conversational text without explicit notes!
        if not re.match(r"^\d{2}\b", tail.strip()):
            offer_part_raw = head.strip()
            explicit_notes = tail.strip() or None
            if explicit_notes and len(explicit_notes) > _MAX_NOTES_LENGTH:
                return UnifiedParseOutcome(
                    status="ERROR",
                    error=f"❌ توضیحات نباید بیش از {_MAX_NOTES_LENGTH} کاراکتر باشد",
                )

    if "@" in offer_part_raw and not _URL_OR_MENTION_RE.search(offer_part_raw):
        return UnifiedParseOutcome(status="ERROR", error="کاراکتر غیرمجاز: «@»")
    if _URL_OR_MENTION_RE.search(offer_part_raw) or _QUESTION_RE.search(offer_part_raw):
        return UnifiedParseOutcome(status="NOT_OFFER")
    if _BULLION_RE.search(offer_part_raw):
        return UnifiedParseOutcome(status="NOT_OFFER")

    # Separate glued tokens for reliable parsing
    sep_text = _separate_glued_tokens(offer_part_raw)
    # Remove condition spans, weekdays & years before scanning numbers
    masked_text = _strip_condition_and_year_digits(sep_text)

    # Extract strong/short prices early for multi-offer detection
    strong_prices, short_prices = _extract_prices_from_masked(masked_text)

    if _is_multi_offer(raw, masked_text, strong_prices):
        return UnifiedParseOutcome(
            status="ERROR",
            error="❌ در هر پیام فقط یک لفظ قابل ثبت است.",
        )

    # Side (buy/sell) — check conflicting sides BEFORE settlement conflicts
    sides, side_spans = _extract_sides(sep_text)
    if len(set(sides)) > 1:
        return UnifiedParseOutcome(
            status="ERROR",
            error="❌ هم نشانگر خرید و هم فروش در لفظ وجود دارد",
        )
    trade_type: Optional[str] = sides[0] if sides else None

    # Settlement (conversational precedence on omitted -> TOMORROW)
    settlement_type, settlement_explicit, sett_err, sett_spans = _extract_settlement_with_weekday(
        sep_text,
        now_utc=now,
    )
    if sett_err:
        return UnifiedParseOutcome(status="ERROR", error=sett_err)
    assert settlement_type is not None

    # Commodity (mask side, settlement, weekday, condition, and year spans first
    # so `OMITTED` vs `UNRESOLVED` is accurate!)
    comm_exclude_spans = list(side_spans) + list(sett_spans) + list(condition_exclusion_spans(sep_text))
    for m in _WEEKDAY_RE.finditer(sep_text):
        comm_exclude_spans.append(m.span())
    for m in _YEAR_PHRASE_RE.finditer(sep_text):
        comm_exclude_spans.append(m.span())
    commodity_search_text = _mask_spans(sep_text, comm_exclude_spans)
    cid, cname, commodity_res, low_date_hint, pack_hint, comm_err = await _resolve_commodity_from_catalog(
        commodity_search_text,
        finder,
    )
    if comm_err:
        return UnifiedParseOutcome(status="ERROR", error=comm_err)

    # Extract condition metadata on full offer+notes text (strip standalone `پک`
    # when this is a genuine 100-coin pack offer so it isn't misflagged conditional,
    # and strip `مرکزی` when the catalog resolved `یک گرمی` so `نقد مرکزی` doesn't
    # masquerade as a bank-payment condition).
    cond_offer_text = _strip_pack_marker_for_conditions(offer_part_raw) if pack_hint else offer_part_raw
    if cname == "یک گرمی":
        cond_offer_text = re.sub(r"(?<![آ-ی])مرکزی(?![آ-ی])", " ", cond_offer_text)
        cond_offer_text = re.sub(r"\s+", " ", cond_offer_text).strip()
    full_condition_source = f"{cond_offer_text} {explicit_notes or ''}".strip()
    cond_axes = extract_offer_conditions(
        full_condition_source,
        event_time_utc=now,
        settlement_term=settlement_type.upper(),
        trade_form="PHYSICAL",
    )
    is_cond, cond_score, _tags = score_offer_condition_severity(
        full_condition_source,
        event_time_utc=now,
        settlement_term=settlement_type.upper(),
        trade_form="PHYSICAL",
    )
    has_condition_flag = bool(
        is_cond
        or cond_score > 0
        or (cond_axes.has_condition and cond_axes.condition_families != ("QUANTITY_EXECUTION",))
    )

    # Quantity (unit-marked first)
    qty_matches = list(_QTY_UNIT_RE.finditer(masked_text))
    quantity: Optional[int] = None
    qty_spans: list[tuple[int, int]] = []
    if len(qty_matches) > 1:
        return UnifiedParseOutcome(status="ERROR", error="❌ چندین تعداد در لفظ وجود دارد")
    if len(qty_matches) == 1:
        quantity = int(qty_matches[0].group(1))
        qty_spans.append(qty_matches[0].span(1))
    elif _ONE_QTY_WORD_RE.search(sep_text):
        quantity = 1
    elif pack_hint:
        quantity = PACK_QUANTITY

    # Choose price token & remaining small numbers (for standalone qty or manual lots)
    price: Optional[int] = None
    price_span: Optional[tuple[int, int]] = None
    if len(strong_prices) == 1:
        price, price_span, _ = strong_prices[0]
    elif len(strong_prices) == 0 and len(short_prices) >= 1:
        # Filter out short_prices matching explicit qty span
        avail_short = [
            sp_item
            for sp_item in short_prices
            if not any(sp_item[1][0] < b and a < sp_item[1][1] for a, b in qty_spans)
        ]
        # Prefer largest 2-3 digit number (>= 20_000) that isn't a plausible lot size
        # when explicit qty exists and remaining numbers sum to qty.
        if len(avail_short) == 1:
            # If qty is NOT yet known and there's only 1 small number < 100, it could be qty!
            cand_val, cand_span, cand_raw = avail_short[0]
            if quantity is None and int(cand_raw) < 100 and not trade_type:
                quantity = int(cand_raw)
                qty_spans.append(cand_span)
            else:
                price, price_span = cand_val, cand_span
        elif len(avail_short) > 1:
            # Try picking the largest candidate as price if remaining form valid qty/lots
            ordered = sorted(avail_short, key=lambda x: x[0], reverse=True)
            top_val, top_span, _ = ordered[0]
            rest_nums = [int(item[2]) for item in ordered[1:]]
            if quantity is not None:
                # Could remaining form valid manual lots summing to quantity?
                ts = _runtime_settings()
                if (
                    1 <= len(rest_nums) <= ts.lot_max_count
                    and sum(rest_nums) == quantity
                    and all(n >= ts.lot_min_size for n in rest_nums)
                ):
                    price, price_span = top_val, top_span
                else:
                    return UnifiedParseOutcome(
                        status="ERROR",
                        error="❌ چندین قیمت کوتاه معتبر در لفظ وجود دارد؛ قیمت را کامل بنویسید",
                    )
            else:
                # Stand-alone qty + short price (e.g. `10 255 ف` or `ف 255 10`)
                if len(rest_nums) == 1 and 1 <= rest_nums[0] <= 500:
                    price, price_span = top_val, top_span
                    quantity = rest_nums[0]
                    qty_spans.append(ordered[1][1])
                else:
                    return UnifiedParseOutcome(
                        status="ERROR",
                        error="❌ چندین قیمت کوتاه معتبر در لفظ وجود دارد؛ قیمت را کامل بنویسید",
                    )

    if price is None and _FOUR_DIGIT_RE.search(masked_text):
        return UnifiedParseOutcome(
            status="ERROR",
            error="❌ قیمت چهاررقمی کوتاه‌شده معتبر نیست؛ قیمت کامل را وارد کنید (مثال: 187600).",
        )

    # Check leftover small numbers (standalone quantity OR manual lot sizes)
    used_num_spans = list(qty_spans)
    if price_span is not None:
        used_num_spans.append(price_span)
    leftover_nums: list[tuple[int, tuple[int, int]]] = []
    for m in _SMALL_NUM_RE.finditer(masked_text):
        sp = m.span()
        if any(sp[0] < b and a < sp[1] for a, b in used_num_spans):
            continue
        raw_n = m.group(1)
        if raw_n in _COIN_YEARS:
            continue
        leftover_nums.append((int(raw_n), sp))

    manual_lots: Optional[list[int]] = None
    if pack_hint and leftover_nums:
        return UnifiedParseOutcome(status="ERROR", error=PACK_OFFER_SHAPE_ERROR)
    if quantity is None and len(leftover_nums) == 1 and price is not None:
        val_q = leftover_nums[0][0]
        if 1 <= val_q <= 500:
            quantity = val_q
            used_num_spans.append(leftover_nums[0][1])
            leftover_nums = []
    elif quantity is not None and leftover_nums and not pack_hint:
        # Treat remaining 1-2 digit numbers as explicit manual lot sizes
        manual_lots = [val for val, _ in leftover_nums if 1 <= val <= 99]
        if len(manual_lots) != len(leftover_nums):
            manual_lots = None

    # Build notes from explicit `: notes` + extracted conditions + short residual on explicit commodity
    offer_cond_axes = extract_offer_conditions(
        cond_offer_text,
        event_time_utc=now,
        settlement_term=settlement_type.upper(),
        trade_form="PHYSICAL",
    )
    residual_source = offer_cond_axes.offer_core_text
    # Strip known catalog alias tokens so words like `مرکزی` or `ت پ` never leak into notes.
    residual_source = _TA_PA_ALIAS_RE.sub(" ", residual_source)
    residual_source = _PACK_RE.sub(" ", residual_source)
    residual_source = re.sub(r"(?<![آ-ی])(?:مرکزی|ت)(?![آ-ی])", " ", residual_source)
    if cname:
        for cw in str(cname).split():
            if len(cw) >= 2:
                residual_source = re.sub(rf"(?<![آ-ی]){re.escape(cw)}(?![آ-ی])", " ", residual_source)
    residual_extra = _extract_residual_extra_words(residual_source)
    notes = _combine_notes(
        explicit_notes=explicit_notes,
        condition_text=offer_cond_axes.condition_text if has_condition_flag else "",
        residual_words=residual_extra,
        commodity_explicit=(commodity_res == "EXPLICIT"),
    )

    # Determine completeness & progressive slot-filling
    missing_fields: list[str] = []
    if not trade_type:
        missing_fields.append("trade_type")
    if price is None:
        missing_fields.append("price")
    if quantity is None:
        missing_fields.append("quantity")

    if missing_fields:
        signals = (
            int(price is not None)
            + int(trade_type is not None)
            + int(quantity is not None)
            + int(cid is not None or pack_hint or low_date_hint)
        )
        if signals >= 2 and len(missing_fields) == 1:
            missing_field = missing_fields[0]
            draft_dict: dict[str, Any] = {
                "trade_type": trade_type,
                "settlement_type": settlement_type,
                "settlement_explicit": settlement_explicit,
                "commodity_id": cid,
                "commodity_name": cname,
                "commodity_resolution": commodity_res,
                "low_date_hint": low_date_hint,
                "pack_hint": pack_hint,
                "quantity": quantity,
                "price": price,
                "notes": notes,
                "is_conditional": has_condition_flag,
                "condition_severity_score": int(cond_score),
                "missing_field": missing_field,
                "_raw_text": raw,
                "_manual_lots": manual_lots,
                "_whole_only": has_whole_only_quantity_restriction(offer_part_raw),
            }
            return UnifiedParseOutcome(
                status="INCOMPLETE",
                partial_draft=draft_dict,
                missing_field=missing_field,
                prompt=_format_partial_prompt(draft_dict, missing_field),
                parse_mode="conversational",
            )
        if not trade_type and price is None:
            return UnifiedParseOutcome(status="NOT_OFFER")
        return UnifiedParseOutcome(
            status="ERROR",
            error=_format_partial_prompt(
                {
                    "trade_type": trade_type,
                    "settlement_type": settlement_type,
                    "commodity_name": cname,
                    "quantity": quantity,
                    "price": price,
                    "pack_hint": pack_hint,
                    "low_date_hint": low_date_hint,
                },
                missing_fields[0],
            ),
        )

    assert trade_type is not None and price is not None and quantity is not None

    is_wholesale, lot_sizes, auto_floating, lot_err = _finalize_lotting(
        raw_text=f"{offer_part_raw} {explicit_notes or ''}",
        quantity=quantity,
        manual_lots=manual_lots,
        pack_hint=pack_hint,
    )
    if lot_err:
        return UnifiedParseOutcome(status="ERROR", error=lot_err)

    offer = ParsedOffer(
        trade_type=trade_type,
        commodity_id=cid,
        commodity_name=cname,
        quantity=quantity,
        price=price,
        is_wholesale=is_wholesale,
        lot_sizes=lot_sizes,
        notes=notes,
        settlement_type=settlement_type,
        commodity_resolution=commodity_res,
        low_date_hint=low_date_hint,
        pack_hint=pack_hint,
        auto_floating_lots=auto_floating,
        is_conditional=has_condition_flag,
        condition_severity_score=int(cond_score),
    )
    return UnifiedParseOutcome(
        status="COMPLETE",
        offer=offer,
        parse_mode="conversational",
    )


__all__ = [
    "IngressDecision",
    "UnifiedParseOutcome",
    "classify_text_offer_ingress",
    "parse_unified_offer_text",
]
