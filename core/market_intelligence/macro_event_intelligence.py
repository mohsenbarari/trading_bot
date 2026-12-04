"""Two-step macro & geopolitical event intelligence for private gold (stdlib only).

The melted-gold V2 models explain *where* the channel price is going; they know
nothing about the calendar.  This module adds the missing causal context:

* **Step 1 (historical)** — an empirical four-year event study (``2023``–``2026``,
  ``34,401`` one-hour XAUUSD candles) of how each major event family has actually
  moved gold, expressed in ``bps`` so it can be re-priced at the live ounce and
  melted-gold quote.
* **Step 2 (pre-release evidence)** — the released indicators that lead a
  flagship event (ADP, ISM employment, Challenger, jobless claims, JOLTs, PPI,
  UoM inflation, and the Iranian FX/coin premium) are scored into explicit
  bullish/bearish votes so the operator sees *why* the bias points where it does.

Every runtime path here is pure Python: the ``coin-estimator`` container and the
``market-processor`` container do not install ``numpy``/``pandas``.  Nothing in
this module writes to the estimator model tree; the caller supplies the explicit
sidecar path.  ``EstimatorSnapshotV2`` is never touched.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import html
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Iterable, Mapping, Sequence
import xml.etree.ElementTree as ElementTree
from email.utils import parsedate_to_datetime


MACRO_INTELLIGENCE_SCHEMA = "private_gold_macro_event_intelligence/v1"
MACRO_SIDECAR_FILENAME = "latest-macro-event-intelligence.json"
MACRO_CUSTOM_IRAN_EVENTS_FILENAME = "iran-custom-events.json"

DEFAULT_XAU_USD = 3645.0
DEFAULT_MELTED_TOMAN = 114_200_000
HISTORICAL_STUDY_LABEL_FA = "۲۰۲۳ تا ۲۰۲۶"
HISTORICAL_CANDLE_COUNT = 34_401
TEHRAN_OFFSET = timedelta(hours=3, minutes=30)

# Iran abandoned daylight saving time in 2022, so a single fixed offset is the
# correct Tehran wall clock for the whole 2023-2026 study window.
TEHRAN_TZ = timezone(TEHRAN_OFFSET, "Asia/Tehran")

RETENTION_LOOKBACK_DAYS = 10
CALENDAR_PAST_DAYS = 9
CALENDAR_FUTURE_DAYS = 10
CALENDAR_DISPLAY_MAX_ROWS = 25

REGION_META: dict[str, dict[str, str]] = {
    "US": {"label_fa": "آمریکا", "currency": "USD"},
    "EU": {"label_fa": "اروپا", "currency": "EUR"},
    "DE": {"label_fa": "آلمان / اروپا", "currency": "EUR"},
    "CN": {"label_fa": "چین", "currency": "CNY"},
    "JP": {"label_fa": "ژاپن", "currency": "JPY"},
    "GB": {"label_fa": "بریتانیا", "currency": "GBP"},
    "SG": {"label_fa": "سنگاپور", "currency": "SGD"},
    "CH": {"label_fa": "سوئیس", "currency": "CHF"},
    "CA": {"label_fa": "کانادا", "currency": "CAD"},
    "AU": {"label_fa": "استرالیا", "currency": "AUD"},
    "GLOBAL": {"label_fa": "جهانی / اوپک", "currency": "USD"},
    "IR": {"label_fa": "ایران", "currency": "IRT"},
}

REGION_ORDER: tuple[str, ...] = (
    "US",
    "EU",
    "DE",
    "CN",
    "JP",
    "GB",
    "SG",
    "CH",
    "CA",
    "AU",
    "GLOBAL",
    "IR",
)

GOLD_POLARITY_LABELS_FA: dict[str, str] = {
    "INVERSE_GOLD": "معکوس — داده قوی‌تر ← فشار نزولی بر اونس",
    "DIRECT_GOLD": "مستقیم — داده قوی‌تر ← حمایت از اونس",
    "MIXED_FX": "دوطرفه — وابسته به واکنش دلار",
    "DOMESTIC_BASIS_DAMPENER": "کاهنده حباب داخلی (بدون اثر بر اونس)",
    "DOMESTIC_FX_DAMPENER": "کاهنده فشار ارزی داخلی (بدون اثر بر اونس)",
}

GOLD_SIGNAL_LABELS_FA: dict[str, str] = {
    "BULLISH_GOLD": "حامی اونس (صعودی)",
    "BEARISH_GOLD": "فشار نزولی بر اونس",
    "NEUTRAL": "بی‌اثر / خنثی",
}

NET_GOLD_BIAS_LABELS_FA: dict[str, str] = {
    "BULLISH_XAU": "برآیند صعودی برای اونس و آبشده",
    "BEARISH_XAU": "برآیند نزولی برای اونس و آبشده",
    "TWO_WAY_VOLATILE": "نوسان دوطرفه — بدون جهت قطعی",
    "DOMESTIC_DAMPENER": "فشار کاهنده بر حباب داخلی",
}

NEWS_IMPACT_LABELS_FA: dict[str, str] = {
    "SUPPORTIVE": "حمایتی / صعودی",
    "DAMPENING": "فشار کاهنده حباب",
    "VOLATILE": "نوسانی / دوطرفه",
}

IMPORTANCE_LABELS_FA: dict[str, str] = {
    "HIGH": "بالا",
    "MEDIUM": "متوسط",
    "LOW": "کم",
}

DOMESTIC_POLARITIES = frozenset({"DOMESTIC_BASIS_DAMPENER", "DOMESTIC_FX_DAMPENER"})

_SCENARIO_CODES: tuple[str, ...] = ("BULLISH_GOLD", "INLINE", "BEARISH_GOLD")
_SCENARIO_LABELS_FA: dict[str, str] = {
    "BULLISH_GOLD": "شرایط حامی اونس",
    "INLINE": "مطابق انتظار",
    "BEARISH_GOLD": "شرایط فشار نزولی",
}
_DATA_COLUMN_LABELS_FA: tuple[str, ...] = (
    "بالاتر از پیش‌بینی",
    "مطابق انتظار",
    "پایین‌تر از پیش‌بینی",
)
_HORIZON_WEIGHTS: dict[str, float] = {"1h": 0.5, "4h": 1.0, "24h": 1.5}


# ---------------------------------------------------------------------------
# Empirical historical gold impact matrix (2023-2026, 34,401 1h XAUUSD candles)
# ---------------------------------------------------------------------------

HISTORICAL_GOLD_IMPACT_PROFILES: dict[str, dict[str, Any]] = {
    "US_NFP": {
        "code": "US_NFP",
        "title_en": "Non Farm Payrolls",
        "title_fa": "تغییرات اشتغال بخش غیرکشاورزی آمریکا (NFP)",
        "group": "US_JOBS",
        "countries": ("US",),
        "patterns": (
            "non farm payrolls",
            "non farm employment change",
            "nonfarm payrolls",
            "nfp",
        ),
        "priority": 100,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 37,
        "mean_abs_1h_bps": 43.9,
        "mean_abs_4h_bps": 64.0,
        "mean_4h_range_bps": 129.2,
        "mean_abs_24h_bps": 86.0,
        "beat_1h_bps": -27.2,
        "beat_4h_bps": -16.8,
        "miss_1h_bps": 9.1,
        "miss_24h_bps": 11.9,
        "gold_polarity": "INVERSE_GOLD",
        "polarity_note_fa": (
            "عدد اشتغال کمتر از پیش‌بینی ← افزایش احتمال کاهش نرخ بهره فدرال رزرو ← "
            "مثبت برای اونس جهانی؛ عدد قوی‌تر ← تقویت دلار و فشار منفی بر اونس"
        ),
    },
    "US_UNRATE": {
        "code": "US_UNRATE",
        "title_en": "Unemployment Rate",
        "title_fa": "نرخ بیکاری آمریکا",
        "group": "US_JOBS",
        "countries": ("US",),
        "patterns": ("unemployment rate",),
        "priority": 98,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 37,
        "mean_abs_1h_bps": 43.9,
        "mean_4h_range_bps": 129.2,
        "mean_abs_24h_bps": 86.0,
        "beat_1h_bps": 18.1,
        "beat_24h_bps": 14.6,
        "miss_1h_bps": -18.7,
        "miss_4h_bps": -7.1,
        "gold_polarity": "DIRECT_GOLD",
        "polarity_note_fa": (
            "نرخ بیکاری بالاتر از پیش‌بینی ← سیگنال رکودی و کاهش بهره ← جهش صعودی "
            "اونس جهانی؛ نرخ بیکاری پایین‌تر ← فشار نزولی بر اونس"
        ),
    },
    "US_AHE": {
        "code": "US_AHE",
        "title_en": "Average Hourly Earnings",
        "title_fa": "رشد میانگین دستمزد ساعتی آمریکا",
        "group": "US_JOBS",
        "countries": ("US",),
        "patterns": ("average hourly earnings",),
        "priority": 96,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 37,
        "mean_4h_range_bps": 129.2,
        "beat_1h_bps": -19.5,
        "miss_1h_bps": 14.0,
        "gold_polarity": "INVERSE_GOLD",
        "polarity_note_fa": (
            "دستمزد داغ‌تر از پیش‌بینی ← تورم خدمات چسبنده و انتظار نرخ بهره بالاتر ← "
            "فشار نزولی بر اونس؛ دستمزد ضعیف‌تر ← حمایت از اونس"
        ),
    },
    "US_CPI": {
        "code": "US_CPI",
        "title_en": "Inflation Rate",
        "title_fa": "نرخ تورم مصرف‌کننده آمریکا (CPI)",
        "group": "US_CPI",
        "countries": ("US",),
        "patterns": (
            "inflation rate",
            "cpi",
            "consumer price index",
            "core inflation",
            "core cpi",
        ),
        "priority": 95,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 34,
        "mean_abs_1h_bps": 32.7,
        "mean_abs_4h_bps": 57.0,
        "mean_4h_range_bps": 115.5,
        "mean_abs_24h_bps": 74.0,
        "beat_4h_bps": -43.4,
        "miss_1h_bps": 31.0,
        "miss_4h_bps": 37.5,
        "miss_24h_bps": 51.5,
        "gold_polarity": "INVERSE_GOLD",
        "polarity_note_fa": (
            "تورم داغ‌تر از پیش‌بینی ← سیاست انقباضی‌تر فدرال رزرو ← افت اولیه اونس؛ "
            "تورم سردتر از انتظار ← جهش صعودی اونس"
        ),
    },
    "US_FOMC": {
        "code": "US_FOMC",
        "title_en": "Interest Rate",
        "title_fa": "تصمیم نرخ بهره فدرال رزرو آمریکا (FOMC)",
        "group": "US_FOMC",
        "countries": ("US",),
        "patterns": (
            "interest rate",
            "fomc",
            "fed chair",
            "federal funds rate",
            "fed funds rate",
            "fed interest rate",
        ),
        "priority": 94,
        "cadence_fa": "جلسه سیاست‌گذاری",
        "releases_analyzed": 21,
        "mean_abs_1h_bps": 56.1,
        "mean_abs_4h_bps": 85.3,
        "mean_4h_range_bps": 148.9,
        "mean_abs_24h_bps": 107.2,
        "beat_4h_bps": -48.0,
        "miss_4h_bps": 52.0,
        "gold_polarity": "INVERSE_GOLD",
        "polarity_note_fa": (
            "نرخ بهره بالاتر از انتظار یا لحن انقباضی ← فشار نزولی بر اونس؛ "
            "کاهش نرخ یا لحن تسهیلی ← جهش صعودی اونس"
        ),
    },
    "US_PCE": {
        "code": "US_PCE",
        "title_en": "Core PCE",
        "title_fa": "شاخص تورم مصرف شخصی آمریکا (Core PCE)",
        "group": "US_CPI",
        "countries": ("US",),
        "patterns": ("core pce", "pce price", "pce"),
        "priority": 92,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 34,
        "mean_4h_range_bps": 96.0,
        "beat_4h_bps": -24.0,
        "miss_4h_bps": 26.5,
        "gold_polarity": "INVERSE_GOLD",
        "polarity_note_fa": (
            "PCE داغ‌تر از پیش‌بینی ← فشار نزولی بر اونس؛ PCE سردتر ← حمایت از اونس"
        ),
    },
    "US_ISM_MFG": {
        "code": "US_ISM_MFG",
        "title_en": "ISM Manufacturing PMI",
        "title_fa": "شاخص مدیران خرید تولیدی آمریکا (ISM)",
        "group": "US_GROWTH",
        "countries": ("US",),
        "patterns": ("ism manufacturing pmi", "ism manufacturing"),
        "priority": 90,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 44,
        "mean_4h_range_bps": 81.7,
        "beat_4h_bps": -20.1,
        "miss_4h_bps": 4.9,
        "gold_polarity": "INVERSE_GOLD",
        "polarity_note_fa": (
            "تولید قوی‌تر از انتظار ← فشار نزولی بر اونس؛ ضعف تولید ← حمایت ملایم از اونس"
        ),
    },
    "US_ISM_SVC": {
        "code": "US_ISM_SVC",
        "title_en": "ISM Services PMI",
        "title_fa": "شاخص مدیران خرید خدمات آمریکا (ISM)",
        "group": "US_GROWTH",
        "countries": ("US",),
        "patterns": ("ism services pmi", "ism services", "ism non manufacturing"),
        "priority": 89,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 41,
        "mean_4h_range_bps": 85.5,
        "beat_4h_bps": -8.5,
        "miss_4h_bps": 14.7,
        "gold_polarity": "INVERSE_GOLD",
        "polarity_note_fa": (
            "خدمات قوی‌تر ← فشار نزولی بر اونس؛ افت خدمات ← حمایت از اونس"
        ),
    },
    "US_JOLTS": {
        "code": "US_JOLTS",
        "title_en": "JOLTs Job Openings",
        "title_fa": "فرصت‌های شغلی آمریکا (JOLTs)",
        "group": "US_JOBS",
        "countries": ("US",),
        "patterns": ("jolts", "job openings"),
        "priority": 88,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 40,
        "mean_4h_range_bps": 81.4,
        "beat_4h_bps": -7.8,
        "miss_4h_bps": 13.8,
        "gold_polarity": "INVERSE_GOLD",
        "polarity_note_fa": (
            "فرصت شغلی بیشتر از انتظار ← بازار کار مقاوم ← فشار نزولی بر اونس"
        ),
    },
    "US_PPI": {
        "code": "US_PPI",
        "title_en": "PPI",
        "title_fa": "تورم تولیدکننده آمریکا (PPI)",
        "group": "US_CPI",
        "countries": ("US",),
        "patterns": ("ppi", "producer price index", "producer prices"),
        "priority": 87,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 34,
        "mean_4h_range_bps": 92.1,
        "beat_4h_bps": -15.1,
        "miss_4h_bps": 14.1,
        "gold_polarity": "INVERSE_GOLD",
        "polarity_note_fa": (
            "تورم تولیدکننده داغ‌تر ← فشار نزولی بر اونس؛ سردتر ← حمایت از اونس"
        ),
    },
    "US_RETAIL": {
        "code": "US_RETAIL",
        "title_en": "Retail Sales",
        "title_fa": "خرده‌فروشی آمریکا",
        "group": "US_GROWTH",
        "countries": ("US",),
        "patterns": ("retail sales", "core retail sales"),
        "priority": 86,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 36,
        "mean_4h_range_bps": 104.4,
        "beat_4h_bps": -12.0,
        "miss_4h_bps": 11.5,
        "gold_polarity": "INVERSE_GOLD",
        "polarity_note_fa": (
            "مصرف قوی‌تر از انتظار ← فشار نزولی بر اونس؛ مصرف ضعیف ← حمایت از اونس"
        ),
    },
    "US_SENTIMENT": {
        "code": "US_SENTIMENT",
        "title_en": "Michigan Consumer Sentiment",
        "title_fa": "اعتماد مصرف‌کننده و انتظارات تورمی میشیگان",
        "group": "US_GROWTH",
        "countries": ("US",),
        "patterns": (
            "michigan consumer sentiment",
            "michigan",
            "uom",
            "consumer sentiment",
            "consumer confidence",
        ),
        "priority": 85,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 36,
        "mean_4h_range_bps": 74.0,
        "beat_4h_bps": -9.0,
        "miss_4h_bps": 10.5,
        "gold_polarity": "INVERSE_GOLD",
        "polarity_note_fa": (
            "اعتماد بالاتر و انتظارات تورمی کمتر ← فشار نزولی ملایم بر اونس"
        ),
    },
    "EU_ECB": {
        "code": "EU_ECB",
        "title_en": "ECB Interest Rate",
        "title_fa": "تصمیم نرخ بهره بانک مرکزی اروپا (ECB)",
        "group": "EU_RATES",
        "countries": ("EU", "DE"),
        "patterns": (
            "ecb interest rate",
            "deposit facility rate",
            "ecb press conference",
            "ecb rate decision",
            "ecb monetary policy",
            "main refinancing rate",
            "interest rate",
            "ecb",
        ),
        "priority": 92,
        "cadence_fa": "جلسه سیاست‌گذاری",
        "releases_analyzed": 21,
        "mean_4h_range_bps": 110.3,
        "mean_abs_24h_bps": 93.0,
        "gold_polarity": "MIXED_FX",
        "polarity_note_fa": (
            "اثر دوطرفه: نرخ بالاتر ← تقویت یورو و حمایت از اونس؛ نرخ پایین‌تر ← "
            "تقویت دلار و فشار بر اونس"
        ),
    },
    "EU_CPI": {
        "code": "EU_CPI",
        "title_en": "Inflation Rate",
        "title_fa": "نرخ تورم منطقه یورو",
        "group": "EU_CPI",
        "countries": ("EU", "DE"),
        "patterns": ("inflation rate", "cpi", "hicp", "consumer price index"),
        "priority": 91,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 79,
        "mean_4h_range_bps": 71.1,
        "mean_abs_24h_bps": 89.2,
        "gold_polarity": "MIXED_FX",
        "polarity_note_fa": (
            "تورم منطقه یورو بیشتر بر مسیر یورو/دلار اثر می‌گذارد؛ اثر بر اونس دوطرفه است"
        ),
    },
    "GB_BOE": {
        "code": "GB_BOE",
        "title_en": "BoE Interest Rate",
        "title_fa": "تصمیم نرخ بهره بانک مرکزی انگلستان (BoE)",
        "group": "GB_RATES",
        "countries": ("GB",),
        "patterns": (
            "boe interest rate",
            "bank of england",
            "boe rate decision",
            "boe",
            "interest rate",
        ),
        "priority": 90,
        "cadence_fa": "جلسه سیاست‌گذاری",
        "releases_analyzed": 22,
        "mean_4h_range_bps": 111.5,
        "mean_abs_24h_bps": 76.9,
        "gold_polarity": "MIXED_FX",
        "polarity_note_fa": (
            "اثر دوطرفه: نرخ بالاتر ← تقویت پوند؛ واکنش اونس به مسیر دلار بستگی دارد"
        ),
    },
    "GB_MACRO": {
        "code": "GB_MACRO",
        "title_en": "United Kingdom Macro",
        "title_fa": "شاخص کلان اقتصادی بریتانیا",
        "group": "GB_MACRO",
        "countries": ("GB",),
        "patterns": (
            "gdp",
            "cpi",
            "pmi",
            "retail sales",
            "employment",
            "unemployment",
            "trade",
            "manufacturing",
            "services",
            "construction",
            "industrial production",
            "consumer confidence",
            "inflation",
        ),
        "priority": 20,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 38,
        "mean_4h_range_bps": 61.9,
        "gold_polarity": "MIXED_FX",
        "polarity_note_fa": (
            "اثر غیرمستقیم از مسیر پوند/دلار؛ معمولاً نوسان محدودتر از داده آمریکا"
        ),
    },
    "JP_BOJ": {
        "code": "JP_BOJ",
        "title_en": "BoJ Interest Rate",
        "title_fa": "تصمیم نرخ بهره بانک مرکزی ژاپن (BoJ)",
        "group": "JP_RATES",
        "countries": ("JP",),
        "patterns": (
            "boj interest rate",
            "bank of japan",
            "boj rate decision",
            "boj",
            "interest rate",
        ),
        "priority": 90,
        "cadence_fa": "جلسه سیاست‌گذاری",
        "releases_analyzed": 22,
        "mean_4h_range_bps": 58.9,
        "mean_abs_24h_bps": 107.9,
        "beat_4h_bps": 29.0,
        "gold_polarity": "DIRECT_GOLD",
        "polarity_note_fa": "تقویت ین ژاپن در برابر دلار ← حمایت از اونس جهانی",
    },
    "JP_MACRO": {
        "code": "JP_MACRO",
        "title_en": "Japan Macro",
        "title_fa": "شاخص کلان اقتصادی ژاپن",
        "group": "JP_MACRO",
        "countries": ("JP",),
        "patterns": (
            "tankan",
            "inflation",
            "cpi",
            "trade",
            "gdp",
            "industrial production",
            "retail sales",
            "household spending",
            "machine orders",
            "services pmi",
            "manufacturing pmi",
        ),
        "priority": 20,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 36,
        "mean_4h_range_bps": 75.7,
        "gold_polarity": "MIXED_FX",
        "polarity_note_fa": (
            "اثر بیشتر بر مسیر ین/دلار؛ انتقال به اونس معمولاً غیرمستقیم است"
        ),
    },
    "CN_PMI": {
        "code": "CN_PMI",
        "title_en": "China PMI",
        "title_fa": "شاخص مدیران خرید چین (PMI)",
        "group": "CN_GROWTH",
        "countries": ("CN",),
        "patterns": ("pmi", "manufacturing pmi", "non manufacturing pmi", "caixin"),
        "priority": 80,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 42,
        "mean_4h_range_bps": 55.4,
        "mean_abs_24h_bps": 65.9,
        "beat_24h_bps": 19.6,
        "miss_24h_bps": -44.4,
        "gold_polarity": "DIRECT_GOLD",
        "polarity_note_fa": (
            "رشد اقتصاد چین ← تقویت تقاضای فیزیکی طلای آسیا و حمایت از اونس"
        ),
    },
    "CN_TRADE": {
        "code": "CN_TRADE",
        "title_en": "China Balance of Trade",
        "title_fa": "تراز تجاری و صادرات/واردات چین",
        "group": "CN_GROWTH",
        "countries": ("CN",),
        "patterns": (
            "balance of trade",
            "trade balance",
            "exports",
            "imports",
            "trade",
        ),
        "priority": 78,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 33,
        "mean_4h_range_bps": 46.7,
        "mean_abs_24h_bps": 76.1,
        "gold_polarity": "DIRECT_GOLD",
        "polarity_note_fa": "تجارت قوی‌تر چین ← تقاضای فیزیکی آسیا ← حمایت از اونس",
    },
    "SG_MACRO": {
        "code": "SG_MACRO",
        "title_en": "Singapore Macro",
        "title_fa": "شاخص اقتصادی سنگاپور (قطب طلای آسیا / MAS)",
        "group": "SG_MACRO",
        "countries": ("SG",),
        "patterns": (
            "cpi",
            "inflation",
            "gdp",
            "retail sales",
            "pmi",
            "nodx",
            "industrial production",
            "employment",
            "trade",
            "unemployment",
        ),
        "priority": 60,
        "cadence_fa": "دوره انتشار ماهانه",
        "releases_analyzed": 38,
        "mean_4h_range_bps": 84.8,
        "mean_abs_24h_bps": 69.2,
        "gold_polarity": "DIRECT_GOLD",
        "polarity_note_fa": (
            "سنگاپور قطب تجارت طلای آسیاست؛ داده قوی‌تر ← تقاضای فیزیکی و حمایت از اونس"
        ),
    },
    "IR_GOLD_COIN_AUCTION": {
        "code": "IR_GOLD_COIN_AUCTION",
        "title_en": "Iran Gold Coin Auction",
        "title_fa": "حراج شمش طلا / فروش سکه بانک مرکزی ایران",
        "group": "IR_DOMESTIC",
        "countries": ("IR",),
        "patterns": (
            "حراج شمش",
            "حراج سکه",
            "فروش سکه",
            "عرضه سکه",
            "حراج طلا",
            "gold coin auction",
            "bullion auction",
            "coin auction",
        ),
        "priority": 90,
        "cadence_fa": "دوره حراج",
        "releases_analyzed": 45,
        "mean_4h_range_bps": 55.0,
        "gold_polarity": "DOMESTIC_BASIS_DAMPENER",
        "polarity_note_fa": (
            "بدون اثر بر اونس جهانی؛ کاهش موقت حباب سکه به میزان ۳۵ تا ۱۱۰ bps و "
            "فشرده‌شدن حباب آبشده داخلی به میزان ۱۵ تا ۴۵ bps معادل ۱۷۰ تا ۵۲۰ هزار "
            "تومان در صورت جذب نقدینگی"
        ),
        "domestic_scenarios": {
            "BULLISH_GOLD": {
                "condition_fa": "عرضه کمتر از انتظار / عدم جذب نقدینگی در حراج",
                "melted_basis_bps": 0.0,
                "coin_bubble_bps": 0.0,
            },
            "INLINE": {
                "condition_fa": "جذب متوسط نقدینگی و عرضه منظم سکه و شمش",
                "melted_basis_bps": -15.0,
                "coin_bubble_bps": -35.0,
            },
            "BEARISH_GOLD": {
                "condition_fa": "عرضه سنگین و جذب کامل نقدینگی (فشار کاهنده حباب)",
                "melted_basis_bps": -45.0,
                "coin_bubble_bps": -110.0,
            },
        },
    },
    "IR_CBI_FX_SUPPLY": {
        "code": "IR_CBI_FX_SUPPLY",
        "title_en": "CBI FX Supply",
        "title_fa": "مداخله و عرضه ارز / دلار بانک مرکزی ایران",
        "group": "IR_DOMESTIC",
        "countries": ("IR",),
        "patterns": (
            "عرضه ارز",
            "دلار بانک مرکزی",
            "مداخله ارزی",
            "فروش ارز",
            "ارز بانک مرکزی",
            "fx supply",
            "currency supply",
            "cbi fx",
        ),
        "priority": 85,
        "cadence_fa": "دوره عرضه",
        "releases_analyzed": 30,
        "mean_4h_range_bps": 95.0,
        "gold_polarity": "DOMESTIC_FX_DAMPENER",
        "polarity_note_fa": (
            "فشار کاهنده کوتاه‌مدت بر دلار هرات و تتر؛ در صورت باز ماندن شکاف تتر بالای "
            "هرات بیش از +۲۰۰ bps، اثر سرکوب قیمتی معمولاً ظرف ۲۴ تا ۷۲ ساعت تخلیه می‌شود"
        ),
        "domestic_scenarios": {
            "BULLISH_GOLD": {
                "condition_fa": "عرضه ارز کمتر از انتظار / شکاف ارزی باز می‌ماند",
                "melted_basis_bps": 0.0,
                "coin_bubble_bps": 0.0,
            },
            "INLINE": {
                "condition_fa": "عرضه ارز مطابق انتظار و آرامش موقت بازار",
                "melted_basis_bps": -35.0,
                "coin_bubble_bps": -40.0,
            },
            "BEARISH_GOLD": {
                "condition_fa": "عرضه سنگین ارز و سرکوب موقت قیمت دلار",
                "melted_basis_bps": -95.0,
                "coin_bubble_bps": -120.0,
            },
        },
    },
}


# ---------------------------------------------------------------------------
# Persian rendering helpers (digits, Jalali calendar, signed deltas)
# ---------------------------------------------------------------------------

_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_ASCII_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_NUMBER_CLEAN = re.compile(r"[,\s\u200c\u00a0٬]")
_NAMED_ENTITIES = re.compile(r"&(#\d+|#x[0-9a-fA-F]+|[a-zA-Z]+);")

_WEEKDAYS_FA = (
    "دوشنبه",
    "سه‌شنبه",
    "چهارشنبه",
    "پنج‌شنبه",
    "جمعه",
    "شنبه",
    "یکشنبه",
)


def to_persian_digits(text: object) -> str:
    """Render ASCII digits (and separators) with Persian numerals."""

    return str(text).translate(_PERSIAN_DIGITS)


def to_ascii_digits(text: object) -> str:
    """Normalise Arabic/Persian numerals back to ASCII before parsing."""

    return str(text).translate(_ASCII_DIGITS)


def fa_number(value: object, *, decimals: int = 0) -> str:
    """Grouped Persian number, or an em dash when the value is missing."""

    numeric = _number(value, default=math.nan)
    if not math.isfinite(numeric):
        return "—"
    return to_persian_digits(f"{numeric:,.{max(int(decimals), 0)}f}")


def fa_signed(value: object, *, decimals: int = 0) -> str:
    """Grouped Persian number that always carries an explicit sign."""

    numeric = _number(value, default=math.nan)
    if not math.isfinite(numeric):
        return "—"
    body = to_persian_digits(f"{abs(numeric):,.{max(int(decimals), 0)}f}")
    if numeric > 0:
        return "+" + body
    if numeric < 0:
        return "-" + body
    return body


def _number(value: object, *, default: float = 0.0) -> float:
    try:
        if isinstance(value, str):
            value = _NUMBER_CLEAN.sub("", to_ascii_digits(value))
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return float(default)
    return parsed if math.isfinite(parsed) else float(default)


def _iso_utc(moment: datetime | None = None) -> str:
    value = (moment or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return value.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_utc(value: object) -> datetime | None:
    """Parse ISO-8601 / RFC-2822 timestamps into an aware UTC datetime."""

    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, (int, float)):
        try:
            moment = datetime.fromtimestamp(float(value), timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        text = str(value or "").strip()
        if not text:
            return None
        text = to_ascii_digits(text)
        moment = None
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            try:
                moment = parsedate_to_datetime(text)
            except (TypeError, ValueError, IndexError):
                return None
    if not isinstance(moment, datetime):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _gregorian_to_jalali(year: int, month: int, day: int) -> tuple[int, int, int]:
    """Convert a Gregorian date to the Jalali (Solar Hijri) calendar."""

    month_offsets = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
    gy = int(year) - 1600
    gy2 = gy + 1 if int(month) > 2 else gy
    days = (
        365 * gy
        + (gy2 + 3) // 4
        - (gy2 + 99) // 100
        + (gy2 + 399) // 400
        - 80
        + int(day)
        + month_offsets[int(month) - 1]
    )
    jy = 979 + 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + days // 31
        jd = 1 + days % 31
    else:
        jm = 7 + (days - 186) // 30
        jd = 1 + (days - 186) % 30
    return jy, jm, jd


def tehran_datetime_fields(moment: datetime) -> dict[str, str]:
    """Persian Jalali timestamp plus weekday for one aware datetime."""

    local = moment.astimezone(TEHRAN_TZ)
    jy, jm, jd = _gregorian_to_jalali(local.year, local.month, local.day)
    date_text = to_persian_digits(f"{jy:04d}/{jm:02d}/{jd:02d}")
    time_text = to_persian_digits(f"{local.hour:02d}:{local.minute:02d}")
    return {
        "fa_date": date_text,
        "fa_time": time_text,
        "fa_datetime": f"{date_text} - {time_text}",
        "fa_weekday": _WEEKDAYS_FA[local.weekday()],
    }


def tehran_weekday_index(moment: datetime) -> int:
    """Tehran local weekday (Monday=0 .. Sunday=6)."""

    return moment.astimezone(TEHRAN_TZ).weekday()



# ---------------------------------------------------------------------------
# Event-title vocabulary (English calendar -> clean Persian label)
# ---------------------------------------------------------------------------

EVENT_TITLE_FA: dict[str, str] = {
    "non farm payrolls": "تغییرات اشتغال بخش غیرکشاورزی (NFP)",
    "non farm employment change": "تغییرات اشتغال بخش غیرکشاورزی (NFP)",
    "nfp": "تغییرات اشتغال بخش غیرکشاورزی (NFP)",
    "adp employment change": "تغییرات اشتغال بخش خصوصی (ADP)",
    "employment change": "تغییرات اشتغال",
    "unemployment rate": "نرخ بیکاری",
    "unemployment change": "تغییرات نرخ بیکاری",
    "average hourly earnings": "میانگین دستمزد ساعتی",
    "retail sales": "خرده‌فروشی",
    "core retail sales": "خرده‌فروشی هسته",
    "inflation rate": "نرخ تورم",
    "cpi": "شاخص قیمت مصرف‌کننده (CPI)",
    "core cpi": "تورم هسته (Core CPI)",
    "core pce": "شاخص تورم مصرف شخصی هسته (Core PCE)",
    "pce price index": "شاخص تورم مصرف شخصی (PCE)",
    "ppi": "تورم تولیدکننده (PPI)",
    "producer price index": "شاخص قیمت تولیدکننده (PPI)",
    "interest rate": "نرخ بهره",
    "fomc": "تصمیم نرخ بهره فدرال رزرو (FOMC)",
    "fomc statement": "بیانیه فدرال رزرو (FOMC)",
    "ecb interest rate": "نرخ بهره بانک مرکزی اروپا (ECB)",
    "ecb press conference": "کنفرانس خبری بانک مرکزی اروپا (ECB)",
    "deposit facility rate": "نرخ تسهیلات سپرده (ECB)",
    "boe interest rate": "نرخ بهره بانک مرکزی انگلستان (BoE)",
    "boj interest rate": "نرخ بهره بانک مرکزی ژاپن (BoJ)",
    "consumer confidence": "اعتماد مصرف‌کننده",
    "consumer sentiment": "احساسات مصرف‌کننده",
    "michigan consumer sentiment": "اعتماد مصرف‌کننده میشیگان",
    "manufacturing pmi": "شاخص مدیران خرید تولیدی (PMI)",
    "services pmi": "شاخص مدیران خرید خدمات (PMI)",
    "ism manufacturing pmi": "شاخص مدیران خرید تولیدی آمریکا (ISM)",
    "ism services pmi": "شاخص مدیران خرید خدمات آمریکا (ISM)",
    "balance of trade": "تراز تجاری",
    "trade balance": "تراز تجاری",
    "exports": "صادرات",
    "imports": "واردات",
    "gdp": "تولید ناخالص داخلی",
    "gdp growth rate": "رشد اقتصادی",
    "jolts job openings": "فرصت‌های شغلی (JOLTs)",
    "job openings": "فرصت‌های شغلی",
    "initial jobless claims": "ادعاهای اولیه بیکاری",
    "continuing jobless claims": "ادعاهای مستمر بیکاری",
    "jobless claims": "ادعاهای بیکاری",
    "challenger job cuts": "تعدیل نیرو (Challenger)",
    "industrial production": "تولید صنعتی",
    "tankan": "شاخص تانکان ژاپن",
    "nodx": "صادرات غیرنفتی سنگاپور (NODX)",
    "crude oil inventories": "ذخایر نفت خام",
    "natural gas storage": "ذخایر گاز طبیعی",
    "federal funds rate": "نرخ بهره فدرال رزرو",
    "main refinancing rate": "نرخ بهره اصلی بازپرداخت (ECB)",
}

_COUNTRY_ALIASES: dict[str, str] = {
    "USA": "US",
    "USD": "US",
    "EZ": "EU",
    "EC": "EU",
    "EA": "EU",
    "EURO": "EU",
    "EUR": "EU",
    "UK": "GB",
    "GBR": "GB",
    "GBP": "GB",
    "JPN": "JP",
    "JPY": "JP",
    "CHN": "CN",
    "CNY": "CN",
    "CNH": "CN",
    "SGP": "SG",
    "SGD": "SG",
    "CHE": "CH",
    "CHF": "CH",
    "CAN": "CA",
    "CAD": "CA",
    "AUS": "AU",
    "AUD": "AU",
    "ALL": "GLOBAL",
    "IRN": "IR",
    "IRAN": "IR",
}

_TITLE_CLEAN = re.compile(r"[^0-9a-z\u0600-\u06ff% ]+")
_UNIT_SUFFIX = re.compile(r"^\s*([+-]?\d+(?:[.,]\d+)?)\s*([kKmMbB%]?)\s*$")


_SOURCE_SUFFIX = re.compile(r"\s+[-–—|]\s+[^-–—|]{2,60}$")


def normalize_event_title(title: object) -> str:
    """Lower-case, de-punctuated key used for archetype and glossary matching."""

    text = html.unescape(to_ascii_digits(str(title or "")))
    text = re.sub(r"[\u200c\u200e\u200f\u00a0\u202f]", " ", text)
    text = text.replace("-", " ").replace("_", " ").lower()
    text = _TITLE_CLEAN.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def resolve_country_code(country: object) -> str:
    """Normalise any feed-specific country token to the covered vocabulary."""

    raw = to_ascii_digits(str(country or "")).strip().upper()
    if not raw:
        return "GLOBAL"
    if raw in REGION_META:
        return raw
    return _COUNTRY_ALIASES.get(raw, raw if len(raw) <= 4 else "GLOBAL")


def region_label_fa(country: object) -> str:
    code = resolve_country_code(country)
    meta = REGION_META.get(code)
    return meta["label_fa"] if meta else str(country or "جهانی / اوپک")


def region_currency(country: object) -> str:
    code = resolve_country_code(country)
    meta = REGION_META.get(code)
    return meta["currency"] if meta else "USD"


def historical_profile(code: object) -> dict[str, Any] | None:
    """Return one canonical profile, or ``None`` for an unknown archetype."""

    return HISTORICAL_GOLD_IMPACT_PROFILES.get(str(code or "").strip())


def match_event_archetype(country: object, title: object) -> str | None:
    """Map a calendar row onto its canonical empirical event archetype."""

    code = resolve_country_code(country)
    title_key = normalize_event_title(title)
    if not title_key:
        return None
    ranked = sorted(
        (
            profile
            for profile in HISTORICAL_GOLD_IMPACT_PROFILES.values()
            if code in profile["countries"]
        ),
        key=lambda profile: int(profile.get("priority", 0)),
        reverse=True,
    )
    for profile in ranked:
        p_code = str(profile["code"])
        if p_code == "US_UNRATE" and (
            title_key.startswith("u6 ") or " u6 " in f" {title_key} "
        ):
            continue
        if p_code == "US_NFP" and any(
            sub in f" {title_key} "
            for sub in (" private ", " manufacturing ", " government ")
        ):
            continue
        patterns = sorted(profile["patterns"], key=len, reverse=True)
        if any(pattern in title_key for pattern in patterns):
            return p_code
    return None


def _period_suffix(title_key: str) -> str:
    """Calendar period suffix; punctuation is already stripped from the key."""

    padded = f" {title_key} "
    if " m m " in padded or " mom " in padded:
        return " (ماهانه)"
    if " y y " in padded or " yoy " in padded:
        return " (سالانه)"
    if " q q " in padded or " qoq " in padded:
        return " (فصلی)"
    return ""


def translate_event_title_to_fa(title: object) -> str:
    """Clean Persian label for a raw calendar title (never returns markup)."""

    original = re.sub(r"\s+", " ", str(title or "")).strip()
    title_key = normalize_event_title(original)
    if not title_key:
        return "رویداد اقتصادی"
    exact = EVENT_TITLE_FA.get(title_key)
    if exact:
        return exact
    suffix = _period_suffix(title_key)
    for country in ("US", "EU", "DE", "CN", "JP", "GB", "SG", "IR"):
        archetype = match_event_archetype(country, original)
        if archetype:
            profile = historical_profile(archetype)
            if profile:
                return str(profile["title_fa"]) + suffix
    for phrase, label in sorted(
        EVENT_TITLE_FA.items(), key=lambda item: len(item[0]), reverse=True
    ):
        if phrase in title_key:
            return label + suffix
    return original


def parse_indicator_value(
    raw: object, unit: object = None
) -> tuple[float | None, str]:
    """Parse ``"76K"`` / ``"4.1%"`` / ``"1.73M"`` / numbers into (value, unit)."""

    if raw is None:
        return None, str(unit or "").strip()
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return _number(raw, default=0.0), str(unit or "").strip()
    text = to_ascii_digits(html.unescape(str(raw))).strip()
    if not text or text.lower() in {"-", "—", "–", "n/a", "nil", "null", "none"}:
        return None, str(unit or "").strip()
    match = _UNIT_SUFFIX.match(text)
    if not match:
        return None, str(unit or "").strip()
    value = _number(match.group(1), default=math.nan)
    if not math.isfinite(value):
        return None, str(unit or "").strip()
    suffix = match.group(2).upper()
    return value, suffix or str(unit or "").strip()


def format_indicator(value: object, unit: object = "") -> str:
    """Compact Persian text for one calendar value."""

    numeric = _number(value, default=math.nan)
    if not math.isfinite(numeric):
        return "—"
    decimals = 1 if abs(numeric - round(numeric)) > 1e-9 else 0
    return fa_number(numeric, decimals=decimals) + str(unit or "")


# ---------------------------------------------------------------------------
# Calendar row normalisation
# ---------------------------------------------------------------------------


def _importance_code(value: object) -> str:
    if isinstance(value, bool):
        return "LOW"
    if isinstance(value, (int, float)):
        numeric = float(value)
        if numeric >= 0.5:
            return "HIGH"
        if numeric >= -0.5:
            return "MEDIUM"
        return "LOW"
    text = to_ascii_digits(str(value if value is not None else "")).strip().lower()
    if text in {"high", "3", "1", "1.0", "h", "important", "critical"}:
        return "HIGH"
    if text in {"medium", "2", "0", "0.0", "m", "moderate", "mid"}:
        return "MEDIUM"
    return "LOW"


def _event_moment(raw: Mapping[str, Any]) -> datetime | None:
    for key in ("event_time_utc", "date", "time", "datetime", "event_time"):
        if key in raw:
            parsed = _parse_utc(raw.get(key))
            if parsed is not None:
                return parsed
    return None


def _calendar_effect_fa(
    profile: Mapping[str, Any] | None,
    *,
    actual: float | None,
    forecast: float | None,
) -> str:
    if profile is None:
        return "در انتظار انتشار" if actual is None else "داده منتشر شد"
    polarity = str(profile.get("gold_polarity") or "")
    if actual is None or forecast is None:
        range_bps = _profile_volatility_bps(profile)
        return (
            "در انتظار انتشار — میانگین نوسان ۴ساعته "
            f"{fa_number(range_bps)} bps"
        )
    surprise = actual - forecast
    tolerance = max(abs(forecast) * 0.005, 0.01)
    if abs(surprise) <= tolerance:
        return "مطابق پیش‌بینی — اثر محدود"
    if polarity == "INVERSE_GOLD":
        return (
            "بهتر از انتظار ← فشار نزولی بر اونس"
            if surprise > 0
            else "ضعیف‌تر از انتظار ← حمایت از اونس"
        )
    if polarity == "DIRECT_GOLD":
        return (
            "بالاتر از انتظار ← حمایت از اونس"
            if surprise > 0
            else "پایین‌تر از انتظار ← فشار نزولی بر اونس"
        )
    if polarity in DOMESTIC_POLARITIES:
        return "اثر بر حباب داخلی سکه و آبشده، نه اونس جهانی"
    return "داده منتشر شد — اثر دوطرفه و وابسته به واکنش دلار"



def normalize_calendar_event(
    raw: object, *, now: datetime | None = None
) -> dict[str, Any] | None:
    """Convert one feed row into the canonical calendar-event document."""

    if not isinstance(raw, Mapping):
        return None
    title = str(raw.get("title") or raw.get("event") or raw.get("name") or "").strip()
    moment = _event_moment(raw)
    if not title or moment is None:
        return None
    country = resolve_country_code(
        raw.get("country") or raw.get("country_code") or raw.get("region")
    )
    unit_hint = str(raw.get("unit") or "").strip()
    actual, unit_actual = parse_indicator_value(raw.get("actual"), unit_hint)
    forecast, unit_forecast = parse_indicator_value(
        raw.get("forecast"), unit_hint or unit_actual
    )
    previous, unit_previous = parse_indicator_value(
        raw.get("previous"), unit_hint or unit_actual or unit_forecast
    )
    unit = unit_actual or unit_forecast or unit_previous or unit_hint
    archetype = match_event_archetype(country, title)
    profile = historical_profile(archetype) if archetype else None
    observed_at = now or datetime.now(timezone.utc)
    fields = tehran_datetime_fields(moment)
    effect = _calendar_effect_fa(profile, actual=actual, forecast=forecast)
    title_fa = str(profile["title_fa"]) if profile else translate_event_title_to_fa(title)
    normalized_title = normalize_event_title(title)
    event_id = (
        f"{country}-{re.sub(r'[^a-z0-9]+', '-', normalized_title)[:48].strip('-')}"
        f"-{int(moment.timestamp())}"
    )
    importance_raw = raw.get("importance")
    if importance_raw is None:
        importance_raw = raw.get("impact")
    return {
        "event_id": event_id,
        "country": country,
        "region_label_fa": region_label_fa(country),
        "currency": region_currency(country),
        "title": title,
        "title_en": title,
        "title_fa": title_fa,
        "importance": _importance_code(importance_raw),
        "event_time_utc": _iso_utc(moment),
        "event_epoch": int(moment.timestamp()),
        "fa_date": fields["fa_date"],
        "fa_time": fields["fa_time"],
        "fa_datetime": fields["fa_datetime"],
        "fa_weekday": fields["fa_weekday"],
        "actual": actual,
        "forecast": forecast,
        "previous": previous,
        "actual_text": format_indicator(actual, unit),
        "forecast_text": format_indicator(forecast, unit),
        "previous_text": format_indicator(previous, unit),
        "unit": unit,
        "archetype": archetype,
        "gold_polarity": str(profile["gold_polarity"]) if profile else None,
        "released": bool(actual is not None and moment <= observed_at),
        "surprise": (None if actual is None or forecast is None else actual - forecast),
        "effect_fa": effect,
        "source": str(raw.get("source") or ""),
    }


def normalize_calendar_events(
    raw_events: Iterable[object], *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Normalise and de-duplicate a whole feed (richest row wins)."""

    merged: dict[str, dict[str, Any]] = {}
    for raw in raw_events or ():
        event = normalize_calendar_event(raw, now=now)
        if event is None:
            continue
        key = (
            f"{event['country']}|{normalize_event_title(event['title'])}|"
            f"{event['event_epoch'] // 3600}"
        )
        existing = merged.get(key)
        if existing is None:
            merged[key] = event
            continue
        fields = ("actual", "forecast", "previous")
        richness_new = sum(event.get(field) is not None for field in fields)
        richness_old = sum(existing.get(field) is not None for field in fields)
        if richness_new > richness_old:
            merged[key] = event
        else:
            for field in ("actual", "forecast", "previous", "unit"):
                if existing.get(field) is None and event.get(field) is not None:
                    existing[field] = event[field]
    return sorted(merged.values(), key=lambda item: item["event_epoch"])



