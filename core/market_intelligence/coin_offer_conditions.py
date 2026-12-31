"""Privacy-bounded condition extraction for private coin-group offers.

The first stage is intentionally hybrid: deterministic rules extract explicit
deadlines and high-precision condition spans; an offline text classifier can
then learn spelling and phrasing variants from those weak labels.  Settlement,
trade form, market-session phase, and deadline horizon remain separate axes so
economically different offers never collapse into one flat condition label.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import re
from typing import Iterable
from zoneinfo import ZoneInfo


CONDITION_TAXONOMY_VERSION = "coin-offer-condition-taxonomy-v3-owner-severity"
DEFAULT_MARKET_OPEN_MINUTE = 10 * 60
DEFAULT_MARKET_CLOSE_MINUTE = 15 * 60

CONDITION_FAMILIES = (
    "PAYMENT_DEADLINE",
    "PAYMENT_RAIL",
    "PAYMENT_ACCOUNT",
    "SETTLEMENT_PROCESS",
    "CREDIT_CHEQUE",
    "DELIVERY_HANDOFF",
    "IDENTITY_ACCOUNT",
    "QUANTITY_EXECUTION",
    "ITEM_QUALITY_PACKAGING",
    "IMMEDIATE",
    "OTHER_EXPLICIT",
)

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_ARABIC_LETTERS = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک"})
_ARABIC_DIACRITICS_RE = re.compile(r"[\u064b-\u065f\u0670]")

_HOUR_WORDS = {
    "یک": 1,
    "دو": 2,
    "سه": 3,
    "چهار": 4,
    "پنج": 5,
    "شش": 6,
    "هفت": 7,
    "هشت": 8,
    "نه": 9,
    "ده": 10,
    "یازده": 11,
    "دوازده": 12,
}
_CLOCK = (
    r"(?:(?<!\d)(?P<hour>[01]?\d|2[0-3])"
    r"(?::(?P<minute>[0-5]\d))?(?![:\d])|"
    r"(?P<hour_word>یک|دو|سه|چهار|پنج|شش|هفت|هشت|نه|ده|یازده|دوازده))"
)
_DAYPART = r"(?P<daypart>صبح|ظهر|عصر|شب)?"
_DEADLINE_RE = re.compile(
    rf"(?:(?:فیش|واریز|پرداخت|تسویه|مهلت)\s*(?:(?:تا\s*)?(?:ساعت|راس)?\s*)?|"
    rf"راس\s*){_CLOCK}\s*{_DAYPART}(?:\s*حتما)?"
)
_RELATIVE_DEADLINE_RE = re.compile(
    r"(?:فیش|واریز|پرداخت|تسویه|مهلت)\s*(?:تا\s*)?"
    r"(?:(?P<relative_hour>\d+)|"
    r"(?P<relative_word>نیم|یه|یک|دو|سه|چهار|پنج|شش|هفت|هشت))\s*"
    r"(?:ساعته|ساعت)"
)
_BANK_NAMES = r"ملت|ملی|بلو|سامان|تجارت|صادرات|پاسارگاد|پارسیان|رفاه|آینده|شهر|مرکزی"
_PHRASE_GAP = r"[\s.،,:؛]*"
_SINGLE_ACCOUNT_PATTERN = r"تک\s*(?:حساب|خساب|ح(?=\s|$|[.،,؛:])|فیش|ملت)"
_SINGLE_ACCOUNT_RE = re.compile(_SINGLE_ACCOUNT_PATTERN)
_TAKHT_SINGLE_ACCOUNT_RE = re.compile(
    rf"(?<![آ-ی])(?:تخت|تحت|تکح)(?![آ-ی])|{_SINGLE_ACCOUNT_PATTERN}"
)
_KESHIK_RE = re.compile(r"ک(?:ی)?شیک")
_SAME_BANK_RE = re.compile(
    r"سرمایه\s*(?:به|ب)\s*سرمایه|"
    r"(?<![آ-ی])(?:ملت(?:ی)?|(?<!کد\s)ملی|تجارت(?:ی)?|سامان|صادرات|پاسارگاد|پارسیان|رفاه|آینده)(?![آ-ی])|"
    r"(?:با|فقط|حساب|(?<![آ-ی])ح)\s*(?:ملت(?:ی)?|ملی|تجارت(?:ی)?|سامان|صادرات|پاسارگاد|پارسیان|رفاه|آینده)"
)
_EARLY_DEADLINE_KEYWORD_RE = re.compile(
    r"(?:فیش|پول|واریز|تسویه|حساب|(?<![آ-ی])ح)\s*(?:خیلی\s*)?(?:زود|رود|فوری|سریع|الان|همین\s*الان|درش(?:ت)?)|"
    r"(?:تا\s*)?(?:نیم|یک|یه|دو|سه|چهار|\d+)\s*ساعته|"
    r"اول\s*وقت|تو\s*حساب|توحساب|الان\s*می\s*زنم|"
    r"(?:تک|یک|یه)\s*فیش|"
    r"فیش\s*تا\s*(?:ظهر|عصر|صبح|شب)|"
    r"(?<![آ-ی])(?:زود|فوری|همین\s*الان|لحظه(?:ای)?|آنی|ساتنا|پایا)(?![آ-ی])|"
    r"حساب\s*(?:همین\s*)?الان"
)
_REVERSE_CLOCK_DEADLINE_RE = re.compile(
    r"تا\s*(?:راس\s*|ساعت\s*)?(?P<hour>[01]?\d|2[0-3])(?::(?P<minute>[0-5]\d))?\s*"
    r"(?P<daypart>صبح|ظهر|عصر|شب)?\s*(?:فیش|پول|واریز|تسویه|حساب)"
)
_BESHARTE_SETTLEMENT_RE = re.compile(
    r"(?:به\s*شرط|بشرط|شرط)\s*(?:تسویه|واریز|بانکی)"
)
_LOW_BANK_LIMIT_OR_MULTI_ACCOUNT_RE = re.compile(
    rf"(?:با\s*)?(?:حساب|خساب|(?<![آ-ی])ح){_PHRASE_GAP}500(?:\s*(?:میلیونی|تومنی|تمنی))?|"
    r"500\s*میلیونی|پونصدی|"
    r"(?:با\s*)?(?:دو|سه|چند|چنتا|دوتا|2|3)\s*(?:تا\s*)?(?:حساب|خساب)"
)
_EXCLUSION_NUMERIC_CLAUSE_RES: tuple[re.Pattern[str], ...] = (
    _DEADLINE_RE,
    _RELATIVE_DEADLINE_RE,
    _REVERSE_CLOCK_DEADLINE_RE,
    re.compile(
        rf"(?:با\s*)?(?:حساب|خساب|(?<![آ-ی])ح){_PHRASE_GAP}(?:زیر\s*)?\d{{1,4}}\s*"
        r"(?:میلیونی|میلیون|میلیاردی|میلیارد|تومنی|تمنی|م(?![آ-ی]))|"
        rf"(?:با\s*)?(?:حساب|خساب|(?<![آ-ی])ح){_PHRASE_GAP}(?:500|1000|2000)(?!\d|[٬،,./])|"
        r"(?:فیش|حساب|خساب)\s*زیر\s*\d{1,4}\s*"
        r"(?:میلیونی|میلیون|میلیاردی|میلیارد|تومنی|تمنی|م(?![آ-ی]))|"
        r"\d{1,4}\s*(?:میلیونی|میلیاردی|تومنی|تمنی)|"
        r"تا\s*(?:ساعت\s*)?\d{1,2}(?::\d{2})?(?!\d|[٬،,./])\s*(?:صبح|ظهر|عصر|شب|فیش|پول|واریز|حساب)|"
        r"تا\s+ساعت\s*\d{1,2}(?::\d{2})?(?!\d|[٬،,./])"
    ),
    re.compile(r"(?:با\s+|نهایت\s*|حداکثر\s*)(?:\d+|2|3)\s*(?:تا\s*)?(?:حساب|خساب|فیش)"),
)
_BARE_DAYPART_DEADLINE_RE = re.compile(
    r"تا\s*(?P<hour>[01]?\d|2[0-3])(?::(?P<minute>[0-5]\d))?(?!\d|[٬،,./])\s*(?P<daypart>صبح|ظهر|عصر|شب)"
)
_NIGHT_ACCOUNT_PATTERN = (
    r"(?:شب\s*(?:ح(?:ساب)?|خساب)|"
    r"(?<!\S)(?:ش\s*ح(?:ساب)?|شح|ح\s*شب|ح\s*ش)(?!\S)|"
    r"(?<!تک\s)(?:حساب|خساب)\s*(?:شب|امشب|آخر\s*وقت))"
)
_NIGHT_ACCOUNT_RE = re.compile(_NIGHT_ACCOUNT_PATTERN)

_FAMILY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "PAYMENT_RAIL",
        re.compile(r"ساتنا|پایا|شبا|کارت\s*به\s*کارت|کارتخوان|پوز|حواله|واریز"),
    ),
    (
        "PAYMENT_ACCOUNT",
        re.compile(
            rf"شب\s*و\s*تک\s*(?:حساب|خساب)|"
            rf"(?<![آ-ی])(?:تخت|تحت|تکح)(?![آ-ی])|{_SINGLE_ACCOUNT_PATTERN}|"
            r"(?:(?:با|نهایت|حداکثر)\s*)?(?:دو|سه|چهار|چند|چنتا)\s*(?:تا\s*)?(?:حساب|خساب)|"
            r"(?:(?:با|نهایت|حداکثر)\s*)?(?:دوتا|سه\s*تا|چندتا|چنتا)\s*(?:حساب|خساب)|"
            r"(?:(?:با|نهایت|حداکثر)\s*)?\d+\s*(?:تا\s*)?(?:حساب|خساب)|"
            rf"(?:با\s*)?(?:حساب|خساب){_PHRASE_GAP}(?:زیر\s*)?\d+\s*(?:تومنی|تمنی|میلیونی|میلیون|میلیاردی|میلیارد|م(?![آ-ی]))|"
            rf"(?:با\s*)?(?:حساب|خساب){_PHRASE_GAP}(?:500|1000|2000)(?!\d|[٬،,./])|"
            rf"(?:با\s*)?(?:حساب|خساب){_PHRASE_GAP}(?:یک|دو|سه)\s*میلیاردی|"
            r"(?:فیش|واریز|تسویه)\s*(?:زیر\s*)?\d+\s*(?:میلیونی|میلیون|میلیاردی|میلیارد|تومنی|تمنی|م(?![آ-ی]))|"
            r"(?<!\S)ح\s*\d+\s*(?:تومنی|تمنی|میلیونی|میلیون|میلیاردی|میلیارد|م(?![آ-ی]))(?!\S)|"
            r"(?:با\s*)?(?:حساب|خساب)\s*(?:\d+\s*)?"
            r"(?:زود|رود|سریع|فوری|درشت|آماده|اماده|پونصدی|میلیونی|تومنی|تمنی|شرکت)|"
            r"(?:حساب|خساب)\s*(?:کم|الان|درشت|(?:می\s*)?(?:خوام|خام))|کم\s*(?:حساب|خساب)|"
            r"تایم\s*بانک|توی\s*بانک(?:م)?|"
            r"(?:فیش|واریز|تسویه)\s*تا\s*(?:فردا|امروز)\s*(?:ساعت\s*)?\d{1,2}(?:\s*(?:صبح|ظهر|عصر|شب))?|"
            rf"فیش(?:م)?{_PHRASE_GAP}(?:زود|فوری|درشت|خوب(?:\s*می\s*زنم)?|حتما|"
            r"راس|بالا|(?:یه|یک)\s*قلم|(?:می\s*)?(?:خوام|خام|دم))|"
            r"(?<!\S)فیش(?!\S)|"
            r"پول\s*(?:آنی|فوری|زود|سریع)|"
            r"(?<!\S)ح\s*(?:خیلی\s*)?(?:زود|فوری|درش(?:ت)?|آماده|اماده|ملتی|تومنی|تمنی)(?!\S)|"
            r"تو\s*حساب|توحساب|اول\s*وقت|(?:تک|یک|یه)\s*فیش|فیش\s*تا\s*(?:ظهر|عصر|صبح|شب)|"
            r"الان\s*می\s*زنم|"
            rf"(?:(?:با|از|به)\s*)?(?:{_BANK_NAMES}|ملتی)\s*(?:و|یا)\s*(?:{_BANK_NAMES}|ملتی|پایا|ساتنا)(?:\s*فقط)?|"
            rf"(?:با|از|به|فقط)\s*(?:بانک\s*)?(?:{_BANK_NAMES}|ملتی)(?:\s*فقط)?|"
            rf"(?:نقد|نقدی|حاضر)\s*(?:{_BANK_NAMES}|ملتی)(?:\s*فقط)?|"
            rf"(?:حساب|(?<!\S)ح)\s*(?:{_BANK_NAMES}|ملتی)(?!\S)|"
            r"سرمایه\s*(?:به|ب)\s*سرمایه|"
            r"(?<![آ-ی])(?:ملت(?:ی)?|(?<!کد\s)ملی|بلو)(?:\s*فقط)?(?![آ-ی])|"
            r"به\s*شرط\s*بانکی"
        ),
    ),
    (
        "SETTLEMENT_PROCESS",
        re.compile(
            rf"تسویه|{_NIGHT_ACCOUNT_PATTERN}|"
            r"(?<![آ-ی])ک(?:ی)?شیک(?![آ-ی])|"
            r"آخر\s*وقت|اخر\s*وقت|"
            r"پای\s*حساب|تراز"
        ),
    ),
    (
        "CREDIT_CHEQUE",
        re.compile(r"(?:با\s*)?چک|اعتبار|اعتباری|مدت\s*دار|سفته"),
    ),
    (
        "DELIVERY_HANDOFF",
        re.compile(
            r"تحویل|ارسال|باربری|درب\s*(?:مغازه|محل)|حضوری|جنس\s*(?:حاضر|حاظر|آماده|اماده)|"
            r"(?:امروز|فردا)\s*جنس\s*(?:می\s*)?(?:گیرم|میگیرم)|"
            r"جنس\s*(?:امروز|فردا)"
        ),
    ),
    (
        "IDENTITY_ACCOUNT",
        re.compile(
            r"کد\s*ملی|حساب\s*(?:خود|همنام)|هم\s*نام|شرکت|حقوقی|فاکتور\s*رسمی"
        ),
    ),
    (
        "QUANTITY_EXECUTION",
        re.compile(
            r"(?<![آ-ی])(?:یک|ی|یه|بک)[\s\u200c]*ج(?:ا|اش)?(?=(?:شب(?:\s|$))|(?![آ-ی]))|"
            r"تا\s*یجا(?=\s|\d|$)|"
            r"همه\s*(?:با\s*هم)?|همش|کلش|فقط\s*کل|کل\s*فقط|"
            r"با\s*هم|باهم|کامل|بدون(?:ه)?\s*چونه|بدون\s*(?:تک|خرد|خورد)|"
            r"(?:تک|تکی|خرد|خورد)\s*نمی|(?:تکی|خرد)\s*ندار|"
            r"حداقل\s*\d+|بخشی|پله(?:ای)?|پول\s*جا\s*ب?جا\s*نشه"
        ),
    ),
    (
        "ITEM_QUALITY_PACKAGING",
        re.compile(
            r"غیر\s*وکیوم|وکیوم|غیر\s*بانکی|بانکی|قاطی|کارتی|تمیز|تمبز|سالم|یک\s*دست|یکدست|پک(?!\S)"
        ),
    ),
    (
        "IMMEDIATE",
        re.compile(
            r"فوری|همین\s*الان|لحظه(?:ای)?|آنی|"
            rf"(?:فیش|حساب|پول){_PHRASE_GAP}(?:زود|سریع)"
        ),
    ),
    (
        "OTHER_EXPLICIT",
        re.compile(r"(?:به\s*شرط|بشرط|شرط)(?:\s*(?:واریز|فیش|تسویه|بانکی))?|مشروط|توضیحات\s*[:：]"),
    ),
)

_MODEL_NUMBER_RE = re.compile(r"\d+(?::\d+)?")
_MODEL_SPACE_RE = re.compile(r"\s+")
_REVIEW_FORMAT_CONTROL_RE = re.compile(
    "[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)


@dataclass(frozen=True, slots=True)
class OfferConditionAxes:
    taxonomy_version: str
    has_condition: bool
    condition_families: tuple[str, ...]
    settlement_term: str
    trade_form: str
    market_session_phase: str
    deadline_clock_minute: int | None
    deadline_horizon_minutes: int | None
    deadline_horizon_bucket: str
    composite_class: str
    extraction_confidence: str
    condition_text: str
    offer_core_text: str
    condition_spans: tuple[tuple[int, int], ...]
    condition_severity_score: int = 0
    is_pricing_conditional: bool = False

    def to_dict(self, *, include_text: bool = False) -> dict[str, object]:
        payload = asdict(self)
        if not include_text:
            payload.pop("condition_text", None)
            payload.pop("offer_core_text", None)
            payload.pop("condition_spans", None)
        return payload


def normalize_offer_text(value: str) -> str:
    normalized = str(value or "").translate(_DIGITS).translate(_ARABIC_LETTERS)
    normalized = _ARABIC_DIACRITICS_RE.sub("", normalized)
    normalized = normalized.replace("\u200c", " ").replace("\u200f", " ")
    return _MODEL_SPACE_RE.sub(" ", normalized).strip()


_WHOLE_ONLY_QUANTITY_RE = re.compile(
    r"(?<![آ-ی])(?:یک|ی|یه|بک)[\s\u200c]*ج(?:ا|اش)?(?=(?:شب(?:\s|$))|(?![آ-ی]))|"
    r"(?<![آ-ی])(?:باهم|با\s*هم|همه\s*با\s*هم|فقط\s*کل|کل\s*فقط|کلش|همش|کامل)(?![آ-ی])|"
    r"بدون\s*(?:تک|خرد|خورد)|"
    r"(?:تک|تکی|خرد|خورد)\s*نمی|"
    r"(?:تکی|خرد)\s*ندار|"
    r"(?<![آ-ی])حداقل\s*\d+"
)


def has_whole_only_quantity_restriction(text: str) -> bool:
    """Return True when text requires all-or-none / whole-only execution."""

    normalized = normalize_offer_text(text)
    if not normalized:
        return False
    return bool(_WHOLE_ONLY_QUANTITY_RE.search(normalized))


def is_takht_single_account(text: str) -> bool:
    """Return True when text contains «تخت / تحت / تکح / تک‌حساب» (Owner Rule R13)."""

    normalized = normalize_offer_text(text)
    if not normalized:
        return False
    return bool(_TAKHT_SINGLE_ACCOUNT_RE.search(normalized))


def condition_exclusion_spans(text: str) -> tuple[tuple[int, int], ...]:
    """Return spans in normalized text whose digits belong to conditions, not prices/qty."""

    normalized = normalize_offer_text(text)
    if not normalized:
        return ()
    spans: list[tuple[int, int]] = []
    for pattern in _EXCLUSION_NUMERIC_CLAUSE_RES:
        spans.extend(match.span() for match in pattern.finditer(normalized))
    return _merge_spans(spans)


def score_offer_condition_severity(
    text: str,
    *,
    event_time_utc: datetime | str | None = None,
    settlement_term: str = "TOMORROW",
    trade_form: str = "PHYSICAL",
) -> tuple[bool, int, tuple[str, ...]]:
    """Score pricing-relevant condition severity on a 0..100 scale (Owner Rules R07/R08/R11/R16)."""

    normalized = normalize_offer_text(text)
    if not normalized:
        return False, 0, ()

    tags: list[str] = []
    score = 0

    has_same_bank = bool(_SAME_BANK_RE.search(normalized))
    if has_same_bank:
        tags.append("SAME_BANK")
        score = max(score, 85)

    has_early_kw = bool(_EARLY_DEADLINE_KEYWORD_RE.search(normalized))
    if has_early_kw:
        tags.append("EARLY_RECEIPT_KEYWORD")
        score = max(score, 85 if has_same_bank else 80)

    deadline_minutes: list[int] = []
    for m in _DEADLINE_RE.finditer(normalized):
        dm = _canonical_deadline_minute(m)
        if dm is not None:
            deadline_minutes.append(dm)
    for m in _REVERSE_CLOCK_DEADLINE_RE.finditer(normalized):
        hr = int(m.group("hour"))
        mn = int(m.group("minute") or 0)
        dp = str(m.group("daypart") or "")
        if dp in {"ظهر", "عصر", "شب"} and hr < 12:
            hr += 12
        elif not dp and 1 <= hr <= 7:
            hr += 12
        if hr <= 23:
            deadline_minutes.append(hr * 60 + mn)
    for m in _BARE_DAYPART_DEADLINE_RE.finditer(normalized):
        dm = _canonical_deadline_minute(m)
        if dm is not None:
            deadline_minutes.append(dm)
    if any(dm < 18 * 60 for dm in deadline_minutes) or _RELATIVE_DEADLINE_RE.search(normalized):
        tags.append("EARLY_CLOCK_DEADLINE")
        score = max(score, 85)
    elif deadline_minutes:
        tags.append("EVENING_CLOCK_DEADLINE")
        score = max(score, 25)

    has_keshik = bool(_KESHIK_RE.search(normalized))
    has_night_account = bool(_NIGHT_ACCOUNT_RE.search(normalized))
    if has_keshik and has_night_account:
        tags.extend(("KESHIK", "NIGHT_ACCOUNT"))
        score = max(score, 60)
    else:
        if has_keshik:
            tags.append("KESHIK")
            score = max(score, 45)
        if has_night_account:
            tags.append("NIGHT_ACCOUNT")
            score = max(score, 25)

    if _BESHARTE_SETTLEMENT_RE.search(normalized):
        tags.append("BESHARTE_SETTLEMENT")
        score = max(score, 45)
    elif re.search(r"(?<![آ-ی])(?:به\s*شرط|بشرط|شرط|مشروط)(?![آ-ی])", normalized):
        tags.append("EXPLICIT_CONDITION")
        score = max(score, 45)

    if _LOW_BANK_LIMIT_OR_MULTI_ACCOUNT_RE.search(normalized):
        tags.append("BANK_LIMIT_OR_MULTI_ACCOUNT")
        score = max(score, 25)

    if re.search(r"آخر\s*وقت|اخر\s*وقت", normalized):
        tags.append("END_OF_DAY_SETTLEMENT")
        score = max(score, 25)

    if is_takht_single_account(normalized):
        tags.append("SINGLE_ACCOUNT")
        score = max(score, 85)

    # Note: pure QUANTITY_EXECUTION (`یجا`, `یکجا`, `یه جا`) keeps severity 0 per R08.
    return score > 0, score, tuple(dict.fromkeys(tags))


def masked_condition_model_text(value: str) -> str:
    """Return a bounded, number-redacted string suitable for research models."""

    normalized = normalize_offer_text(value)[:512]
    return _MODEL_SPACE_RE.sub(" ", _MODEL_NUMBER_RE.sub("<NUM>", normalized)).strip()


def semantic_condition_alias_spans(
    text: str,
    phrase: str,
    *,
    allowed_families: Iterable[str] = (),
) -> tuple[tuple[int, int], ...]:
    """Resolve a canonical review phrase to high-precision raw abbreviations.

    The returned offsets always point into normalized source text.  This is
    deliberately a closed alias contract rather than fuzzy matching: owner
    review may write the semantic phrase ``شب حساب`` while the offer contains
    ``ش ح``, but no unrelated paraphrase is allowed to manufacture a span.
    """

    normalized_phrase = normalize_offer_text(
        _REVIEW_FORMAT_CONTROL_RE.sub("", str(phrase or ""))
    )
    compact_phrase = normalized_phrase.replace(" ", "")
    aliases: dict[str, tuple[str, re.Pattern[str]]] = {
        "تک حساب": ("PAYMENT_ACCOUNT", _SINGLE_ACCOUNT_RE),
        "تک خساب": ("PAYMENT_ACCOUNT", _SINGLE_ACCOUNT_RE),
        "شب حساب": ("SETTLEMENT_PROCESS", _NIGHT_ACCOUNT_RE),
        "شبخساب": ("SETTLEMENT_PROCESS", _NIGHT_ACCOUNT_RE),
        "حساب شب": ("SETTLEMENT_PROCESS", _NIGHT_ACCOUNT_RE),
        "حساب امشب": ("SETTLEMENT_PROCESS", _NIGHT_ACCOUNT_RE),
    }
    alias = aliases.get(normalized_phrase)
    compact_aliases = {
        "تکحساب": aliases["تک حساب"],
        "تکخساب": aliases["تک خساب"],
        "شبحساب": aliases["شب حساب"],
    }
    if alias is None:
        alias = compact_aliases.get(compact_phrase)
    if alias is None:
        return ()
    family, pattern = alias
    allowed = {str(item).strip().upper() for item in allowed_families}
    if allowed and family not in allowed:
        return ()
    normalized_text = normalize_offer_text(text)[:512]
    return tuple(match.span() for match in pattern.finditer(normalized_text))


def _merge_spans(spans: Iterable[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    ordered = sorted({(max(0, int(a)), max(0, int(b))) for a, b in spans if b > a})
    merged: list[list[int]] = []
    for start, end in ordered:
        if not merged or start > merged[-1][1] + 1:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    return tuple((start, end) for start, end in merged)


def _strip_spans(text: str, spans: Iterable[tuple[int, int]]) -> str:
    pieces: list[str] = []
    cursor = 0
    for start, end in _merge_spans(spans):
        pieces.append(text[cursor:start])
        pieces.append(" ")
        cursor = end
    pieces.append(text[cursor:])
    return _MODEL_SPACE_RE.sub(" ", "".join(pieces)).strip(" -،,:؛")


def _condition_text(text: str, spans: Iterable[tuple[int, int]]) -> str:
    fragments = [text[start:end].strip(" -،,:؛") for start, end in _merge_spans(spans)]
    return " | ".join(fragment for fragment in fragments if fragment)


def _tehran_time(value: datetime | str) -> datetime:
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise TypeError("offer_condition_event_time_invalid")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(ZoneInfo("Asia/Tehran"))


def market_session_phase(
    event_time_utc: datetime | str,
    *,
    market_open_minute: int = DEFAULT_MARKET_OPEN_MINUTE,
    market_close_minute: int = DEFAULT_MARKET_CLOSE_MINUTE,
) -> str:
    local = _tehran_time(event_time_utc)
    if local.weekday() in {3, 4}:  # Thursday/Friday in the project market calendar.
        return "OFF_DAY"
    minute = local.hour * 60 + local.minute
    if minute < market_open_minute:
        return "PRE_OPEN"
    if minute < market_open_minute + 60:
        return "OPENING_FIRST_HOUR"
    if minute < market_open_minute + 180:
        return "MID_SESSION"
    if minute < market_close_minute:
        return "LATE_SESSION"
    return "AFTER_HOURS"


def _canonical_deadline_minute(match: re.Match[str]) -> int | None:
    groups = match.groupdict()
    hour_text = groups.get("hour")
    hour_word = str(groups.get("hour_word") or "")
    hour = int(hour_text) if hour_text is not None else _HOUR_WORDS.get(hour_word)
    if hour is None:
        return None
    minute = int(groups.get("minute") or 0)
    daypart = str(groups.get("daypart") or "")
    if hour > 23:
        return None
    if daypart in {"ظهر", "عصر", "شب"} and hour < 12:
        hour += 12
    elif not daypart and 1 <= hour <= 7:
        # Coin traders commonly write `فیش تا 2` for 14:00.  Preserve the
        # interpreted clock as a separate auditable feature.
        hour += 12
    if hour == 24:
        hour = 0
    return hour * 60 + minute


def _deadline_features(
    text: str,
    event_time_utc: datetime | str,
) -> tuple[int | None, int | None, str, tuple[tuple[int, int], ...]]:
    matches = list(_DEADLINE_RE.finditer(text))
    reverse_matches = list(_REVERSE_CLOCK_DEADLINE_RE.finditer(text))
    bare_daypart_matches = list(_BARE_DAYPART_DEADLINE_RE.finditer(text))
    relative_matches = list(_RELATIVE_DEADLINE_RE.finditer(text))
    if not matches and not reverse_matches and not bare_daypart_matches and not relative_matches:
        return None, None, "NO_DEADLINE", ()
    local = _tehran_time(event_time_utc)
    event_minute = local.hour * 60 + local.minute
    if relative_matches and (
        not matches or relative_matches[0].start() < matches[0].start()
    ):
        match = relative_matches[0]
        relative_text = match.group("relative_hour")
        relative_word = str(match.group("relative_word") or "")
        if relative_word == "نیم":
            horizon = 30
        else:
            hours = (
                int(relative_text)
                if relative_text is not None
                else 1
                if relative_word == "یه"
                else _HOUR_WORDS.get(relative_word)
            )
            if hours is None or not 1 <= hours <= 8:
                return None, None, "AMBIGUOUS", (match.span(),)
            horizon = hours * 60
        deadline = (event_minute + horizon) % (24 * 60)
        bucket = "LE_60_MIN" if horizon <= 60 else "BETWEEN_61_AND_180_MIN" if horizon <= 180 else "GT_180_MIN"
        return deadline, horizon, bucket, (match.span(),)
    all_clock_matches = [*matches, *reverse_matches, *bare_daypart_matches]
    first_clock = min(all_clock_matches, key=lambda m: m.start())
    deadline = _canonical_deadline_minute(first_clock)
    if deadline is None:
        return None, None, "AMBIGUOUS", tuple(match.span() for match in all_clock_matches)
    horizon = deadline - event_minute
    if horizon < 0:
        bucket = "PAST_OR_AMBIGUOUS"
    elif horizon <= 60:
        bucket = "LE_60_MIN"
    elif horizon <= 180:
        bucket = "BETWEEN_61_AND_180_MIN"
    else:
        bucket = "GT_180_MIN"
    return deadline, horizon, bucket, tuple(match.span() for match in all_clock_matches)


def extract_offer_conditions(
    text: str,
    *,
    event_time_utc: datetime | str,
    settlement_term: str,
    trade_form: str,
    market_open_minute: int = DEFAULT_MARKET_OPEN_MINUTE,
    market_close_minute: int = DEFAULT_MARKET_CLOSE_MINUTE,
) -> OfferConditionAxes:
    normalized = normalize_offer_text(text)
    settlement = str(settlement_term or "UNKNOWN").strip().upper()
    form = str(trade_form or "UNKNOWN").strip().upper()
    families: list[str] = []
    spans: list[tuple[int, int]] = []
    for family, pattern in _FAMILY_PATTERNS:
        matches = list(pattern.finditer(normalized))
        if not matches:
            continue
        families.append(family)
        spans.extend(match.span() for match in matches)
    deadline, horizon, deadline_bucket, deadline_spans = _deadline_features(
        normalized,
        event_time_utc,
    )
    if deadline_spans:
        families.append("PAYMENT_DEADLINE")
    spans.extend(deadline_spans)
    merged_spans = _merge_spans(spans)
    ordered_families = tuple(family for family in CONDITION_FAMILIES if family in families)
    has_condition = bool(ordered_families)
    phase = market_session_phase(
        event_time_utc,
        market_open_minute=market_open_minute,
        market_close_minute=market_close_minute,
    )
    family_key = "+".join(ordered_families) if ordered_families else "UNCONDITIONAL"
    composite = "|".join(
        (
            f"SETTLEMENT={settlement}",
            f"FORM={form}",
            f"SESSION={phase}",
            f"FAMILY={family_key}",
            f"DEADLINE={deadline_bucket}",
        )
    )
    confidence = (
        "HIGH"
        if has_condition and any(family != "OTHER_EXPLICIT" for family in ordered_families)
        else "REVIEW_REQUIRED"
        if has_condition
        else "NO_EXPLICIT_CONDITION"
    )
    is_pricing_cond, severity_score, _tags = score_offer_condition_severity(
        normalized,
        event_time_utc=event_time_utc,
        settlement_term=settlement,
        trade_form=form,
    )
    return OfferConditionAxes(
        taxonomy_version=CONDITION_TAXONOMY_VERSION,
        has_condition=has_condition,
        condition_families=ordered_families,
        settlement_term=settlement,
        trade_form=form,
        market_session_phase=phase,
        deadline_clock_minute=deadline,
        deadline_horizon_minutes=horizon,
        deadline_horizon_bucket=deadline_bucket,
        composite_class=composite,
        extraction_confidence=confidence,
        condition_text=_condition_text(normalized, merged_spans),
        offer_core_text=_strip_spans(normalized, merged_spans),
        condition_spans=merged_spans,
        condition_severity_score=severity_score,
        is_pricing_conditional=is_pricing_cond,
    )


__all__ = [
    "CONDITION_FAMILIES",
    "CONDITION_TAXONOMY_VERSION",
    "DEFAULT_MARKET_CLOSE_MINUTE",
    "DEFAULT_MARKET_OPEN_MINUTE",
    "OfferConditionAxes",
    "condition_exclusion_spans",
    "extract_offer_conditions",
    "has_whole_only_quantity_restriction",
    "is_takht_single_account",
    "market_session_phase",
    "masked_condition_model_text",
    "normalize_offer_text",
    "score_offer_condition_severity",
    "semantic_condition_alias_spans",
]
