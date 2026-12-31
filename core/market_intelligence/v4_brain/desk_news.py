"""Desk 5 (`NEWS_EVENTS`) — 5 clean pods, fast hygiene gate, anti-desensitization & estimator bridge.

Fixes carried over from the V3.5 forensic audit:
- Macro release timing uses ``0 <= delta_ep`` (fixes bug where exact release minute was skipped).
- Domain resolver no longer blind-defaults global headlines to ``IRAN``.
- English geopolitics/macro regexes properly match plurals (sanctions, tariffs, strikes, talks, cuts, hikes, etc.).
- Denial / retraction detection runs BEFORE cluster deduplication so denials are never dropped.
- Anti-desensitization baseline floor protects L4 sanctions/military/war/central-bank severity
  against temporary market numbness.
- Separate Tehran vs Herat settlement regimes (``tg_tahliil_farzad`` closures/keshik do NOT alter Herat).
- Optional CBI gold-bar / coin auction flags exposed cleanly to ``coin_rate_engine.py``.
- Reads legacy ``news_intel.sqlite3`` & ``macro_calendar.sqlite3`` strictly read-only (``?mode=ro``).
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Mapping, Sequence

from .contracts import (
    DEFAULT_MACRO_V33_DB,
    DEFAULT_NEWS_V33_DB,
    V4_ESTIMATOR_CONTEXT_JSON,
    desk_db_path,
    is_finite_number,
)
from .db_store import (
    init_desk_db,
    insert_desk_head_signal,
    insert_market_state,
    insert_pod_signal,
    log_desk_audit,
    open_db,
)

# Working RSS replacements verified conceptually for the two EIA 403 feeds
EIA_REPLACEMENT_RSS_NOTE = (
    "rss_eia_press & rss_eia_energy returned HTTP 403 on www.eia.gov/rss/*.xml; "
    "use OilPrice / Reuters Energy / Google News EIA RSS queries or EIA API v2."
)

# ---------------------------------------------------------------------------
# Compiled domain / shock / hygiene patterns (plural-safe EN + FA)
# ---------------------------------------------------------------------------

_FA_TRANSLATE = str.maketrans({
    "ي": "ی",
    "ك": "ک",
    "ۀ": "ه",
    "ة": "ه",
    "أ": "ا",
    "إ": "ا",
    "آ": "آ",
    "ؤ": "و",
    "ئ": "ی",
    "\u200c": " ",
    "\u200f": "",
    "\u200e": "",
})
_FA_DIACRITICS_RE = re.compile(r"[\u064b-\u065f\u0670\u0654\u0655]")


def normalize_news_text(text: str) -> str:
    """Normalize Persian/Arabic variants, ZWNJ, and diacritics before regex checks."""
    cleaned = _FA_DIACRITICS_RE.sub("", str(text or "")).translate(_FA_TRANSLATE)
    return re.sub(r"\s+", " ", cleaned).strip()


_IRAN_BAZAAR_CLOSURE_RE = re.compile(
    r"(?:"
    r"تعطیل|تعطیلی|کشیک|شعب\s*کشیک|پله\s*فردا|ته\s*مال|"
    r"بلوکه|تسویه|جابجا|جابه\s*جا|افتاد\s*شنبه|بازار\s*تهران\s*بسته|"
    r"بانک\s*ها\s*تعطیل|بانک\s*مرکزی|آلودگی\s*هوا|برودت\s*هوا|"
    r"کمبود\s*برق|قطعی\s*برق|ساعات\s*کاری|اتاق\s*اصناف|اتحادیه\s*طلا"
    r")",
    re.IGNORECASE,
)

_HERAT_CHANNEL_RE = re.compile(r"(?:هرات|افغانستان|بازار\s*هرات|حواله\s*هرات)", re.IGNORECASE)

_CBI_GOLD_BAR_AUCTION_RE = re.compile(
    r"(?:حراج\s*(?:[\d۰-۹]+\s*(?:قطعه|تخته)?\s*)?شمش|شمش\s*طلا.*مرکز\s*مبادله|مرکز\s*مبادله.*شمش|پیش\s*فروش\s*شمش)",
    re.IGNORECASE,
)

_CBI_COIN_AUCTION_RE = re.compile(
    r"(?:حراج\s*سکه|پیش\s*فروش\s*سکه|سکه\s*مرکز\s*مبادله|مرکز\s*مبادله.*سکه|عرضه\s*سکه\s*بانک\s*مرکزی|سکه\s*تمام.*مبادله)",
    re.IGNORECASE,
)

_CBI_FAQ_RECAP_RE = re.compile(
    r"(?:چه\s*کسانی|چقدر\s*شد|چگونه\s*بخر|پایان\s*یافت|بسته\s*شد|برگزار\s*شد|معامله\s*شد|گروه\s*های\s*مجاز)",
    re.IGNORECASE,
)

_NON_TIMED_MACRO_SOURCES = frozenset({
    "sidecar_iran_domestic",
    "recurring_watch_ir_auction",
    "macro_calendar_sidecar",
})
_NON_TIMED_MACRO_SOURCE_PREFIXES = ("sidecar_", "recurring_")


def _is_timed_global_macro_event(ev: Mapping[str, Any]) -> bool:
    """Exclude synthetic recurring reminders and domestic sidecar news articles."""
    src = str(ev.get("source") or "").strip().lower()
    if src in _NON_TIMED_MACRO_SOURCES or src.startswith(_NON_TIMED_MACRO_SOURCE_PREFIXES):
        return False
    country = str(ev.get("country") or "").strip().upper()
    if country == "IR":
        return False
    return True

_KESHIK_RE = re.compile(r"(?:شعب?\s*کشیک|کشیک\s*بانک|بانک\s*های\s*کشیک|کشیک\s*فعال)", re.IGNORECASE)
_SETTLEMENT_SHIFT_RE = re.compile(
    r"(?:ته\s*مال|افتاد\s*(?:شنبه|یکشنبه|دوشنبه|سه\s*شنبه|چهارشنبه)|"
    r"پله\s*فردا\s*تعطیل|بلوکه\s*ندارد|تسویه\s*به\s*تعویق|تعطیلی\s*تسویه|"
    r"عدم\s*تسویه|تغییر\s*روز\s*تسویه)",
    re.IGNORECASE,
)

_DENIAL_RE = re.compile(
    r"(?:\b(?:deny|denies|denied|denial|retract|retracts|retracted|retraction|false\s+report|"
    r"fake\s+news|refutes|refuted|walks\s+back|disputes|not\s+true|debunked)\b|"
    r"تکذیب|شایعه\s*است|خبر\s*نادرست|تایید\s*نشد|غیر\s*واقعی)",
    re.IGNORECASE,
)

_GLOBAL_MACRO_EN_RE = re.compile(
    r"\b(?:fed|fomc|powell|federal\s+reserve|ecb|lagarde|boj|ueda|boe|snb|boc|pboc|"
    r"cpi|pce|nfp|payroll(?:s)?|unemployment|gdp|pmi|ism|ppi|retail\s+sales|consumer\s+confidence|"
    r"rate\s+cut(?:s)?|rate\s+hike(?:s)?|interest\s+rate(?:s)?|inflation|yield(?:s)?|"
    r"treasur(?:y|ies)|dxy|us10y|gold|xau|bullion|silver|copper|aluminum|lme|crude|oil|brent|wti|opec|"
    r"eia|inventor(?:y|ies)|tariff(?:s)?|trade\s+truce|export(?:s)?|stimulus|bond(?:s)?|auction(?:s)?|"
    r"hawkish|dovish|recession|stagflation|shutdown|debt\s+ceiling|jobs\s+report|jobless\s+claims|"
    r"tech\s+stocks|bessent|mine\s+shutdown|squeeze|natural\s+gas)\b",
    re.IGNORECASE,
)

_GEOPOLITICS_L4_EN_RE = re.compile(
    r"\b(?:sanction(?:s)?|missile(?:s)?|strike(?:s)?|airstrike(?:s)?|attack(?:s|ed)?|"
    r"war|ceasefire|invasion|escalat(?:e|es|ed|ion)|nuclear|strait\s+of\s+hormuz|"
    r"blockade|embargo|retaliat(?:e|es|ed|ion)|emergency\s+meeting|coup|assassination|"
    r"peace\s+talk(?:s)?|negotiation(?:s)?|deal\s+collaps(?:e|es|ed)|snapback|ofac|treasury\s+sanction(?:s)?|"
    r"drone(?:s)?|tanker(?:s)?|shipping\s+attack(?:s)?|oil\s+facility|houthi(?:s)?|hezbollah)\b",
    re.IGNORECASE,
)

_IRAN_SHOCK_FA_RE = re.compile(
    r"(?:تنگه\s*هرمز.*(?:حمله|انفجار|بست|توقیف|نفتکش|موشک|پهپاد)|"
    r"(?:حمله|انفجار|آتش\s*سوزی)\s*(?:در|نزدیک|به)?\s*(?:نفتکش|مخزن\s*نفت|پالایشگاه|تاسیسات\s*نفتی|بندر|پایگاه\s*آمریکا|ریاض|ایران|کویت|تهران)|"
    r"مورد\s*حمله\s*(?:موشکی|هوایی|پهپادی|نظامی)?\s*قرار\s*گرفت|"
    r"به\s*(?:ایران|اسراییل|آمریکا|پایگاه|کوبا|ریاض|صنعا|یمن|لبنان|عراق|کویت)\s*حمله\s*(?:کرد|شد)|"
    r"(?:صنعا|بیروت|تهران|بغداد|ریاض)\s*بمباران\s*شد|"
    r"درهم\s*کوبیده|پایگاه\s*علی\s*السالم|"
    r"حمله\s*(?:موشکی|هوایی|پهپادی|نظامی|اسراییل|آمریکا|به\s*نفتکش|به\s*تاسیسات|به\s*پایگاه)|"
    r"موشک\s*(?:باران|شلیک|اصابت)|"
    r"اسنپ\s*بک|مکانیسم\s*ماشه|تحریم\s*جدید|اعلان\s*جنگ|آغاز\s*جنگ|آتش\s*بس\s*(?:برقرار|امضا|اعلام|شکست)|"
    r"ترور\s*(?:مقام|فرمانده|رهبر|سفیر)|بصره\s*متوقف|"
    r"توافق\s*هسته\s*ای|لغو\s*تحریم|استقراض\s*از\s*بانک\s*مرکزی)",
    re.IGNORECASE,
)

# Reject cumulative multi-month summaries, earnings & podcasts from live CBI / L4 shock flags
_NON_BREAKING_SUMMARY_RE = re.compile(
    r"(?:\b(?:podcast|freight\s+rates?|profits?\s+soar|quarterly\s+earnings|earnings\s+beat|"
    r"full[- ]year\s+results|explainer|opinion:|analysis:|weekly\s+preview)\b|"
    r"پادکست|طی\s*(?:\d+|یک|دو|سه|چهار|پنج|شش|هفت|هشت|نه|ده|یازده|دوازده)\s*ماه|"
    r"در\s*(?:\d+|یک|دو|سه|چهار|پنج|شش|هفت|هشت|نه|ده|یازده|دوازده)\s*ماه|"
    r"عملکرد\s*(?:\d+|یک|دو|سه|چهار|پنج|شش|هفت|هشت|نه|ده|یازده|دوازده)\s*ماهه|"
    r"از\s*ابتدای\s*سال|گزارش\s*فصلی)",
    re.IGNORECASE,
)

_IRAN_MACRO_FA_RE = re.compile(
    r"(?:تحریم|اسنپ\s*بک|مکانیسم\s*ماشه|مذاکره|مذاکرات|توافق|برجام|آتش\s*بس|"
    r"جنگ|حمله|موشک|پهپاد|تنگه\s*هرمز|تورم|نرخ\s*بهره|نرخ\s*ارز|دلار|طلا|سکه|آبشده|"
    r"انس|اونس|فدرال\s*رزرو|نرخ\s*تسهیلات|اوراق|صادرات\s*نفت|نفت\s*برنت|اروپا|آمریکا|"
    r"اسراییل|همتی|فرزین|پزشکیان|ترامپ|پوتین|بانک\s*مرکزی|تتر|رمز\s*ارز|ارز\s*ترجیحی|"
    r"نیما|توافقی|مبادله|کالابرگ|بودجه|کسری\s*بودجه|نقدینگی|گمرک|تعرفه|"
    r"نفتکش|انفجار|سپاه|سنتکام|پالایشگاه|خزانه\s*داری)",
    re.IGNORECASE,
)

_SPORTS_LIFESTYLE_NOISE_RE = re.compile(
    r"(?:\b(?:football|soccer|premier\s+league|champions\s+league|nba|nfl|celebrity|movie|"
    r"oscars|recipe|horoscope|weather\s+forecast|iphone|gaming|playstation|netflix)\b|"
    r"(?:^|\s)(?:فوتبال|لیگ\s*برتر|پرسپولیس|استقلال|سینما|بازیگر|فیلم|سریال|کنسرت|"
    r"فال|آشپزی|هواشناسی|ورزش|والیبال|بسکتبال|مسابقات\s*کشتی|کشتی\s*گیر|خودروی\s*لوکس|"
    r"گوشی\s*موبایل|آیفون)(?:\s|$|[،.!:]))",
    re.IGNORECASE,
)

_LOW_VALUE_OPINION_RE = re.compile(
    r"(?:\b(?:price\s+forecast|bullish\s+wedge|technical\s+analysis|what\s+really\s+matters|"
    r"rarely\s+lasted|airlines?\s+flew|suicides?|iata\s+says|study\s+finds|institute\s+for\s+the\s+study|"
    r"iran\s+update,|beyond\s+netanyahu|faces\s+key\s+test|coils\s+in|outlook:|weekly\s+preview|"
    r"how\s+to\s+trade|opinion:|analysis:|explainer:|podcast|webinar|sponsored|editorial|"
    r"what\s+happens\s+if|"
    r"history\s+of|why\s+did|will\s+israel.s\s+next\s+leader|no\s+desire\s+for\s+nuclear|"
    r"capability\s+but\s+no|arrives\s+in\s+baghdad|china\s+firm|aerospace\s+firm)\b|"
    r"چگونه\s*معادله|ضرورت\s*حفظ\s*ثبات|در\s*شرایط\s*دشوار\s*کشور|یادداشت|تحلیل\s*روز|"
    r"پیش\s*بینی\s*قیمت|چرا\s*باید|نگاهی\s*به|بررسی\s*علت|مصاحبه\s*با|گفتگو\s*با)",
    re.IGNORECASE,
)

# Priority Iranian bazaar telegram channels whose policy/closure posts must achieve 100% recall
PRIORITY_BAZAAR_SOURCES = frozenset({
    "tg_tahliil_farzad",
    "tg_cbi",
    "tg_tgju",
    "rss_cbi",
    "rss_ice",
})

TIER1_MACRO_SOURCES = frozenset({
    "rss_fed",
    "rss_ecb",
    "rss_boj",
    "rss_boe",
    "rss_snb",
    "rss_boc",
    "rss_eia_press",
    "rss_eia_energy",
    "rss_bls",
    "rss_treasury",
})

GLOBAL_SOURCE_HINTS = (
    "reuters", "bloomberg", "wsj", "ft_", "cnbc", "fed", "ecb", "boj", "boe", "snb",
    "boc", "eia", "aljazeera", "gnews_gold", "gnews_metals", "gnews_energy",
    "gnews_equities", "gnews_global_macro", "marketwatch", "investing", "kitco", "fxstreet",
)

IRAN_SOURCE_HINTS = (
    "donya", "ecoiran", "isna", "irna", "fars", "tasnim", "khabar_fouri",
    "entekhab", "tahliil_farzad", "cbi", "tgju", "gnews_iran", "eghtesad",
)


def resolve_news_domain(source_id: str, title: str, body: str = "") -> str:
    """Fix V3.5 bug: never blindly default global news items to IRAN."""
    sid = (source_id or "").lower()
    text = normalize_news_text(f"{title} {body[:400]}")
    if any(h in sid for h in IRAN_SOURCE_HINTS):
        return "IRAN"
    if any(h in sid for h in GLOBAL_SOURCE_HINTS):
        return "GLOBAL"
    # Language / keyword fallback when source_id is generic
    has_persian = bool(re.search(r"[\u0600-\u06FF]", text))
    if has_persian:
        if _GLOBAL_MACRO_EN_RE.search(text) and not _IRAN_BAZAAR_CLOSURE_RE.search(text):
            return "GLOBAL"
        return "IRAN"
    if _GEOPOLITICS_L4_EN_RE.search(text) and "iran" in text.lower():
        return "IRAN_GLOBAL"
    if _GLOBAL_MACRO_EN_RE.search(text) or _GEOPOLITICS_L4_EN_RE.search(text):
        return "GLOBAL"
    return "GLOBAL"


def detect_denial_before_dedup(title: str, body: str = "") -> bool:
    """Run normalized headline-only denial/retraction detection BEFORE cluster deduplication.

    Scanning body text caused genuine attacks mentioning e.g. 'Pentagon denies civilian
    casualties' to be dropped as denials.
    """
    norm = normalize_news_text(title)
    return bool(_DENIAL_RE.search(norm))


_RETROSPECTIVE_SPEECH_RE = re.compile(
    r"(?:تعیین\s*کننده\s*بود|در\s*آغاز\s*جنگ|سالگرد|حماسه\s*حضور|سخنان|تاکید\s*کرد|"
    r"بوده\s*است|اعلام\s*کرده\s*بود|گفت\s*[:：].*(?:بود|شد|کرد)|"
    r"\b(?:anniversary|remembering|reflects\s+on|history\s+of|castro)\b)",
    re.IGNORECASE,
)
_OFFICIAL_SPEAKER_PREFIX_RE = re.compile(r"^[^:：]{2,35}[:：]\s*")
_LEADING_DECOR_RE = re.compile(r"^[^\w\u0600-\u06FF]+")
_ACTIVE_MIL_SPEAKER_RE = re.compile(
    r"^(?:فوری|سپاه|ارتش|نیروی\s*دریایی|سنتکام|پنتاگون|بنیاد|"
    r"breaking|urgent|flash|just\s*in|reuters|bloomberg|ap|afp|رویترز|بلومبرگ|الجزیره)",
    re.IGNORECASE,
)

_DEESC_OR_NON_IRAN_RE = re.compile(
    r"(?:\b(?:what\s+happens\s+if|rules?\s+out|no\s+immediate|no\s+\w+\s+attack\s+plan|eases?\s+.*concerns?|"
    r"seeks?\s+(?:criminal\s+)?(?:prosecution|probe)|criminal\s+probe|derailed|failed\s+to|"
    r"had\s+planned|last-minute.*order|may\s+decide|vows?|condemns?|claims?|says?\s+.*lying|"
    r"oil\s+prices?\s+(?:fall|edge\s+lower|stabilize))\b|"
    r"مانع\s*از|برنامه\s*ریزی\s*کرده\s*بود|قرار\s*بود|لغو\s*حمله|فرصت.*حمله.*از\s*دست|"
    r"هیچ\s*چیز\s*فوری|فعلا\s*برنامه\s*ای|ادعای|گزافه\s*گویی|پشت\s*پرده|خواستار\s*سکوت|"
    r"توافق\s*محرمانه|قصد\s*حمله.*داشت|دستور.*داده\s*بود|نگفتم\s*حمله|واکنش|جزییات\s*تازه|"
    r"آخرین\s*اخبار|استقراض|ارزیابی\s*تایمز|"
    r"گزارش\s*مربوط\s*به|بسیار\s*خوب\s*است|خبر\s*نداشتم)",
    re.IGNORECASE,
)

_HIGH_KEEP_EXTRA_RE = re.compile(
    r"(?:(?:انفجار|منفجر\s*شد|آتش\s*سوزی|آتش\s*گرفت|طعمه\s*حریق|طعمه\s*مین|مین\s*(?:های\s*)?دریایی).{0,55}(?:نفتکش|تنگه\s*هرمز|جزیره\s*غنم|خصب|متخلف)|"
    r"(?:نفتکش|تنگه\s*هرمز|متخلف|پنجمین|چهارمین).{0,55}(?:انفجار|منفجر\s*شد|آتش\s*سوزی|آتش\s*گرفت|طعمه\s*حریق|مین\s*(?:های\s*)?دریایی)|"
    r"عقب\s*نشینی\s*کردند.{0,45}تنگه\s*هرمز|"
    r"تنگه\s*هرمز.{0,45}عقب\s*نشینی|"
    r"(?:هدف\s*)?حملات\s*(?:موشکی|هوایی|پهپادی|نظامی)|انفجار\s*هایی\s*در|حمله\s*ای\s*دقیق\s*علیه|"
    r"\b(?:tanker(?:s)?|vessel(?:s)?)\b.{0,55}\b(?:explos(?:ion|ive)s?|explod\w*|mine(?:s)?|fire|struck|hit|attack\w*|rocked)|"
    r"\bhormuz\b.{0,55}\b(?:mine(?:s)?|tanker|explos(?:ion|ive)s?|explod\w*|fire|war|close[sd]?|closing|shut(?:s|ting)?|block(?:s|ed|ing)?)|"
    r"\b(?:close[sd]?|closing|shut(?:s|ting)?|block(?:s|ed|ing)?)\b.{0,35}\bhormuz\b|"
    r"\b(?:cruise\s+missile|shot\s+down|war\s+live)\b)",
    re.IGNORECASE,
)

_SANCTION_RELEVANT_TARGET_RE = re.compile(
    r"\b(?:iran|iranian|tehran|irgc|oil|crude|tanker(?:s)?|hormuz|shipping|refiner(?:y|ies)|gold|bullion|central\s+bank|cbi|gulf|middle\s+east)\b",
    re.IGNORECASE,
)

_IRAN_GEO_ANCHOR_RE = re.compile(
    r"(?:\b(?:iran|iranian|tehran|hormuz|irgc|kharg|cbi)\b|"
    r"ایران|تهران|هرمز|سپاه|خارک|خارگ|بانک\s*مرکزی|ریاض|منامه|بحرین|کویت|بصره|عسلویه|پارس\s*جنوبی)",
    re.IGNORECASE,
)

_NON_IRAN_GEO_RE = re.compile(
    r"(?:\b(?:after\s+u\.?s\.?\s+strikes?\s+on\s+cuba|strike\s+on\s+cuba|cuba|havana|castro|kyiv|ukraine|russia(?:n)?|finland|venezuela)\b|"
    r"کوبا|هاوانا|کاسترو|اوکراین|کی\s*یف|روسیه|مسکو|فنلاند|ونزویلا)",
    re.IGNORECASE,
)

_L4_AI_THEMES = frozenset({
    "DIRECT_MILITARY_ESCALATION",
    "HORMUZ_MARITIME_INCIDENTS",
    "IRAN_CBI_FX_POLICY",
    "FED_RATE_POLICY",
})

_TOPIC_STOPWORDS = frozenset({
    "the", "and", "for", "from", "with", "that", "this", "over", "after", "near",
    "says", "said", "report", "reports", "reported", "new", "more", "into", "off",
    "در", "از", "به", "با", "که", "این", "است", "شد", "شدند", "کرد", "کردند",
    "برای", "تکذیب", "شایعه", "خبر", "فوری", "گزارش", "اعلام", "مورد", "قرار",
    "denies", "denied", "denial", "retract", "retracted", "false", "fake", "news",
})


def _topic_tokens(text: str) -> set[str]:
    norm = normalize_news_text(text).lower()
    return {
        tok for tok in re.findall(r"[a-z0-9\u0600-\u06FF]{3,}", norm)
        if tok not in _TOPIC_STOPWORDS
    }


def compute_anti_desensitization_floor(
    title: str,
    body: str = "",
    *,
    is_denial: bool = False,
) -> float:
    """Minimum baseline severity (0..1) preventing recent tape numbness from muting TRUE L4 shocks.

    Guardrail 0: denials/retractions NEVER arm L4 shocks (capped at ``0.25``).
    Rejects retrospective speeches, speaker quotes, speculation, and irrelevant third-country
    sanctions so unanalyzed Stage-2 L4 masking fires ONLY on genuine breaking shocks.
    """
    t = normalize_news_text(title)
    if is_denial:
        return 0.25 if (_GEOPOLITICS_L4_EN_RE.search(t) or _IRAN_SHOCK_FA_RE.search(t)) else 0.10
    if _NON_BREAKING_SUMMARY_RE.search(t) or _DEESC_OR_NON_IRAN_RE.search(t) or _RETROSPECTIVE_SPEECH_RE.search(t):
        return 0.0
    if _NON_IRAN_GEO_RE.search(t) and not _IRAN_GEO_ANCHOR_RE.search(t):
        return 0.0
    t_core = _LEADING_DECOR_RE.sub("", t)
    m_spk = _OFFICIAL_SPEAKER_PREFIX_RE.match(t_core)
    if m_spk and not _ACTIVE_MIL_SPEAKER_RE.match(t_core) and "فوری" not in m_spk.group(0):
        # Commemorative / political quotes like "عارف: ... در آغاز جنگ ..." must not arm L4!
        return 0.0
    # Strict compound kinetic / major-sanction triggers requiring Iran/ME/commodity target!
    sanctions_hit = bool(
        re.search(
            r"\b(?:snapback\s+sanctions?|new\s+(?:us|u\.s\.|eu)\s+sanctions?|"
            r"(?:us|u\.s\.|uk|eu|treasury|ofac)\s+(?:imposes?|slaps?|announces?|unveils?)\s+(?:new\s+)?sanctions?)\b",
            t,
            re.IGNORECASE,
        )
        and _SANCTION_RELEVANT_TARGET_RE.search(t)
    )
    en_l4 = sanctions_hit or bool(re.search(
        r"\b(?:"
        r"strait\s+of\s+hormuz\s+(?:closed|closure|blockade)|"
        r"hormuz\s+(?:blockade|closed|closure)|"
        r"(?:close[sd]?|closing|shut(?:s|ting)?|block(?:s|ed|ing)?)\s+(?:the\s+)?(?:strait\s+of\s+)?hormuz|"
        r"emergency\s+(?:fed\s+)?rate\s+(?:cut|hike)|"
        r"(?:iran|israel|us|u\.s\.)\s+(?:launches?\s+missiles?|bombs?|airstrikes?\s+on)\s+(?:iran|israel|tehran|riyadh|bahrain|kuwait)|"
        r"(?:missile(?:s)?|airstrike(?:s)?|drone(?:s)?)\s+(?:strike(?:s)?|hit(?:s)?)\s+(?:iran|iranian|tehran|kharg|israel|riyadh|bahrain|oil\s+(?:terminal|facility)|refiner(?:y|ies))|"
        r"(?:israel|iran|us|u\.s\.)[- ]?(?:iran|israel)?\s+ceasefire\s+(?:reached|announced|signed|collapses?|breaks?)|"
        r"gaza\s+ceasefire\s+(?:reached|announced|signed|collapses?|breaks?)"
        r")\b",
        t,
        re.IGNORECASE,
    ))
    fa_l4 = bool(re.search(
        r"(?:اسنپ\s*بک|مکانیسم\s*ماشه|تحریم\s*جدید(?:\s*علیه\s*ایران)?|"
        r"تنگه\s*هرمز\s*(?:بسته\s*شد|مسدود\s*شد)|"
        r"آتش\s*بس\s*(?:برقرار\s*شد|امضا\s*شد|اعلام\s*شد|شکست)|"
        r"(?:فوری\s*/?\s*)?(?:ریاض|تهران|بحرین|منامه|پایگاه\s*آمریکا|پایگاه\s*هوایی|تاسیسات\s*نفتی|پالایشگاه)\s*(?:مورد\s*حمله|هدف\s*حملات\s*موشکی|بمباران\s*شد)|"
        r"انفجار\s*(?:یک|دو|سه|چهار|پنج|\d+)?\s*نفتکش.*تنگه\s*هرمز|"
        r"(?:یک|دو|سه|چهار|پنج|پنجمین|\d+)?\s*نفتکش.*(?:منفجر\s*شد|طعمه\s*حریق).*تنگه\s*هرمز|"
        r"اعلان\s*جنگ|آغاز\s*جنگ\s*(?:رسمی|علیه|شروع\s*شد))",
        t,
        re.IGNORECASE,
    ))
    if en_l4 or fa_l4:
        return 0.80
    if _GLOBAL_MACRO_EN_RE.search(t) and re.search(
        r"\b(?:fomc|cpi|nfp|payroll(?:s)?|rate\s+cut(?:s)?|rate\s+hike(?:s)?|boj|ecb|powell|ueda|"
        r"trade\s+truce|mine\s+shutdown|natural\s+gas\s+futures\s+(?:plunge|surge))\b",
        t,
        re.IGNORECASE,
    ):
        return 0.65
    if _CBI_COIN_AUCTION_RE.search(t) or _CBI_GOLD_BAR_AUCTION_RE.search(t):
        return 0.60
    return 0.0


@dataclass(frozen=True)
class HygieneDecision:
    keep_for_ai: bool
    reason: str
    domain: str
    is_denial: bool
    is_bazaar_policy: bool
    is_settlement_shift: bool
    is_keshik: bool
    cbi_gold_bar_auction: bool
    cbi_coin_auction: bool
    anti_desensitization_floor: float
    score: float


def pre_ai_hygiene_filter(item: Mapping[str, Any]) -> HygieneDecision:
    """Fast deterministic pre-AI gate.

    Goal: cut >=70% of LOW/NOISE while keeping HIGH >=99%,
    `tg_tahliil_farzad` closure/settlement/keshik = 100%, and Tier-1 macro/CBI = 100%.
    """
    source_id = str(item.get("source_id") or "").lower()
    raw_title = str(item.get("title") or "")
    raw_body = str(item.get("body") or "")
    title = normalize_news_text(raw_title)
    body = normalize_news_text(raw_body[:700])
    raw_domain = str(item.get("domain") or "").strip()
    domain = raw_domain.upper() if raw_domain.upper() in {"IRAN", "GLOBAL", "IRAN_GLOBAL"} else resolve_news_domain(source_id, title, body)
    tier = int(item.get("tier") or 3)
    text = f"{title} {body}"

    is_denial = detect_denial_before_dedup(title, body)
    is_keshik = bool(_KESHIK_RE.search(text))
    is_settlement_shift = bool(_SETTLEMENT_SHIFT_RE.search(text))
    is_bazaar_policy = bool(
        _IRAN_BAZAAR_CLOSURE_RE.search(text)
        or is_keshik
        or is_settlement_shift
        or bool(item.get("is_bazaar_policy"))
    )
    _not_cbi_noise = bool(_NON_BREAKING_SUMMARY_RE.search(title)) or bool(_CBI_FAQ_RECAP_RE.search(title))
    _is_sidecar_auction = source_id == "macro_calendar_sidecar"
    cbi_bar = bool(_CBI_GOLD_BAR_AUCTION_RE.search(text)) and not _not_cbi_noise and not _is_sidecar_auction
    cbi_coin = bool(_CBI_COIN_AUCTION_RE.search(text)) and not _not_cbi_noise and not _is_sidecar_auction
    floor = compute_anti_desensitization_floor(title, body, is_denial=is_denial)

    # Hard KEEP Rule 1: Priority Iranian bazaar/policy sources for closure/keshik/settlement
    if source_id in PRIORITY_BAZAAR_SOURCES and (
        is_bazaar_policy or is_keshik or is_settlement_shift or cbi_bar or cbi_coin or is_denial
    ):
        return HygieneDecision(
            True, "KEEP_PRIORITY_BAZAAR_POLICY", domain, is_denial, True,
            is_settlement_shift, is_keshik, cbi_bar, cbi_coin,
            floor if is_denial else max(floor, 0.65), 1.0,
        )

    # Hard KEEP Rule 2: tg_tahliil_farzad breaking/closure/settlement/shock posts
    if source_id == "tg_tahliil_farzad":
        if is_bazaar_policy or is_keshik or is_settlement_shift or cbi_bar or cbi_coin or _IRAN_SHOCK_FA_RE.search(text) or re.search(
            r"ترامپ|فدرال|تعطیل|کشیک|تسویه|فردایی|پله|ته\s*مال|بلوکه|حادثه|انفجار|نفتکش",
            text,
        ):
            return HygieneDecision(
                True, "KEEP_TAHLIIL_FARZAD_CRITICAL", domain, is_denial, is_bazaar_policy,
                is_settlement_shift, is_keshik, cbi_bar, cbi_coin,
                floor if is_denial else max(floor, 0.55), 0.95,
            )

    # Hard KEEP Rule 3: CBI gold-bar or coin auctions from ANY source
    if cbi_bar or cbi_coin:
        return HygieneDecision(
            True, "KEEP_CBI_AUCTION", domain, is_denial, True,
            is_settlement_shift, is_keshik, cbi_bar, cbi_coin,
            floor if is_denial else max(floor, 0.60), 0.92,
        )

    # Hard KEEP Rule 4: Tier-1 central bank / macro official feeds
    if source_id in TIER1_MACRO_SOURCES:
        return HygieneDecision(
            True, "KEEP_TIER1_MACRO_SOURCE", domain, is_denial, is_bazaar_policy,
            is_settlement_shift, is_keshik, cbi_bar, cbi_coin,
            floor if is_denial else max(floor, 0.65), 0.95,
        )

    # Hard DROP obvious retrospective/opinion/commentary noise (unless CBI/closure/policy above)
    if _LOW_VALUE_OPINION_RE.search(title):
        return HygieneDecision(
            False, "DROP_LOW_VALUE_OPINION", domain, is_denial, is_bazaar_policy,
            is_settlement_shift, is_keshik, cbi_bar, cbi_coin, 0.0, 0.05,
        )

    # Hard KEEP Rule 5: Stage-1 high-recall keep for breaking Iran/Hormuz/ME events (DO NOT inflate L4 floor!)
    if _IRAN_SHOCK_FA_RE.search(title):
        return HygieneDecision(
            True, "KEEP_IRAN_BREAKING_SHOCK", domain, is_denial, is_bazaar_policy,
            is_settlement_shift, is_keshik, cbi_bar, cbi_coin, floor, 0.95,
        )

    if _HIGH_KEEP_EXTRA_RE.search(title):
        return HygieneDecision(
            True, "KEEP_HIGH_IMPACT_EVENT", domain, is_denial, is_bazaar_policy,
            is_settlement_shift, is_keshik, cbi_bar, cbi_coin, floor, 0.90,
        )

    # Hard KEEP Rule 5b: Short Telegram colon-header posts (e.g. "سخنگوی دولت عراق:") — check body head
    if len(title) <= 45 and title.rstrip().endswith(":") and (
        _IRAN_SHOCK_FA_RE.search(body[:300]) or _HIGH_KEEP_EXTRA_RE.search(body[:300])
        or re.search(r"حمله|انفجار|موشک|پهپاد|نفتکش|تنگه\s*هرمز|تحریم|آتش\s*بس", body[:300])
    ):
        return HygieneDecision(
            True, "KEEP_TG_SHORT_HEADER", domain, is_denial, is_bazaar_policy,
            is_settlement_shift, is_keshik, cbi_bar, cbi_coin, floor, 0.90,
        )

    if floor >= 0.65:
        return HygieneDecision(
            True, "KEEP_ANTI_DESENSITIZATION_FLOOR", domain, is_denial, is_bazaar_policy,
            is_settlement_shift, is_keshik, cbi_bar, cbi_coin, floor, 0.90,
        )

    # Hard DROP obvious sports / lifestyle noise (check normalized title!)
    if _SPORTS_LIFESTYLE_NOISE_RE.search(title) and not is_bazaar_policy and not cbi_bar and not cbi_coin:
        return HygieneDecision(
            False, "DROP_SPORTS_LIFESTYLE", domain, is_denial, False,
            False, False, False, False, 0.0, 0.05,
        )

    # Focused headline-first relevance scoring
    score = 0.0
    title_l = title.lower()
    is_breaking_en_macro = bool(
        re.search(
            r"\b(?:fed\s+(?:cuts?|hikes?|holds?|raises?|signals?|decision|chair(?:man)?)|fomc|powell|cpi\s+(?:rises?|falls?|beats?|misses?|\d)|"
            r"pce\s+\d|nfp|payroll(?:s)?|jobless\s+claims|consumer\s+confidence|gdp\s+\d|"
            r"boj\s+(?:hikes?|holds?|raises?)|ecb\s+(?:cuts?|holds?)|boe\s+(?:unexpectedly|cuts?|holds?|leaves?)|ueda|lagarde|"
            r"reserve\s+bank.*gold\s+reserves|gold\s+reserves|"
            r"opec|eia\s+crude|rate\s+decision|rate\s+cut(?:s)?|rate\s+hike(?:s)?|rates\s+unchanged|"
            r"tariff(?:s)?|trade\s+truce|tech\s+stocks\s+(?:bounce|soar|plunge|tumble|rally|sink)|"
            r"copper\s+(?:climbs?|soars?|surges?|plunges?)|lme\s+aluminum|mine\s+shutdown|force\s+majeure|"
            r"bessent|gold\s+(?:surges?|plunges?|hits?|nears?|jumps?|tumbles?|soars?)|"
            r"oil\s+(?:surges?|plunges?|jumps?|soars?|spikes?)|"
            r"houthi\s+projectile|f-16\s+goes\s+down|blockade\s+against\s+iran|disables\s+cargo\s+ship|"
            r"strait\s+of\s+hormuz|"
            r"natural\s+gas\s+futures\s+(?:plunge|surge|soar|tumble))\b",
            title_l,
        )
    )
    is_breaking_fa_macro = bool(
        re.search(
            r"(?:اسنپ\s*بک|مذاکره\s*لغو|توافق\s*امضا|آتش\s*بس|تحریم\s*جدید|"
            r"نرخ\s*بهره|فدرال\s*رزرو|نرخ\s*ارز|تعطیلی|کشیک|حراج\s*سکه|حراج\s*شمش|"
            r"پیش\s*فروش\s*سکه|پالایشگاه.*کاهش|بارگیری\s*نفت.*متوقف|صادرات\s*نفت.*صفر|"
            r"تنگه\s*هرمز|وزیر\s*خزانه\s*داری|محموله\s*نفتی|کنترل\s*نفت\s*خام|"
            r"نخست\s*وزیر\s*(?:جدید\s*)?اسراییل|"
            r"(?:تهدید|حمله\s*احتمالی).{0,35}(?:حمله|تجاوز|هسته\s*ای|کوه\s*کلنگ|ایران)|"
            r"حملات\s*اوکراین.*نفت)",
            title,
        )
    )
    if is_breaking_en_macro or is_breaking_fa_macro:
        score += 0.85
    if _GEOPOLITICS_L4_EN_RE.search(title):
        score += 0.45
    if _GLOBAL_MACRO_EN_RE.search(title):
        score += 0.30
    if _IRAN_MACRO_FA_RE.search(title):
        score += 0.25
    if is_keshik or is_settlement_shift:
        score += 0.60
    if is_denial and (_GEOPOLITICS_L4_EN_RE.search(title) or _IRAN_MACRO_FA_RE.search(title)):
        score += 0.55
    if tier == 1:
        score += 0.20

    # Strict gate: drop ambient commentary unless strong headline event triggered
    keep = (is_breaking_en_macro or is_breaking_fa_macro or is_keshik or is_settlement_shift) or (
        score >= 0.90 and not _LOW_VALUE_OPINION_RE.search(title)
    )
    return HygieneDecision(
        keep,
        "KEEP_MARKET_RELEVANT" if keep else "DROP_LOW_TITLE_SIGNAL",
        domain,
        is_denial,
        is_bazaar_policy,
        is_settlement_shift,
        is_keshik,
        cbi_bar,
        cbi_coin,
        floor,
        score,
    )


# ---------------------------------------------------------------------------
# Pod 2: Macro calendar state (FIX: 0 <= delta_ep includes exact release minute!)
# ---------------------------------------------------------------------------


def macro_release_state_at(
    events: Sequence[Mapping[str, Any]],
    as_of_epoch: int,
    *,
    pre_window_sec: int = 3_600,
    post_window_sec: int = 3_600,
) -> dict[str, Any]:
    """Compute exact macro release state at ``as_of_epoch``.

    Fixes V3.5 bug where ``0 < delta_ep`` missed the exact release minute (``delta_ep == 0``).
    """
    ts = int(as_of_epoch)
    active_post: list[dict[str, Any]] = []
    upcoming: list[dict[str, Any]] = []

    for ev in events:
        if not _is_timed_global_macro_event(ev):
            continue
        ev_ep = int(ev.get("event_epoch") or 0)
        if ev_ep <= 0:
            continue
        delta = ts - ev_ep  # >=0 means released now or in the past
        importance = str(ev.get("importance") or "").upper()
        # Strict causality: only expose surprise_z once initial_actual_epoch <= as_of_epoch;
        # prefer initial_surprise_z until revised_actual_epoch <= ts (zero revision lookahead!)
        init_act_ep = int(ev.get("initial_actual_epoch") or 0)
        rev_act_ep = int(ev.get("revised_actual_epoch") or 0)
        if init_act_ep > 0 and init_act_ep >= ev_ep - 60 and init_act_ep <= ts:
            if rev_act_ep > 0 and rev_act_ep <= ts:
                sz_val = ev.get("surprise_z")
            elif rev_act_ep > ts:
                # Never fall back to a future revised surprise_z!
                sz_val = ev.get("initial_surprise_z")
            else:
                sz_val = ev.get("initial_surprise_z") if ev.get("initial_surprise_z") is not None else ev.get("surprise_z")
        else:
            sz_val = None
        is_exact = bool(ev.get("is_exact_time", 1))
        if 0 <= delta <= post_window_sec:
            active_post.append(
                {
                    "event_id": str(ev.get("event_id") or ""),
                    "source": str(ev.get("source") or ""),
                    "country": str(ev.get("country") or ""),
                    "title_en": str(ev.get("title_en") or ""),
                    "importance": importance,
                    "delta_sec": delta,
                    "surprise_z": sz_val,
                    "is_exact_time": is_exact,
                }
            )
        elif -pre_window_sec <= delta < 0:
            upcoming.append(
                {
                    "event_id": str(ev.get("event_id") or ""),
                    "source": str(ev.get("source") or ""),
                    "country": str(ev.get("country") or ""),
                    "title_en": str(ev.get("title_en") or ""),
                    "importance": importance,
                    "seconds_until": abs(delta),
                    "is_exact_time": is_exact,
                }
            )

    tier1_tags = {"HIGH", "CRITICAL", "TIER1", "RED_TIER1", "RED"}
    in_release_window = any(
        e["importance"] in tier1_tags and e.get("is_exact_time", True) for e in active_post
    )
    in_pre_event_window = any(
        e["importance"] in tier1_tags and e.get("is_exact_time", True) for e in upcoming
    )
    return {
        "as_of_epoch": ts,
        "in_release_window": in_release_window,
        "in_pre_event_window": in_pre_event_window,
        "active_post_events": active_post,
        "upcoming_events": upcoming,
    }


# ---------------------------------------------------------------------------
# Desk 5 Head Router + Estimator Context Snapshot + Standardized DB writer
# ---------------------------------------------------------------------------


def build_estimator_context_snapshot(
    *,
    as_of_epoch: int,
    tehran_settlement_regime: str = "NORMAL",
    herat_settlement_regime: str = "NORMAL",
    keshik_banks_active: bool = False,
    cbi_gold_bar_auction_flag: bool = False,
    cbi_coin_auction_flag: bool = False,
    l4_breaking_shock: bool = False,
    shock_severity: float = 0.0,
    shock_headline_fa: str = "",
    active_macro_release: bool = False,
    market_confirm_status: str = "NONE",
    ttl_sec: int = 3_600,
) -> dict[str, Any]:
    """Build JSON snapshot consumed optionally and fail-open by ``coin_rate_engine.py``."""
    return {
        "schema_version": "v4_estimator_news_ctx_1",
        "as_of_epoch": int(as_of_epoch),
        "expires_epoch": int(as_of_epoch) + int(ttl_sec),
        "tehran_settlement_regime": str(tehran_settlement_regime).upper(),
        "herat_settlement_regime": str(herat_settlement_regime).upper(),
        "keshik_banks_active": bool(keshik_banks_active),
        "cbi_gold_bar_auction_flag": bool(cbi_gold_bar_auction_flag),
        "cbi_coin_auction_flag": bool(cbi_coin_auction_flag),
        "l4_breaking_shock": bool(l4_breaking_shock),
        "shock_severity": (
            max(0.0, min(1.0, float(shock_severity)))
            if is_finite_number(shock_severity)
            else 0.0
        ),
        "shock_headline_fa": str(shock_headline_fa),
        "active_macro_release": bool(active_macro_release),
        "market_confirm_status": str(market_confirm_status).upper(),
    }


def write_estimator_context_snapshot(
    snapshot: Mapping[str, Any],
    *,
    output_path: Path | str = V4_ESTIMATOR_CONTEXT_JSON,
) -> Path:
    """Atomically persist the estimator news context snapshot using PID-scoped temp file."""
    import os

    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(dict(snapshot), ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(target)
    return target


def shock_mask_for_horizon(
    horizon_min: int,
    *,
    l4_breaking_shock: bool,
    active_macro_release: bool,
) -> dict[str, Any]:
    """Enforce Desk 5 30m/60m shock-masking policy."""
    triggered = bool(l4_breaking_shock or active_macro_release)
    if not triggered:
        return {"mask_active": False, "band_multiplier": 1.0, "policy": "NORMAL"}
    if int(horizon_min) in (30, 60):
        return {"mask_active": True, "band_multiplier": 1.6, "policy": "MASK_SHORT_HORIZON_30_60M"}
    return {"mask_active": False, "band_multiplier": 1.25, "policy": "WIDEN_LONG_HORIZON_BAND"}


def compute_causal_market_confirm_status(
    *,
    ohlcv_db: Path | str,
    as_of_epoch: int,
    shock_active: bool,
) -> str:
    """Compute causal closed-bar tape confirmation for active Desk 5 shocks/releases.

    Uses strictly closed 1m bars (``bar_close_epoch = bar_epoch + 60 <= as_of_epoch``).
    Returns one of ``NONE``, ``TAPE_CONFIRMED``, ``TAPE_PRICED_IN_FLAT``, or ``TAPE_PENDING_CLOSED``.
    """
    if not shock_active:
        return "NONE"
    import urllib.parse

    path = Path(ohlcv_db)
    if not path.exists():
        return "TAPE_PENDING_CLOSED"
    ts = int(as_of_epoch)
    max_bar_open = ts - 60
    min_bar_open = ts - 48 * 3_600 - 60
    series_specs = (
        ("ABSHODEH_PAPER_TOMORROW", 35.0, 75.0),
        ("HERAT_PAPER_TOMORROW", 35.0, 75.0),
        ("XAUUSD", 25.0, 50.0),
    )
    has_fresh_tape = False
    try:
        q_p = urllib.parse.quote(str(path.resolve()), safe="/:")
        con = sqlite3.connect(f"file:{q_p}?mode=ro", uri=True, timeout=10.0)
        try:
            for series_code, min_bps_floor, extreme_bps_floor in series_specs:
                rows = con.execute(
                    """
                    SELECT bar_epoch, close
                    FROM minute_bars
                    WHERE series_code = ?
                      AND close > 0
                      AND bar_epoch >= ?
                      AND bar_epoch <= ?
                    ORDER BY bar_epoch ASC
                    """,
                    (series_code, min_bar_open, max_bar_open),
                ).fetchall()
                if not rows:
                    continue
                closes_ep: list[int] = []
                prices: list[float] = []
                for b_ep, px in rows:
                    try:
                        ep_i = int(b_ep) + 60
                        px_f = float(px)
                    except (TypeError, ValueError):
                        continue
                    if ep_i <= ts and math.isfinite(px_f) and px_f > 0.0:
                        closes_ep.append(ep_i)
                        prices.append(px_f)
                if not closes_ep:
                    continue
                last_close_ep = closes_ep[-1]
                if (ts - last_close_ep) > 1_800:
                    continue
                has_fresh_tape = True
                last_px = prices[-1]

                # Realized absolute return across 15m, 30m, 60m ending at last_close_ep
                from bisect import bisect_right

                max_abs_bps = 0.0
                for w_sec in (900, 1_800, 3_600):
                    target_ep = last_close_ep - w_sec
                    idx = bisect_right(closes_ep, target_ep) - 1
                    if idx >= 0 and (target_ep - closes_ep[idx]) <= 900:
                        base_px = prices[idx]
                        if base_px > 0.0:
                            ret_bps = abs(math.log(last_px / base_px) * 10_000.0)
                            if math.isfinite(ret_bps) and ret_bps > max_abs_bps:
                                max_abs_bps = ret_bps

                # Causal trailing 30m volatility strictly on closed bars <= as_of_epoch - 3600
                # Skip overnight/closure gaps (> 45m) so closures do not inflate sigma_30m.
                vol_cut = ts - 3_600
                vol_rets: list[float] = []
                step_target = closes_ep[0]
                prev_px: float | None = None
                prev_ep: int | None = None
                for ep_i, px_f in zip(closes_ep, prices):
                    if ep_i > vol_cut:
                        break
                    if ep_i >= step_target:
                        if prev_px is not None and prev_px > 0.0 and prev_ep is not None and (ep_i - prev_ep) <= 2_700:
                            r = math.log(px_f / prev_px) * 10_000.0
                            if math.isfinite(r):
                                vol_rets.append(r)
                        prev_px = px_f
                        prev_ep = ep_i
                        step_target = ep_i + 1_800
                if len(vol_rets) >= 10:
                    mean_r = sum(vol_rets) / len(vol_rets)
                    var_r = sum((r - mean_r) ** 2 for r in vol_rets) / len(vol_rets)
                    sigma_30m = math.sqrt(var_r)
                else:
                    sigma_30m = min_bps_floor / 2.0

                if max_abs_bps >= extreme_bps_floor or (
                    max_abs_bps >= min_bps_floor and max_abs_bps >= 2.0 * sigma_30m
                ):
                    return "TAPE_CONFIRMED"
        finally:
            con.close()
    except Exception:
        return "TAPE_PENDING_CLOSED"
    return "TAPE_PRICED_IN_FLAT" if has_fresh_tape else "TAPE_PENDING_CLOSED"


def evaluate_desk_news_snapshot(
    *,
    as_of_epoch: int,
    news_items: Sequence[Mapping[str, Any]] = (),
    macro_events: Sequence[Mapping[str, Any]] = (),
    market_confirm_status: str = "NONE",
    db_path: Path | str | None = None,
    snapshot_path: Path | str | None = None,
    breaking_window_sec: int = 3_600,
    auction_window_sec: int = 6 * 3_600,
    policy_window_sec: int = 24 * 3_600,
) -> dict[str, Any]:
    """Run all 5 logical Desk 5 components with strict arrival-time causality & Guardrail 0."""
    ts = int(as_of_epoch)
    kept: list[tuple[Mapping[str, Any], HygieneDecision]] = []
    keshik = False
    settlement_shifted = False
    herat_shifted = False
    cbi_bar = False
    cbi_coin = False
    max_floor = 0.0
    shock_headline = ""
    shock_candidates: list[tuple[float, int, int, str, Any, set[str]]] = []
    denial_count = 0

    _herat_closed_re = re.compile(r"هرات\s*(?:تعطیل|بسته|تسویه.*(?:افتاد|تغییر))", re.IGNORECASE)
    _tehran_closed_re = re.compile(r"(?:بازار\s*تهران|بانک\s*ها|پله\s*فردا|بازار\s*طلا)\s*(?:تهران\s*)?(?:فردا|امروز)?\s*(?:تعطیل|بسته|افتاد)", re.IGNORECASE)
    _neg_closed_re = re.compile(r"(?:تعطیل\s*(?:نیست|نشده|اعلام\s*نشده)|لغو\s*تعطیلی|(?:خبر|شایعه)\s*(?:تعطیلی|کشیک).*(?:تکذیب|صحیح\s*نیست))", re.IGNORECASE)
    _edu_only_re = re.compile(r"(?:مدارس|مدرسه|دانشگاه|خوابگاه|دانشجو)", re.IGNORECASE)
    _herat_open_re = re.compile(r"هرات\s*(?:فردا|امروز)?\s*(?:باز|فعال)", re.IGNORECASE)
    _tehran_shift_re = re.compile(r"(?:تهران|ته\s*مال|پله\s*فردا)", re.IGNORECASE)
    denial_events: list[tuple[int, int, Any, set[str]]] = []

    for item in news_items:
        pub_ep = int(item.get("published_epoch") or 0)
        fet_ep = int(item.get("fetched_epoch") or 0)
        seen_ep = max(pub_ep, fet_ep) if (pub_ep > 0 or fet_ep > 0) else 0
        # Strict causal gate: reject future-arrived items!
        if seen_ep > 0 and seen_ep > ts:
            continue
        # Separate freshness from causality: use cluster first-seen published_epoch when causally known
        # so reposts/follow-ups of an older cluster do NOT re-arm L4 shock for 8+ hours!
        c_pub_raw = item.get("cluster_published_epoch")
        c_pub_i = 0
        if c_pub_raw is not None:
            try:
                cv = int(c_pub_raw)
                if 0 < cv <= ts:
                    c_pub_i = cv
            except (TypeError, ValueError):
                c_pub_i = 0
        if c_pub_i > 0:
            fresh_ep = min(pub_ep, c_pub_i) if pub_ep > 0 else c_pub_i
        else:
            fresh_ep = pub_ep if pub_ep > 0 else seen_ep
        # Event timestamp used strictly for denial ordering (separate from cluster freshness!)
        event_ep = pub_ep if pub_ep > 0 else seen_ep
        age_sec = (ts - fresh_ep) if fresh_ep > 0 else 0
        if fresh_ep > 0 and (age_sec < 0 or age_sec > policy_window_sec):
            continue

        dec = pre_ai_hygiene_filter(item)
        title_s = str(item.get("title") or "")
        norm_title = normalize_news_text(title_s)
        cid_item = item.get("cluster_id")

        # Enforce strict causal AI check BEFORE hygiene skip so valid tier-2 Persian denials
        # and AI DENIED/CANCELLED verdicts are NEVER dropped before retracting shocks (H10-3!)
        raw_a_ep = item.get("ai_analyzed_epoch")
        has_causal_ai = False
        if raw_a_ep is not None:
            try:
                has_causal_ai = (0 < int(raw_a_ep) <= ts)
            except (TypeError, ValueError):
                has_causal_ai = False

        if has_causal_ai:
            ai_rel = str(item.get("ai_relevance") or "").upper()
            ai_status = str(item.get("ai_event_status") or "").upper()
            ai_ladder = str(item.get("ai_action_ladder") or "").upper()
            ai_esc = str(item.get("ai_escalation_level") or "").upper()
            ai_theme = str(item.get("ai_event_theme") or "").upper()
        else:
            ai_rel = ai_status = ai_ladder = ai_esc = ai_theme = ""

        if dec.is_denial or ai_status in ("DENIED", "CANCELLED"):
            denial_count += 1
            if fresh_ep == 0 or age_sec <= policy_window_sec:
                d_ai_ep = int(raw_a_ep) if (has_causal_ai and ai_status in ("DENIED", "CANCELLED")) else 0
                denial_events.append((event_ep, d_ai_ep, cid_item, _topic_tokens(title_s)))
            # Guardrail 0: denials NEVER arm keshik, settlement_shifted, CBI flags, or L4 shocks!
            continue

        if not dec.keep_for_ai:
            continue
        kept.append((item, dec))

        norm_tb = normalize_news_text(f"{title_s} {str(item.get('body') or '')[:500]}")
        is_neg_closed = bool(_neg_closed_re.search(norm_tb))
        if dec.is_keshik and not is_neg_closed:
            keshik = True
        is_edu_only = bool(_edu_only_re.search(norm_tb)) and not bool(
            re.search(r"(?:بانک\s*ها|بازار\s*تهران|پله\s*فردا)\s*(?:تهران\s*)?(?:فردا|امروز)?\s*تعطیل", norm_tb)
        )
        if (dec.is_settlement_shift or dec.is_bazaar_policy) and not is_neg_closed and not is_edu_only:
            if _tehran_closed_re.search(norm_tb):
                settlement_shifted = True
            if _herat_closed_re.search(norm_tb):
                herat_shifted = True
            if dec.is_settlement_shift and not _tehran_closed_re.search(norm_tb) and not _herat_closed_re.search(norm_tb):
                if _HERAT_CHANNEL_RE.search(norm_tb) and not _herat_open_re.search(norm_tb) and not _tehran_shift_re.search(norm_tb):
                    herat_shifted = True
                else:
                    settlement_shifted = True
        if fresh_ep == 0 or age_sec <= auction_window_sec:
            if dec.cbi_gold_bar_auction:
                cbi_bar = True
            if dec.cbi_coin_auction:
                cbi_coin = True

        # Two-tier L4 shock decision (ends regex whack-a-mole!):
        # - Requires fresh_ep > 0 (untimestamped items never arm L4!)
        # - Causally analyzed items use structured AI verdict (action_ladder/escalation_level/theme)
        # - Unanalyzed breaking items fall back to strict anti-desensitization breaking floor
        # - Unanalyzed FILTERED_NOISE rows NEVER arm breaking shocks
        if fresh_ep > 0 and age_sec <= breaking_window_sec:
            raw_filter_status = str(item.get("filter_status") or "").strip().upper()
            if has_causal_ai:
                geo_text = norm_title
                if len(norm_title) <= 45 and norm_title.rstrip().endswith(":"):
                    geo_text = f"{norm_title} {normalize_news_text(str(item.get('body') or '')[:250])}"
                is_non_iran_geo = (
                    ai_theme != "FED_RATE_POLICY"
                    and bool(_NON_IRAN_GEO_RE.search(geo_text))
                    and not bool(_IRAN_GEO_ANCHOR_RE.search(geo_text))
                )
                if is_non_iran_geo:
                    fl = 0.0
                elif (
                    ai_rel == "HIGH"
                    and ai_esc == "REGIME_SHIFT"
                    and ai_status in ("OCCURRED", "")
                    and (ai_ladder == "L4_KINETIC_CLOSURE" or ai_theme in _L4_AI_THEMES)
                ):
                    fl = 0.85
                elif ai_rel == "HIGH" and ai_status in ("OCCURRED", "") and ai_esc != "DE_ESCALATION_SHIFT":
                    fl = 0.65
                else:
                    fl = 0.0
            elif raw_filter_status == "FILTERED_NOISE":
                fl = 0.0
            else:
                fl = dec.anti_desensitization_floor

            if fl > 0.0:
                t_clean = title_s.strip()
                if len(t_clean) <= 45 and t_clean.endswith(":"):
                    body_lines = [
                        re.sub(r"\s+", " ", ln).strip()
                        for ln in str(item.get("body") or "").splitlines()
                    ]
                    body_snip = next((ln for ln in body_lines if ln), "")
                    hl_disp = f"{t_clean} {body_snip}".strip()[:180] if body_snip else title_s[:180]
                else:
                    hl_disp = title_s[:180]
                shock_candidates.append(
                    (fl, fresh_ep, event_ep, hl_disp, cid_item, _topic_tokens(title_s))
                )

    # Scoped denial retraction per candidate against cluster origin fresh_ep (c_fep)
    # so reposts of an already-denied cluster NEVER resurrect l4_breaking_shock (fixes H10-2!)
    retracted_l4 = False
    surviving: list[tuple[float, int, int, str, Any, set[str]]] = []
    for cand in shock_candidates:
        c_fl, c_fep, c_eep, _c_hl, c_cid, c_toks = cand
        is_retracted = False
        if c_fep > 0 and c_fl >= 0.70 and denial_events:
            for d_ep, d_ai_ep, d_cid, d_toks in denial_events:
                same_cluster = (c_cid is not None and d_cid is not None and str(c_cid) == str(d_cid))
                shared_tokens = len(c_toks & d_toks)
                if same_cluster:
                    if max(d_ep, d_ai_ep) <= c_fep:
                        continue
                    is_retracted = True
                    retracted_l4 = True
                    break
                if shared_tokens >= 2 and d_ep > c_fep:
                    is_retracted = True
                    retracted_l4 = True
                    break
        if not is_retracted:
            surviving.append(cand)

    if surviving:
        best = max(surviving, key=lambda c: (c[0], c[1]))
        max_floor = max(best[0], 0.25 if retracted_l4 else 0.0)
        shock_headline = best[3]
    elif retracted_l4:
        max_floor = 0.25
        shock_headline = ""

    tehran_regime = (
        "SETTLEMENT_SHIFTED" if settlement_shifted
        else "KESHIK_ACTIVE" if keshik
        else "NORMAL"
    )
    herat_regime = "SETTLEMENT_SHIFTED" if herat_shifted else "NORMAL"
    macro_state = macro_release_state_at(macro_events, ts)
    l4_shock = max_floor >= 0.70

    est_snapshot = build_estimator_context_snapshot(
        as_of_epoch=ts,
        tehran_settlement_regime=tehran_regime,
        herat_settlement_regime=herat_regime,
        keshik_banks_active=keshik,
        cbi_gold_bar_auction_flag=cbi_bar,
        cbi_coin_auction_flag=cbi_coin,
        l4_breaking_shock=l4_shock,
        shock_severity=max_floor,
        shock_headline_fa=shock_headline,
        active_macro_release=bool(macro_state["in_release_window"]),
        market_confirm_status=market_confirm_status,
    )

    if snapshot_path is not None:
        write_estimator_context_snapshot(est_snapshot, output_path=snapshot_path)

    target_db = Path(db_path) if db_path is not None else desk_db_path("NEWS_EVENTS")
    if db_path is not None:
        init_desk_db(target_db)
        with open_db(target_db) as con:
            insert_market_state(
                con,
                origin_epoch=ts,
                desk_key="NEWS_EVENTS",
                session="CONTINUOUS_24X7",
                is_open=True,
                warmup_phase="OPEN",
                warmup_weight=1.0,
                spot_value=max_floor,
                spot_source="NEWS_SEVERITY_FLOOR",
                regime=tehran_regime,
                parity_valid=True,
                shock_mask_active=(l4_shock or bool(macro_state["in_release_window"])),
                meta={"kept_count": len(kept), "total_count": len(news_items)},
            )
            for h in (30, 60, 120, 240):
                mask = shock_mask_for_horizon(
                    h,
                    l4_breaking_shock=l4_shock,
                    active_macro_release=bool(macro_state["in_release_window"]),
                )
                insert_pod_signal(
                    con,
                    origin_epoch=ts,
                    horizon_min=h,
                    desk_key="NEWS_EVENTS",
                    pod_id="NEWS_POD1_IRAN_BAZAAR_POLICY",
                    model_id="v4_policy_rules_1",
                    pred_return_bps=0.0,
                    pred_direction="NEUTRAL",
                    pred_prob=1.0 if (keshik or settlement_shifted or cbi_bar or cbi_coin) else 0.5,
                    is_directional_vote=False,
                    shock_mask_active=bool(mask["mask_active"]),
                    features={
                        "tehran_settlement_regime": tehran_regime,
                        "herat_settlement_regime": herat_regime,
                        "keshik_banks_active": keshik,
                        "cbi_gold_bar_auction_flag": cbi_bar,
                        "cbi_coin_auction_flag": cbi_coin,
                    },
                )
                insert_pod_signal(
                    con,
                    origin_epoch=ts,
                    horizon_min=h,
                    desk_key="NEWS_EVENTS",
                    pod_id="NEWS_POD2_GLOBAL_MACRO_CALENDAR",
                    model_id="v4_macro_cal_1",
                    pred_return_bps=0.0,
                    pred_direction="NEUTRAL",
                    pred_prob=0.8 if macro_state["in_release_window"] else 0.5,
                    is_directional_vote=False,
                    shock_mask_active=bool(macro_state["in_release_window"]),
                    features={"in_release_window": macro_state["in_release_window"], "upcoming": len(macro_state["upcoming_events"])},
                )
                insert_pod_signal(
                    con,
                    origin_epoch=ts,
                    horizon_min=h,
                    desk_key="NEWS_EVENTS",
                    pod_id="NEWS_POD3_GEOPOLITICS_SHOCK",
                    model_id="v4_geo_floor_1",
                    pred_return_bps=0.0,
                    pred_direction="NEUTRAL",
                    pred_prob=max(0.5, min(1.0, max_floor)),
                    is_directional_vote=False,
                    shock_mask_active=l4_shock,
                    features={"anti_desensitization_floor": max_floor},
                )
                insert_pod_signal(
                    con,
                    origin_epoch=ts,
                    horizon_min=h,
                    desk_key="NEWS_EVENTS",
                    pod_id="NEWS_POD4_HYGIENE_TAPE_GATE",
                    model_id="v4_hygiene_1",
                    pred_return_bps=0.0,
                    pred_direction="NEUTRAL",
                    pred_prob=0.5,
                    is_directional_vote=False,
                    shock_mask_active=bool(mask["mask_active"]),
                    features={"kept": len(kept), "total": len(news_items), "market_confirm_status": market_confirm_status},
                )
                insert_desk_head_signal(
                    con,
                    origin_epoch=ts,
                    horizon_min=h,
                    desk_key="NEWS_EVENTS",
                    head_id="NEWS_DESK_HEAD_ROUTER",
                    model_id="v4_news_router_1",
                    pred_return_bps=0.0,
                    pred_direction="NEUTRAL",
                    pred_prob=max(0.5, min(1.0, max_floor)),
                    weights=mask,
                    reasoning_fa=shock_headline,
                )
            con.execute(
                "UPDATE pod_signals_ledger SET outcome_status = 'INFO_ONLY' WHERE outcome_status = 'PENDING'"
            )
            con.execute(
                "UPDATE desk_head_ledger SET outcome_status = 'INFO_ONLY' WHERE outcome_status = 'PENDING'"
            )
            log_desk_audit(
                con,
                desk_key="NEWS_EVENTS",
                level="INFO",
                event_code="DESK5_SNAPSHOT",
                message=f"kept={len(kept)}/{len(news_items)} tehran={tehran_regime} l4={l4_shock}",
                ts_epoch=ts,
            )

    return {
        "as_of_epoch": ts,
        "kept_count": len(kept),
        "total_count": len(news_items),
        "tehran_settlement_regime": tehran_regime,
        "herat_settlement_regime": herat_regime,
        "keshik_banks_active": keshik,
        "cbi_gold_bar_auction_flag": cbi_bar,
        "cbi_coin_auction_flag": cbi_coin,
        "l4_breaking_shock": l4_shock,
        "shock_severity": max_floor,
        "macro_state": macro_state,
        "estimator_snapshot": est_snapshot,
    }


def load_legacy_news_readonly(
    *,
    news_db_path: Path | str = DEFAULT_NEWS_V33_DB,
    since_epoch: int | None = None,
    until_epoch: int | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Read raw news items + latest cluster AI relevance strictly read-only with SQL pushdown."""
    import urllib.parse
    path = Path(news_db_path)
    q_p = urllib.parse.quote(str(path.resolve()), safe="/:")
    con = sqlite3.connect(f"file:{q_p}?mode=ro", uri=True, timeout=30.0)
    con.row_factory = sqlite3.Row
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if since_epoch is not None:
            clauses.append("r.published_epoch >= ?")
            params.append(int(since_epoch))
        if until_epoch is not None:
            clauses.append("r.published_epoch <= ?")
            params.append(int(until_epoch))
            clauses.append("(r.fetched_epoch = 0 OR r.fetched_epoch <= ?)")
            params.append(int(until_epoch))
        clauses.append("(r.filter_status IS NULL OR r.filter_status != 'FILTERED_NOISE' OR r.is_bazaar_policy = 1)")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order_dir = "DESC" if limit is not None else "ASC"
        has_clusters_tbl = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='news_clusters'"
        ).fetchone() is not None
        cap_ep = int(until_epoch) if until_epoch is not None else 2_147_483_647
        if has_clusters_tbl:
            cluster_sel = "CASE WHEN c.published_epoch <= ? THEN c.published_epoch ELSE NULL END AS cluster_published_epoch,"
            cluster_join = "LEFT JOIN news_clusters c ON c.cluster_id = r.cluster_id"
            all_params = [cap_ep] * 9 + params
        else:
            cluster_sel = "NULL AS cluster_published_epoch,"
            cluster_join = ""
            all_params = [cap_ep] * 8 + params
        sql = f"""
            SELECT r.raw_id, r.source_id, r.domain, r.source_type, r.tier,
                   r.reliability, r.language, r.title, r.body,
                   r.published_epoch, r.fetched_epoch, r.relevance_score, r.is_bazaar_policy,
                   r.filter_status, r.cluster_id,
                   {cluster_sel}
                   CASE WHEN a.analyzed_epoch <= ? THEN a.analyzed_epoch ELSE NULL END AS ai_analyzed_epoch,
                   CASE WHEN a.analyzed_epoch <= ? THEN a.relevance ELSE NULL END AS ai_relevance,
                   CASE WHEN a.analyzed_epoch <= ? THEN a.category ELSE NULL END AS ai_category,
                   CASE WHEN a.analyzed_epoch <= ? THEN a.telegram_worthy ELSE NULL END AS ai_tg_worthy,
                   CASE WHEN a.analyzed_epoch <= ? THEN a.event_status ELSE NULL END AS ai_event_status,
                   CASE WHEN a.analyzed_epoch <= ? THEN a.action_ladder ELSE NULL END AS ai_action_ladder,
                   CASE WHEN a.analyzed_epoch <= ? THEN a.escalation_level ELSE NULL END AS ai_escalation_level,
                   CASE WHEN a.analyzed_epoch <= ? THEN a.event_theme ELSE NULL END AS ai_event_theme
            FROM news_raw_items r
            {cluster_join}
            LEFT JOIN news_analyses a ON a.cluster_id = r.cluster_id
            {where_sql}
            ORDER BY r.published_epoch {order_dir}
        """
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        rows = [dict(row) for row in con.execute(sql, all_params).fetchall()]
        if limit is not None:
            rows.reverse()
        return rows
    finally:
        con.close()


def load_legacy_macro_events_readonly(
    *,
    macro_db_path: Path | str = DEFAULT_MACRO_V33_DB,
) -> list[dict[str, Any]]:
    """Read macro calendar events strictly read-only."""
    import urllib.parse
    path = Path(macro_db_path)
    q_p = urllib.parse.quote(str(path.resolve()), safe="/:")
    con = sqlite3.connect(f"file:{q_p}?mode=ro", uri=True, timeout=30.0)
    con.row_factory = sqlite3.Row
    try:
        return [
            dict(row)
            for row in con.execute(
                "SELECT * FROM macro_calendar_events ORDER BY event_epoch ASC"
            ).fetchall()
        ]
    finally:
        con.close()