# ---------------------------------------------------------------------------
# Step 1 - empirical historical scenario engine
# ---------------------------------------------------------------------------


def _profile_volatility_bps(profile: Mapping[str, Any]) -> float:
    for key in (
        "mean_4h_range_bps",
        "mean_abs_24h_bps",
        "mean_abs_4h_bps",
        "mean_abs_1h_bps",
    ):
        value = profile.get(key)
        if value is not None and float(value) > 0.0:
            return float(value)
    return 60.0


def _weighted_side_bps(profile: Mapping[str, Any], side: str) -> float | None:
    samples: list[tuple[float, float]] = []
    for horizon, weight in _HORIZON_WEIGHTS.items():
        key = f"{side}_{horizon}_bps"
        if key in profile:
            samples.append((float(profile[key]), float(weight)))
    if not samples:
        return None
    total_weight = sum(weight for _, weight in samples)
    return round(sum(value * weight for value, weight in samples) / total_weight, 2)


def _scenario_delta_bps(profile: Mapping[str, Any]) -> tuple[float, float]:
    """Forward-looking (bullish, bearish) gold reaction in ``bps``."""

    polarity = str(profile.get("gold_polarity") or "MIXED_FX")
    beat = _weighted_side_bps(profile, "beat")
    miss = _weighted_side_bps(profile, "miss")
    if polarity == "DIRECT_GOLD":
        bullish, bearish = beat, miss
    elif polarity == "INVERSE_GOLD":
        bullish, bearish = miss, beat
    else:
        bullish, bearish = None, None
    if bullish is None and bearish is not None:
        bullish = abs(bearish)
    if bearish is None and bullish is not None:
        bearish = -abs(bullish)
    if bullish is None or bearish is None:
        amplitude = round(0.35 * _profile_volatility_bps(profile), 2)
        bullish, bearish = amplitude, -amplitude
    return round(float(bullish), 2), round(float(bearish), 2)


def _scenario_condition_fa(profile: Mapping[str, Any], code: str) -> str:
    polarity = str(profile.get("gold_polarity") or "MIXED_FX")
    title = str(profile.get("title_fa") or "")
    if code == "INLINE":
        return f"داده مطابق پیش‌بینی؛ نوسان محدود و بازگشت سریع {title}"
    if polarity == "DIRECT_GOLD":
        return (
            "داده بالاتر از پیش‌بینی ← فشار صعودی بر اونس"
            if code == "BULLISH_GOLD"
            else "داده پایین‌تر از پیش‌بینی ← فشار نزولی بر اونس"
        )
    if polarity == "INVERSE_GOLD":
        return (
            "داده پایین‌تر از پیش‌بینی ← فشار صعودی بر اونس"
            if code == "BULLISH_GOLD"
            else "داده بالاتر از پیش‌بینی ← فشار نزولی بر اونس"
        )
    return (
        "واکنش دلار به سمت تضعیف ← حمایت از اونس"
        if code == "BULLISH_GOLD"
        else "واکنش دلار به سمت تقویت ← فشار نزولی بر اونس"
    )


def build_scenarios(
    profile: Mapping[str, Any],
    *,
    xau_usd: float = DEFAULT_XAU_USD,
    melted_toman: float = DEFAULT_MELTED_TOMAN,
) -> dict[str, dict[str, Any]]:
    """Three explicit scenario dicts with USD and Toman deltas."""

    xau = _number(xau_usd, default=DEFAULT_XAU_USD)
    melted = _number(melted_toman, default=DEFAULT_MELTED_TOMAN)
    polarity = str(profile.get("gold_polarity") or "MIXED_FX")
    scenarios: dict[str, dict[str, Any]] = {}
    if polarity in DOMESTIC_POLARITIES:
        spec_map = profile.get("domestic_scenarios") or {}
        for code in _SCENARIO_CODES:
            spec = spec_map.get(code) or {}
            melted_bps = _number(spec.get("melted_basis_bps"))
            coin_bps = _number(spec.get("coin_bubble_bps"))
            scenarios[code] = {
                "code": code,
                "label_fa": _SCENARIO_LABELS_FA[code],
                "condition_fa": str(
                    spec.get("condition_fa") or _SCENARIO_LABELS_FA[code]
                ),
                "expected_xau_bps": 0.0,
                "expected_xau_usd_delta": 0.0,
                "expected_melted_toman_delta": int(
                    round(melted * melted_bps / 10_000.0)
                ),
                "expected_melted_basis_bps": round(melted_bps, 2),
                "expected_coin_bubble_bps": round(coin_bps, 2),
                "domestic_only": True,
            }
        return scenarios
    bullish, bearish = _scenario_delta_bps(profile)
    deltas = {"BULLISH_GOLD": bullish, "INLINE": 0.0, "BEARISH_GOLD": bearish}
    for code in _SCENARIO_CODES:
        bps = round(float(deltas[code]), 2)
        scenarios[code] = {
            "code": code,
            "label_fa": _SCENARIO_LABELS_FA[code],
            "condition_fa": _scenario_condition_fa(profile, code),
            "expected_xau_bps": bps,
            "expected_xau_usd_delta": round(xau * bps / 10_000.0, 2),
            "expected_melted_toman_delta": int(round(melted * bps / 10_000.0)),
            "expected_melted_basis_bps": None,
            "expected_coin_bubble_bps": None,
            "domestic_only": False,
        }
    return scenarios


def _scenario_columns(
    scenarios: Mapping[str, Mapping[str, Any]], polarity: str
) -> list[dict[str, Any]]:
    if polarity == "DIRECT_GOLD":
        order = ("BULLISH_GOLD", "INLINE", "BEARISH_GOLD")
    else:
        order = ("BEARISH_GOLD", "INLINE", "BULLISH_GOLD")
    columns: list[dict[str, Any]] = []
    for label, code in zip(_DATA_COLUMN_LABELS_FA, order):
        scenario = scenarios.get(code)
        if not scenario:
            continue
        columns.append(
            {
                "label_fa": label,
                "scenario_code": code,
                "scenario": dict(scenario),
            }
        )
    return columns



def _historical_summary_fa(
    profile: Mapping[str, Any],
    *,
    releases: int,
    range_bps: float,
    xau_usd: float,
    melted_toman: float,
) -> str:
    window = HISTORICAL_STUDY_LABEL_FA
    cadence = str(profile.get("cadence_fa") or "دوره انتشار")
    polarity = str(profile.get("gold_polarity") or "")
    if polarity in DOMESTIC_POLARITIES:
        return (
            f"طبق بررسی {fa_number(releases)} {cadence} ({window})، این رویداد "
            "مستقیماً بر اونس جهانی اثر ندارد؛ اثر آن بر حباب سکه و آبشده داخلی است "
            f"(میانگین دامنه نوسان ۴ساعته {fa_number(range_bps)} bps)."
        )
    usd_delta = range_bps / 10_000.0 * xau_usd
    million_toman = math.floor(range_bps / 10_000.0 * melted_toman / 10_000.0) / 100.0
    return (
        f"طبق بررسی {fa_number(releases)} {cadence} ({window})، این گزارش به‌طور "
        f"میانگین {fa_number(range_bps)} bps (حدود {fa_number(usd_delta)} دلار در "
        f"اونس {fa_number(xau_usd)} دلاری یا ~{fa_number(million_toman, decimals=2)} "
        "میلیون تومان در هر مثقال آبشده) دامنه نوسان ۴ساعته ایجاد می‌کند."
    )


def build_step1_historical(
    profile_codes: object,
    *,
    xau_usd: float = DEFAULT_XAU_USD,
    melted_toman: float = DEFAULT_MELTED_TOMAN,
) -> dict[str, Any]:
    """Step 1: the measured historical event study with 3 priced scenarios."""

    if isinstance(profile_codes, str):
        codes = [profile_codes]
    else:
        codes = [str(code) for code in profile_codes or ()]
    profiles = [historical_profile(code) for code in codes]
    profiles = [profile for profile in profiles if profile]
    if not profiles:
        raise ValueError(f"unknown macro event archetype(s): {codes!r}")
    primary = profiles[0]
    xau = _number(xau_usd, default=DEFAULT_XAU_USD)
    melted = _number(melted_toman, default=DEFAULT_MELTED_TOMAN)
    releases = max(int(profile.get("releases_analyzed") or 0) for profile in profiles)
    range_bps = max(_profile_volatility_bps(profile) for profile in profiles)
    polarity = str(primary.get("gold_polarity") or "MIXED_FX")
    scenarios = build_scenarios(primary, xau_usd=xau, melted_toman=melted)
    summary = _historical_summary_fa(
        primary,
        releases=releases,
        range_bps=range_bps,
        xau_usd=xau,
        melted_toman=melted,
    )
    return {
        "archetype": str(primary["code"]),
        "profile_codes": [str(profile["code"]) for profile in profiles],
        "title_fa": " و ".join(str(profile["title_fa"]) for profile in profiles),
        "gold_polarity": polarity,
        "polarity_label_fa": GOLD_POLARITY_LABELS_FA.get(polarity, ""),
        "polarity_note_fa": str(primary.get("polarity_note_fa") or ""),
        "study_window_fa": HISTORICAL_STUDY_LABEL_FA,
        "candles_analyzed": HISTORICAL_CANDLE_COUNT,
        "releases_analyzed": releases,
        "mean_4h_range_bps": round(range_bps, 2),
        "mean_abs_24h_bps": round(
            max(
                float(profile.get("mean_abs_24h_bps") or 0.0)
                for profile in profiles
            ),
            2,
        ),
        "xau_usd_reference": round(xau, 2),
        "melted_toman_reference": int(round(melted)),
        "summary_fa": summary,
        "scenarios": [scenarios[code] for code in _SCENARIO_CODES],
        "scenario_columns": _scenario_columns(scenarios, polarity),
    }



# ---------------------------------------------------------------------------
# Step 2 - pre-release evidence scoring
# ---------------------------------------------------------------------------

_EVIDENCE_FAMILIES: dict[str, str] = {
    "US_NFP": "US_JOBS",
    "US_UNRATE": "US_JOBS",
    "US_AHE": "US_JOBS",
    "US_JOLTS": "US_JOBS",
    "US_CPI": "US_INFLATION",
    "US_PCE": "US_INFLATION",
    "US_PPI": "US_INFLATION",
    "US_FOMC": "US_RATES",
    "IR_GOLD_COIN_AUCTION": "IR_DOMESTIC",
    "IR_CBI_FX_SUPPLY": "IR_DOMESTIC",
}


def _evidence_family(archetypes: object) -> str:
    codes = [archetypes] if isinstance(archetypes, str) else list(archetypes or [])
    for code in codes:
        family = _EVIDENCE_FAMILIES.get(str(code))
        if family:
            return family
    return "GENERIC"


def _window(
    now: datetime, *, before_hours: float, after_hours: float = 0.0
) -> tuple[datetime, datetime]:
    return now - timedelta(hours=before_hours), now + timedelta(hours=after_hours)


def _select_events(
    events: Iterable[Mapping[str, Any]],
    *,
    countries: Sequence[str] | None = None,
    keywords: Sequence[str] = (),
    start: datetime | None = None,
    end: datetime | None = None,
    require_actual: bool = False,
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    for event in events or ():
        if not isinstance(event, Mapping):
            continue
        if countries and str(event.get("country")) not in countries:
            continue
        epoch = int(_number(event.get("event_epoch"), default=0.0))
        if start is not None and epoch < start.timestamp():
            continue
        if end is not None and epoch > end.timestamp():
            continue
        if require_actual and event.get("actual") is None:
            continue
        if keywords:
            key = normalize_event_title(event.get("title"))
            if not any(word in key for word in keywords):
                continue
        selected.append(dict(event))
    return sorted(selected, key=lambda item: int(_number(item.get("event_epoch"))))


def _latest(events: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    return events[-1] if events else None


def _reference_text(event: Mapping[str, Any]) -> str:
    parts: list[str] = []
    if event.get("forecast") is not None:
        parts.append("پیش‌بینی: " + str(event.get("forecast_text") or "—"))
    if event.get("previous") is not None:
        parts.append("قبلی: " + str(event.get("previous_text") or "—"))
    return " · ".join(parts) if parts else "—"


def _evidence_item(
    indicator_fa: str,
    *,
    signal: str,
    note_fa: str,
    actual_text: str = "—",
    reference_text: str = "—",
    event: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    item = {
        "indicator_fa": indicator_fa,
        "actual_text": actual_text,
        "reference_text": reference_text,
        "gold_signal": signal,
        "signal_label_fa": GOLD_SIGNAL_LABELS_FA.get(signal, signal),
        "note_fa": note_fa,
    }
    if event is not None:
        item["event_time_utc"] = event.get("event_time_utc")
        item["event_title_en"] = event.get("title_en") or event.get("title")
    return item


def _compare_evidence(
    indicator_fa: str,
    event: Mapping[str, Any],
    *,
    inverse: bool,
    bullish_note: str,
    bearish_note: str,
    neutral_note: str,
) -> dict[str, Any] | None:
    actual = event.get("actual")
    forecast = event.get("forecast")
    if actual is None:
        return None
    if forecast is None:
        forecast = event.get("previous")
    if forecast is None:
        return None
    surprise = float(actual) - float(forecast)
    tolerance = max(abs(float(forecast)) * 0.005, 0.01)
    signal = "NEUTRAL"
    note = neutral_note
    if surprise > tolerance:
        signal = "BEARISH_GOLD" if inverse else "BULLISH_GOLD"
        note = bearish_note if inverse else bullish_note
    elif surprise < -tolerance:
        signal = "BULLISH_GOLD" if inverse else "BEARISH_GOLD"
        note = bullish_note if inverse else bearish_note
    return _evidence_item(
        indicator_fa,
        signal=signal,
        note_fa=note,
        actual_text=str(event.get("actual_text") or "—"),
        reference_text=_reference_text(event),
        event=event,
    )



def _us_jobs_evidence(
    events: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
    spotlight_events: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    start, end = _window(now, before_hours=RETENTION_LOOKBACK_DAYS * 24.0)
    released = _select_events(
        events, countries=("US",), start=start, end=end, require_actual=True
    )
    items: list[dict[str, Any]] = []

    adp = _latest(_select_events(released, keywords=("adp",)))
    if adp is not None:
        item = _compare_evidence(
            "اشتغال بخش خصوصی ADP",
            adp,
            inverse=True,
            bullish_note="اشتغال بخش خصوصی ADP کمتر از پیش‌بینی ثبت شد (نشانه کندی استخدام)",
            bearish_note="اشتغال بخش خصوصی ADP بیشتر از پیش‌بینی ثبت شد (نشانه قدرت بازار کار)",
            neutral_note="اشتغال ADP مطابق پیش‌بینی ثبت شد",
        )
        if item:
            items.append(item)

    ism_services = _latest(
        _select_events(
            released,
            keywords=("ism services employment", "ism non manufacturing employment"),
        )
    ) or _latest(
        _select_events(
            released,
            keywords=("ism services pmi",),
        )
    )
    if ism_services is not None and ism_services.get("actual") is not None:
        actual = float(ism_services["actual"])
        previous = ism_services.get("previous")
        signal = None
        note = ""
        if actual < 50.0:
            signal = "BULLISH_GOLD"
            note = "شاخص اشتغال بخش خدمات ISM وارد محدوده انقباضی زیر ۵۰ شد"
        elif previous is not None and actual < float(previous):
            signal = "BULLISH_GOLD"
            note = "شاخص اشتغال بخش خدمات ISM نسبت به دوره قبل کاهش یافت"
        elif previous is not None and actual > float(previous):
            signal = "BEARISH_GOLD"
            note = "اشتغال بخش خدمات ISM بالای ۵۰ و بهتر از دوره قبل (مقاومت بازار کار)"
        if signal:
            items.append(
                _evidence_item(
                    "اشتغال بخش خدمات ISM",
                    signal=signal,
                    note_fa=note,
                    actual_text=str(ism_services.get("actual_text") or "—"),
                    reference_text=_reference_text(ism_services),
                    event=ism_services,
                )
            )

    challenger = _latest(_select_events(released, keywords=("challenger",)))
    if challenger is not None and challenger.get("previous"):
        actual = float(challenger.get("actual") or 0.0)
        previous = float(challenger["previous"])
        signal = None
        note = ""
        if previous > 0 and actual > previous * 1.15:
            signal = "BULLISH_GOLD"
            note = "جهش محسوس تعدیل نیرو و اخراج شرکت‌ها در گزارش Challenger"
        elif previous > 0 and actual < previous * 0.85:
            signal = "BEARISH_GOLD"
            note = "کاهش تعدیل نیرو در گزارش Challenger (مقاومت بازار کار)"
        if signal:
            items.append(
                _evidence_item(
                    "تعدیل نیرو (Challenger)",
                    signal=signal,
                    note_fa=note,
                    actual_text=str(challenger.get("actual_text") or "—"),
                    reference_text=_reference_text(challenger),
                    event=challenger,
                )
            )


    continuing = _latest(_select_events(released, keywords=("continuing jobless",)))
    if continuing is not None:
        item = _compare_evidence(
            "ادعاهای مستمر بیکاری",
            continuing,
            inverse=False,
            bullish_note="افزایش ادعاهای مستمر بیکاری بالاتر از پیش‌بینی",
            bearish_note="ادعاهای مستمر بیکاری پایین‌تر از پیش‌بینی (بازار کار مقاوم)",
            neutral_note="ادعاهای مستمر بیکاری مطابق پیش‌بینی",
        )
        if item:
            items.append(item)

    initial = _latest(_select_events(released, keywords=("initial jobless",)))
    if initial is not None:
        item = _compare_evidence(
            "ادعاهای اولیه بیکاری",
            initial,
            inverse=False,
            bullish_note="افزایش ادعاهای اولیه بیکاری هفتگی بالاتر از پیش‌بینی",
            bearish_note="کاهش ادعاهای اولیه بیکاری هفتگی (مقاومت کوتاه‌مدت بازار کار)",
            neutral_note="ادعاهای اولیه بیکاری مطابق پیش‌بینی",
        )
        if item:
            items.append(item)

    jolts = _latest(
        _select_events(released, keywords=("jolts job openings", "job openings"))
    )
    if jolts is not None:
        item = _compare_evidence(
            "فرصت‌های شغلی JOLTs",
            jolts,
            inverse=True,
            bullish_note="افت فرصت‌های شغلی JOLTs پایین‌تر از انتظار",
            bearish_note="بالا ماندن فرصت‌های شغلی JOLTs بالاتر از انتظار",
            neutral_note="فرصت‌های شغلی JOLTs مطابق انتظار",
        )
        if item:
            items.append(item)

    ism_mfg = _latest(
        _select_events(
            released,
            keywords=("ism manufacturing employment",),
        )
    ) or _latest(
        _select_events(
            released,
            keywords=("ism manufacturing pmi",),
        )
    )
    if ism_mfg is not None and ism_mfg.get("actual") is not None:
        actual = float(ism_mfg["actual"])
        reference = (
            ism_mfg.get("forecast")
            if ism_mfg.get("forecast") is not None
            else ism_mfg.get("previous")
        )
        if reference is not None:
            signal = "BULLISH_GOLD" if actual < float(reference) else "BEARISH_GOLD"
            note = (
                "اشتغال بخش تولیدی ISM ضعیف‌تر از مرجع (سیگنال کندی استخدام)"
                if signal == "BULLISH_GOLD"
                else "اشتغال بخش تولیدی ISM قوی‌تر از مرجع (فشار بر اونس)"
            )
            items.append(
                _evidence_item(
                    "اشتغال بخش تولیدی ISM",
                    signal=signal,
                    note_fa=note,
                    actual_text=str(ism_mfg.get("actual_text") or "—"),
                    reference_text=_reference_text(ism_mfg),
                    event=ism_mfg,
                )
            )

    consensus = _consensus_evidence(
        spotlight_events, label_fa="اجماع بازار برای NFP", unit_is_percent=False
    )
    if consensus is not None:
        items.append(consensus)
    return items


def _consensus_evidence(
    spotlight_events: Sequence[Mapping[str, Any]],
    *,
    label_fa: str,
    unit_is_percent: bool,
) -> dict[str, Any] | None:
    primary = None
    for event in spotlight_events or ():
        if not isinstance(event, Mapping):
            continue
        if event.get("forecast") is None or event.get("previous") is None:
            continue
        primary = event
        break
    if primary is None:
        return None
    forecast = float(primary["forecast"])
    previous = float(primary["previous"])
    if abs(previous) < 1e-9:
        return None
    change = forecast - previous
    threshold = max(abs(previous) * 0.05, 0.1 if unit_is_percent else 1.0)
    if abs(change) < threshold:
        return None
    signal = "BULLISH_GOLD" if change < 0 else "BEARISH_GOLD"
    direction_fa = "افت" if change < 0 else "رشد"
    note = (
        f"اجماع بازار انتظار {direction_fa} شدید نسبت به دوره قبل را دارد "
        f"({format_indicator(previous, primary.get('unit'))} ← "
        f"{format_indicator(forecast, primary.get('unit'))})"
    )
    return _evidence_item(
        label_fa,
        signal=signal,
        note_fa=note,
        actual_text="—",
        reference_text=_reference_text(primary),
        event=primary,
    )



def _us_inflation_evidence(
    events: Sequence[Mapping[str, Any]], *, now: datetime
) -> list[dict[str, Any]]:
    start, end = _window(now, before_hours=RETENTION_LOOKBACK_DAYS * 24.0)
    released = _select_events(
        events, countries=("US",), start=start, end=end, require_actual=True
    )
    items: list[dict[str, Any]] = []
    ppi = _latest(_select_events(released, keywords=("ppi", "producer price")))
    if ppi is not None:
        item = _compare_evidence(
            "تورم تولیدکننده (PPI)",
            ppi,
            inverse=True,
            bullish_note="PPI سردتر از انتظار (کاهش فشار تورمی پیش از CPI)",
            bearish_note="PPI داغ‌تر از انتظار (سیگنال تورم چسبنده)",
            neutral_note="PPI مطابق انتظار",
        )
        if item:
            items.append(item)
    ism_prices = _latest(
        _select_events(released, keywords=("ism prices", "prices paid"))
    )
    if ism_prices is not None:
        item = _compare_evidence(
            "اجزای قیمتی ISM",
            ism_prices,
            inverse=True,
            bullish_note="اجزای قیمتی ISM پایین‌تر از انتظار (فشار تورمی ملایم‌تر)",
            bearish_note="اجزای قیمتی ISM بالاتر از انتظار (فشار تورمی)",
            neutral_note="اجزای قیمتی ISM مطابق انتظار",
        )
        if item:
            items.append(item)
    uom = _latest(
        _select_events(
            released,
            keywords=("inflation expectations", "uom inflation", "michigan inflation"),
        )
    )
    if uom is not None:
        item = _compare_evidence(
            "انتظارات تورمی میشیگان",
            uom,
            inverse=True,
            bullish_note="انتظارات تورمی میشیگان پایین‌تر از انتظار (حمایت از اونس)",
            bearish_note="انتظارات تورمی میشیگان بالاتر از انتظار (فشار بر اونس)",
            neutral_note="انتظارات تورمی میشیگان مطابق انتظار",
        )
        if item:
            items.append(item)
    return items


_IRAN_NEWS_KEYWORDS: dict[str, tuple[str, ...]] = {
    "IR_GOLD_COIN_AUCTION": ("حراج", "سکه", "شمش", "طلا"),
    "IR_CBI_FX_SUPPLY": ("ارز", "دلار", "تتر", "بانک مرکزی"),
}


def _iran_domestic_evidence(
    *,
    archetypes: Sequence[str],
    market_context: Mapping[str, Any],
    news_items: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    spread = _number(market_context.get("usdt_herat_spread_bps"), default=math.nan)
    if math.isfinite(spread) and spread > 200.0:
        items.append(
            _evidence_item(
                "شکاف تتر بالای هرات",
                signal="BULLISH_GOLD",
                note_fa=(
                    "شکاف تتر بالای هرات باز مانده؛ اثر سرکوب قیمتی معمولاً ظرف "
                    "۲۴ تا ۷۲ ساعت تخلیه می‌شود"
                ),
                actual_text=fa_signed(spread) + " bps",
                reference_text="آستانه: +۲۰۰ bps",
            )
        )
    bubble = _number(market_context.get("coin_imam_bubble_bps"), default=math.nan)
    if math.isfinite(bubble) and bubble > 250.0:
        items.append(
            _evidence_item(
                "حباب سکه امامی",
                signal="BEARISH_GOLD",
                note_fa="حباب بالای سکه امامی ظرفیت جذب عرضه در حراج را بالا می‌برد",
                actual_text=fa_signed(bubble) + " bps",
                reference_text="آستانه: +۲۵۰ bps",
            )
        )
    keywords: list[str] = []
    for code in archetypes:
        keywords.extend(_IRAN_NEWS_KEYWORDS.get(str(code), ()))
    matched = 0
    for news in news_items or ():
        if matched >= 3:
            break
        title = str(news.get("title") or "")
        if not any(word in title for word in keywords):
            continue
        impact = str(news.get("impact_code") or "VOLATILE")
        signal = {"SUPPORTIVE": "BULLISH_GOLD", "DAMPENING": "BEARISH_GOLD"}.get(
            impact, "NEUTRAL"
        )
        items.append(
            _evidence_item(
                str(news.get("topic_fa") or "خبر مرتبط"),
                signal=signal,
                note_fa=title,
                actual_text="خبر",
                reference_text=str(news.get("source") or "رسانه"),
            )
        )
        matched += 1
    if not items:
        items.append(
            _evidence_item(
                "شواهد پیش‌نگر داخلی",
                signal="NEUTRAL",
                note_fa=(
                    "خبر یا داده تازه‌ای در بازه ۱۰ روز گذشته یافت نشد؛ اثر رویداد "
                    "وابسته به حجم عرضه روز حراج است"
                ),
                actual_text="—",
                reference_text="۱۰ روز گذشته",
            )
        )
    return items



def _tally_votes(items: Sequence[Mapping[str, Any]]) -> tuple[int, int]:
    bullish = sum(1 for item in items if item.get("gold_signal") == "BULLISH_GOLD")
    bearish = sum(1 for item in items if item.get("gold_signal") == "BEARISH_GOLD")
    return bullish, bearish


def _net_gold_bias(family: str, bullish: int, bearish: int) -> str:
    if family == "IR_DOMESTIC":
        return "DOMESTIC_DAMPENER"
    if bullish > bearish:
        return "BULLISH_XAU"
    if bearish > bullish:
        return "BEARISH_XAU"
    return "TWO_WAY_VOLATILE"


def _conclusion_fa(bias: str, *, bullish: int, bearish: int) -> str:
    if bias == "BULLISH_XAU":
        return (
            f"برآیند شواهد پیش‌نگر صعودی است: {fa_number(bullish)} شاهد حامی اونس در "
            f"برابر {fa_number(bearish)} شاهد نزولی. واکنش اولیه به سمت بالا محتمل "
            "است؛ نوسان دوطرفه در لحظه انتشار طبیعی است."
        )
    if bias == "BEARISH_XAU":
        return (
            f"برآیند شواهد پیش‌نگر نزولی است: {fa_number(bearish)} شاهد نزولی در "
            f"برابر {fa_number(bullish)} شاهد حامی اونس. انتظار می‌رود واکنش اولیه "
            "به سمت پایین باشد؛ بازگشت سریع در صورت افت بازده اوراق محتمل است."
        )
    if bias == "DOMESTIC_DAMPENER":
        return (
            "این رویداد به اونس جهانی جهت نمی‌دهد؛ اثر آن کاهنده حباب سکه و آبشده "
            f"داخلی است ({fa_number(bullish)} شاهد حامی و {fa_number(bearish)} شاهد "
            "کاهنده). واکنش آبشده به حجم عرضه و شکاف ارزی بستگی دارد."
        )
    return (
        f"شواهد پیش‌نگر جهت قطعی نمی‌دهند ({fa_number(bullish)} شاهد حامی اونس و "
        f"{fa_number(bearish)} شاهد نزولی)؛ سناریوی محتمل نوسان دوطرفه و سپس "
        "بازگشت به روند است."
    )


def build_step2_evidence(
    archetypes: object,
    events: Iterable[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    market_context: Mapping[str, Any] | None = None,
    news_items: Sequence[Mapping[str, Any]] = (),
    spotlight_events: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Step 2: score every released leading indicator into explicit votes."""

    codes = [archetypes] if isinstance(archetypes, str) else list(archetypes or [])
    family = _evidence_family(codes)
    observed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    context = market_context if isinstance(market_context, Mapping) else {}
    event_list = list(events or ())
    if family == "US_JOBS":
        items = _us_jobs_evidence(
            event_list, now=observed_at, spotlight_events=spotlight_events
        )
    elif family == "US_INFLATION":
        items = _us_inflation_evidence(event_list, now=observed_at)
    elif family == "IR_DOMESTIC":
        items = _iran_domestic_evidence(
            archetypes=codes, market_context=context, news_items=news_items
        )
    else:
        items = []
    bullish, bearish = _tally_votes(items)
    bias = _net_gold_bias(family, bullish, bearish)
    window_start, window_end = _window(
        observed_at, before_hours=RETENTION_LOOKBACK_DAYS * 24.0
    )
    return {
        "family": family,
        "archetypes": codes,
        "window_start_utc": _iso_utc(window_start),
        "window_end_utc": _iso_utc(window_end),
        "window_label_fa": "۱۰ روز گذشته تا امروز",
        "evidence_items": items,
        "bullish_votes": bullish,
        "bearish_votes": bearish,
        "net_gold_bias": bias,
        "bias_label_fa": NET_GOLD_BIAS_LABELS_FA[bias],
        "conclusion_fa": _conclusion_fa(bias, bullish=bullish, bearish=bearish),
    }



# ---------------------------------------------------------------------------
# Two-step flagship spotlight analyzer
# ---------------------------------------------------------------------------

SPOTLIGHT_GROUPS: tuple[dict[str, Any], ...] = (
    {
        "group": "US_JOBS",
        "archetypes": ("US_NFP", "US_UNRATE"),
        "priority": 100,
        "before_hours": 6.0,
        "after_hours": 48.0,
        "title_fa": "تغییرات اشتغال بخش غیرکشاورزی آمریکا (NFP) و نرخ بیکاری",
    },
    {
        "group": "US_CPI",
        "archetypes": ("US_CPI", "US_PCE"),
        "priority": 95,
        "before_hours": 6.0,
        "after_hours": 48.0,
        "title_fa": None,
    },
    {
        "group": "US_FOMC",
        "archetypes": ("US_FOMC",),
        "priority": 94,
        "before_hours": 6.0,
        "after_hours": 48.0,
        "title_fa": None,
    },
    {
        "group": "EU_RATES",
        "archetypes": ("EU_ECB",),
        "priority": 70,
        "before_hours": 6.0,
        "after_hours": 48.0,
        "title_fa": None,
    },
    {
        "group": "GB_RATES",
        "archetypes": ("GB_BOE",),
        "priority": 65,
        "before_hours": 6.0,
        "after_hours": 48.0,
        "title_fa": None,
    },
    {
        "group": "JP_RATES",
        "archetypes": ("JP_BOJ",),
        "priority": 60,
        "before_hours": 6.0,
        "after_hours": 48.0,
        "title_fa": None,
    },
)

IR_SPOTLIGHT_BEFORE_HOURS = 12.0
IR_SPOTLIGHT_AFTER_HOURS = 72.0


def _spotlight_document(
    primary: Mapping[str, Any],
    *,
    group: str,
    profile_codes: Sequence[str],
    title_fa: str,
    importance: str,
    step1: Mapping[str, Any],
    step2: Mapping[str, Any],
    companion_indicators: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    polarity = str(step1.get("gold_polarity") or "")
    return {
        "event_id": str(primary.get("event_id") or ""),
        "group": group,
        "archetype": str(profile_codes[0]) if profile_codes else "",
        "profiles": list(profile_codes),
        "country": str(primary.get("country") or ""),
        "region_label_fa": str(primary.get("region_label_fa") or ""),
        "currency": str(primary.get("currency") or "USD"),
        "title_fa": title_fa,
        "title_en": str(primary.get("title_en") or primary.get("title") or ""),
        "importance": importance,
        "event_time_utc": str(primary.get("event_time_utc") or ""),
        "event_epoch": int(_number(primary.get("event_epoch"), default=0.0)),
        "fa_datetime": str(primary.get("fa_datetime") or ""),
        "fa_weekday": str(primary.get("fa_weekday") or ""),
        "forecast_text": str(primary.get("forecast_text") or "—"),
        "previous_text": str(primary.get("previous_text") or "—"),
        "actual_text": str(primary.get("actual_text") or "—"),
        "companion_indicators": [
            {
                "title_fa": str(item.get("title_fa") or ""),
                "forecast_text": str(item.get("forecast_text") or "—"),
                "previous_text": str(item.get("previous_text") or "—"),
                "actual_text": str(item.get("actual_text") or "—"),
            }
            for item in companion_indicators
            if isinstance(item, Mapping)
        ],
        "released": bool(primary.get("released")),
        "gold_polarity": polarity,
        "polarity_label_fa": GOLD_POLARITY_LABELS_FA.get(polarity, ""),
        "polarity_note_fa": str(step1.get("polarity_note_fa") or ""),
        "net_gold_bias": str(step2.get("net_gold_bias") or "TWO_WAY_VOLATILE"),
        "bias_label_fa": str(step2.get("bias_label_fa") or ""),
        "step1_historical": dict(step1),
        "step2_evidence": dict(step2),
    }


def _spotlight_from_group(
    spec: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
    xau_usd: float,
    melted_toman: float,
    market_context: Mapping[str, Any],
    news_items: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    archetypes = tuple(str(code) for code in spec["archetypes"])
    start = now - timedelta(hours=float(spec["before_hours"]))
    end = now + timedelta(hours=float(spec["after_hours"]))
    candidates = [
        dict(event)
        for event in events
        if event.get("archetype") in archetypes
        and start.timestamp() <= int(_number(event.get("event_epoch"))) <= end.timestamp()
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda item: int(_number(item.get("event_epoch"))))
    primary = next(
        (event for event in candidates if event.get("archetype") == archetypes[0]),
        candidates[0],
    )
    profile_codes = [
        code for code in archetypes if any(e.get("archetype") == code for e in candidates)
    ]
    step1 = build_step1_historical(
        profile_codes, xau_usd=xau_usd, melted_toman=melted_toman
    )
    step2 = build_step2_evidence(
        profile_codes,
        events,
        now=now,
        market_context=market_context,
        news_items=news_items,
        spotlight_events=candidates,
    )
    title_fa = str(spec.get("title_fa") or "") or str(step1["title_fa"])
    if len(profile_codes) == 1:
        title_fa = str(step1["title_fa"])
    importance = "HIGH"
    if all(str(event.get("importance")) != "HIGH" for event in candidates):
        importance = str(primary.get("importance") or "HIGH")
    companions: list[dict[str, Any]] = []
    for code in profile_codes:
        if code == primary.get("archetype"):
            continue
        sub_matches = [
            event for event in candidates if event.get("archetype") == code
        ]
        if not sub_matches:
            continue
        sub_matches.sort(
            key=lambda item: (
                item.get("actual") is not None,
                item.get("forecast") is not None,
                item.get("previous") is not None,
            ),
            reverse=True,
        )
        companions.append(sub_matches[0])
    return _spotlight_document(
        primary,
        group=str(spec["group"]),
        profile_codes=profile_codes,
        title_fa=title_fa,
        importance=importance,
        step1=step1,
        step2=step2,
        companion_indicators=companions,
    )



def _iran_spotlight(
    domestic_events: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
    xau_usd: float,
    melted_toman: float,
    market_context: Mapping[str, Any],
    news_items: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    start = now - timedelta(hours=IR_SPOTLIGHT_BEFORE_HOURS)
    end = now + timedelta(hours=IR_SPOTLIGHT_AFTER_HOURS)
    candidates = [
        dict(event)
        for event in domestic_events
        if str(event.get("gold_polarity") or "") in DOMESTIC_POLARITIES
        and start.timestamp() <= int(_number(event.get("event_epoch"))) <= end.timestamp()
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda item: int(_number(item.get("event_epoch"))))
    upcoming = [
        event
        for event in candidates
        if int(_number(event.get("event_epoch"))) >= int(now.timestamp()) - 3_600
    ]
    primary = upcoming[0] if upcoming else candidates[0]
    archetype = str(primary.get("archetype") or "IR_GOLD_COIN_AUCTION")
    step1 = build_step1_historical(
        archetype, xau_usd=xau_usd, melted_toman=melted_toman
    )
    step2 = build_step2_evidence(
        archetype,
        domestic_events,
        now=now,
        market_context=market_context,
        news_items=news_items,
    )
    return _spotlight_document(
        primary,
        group="IR_DOMESTIC",
        profile_codes=[archetype],
        title_fa=str(primary.get("title_fa") or step1["title_fa"]),
        importance=str(primary.get("importance") or "HIGH"),
        step1=step1,
        step2=step2,
    )


def _generic_spotlight(
    event: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
    xau_usd: float,
    melted_toman: float,
    market_context: Mapping[str, Any],
    news_items: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    archetype = str(event.get("archetype") or "")
    if not archetype or archetype not in HISTORICAL_GOLD_IMPACT_PROFILES:
        return None
    step1 = build_step1_historical(
        archetype, xau_usd=xau_usd, melted_toman=melted_toman
    )
    step2 = build_step2_evidence(
        archetype,
        events,
        now=now,
        market_context=market_context,
        news_items=news_items,
        spotlight_events=[event],
    )
    return _spotlight_document(
        event,
        group=str(historical_profile(archetype).get("group") or archetype),
        profile_codes=[archetype],
        title_fa=str(step1["title_fa"]),
        importance=str(event.get("importance") or "HIGH"),
        step1=step1,
        step2=step2,
    )


def analyze_spotlight_events(
    events: Iterable[Mapping[str, Any]] = (),
    *,
    now: datetime | None = None,
    xau_usd: float = DEFAULT_XAU_USD,
    melted_toman: float = DEFAULT_MELTED_TOMAN,
    domestic_events: Sequence[Mapping[str, Any]] = (),
    news_items: Sequence[Mapping[str, Any]] = (),
    market_context: Mapping[str, Any] | None = None,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Pick the 1-3 flagship events and attach both intelligence steps."""

    observed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    context = market_context if isinstance(market_context, Mapping) else {}
    normalized = normalize_calendar_events(events, now=observed_at)
    domestic = [
        dict(event) for event in (domestic_events or ()) if isinstance(event, Mapping)
    ]
    max_cards = max(int(limit), 1)
    spotlights: list[dict[str, Any]] = []
    covered_groups: set[str] = set()
    for spec in SPOTLIGHT_GROUPS:
        if len(spotlights) >= max(1, max_cards - 1):
            break
        spotlight = _spotlight_from_group(
            spec,
            normalized,
            now=observed_at,
            xau_usd=xau_usd,
            melted_toman=melted_toman,
            market_context=context,
            news_items=news_items,
        )
        if spotlight is not None:
            spotlights.append(spotlight)
            covered_groups.add(str(spec["group"]))
    iran = _iran_spotlight(
        domestic,
        now=observed_at,
        xau_usd=xau_usd,
        melted_toman=melted_toman,
        market_context=context,
        news_items=news_items,
    )
    if iran is not None:
        spotlights.append(iran)
        covered_groups.add("IR_DOMESTIC")
    if len(spotlights) < max_cards:
        start = observed_at - timedelta(hours=6.0)
        end = observed_at + timedelta(hours=48.0)
        for event in normalized:
            if len(spotlights) >= max_cards:
                break
            group = str(
                (historical_profile(event.get("archetype")) or {}).get("group") or ""
            )
            if not event.get("archetype") or group in covered_groups:
                continue
            if str(event.get("gold_polarity") or "") in DOMESTIC_POLARITIES:
                continue
            if not start.timestamp() <= int(_number(event.get("event_epoch"))) <= end.timestamp():
                continue
            if str(event.get("importance")) != "HIGH":
                continue
            spotlight = _generic_spotlight(
                event,
                normalized,
                now=observed_at,
                xau_usd=xau_usd,
                melted_toman=melted_toman,
                market_context=context,
                news_items=news_items,
            )
            if spotlight is not None:
                spotlights.append(spotlight)
                covered_groups.add(group)
    spotlights.sort(key=lambda item: int(_number(item.get("event_epoch"))))
    return spotlights[:max_cards]



# ---------------------------------------------------------------------------
# Iranian domestic schedule (recurring auctions + RSS + operator events)
# ---------------------------------------------------------------------------

IRAN_RECURRING_AUCTION_WEEKDAYS: tuple[int, ...] = (6, 1)  # Sunday, Tuesday
IRAN_AUCTION_START_HOUR = 12
IRAN_AUCTION_DURATION_HOURS = 4
IRAN_AUCTION_SCHEDULE_DAYS = 7

IRAN_DOMESTIC_EFFECT_FA: dict[str, str] = {
    "IR_GOLD_COIN_AUCTION": "بدون اثر بر اونس — کاهنده حباب سکه و آبشده",
    "IR_CBI_FX_SUPPLY": "بدون اثر بر اونس — فشار کاهنده بر دلار هرات و تتر",
}

IRAN_NEWS_EVENT_PATTERNS: tuple[dict[str, Any], ...] = (
    {
        "archetype": "IR_GOLD_COIN_AUCTION",
        "keywords": ("فروش روزانه سکه", "حراج سکه", "فروش سکه", "عرضه سکه"),
        "title_fa": "آغاز فروش روزانه سکه بانک مرکزی",
    },
    {
        "archetype": "IR_GOLD_COIN_AUCTION",
        "keywords": ("حراج شمش", "حراج طلا", "حراج سکه"),
        "title_fa": "حراج شمش طلا و سکه مرکز مبادله",
    },
    {
        "archetype": "IR_CBI_FX_SUPPLY",
        "keywords": ("عرضه ارز", "عرضه دلار", "مداخله ارزی", "دلار بانک مرکزی"),
        "title_fa": "عرضه ارز / مداخله بانک مرکزی",
    },
)


def _domestic_event(
    *,
    archetype: str,
    title_fa: str,
    title_en: str,
    moment: datetime,
    kind: str,
    note_fa: str,
    source: str,
    importance: str = "HIGH",
    end_moment: datetime | None = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    profile = historical_profile(archetype) or {}
    fields = tehran_datetime_fields(moment)
    event_key = event_id or f"IR-{archetype}-{int(moment.timestamp())}"
    return {
        "event_id": event_key,
        "country": "IR",
        "region_label_fa": REGION_META["IR"]["label_fa"],
        "currency": REGION_META["IR"]["currency"],
        "title": title_en,
        "title_en": title_en,
        "title_fa": title_fa,
        "importance": importance,
        "event_time_utc": _iso_utc(moment),
        "event_epoch": int(moment.timestamp()),
        "event_end_utc": _iso_utc(end_moment) if end_moment else None,
        "fa_date": fields["fa_date"],
        "fa_time": fields["fa_time"],
        "fa_datetime": fields["fa_datetime"],
        "fa_weekday": fields["fa_weekday"],
        "actual": None,
        "forecast": None,
        "previous": None,
        "actual_text": "—",
        "forecast_text": "—",
        "previous_text": "—",
        "unit": "",
        "archetype": archetype,
        "gold_polarity": str(profile.get("gold_polarity") or ""),
        "released": False,
        "surprise": None,
        "effect_fa": IRAN_DOMESTIC_EFFECT_FA.get(
            archetype, "رویداد داخلی — اثر بر حباب داخلی"
        ),
        "kind": kind,
        "note_fa": note_fa,
        "source": source,
    }


def build_iran_domestic_schedule(
    now: datetime | None = None, *, days: int = IRAN_AUCTION_SCHEDULE_DAYS
) -> list[dict[str, Any]]:
    """Recurring Sunday/Tuesday 12:00-16:00 Tehran bullion & coin auctions."""

    observed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    local_now = observed_at.astimezone(TEHRAN_TZ)
    events: list[dict[str, Any]] = []
    for offset in range(int(days) + 1):
        candidate = (local_now + timedelta(days=offset)).replace(
            hour=IRAN_AUCTION_START_HOUR,
            minute=0,
            second=0,
            microsecond=0,
        )
        if candidate.weekday() not in IRAN_RECURRING_AUCTION_WEEKDAYS:
            continue
        end_local = candidate + timedelta(hours=IRAN_AUCTION_DURATION_HOURS)
        start_utc = candidate.astimezone(timezone.utc)
        if end_local.astimezone(timezone.utc) < observed_at:
            continue
        events.append(
            _domestic_event(
                archetype="IR_GOLD_COIN_AUCTION",
                title_fa="حراج شمش و سکه مرکز مبادله ارز و طلای ایران",
                title_en="Iran Center for Gold & Currency Exchange bullion/coin auction",
                moment=start_utc,
                end_moment=end_local.astimezone(timezone.utc),
                kind="RECURRING_AUCTION",
                note_fa="۱۲:۰۰ تا ۱۶:۰۰ به وقت تهران",
                source="recurring",
            )
        )
    return events



def detect_iran_domestic_news_events(
    news_items: Sequence[Mapping[str, Any]] = (),
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Turn date-anchored Persian headlines into domestic event anchors."""

    observed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    events: dict[tuple[str, str], dict[str, Any]] = {}
    for news in news_items or ():
        if not isinstance(news, Mapping):
            continue
        title = str(news.get("title") or "")
        if not title:
            continue
        matched = None
        for pattern in IRAN_NEWS_EVENT_PATTERNS:
            if any(keyword in title for keyword in pattern["keywords"]):
                matched = pattern
                break
        if matched is None:
            continue
        moment = _parse_utc(news.get("published_utc")) or observed_at
        key = (str(matched["archetype"]), title)
        if key in events:
            continue
        events[key] = _domestic_event(
            archetype=str(matched["archetype"]),
            title_fa=str(matched["title_fa"]),
            title_en=title,
            moment=moment,
            kind="NEWS_ANCHOR",
            note_fa=title,
            source=str(news.get("source") or "RSS"),
        )
    return sorted(events.values(), key=lambda item: item["event_epoch"])


def load_custom_iran_events(path: str | Path | None) -> list[dict[str, Any]]:
    """Read operator-supplied domestic events from ``iran-custom-events.json``."""

    if not path:
        return []
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    raw_events = payload.get("events") if isinstance(payload, Mapping) else payload
    if not isinstance(raw_events, list):
        return []
    events: list[dict[str, Any]] = []
    for item in raw_events:
        if not isinstance(item, Mapping):
            continue
        moment = _parse_utc(
            item.get("event_time_utc") or item.get("date") or item.get("time")
        )
        title_fa = str(item.get("title_fa") or item.get("title") or "").strip()
        if moment is None or not title_fa:
            continue
        archetype = str(item.get("archetype") or "").strip()
        if archetype not in HISTORICAL_GOLD_IMPACT_PROFILES:
            archetype = match_event_archetype("IR", title_fa) or "IR_GOLD_COIN_AUCTION"
        polarity = str(
            (historical_profile(archetype) or {}).get("gold_polarity") or ""
        )
        if polarity not in DOMESTIC_POLARITIES:
            archetype = "IR_GOLD_COIN_AUCTION"
        events.append(
            _domestic_event(
                archetype=archetype,
                title_fa=title_fa,
                title_en=str(item.get("title_en") or title_fa),
                moment=moment,
                kind="CUSTOM",
                note_fa=str(item.get("note_fa") or "رویداد ثبت‌شده توسط اپراتور"),
                source="custom",
                importance=_importance_code(item.get("importance") or "HIGH"),
            )
        )
    return events


def build_iran_domestic_events(
    now: datetime | None = None,
    *,
    news_items: Sequence[Mapping[str, Any]] = (),
    custom_events: Sequence[Mapping[str, Any]] = (),
    days: int = IRAN_AUCTION_SCHEDULE_DAYS,
) -> list[dict[str, Any]]:
    """Merge recurring auctions, RSS anchors, and operator events."""

    observed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    merged: list[dict[str, Any]] = []
    for event in custom_events or ():
        if isinstance(event, Mapping):
            merged.append(dict(event))
    merged.extend(build_iran_domestic_schedule(observed_at, days=days))
    merged.extend(detect_iran_domestic_news_events(news_items, now=observed_at))
    deduped: dict[tuple[str, int], dict[str, Any]] = {}
    for event in merged:
        archetype = str(event.get("archetype") or "")
        epoch = int(_number(event.get("event_epoch"), default=0.0))
        if not archetype:
            continue
        key = (archetype, epoch // 3600)
        if key in deduped and str(event.get("source")) != "custom":
            continue
        deduped[key] = event
    return sorted(
        deduped.values(), key=lambda item: int(_number(item.get("event_epoch")))
    )



# ---------------------------------------------------------------------------
# Global stock markets & cross-asset ounce transmission (Stage 4A)
# ---------------------------------------------------------------------------

GLOBAL_MARKET_GROUPS: tuple[dict[str, str], ...] = (
    {"code": "US_EQUITIES", "label_fa": "بورس آمریکا و وال‌استریت"},
    {"code": "CHINA_EQUITIES", "label_fa": "بورس چین و هنگ‌کنگ"},
    {"code": "GLOBAL_EQUITIES", "label_fa": "بورس‌های آسیا، اروپا و بریتانیا"},
    {"code": "OUNCE_CROSS_ASSETS", "label_fa": "اونس و محرک‌های بین‌بازاری"},
)

#: Canonical ticker -> display metadata.  Insertion order is the published
#: order of ``global_markets["quotes"]`` and of the scanner request.
GLOBAL_MARKET_SPECS: dict[str, dict[str, Any]] = {
    "SP:SPX": {
        "symbol": "SP:SPX",
        "group": "US_EQUITIES",
        "kind": "US_EQUITY",
        "name_fa": "شاخص S&P 500 آمریکا",
        "short_fa": "S&P 500",
        "region_fa": "آمریکا",
        "aliases": (),
    },
    "NASDAQ:NDX": {
        "symbol": "NASDAQ:NDX",
        "group": "US_EQUITIES",
        "kind": "US_EQUITY",
        "name_fa": "شاخص فناوری نزدک ۱۰۰",
        "short_fa": "Nasdaq 100",
        "region_fa": "آمریکا",
        "aliases": (),
    },
    "DJ:DJI": {
        "symbol": "DJ:DJI",
        "group": "US_EQUITIES",
        "kind": "US_EQUITY",
        "name_fa": "شاخص صنعتی داوجونز",
        "short_fa": "Dow Jones",
        "region_fa": "آمریکا",
        "aliases": (),
    },
    "CBOE:VIX": {
        "symbol": "CBOE:VIX",
        "group": "US_EQUITIES",
        "kind": "VOLATILITY",
        "name_fa": "شاخص ترس وال‌استریت (VIX)",
        "short_fa": "VIX",
        "region_fa": "آمریکا",
        "aliases": ("TVC:VIX",),
    },
    "SSE:000001": {
        "symbol": "SSE:000001",
        "group": "CHINA_EQUITIES",
        "kind": "CHINA_EQUITY",
        "name_fa": "بورس شانگهای چین (SSE)",
        "short_fa": "Shanghai SSE",
        "region_fa": "چین",
        "aliases": (),
    },
    "HSI:HSI": {
        "symbol": "HSI:HSI",
        "group": "CHINA_EQUITIES",
        "kind": "CHINA_EQUITY",
        "name_fa": "بورس هنگ‌کنگ (Hang Seng)",
        "short_fa": "Hang Seng",
        "region_fa": "هنگ‌کنگ / چین",
        "aliases": (),
    },
    "AMEX:FXI": {
        "symbol": "AMEX:FXI",
        "group": "CHINA_EQUITIES",
        "kind": "CHINA_EQUITY",
        "name_fa": "سهام شرکت‌های بزرگ چین (FXI)",
        "short_fa": "China FXI",
        "region_fa": "چین",
        "aliases": (),
    },
    "TVC:NI225": {
        "symbol": "TVC:NI225",
        "group": "GLOBAL_EQUITIES",
        "kind": "GLOBAL_EQUITY",
        "name_fa": "بورس توکیو ژاپن (Nikkei 225)",
        "short_fa": "Nikkei 225",
        "region_fa": "ژاپن",
        "aliases": (),
    },
    "KRX:KOSPI": {
        "symbol": "KRX:KOSPI",
        "group": "GLOBAL_EQUITIES",
        "kind": "GLOBAL_EQUITY",
        "name_fa": "بورس سئول کره‌جنوبی (KOSPI)",
        "short_fa": "KOSPI",
        "region_fa": "کره‌جنوبی",
        "aliases": (),
    },
    "TVC:SX5E": {
        "symbol": "TVC:SX5E",
        "group": "GLOBAL_EQUITIES",
        "kind": "GLOBAL_EQUITY",
        "name_fa": "بورس منطقه یورو (Euro Stoxx 50)",
        "short_fa": "Euro Stoxx 50",
        "region_fa": "اروپا",
        "aliases": (),
    },
    "XETR:DAX": {
        "symbol": "XETR:DAX",
        "group": "GLOBAL_EQUITIES",
        "kind": "GLOBAL_EQUITY",
        "name_fa": "بورس فرانکفورت آلمان (DAX)",
        "short_fa": "DAX",
        "region_fa": "آلمان",
        "aliases": (),
    },
    "FTSE:UKX": {
        "symbol": "FTSE:UKX",
        "group": "GLOBAL_EQUITIES",
        "kind": "GLOBAL_EQUITY",
        "name_fa": "بورس لندن بریتانیا (FTSE 100)",
        "short_fa": "FTSE 100",
        "region_fa": "بریتانیا",
        "aliases": ("TVC:UKX",),
    },
    "TVC:STI": {
        "symbol": "TVC:STI",
        "group": "GLOBAL_EQUITIES",
        "kind": "GLOBAL_EQUITY",
        "name_fa": "بورس سنگاپور (STI)",
        "short_fa": "Singapore STI",
        "region_fa": "سنگاپور",
        "aliases": ("SGX:STI",),
    },
    "OANDA:XAUUSD": {
        "symbol": "OANDA:XAUUSD",
        "group": "OUNCE_CROSS_ASSETS",
        "kind": "GOLD",
        "name_fa": "اونس جهانی طلا (XAU/USD)",
        "short_fa": "XAU/USD",
        "region_fa": "جهانی",
        "aliases": ("TVC:GOLD",),
    },
    "TVC:DXY": {
        "symbol": "TVC:DXY",
        "group": "OUNCE_CROSS_ASSETS",
        "kind": "DOLLAR",
        "name_fa": "شاخص دلار جهانی (DXY)",
        "short_fa": "DXY",
        "region_fa": "آمریکا",
        "aliases": (),
    },
    "TVC:US10Y": {
        "symbol": "TVC:US10Y",
        "group": "OUNCE_CROSS_ASSETS",
        "kind": "YIELD",
        "name_fa": "بازده اوراق ۱۰ساله آمریکا",
        "short_fa": "US 10Y",
        "region_fa": "آمریکا",
        "aliases": (),
    },
    "TVC:US02Y": {
        "symbol": "TVC:US02Y",
        "group": "OUNCE_CROSS_ASSETS",
        "kind": "YIELD",
        "name_fa": "بازده اوراق ۲ساله آمریکا",
        "short_fa": "US 2Y",
        "region_fa": "آمریکا",
        "aliases": (),
    },
    "NYMEX:CL1!": {
        "symbol": "NYMEX:CL1!",
        "group": "OUNCE_CROSS_ASSETS",
        "kind": "OIL",
        "name_fa": "نفت خام آمریکا (WTI)",
        "short_fa": "WTI Oil",
        "region_fa": "جهانی",
        "aliases": ("TVC:USOIL",),
    },
}

GLOBAL_MARKET_SYMBOLS: tuple[str, ...] = tuple(GLOBAL_MARKET_SPECS)

GLOBAL_MARKET_ALIASES: dict[str, str] = {
    alias: symbol
    for symbol, spec in GLOBAL_MARKET_SPECS.items()
    for alias in spec["aliases"]
}

GLOBAL_REGIME_LABELS_FA: dict[str, str] = {
    "SAFE_HAVEN_RISK_OFF": "ریسک‌گریزی بورس و تقاضای پناهگاه امن",
    "DOLLAR_YIELD_PRESSURE": "فشار دلار و بازده اوراق بر اونس",
    "US_EQUITY_RISK_ON": "ریسک‌پذیری وال‌استریت و رقابت با طلا",
    "CHINA_ASIA_DEFENSIVE_BID": "فشار بورس چین و آسیا",
    "BALANCED_CONSOLIDATION": "تثبیت متعادل میان‌بازاری",
}

#: TradingView scanner column order used for every canonical ticker.
GLOBAL_MARKET_SCANNER_COLUMNS: tuple[str, ...] = (
    "name",
    "description",
    "close",
    "change",
    "change_abs",
    "Perf.W",
    "Perf.1M",
    "high",
    "low",
)


def resolve_global_market_symbol(symbol: object) -> str | None:
    """Map an exchange alias (``TVC:GOLD``) onto its canonical ticker."""

    text = str(symbol or "").strip().upper()
    if not text:
        return None
    if text in GLOBAL_MARKET_SPECS:
        return text
    return GLOBAL_MARKET_ALIASES.get(text)


def _optional_number(value: object) -> float | None:
    """Parse a scanner cell into a float, keeping ``None`` as missing."""

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    numeric = _number(value, default=math.nan)
    return numeric if math.isfinite(numeric) else None


def _quote_metrics(
    raw: Mapping[str, Any],
) -> tuple[
    float | None,
    float,
    float | None,
    float | None,
    float | None,
    float | None,
    float | None,
]:
    """Extract ``(price, change_pct, change_abs, perf_w, perf_1m, high, low)``."""

    values = raw.get("d")
    if isinstance(values, (list, tuple)) and len(values) >= 3:
        def cell(index: int) -> object:
            return values[index] if len(values) > index else None

        return (
            _optional_number(cell(2)),
            _optional_number(cell(3)) or 0.0,
            _optional_number(cell(4)),
            _optional_number(cell(5)),
            _optional_number(cell(6)),
            _optional_number(cell(7)),
            _optional_number(cell(8)),
        )
    return (
        _optional_number(raw.get("price", raw.get("close"))),
        _optional_number(
            raw.get("change_pct_1d", raw.get("change", raw.get("change_pct")))
        )
        or 0.0,
        _optional_number(raw.get("change_abs_1d", raw.get("change_abs"))),
        _optional_number(raw.get("perf_week_pct")),
        _optional_number(raw.get("perf_month_pct")),
        _optional_number(raw.get("high_1d", raw.get("high"))),
        _optional_number(raw.get("low_1d", raw.get("low"))),
    )


def _global_price_text(symbol: str, price: float) -> str:
    """Smart-decimal Persian price: yields carry 3 decimals plus a ``%`` badge."""

    kind = str(GLOBAL_MARKET_SPECS[symbol]["kind"])
    if kind == "YIELD":
        return to_persian_digits(f"{price:.3f}") + "%"
    if kind == "GOLD" or abs(price) < 1000.0:
        return fa_number(price, decimals=2)
    return fa_number(price, decimals=0)


def _global_pct_text(value: float | None) -> str:
    return "—" if value is None else f"{fa_signed(value, decimals=2)}%"


def _global_direction(change_pct: float) -> str:
    if change_pct > 0.05:
        return "UP"
    if change_pct < -0.05:
        return "DOWN"
    return "FLAT"


def global_market_gold_transmission(
    kind: object, price: float, change_pct: float
) -> dict[str, str]:
    """Causal stock/cross-asset -> ounce transmission for one quote."""

    def signal(code: str, explanation_fa: str) -> dict[str, str]:
        return {
            "gold_signal": code,
            "signal_label_fa": GOLD_SIGNAL_LABELS_FA[code],
            "gold_transmission_fa": explanation_fa,
        }

    channel = str(kind or "")
    if channel == "DOLLAR":
        if change_pct >= 0.15:
            return signal("BEARISH_GOLD", "تقویت شاخص دلار ← فشار مستقیم بر اونس")
        if change_pct <= -0.15:
            return signal("BULLISH_GOLD", "تضعیف دلار جهانی ← حمایت مستقیم از اونس")
        return signal("NEUTRAL", "نوسان محدود شاخص دلار")
    if channel == "YIELD":
        if change_pct >= 0.45:
            return signal(
                "BEARISH_GOLD", "رشد بازده اوراق خزانه ← افزایش هزینه فرصت طلا"
            )
        if change_pct <= -0.45:
            return signal(
                "BULLISH_GOLD", "افت بازده اوراق خزانه ← حمایت از اونس بدون بهره"
            )
        return signal("NEUTRAL", "ثبات نسبی بازده اوراق آمریکا")
    if channel == "VOLATILITY":
        if price >= 20.0 or change_pct >= 5.0:
            return signal(
                "BULLISH_GOLD", "جهش شاخص ترس وال‌استریت ← تقاضای پناهگاه امن اونس"
            )
        if price < 15.0 and change_pct <= -4.0:
            return signal(
                "BEARISH_GOLD", "فرونشستن ترس بازار سهام ← کاهش تقاضای پوششی طلا"
            )
        return signal("NEUTRAL", "نوسان متعادل شاخص VIX")
    if channel == "US_EQUITY":
        if change_pct <= -0.75:
            return signal(
                "BULLISH_GOLD", "افت وال‌استریت ← چرخش تدافعی سرمایه به طلا"
            )
        if change_pct >= 0.75:
            return signal(
                "BEARISH_GOLD", "رالی ریسک‌پذیری وال‌استریت ← جذب سرمایه رقیب طلا"
            )
        return signal("NEUTRAL", "معاملات متعادل سهام آمریکا")
    if channel == "CHINA_EQUITY":
        if change_pct <= -0.70:
            return signal(
                "BULLISH_GOLD",
                "افت بورس چین/هنگ‌کنگ ← تقویت تقاضای طلای فیزیکی در چین",
            )
        if change_pct >= 1.20:
            return signal(
                "BULLISH_GOLD",
                "رالی محرک اقتصادی چین ← تقویت یوآن و حمایت کالایی از طلا",
            )
        return signal("NEUTRAL", "نوسان متعادل بورس چین")
    if channel == "GLOBAL_EQUITY":
        if change_pct <= -1.0:
            return signal(
                "BULLISH_GOLD",
                "ریزش سهام آسیا/اروپا ← گریز از ریسک و تقاضای امن اونس",
            )
        if change_pct >= 1.0:
            return signal(
                "BEARISH_GOLD", "رشد بورس‌های جهانی ← کاهش تقاضای پناهگاه امن"
            )
        return signal("NEUTRAL", "تعادل نسبی بورس منطقه")
    if channel == "OIL":
        if change_pct >= 1.5:
            return signal(
                "BULLISH_GOLD", "جهش نفت خام ← تحریک انتظارات تورمی به نفع طلا"
            )
        if change_pct <= -1.5:
            return signal("BEARISH_GOLD", "افت نفت خام ← تعدیل انتظارات تورمی")
        return signal("NEUTRAL", "ثبات نسبی قیمت نفت")
    if change_pct >= 0.25:
        return signal("BULLISH_GOLD", "مومنتوم روزانه صعودی اونس جهانی")
    if change_pct <= -0.25:
        return signal("BEARISH_GOLD", "فشار فروش روزانه روی اونس جهانی")
    return signal("NEUTRAL", "تثبیت اونس در محدوده فعلی")


def normalize_global_market_quotes(
    raw_quotes: Iterable[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Normalise scanner rows *and* already-normalised cached quotes."""

    by_symbol: dict[str, dict[str, Any]] = {}
    for raw in raw_quotes or ():
        if not isinstance(raw, Mapping):
            continue
        symbol = resolve_global_market_symbol(
            raw.get("s") or raw.get("symbol") or raw.get("ticker")
        )
        if symbol is None or symbol in by_symbol:
            continue
        price, change_pct, change_abs, perf_week, perf_month, high, low = (
            _quote_metrics(raw)
        )
        if price is None:
            continue
        spec = GLOBAL_MARKET_SPECS[symbol]
        by_symbol[symbol] = {
            "symbol": symbol,
            "group": str(spec["group"]),
            "kind": str(spec["kind"]),
            "name_fa": str(spec["name_fa"]),
            "short_fa": str(spec["short_fa"]),
            "region_fa": str(spec["region_fa"]),
            "price": round(price, 4),
            "change_pct_1d": round(change_pct, 2),
            "change_abs_1d": None if change_abs is None else round(change_abs, 4),
            "perf_week_pct": None if perf_week is None else round(perf_week, 2),
            "perf_month_pct": None if perf_month is None else round(perf_month, 2),
            "high_1d": None if high is None else round(high, 4),
            "low_1d": None if low is None else round(low, 4),
            "price_text": _global_price_text(symbol, price),
            "change_pct_text": _global_pct_text(change_pct),
            "perf_week_text": _global_pct_text(perf_week),
            "perf_month_text": _global_pct_text(perf_month),
            "direction": _global_direction(change_pct),
            **global_market_gold_transmission(spec["kind"], price, change_pct),
        }
    return [
        by_symbol[symbol] for symbol in GLOBAL_MARKET_SYMBOLS if symbol in by_symbol
    ]


def _market_average(quotes: Sequence[Mapping[str, Any]]) -> float | None:
    """Mean 1-day change of a quote subset (``None`` when no data)."""

    changes = [
        float(quote["change_pct_1d"])
        for quote in quotes
        if _optional_number(quote.get("change_pct_1d")) is not None
    ]
    if not changes:
        return None
    return round(sum(changes) / len(changes), 2)


def _price_or_text(value: object) -> str:
    return "—" if value is None else str(value)


def build_global_markets_intelligence(
    raw_quotes: Iterable[Mapping[str, Any]] = (),
    *,
    xau_usd: float = DEFAULT_XAU_USD,
    melted_toman: int = DEFAULT_MELTED_TOMAN,
) -> dict[str, Any]:
    """Grouped global-market board plus the composite ounce regime."""

    quotes = normalize_global_market_quotes(raw_quotes)
    by_symbol = {str(quote["symbol"]): quote for quote in quotes}
    groups: list[dict[str, Any]] = []
    for group in GLOBAL_MARKET_GROUPS:
        code = str(group["code"])
        label_fa = str(group["label_fa"])
        items = [quote for quote in quotes if quote["group"] == code]
        average = _market_average(items)
        bullish = sum(1 for item in items if item["gold_signal"] == "BULLISH_GOLD")
        bearish = sum(1 for item in items if item["gold_signal"] == "BEARISH_GOLD")
        summary_fa = (
            f"میانگین تغییر {fa_number(len(items))} نماد: {_global_pct_text(average)} · "
            f"{fa_number(bullish)} حامی اونس / {fa_number(bearish)} فشار نزولی"
            if items
            else "داده‌ای برای این گروه دریافت نشده است"
        )
        groups.append(
            {
                "code": code,
                "label_fa": label_fa,
                "avg_change_pct_1d": average,
                "regional_summary_fa": summary_fa,
                "items": items,
                "item_count": len(items),
            }
        )

    us_quotes = [
        quote
        for quote in quotes
        if quote["group"] == "US_EQUITIES" and quote["kind"] == "US_EQUITY"
    ]
    china_quotes = [quote for quote in quotes if quote["group"] == "CHINA_EQUITIES"]
    global_quotes = [quote for quote in quotes if quote["group"] == "GLOBAL_EQUITIES"]
    us_avg = _market_average(us_quotes)
    china_avg = _market_average(china_quotes)
    global_avg = _market_average(global_quotes)

    def field(symbol: str, key: str) -> Any:
        quote = by_symbol.get(symbol)
        return None if quote is None else quote.get(key)

    vix_price = field("CBOE:VIX", "price")
    dxy_price = field("TVC:DXY", "price")
    dxy_change = field("TVC:DXY", "change_pct_1d")
    us10y_price = field("TVC:US10Y", "price")
    us10y_change = field("TVC:US10Y", "change_pct_1d")
    xau_quote = by_symbol.get("OANDA:XAUUSD")
    xau_price = float(xau_quote["price"]) if xau_quote else round(float(xau_usd), 2)
    xau_change = float(xau_quote["change_pct_1d"]) if xau_quote else None
    bullish_count = sum(1 for quote in quotes if quote["gold_signal"] == "BULLISH_GOLD")
    bearish_count = sum(1 for quote in quotes if quote["gold_signal"] == "BEARISH_GOLD")

    risk_off = (
        (vix_price is not None and float(vix_price) >= 20.0)
        or (us_avg is not None and us_avg <= -0.75)
        or (global_avg is not None and global_avg <= -1.0)
    )
    dollar_yield_pressure = (
        dxy_change is not None and float(dxy_change) >= 0.15
    ) or (us10y_change is not None and float(us10y_change) >= 0.45)
    if not quotes:
        regime_code = "BALANCED_CONSOLIDATION"
    elif risk_off:
        regime_code = "SAFE_HAVEN_RISK_OFF"
    elif dollar_yield_pressure:
        regime_code = "DOLLAR_YIELD_PRESSURE"
    elif us_avg is not None and us_avg >= 0.75:
        regime_code = "US_EQUITY_RISK_ON"
    elif china_avg is not None and china_avg <= -0.70:
        regime_code = "CHINA_ASIA_DEFENSIVE_BID"
    else:
        regime_code = "BALANCED_CONSOLIDATION"
    regime_label_fa = GLOBAL_REGIME_LABELS_FA[regime_code]

    if not quotes:
        executive_summary_fa = (
            "داده‌ای از بورس‌های جهانی و محرک‌های بین‌بازاری اونس در دسترس نیست. "
            "تا برقراری اتصال، تحلیل اونس و آبشده تنها بر تقویم و اخبار استوار است."
        )
    else:
        executive_summary_fa = (
            "سهام آمریکا با میانگین "
            f"{_global_pct_text(us_avg)} و VIX در {_price_or_text(field('CBOE:VIX', 'price_text'))}، "
            f"سهام چین و هنگ‌کنگ با {_global_pct_text(china_avg)} و بورس‌های آسیا و اروپا با "
            f"{_global_pct_text(global_avg)} معامله می‌شوند. "
            f"دلار در {_price_or_text(field('TVC:DXY', 'price_text'))} "
            f"({_global_pct_text(dxy_change)}) و بازده ۱۰ساله آمریکا در "
            f"{_price_or_text(field('TVC:US10Y', 'price_text'))}، اونس را در "
            f"{fa_number(xau_price, decimals=2)} دلار ({_global_pct_text(xau_change)}) و "
            f"آبشده را در {fa_number(melted_toman)} تومان با برآیند «{regime_label_fa}» قرار می‌دهد."
        )

    return {
        "status": "OK" if quotes else "NO_DATA",
        "status_label_fa": "زنده" if quotes else "بدون داده",
        "quote_count": len(quotes),
        "groups": groups,
        "quotes": quotes,
        "regime": {
            "regime_code": regime_code,
            "regime_label_fa": regime_label_fa,
            "bullish_gold_count": bullish_count,
            "bearish_gold_count": bearish_count,
            "us_avg_change_pct": us_avg,
            "china_avg_change_pct": china_avg,
            "global_avg_change_pct": global_avg,
            "vix_price": vix_price,
            "dxy_price": dxy_price,
            "dxy_change_pct": dxy_change,
            "us10y_price": us10y_price,
            "xau_price": round(xau_price, 2),
            "xau_change_pct": xau_change,
            "executive_summary_fa": executive_summary_fa,
        },
    }

# ---------------------------------------------------------------------------
# News digest (Google News RSS -> classified Persian topic cards)
# ---------------------------------------------------------------------------

DOMESTIC_NEWS_TOPICS: tuple[str, ...] = (
    "حراج طلا و سکه ایران",
    "سیاست ارزی و دلار ایران",
)

#: Stock-market topics are matched before the generic gold/Fed rules so an
#: explicit index headline is never swallowed by a macro keyword.
EQUITY_NEWS_TOPICS: tuple[str, ...] = (
    "بورس آمریکا و وال‌استریت",
    "بورس چین و شرق آسیا",
    "بورس‌های اروپا و جهان",
)

NEWS_CATEGORY_LABELS_FA: dict[str, str] = {
    "IRAN_MARKET": "طلا و ارز ایران",
    "OUNCE_MACRO": "اونس و اقتصاد کلان",
    "GEOPOLITICS": "سیاسی و ژئوپلیتیک",
    "US_STOCKS": "بورس آمریکا",
    "CN_ASIA_STOCKS": "بورس چین و آسیا",
    "EU_GLOBAL_STOCKS": "بورس اروپا و جهان",
}

NEWS_CATEGORY_ORDER: tuple[str, ...] = (
    "IRAN_MARKET",
    "US_STOCKS",
    "CN_ASIA_STOCKS",
    "EU_GLOBAL_STOCKS",
    "OUNCE_MACRO",
    "GEOPOLITICS",
)

DEFAULT_NEWS_DIGEST_LIMIT = 16

NEWS_TOPIC_RULES: tuple[dict[str, Any], ...] = (
    {
        "topic_fa": "بورس آمریکا و وال‌استریت",
        "category_code": "US_STOCKS",
        "keywords": (
            "wall street",
            "s&p 500",
            "s&p500",
            "nasdaq",
            "dow jones",
            "dow ",
            "vix",
            "u.s. stocks",
            "us stocks",
            "american stocks",
            "بورس آمریکا",
            "وال استریت",
            "وال‌استریت",
            "شاخص نزدک",
            "داوجونز",
        ),
    },
    {
        "topic_fa": "بورس چین و شرق آسیا",
        "category_code": "CN_ASIA_STOCKS",
        "keywords": (
            "shanghai",
            "hang seng",
            "csi 300",
            "china stock",
            "chinese stock",
            "chinese shares",
            "china shares",
            "hong kong stock",
            "pboc",
            "beijing stimulus",
            "nikkei",
            "kospi",
            "tokyo stock",
            "asian stocks",
            "asian shares",
            "بورس چین",
            "بورس شانگهای",
            "هنگ کنگ",
            "هنگ‌کنگ",
            "بورس توکیو",
            "شاخص نیکی",
            "محرک اقتصادی چین",
        ),
    },
    {
        "topic_fa": "بورس‌های اروپا و جهان",
        "category_code": "EU_GLOBAL_STOCKS",
        "keywords": (
            "european stock",
            "european shares",
            "euro stoxx",
            "stoxx 600",
            "stoxx 50",
            "dax",
            "ftse",
            "cac 40",
            "global stocks",
            "world stocks",
            "global equities",
            "بورس اروپا",
            "بورس لندن",
            "بورس آلمان",
            "سهام جهانی",
        ),
    },
    {
        "topic_fa": "حراج طلا و سکه ایران",
        "category_code": "IRAN_MARKET",
        "keywords": (
            "حراج",
            "شمش",
            "سکه",
            "طلای آبشده",
            "آبشده",
            "coin auction",
            "bullion",
        ),
    },
    {
        "topic_fa": "سیاست ارزی و دلار ایران",
        "category_code": "IRAN_MARKET",
        "keywords": (
            "دلار",
            "تتر",
            "ارز",
            "بانک مرکزی ایران",
            "بازار آزاد",
            "نرخ ارز",
            "currency",
            "rial",
        ),
    },
    {
        "topic_fa": "اونس جهانی و بانک‌های مرکزی",
        "category_code": "OUNCE_MACRO",
        "keywords": (
            "gold",
            "xau",
            "ounce",
            "bullion price",
            "central bank",
            "ecb",
            "boj",
            "bank of england",
            "اونس",
            "طلای جهانی",
        ),
    },
    {
        "topic_fa": "اشتغال و نرخ بهره آمریکا",
        "category_code": "OUNCE_MACRO",
        "keywords": (
            "payroll",
            "unemployment",
            "jobless",
            "adp",
            "jolts",
            "fomc",
            "federal reserve",
            "fed ",
            "interest rate",
            "اشتغال",
            "نرخ بهره آمریکا",
            "فدرال رزرو",
        ),
    },
    {
        "topic_fa": "اخبار سیاسی و ژئوپلیتیک",
        "category_code": "GEOPOLITICS",
        "keywords": (
            "sanction",
            "war",
            "tension",
            "conflict",
            "attack",
            "geopolit",
            "تحریم",
            "جنگ",
            "تنش",
            "مذاکره",
            "حمله",
            "سیاسی",
        ),
    },
)

_SUPPORTIVE_HINTS = (
    "record",
    "rally",
    "surge",
    "gain",
    "rise",
    "safe haven",
    "rate cut",
    "dovish",
    "weak jobs",
    "layoff",
    "رکورد",
    "صعود",
    "افزایش قیمت",
    "خرید بانک مرکزی",
    "کاهش نرخ بهره",
    "افت اشتغال",
    "تقاضای فیزیکی",
)
_DAMPENING_HINTS = (
    "sell",
    "selloff",
    "drop",
    "fall",
    "slide",
    "hawkish",
    "strong jobs",
    "rate hike",
    "فروش",
    "افت",
    "ریزش",
    "عرضه",
    "مداخله",
    "کنترل قیمت",
    "افزایش نرخ بهره",
)

#: Stock-market headlines invert the usual polarity: a selloff *helps* gold.
_EQUITY_SELLOFF_HINTS = (
    "vix",
    "rout",
    "plunge",
    "slump",
    "selloff",
    "sell-off",
    "sells off",
    "tumble",
    "drop",
    "fall",
    "fell",
    "fear",
    "risk-off",
    "ریزش بورس",
    "سقوط سهام",
    "افت بورس",
    "ترس بازار",
)
_EQUITY_RISK_ON_HINTS = (
    "stocks hit record",
    "record high",
    "record close",
    "all-time high",
    "wall street rallies",
    "nasdaq jumps",
    "rallies",
    "rally",
    "jumps",
    "surges",
    "soars",
    "climb",
    "risk-on",
    "رکورد",
    "جهش بورس",
    "صعود بورس",
)
_EQUITY_STIMULUS_HINTS = (
    "stimulus",
    "pboc cut",
    "beijing stimulus",
    "محرک اقتصادی چین",
)

NEWS_TOPICS_FA: tuple[str, ...] = tuple(
    str(rule["topic_fa"]) for rule in NEWS_TOPIC_RULES
)

#: ``(category_code, impact_code)`` -> one practical Persian causal sentence
#: describing how the headline transmits into the ounce and melted gold.
NEWS_ANALYSIS_MATRIX_FA: dict[tuple[str, str], str] = {
    ("IRAN_MARKET", "DAMPENING"): (
        "عرضه و حراج داخلی حباب سکه و آبشده را تخلیه می‌کند و اثر مستقیمی بر اونس جهانی ندارد."
    ),
    ("IRAN_MARKET", "SUPPORTIVE"): (
        "فشار ارزی و تقاضای داخلی، آبشده و سکه را بالاتر می‌برد بدون آنکه اونس جهانی را جابه‌جا کند."
    ),
    ("IRAN_MARKET", "VOLATILE"): (
        "بازار داخلی طلا و ارز در حالت انتظار است و تا روشن‌شدن سیاست ارزی، نوسان آبشده ادامه دارد."
    ),
    ("OUNCE_MACRO", "SUPPORTIVE"): (
        "سیگنال کاهش نرخ بهره و تقاضای بانک‌های مرکزی اونس را بالا می‌برد و آبشده را با دلار همراه می‌کند."
    ),
    ("OUNCE_MACRO", "DAMPENING"): (
        "دلار قوی‌تر و نرخ بهره بالاتر هزینه نگهداری طلا را بالا می‌برد و فشار نزولی بر اونس می‌آورد."
    ),
    ("OUNCE_MACRO", "VOLATILE"): (
        "ابهام در داده‌های کلان اونس را دوطرفه نگه می‌دارد و جهت آبشده را به دلار می‌سپارد."
    ),
    ("GEOPOLITICS", "SUPPORTIVE"): (
        "تنش ژئوپلیتیک تقاضای پناهگاه امن را فعال می‌کند و اول بر اونس و سپس بر آبشده اثر می‌گذارد."
    ),
    ("GEOPOLITICS", "DAMPENING"): (
        "کاهش تنش سیاسی پرمیوم ریسک طلا را تخلیه می‌کند و فشار فروش موقت روی اونس می‌آورد."
    ),
    ("GEOPOLITICS", "VOLATILE"): (
        "خبر سیاسی بدون نتیجه قطعی است و اثر آن بیشتر نوسان کوتاه‌مدت روی اونس و آبشده است."
    ),
    ("US_STOCKS", "SUPPORTIVE"): (
        "ریزش وال‌استریت و جهش VIX سرمایه را به پناهگاه امن می‌برد و از اونس حمایت می‌کند."
    ),
    ("US_STOCKS", "DAMPENING"): (
        "رالی ریسک‌پذیری سهام آمریکا سرمایه رقیب طلا را جذب می‌کند و اونس را در فشار نگه می‌دارد."
    ),
    ("US_STOCKS", "VOLATILE"): (
        "معاملات متعادل وال‌استریت سیگنال واضحی برای طلا نمی‌سازد و اونس را در محدوده فعلی نگه می‌دارد."
    ),
    ("CN_ASIA_STOCKS", "SUPPORTIVE"): (
        "افت بورس چین و آسیا تقاضای طلای فیزیکی و یوآن را تقویت می‌کند و به اونس کمک می‌رساند."
    ),
    ("CN_ASIA_STOCKS", "DAMPENING"): (
        "بهبود بورس چین و آسیا اشتهای ریسک را بالا می‌برد و تقاضای پوششی طلا را کم می‌کند."
    ),
    ("CN_ASIA_STOCKS", "VOLATILE"): (
        "بورس چین و آسیا در انتظار محرک اقتصادی است و اثر آن روی طلا محدود و دوطرفه می‌ماند."
    ),
    ("EU_GLOBAL_STOCKS", "SUPPORTIVE"): (
        "ریزش بورس‌های اروپا و جهان گریز از ریسک را فعال می‌کند و تقاضای امن اونس را بالا می‌برد."
    ),
    ("EU_GLOBAL_STOCKS", "DAMPENING"): (
        "رشد بورس‌های جهانی ریسک‌پذیری را بالا می‌برد و جذابیت نسبی طلا را کاهش می‌دهد."
    ),
    ("EU_GLOBAL_STOCKS", "VOLATILE"): (
        "بورس‌های اروپا و جهان تعادل نسبی دارند و اثر انتقالی آن بر اونس خنثی است."
    ),
}

_NEWS_ANALYSIS_FALLBACK_FA: dict[str, str] = {
    "SUPPORTIVE": "این خبر تقاضای پناهگاه امن را تقویت می‌کند و به اونس و آبشده کمک می‌رساند.",
    "DAMPENING": "این خبر فشار کاهنده بر حباب طلا می‌آورد و اشتهای ریسک را بالا می‌برد.",
    "VOLATILE": "اثر این خبر دوطرفه است و تا روشن‌شدن جزئیات، نوسان طلا ادامه دارد.",
}


def news_causal_analysis_fa(category_code: object, impact_code: object) -> str:
    """One practical Persian sentence on the ounce/melted-gold channel."""

    impact = str(impact_code or "VOLATILE")
    key = (str(category_code or ""), impact)
    return NEWS_ANALYSIS_MATRIX_FA.get(key) or _NEWS_ANALYSIS_FALLBACK_FA.get(
        impact, _NEWS_ANALYSIS_FALLBACK_FA["VOLATILE"]
    )


def news_equity_impact(text: str) -> str:
    """Stock-to-gold polarity: selloff/fear helps gold, risk-on dampens it."""

    if any(hint in text for hint in _EQUITY_STIMULUS_HINTS):
        return "SUPPORTIVE"
    if any(hint in text for hint in _EQUITY_SELLOFF_HINTS):
        return "SUPPORTIVE"
    if any(hint in text for hint in _EQUITY_RISK_ON_HINTS):
        return "DAMPENING"
    return "VOLATILE"


def clean_news_title(title: object) -> str:
    """Strip HTML entities and the trailing ``- Source`` suffix."""

    text = html.unescape(str(title or "")).strip()
    text = _SOURCE_SUFFIX.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def classify_news_item(title: object) -> dict[str, str]:
    """Map one headline onto a Persian topic tag, category, and gold impact."""

    text = str(title or "").lower()
    topic = "اخبار سیاسی و ژئوپلیتیک"
    category = "GEOPOLITICS"
    for rule in NEWS_TOPIC_RULES:
        if any(keyword in text for keyword in rule["keywords"]):
            topic = str(rule["topic_fa"])
            category = str(rule["category_code"])
            break
    supportive = any(hint in text for hint in _SUPPORTIVE_HINTS)
    dampening = any(hint in text for hint in _DAMPENING_HINTS)
    if topic in EQUITY_NEWS_TOPICS:
        impact = news_equity_impact(text)
    elif topic == DOMESTIC_NEWS_TOPICS[0]:
        impact = "DAMPENING"
    elif topic == DOMESTIC_NEWS_TOPICS[1]:
        impact = "DAMPENING" if dampening else ("SUPPORTIVE" if supportive else "VOLATILE")
    elif supportive and not dampening:
        impact = "SUPPORTIVE"
    elif dampening and not supportive:
        impact = "DAMPENING"
    else:
        impact = "VOLATILE"
    return {
        "topic_fa": topic,
        "category_code": category,
        "category_label_fa": NEWS_CATEGORY_LABELS_FA[category],
        "impact_code": impact,
        "impact_fa": NEWS_IMPACT_LABELS_FA[impact],
        "analysis_fa": news_causal_analysis_fa(category, impact),
    }



def parse_news_feed(
    xml_text: object, *, source: str = "", now: datetime | None = None
) -> list[dict[str, Any]]:
    """Parse Google-News RSS safely; malformed XML yields an empty list."""

    text = str(xml_text or "").strip()
    if not text:
        return []
    try:
        root = ElementTree.fromstring(text)
    except (ElementTree.ParseError, ValueError):
        return []
    observed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    items: list[dict[str, Any]] = []
    for node in root.iter("item"):
        title = clean_news_title(node.findtext("title"))
        if not title:
            continue
        published = _parse_utc(node.findtext("pubDate"))
        source_text = clean_news_title(node.findtext("source")) or source
        fields = tehran_datetime_fields(published) if published else None
        items.append(
            {
                "title": title,
                "link": str(node.findtext("link") or "").strip(),
                "source": source_text,
                "published_utc": (
                    _iso_utc(published) if published else _iso_utc(observed_at)
                ),
                "published_epoch": (
                    int(published.timestamp())
                    if published
                    else int(observed_at.timestamp())
                ),
                "published_fa": fields["fa_datetime"] if fields else "—",
                **classify_news_item(title),
            }
        )
    return items


def enrich_news_item(item: object) -> dict[str, Any] | None:
    """Normalise one stored news item and (re)compute its classifications."""

    if not isinstance(item, Mapping):
        return None
    title = clean_news_title(item.get("title"))
    if not title:
        return None
    classification = classify_news_item(title)
    return {
        "title": title,
        "link": str(item.get("link") or ""),
        "source": str(item.get("source") or "رسانه"),
        "published_utc": str(item.get("published_utc") or ""),
        "published_epoch": int(_number(item.get("published_epoch"), default=0.0)),
        "published_fa": str(item.get("published_fa") or "—"),
        "topic_fa": classification["topic_fa"],
        "category_code": classification["category_code"],
        "category_label_fa": classification["category_label_fa"],
        "impact_code": classification["impact_code"],
        "impact_fa": classification["impact_fa"],
        "analysis_fa": classification["analysis_fa"],
    }


def build_news_categories() -> list[dict[str, str]]:
    """Stable category tabs for the unified macro/equity news board."""

    return [
        {"code": code, "label_fa": NEWS_CATEGORY_LABELS_FA[code]}
        for code in NEWS_CATEGORY_ORDER
    ]


def build_news_digest(
    items: Sequence[Mapping[str, Any]] = (),
    *,
    limit: int = DEFAULT_NEWS_DIGEST_LIMIT,
) -> list[dict[str, Any]]:
    """Category-complete headlines, de-duplicated and recency ordered.

    Every macro/equity category present in the feed is seeded before the
    remaining slots are filled by recency, so a burst of Iranian auction
    headlines can never crowd out Wall Street or China coverage.
    """

    enriched: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in items or ():
        item = enrich_news_item(raw)
        if item is None:
            continue
        key = normalize_event_title(item["title"])
        if key in seen:
            continue
        seen.add(key)
        enriched.append(item)
    enriched.sort(key=lambda item: item["published_epoch"], reverse=True)
    max_items = max(int(limit), 1)
    picked: list[dict[str, Any]] = []
    passes = 2 if max_items >= 12 else 1
    for _pass in range(passes):
        for category in NEWS_CATEGORY_ORDER:
            if len(picked) >= max_items:
                break
            candidate = next(
                (
                    item
                    for item in enriched
                    if item["category_code"] == category and item not in picked
                ),
                None,
            )
            if candidate is not None:
                picked.append(candidate)
    for item in enriched:
        if len(picked) >= max_items:
            break
        if item not in picked:
            picked.append(item)
    picked.sort(key=lambda item: item["published_epoch"], reverse=True)
    return picked[:max_items]



# ---------------------------------------------------------------------------
# Calendar document, sidecar assembly, atomic publication
# ---------------------------------------------------------------------------

CALENDAR_MEDIUM_COUNTRIES = frozenset({"US", "EU", "DE", "CN", "JP", "GB", "SG", "IR"})


def _in_calendar_window(event: Mapping[str, Any], *, now: datetime) -> bool:
    epoch = int(_number(event.get("event_epoch"), default=0.0))
    start = now - timedelta(hours=24.0)
    end = now + timedelta(days=CALENDAR_FUTURE_DAYS + 1)
    return start.timestamp() <= epoch <= end.timestamp()


def _calendar_relevant(event: Mapping[str, Any], *, now: datetime) -> bool:
    if not _in_calendar_window(event, now=now):
        return False
    importance = str(event.get("importance") or "LOW")
    if importance == "HIGH":
        return True
    if importance == "MEDIUM" and str(event.get("country")) in CALENDAR_MEDIUM_COUNTRIES:
        return True
    return False


def build_calendar_document(
    events: Iterable[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    max_rows: int = CALENDAR_DISPLAY_MAX_ROWS,
) -> dict[str, Any]:
    """Bounded, region-complete calendar table for the dashboard."""

    observed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    deduped: dict[tuple[str, str, int], dict[str, Any]] = {}
    for event in events or ():
        if not isinstance(event, Mapping):
            continue
        key = (
            str(event.get("country") or ""),
            str(event.get("title_fa") or event.get("title") or ""),
            int(_number(event.get("event_epoch"), default=0.0)) // 3600,
        )
        if key not in deduped:
            deduped[key] = dict(event)
    relevant = [
        event
        for event in deduped.values()
        if _calendar_relevant(event, now=observed_at)
    ]
    sg_label = REGION_META["SG"]["label_fa"]
    if sg_label not in {str(event.get("region_label_fa")) for event in relevant}:
        fallback = next(
            (
                event
                for event in deduped.values()
                if str(event.get("country")) == "SG"
                and _in_calendar_window(event, now=observed_at)
            ),
            None,
        )
        if fallback is not None:
            relevant.append(fallback)
    relevant.sort(key=lambda item: int(_number(item.get("event_epoch"))))
    limit = max(int(max_rows), 1)
    selected: list[dict[str, Any]] = []
    picked_ids: set[str] = set()
    first_by_region: dict[str, dict[str, Any]] = {}
    for event in relevant:
        first_by_region.setdefault(str(event.get("region_label_fa")), event)
    for event in first_by_region.values():
        event_id = str(event.get("event_id"))
        if event_id in picked_ids:
            continue
        selected.append(event)
        picked_ids.add(event_id)
    for event in relevant:
        if len(selected) >= limit:
            break
        event_id = str(event.get("event_id"))
        if event_id in picked_ids:
            continue
        selected.append(event)
        picked_ids.add(event_id)
    selected.sort(key=lambda item: int(_number(item.get("event_epoch"))))
    present_labels = {str(event.get("region_label_fa")) for event in relevant}
    present = [
        region
        for region in REGION_ORDER
        if REGION_META[region]["label_fa"] in present_labels
    ]
    return {
        "rows": selected[:limit],
        "events": relevant,
        "row_count": len(selected[:limit]),
        "regions_present": present,
        "region_labels_fa": [REGION_META[region]["label_fa"] for region in present],
        "max_rows": limit,
        "window_label_fa": "۲۴ ساعت گذشته تا ۱۰ روز آینده",
    }


def _market_context(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    context = dict(raw or {})
    xau = _number(context.get("xau_eff_usd"), default=DEFAULT_XAU_USD)
    if xau <= 0.0:
        xau = DEFAULT_XAU_USD
    channel = _number(context.get("channel_price_toman"), default=math.nan)
    price_toman = int(round(channel)) if math.isfinite(channel) and channel > 0 else None
    melted = price_toman if price_toman else DEFAULT_MELTED_TOMAN
    spread = _number(context.get("usdt_herat_spread_bps"), default=math.nan)
    bubble = _number(context.get("coin_imam_bubble_bps"), default=math.nan)
    fx = _number(context.get("fx_eff_toman"), default=math.nan)
    return {
        "xau_eff_usd": round(xau, 2),
        "channel_price_toman": price_toman,
        "melted_toman": int(melted),
        "fx_eff_toman": round(fx, 2) if math.isfinite(fx) else None,
        "usdt_herat_spread_bps": round(spread, 2) if math.isfinite(spread) else None,
        "coin_imam_bubble_bps": round(bubble, 2) if math.isfinite(bubble) else None,
        "price_reference_label_fa": (
            "آخرین نرخ کانال خصوصی" if price_toman else "مقدار پیش‌فرض مرجع"
        ),
    }



def build_macro_event_intelligence(
    *,
    events: Iterable[Mapping[str, Any]] = (),
    news_items: Sequence[Mapping[str, Any]] = (),
    global_markets: Iterable[Mapping[str, Any]] = (),
    now: datetime | None = None,
    gold_context: Mapping[str, Any] | None = None,
    custom_iran_events: Sequence[Mapping[str, Any]] = (),
    fetch_warning: str | None = None,
    sources: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the complete publishable macro-intelligence document."""

    observed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    normalized = normalize_calendar_events(events, now=observed_at)
    context = _market_context(gold_context)
    domestic = build_iran_domestic_events(
        observed_at,
        news_items=news_items,
        custom_events=custom_iran_events,
    )
    calendar = build_calendar_document(
        list(normalized) + domestic, now=observed_at
    )
    spotlight = analyze_spotlight_events(
        normalized,
        now=observed_at,
        xau_usd=context["xau_eff_usd"],
        melted_toman=context["melted_toman"],
        domestic_events=domestic,
        news_items=news_items,
        market_context=context,
    )
    digest = build_news_digest(news_items, limit=DEFAULT_NEWS_DIGEST_LIMIT)
    stored_news = [
        item
        for item in (enrich_news_item(raw) for raw in list(news_items)[:40])
        if item is not None
    ]
    fields = tehran_datetime_fields(observed_at)
    status = "OK" if (normalized or digest) else "DEGRADED"
    return {
        "schema_version": MACRO_INTELLIGENCE_SCHEMA,
        "status": status,
        "status_label_fa": "زنده" if status == "OK" else "محدود (بدون داده تازه)",
        "generated_at_utc": _iso_utc(observed_at),
        "generated_fa": fields["fa_datetime"],
        "as_of_tehran_fa": fields["fa_datetime"],
        "study": {
            "window_fa": HISTORICAL_STUDY_LABEL_FA,
            "candles_analyzed": HISTORICAL_CANDLE_COUNT,
            "regions": [
                {"code": code, "label_fa": REGION_META[code]["label_fa"]}
                for code in REGION_ORDER
            ],
        },
        "market_context": context,
        "spotlight_events": spotlight,
        "calendar": calendar,
        "iran_domestic": {
            "events": domestic,
            "count": len(domestic),
            "recurring_schedule_fa": "یکشنبه و سه‌شنبه ۱۲:۰۰ تا ۱۶:۰۰ به وقت تهران",
        },
        "news": {
            "digest": digest,
            "items": stored_news,
            "categories": build_news_categories(),
            "topics_fa": list(NEWS_TOPICS_FA),
        },
        "global_markets": build_global_markets_intelligence(
            global_markets,
            xau_usd=context["xau_eff_usd"],
            melted_toman=context["melted_toman"],
        ),
        "fetch_warning": fetch_warning,
        "sources": dict(sources or {}),
    }


def write_macro_sidecar_atomic(
    path: str | Path, document: Mapping[str, Any], *, mode: int = 0o644
) -> Path:
    """Atomically publish the macro sidecar with world-readable permissions."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(
        json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.chmod(temporary, mode)
    temporary.replace(target)
    return target

