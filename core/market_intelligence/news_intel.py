"""Continuous News Intelligence & Market Impact Tracker (Phase 4).

Pure Python stdlib module (runs identically in system `/usr/bin/python3` and venvs
without triggering heavy ML/numpy package imports) providing:
1. Live source registry: public Telegram channels (`t.me/s/<channel>`), verified
   Iran & global RSS/Atom feeds, and the local macro calendar sidecar.
2. CPU pre-filtering (noise removal + keyword relevance scoring) & Jaccard cluster
   deduplication before any AI spend.
3. Batched Gemini 4 Hydrogen structured JSON analyzer with strict daily call budget
   and fail-open error handling.
4. Persistent Point-in-Time SQLite database (`news_intel.sqlite3`) recording all
   raw news, deduplicated clusters, AI analyses, API usage, and causal settled
   market outcomes (`INCREASE` / `DECREASE` / `NO_EFFECT` at +30m/+60m/+4h/+24h).
5. Snapshot builders for the two zero-price-weight shadow/advisory pods:
   `global_macro_news_pod` and `iran_news_pod`.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import html
import inspect
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from core.market_intelligence.llm_router import (
    DEFAULT_GEMINI_DAILY_BUDGET_USD,
    DEFAULT_OPENROUTER_MODEL_ID,
    GEMINI_HELIUM_ALIAS_MODEL_ID,
    GEMINI_HELIUM_MODEL_ID,
    GEMINI_HYDROGEN_MODEL_ID,
    GEMINI_NEON_MODEL_ID,
    OPENROUTER_CLAUDE_HAIKU_MODEL_ID,
    OPENROUTER_DEEPSEEK_LEGACY_MODEL_ID,
    OPENROUTER_DEEPSEEK_MODEL_ID,
    OPENROUTER_GPT_LUNA_MODEL_ID,
    call_openrouter_json,
    estimate_call_cost_usd,
    get_gemini_daily_spend_usd,
    load_gemini_api_key as load_gemini_api_key_shared,
    load_openrouter_api_key,
)
from core.market_intelligence.macro_calendar_engine import (
    load_approaching_macro_radar,
)
from core.market_intelligence.v33_brain.contracts import (
    DEFAULT_MACRO_CALENDAR_DB,
    DEFAULT_NEWS_DB,
    DEFAULT_NEWS_ENV_PATH,
    DEFAULT_NEWS_LATEST_JSON,
    DEFAULT_POD_OUTPUT_DIR,
    DEFAULT_REGIME_OVERRIDES_PATH,
)

POD_HORIZONS: tuple[str, ...] = ("30m", "60m", "240m")
DEFAULT_OHLCV_DB = Path(
    "/srv/trading-bot/production-data/market-pipeline/snapshots/herat-abshodeh-ohlcv.sqlite3"
)
DEFAULT_MACRO_SIDECAR = Path(
    "/srv/trading-bot/production-data/market-pipeline/snapshots/latest-macro-event-intelligence.json"
)

EVENT_THEMES: tuple[str, ...] = (
    "FED_RATE_POLICY",
    "US_MACRO_DATA",
    "GLOBAL_CB_POLICY",
    "GLOBAL_EQUITY_RISK",
    "GLOBAL_METALS_EXCHANGE",
    "GLOBAL_ENERGY_SHOCK",
    "GOLD_FLOW_POSITIONING",
    "TEHRAN_GOLD_BAZAAR",
    "IRAN_CBI_FX_POLICY",
    "HOUTHI_REGIONAL_STRIKES",
    "HORMUZ_MARITIME_INCIDENTS",
    "US_IRAN_VERBAL_THREATS",
    "DIRECT_MILITARY_ESCALATION",
    "SANCTIONS_OIL_EXPORT",
    "DIPLOMACY_CEASEFIRE_TALKS",
    "IRAN_DOMESTIC_ENERGY_HOLIDAY",
    "GLOBAL_TRADE_TARIFFS_RISK",
    "OTHER_THEME",
)

EVENT_THEME_LABELS_FA: dict[str, str] = {
    "FED_RATE_POLICY": "سیاست پولی و نرخ بهره (فد / ECB)",
    "US_MACRO_DATA": "آمارهای کلان و تورم آمریکا",
    "GLOBAL_CB_POLICY": "بانک‌های مرکزی بزرگ (BoJ / BoE / SNB / BoC / PBOC)",
    "GLOBAL_EQUITY_RISK": "بورس سهام و بازار سرمایه جهانی",
    "GLOBAL_METALS_EXCHANGE": "بورس فلزات جهانی (COMEX / LBMA / LME / SGE)",
    "GLOBAL_ENERGY_SHOCK": "بورس انرژی، نفت و گاز (Brent / WTI / OPEC+ / EIA)",
    "GOLD_FLOW_POSITIONING": "جریان نقدینگی و ETF طلا",
    "TEHRAN_GOLD_BAZAAR": "بازار فیزیکی طلای تهران و اتحادیه",
    "IRAN_CBI_FX_POLICY": "سیاست ارزی و سکه بانک مرکزی",
    "HOUTHI_REGIONAL_STRIKES": "حملات منطقه‌ای حوثی‌ها / یمن",
    "HORMUZ_MARITIME_INCIDENTS": "حوادث دریایی و کشتیرانی تنگه هرمز",
    "US_IRAN_VERBAL_THREATS": "تنش لفظی و موضع‌گیری سیاسی آمریکا/ایران",
    "DIRECT_MILITARY_ESCALATION": "تشدید مستقیم نظامی و درگیری جدید",
    "SANCTIONS_OIL_EXPORT": "تحریم‌های جدید و صادرات نفت",
    "DIPLOMACY_CEASEFIRE_TALKS": "مذاکرات دیپلماتیک، هسته‌ای و آتش‌بس",
    "IRAN_DOMESTIC_ENERGY_HOLIDAY": "تعطیلی اداری/سراسری مصرف انرژی",
    "GLOBAL_TRADE_TARIFFS_RISK": "تعرفه‌ها و شوک تجارت جهانی",
    "OTHER_THEME": "سایر موضوعات خبری",
}

# (prior_no_effect_rate, prior_sensitivity, default_habituated)
DEFAULT_HABITUATED_THEMES: dict[str, tuple[float, float, bool]] = {
    "HOUTHI_REGIONAL_STRIKES": (0.72, 0.30, True),
    "HORMUZ_MARITIME_INCIDENTS": (0.70, 0.30, True),
    "US_IRAN_VERBAL_THREATS": (0.78, 0.25, True),
    "TEHRAN_GOLD_BAZAAR": (0.20, 1.10, False),
    "FED_RATE_POLICY": (0.20, 1.10, False),
    "US_MACRO_DATA": (0.25, 1.05, False),
    "GLOBAL_CB_POLICY": (0.25, 1.05, False),
    "GLOBAL_EQUITY_RISK": (0.35, 0.95, False),
    "GLOBAL_METALS_EXCHANGE": (0.25, 1.05, False),
    "GLOBAL_ENERGY_SHOCK": (0.30, 1.00, False),
    "DIRECT_MILITARY_ESCALATION": (0.20, 1.15, False),
    "DIPLOMACY_CEASEFIRE_TALKS": (0.30, 1.00, False),
    "IRAN_CBI_FX_POLICY": (0.35, 0.95, False),
    "SANCTIONS_OIL_EXPORT": (0.40, 0.90, False),
    "IRAN_DOMESTIC_ENERGY_HOLIDAY": (0.55, 0.55, False),
    "GOLD_FLOW_POSITIONING": (0.45, 0.85, False),
    "GLOBAL_TRADE_TARIFFS_RISK": (0.45, 0.85, False),
    "OTHER_THEME": (0.45, 0.85, False),
}

THEME_PRIMARY_SYMBOL_THRESHOLDS_BPS: dict[str, dict[str, float]] = {
    "FED_RATE_POLICY": {"XAUUSD": 25.0},
    "US_MACRO_DATA": {"XAUUSD": 25.0},
    "GLOBAL_CB_POLICY": {"XAUUSD": 25.0},
    "GLOBAL_EQUITY_RISK": {"XAUUSD": 25.0},
    "GLOBAL_METALS_EXCHANGE": {"XAUUSD": 25.0},
    "GLOBAL_ENERGY_SHOCK": {"XAUUSD": 25.0},
    "GOLD_FLOW_POSITIONING": {"XAUUSD": 25.0},
    "GLOBAL_TRADE_TARIFFS_RISK": {"XAUUSD": 25.0},
    "TEHRAN_GOLD_BAZAAR": {"ABSHODEH_PAPER_TOMORROW": 30.0, "USDT_IRT": 30.0},
    "IRAN_CBI_FX_POLICY": {"ABSHODEH_PAPER_TOMORROW": 30.0, "USDT_IRT": 30.0},
    "IRAN_DOMESTIC_ENERGY_HOLIDAY": {"ABSHODEH_PAPER_TOMORROW": 30.0, "USDT_IRT": 30.0},
    "US_IRAN_VERBAL_THREATS": {"ABSHODEH_PAPER_TOMORROW": 30.0, "USDT_IRT": 30.0},
    "HORMUZ_MARITIME_INCIDENTS": {"ABSHODEH_PAPER_TOMORROW": 30.0, "USDT_IRT": 30.0},
    "HOUTHI_REGIONAL_STRIKES": {"ABSHODEH_PAPER_TOMORROW": 30.0, "USDT_IRT": 30.0},
    "SANCTIONS_OIL_EXPORT": {"ABSHODEH_PAPER_TOMORROW": 30.0, "USDT_IRT": 30.0},
    "DIRECT_MILITARY_ESCALATION": {
        "ABSHODEH_PAPER_TOMORROW": 30.0,
        "USDT_IRT": 30.0,
        "XAUUSD": 35.0,
    },
    "DIPLOMACY_CEASEFIRE_TALKS": {
        "ABSHODEH_PAPER_TOMORROW": 30.0,
        "USDT_IRT": 30.0,
        "XAUUSD": 35.0,
    },
    "OTHER_THEME": {"XAUUSD": 25.0, "ABSHODEH_PAPER_TOMORROW": 30.0},
}

GEMINI_MODEL_ID = GEMINI_HELIUM_MODEL_ID
GEMINI_ENDPOINT = (
    f"https://generativelanguage.googleapis.com/v1beta/{GEMINI_MODEL_ID}:generateContent"
)
# `OPENROUTER_DEEPSEEK_MODEL_ID` is re-exported from `llm_router` for backward
# compatibility; Tier-1 now defaults to the cheaper `openai/gpt-6-luna`.
OPENROUTER_TIER1_MODEL_ID = DEFAULT_OPENROUTER_MODEL_ID
DEFAULT_DAILY_CALL_CAP = 70
DEFAULT_HOURLY_CALL_CAP = 32
DEFAULT_DEEPSEEK_DAILY_CAP = 300
DEFAULT_DEEPSEEK_HOURLY_CAP = 35
DEFAULT_BATCH_SIZE = 10
DEFAULT_BATCH_MIN_NONURGENT = 5
DEFAULT_BATCH_MAX_WAIT_SEC = 18 * 60
DEFAULT_PENDING_MAX_AGE_SEC = 6 * 3600
BAZAAR_POLICY_PENDING_MAX_AGE_SEC = 12 * 3600
DEFAULT_MAX_CALLS_PER_CYCLE = 2
DEFAULT_HTTP_TIMEOUT_SEC = 14
DEFAULT_GEMINI_TIMEOUT_SEC = 40
DEFAULT_SCRAPE_MAX_AGE_SEC = 48 * 3600
DEFAULT_DEDUP_WINDOW_SEC = 24 * 3600
DEFAULT_FRESH_RUN_SEC = 3600
DEFAULT_ROLLUP_BAR_SEC = 300

IMPACT_HORIZONS: tuple[tuple[int, str], ...] = (
    (1800, "30m"),
    (3600, "60m"),
    (14400, "4h"),
    (86400, "24h"),
)

IMPACT_SYMBOLS: tuple[str, ...] = (
    "XAUUSD",
    "USDT_IRT",
    "ABSHODEH_PAPER_TOMORROW",
    "HERAT_PAPER_TOMORROW",
)

IMPACT_NO_EFFECT_BAND_BPS: dict[str, float] = {
    "XAUUSD": 12.0,
    "USDT_IRT": 25.0,
    "ABSHODEH_PAPER_TOMORROW": 25.0,
    "HERAT_PAPER_TOMORROW": 25.0,
}

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


@dataclass(frozen=True)
class NewsSourceSpec:
    """Configuration for a monitored news/desk source."""

    source_id: str
    domain: str  # "IRAN" or "GLOBAL"
    source_type: str  # "telegram_desk" | "telegram_news" | "rss" | "calendar"
    tier: int  # 1 (high authority / desk) or 2
    reliability: float
    url: str
    title_fa: str
    language: str  # "fa" or "en"
    min_relevance: float = 0.25


NEWS_SOURCES: tuple[NewsSourceSpec, ...] = (
    # User-specified public Telegram channels
    NewsSourceSpec(
        source_id="tg_tahliil_farzad",
        domain="IRAN",
        source_type="telegram_desk",
        tier=1,
        reliability=0.84,
        url="https://t.me/s/tahliil_farzad",
        title_fa="کانال تحلیل فرزاد (بازار تهران و هرات)",
        language="fa",
        min_relevance=0.15,
    ),
    NewsSourceSpec(
        source_id="tg_entekhab_ir",
        domain="IRAN",
        source_type="telegram_news",
        tier=2,
        reliability=0.82,
        url="https://t.me/s/entekhab_ir",
        title_fa="کانال تلگرامی انتخاب",
        language="fa",
        min_relevance=0.28,
    ),
    NewsSourceSpec(
        source_id="tg_khabar_fouri",
        domain="IRAN",
        source_type="telegram_news",
        tier=2,
        reliability=0.80,
        url="https://t.me/s/Khabar_Fouri",
        title_fa="کانال تلگرامی خبرفوری",
        language="fa",
        min_relevance=0.28,
    ),
    # Official CBI RSS feed (retained solely for coin/gold-bar auction & FX policy notices)
    NewsSourceSpec(
        source_id="rss_cbi",
        domain="IRAN",
        source_type="rss",
        tier=1,
        reliability=0.95,
        url="https://www.cbi.ir/NewsRss.aspx?ln=fa",
        title_fa="بانک مرکزی ایران",
        language="fa",
        min_relevance=0.15,
    ),
    # Verified Global Macro / Gold / Geopolitics RSS feeds
    NewsSourceSpec(
        source_id="rss_fed",
        domain="GLOBAL",
        source_type="rss",
        tier=1,
        reliability=0.99,
        url="https://www.federalreserve.gov/feeds/press_all.xml",
        title_fa="فدرال رزرو آمریکا",
        language="en",
        min_relevance=0.10,
    ),
    NewsSourceSpec(
        source_id="rss_ecb",
        domain="GLOBAL",
        source_type="rss",
        tier=1,
        reliability=0.97,
        url="https://www.ecb.europa.eu/rss/press.html",
        title_fa="بانک مرکزی اروپا",
        language="en",
        min_relevance=0.15,
    ),
    NewsSourceSpec(
        source_id="rss_boj",
        domain="GLOBAL",
        source_type="rss",
        tier=1,
        reliability=0.97,
        url="https://www.boj.or.jp/en/rss/whatsnew.xml",
        title_fa="بانک مرکزی ژاپن (BoJ)",
        language="en",
        min_relevance=0.15,
    ),
    NewsSourceSpec(
        source_id="rss_boe",
        domain="GLOBAL",
        source_type="rss",
        tier=1,
        reliability=0.96,
        url="https://www.bankofengland.co.uk/rss/news",
        title_fa="بانک مرکزی انگلیس (BoE)",
        language="en",
        min_relevance=0.15,
    ),
    NewsSourceSpec(
        source_id="rss_snb",
        domain="GLOBAL",
        source_type="rss",
        tier=1,
        reliability=0.96,
        url="https://www.snb.ch/public/en/rss/pressrel",
        title_fa="بانک مرکزی سوئیس (SNB)",
        language="en",
        min_relevance=0.15,
    ),
    NewsSourceSpec(
        source_id="rss_boc",
        domain="GLOBAL",
        source_type="rss",
        tier=1,
        reliability=0.95,
        url="https://www.bankofcanada.ca/feed/",
        title_fa="بانک مرکزی کانادا (BoC)",
        language="en",
        min_relevance=0.15,
    ),
    NewsSourceSpec(
        source_id="rss_eia_press",
        domain="GLOBAL",
        source_type="rss",
        tier=1,
        reliability=0.96,
        url="https://www.eia.gov/rss/press_rss.xml",
        title_fa="اداره اطلاعات انرژی آمریکا (EIA)",
        language="en",
        min_relevance=0.15,
    ),
    NewsSourceSpec(
        source_id="rss_eia_energy",
        domain="GLOBAL",
        source_type="rss",
        tier=1,
        reliability=0.93,
        url="https://www.eia.gov/rss/todayinenergy.xml",
        title_fa="گزارش بازار انرژی EIA",
        language="en",
        min_relevance=0.18,
    ),
    NewsSourceSpec(
        source_id="rss_wsj_markets",
        domain="GLOBAL",
        source_type="rss",
        tier=1,
        reliability=0.93,
        url="https://feeds.content.dowjones.io/public/rss/RSSMarketsMain",
        title_fa="وال‌استریت ژورنال (بازارهای جهانی)",
        language="en",
        min_relevance=0.22,
    ),
    NewsSourceSpec(
        source_id="rss_ft_markets",
        domain="GLOBAL",
        source_type="rss",
        tier=1,
        reliability=0.93,
        url="https://www.ft.com/markets?format=rss",
        title_fa="فایننشال تایمز (بازارهای جهانی)",
        language="en",
        min_relevance=0.22,
    ),
    NewsSourceSpec(
        source_id="rss_mw_marketpulse",
        domain="GLOBAL",
        source_type="rss",
        tier=1,
        reliability=0.90,
        url="https://feeds.content.dowjones.io/public/rss/mw_marketpulse",
        title_fa="مارکت‌واچ / داوجونز (فوری بازار)",
        language="en",
        min_relevance=0.22,
    ),
    NewsSourceSpec(
        source_id="rss_investing_commodities",
        domain="GLOBAL",
        source_type="rss",
        tier=1,
        reliability=0.87,
        url="https://www.investing.com/rss/news_11.rss",
        title_fa="Investing.com (بورس فلزات و انرژی)",
        language="en",
        min_relevance=0.22,
    ),
    NewsSourceSpec(
        source_id="rss_investing_economy",
        domain="GLOBAL",
        source_type="rss",
        tier=2,
        reliability=0.85,
        url="https://www.investing.com/rss/news_14.rss",
        title_fa="Investing.com (اقتصاد کلان و شاخص‌ها)",
        language="en",
        min_relevance=0.24,
    ),
    NewsSourceSpec(
        source_id="rss_bbc_business",
        domain="GLOBAL",
        source_type="rss",
        tier=1,
        reliability=0.90,
        url="https://feeds.bbci.co.uk/news/business/rss.xml",
        title_fa="BBC اقتصاد و بازارهای جهانی",
        language="en",
        min_relevance=0.26,
    ),
    NewsSourceSpec(
        source_id="rss_forexlive",
        domain="GLOBAL",
        source_type="rss",
        tier=1,
        reliability=0.88,
        url="https://www.forexlive.com/feed/news",
        title_fa="ForexLive",
        language="en",
        min_relevance=0.22,
    ),
    NewsSourceSpec(
        source_id="rss_bbc_me",
        domain="GLOBAL",
        source_type="rss",
        tier=1,
        reliability=0.90,
        url="https://feeds.bbci.co.uk/news/world/middle_east/rss.xml",
        title_fa="BBC خاورمیانه",
        language="en",
        min_relevance=0.25,
    ),
    NewsSourceSpec(
        source_id="rss_aljazeera",
        domain="GLOBAL",
        source_type="rss",
        tier=2,
        reliability=0.85,
        url="https://www.aljazeera.com/xml/rss/all.xml",
        title_fa="الجزیره",
        language="en",
        min_relevance=0.28,
    ),
    NewsSourceSpec(
        source_id="rss_gnews_gold",
        domain="GLOBAL",
        source_type="rss",
        tier=2,
        reliability=0.83,
        url="https://news.google.com/rss/search?q=gold+XAUUSD+OR+Fed+OR+CPI+OR+NFP+when:1d&hl=en-US&gl=US&ceid=US:en",
        title_fa="Google News طلا و فدرال رزرو",
        language="en",
        min_relevance=0.22,
    ),
    NewsSourceSpec(
        source_id="rss_gnews_global_macro",
        domain="GLOBAL",
        source_type="rss",
        tier=2,
        reliability=0.83,
        url="https://news.google.com/rss/search?q=(BOJ+OR+%22Bank+of+Japan%22+OR+Ueda+OR+ECB+OR+%22Bank+of+England%22+OR+PBOC+OR+SNB)+(%22interest+rate%22+OR+inflation+OR+yen+OR+gold+OR+intervention)+when:1d&hl=en-US&gl=US&ceid=US:en",
        title_fa="Google News بانک‌های مرکزی و کلان جهانی",
        language="en",
        min_relevance=0.22,
    ),
    NewsSourceSpec(
        source_id="rss_gnews_equities",
        domain="GLOBAL",
        source_type="rss",
        tier=2,
        reliability=0.84,
        url="https://news.google.com/rss/search?q=(%22S%26P+500%22+OR+Nasdaq+OR+%22Dow+Jones%22+OR+%22Nikkei+225%22+OR+%22FTSE+100%22+OR+DAX+OR+%22Hang+Seng%22+OR+%22CSI+300%22)+(stocks+OR+selloff+OR+rally+OR+crash+OR+yields+OR+VIX)+when:1d&hl=en-US&gl=US&ceid=US:en",
        title_fa="Google News بورس سهام جهانی",
        language="en",
        min_relevance=0.22,
    ),
    NewsSourceSpec(
        source_id="rss_gnews_metals",
        domain="GLOBAL",
        source_type="rss",
        tier=2,
        reliability=0.84,
        url="https://news.google.com/rss/search?q=(COMEX+OR+LBMA+OR+LME+OR+%22Shanghai+Gold+Exchange%22+OR+SHFE+OR+bullion+OR+silver+OR+copper)+(gold+OR+metals+OR+futures+OR+ETF+OR+reserves+OR+margin)+when:1d&hl=en-US&gl=US&ceid=US:en",
        title_fa="Google News بورس فلزات جهانی",
        language="en",
        min_relevance=0.22,
    ),
    NewsSourceSpec(
        source_id="rss_gnews_energy",
        domain="GLOBAL",
        source_type="rss",
        tier=2,
        reliability=0.84,
        url="https://news.google.com/rss/search?q=(%22Brent+crude%22+OR+%22WTI+crude%22+OR+%22OPEC%2B%22+OR+%22natural+gas%22+OR+EIA+OR+NYMEX)+(oil+OR+energy+OR+prices+OR+supply+OR+inventories+OR+Hormuz)+when:1d&hl=en-US&gl=US&ceid=US:en",
        title_fa="Google News بورس انرژی و نفت",
        language="en",
        min_relevance=0.22,
    ),
    NewsSourceSpec(
        source_id="rss_gnews_iran",
        domain="IRAN",
        source_type="rss",
        tier=2,
        reliability=0.82,
        url="https://news.google.com/rss/search?q=Iran+sanctions+OR+talks+OR+Israel+OR+Middle+East+when:1d&hl=en-US&gl=US&ceid=US:en",
        title_fa="Google News ایران و تحریم",
        language="en",
        min_relevance=0.22,
    ),
)

SOURCE_BY_ID: dict[str, NewsSourceSpec] = {s.source_id: s for s in NEWS_SOURCES}

OFFICIAL_FAST_TRACK_SOURCES: frozenset[str] = frozenset(
    {
        "macro_calendar_sidecar",
        "rss_cbi",
        "rss_fed",
        "rss_ecb",
        "rss_boj",
        "rss_boe",
        "rss_snb",
        "rss_boc",
        "rss_eia_press",
        "rss_eia_energy",
        "rss_wsj_markets",
        "rss_ft_markets",
        "rss_mw_marketpulse",
        "rss_investing_commodities",
        "rss_forexlive",
        "rss_bbc_business",
    }
)

TIER1_GNEWS_PUBLISHERS: tuple[str, ...] = (
    "reuters",
    "bloomberg",
    "wsj",
    "wall street journal",
    "financial times",
    "associated press",
    "ap news",
    "cnbc",
    "marketwatch",
    "dow jones",
    "comex",
    "cme",
    "lbma",
    "lme",
    "eia",
    "iea",
    "opec",
    "federal reserve",
    "world gold council",
    "shanghai gold",
    "s&p global",
    "platts",
)

CALENDAR_SOURCE = NewsSourceSpec(
    source_id="macro_calendar_sidecar",
    domain="GLOBAL",
    source_type="calendar",
    tier=1,
    reliability=0.96,
    url="local://latest-macro-event-intelligence.json",
    title_fa="تقویم اقتصادی و رویدادهای ایران",
    language="fa",
    min_relevance=0.0,
)

# Keyword relevance dictionaries (pure CPU gate before any Gemini calls)
_NOISE_PATTERNS_FA = (
    "سفارش تبلیغ",
    "تبلیغات پذیرفته",
    "تخفیف ویژه",
    "پیشنهاد شگفت",
    "فال روزانه",
    "استخدام",
    "فوتبال",
    "لیگ برتر",
    "استقلال",
    "پرسپولیس",
    "سریال",
    "سینما",
    "کنسرت",
    "تیم ملی",
    "هواشناسی",
    "بارش باران",
    "آلودگی هوا",
)
_NOISE_PATTERNS_EN = (
    "premier league",
    "champions league",
    "nba",
    "nfl",
    "box office",
    "celebrity",
    "weather forecast",
    "horoscope",
    "sponsored",
    "steals",
    "salvation army",
    "robbery",
    "lottery",
)
_NOISE_PATTERNS_EN_RE: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (pat, re.compile(r"\b" + re.escape(pat) + r"\b"))
    for pat in _NOISE_PATTERNS_EN
)

_YELLOW_CLICKBAIT_PATTERNS_FA: tuple[str, ...] = (
    "ببینید |",
    "فوری / ببینید",
    "ویدیو ببینید",
    "فیلم ببینید",
    "تصاویر جنجالی",
    "جنجال جدید",
    "حاشیه جدید",
    "شایعه عجیب",
    "خبر شوکه کننده",
    "کد تخفیف",
    "خرید اقساطی",
    "قرعه کشی",
    "فال حافظ",
    "وام فوری",
    "درآمد دلاری روزانه",
    "سیگنال رایگان",
    "عضویت در کانال وی آی پی",
)

_YELLOW_CLICKBAIT_PATTERNS_EN: tuple[str, ...] = (
    "opinion:",
    "op-ed:",
    "editorial:",
    "podcast:",
    "watch live:",
    "newsletter:",
    "sponsored content",
    "best stocks to buy",
    "top 5 stocks",
    "3 stocks to buy",
    "motley fool",
    "jim cramer",
)

_GNEWS_TRUSTED_PUBLISHERS: tuple[str, ...] = (
    "reuters",
    "bloomberg",
    "wsj",
    "wall street journal",
    "financial times",
    "cnbc",
    "associated press",
    "ap news",
    "bbc",
    "al jazeera",
    "aljazeera",
    "al arabiya",
    "fxstreet",
    "forexlive",
    "investinglive",
    "kitco",
    "marketwatch",
    "yahoo finance",
    "tradingview",
    "investing.com",
    "trading economics",
    "nikkei",
    "nikkei asia",
    "japan times",
    "kyodo",
    "nhk",
    "barron",
    "morningstar",
    "economist",
    "axios",
    "politico",
    "guardian",
    "new york times",
    "washington post",
    "france 24",
    "dw",
    "middle east eye",
    "times of israel",
    "haaretz",
    "anadolu",
    "the national",
    "south china morning post",
    "forbes",
    "mining.com",
    "bullionvault",
    "world gold council",
    "comex",
    "cme",
    "dow jones",
    "barron's",
    "s&p global",
    "platts",
    "argus",
    "eia",
    "iea",
    "opec",
    "lme",
    "lbma",
    "shanghai gold",
)

_PRICE_RECAP_PATTERNS_FA: tuple[str, ...] = (
    "قیمت طلا امروز",
    "قیمت طلای 18 عیار امروز",
    "قیمت طلا 18 عیار امروز",
    "قیمت طلا و سکه امروز",
    "قیمت سکه امروز",
    "قیمت دلار امروز",
    "قیمت انواع سکه",
    "جدول قیمت",
    "نرخ روز طلا",
    "آخرین قیمت طلا",
    "نرخ لحظه ای",
    "صبحانه خبری",
    "صبحانه_خبری",
    "پیشخوان مطبوعات",
    "بسته خبری",
)

_PRICE_RECAP_PATTERNS_EN: tuple[str, ...] = (
    "gold price today",
    "daily gold trading report",
    "why is gold up today",
    "why is gold down today",
    "metals minute",
    "peter schiff",
    "michael pento",
    "gold forecast",
    "santa rally",
    "gold could fall",
    "gold could rise",
    "can gold sustain",
    "gold wavers near",
    "gold roughly flat",
    "gold ticks up with",
    "gold holds near",
    "| watch",
    "trading alert:",
    "session wrap",
    "asia-pacific market news",
    "european session wrap",
    "north america session wrap",
    "morning wrap",
)

_HIGH_PRIORITY_IRAN_FA: dict[str, float] = {
    "تعطیلی بازار": 0.65,
    "تعطیل شد": 0.50,
    "تعطیلی سراسری": 0.35,
    "دستور تعطیلی": 0.32,
    "بازار طلا": 0.45,
    "اتحادیه طلا": 0.55,
    "آبشده": 0.48,
    "هرات": 0.48,
    "سبزه میدان": 0.55,
    "توقف معاملات": 0.60,
    "بانک مرکزی": 0.45,
    "فرزین": 0.42,
    "همتی": 0.42,
    "حراج سکه": 0.48,
    "حراج شمش": 0.52,
    "پیش فروش سکه": 0.50,
    "فروش سکه": 0.48,
    "عرضه شمش": 0.50,
    "عرضه سکه": 0.48,
    "فروش آبشده": 0.52,
    "حراج طلا": 0.50,
    "مرکز مبادله": 0.45,
    "نرخ ارز": 0.40,
    "تتر": 0.35,
    "دلار": 0.32,
    "سکه": 0.32,
    "طلا": 0.30,
    "مکانیسم ماشه": 0.55,
    "اسنپ بک": 0.55,
    "تحریم": 0.42,
    "مذاکره": 0.38,
    "مذاکرات": 0.40,
    "توافق": 0.35,
    "آتش بس": 0.45,
    "حمله": 0.40,
    "اسرائیل": 0.38,
    "آمریکا": 0.30,
    "fatf": 0.48,
    "برجام": 0.45,
    "تورم": 0.30,
    "نقدینگی": 0.32,
    "بورس": 0.22,
    "نفت": 0.28,
}

_HIGH_PRIORITY_GLOBAL_EN: dict[str, float] = {
    "fomc": 0.60,
    "federal reserve": 0.55,
    "powell": 0.52,
    "interest rate": 0.50,
    "rate cut": 0.55,
    "rate hike": 0.55,
    "cpi": 0.52,
    "pce": 0.52,
    "inflation": 0.40,
    "nonfarm": 0.55,
    "payrolls": 0.52,
    "nfp": 0.52,
    "xauusd": 0.55,
    "gold": 0.42,
    "bullion": 0.45,
    "safe haven": 0.42,
    "treasury": 0.38,
    "yield": 0.34,
    "dollar": 0.30,
    "dxy": 0.42,
    "ecb": 0.45,
    "lagarde": 0.42,
    "boj": 0.55,
    "bank of japan": 0.55,
    "ueda": 0.50,
    "yen": 0.34,
    "jpy": 0.34,
    "japan": 0.28,
    "jgb": 0.42,
    "carry trade": 0.45,
    "intervention": 0.42,
    "boe": 0.45,
    "bank of england": 0.45,
    "bailey": 0.40,
    "pboc": 0.48,
    "china": 0.25,
    "yuan": 0.30,
    "gold reserves": 0.48,
    "central bank": 0.42,
    "policy rate": 0.48,
    "rate decision": 0.50,
    "bond yield": 0.40,
    "gdp": 0.36,
    "pmi": 0.30,
    "jobless claims": 0.36,
    "retail sales": 0.34,
    "ppi": 0.36,
    "tariff": 0.40,
    "recession": 0.40,
    "snb": 0.44,
    "swiss national bank": 0.44,
    "bank of canada": 0.42,
    "rba": 0.40,
    "eurozone": 0.28,
    "tokyo cpi": 0.40,
    "tankan": 0.36,
    "china stimulus": 0.44,
    "s&p 500": 0.40,
    "nasdaq": 0.38,
    "dow jones": 0.36,
    "nikkei": 0.38,
    "nikkei 225": 0.40,
    "topix": 0.34,
    "ftse": 0.34,
    "dax": 0.34,
    "euro stoxx": 0.34,
    "hang seng": 0.34,
    "csi 300": 0.34,
    "shanghai composite": 0.34,
    "wall street": 0.32,
    "equities": 0.30,
    "selloff": 0.42,
    "sell-off": 0.42,
    "vix": 0.38,
    "circuit breaker": 0.48,
    "comex": 0.45,
    "lbma": 0.45,
    "lme": 0.45,
    "london metal exchange": 0.45,
    "shanghai gold exchange": 0.48,
    "sge": 0.36,
    "shfe": 0.40,
    "silver": 0.34,
    "copper": 0.36,
    "platinum": 0.30,
    "precious metals": 0.40,
    "base metals": 0.36,
    "gold futures": 0.44,
    "gold etf": 0.42,
    "gld": 0.34,
    "brent": 0.42,
    "wti": 0.42,
    "crude oil": 0.40,
    "nymex": 0.40,
    "opec+": 0.44,
    "eia": 0.42,
    "iea": 0.40,
    "natural gas": 0.36,
    "lng": 0.34,
    "oil prices": 0.36,
    "oil supply": 0.40,
    "oil inventories": 0.40,
    "energy crisis": 0.44,
    "iran": 0.42,
    "sanctions": 0.42,
    "israel": 0.38,
    "middle east": 0.35,
    "ceasefire": 0.45,
    "nuclear": 0.42,
    "missile": 0.42,
    "strike": 0.35,
    "hormuz": 0.42,
    "tanker": 0.32,
    "opec": 0.38,
    "crude": 0.34,
}

_BAZAAR_POLICY_TRIGGERS_FA = (
    "تعطیل",
    "بازار طلا",
    "اتحادیه طلا",
    "توقف معاملات",
    "حراج سکه",
    "حراج شمش",
    "پیش فروش سکه",
    "فروش سکه",
    "عرضه شمش",
    "عرضه سکه",
    "فروش آبشده",
    "حراج طلا",
    "مرکز مبادله",
    "بانک مرکزی",
    "ممنوع",
    "مصوبه",
    "تعطیلی",
)

_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "over",
        "amid",
        "says",
        "said",
        "after",
        "before",
        "will",
        "have",
        "has",
        "are",
        "was",
        "were",
        "about",
        "more",
        "than",
        "در",
        "به",
        "از",
        "با",
        "که",
        "را",
        "این",
        "آن",
        "های",
        "برای",
        "است",
        "شد",
        "می",
        "شود",
        "کرد",
        "خواهد",
        "بود",
        "هم",
        "یا",
        "اما",
        "تا",
        "بر",
    }
)


@dataclass
class RawNewsCandidate:
    """Normalized scraped item before persistence."""

    source_id: str
    external_id: str
    domain: str
    source_type: str
    tier: int
    reliability: float
    language: str
    url: str
    title: str
    body: str
    published_epoch: int
    raw_meta: dict[str, Any] = field(default_factory=dict)


def _utc_iso(epoch: int | float) -> str:
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clip(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(value)))


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        v = float(value)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def normalize_text(text: str) -> str:
    """Normalize Persian/Arabic/English text characters and whitespace."""

    if not text:
        return ""
    trans = str.maketrans("يكىة٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹\u200c\u00a0", "یکیه01234567890123456789  ")
    cleaned = text.translate(trans)
    cleaned = re.sub(r"[ \t\r\f\v]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _strip_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    text = re.sub(r"(?is)<br\s*/?>", "\n", raw_html)
    text = re.sub(r"(?is)</p\s*>", "\n", text)
    text = re.sub(r"(?is)<[^>]+>", " ", text)
    text = html.unescape(text)
    return normalize_text(text)


def _split_gnews_publisher(title: str) -> tuple[str, str]:
    """Split trailing `' - Publisher'` from a Google News headline."""

    cleaned = normalize_text(title)
    if " - " not in cleaned:
        return cleaned, ""
    head, pub = cleaned.rsplit(" - ", 1)
    head = head.strip()
    pub = pub.strip()
    if len(head) >= 12 and 2 <= len(pub) <= 60:
        return head, pub
    return cleaned, ""


def _tokenize_for_dedup(text: str) -> set[str]:
    norm = normalize_text(text).lower()
    tokens = re.findall(r"[a-z0-9]{2,}|[\u0600-\u06ff]{2,}", norm)
    return {t for t in tokens if t not in _STOPWORDS and len(t) >= 2}


def _tokenize_title_for_dedup(title: str) -> set[str]:
    clean_title, _ = _split_gnews_publisher(title)
    stripped = re.sub(r"[\U00010000-\U0010ffff\u2600-\u27bf]+", " ", clean_title)
    return _tokenize_for_dedup(stripped)


_CONCEPT_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("C_FED", ("federal reserve", "fomc", "فدرال رزرو", "بانک مرکزی آمریکا", "نرخ بهره آمریکا", "fed ", "fed's")),
    ("C_RATE_HIKE", ("rate hike", "raises interest", "raises rates", "hikes rates", "rate rise", "افزایش نرخ بهره", "نرخ بهره را افزایش", "افزایش 25", "25 واحد پایه", "25 صدم درصد", "tightening", "انقباضی")),
    ("C_RATE_CUT", ("rate cut", "cuts interest", "cuts rates", "lowers rates", "کاهش نرخ بهره", "نرخ بهره را کاهش")),
    ("C_RATE_DECISION", ("interest rate", "rate decision", "rate call", "تصمیم نرخ بهره", "نرخ بهره")),
    ("C_FED_PRESSER", ("warsh", "dovish", "press conference", "نشست خبری", "وارش", "انبساطی")),
    ("C_2027", ("2027", "۲۰۲۷")),
    ("C_GOLD", ("gold", "xauusd", "bullion", "طلا", "اونس", "آبشده")),
    ("C_US_CPI", ("cpi", "inflation", "pce", "تورم")),
    ("C_US_NFP", ("nonfarm", "payrolls", "nfp", "اشتغال آمریکا")),
    ("C_HORMUZ", ("strait of hormuz", "hormuz", "تنگه هرمز", "هرمز")),
    ("C_HORMUZ_CONTROL", ("retain control", "under its control", "کنترل تنگه هرمز", "حفظ کنترل")),
    ("C_HORMUZ_BLOCKADE", ("completely closed", "blockade", "closes strait", "shut strait", "بسته شد", "بستن تنگه هرمز", "مسدود")),
    ("C_TANKER", ("tanker", "نفتکش")),
    ("C_HOUTHI", ("houthi", "حوثی")),
    ("C_RIYADH_TOWER", ("skyscraper", "kingdom tower", "برج المملکه", "ریاض", "riyadh")),
    ("C_BAZAAR_CLOSURE", ("تعطیلی بازار طلا", "بازار طلای تهران", "اتحادیه طلا", "توقف معاملات")),
    ("C_IRAN_HOLIDAY", ("تعطیلی سراسری", "دستور تعطیلی", "کمیته انرژی", "صرفه جویی انرژی", "save energy", "conserve fuel", "nationwide holiday", "shuts government")),
    ("C_F16", ("f-16", "f16", "جنگنده", "اف-16")),
    ("C_KUH_KOLANG", ("کوه کلنگ", "kolang")),
    ("C_SANCTIONS", ("sanctions", "تحریم")),
    ("C_TRUMP", ("trump", "ترامپ")),
    ("C_RUBIO", ("rubio", "روبیو")),
    ("C_NETANYAHU", ("netanyahu", "نتانیاهو")),
    ("C_CENTCOM", ("centcom", "سنتکام", "brad cooper")),
    ("C_CEASEFIRE", ("ceasefire", "آتش بس")),
    ("C_NUCLEAR", ("nuclear", "هسته ای", "اورانیوم", "غنی سازی", "گروسی", "iaea")),
    ("C_IRAN", ("iran", "ایران")),
    ("C_ISRAEL", ("israel", "اسرائیل")),
    ("C_WAR_BUDGET", ("war", "جنگ", "حمله")),
    ("C_CBI_COIN", ("بانک مرکزی", "حراج سکه", "مرکز مبادله", "ضرب سکه")),
)

_SPECIFIC_EVENT_CONCEPTS: frozenset[str] = frozenset(
    {
        "C_FED",
        "C_RATE_HIKE",
        "C_RATE_CUT",
        "C_FED_PRESSER",
        "C_2027",
        "C_US_CPI",
        "C_US_NFP",
        "C_HORMUZ",
        "C_HORMUZ_CONTROL",
        "C_HORMUZ_BLOCKADE",
        "C_TANKER",
        "C_HOUTHI",
        "C_RIYADH_TOWER",
        "C_BAZAAR_CLOSURE",
        "C_IRAN_HOLIDAY",
        "C_F16",
        "C_KUH_KOLANG",
        "C_CENTCOM",
        "C_CBI_COIN",
    }
)


def _extract_concept_tokens(text: str) -> set[str]:
    norm = f" {normalize_text(text).lower()} "
    found: set[str] = set()
    for code, needles in _CONCEPT_RULES:
        for needle in needles:
            if needle in norm:
                found.add(code)
                break
    return found


def _jaccard_similarity(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    union = len(a | b)
    return inter / max(1, union)


def infer_event_theme(title: str, body: str = "", category: str = "OTHER") -> str:
    """Deterministic classifier mapping a news cluster to a stable `EVENT_THEMES` key."""

    txt = normalize_text(f"{title} {body[:240]}").lower()
    cat = str(category or "OTHER").upper()
    if any(k in txt for k in ("حوثی", "یمن", "houthi", "yemen", "kingdom tower", "ریاض", "riyadh", "برج المملکه")):
        return "HOUTHI_REGIONAL_STRIKES"
    if any(k in txt for k in ("بازار طلای تهران", "اتحادیه طلا", "تعطیلی بازار طلا", "پاساژ فروردین", "آبشده")) or cat == "IRAN_GOLD_BAZAAR":
        return "TEHRAN_GOLD_BAZAAR"
    if any(k in txt for k in ("هرمز", "نفتکش", "کشتیرانی", "hormuz", "tanker", "shipping")):
        return "HORMUZ_MARITIME_INCIDENTS"
    if any(k in txt for k in ("فدرال رزرو", "federal reserve", "fomc", "بانک مرکزی آمریکا", "نرخ بهره آمریکا", "وارش", "پاول", "warsh", "powell", "ecb", "lagarde")):
        return "FED_RATE_POLICY"
    if any(k in txt for k in ("cpi", "pce", "nonfarm", "payrolls", "nfp", "gdp", "existing home sales", "تورم آمریکا")):
        return "US_MACRO_DATA"
    if any(k in txt for k in ("حراج سکه", "ضرب سکه", "مرکز مبادله", "فرزین", "همتی")) or cat == "IRAN_FX_POLICY":
        return "IRAN_CBI_FX_POLICY"
    if any(k in txt for k in ("آتش بس", "مذاکره", "مذاکرات", "توافق", "ceasefire", "nuclear talks", "گروسی", "اورانیوم", "غنی سازی", "تبادل پیام")):
        return "DIPLOMACY_CEASEFIRE_TALKS"
    if any(k in txt for k in ("تعطیلی سراسری", "دستور تعطیلی", "کمیته انرژی", "صرفه جویی انرژی", "conserve fuel", "shuts government", "nationwide holiday")):
        return "IRAN_DOMESTIC_ENERGY_HOLIDAY"
    if any(k in txt for k in ("f-16", "ف-۱۶", "اف-16", "airstrike", "missile strike", "sinks ", "غرق", "سقوط یک فروند جنگنده")):
        return "DIRECT_MILITARY_ESCALATION"
    if any(k in txt for k in ("تحریم", "صادرات نفت", "محموله نفتی", "sanctions", "oil export")) and not any(
        w in txt for w in ("تهدید", "وارن", "warns", "accuses", "متهم کرد", "بهانه تراشی", "اختیارات")
    ):
        return "SANCTIONS_OIL_EXPORT"
    if any(k in txt for k in ("تهدید", "مدعی شد", "ادعای", "اختیارات", "روبیو", "نتانیاهو", "ترامپ", "rubio", "netanyahu", "trump", "warns", "accuses", "urged more planning")):
        return "US_IRAN_VERBAL_THREATS"
    if any(k in txt for k in ("tariff", "تعرفه", "trade war")):
        return "GLOBAL_TRADE_TARIFFS_RISK"
    if cat == "METALS_EXCHANGE" or any(
        k in txt
        for k in (
            "comex",
            "lbma",
            "lme",
            "london metal exchange",
            "shanghai gold exchange",
            "shfe",
            "bullion",
            "silver",
            "copper",
            "gold futures",
        )
    ):
        return "GLOBAL_METALS_EXCHANGE"
    if cat == "ENERGY_COMMODITIES" or any(
        k in txt
        for k in (
            "brent",
            "wti",
            "crude oil",
            "opec",
            "eia",
            "iea",
            "nymex",
            "natural gas",
            "oil inventories",
        )
    ):
        return "GLOBAL_ENERGY_SHOCK"
    if cat == "EQUITY_MARKETS" or any(
        k in txt
        for k in (
            "s&p 500",
            "nasdaq",
            "dow jones",
            "nikkei",
            "topix",
            "ftse",
            "dax",
            "hang seng",
            "csi 300",
            "vix",
            "selloff",
            "sell-off",
            "stock market",
            "equities",
        )
    ):
        return "GLOBAL_EQUITY_RISK"
    if any(
        k in txt
        for k in (
            "boj",
            "bank of japan",
            "ueda",
            "boe",
            "bank of england",
            "bailey",
            "pboc",
            "snb",
            "bank of canada",
            "rba",
        )
    ):
        return "GLOBAL_CB_POLICY"
    if cat == "GOLD_FLOW":
        return "GOLD_FLOW_POSITIONING"
    if cat == "FED_MACRO":
        return "FED_RATE_POLICY"
    return "OTHER_THEME"


# ---------------------------------------------------------------------------
# Phase 0A: 5-Stage News Scoring Engine, Live 5-15m Tape Confirmation and the
# Dual-Channel Transmission Matrix (XAU vs Herat). 100% pure stdlib.
# ---------------------------------------------------------------------------

# 4-tier action ladder: rhetoric can never outrank executed policy/kinetic action.
ACTION_LADDER_LEVELS: dict[str, dict[str, float]] = {
    "L1_RHETORIC": {
        "multiplier": 0.15,
        "half_life_xau_sec": 1800.0,  # 30m
        "half_life_herat_sec": 1800.0,  # 30m
    },
    "L2_SIGNAL_TALKS": {
        "multiplier": 0.45,
        "half_life_xau_sec": 7200.0,  # 2h
        "half_life_herat_sec": 7200.0,  # 2h
    },
    "L3_POLICY_ACTION": {
        "multiplier": 0.80,
        "half_life_xau_sec": 14400.0,  # 4h
        "half_life_herat_sec": 14400.0,  # 4h
    },
    "L4_KINETIC_CLOSURE": {
        "multiplier": 1.00,
        "half_life_xau_sec": 43200.0,  # 12h
        "half_life_herat_sec": 86400.0,  # 24h
    },
}

ACTION_LADDER_ORDER: tuple[str, ...] = (
    "L1_RHETORIC",
    "L2_SIGNAL_TALKS",
    "L3_POLICY_ACTION",
    "L4_KINETIC_CLOSURE",
)

TAPE_STATUS_VALUES: tuple[str, ...] = (
    "TAPE_CONFIRMED",
    "TAPE_PENDING",
    "TAPE_PENDING_CLOSED",
    "TAPE_PRICED_IN_FLAT",
    "TAPE_REVERSED",
    "TAPE_MOVED_NEUTRAL_DIR",
)

TAPE_CONFIRMED_DEADBAND_BPS_XAU = 10.0
TAPE_CONFIRMED_DEADBAND_BPS_HERAT = 12.0
TAPE_REACTION_MIN_SEC = 300
TAPE_REACTION_MAX_SEC = 900

# Phase 0A.1: explicit real-world event status. Denials/cancellations are
# deterministic safety overrides that must never create a directional shock.
EVENT_STATUS_VALUES: tuple[str, ...] = (
    "OCCURRED",
    "SPECULATION",
    "DENIED",
    "CORRECTED",
    "CANCELLED",
)

_DENIAL_CUES: tuple[str, ...] = (
    "تکذیب شد",
    "تکذیب کرد",
    "شایعه است",
    "شایعه بود",
    "بی‌اساس",
    "بی اساس",
    "صحت ندارد",
    "کذب است",
    "نادرست است",
    "denied",
    "denies",
    "debunked",
    "false report",
    "fake news",
    "retracted",
    "unfounded",
    "no truth to",
)

_CANCELLATION_CUES: tuple[str, ...] = (
    "لغو شد",
    "منتفی شد",
    "به تعویق افتاد",
    "عقب‌نشینی کرد",
    "عقب نشینی کرد",
    "cancelled",
    "canceled",
    "called off",
    "postponed",
    "walked back",
    "suspended plan",
)

_CORRECTION_CUES: tuple[str, ...] = (
    "تصحیح شد",
    "اصلاح خبر",
    "اصلاحیه",
    "corrected",
    "correction:",
    "revised down",
    "revised up",
)

EVENT_STATUS_MULTIPLIERS: dict[str, float] = {
    "DENIED": 0.10,
    "CANCELLED": 0.10,
    "SPECULATION": 0.65,
    "CORRECTED": 0.85,
    "OCCURRED": 1.00,
}


def classify_event_status(title: str, body: str = "", *, raw_status: str = "") -> str:
    """Deterministically resolve the real-world status of one news event.

    Denial / cancellation / correction cues always win over any LLM-provided
    raw status so a retracted rumor can never be scored as an executed event.
    """

    txt = normalize_text(f"{title}\n{str(body or '')[:480]}").lower()
    raw = str(raw_status or "").strip().upper()

    if any(cue in txt for cue in _DENIAL_CUES):
        return "DENIED"
    if any(cue in txt for cue in _CANCELLATION_CUES):
        return "CANCELLED"
    if any(cue in txt for cue in _CORRECTION_CUES):
        return "CORRECTED"
    if raw in EVENT_STATUS_VALUES:
        return raw

    has_speculative = any(k in txt for k in _SPECULATIVE_CONDITIONAL_CUES)
    has_rhetoric = any(k in txt for k in _RHETORIC_CUES)
    has_confirmed_exec = any(k in txt for k in _CONFIRMED_EXECUTION_CUES)
    has_decree_exec = any(k in txt for k in _DECREE_EXECUTION_CUES)
    if (has_speculative or has_rhetoric) and not has_confirmed_exec and not has_decree_exec:
        return "SPECULATION"
    return "OCCURRED"

_RHETORIC_CUES: tuple[str, ...] = (
    "تهدید لفظی",
    "هشدار داد",
    "هشدار می‌دهد",
    "گمانه‌زنی",
    "گمانه زنی",
    "احتمال دارد",
    "تحلیلگران",
    "کارشناسان معتقدند",
    "warned",
    "warns",
    "could consider",
    "may consider",
    "might consider",
    "analyst says",
    "analysts say",
    "analysts believe",
    "speculation",
    "speculative",
    "rhetoric",
)

_TALKS_CUES: tuple[str, ...] = (
    "مذاکره",
    "مذاکرات",
    "دیدار",
    "گفتگو",
    "talks",
    "negotiation",
    "guidance",
    "ahead of",
    "در آستانه",
)

_KINETIC_CUES: tuple[str, ...] = (
    "حمله مستقیم",
    "حمله موشکی",
    "حمله هوایی",
    "شلیک موشک",
    "بسته شدن تنگه هرمز",
    "تنگه هرمز بسته",
    "تعطیلی بازار",
    "توقف معاملات",
    "airstrike",
    "air strike",
    "missile strike",
    "direct strike",
    "kinetic strike",
    "hormuz blockade",
    "strait of hormuz closed",
    "blockade of hormuz",
    "ceasefire signed",
    "emergency rate",
)

_BAZAAR_CLOSURE_CUES: tuple[str, ...] = (
    "تعطیلی بازار",
    "توقف معاملات",
    "بسته شدن بازار",
    "تعطیل شد",
    "closure",
    "closed",
    "halted trading",
)

_DECREE_EXECUTION_CUES: tuple[str, ...] = (
    "مصوبه",
    "بخشنامه",
    "ابلاغ شد",
    "حراج سکه",
    "حراج شمش",
    "نرخ توافقی",
    "tariff imposed",
    "sanctions imposed",
    "rate decision",
    "executive order signed",
)

_POLICY_CUES: tuple[str, ...] = (
    "cpi",
    "nfp",
    "pce",
    "fomc",
    "gdp",
    "nonfarm",
    "payrolls",
    "rate decision",
    "تحریم جدید",
    "مصوبه",
    "بخشنامه بانک مرکزی",
    "حراج سکه",
    "حراج شمش",
    "نرخ توافقی",
    "tariff imposed",
    "sanctions imposed",
)

_IRAN_DOMESTIC_CATEGORIES: tuple[str, ...] = (
    "IRAN_GOLD_BAZAAR",
    "IRAN_FX_CBI",
    "IRAN_FX_POLICY",
    "IRAN_POLICY",
)

_IRAN_DOMESTIC_THEMES: tuple[str, ...] = (
    "TEHRAN_GOLD_BAZAAR",
    "IRAN_CBI_FX_POLICY",
)

_IRAN_DOMESTIC_TITLE_CUES: tuple[str, ...] = (
    "بازار طلای تهران",
    "اتحادیه طلا",
    "حراج سکه",
    "حراج شمش",
    "نرخ توافقی",
    "بخشنامه بانک مرکزی",
    "مصوبه بانک مرکزی",
    "آبشده",
    "tehran gold bazaar",
    "central bank of iran",
)

_MIDEAST_KINETIC_THEMES: tuple[str, ...] = (
    "HORMUZ_MARITIME_INCIDENTS",
    "DIRECT_MILITARY_ESCALATION",
    "HOUTHI_REGIONAL_STRIKES",
)

_MIDEAST_TITLE_CUES: tuple[str, ...] = (
    "هرمز",
    "تنگه هرمز",
    "hormuz",
    "اسرائیل",
    "israel",
    "israeli",
    "حمله موشکی",
    "missile strike",
    "airstrike",
    "air strike",
    "direct strike",
    "حمله مستقیم",
    "غزه",
    "gaza",
    "حوثی",
    "houthi",
    "حزب الله",
    "hezbollah",
)

_US_MACRO_TITLE_CUES: tuple[str, ...] = (
    "fomc",
    "cpi",
    "nfp",
    "pce",
    "gdp",
    "ecb",
    "boj",
    "boe",
    "pboc",
    "snb",
    "rba",
    "federal reserve",
    "bank of japan",
    "bank of england",
    "swiss national bank",
    "bank of canada",
    "ueda",
    "bailey",
    "japan",
    "yen",
    "jpy",
    "jgb",
    "carry trade",
    "policy rate",
    "gold reserves",
    "rate decision",
    "nonfarm",
    "payrolls",
    "comex",
    "lbma",
    "lme",
    "shanghai gold",
    "brent",
    "wti",
    "opec",
    "s&p 500",
    "nasdaq",
    "nikkei",
    "ftse",
    "dax",
    "hang seng",
)

_IRAN_CONTAMINATION_CUES: tuple[str, ...] = (
    "ایران",
    "iran",
    "هرات",
    "herat",
    "تومان",
    "toman",
    "ریال",
    "rial",
)


_CONFIRMED_EXECUTION_CUES: tuple[str, ...] = (
    "انجام شد",
    "رخ داد",
    "اصابت کرد",
    "شلیک شد",
    "تعطیل شد",
    "بسته شد",
    "متوقف شد",
    "تایید شد",
    "confirmed",
    "struck",
    "hit ",
    "hits ",
    "launched",
    "fired",
    "closed",
    "halted",
    "signed",
    "exploded",
)

_SPECULATIVE_CONDITIONAL_CUES: tuple[str, ...] = (
    "احتمال",
    "ممکن است",
    "در صورت",
    "هشدار داد",
    "هشدار می‌دهد",
    "تهدید کرد",
    "تهدید به",
    "گمانه‌زنی",
    "گمانه زنی",
    "possible ",
    "potential ",
    "could ",
    "may ",
    "might ",
    "threatens to",
    "threatened to",
    "warned of",
    "warns of",
    "fear of",
    "risk of",
)


def _has_physical_execution(txt: str) -> bool:
    """True when the text carries an explicit physical/kinetic execution cue."""

    physical = (
        "airstrike",
        "air strike",
        "missile strike",
        "direct strike",
        "kinetic strike",
        "حمله موشکی",
        "حمله هوایی",
        "شلیک موشک",
        "حمله مستقیم",
        "hormuz blockade",
        "blockade of hormuz",
        "بسته شدن تنگه هرمز",
        "تنگه هرمز بسته",
        "تعطیلی بازار",
        "توقف معاملات",
        "ceasefire signed",
        "emergency rate",
    )
    return any(k in txt for k in physical)


def classify_action_ladder(
    title: str,
    body: str,
    *,
    category: str = "",
    escalation_level: str = "",
    is_bazaar_policy: bool = False,
    raw_ladder: str = "",
    event_status: str = "",
) -> str:
    """Deterministic 4-tier action ladder with anti-hallucination guardrails.

    LLM output is only trusted when no explicit safety guardrail overrides it:
    denied/cancelled events are always rhetoric, verbal rhetoric or
    speculative/conditional kinetic warnings are capped at `L1_RHETORIC` (or
    `L2_SIGNAL_TALKS` for official diplomacy), while verified kinetic execution
    / physical closures always win.
    """

    txt = normalize_text(f"{title}\n{str(body or '')[:480]}").lower()
    cat = str(category or "").upper()
    esc = str(escalation_level or "").upper()
    raw = str(raw_ladder or "").strip().upper()
    candidate = raw if raw in ACTION_LADDER_LEVELS else ""

    # Guardrail 0 (HIGHEST priority): an explicitly denied / cancelled event can
    # never be kinetic action or a physical closure, no matter what the text or
    # the LLM claims (e.g. "تعطیلی بازار تکذیب شد").
    resolved_status = str(event_status or "").strip().upper()
    if resolved_status not in EVENT_STATUS_VALUES:
        resolved_status = classify_event_status(title, body)
    if resolved_status in ("DENIED", "CANCELLED"):
        return "L1_RHETORIC"

    has_kinetic = any(k in txt for k in _KINETIC_CUES)
    has_decree = any(k in txt for k in _DECREE_EXECUTION_CUES)
    has_rhetoric = any(k in txt for k in _RHETORIC_CUES)
    has_speculative = any(k in txt for k in _SPECULATIVE_CONDITIONAL_CUES)
    has_confirmed_exec = any(k in txt for k in _CONFIRMED_EXECUTION_CUES)
    has_talks = any(k in txt for k in _TALKS_CUES)
    has_policy = any(k in txt for k in _POLICY_CUES)

    # Guardrail 1: speculative/conditional warnings about a strike (e.g.
    # "analysts warned of a possible direct strike") without confirmed execution
    # are rhetoric, NEVER L4 kinetic action.
    if (has_rhetoric or has_speculative) and not has_decree and not has_confirmed_exec:
        return "L2_SIGNAL_TALKS" if has_talks else "L1_RHETORIC"

    # Guardrail 2: verified kinetic execution / abrupt physical closure always wins.
    if has_kinetic and _has_physical_execution(txt):
        return "L4_KINETIC_CLOSURE"
    if has_kinetic and not has_rhetoric:
        return "L4_KINETIC_CLOSURE"
    if is_bazaar_policy and any(k in txt for k in _BAZAAR_CLOSURE_CUES):
        return "L4_KINETIC_CLOSURE"

    # Confirmed macro data / formal policy decrees.
    if has_policy:
        return "L3_POLICY_ACTION"

    if has_talks:
        if candidate in ("L3_POLICY_ACTION", "L4_KINETIC_CLOSURE"):
            return candidate
        return "L2_SIGNAL_TALKS"

    if candidate:
        return candidate

    if esc in ("REGIME_SHIFT", "DE_ESCALATION_SHIFT"):
        return "L3_POLICY_ACTION"
    if cat in ("CENTRAL_BANK", "US_MACRO", "IRAN_CBI") or cat in _IRAN_DOMESTIC_CATEGORIES:
        return "L2_SIGNAL_TALKS"
    return "L1_RHETORIC"


def _ladder_decay_multiplier(
    action_ladder: str, *, channel: str = "GLOBAL", age_sec: float = 0.0
) -> float:
    """Exponential half-life decay for one ladder level and one channel."""

    spec = ACTION_LADDER_LEVELS.get(
        str(action_ladder or "").upper(), ACTION_LADDER_LEVELS["L2_SIGNAL_TALKS"]
    )
    key = (
        "half_life_herat_sec"
        if str(channel or "").upper() == "IRAN"
        else "half_life_xau_sec"
    )
    half_life = max(1.0, _safe_float(spec.get(key), 3600.0))
    age = max(0.0, _safe_float(age_sec, 0.0))
    return float(math.exp(-math.log(2.0) * age / half_life))


def _coerce_source_ids(source_ids: Sequence[str] | str | None) -> list[str]:
    """Accept a list, JSON string, or single id and return clean distinct ids."""

    if source_ids is None:
        return []
    if isinstance(source_ids, str):
        raw = source_ids.strip()
        if not raw:
            return []
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                return [raw]
            if isinstance(parsed, list):
                return [str(s).strip() for s in parsed if str(s or "").strip()]
            return [raw]
        return [raw]
    return [str(s).strip() for s in source_ids if str(s or "").strip()]


def compute_novelty_source_multiplier(
    *,
    novelty: str,
    source_ids: Sequence[str] | str,
    mention_count: int,
    max_reliability: float,
    tape_status: str = "",
) -> float:
    """Stage 2: novelty x source-confidence multiplier (rumors capped at 0.35).

    Repetition from the SAME single source (`mention_count >= 2`) is NEVER
    treated as independent corroboration. A tape-confirmed single-source rumor
    is lifted to 0.70 — not 1.00 — so it stays explicitly unverified.
    """

    nov = str(novelty or "").strip().upper()
    if nov in ("DUPLICATE_REHASH", "PRICE_RECAP_ONLY"):
        return 0.10

    distinct_sources = {
        s.lower() for s in _coerce_source_ids(source_ids) if str(s or "").strip()
    }
    reliability = _clip(_safe_float(max_reliability, 0.0), 0.0, 1.0)
    tape = str(tape_status or "").strip().upper()

    is_factually_verified = (len(distinct_sources) >= 2) or (reliability >= 0.85)
    if is_factually_verified:
        return 1.00
    if tape == "TAPE_CONFIRMED":
        # Unverified single-source rumor the tape is reacting to: kept below the
        # verified ceiling so downstream Telegram VIP gating can still block it.
        return 0.70
    return 0.35


def is_cluster_factually_verified(
    *,
    source_ids: Sequence[str] | str,
    max_reliability: float,
    event_status: str = "OCCURRED",
    novelty: str = "NEW_CATALYST",
) -> bool:
    """True only when a cluster is independently corroborated or high-reliability.

    `TAPE_CONFIRMED` NEVER upgrades a single low-reliability source into a
    factually verified cluster.
    """

    nov = str(novelty or "").strip().upper()
    if nov in ("DUPLICATE_REHASH", "PRICE_RECAP_ONLY"):
        return False
    status = str(event_status or "").strip().upper()
    if status not in ("OCCURRED", "CORRECTED"):
        return False
    distinct_sources = {
        s.lower() for s in _coerce_source_ids(source_ids) if str(s or "").strip()
    }
    reliability = _clip(_safe_float(max_reliability, 0.0), 0.0, 1.0)
    return len(distinct_sources) >= 2 or reliability >= 0.85


def is_cluster_corroborated(row: Mapping[str, Any]) -> bool:
    """Layer 2 gate: True if corroborated by >=2 sources, bazaar/auction, or Tier-1 official."""

    if bool(row.get("is_bazaar_policy")):
        return True
    has_src_key = ("source_ids_json" in row) or ("source_ids" in row)
    if not has_src_key:
        return True
    raw_srcs = (
        row.get("source_ids")
        if ("source_ids" in row and row.get("source_ids") is not None)
        else row.get("source_ids_json")
    )
    distinct_sources = {
        s.lower() for s in _coerce_source_ids(raw_srcs) if str(s or "").strip()
    }
    if len(distinct_sources) >= 2 or int(_safe_float(row.get("mention_count"), 1.0)) >= 2:
        return True
    if any(s in OFFICIAL_FAST_TRACK_SOURCES for s in distinct_sources):
        return True
    if any(s.startswith("rss_gnews_") for s in distinct_sources):
        pub_raw = str(row.get("gnews_publisher") or "").strip()
        if not pub_raw:
            _, pub_raw = _split_gnews_publisher(str(row.get("canonical_title") or ""))
        pub_low = normalize_text(pub_raw).lower()
        if pub_low and any(tp in pub_low for tp in TIER1_GNEWS_PUBLISHERS):
            return True
    return False


def is_cluster_eligible_for_llm(cluster: Mapping[str, Any]) -> bool:
    """Pre-LLM gate: pass corroborated/Tier-1/bazaar clusters or major breaking shocks (>=0.70)."""

    if is_cluster_corroborated(cluster):
        return True
    return _safe_float(cluster.get("max_relevance"), 0.0) >= 0.70


def compute_theme_sensitivity_multiplier(
    theme_stat: Mapping[str, Any] | None,
    *,
    escalation_level: str = "",
    action_ladder: str = "",
) -> float:
    """Stage 3: 30-day causal theme sensitivity multiplier (habituation-aware)."""

    esc = str(escalation_level or "").upper()
    ladder = str(action_ladder or "").upper()
    regime_shift = esc in ("REGIME_SHIFT", "DE_ESCALATION_SHIFT")
    stat: Mapping[str, Any] = theme_stat if isinstance(theme_stat, Mapping) else {}
    n_settled = int(_safe_float(stat.get("n_settled"), 0.0))
    no_effect = _clip(_safe_float(stat.get("no_effect_rate"), 0.0), 0.0, 1.0)
    sens = _clip(_safe_float(stat.get("market_sensitivity"), 0.0), 0.0, 1.5)

    if (
        n_settled >= 8
        and no_effect >= 0.65
        and not regime_shift
        and ladder != "L4_KINETIC_CLOSURE"
    ):
        # Fatigued theme: repeated "no effect" outcomes crush the multiplier.
        return round(_clip(0.30 * (1.0 - no_effect) / 0.35, 0.15, 0.30), 4)
    if n_settled >= 5 and sens >= 0.55:
        return round(_clip(0.85 + 0.55 * sens, 0.95, 1.20), 4)
    if n_settled >= 5:
        return round(_clip(sens, 0.35, 1.05), 4)
    if regime_shift or ladder in ("L3_POLICY_ACTION", "L4_KINETIC_CLOSURE"):
        return 0.90
    return 0.75


def compute_tape_confirmation_multiplier(
    tape_status: str, *, action_ladder: str = "L2_SIGNAL_TALKS"
) -> float:
    """Stage 5: live 5-15m tape confirmation multiplier."""

    status = str(tape_status or "").strip().upper()
    ladder = str(action_ladder or "").strip().upper()
    hard_action = ladder in ("L3_POLICY_ACTION", "L4_KINETIC_CLOSURE")
    if status == "TAPE_CONFIRMED":
        return 1.20
    if status == "TAPE_MOVED_NEUTRAL_DIR":
        # The market moved meaningfully but the event carried no directional
        # prediction: partial credit, never "priced in flat".
        return 0.55
    if status == "TAPE_PRICED_IN_FLAT":
        return 0.20
    if status == "TAPE_REVERSED":
        return 0.10
    if status == "TAPE_PENDING_CLOSED":
        return 0.75 if hard_action else 0.50
    return 0.85 if hard_action else 0.60


def compute_channel_transmission_weights(
    *,
    domain: str,
    category: str,
    event_theme: str,
    title: str,
    action_ladder: str,
    is_bazaar_policy: bool = False,
) -> tuple[float, float]:
    """Stage 4: dual-channel `(w_xau, w_herat)` transmission matrix."""

    dom = str(domain or "").upper()
    cat = str(category or "").upper()
    theme = str(event_theme or "").upper()
    ladder = str(action_ladder or "").upper()
    txt = normalize_text(str(title or "")).lower()

    iran_domestic = (
        bool(is_bazaar_policy)
        or cat in _IRAN_DOMESTIC_CATEGORIES
        or theme in _IRAN_DOMESTIC_THEMES
        or any(k in txt for k in _IRAN_DOMESTIC_TITLE_CUES)
    )
    if iran_domestic:
        # Iran domestic CBI/bazaar policy NEVER contaminates global XAU.
        return (0.0, 1.0)

    hard_action = ladder in ("L3_POLICY_ACTION", "L4_KINETIC_CLOSURE")
    mideast_kinetic = theme in _MIDEAST_KINETIC_THEMES or any(
        k in txt for k in _MIDEAST_TITLE_CUES
    )
    if mideast_kinetic and hard_action:
        # Direct Middle-East / Iran-linked regional escalation compounds on both.
        return (0.75, 1.0)

    macro_title = any(k in txt for k in _US_MACRO_TITLE_CUES)
    contaminated = any(k in txt for k in _IRAN_CONTAMINATION_CUES)
    if (
        cat in ("FED_MACRO", "US_MACRO", "EQUITY_MARKETS", "METALS_EXCHANGE")
        or theme
        in (
            "FED_RATE_POLICY",
            "US_MACRO_DATA",
            "GLOBAL_CB_POLICY",
            "GLOBAL_EQUITY_RISK",
            "GLOBAL_METALS_EXCHANGE",
        )
        or macro_title
    ) and not contaminated:
        # Pure global macro / exchange catalysts must not leak into the Herat FX channel.
        return (1.0, 0.0)

    if cat == "ENERGY_COMMODITIES" or theme == "GLOBAL_ENERGY_SHOCK":
        if mideast_kinetic or any(k in txt for k in ("hormuz", "iran", "opec", "هرمز", "ایران")):
            return (1.0, 0.25)
        return (1.0, 0.0)

    if theme == "GLOBAL_TRADE_TARIFFS_RISK" or any(
        k in txt for k in ("tariff", "تعرفه", "trade war")
    ):
        return (1.0, 0.10)

    if dom == "IRAN" or theme in ("SANCTIONS_OIL_EXPORT", "DIPLOMACY_CEASEFIRE_TALKS"):
        return (0.15 if ladder == "L4_KINETIC_CLOSURE" else 0.0, 1.0)

    return (1.0, 0.0)


def compute_five_stage_cluster_scores(
    *,
    title: str,
    body: str = "",
    domain: str = "GLOBAL",
    category: str = "",
    event_theme: str = "",
    escalation_level: str = "",
    action_ladder: str = "",
    xau_direction: str = "NEUTRAL",
    iran_fx_direction: str = "NEUTRAL",
    abshodeh_direction: str = "NEUTRAL",
    impact_magnitude: float = 0.0,
    novelty: str = "NEW_CATALYST",
    source_ids: Sequence[str] | str = (),
    mention_count: int = 1,
    max_reliability: float = 0.0,
    is_bazaar_policy: bool = False,
    theme_stat: Mapping[str, Any] | None = None,
    tape_status: str = "",
    age_sec: float = 0.0,
    event_status: str = "",
    xau_tape_status: str | None = None,
    herat_tape_status: str | None = None,
) -> dict[str, Any]:
    """Combine all 5 scoring stages for one cluster into an auditable breakdown.

    Stages: (1) action-ladder multiplier, (2) novelty x source confidence,
    (3) 30-day theme sensitivity, (4) dual-channel transmission weights, and
    (5) live tape confirmation, each compounded with ladder-specific decay.
    A Phase 0A.1 explicit event-status multiplier suppresses denials/cancellations.
    """

    resolved_status = str(event_status or "").strip().upper()
    if resolved_status not in EVENT_STATUS_VALUES:
        resolved_status = classify_event_status(title, body)
    ladder = classify_action_ladder(
        title,
        body,
        category=category,
        escalation_level=escalation_level,
        is_bazaar_policy=is_bazaar_policy,
        raw_ladder=action_ladder,
        event_status=resolved_status,
    )
    spec = ACTION_LADDER_LEVELS[ladder]
    m_ladder = _safe_float(spec.get("multiplier"), 0.45)
    age = max(0.0, _safe_float(age_sec, 0.0))
    decay_xau = _ladder_decay_multiplier(ladder, channel="GLOBAL", age_sec=age)
    decay_herat = _ladder_decay_multiplier(ladder, channel="IRAN", age_sec=age)
    xau_tape = (
        str(tape_status or "").strip().upper()
        if xau_tape_status is None
        else str(xau_tape_status or "").strip().upper()
    )
    herat_tape = (
        str(tape_status or "").strip().upper()
        if herat_tape_status is None
        else str(herat_tape_status or "").strip().upper()
    )
    m_novelty_src = compute_novelty_source_multiplier(
        novelty=novelty,
        source_ids=source_ids,
        mention_count=mention_count,
        max_reliability=max_reliability,
        tape_status=tape_status,
    )
    m_novelty_src_xau = compute_novelty_source_multiplier(
        novelty=novelty,
        source_ids=source_ids,
        mention_count=mention_count,
        max_reliability=max_reliability,
        tape_status=xau_tape,
    )
    m_novelty_src_herat = compute_novelty_source_multiplier(
        novelty=novelty,
        source_ids=source_ids,
        mention_count=mention_count,
        max_reliability=max_reliability,
        tape_status=herat_tape,
    )
    m_theme_30d = compute_theme_sensitivity_multiplier(
        theme_stat, escalation_level=escalation_level, action_ladder=ladder
    )
    m_tape = compute_tape_confirmation_multiplier(tape_status, action_ladder=ladder)
    m_tape_xau = compute_tape_confirmation_multiplier(xau_tape, action_ladder=ladder)
    m_tape_herat = compute_tape_confirmation_multiplier(
        herat_tape, action_ladder=ladder
    )
    m_event_status = _clip(
        _safe_float(EVENT_STATUS_MULTIPLIERS.get(resolved_status), 1.0), 0.0, 1.0
    )
    is_factually_verified = is_cluster_factually_verified(
        source_ids=source_ids,
        max_reliability=max_reliability,
        event_status=resolved_status,
        novelty=novelty,
    )
    rumor_moving_tape = (not is_factually_verified) and (
        "TAPE_CONFIRMED" in (xau_tape, herat_tape)
    )
    w_xau, w_herat = compute_channel_transmission_weights(
        domain=domain,
        category=category,
        event_theme=event_theme,
        title=title,
        action_ladder=ladder,
        is_bazaar_policy=is_bazaar_policy,
    )

    mag = _clip(_safe_float(impact_magnitude, 0.0), 0.0, 1.0)
    sign_xau = _direction_sign(xau_direction)
    sign_herat = _direction_sign(iran_fx_direction)
    if sign_herat == 0.0:
        sign_herat = _direction_sign(abshodeh_direction)
    xau_raw = sign_xau * mag
    herat_raw = sign_herat * mag

    common_xau = (
        m_ladder * m_novelty_src_xau * m_theme_30d * m_tape_xau * m_event_status
    )
    common_herat = (
        m_ladder * m_novelty_src_herat * m_theme_30d * m_tape_herat * m_event_status
    )
    xau_effective = _clip(
        xau_raw * float(w_xau) * common_xau * decay_xau, -1.0, 1.0
    )
    herat_effective = _clip(
        herat_raw * float(w_herat) * common_herat * decay_herat, -1.0, 1.0
    )

    return {
        "action_ladder": ladder,
        "xau_effective_score": round(xau_effective, 4),
        "herat_effective_score": round(herat_effective, 4),
        "xau_raw_score": round(xau_raw, 4),
        "herat_raw_score": round(herat_raw, 4),
        "m_ladder": round(m_ladder, 4),
        "m_novelty_src": round(m_novelty_src, 4),
        "m_novelty_src_xau": round(m_novelty_src_xau, 4),
        "m_novelty_src_herat": round(m_novelty_src_herat, 4),
        "m_theme_30d": round(m_theme_30d, 4),
        "m_tape": round(m_tape, 4),
        "m_tape_xau": round(m_tape_xau, 4),
        "m_tape_herat": round(m_tape_herat, 4),
        "m_event_status": round(m_event_status, 4),
        "event_status": resolved_status,
        "is_factually_verified": bool(is_factually_verified),
        "rumor_moving_tape": bool(rumor_moving_tape),
        "decay_xau": round(decay_xau, 4),
        "decay_herat": round(decay_herat, 4),
        "w_xau": round(float(w_xau), 4),
        "w_herat": round(float(w_herat), 4),
        "tape_status": str(tape_status or "").strip().upper(),
        "xau_tape_status": xau_tape,
        "herat_tape_status": herat_tape,
        "age_sec": round(age, 1),
    }


# Iran abolished DST in 2022; a fixed +03:30 offset keeps this module pure
# stdlib (no tzdata dependency) while matching the Tehran wall clock.
_TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30), name="Asia/Tehran")


def is_herat_market_open(epoch: int | float) -> bool:
    """True when the Herat (Afghan) gold/FX market is open, in Tehran time."""

    try:
        dt = datetime.fromtimestamp(float(epoch), tz=_TEHRAN_TZ)
    except (TypeError, ValueError, OSError, OverflowError):
        return False
    if dt.hour < 8 or (dt.hour == 8 and dt.minute < 30) or dt.hour >= 21:
        return False
    if dt.weekday() == 3 and (dt.hour > 17 or (dt.hour == 17 and dt.minute >= 30)):
        return False
    if dt.weekday() == 4 and dt.hour >= 13:
        return False
    return True


def is_global_xau_market_open(epoch: int | float) -> bool:
    """False while global OTC/COMEX spot gold is closed (Fri 22:00 -> Sun 22:00 UTC)."""

    try:
        dt = datetime.fromtimestamp(float(epoch), tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return False
    weekday = dt.weekday()  # Mon=0 .. Sun=6
    if weekday == 4 and dt.hour >= 22:
        return False
    if weekday == 5:
        return False
    if weekday == 6 and dt.hour < 22:
        return False
    return True


def _load_regime_overrides(
    override_path: Path | str = DEFAULT_REGIME_OVERRIDES_PATH,
) -> dict[str, Any]:
    path = Path(override_path)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def compute_theme_sensitivity_table(
    conn_or_path: sqlite3.Connection | Path | str = DEFAULT_NEWS_DB,
    *,
    as_of_epoch: int,
    lookback_days: int = 30,
    prior_mass: float = 8.0,
    override_path: Path | str = DEFAULT_REGIME_OVERRIDES_PATH,
) -> dict[str, dict[str, Any]]:
    """Causal Bayesian empirical sensitivity per `event_theme` from settled OHLCV impacts."""

    close_conn = False
    if isinstance(conn_or_path, sqlite3.Connection):
        conn = conn_or_path
    else:
        db_p = Path(conn_or_path)
        if not db_p.exists():
            conn = None
        else:
            conn = sqlite3.connect(f"file:{db_p}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            close_conn = True

    observed: dict[str, dict[str, float]] = {}
    try:
        if conn is not None:
            an_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(news_analyses)").fetchall()
            }
            cl_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(news_clusters)").fetchall()
            }
            has_theme = "event_theme" in an_cols
            has_dedup = "canonical_cluster_id" in cl_cols and "novelty" in cl_cols
            theme_col = "COALESCE(NULLIF(a.event_theme, ''), 'OTHER_THEME')" if has_theme else "'OTHER_THEME'"
            dedup_sql = (
                "AND c.canonical_cluster_id IS NULL "
                "AND COALESCE(c.novelty, 'NEW_CATALYST') NOT IN ('DUPLICATE_REHASH', 'PRICE_RECAP_ONLY')"
                if has_dedup
                else ""
            )
            min_pub = int(as_of_epoch) - int(lookback_days) * 86400
            try:
                rows = conn.execute(
                    f"""
                    SELECT i.cluster_id, {theme_col} AS theme, a.category, c.canonical_title,
                           i.symbol, i.actual_outcome, i.return_bps
                    FROM news_market_impacts i
                    JOIN news_clusters c ON c.cluster_id = i.cluster_id
                    JOIN news_analyses a ON a.cluster_id = i.cluster_id
                    WHERE i.settled_epoch IS NOT NULL
                      AND i.settled_epoch <= ?
                      AND i.published_epoch >= ?
                      AND i.horizon_label = '60m'
                      AND i.symbol IN ('XAUUSD', 'ABSHODEH_PAPER_TOMORROW', 'USDT_IRT')
                      AND i.actual_outcome IN ('INCREASE', 'DECREASE', 'NO_EFFECT')
                      {dedup_sql}
                    """,
                    (int(as_of_epoch), min_pub),
                ).fetchall()
                by_cluster: dict[int, tuple[str, list[tuple[str, str, float | None]]]] = {}
                for r in rows:
                    cid = int(r[0])
                    if cid not in by_cluster:
                        th = str(r[1] or "")
                        if th not in EVENT_THEMES or th == "OTHER_THEME":
                            th = infer_event_theme(str(r[3] or ""), "", str(r[2] or "OTHER"))
                        by_cluster[cid] = (th, [])
                    raw_bps = float(r[6]) if r[6] is not None else None
                    by_cluster[cid][1].append((str(r[4] or ""), str(r[5] or ""), raw_bps))

                for th, items in by_cluster.values():
                    tmap = THEME_PRIMARY_SYMBOL_THRESHOLDS_BPS.get(
                        th, {"XAUUSD": 25.0, "ABSHODEH_PAPER_TOMORROW": 30.0}
                    )
                    primary_rows = [
                        (sym, out, bps) for sym, out, bps in items if sym in tmap
                    ]
                    if not primary_rows:
                        continue
                    moved = any(
                        (
                            abs(float(bps)) >= float(tmap[sym])
                            if bps is not None
                            else str(out) in ("INCREASE", "DECREASE")
                        )
                        for sym, out, bps in primary_rows
                    )
                    cluster_no_effect = 0.0 if moved else 1.0
                    cluster_max_bps = max(
                        (abs(float(bps)) for _, _, bps in primary_rows if bps is not None),
                        default=0.0,
                    )
                    slot = observed.setdefault(
                        th, {"n": 0.0, "no_eff": 0.0, "sum_bps": 0.0}
                    )
                    slot["n"] += 1.0
                    slot["no_eff"] += cluster_no_effect
                    slot["sum_bps"] += cluster_max_bps
            except sqlite3.Error:
                pass
    finally:
        if close_conn and conn is not None:
            conn.close()

    overrides = _load_regime_overrides(override_path)
    forced_hab = set(str(x).upper() for x in (overrides.get("habituated_themes") or []))

    table: dict[str, dict[str, Any]] = {}
    for th in EVENT_THEMES:
        prior_no_eff, _, default_hab = DEFAULT_HABITUATED_THEMES.get(th, (0.45, 0.85, False))
        obs = observed.get(th) or {"n": 0.0, "no_eff": 0.0, "sum_bps": 0.0}
        n_settled = int(obs["n"])
        n_no_eff = int(obs["no_eff"])
        shrunk_no_eff = (float(prior_mass) * float(prior_no_eff) + float(n_no_eff)) / (
            float(prior_mass) + float(n_settled)
        )
        avg_max_bps = round(obs["sum_bps"] / n_settled, 1) if n_settled > 0 else None
        bps_adj = 0.0
        if n_settled >= 4 and avg_max_bps is not None:
            if avg_max_bps >= 55.0 and shrunk_no_eff < 0.50:
                bps_adj = 0.12
            elif avg_max_bps < 22.0:
                bps_adj = -0.10
        sens = _clip(1.25 - 1.35 * shrunk_no_eff + bps_adj, 0.15, 1.20)
        is_hab = (
            (shrunk_no_eff >= 0.60)
            or (sens <= 0.45)
            or (th in forced_hab)
            or (default_hab and n_settled < 12 and shrunk_no_eff >= 0.48)
        )
        if is_hab:
            sens = min(sens, 0.45)
        table[th] = {
            "event_theme": th,
            "label_fa": EVENT_THEME_LABELS_FA.get(th, th),
            "n_settled": n_settled,
            "no_effect_rate": round(shrunk_no_eff, 3),
            "avg_max_abs_bps": avg_max_bps,
            "market_sensitivity": round(sens, 3),
            "is_habituated": bool(is_hab),
        }
    return table


def build_regime_memory_for_prompt(
    store: NewsIntelStore,
    *,
    now_epoch: int,
    override_path: Path | str = DEFAULT_REGIME_OVERRIDES_PATH,
    radar_events: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Build compact causal market-sensitivity context for Gemini prompts."""

    with store._connect() as conn:
        table = compute_theme_sensitivity_table(
            conn, as_of_epoch=now_epoch, override_path=override_path
        )
    overrides = _load_regime_overrides(override_path)
    habituated = [
        {
            "event_theme": row["event_theme"],
            "no_effect_rate": row["no_effect_rate"],
            "market_sensitivity": row["market_sensitivity"],
            "n_settled": row["n_settled"],
        }
        for row in table.values()
        if row["is_habituated"]
    ]
    sensitive = [
        {
            "event_theme": row["event_theme"],
            "no_effect_rate": row["no_effect_rate"],
            "market_sensitivity": row["market_sensitivity"],
        }
        for row in table.values()
        if not row["is_habituated"] and row["market_sensitivity"] >= 0.70
    ]
    out: dict[str, Any] = {
        "habituated_themes": habituated,
        "high_sensitivity_themes": sensitive[:8],
        "regime_note": str(
            overrides.get("regime_note")
            or "Ongoing regional escalation regime: market prices have habituated to routine Houthi strikes, Hormuz tanker incidents, and verbal US-Iran threats unless a threshold-breaking REGIME_SHIFT occurs."
        ),
    }
    if radar_events:
        out["upcoming_macro_radar"] = [
            {
                "country": str(ev.get("country") or ""),
                "theme": str(ev.get("theme") or ""),
                "title_en": str(ev.get("title_en") or ""),
                "importance": str(ev.get("importance") or ""),
                "stage": str(ev.get("stage") or ""),
                "hours_to_event": ev.get("hours_to_event"),
                "forecast": ev.get("forecast"),
                "previous": ev.get("previous"),
            }
            for ev in radar_events
        ]
    return out


def _should_merge_clusters(
    title_a: str,
    all_a: set[str],
    concepts_a: set[str],
    domain_a: str,
    title_b: str,
    all_b: set[str],
    concepts_b: set[str],
    domain_b: str,
    age_diff_sec: int,
) -> bool:
    """Layer-1 bilingual & title-first semantic duplicate matcher."""

    tok_ta = _tokenize_title_for_dedup(title_a)
    tok_tb = _tokenize_title_for_dedup(title_b)
    t_inter = len(tok_ta & tok_tb)
    t_jac = t_inter / max(1, len(tok_ta | tok_tb)) if (tok_ta and tok_tb) else 0.0
    t_overlap = t_inter / max(1, min(len(tok_ta), len(tok_tb))) if (tok_ta and tok_tb) else 0.0

    shared = concepts_a & concepts_b
    presser_mismatch = ("C_FED_PRESSER" in concepts_a) != ("C_FED_PRESSER" in concepts_b)

    if abs(int(age_diff_sec)) <= 18 * 3600:
        if {"C_FED", "C_RATE_HIKE"} <= shared and (not presser_mismatch or t_jac >= 0.35):
            return True
        if {"C_FED", "C_RATE_CUT"} <= shared and (not presser_mismatch or t_jac >= 0.35):
            return True
        if (
            {"C_HORMUZ", "C_TANKER"} <= shared
            and ("C_HORMUZ_BLOCKADE" in concepts_a) == ("C_HORMUZ_BLOCKADE" in concepts_b)
        ):
            return True
        if {"C_HORMUZ", "C_HORMUZ_CONTROL"} <= shared:
            return True
        if {"C_HOUTHI", "C_RIYADH_TOWER"} <= shared:
            return True
        if "C_BAZAAR_CLOSURE" in shared and abs(int(age_diff_sec)) <= 12 * 3600:
            return True
        if (
            "C_IRAN_HOLIDAY" in shared
            and abs(int(age_diff_sec)) <= 18 * 3600
            and ("C_BAZAAR_CLOSURE" in concepts_a) == ("C_BAZAAR_CLOSURE" in concepts_b)
        ):
            return True
        if {"C_F16", "C_IRAN"} <= shared:
            return True
        if "C_KUH_KOLANG" in shared:
            return True
        if {"C_CENTCOM", "C_IRAN"} <= shared:
            return True
        if len(shared & _SPECIFIC_EVENT_CONCEPTS) >= 2 and len(shared) >= 3 and not presser_mismatch:
            return True

    if domain_a != domain_b:
        return False

    if t_inter >= 2 and t_jac >= 0.35:
        return True
    if t_inter >= 3 and t_overlap >= 0.58:
        return True
    full_inter = len(all_a & all_b)
    if full_inter >= 3 and _jaccard_similarity(all_a, all_b) >= 0.38:
        return True
    return False


def _parse_timestamp_to_epoch(raw_value: str | None, fallback_epoch: int) -> int:
    if not raw_value:
        return int(fallback_epoch)
    s = str(raw_value).strip()
    if not s:
        return int(fallback_epoch)
    try:
        iso = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except (TypeError, ValueError):
        return int(fallback_epoch)


def load_gemini_api_key(env_path: Path | str | None = None) -> str:
    """Read GEMINI_API_KEY from environment or secure `.news_ai.env` file."""

    return load_gemini_api_key_shared(env_path)


def parse_telegram_public_html(
    html_text: str,
    source: NewsSourceSpec,
    *,
    now_epoch: int | None = None,
) -> list[RawNewsCandidate]:
    """Parse public Telegram channel `https://t.me/s/<channel>` HTML into items."""

    if not html_text:
        return []
    now_ts = int(now_epoch if now_epoch is not None else time.time())
    chunks = re.split(r'(?=<div[^>]*class="[^"]*tgme_widget_message\b)', html_text)
    out: list[RawNewsCandidate] = []
    seen_ids: set[str] = set()
    for chunk in chunks:
        if "data-post=" not in chunk:
            continue
        post_match = re.search(r'data-post="([^"]+)"', chunk)
        if not post_match:
            continue
        external_id = post_match.group(1).strip()
        if not external_id or external_id in seen_ids:
            continue
        body_match = re.search(
            r'<div[^>]*class="[^"]*tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>',
            chunk,
            re.DOTALL | re.IGNORECASE,
        )
        if not body_match:
            continue
        body_text = _strip_html(body_match.group(1))
        if len(body_text) < 12:
            continue
        time_match = re.search(r'<time[^>]*datetime="([^"]+)"', chunk, re.IGNORECASE)
        pub_epoch = _parse_timestamp_to_epoch(
            time_match.group(1) if time_match else None,
            now_ts,
        )
        lines = [ln.strip() for ln in body_text.splitlines() if ln.strip()]
        headline = lines[0][:180] if lines else body_text[:180]
        seen_ids.add(external_id)
        out.append(
            RawNewsCandidate(
                source_id=source.source_id,
                external_id=external_id,
                domain=source.domain,
                source_type=source.source_type,
                tier=source.tier,
                reliability=source.reliability,
                language=source.language,
                url=f"https://t.me/{external_id}",
                title=headline,
                body=body_text[:1800],
                published_epoch=pub_epoch,
                raw_meta={"channel_post": external_id},
            )
        )
    return out


def _xml_child_text(node: ET.Element, names: Sequence[str]) -> str:
    for child in node:
        tag = child.tag.split("}", 1)[-1].lower()
        if tag in names:
            if child.text and child.text.strip():
                return child.text.strip()
            href = child.attrib.get("href")
            if href and tag == "link":
                return href.strip()
            inner = "".join(child.itertext()).strip()
            if inner:
                return inner
    return ""


def parse_rss_xml(
    xml_bytes: bytes | str,
    source: NewsSourceSpec,
    *,
    now_epoch: int | None = None,
) -> list[RawNewsCandidate]:
    """Parse RSS 2.0, Atom, or RDF XML feeds into normalized candidates."""

    if not xml_bytes:
        return []
    now_ts = int(now_epoch if now_epoch is not None else time.time())
    if isinstance(xml_bytes, bytes):
        raw_str = xml_bytes.decode("utf-8", errors="replace")
    else:
        raw_str = str(xml_bytes)
    raw_str = raw_str.lstrip("\ufeff \t\r\n")
    try:
        root = ET.fromstring(raw_str)
    except ET.ParseError:
        return []

    items: list[ET.Element] = []
    for elem in root.iter():
        tag = elem.tag.split("}", 1)[-1].lower()
        if tag in ("item", "entry"):
            items.append(elem)

    out: list[RawNewsCandidate] = []
    seen_ids: set[str] = set()
    for node in items[:50]:
        title = _strip_html(_xml_child_text(node, ("title",)))
        link = _xml_child_text(node, ("link",))
        guid = _xml_child_text(node, ("guid", "id")) or link or title
        desc = _strip_html(
            _xml_child_text(node, ("description", "summary", "content", "encoded"))
        )
        pub_raw = _xml_child_text(
            node, ("pubdate", "published", "updated", "date", "dc:date")
        )
        pub_epoch = _parse_timestamp_to_epoch(pub_raw, now_ts)
        if not title and not desc:
            continue
        ext_id = guid[:240]
        if len(ext_id) > 120:
            ext_id = hashlib.sha1(ext_id.encode("utf-8")).hexdigest()
        if ext_id in seen_ids:
            continue
        seen_ids.add(ext_id)
        raw_meta: dict[str, Any] = {"pub_raw": pub_raw[:80]}
        if source.source_id.startswith("rss_gnews_"):
            clean_t, pub_name = _split_gnews_publisher(title)
            if clean_t:
                title = clean_t
            if pub_name:
                raw_meta["gnews_publisher"] = pub_name
        desc_norm = normalize_text(desc).lower()
        title_norm = normalize_text(title).lower()
        if (
            desc
            and desc_norm != title_norm
            and not (
                source.source_id.startswith("rss_gnews_")
                and title_norm
                and title_norm in desc_norm
                and len(desc_norm) <= len(title_norm) + 80
            )
        ):
            body = f"{title}\n{desc}".strip()
        else:
            body = title
        out.append(
            RawNewsCandidate(
                source_id=source.source_id,
                external_id=ext_id,
                domain=source.domain,
                source_type=source.source_type,
                tier=source.tier,
                reliability=source.reliability,
                language=source.language,
                url=link or source.url,
                title=title[:220],
                body=body[:1800],
                published_epoch=pub_epoch,
                raw_meta=raw_meta,
            )
        )
    return out


def extract_calendar_candidates(
    sidecar_path: Path | str = DEFAULT_MACRO_SIDECAR,
    *,
    now_epoch: int | None = None,
) -> list[RawNewsCandidate]:
    """Extract active / recently released macro & Iran events from calendar sidecar."""

    path = Path(sidecar_path)
    if not path.exists():
        return []
    now_ts = int(now_epoch if now_epoch is not None else time.time())
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []

    candidates: list[RawNewsCandidate] = []
    seen_ids: set[str] = set()

    def _collect(events: Any, domain_override: str | None = None) -> None:
        if not isinstance(events, list):
            return
        for ev in events:
            if not isinstance(ev, dict):
                continue
            ev_id = str(ev.get("event_id") or "").strip()
            if not ev_id or ev_id in seen_ids:
                continue
            ev_epoch = int(_safe_float(ev.get("event_epoch"), 0))
            if ev_epoch <= 0:
                continue
            delta = ev_epoch - now_ts
            if delta < -7200 or delta > 1800:
                continue
            imp = str(ev.get("importance") or "MEDIUM").upper()
            if imp not in ("HIGH", "MEDIUM"):
                continue
            country = str(ev.get("country") or "").upper()
            domain = domain_override or ("IRAN" if country == "IR" else "GLOBAL")
            title_fa = str(ev.get("title_fa") or ev.get("title") or "").strip()
            title_en = str(ev.get("title_en") or ev.get("title") or "").strip()
            actual = ev.get("actual")
            forecast = ev.get("forecast")
            previous = ev.get("previous")
            details = f"[{country} {imp}] {title_fa or title_en}"
            if actual not in (None, ""):
                details += f" | Actual: {actual}"
            if forecast not in (None, ""):
                details += f" | Forecast: {forecast}"
            if previous not in (None, ""):
                details += f" | Prev: {previous}"
            seen_ids.add(ev_id)
            candidates.append(
                RawNewsCandidate(
                    source_id=CALENDAR_SOURCE.source_id,
                    external_id=ev_id,
                    domain=domain,
                    source_type="calendar",
                    tier=1,
                    reliability=0.96,
                    language="fa" if domain == "IRAN" else "en",
                    url="local://latest-macro-event-intelligence.json",
                    title=(title_fa or title_en)[:200],
                    body=details[:1000],
                    published_epoch=min(now_ts, ev_epoch) if delta <= 0 else now_ts,
                    raw_meta={
                        "importance": imp,
                        "country": country,
                        "actual": actual,
                        "forecast": forecast,
                        "event_epoch": ev_epoch,
                    },
                )
            )

    _collect(payload.get("spotlight_events"))
    cal_block = payload.get("calendar")
    if isinstance(cal_block, dict):
        _collect(cal_block.get("events"))
    iran_block = payload.get("iran_domestic")
    if isinstance(iran_block, dict):
        _collect(iran_block.get("events"), domain_override="IRAN")
    return candidates


_SPECIFIC_CB_TOKENS: tuple[str, ...] = (
    "boj",
    "bank of japan",
    "ueda",
    "fomc",
    "powell",
    "federal reserve",
    "ecb",
    "lagarde",
    "boe",
    "bank of england",
    "bailey",
    "pboc",
    "jgb",
    "carry trade",
)


def _match_radar_event(
    text_norm: str, radar_events: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    best: Mapping[str, Any] | None = None
    best_boost = -1.0
    for ev in radar_events:
        entities = tuple(str(x).lower() for x in (ev.get("entity_keywords") or ()) if x)
        topics = tuple(str(x).lower() for x in (ev.get("topic_keywords") or ()) if x)
        if not entities:
            continue
        ent_hit = any(tok in text_norm for tok in entities)
        if not ent_hit:
            continue
        specific_hit = any(tok in text_norm for tok in entities if tok in _SPECIFIC_CB_TOKENS)
        topic_hit = any(tok in text_norm for tok in topics) if topics else False
        if not (specific_hit or topic_hit):
            continue
        boost = float(ev.get("relevance_boost") or 0.0)
        if boost > best_boost:
            best_boost = boost
            best = ev
    return best


def build_dynamic_radar_sources(
    radar_events: Sequence[Mapping[str, Any]],
    store: "NewsIntelStore",
    *,
    now_epoch: int,
    max_queries: int = 4,
) -> list[tuple[NewsSourceSpec, dict[str, Any]]]:
    """Build throttled Google News RSS radar probes for approaching macro events."""

    candidates: list[tuple[NewsSourceSpec, dict[str, Any]]] = []
    seen_keys: set[str] = set()
    last_fetched: dict[str, int] = {}
    try:
        with store._connect() as conn:
            for row in conn.execute(
                """
                SELECT source_id, MAX(fetched_epoch) AS last_ts
                FROM news_raw_items
                WHERE source_id LIKE 'rss_gnews_radar_%'
                GROUP BY source_id
                """
            ).fetchall():
                if row["last_ts"] is not None:
                    last_fetched[str(row["source_id"])] = int(row["last_ts"])
    except sqlite3.Error:
        last_fetched = {}

    for ev in radar_events:
        query = str(ev.get("query_en") or "").strip()
        if not query:
            continue
        radar_key = re.sub(r"[^a-z0-9_]+", "_", str(ev.get("radar_key") or "macro").lower()).strip("_")
        if not radar_key or radar_key in seen_keys:
            continue
        source_id = f"rss_gnews_radar_{radar_key}"
        interval = max(120, int(ev.get("refresh_interval_sec") or 900))
        if now_epoch - last_fetched.get(source_id, 0) < interval:
            continue
        seen_keys.add(radar_key)
        encoded = urllib.parse.quote_plus(f"{query} when:2d")
        spec = NewsSourceSpec(
            source_id=source_id,
            domain="GLOBAL",
            source_type="rss",
            tier=2,
            reliability=0.84,
            url=f"https://news.google.com/rss/search?q={encoded}&hl=en-US&gl=US&ceid=US:en",
            title_fa=f"رادار تقویم {ev.get('country', '')}: {ev.get('theme', '')}",
            language="en",
            min_relevance=0.20,
        )
        candidates.append((spec, dict(ev)))
        if len(candidates) >= max(0, int(max_queries)):
            break
    return candidates


def score_relevance_and_filter(
    candidate: RawNewsCandidate,
    *,
    min_threshold: float | None = None,
    radar_events: Sequence[Mapping[str, Any]] = (),
) -> tuple[float, bool, bool, str]:
    """Deterministic CPU filter returning `(score, keep, is_bazaar_policy, reason)`."""

    text_norm = normalize_text(f"{candidate.title}\n{candidate.body}").lower()
    if len(text_norm) < 12:
        return 0.0, False, False, "too_short"

    if candidate.source_id.startswith("rss_gnews_"):
        pub = str((candidate.raw_meta or {}).get("gnews_publisher") or "").strip()
        if not pub:
            _, pub = _split_gnews_publisher(candidate.title)
        pub_low = normalize_text(pub).lower()
        if not pub_low or not any(tp in pub_low for tp in _GNEWS_TRUSTED_PUBLISHERS):
            return (
                0.05,
                False,
                False,
                f"untrusted_gnews_publisher:{pub_low[:32] or 'unknown'}",
            )

    for bad in _NOISE_PATTERNS_FA:
        if bad in text_norm:
            return 0.05, False, False, f"noise_fa:{bad}"
    for bad, bad_re in _NOISE_PATTERNS_EN_RE:
        if bad_re.search(text_norm):
            return 0.05, False, False, f"noise_en:{bad}"

    score = 0.0
    hits: list[str] = []
    if candidate.source_type == "calendar":
        imp = str(candidate.raw_meta.get("importance") or "MEDIUM").upper()
        score = 0.90 if imp == "HIGH" else 0.55
        hits.append(f"calendar:{imp}")
    elif candidate.source_type == "telegram_desk":
        score += 0.22

    for kw, w in _HIGH_PRIORITY_IRAN_FA.items():
        if kw in text_norm:
            score += w
            hits.append(kw)
    for kw, w in _HIGH_PRIORITY_GLOBAL_EN.items():
        if re.search(r"\b" + re.escape(kw) + r"\b", text_norm):
            score += w
            hits.append(kw)

    matched_radar = _match_radar_event(text_norm, radar_events) if radar_events else None
    if matched_radar is not None:
        score += float(matched_radar.get("relevance_boost") or 0.0)
        tag = f"radar:{matched_radar.get('stage')}:{matched_radar.get('country')}:{matched_radar.get('theme')}"
        hits.insert(0, tag)
        if isinstance(candidate.raw_meta, dict):
            candidate.raw_meta["radar_event_id"] = str(matched_radar.get("event_id") or "")
            candidate.raw_meta["radar_stage"] = str(matched_radar.get("stage") or "")
            candidate.raw_meta["radar_hours_to_event"] = matched_radar.get("hours_to_event")

    bazaar_policy = any(trig in text_norm for trig in _BAZAAR_POLICY_TRIGGERS_FA)
    if bazaar_policy and (
        "طلا" in text_norm
        or "سکه" in text_norm
        or "شمش" in text_norm
        or "ارز" in text_norm
        or "دلار" in text_norm
        or "بازار" in text_norm
    ):
        score = max(score, 0.72)

    if (
        not bazaar_policy
        and candidate.source_type != "calendar"
        and candidate.source_id not in OFFICIAL_FAST_TRACK_SOURCES
    ):
        for pat in _YELLOW_CLICKBAIT_PATTERNS_FA:
            if pat in text_norm:
                return 0.05, False, False, f"yellow_fa:{pat}"
        if candidate.language == "en":
            for pat in _YELLOW_CLICKBAIT_PATTERNS_EN:
                if pat in text_norm:
                    return 0.05, False, False, f"yellow_en:{pat}"

    if (
        not bazaar_policy
        and candidate.source_type != "calendar"
        and candidate.source_id not in (
            "rss_fed",
            "rss_ecb",
            "rss_boj",
            "rss_boe",
            "rss_snb",
            "rss_boc",
            "rss_eia_press",
            "rss_cbi",
        )
    ):
        for pat in _PRICE_RECAP_PATTERNS_FA:
            if pat in text_norm:
                return 0.08, False, False, f"price_recap_fa:{pat}"
        if candidate.language == "en":
            for pat in _PRICE_RECAP_PATTERNS_EN:
                if pat in text_norm:
                    return 0.08, False, False, f"price_recap_en:{pat}"

    score = _clip(score, 0.0, 1.0)
    spec = SOURCE_BY_ID.get(candidate.source_id)
    thresh = (
        float(min_threshold)
        if min_threshold is not None
        else (spec.min_relevance if spec is not None else 0.25)
    )
    keep = score >= thresh
    reason = ",".join(hits[:4]) if hits else ("kept_desk" if keep else "low_relevance")
    return score, keep, bazaar_policy, reason


def _resolve_effective_domain(cand: RawNewsCandidate, is_bazaar_policy: bool) -> str:
    """Route pure global macro items scraped from general Iran feeds to GLOBAL."""

    if (
        cand.domain == "IRAN"
        and not is_bazaar_policy
        and cand.source_id not in ("tg_tahliil_farzad", "rss_cbi")
    ):
        text_norm = normalize_text(f"{cand.title}\n{cand.body[:400]}").lower()
        fed_terms = (
            "فدرال رزرو",
            "بانک مرکزی آمریکا",
            "نرخ بهره آمریکا",
            "fomc",
            "federal reserve",
            "پاول",
            "وارش",
        )
        iran_terms = (
            "ایران",
            "تهران",
            "هرات",
            "آبشده",
            "سکه",
            "تومان",
            "ریال",
            "تحریم",
            "سپاه",
            "هرمز",
            "اسرائیل",
            "مذاکره",
            "تعطیلی بازار",
        )
        if any(t in text_norm for t in fed_terms) and not any(
            t in text_norm for t in iran_terms
        ):
            return "GLOBAL"
    return cand.domain


def fetch_source_candidates(
    source: NewsSourceSpec,
    *,
    timeout_sec: int = DEFAULT_HTTP_TIMEOUT_SEC,
    now_epoch: int | None = None,
) -> tuple[list[RawNewsCandidate], str | None]:
    """Fetch and parse one live HTTP source. Never raises."""

    req = urllib.request.Request(
        source.url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw_bytes = resp.read(2_000_000)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return [], f"{type(exc).__name__}: {str(exc)[:140]}"

    if source.source_type in ("telegram_desk", "telegram_news"):
        html_str = raw_bytes.decode("utf-8", errors="replace")
        return parse_telegram_public_html(html_str, source, now_epoch=now_epoch), None
    return parse_rss_xml(raw_bytes, source, now_epoch=now_epoch), None


class NewsIntelStore:
    """SQLite persistence layer for continuous news intel and impact studies."""

    def __init__(self, db_path: Path | str = DEFAULT_NEWS_DB) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS news_raw_items (
                    raw_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_id TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    domain TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    tier INTEGER NOT NULL,
                    reliability REAL NOT NULL,
                    language TEXT NOT NULL,
                    url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    published_epoch INTEGER NOT NULL,
                    fetched_epoch INTEGER NOT NULL,
                    relevance_score REAL NOT NULL,
                    is_bazaar_policy INTEGER NOT NULL DEFAULT 0,
                    filter_status TEXT NOT NULL,
                    filter_reason TEXT NOT NULL,
                    cluster_id INTEGER,
                    raw_meta_json TEXT NOT NULL,
                    UNIQUE(source_id, external_id)
                );

                CREATE INDEX IF NOT EXISTS idx_raw_pub_epoch
                    ON news_raw_items(published_epoch DESC);
                CREATE INDEX IF NOT EXISTS idx_raw_cluster
                    ON news_raw_items(cluster_id);

                CREATE TABLE IF NOT EXISTS news_clusters (
                    cluster_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    domain TEXT NOT NULL,
                    canonical_title TEXT NOT NULL,
                    canonical_body TEXT NOT NULL,
                    tokens_json TEXT NOT NULL,
                    first_seen_epoch INTEGER NOT NULL,
                    last_seen_epoch INTEGER NOT NULL,
                    published_epoch INTEGER NOT NULL,
                    mention_count INTEGER NOT NULL DEFAULT 1,
                    source_ids_json TEXT NOT NULL,
                    max_reliability REAL NOT NULL,
                    max_relevance REAL NOT NULL,
                    is_bazaar_policy INTEGER NOT NULL DEFAULT 0,
                    needs_analysis INTEGER NOT NULL DEFAULT 1,
                    analyzed_epoch INTEGER
                );

                CREATE INDEX IF NOT EXISTS idx_clusters_domain_pub
                    ON news_clusters(domain, published_epoch DESC);
                CREATE INDEX IF NOT EXISTS idx_clusters_pending
                    ON news_clusters(needs_analysis, max_relevance DESC);

                CREATE TABLE IF NOT EXISTS news_analyses (
                    analysis_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cluster_id INTEGER NOT NULL UNIQUE,
                    analyzed_epoch INTEGER NOT NULL,
                    model_id TEXT NOT NULL,
                    relevance TEXT NOT NULL,
                    category TEXT NOT NULL,
                    horizon TEXT NOT NULL,
                    xau_direction TEXT NOT NULL,
                    iran_fx_direction TEXT NOT NULL,
                    abshodeh_direction TEXT NOT NULL,
                    impact_magnitude REAL NOT NULL,
                    volatility_risk REAL NOT NULL,
                    confidence REAL NOT NULL,
                    bazaar_status_note_fa TEXT NOT NULL,
                    summary_fa TEXT NOT NULL,
                    raw_response_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_analyses_epoch
                    ON news_analyses(analyzed_epoch DESC);

                CREATE TABLE IF NOT EXISTS news_market_impacts (
                    impact_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cluster_id INTEGER NOT NULL,
                    domain TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    horizon_sec INTEGER NOT NULL,
                    horizon_label TEXT NOT NULL,
                    published_epoch INTEGER NOT NULL,
                    origin_bar_epoch INTEGER,
                    origin_price REAL,
                    target_epoch INTEGER NOT NULL,
                    target_bar_epoch INTEGER,
                    target_price REAL,
                    return_bps REAL,
                    actual_outcome TEXT NOT NULL DEFAULT 'PENDING',
                    ai_predicted_direction TEXT NOT NULL DEFAULT 'NEUTRAL',
                    ai_hit INTEGER,
                    settled_epoch INTEGER,
                    UNIQUE(cluster_id, symbol, horizon_sec)
                );

                CREATE INDEX IF NOT EXISTS idx_impacts_pending
                    ON news_market_impacts(actual_outcome, target_epoch);

                CREATE TABLE IF NOT EXISTS news_api_usage (
                    usage_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_epoch INTEGER NOT NULL,
                    utc_date TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    cluster_count INTEGER NOT NULL,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    candidates_tokens INTEGER NOT NULL DEFAULT 0,
                    thoughts_tokens INTEGER NOT NULL DEFAULT 0,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    error_text TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_api_usage_date
                    ON news_api_usage(utc_date, ts_epoch DESC);

                CREATE TABLE IF NOT EXISTS news_runs (
                    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_epoch INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    fetched_count INTEGER NOT NULL,
                    kept_count INTEGER NOT NULL,
                    new_clusters INTEGER NOT NULL,
                    analyzed_count INTEGER NOT NULL,
                    settled_count INTEGER NOT NULL,
                    source_health_json TEXT NOT NULL,
                    duration_ms INTEGER NOT NULL
                );
                """
            )
            cluster_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(news_clusters)").fetchall()
            }
            if "telegram_sent_epoch" not in cluster_cols:
                conn.execute(
                    "ALTER TABLE news_clusters ADD COLUMN telegram_sent_epoch INTEGER"
                )
            if "telegram_message_id" not in cluster_cols:
                conn.execute(
                    "ALTER TABLE news_clusters ADD COLUMN telegram_message_id TEXT"
                )
            if "story_key" not in cluster_cols:
                conn.execute(
                    "ALTER TABLE news_clusters ADD COLUMN story_key TEXT"
                )
            if "novelty" not in cluster_cols:
                conn.execute(
                    "ALTER TABLE news_clusters ADD COLUMN novelty TEXT"
                )
            if "canonical_cluster_id" not in cluster_cols:
                conn.execute(
                    "ALTER TABLE news_clusters ADD COLUMN canonical_cluster_id INTEGER"
                )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_clusters_tg_unsent
                    ON news_clusters(telegram_sent_epoch, published_epoch DESC)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_clusters_story_key
                    ON news_clusters(story_key, published_epoch DESC)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_clusters_canonical
                    ON news_clusters(canonical_cluster_id)
                """
            )
            analysis_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(news_analyses)").fetchall()
            }
            for col_name in ("prob_up", "prob_down", "prob_range"):
                if col_name not in analysis_cols:
                    conn.execute(
                        f"ALTER TABLE news_analyses ADD COLUMN {col_name} REAL"
                    )
            for col_name in (
                "headline_fa",
                "news_detail_fa",
                "why_important_fa",
                "gemini_analysis_fa",
                "event_theme",
                "escalation_level",
            ):
                if col_name not in analysis_cols:
                    conn.execute(
                        f"ALTER TABLE news_analyses ADD COLUMN {col_name} TEXT"
                    )
            for col_name in ("market_surprise_score", "effective_impact"):
                if col_name not in analysis_cols:
                    conn.execute(
                        f"ALTER TABLE news_analyses ADD COLUMN {col_name} REAL"
                    )
            # Phase 0A 5-stage scoring audit columns (idempotent).
            if "action_ladder" not in analysis_cols:
                conn.execute(
                    "ALTER TABLE news_analyses ADD COLUMN action_ladder TEXT"
                )
            for col_name in ("xau_effective_score", "herat_effective_score"):
                if col_name not in analysis_cols:
                    conn.execute(
                        f"ALTER TABLE news_analyses ADD COLUMN {col_name} REAL"
                    )
            if "telegram_worthy" not in analysis_cols:
                conn.execute(
                    "ALTER TABLE news_analyses ADD COLUMN telegram_worthy INTEGER DEFAULT 0"
                )
            # Phase 0A.1: explicit event status (OCCURRED/SPECULATION/DENIED/...).
            if "event_status" not in analysis_cols:
                conn.execute(
                    "ALTER TABLE news_analyses ADD COLUMN event_status TEXT"
                )
            # Phase 0A.1: append-only per-channel timestamped tape observation log.
            # The legacy `news_clusters.market_confirm_status` stays the primary
            # channel's latest status for backward compatibility.
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS news_tape_observations (
                    obs_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cluster_id INTEGER NOT NULL,
                    channel TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    checked_epoch INTEGER NOT NULL,
                    published_epoch INTEGER NOT NULL,
                    origin_bar_epoch INTEGER,
                    reaction_bar_epoch INTEGER,
                    return_bps REAL,
                    tape_status TEXT NOT NULL,
                    UNIQUE(cluster_id, channel, checked_epoch)
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_tape_obs_lookup
                    ON news_tape_observations(cluster_id, channel, checked_epoch DESC)
                """
            )
            cluster_cols2 = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(news_clusters)").fetchall()
            }
            if "market_confirm_status" not in cluster_cols2:
                conn.execute(
                    "ALTER TABLE news_clusters ADD COLUMN market_confirm_status TEXT"
                )
            if "market_confirm_bps" not in cluster_cols2:
                conn.execute(
                    "ALTER TABLE news_clusters ADD COLUMN market_confirm_bps REAL"
                )

    def ingest_candidates(
        self,
        candidates: Sequence[RawNewsCandidate],
        *,
        now_epoch: int,
        dedup_window_sec: int = DEFAULT_DEDUP_WINDOW_SEC,
        scrape_max_age_sec: int = DEFAULT_SCRAPE_MAX_AGE_SEC,
        radar_events: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, int]:
        """Filter, insert raw items, and deduplicate kept items into clusters."""

        stats = {
            "received": len(candidates),
            "inserted_new": 0,
            "kept_new": 0,
            "new_clusters": 0,
            "merged_clusters": 0,
        }
        if not candidates:
            return stats

        with self._connect() as conn:
            recent_rows = conn.execute(
                """
                SELECT cluster_id, domain, canonical_title, canonical_body,
                       tokens_json, source_ids_json, mention_count,
                       max_reliability, max_relevance, is_bazaar_policy,
                       last_seen_epoch, published_epoch, needs_analysis
                FROM news_clusters
                WHERE last_seen_epoch >= ?
                  AND canonical_cluster_id IS NULL
                ORDER BY last_seen_epoch DESC
                LIMIT 400
                """,
                (now_epoch - dedup_window_sec,),
            ).fetchall()

            recent_cache: list[dict[str, Any]] = []
            for row in recent_rows:
                try:
                    toks = set(json.loads(row["tokens_json"]))
                except json.JSONDecodeError:
                    toks = set()
                try:
                    src_ids = list(json.loads(row["source_ids_json"]))
                except json.JSONDecodeError:
                    src_ids = []
                title_s = str(row["canonical_title"] or "")
                body_s = str(row["canonical_body"] or "")
                recent_cache.append(
                    {
                        "cluster_id": int(row["cluster_id"]),
                        "domain": str(row["domain"]),
                        "title": title_s,
                        "body_len": len(body_s),
                        "published_epoch": int(row["published_epoch"]),
                        "tokens": toks,
                        "concepts": _extract_concept_tokens(f"{title_s} {body_s[:160]}"),
                        "source_ids": src_ids,
                        "mention_count": int(row["mention_count"]),
                        "max_reliability": float(row["max_reliability"]),
                        "max_relevance": float(row["max_relevance"]),
                        "is_bazaar_policy": int(row["is_bazaar_policy"]),
                        "needs_analysis": int(row["needs_analysis"]),
                    }
                )

            for cand in candidates:
                pub_epoch = min(int(cand.published_epoch), now_epoch)
                if now_epoch - pub_epoch > scrape_max_age_sec:
                    continue
                exists = conn.execute(
                    "SELECT 1 FROM news_raw_items WHERE source_id = ? AND external_id = ?",
                    (cand.source_id, cand.external_id),
                ).fetchone()
                if exists is not None:
                    continue

                rel_score, keep, is_bazaar, reason = score_relevance_and_filter(
                    cand, radar_events=radar_events
                )
                eff_domain = _resolve_effective_domain(cand, is_bazaar)
                filter_status = "KEPT" if keep else "FILTERED_NOISE"
                cluster_id: int | None = None

                if keep:
                    tokens = _tokenize_for_dedup(f"{cand.title} {cand.body[:400]}")
                    concepts = _extract_concept_tokens(f"{cand.title} {cand.body[:160]}")
                    best_cluster: dict[str, Any] | None = None
                    best_sim = -1.0
                    for rc in recent_cache:
                        if not _should_merge_clusters(
                            cand.title,
                            tokens,
                            concepts,
                            eff_domain,
                            rc["title"],
                            rc["tokens"],
                            rc["concepts"],
                            rc["domain"],
                            pub_epoch - rc["published_epoch"],
                        ):
                            continue
                        sim = _jaccard_similarity(tokens, rc["tokens"]) + 0.25 * len(
                            concepts & rc["concepts"]
                        )
                        if sim > best_sim:
                            best_sim = sim
                            best_cluster = rc

                    if best_cluster is not None:
                        cluster_id = int(best_cluster["cluster_id"])
                        if cand.source_id not in best_cluster["source_ids"]:
                            best_cluster["source_ids"].append(cand.source_id)
                        best_cluster["mention_count"] += 1
                        best_cluster["max_reliability"] = max(
                            best_cluster["max_reliability"], float(cand.reliability)
                        )
                        best_cluster["max_relevance"] = max(
                            best_cluster["max_relevance"], float(rel_score)
                        )
                        best_cluster["is_bazaar_policy"] = max(
                            best_cluster["is_bazaar_policy"], int(is_bazaar)
                        )
                        enrich_body = (
                            best_cluster["needs_analysis"] == 1
                            and len(cand.body) > int(best_cluster.get("body_len", 0)) + 40
                        )
                        if enrich_body:
                            best_cluster["body_len"] = len(cand.body)
                            conn.execute(
                                """
                                UPDATE news_clusters
                                SET last_seen_epoch = MAX(last_seen_epoch, ?),
                                    mention_count = ?,
                                    source_ids_json = ?,
                                    max_reliability = ?,
                                    max_relevance = ?,
                                    is_bazaar_policy = ?,
                                    canonical_body = ?
                                WHERE cluster_id = ?
                                """,
                                (
                                    now_epoch,
                                    best_cluster["mention_count"],
                                    json.dumps(best_cluster["source_ids"], ensure_ascii=False),
                                    best_cluster["max_reliability"],
                                    best_cluster["max_relevance"],
                                    best_cluster["is_bazaar_policy"],
                                    cand.body,
                                    cluster_id,
                                ),
                            )
                        else:
                            conn.execute(
                                """
                                UPDATE news_clusters
                                SET last_seen_epoch = MAX(last_seen_epoch, ?),
                                    mention_count = ?,
                                    source_ids_json = ?,
                                    max_reliability = ?,
                                    max_relevance = ?,
                                    is_bazaar_policy = ?
                                WHERE cluster_id = ?
                                """,
                                (
                                    now_epoch,
                                    best_cluster["mention_count"],
                                    json.dumps(best_cluster["source_ids"], ensure_ascii=False),
                                    best_cluster["max_reliability"],
                                    best_cluster["max_relevance"],
                                    best_cluster["is_bazaar_policy"],
                                    cluster_id,
                                ),
                            )
                        stats["merged_clusters"] += 1
                    else:
                        cur = conn.execute(
                            """
                            INSERT INTO news_clusters (
                                domain, canonical_title, canonical_body, tokens_json,
                                first_seen_epoch, last_seen_epoch, published_epoch,
                                mention_count, source_ids_json, max_reliability,
                                max_relevance, is_bazaar_policy, needs_analysis
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                            """,
                            (
                                eff_domain,
                                cand.title,
                                cand.body,
                                json.dumps(sorted(tokens), ensure_ascii=False),
                                now_epoch,
                                now_epoch,
                                pub_epoch,
                                1,
                                json.dumps([cand.source_id], ensure_ascii=False),
                                float(cand.reliability),
                                float(rel_score),
                                int(is_bazaar),
                            ),
                        )
                        cluster_id = int(cur.lastrowid)
                        recent_cache.insert(
                            0,
                            {
                                "cluster_id": cluster_id,
                                "domain": eff_domain,
                                "title": cand.title,
                                "body_len": len(cand.body),
                                "published_epoch": pub_epoch,
                                "tokens": tokens,
                                "concepts": concepts,
                                "source_ids": [cand.source_id],
                                "mention_count": 1,
                                "max_reliability": float(cand.reliability),
                                "max_relevance": float(rel_score),
                                "is_bazaar_policy": int(is_bazaar),
                                "needs_analysis": 1,
                            },
                        )
                        stats["new_clusters"] += 1
                    stats["kept_new"] += 1

                conn.execute(
                    """
                    INSERT INTO news_raw_items (
                        source_id, external_id, domain, source_type, tier, reliability,
                        language, url, title, body, published_epoch, fetched_epoch,
                        relevance_score, is_bazaar_policy, filter_status, filter_reason,
                        cluster_id, raw_meta_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cand.source_id,
                        cand.external_id,
                        eff_domain,
                        cand.source_type,
                        int(cand.tier),
                        float(cand.reliability),
                        cand.language,
                        cand.url,
                        cand.title,
                        cand.body,
                        pub_epoch,
                        now_epoch,
                        float(rel_score),
                        int(is_bazaar),
                        filter_status,
                        reason,
                        cluster_id,
                        json.dumps(cand.raw_meta, ensure_ascii=False),
                    ),
                )
                stats["inserted_new"] += 1
        return stats

    def get_budget_status(
        self,
        *,
        now_epoch: int,
        model_id: str | None = GEMINI_MODEL_ID,
    ) -> dict[str, Any]:
        """Return today's UTC and last-hour Gemini API call counts for a model."""

        utc_date = datetime.fromtimestamp(now_epoch, tz=timezone.utc).strftime("%Y-%m-%d")
        with self._connect() as conn:
            if model_id:
                daily_calls = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM news_api_usage WHERE utc_date = ? AND model_id = ?",
                        (utc_date, str(model_id)),
                    ).fetchone()[0]
                )
                hourly_calls = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM news_api_usage WHERE ts_epoch >= ? AND model_id = ?",
                        (now_epoch - 3600, str(model_id)),
                    ).fetchone()[0]
                )
                tokens_today = conn.execute(
                    """
                    SELECT COALESCE(SUM(prompt_tokens), 0),
                           COALESCE(SUM(candidates_tokens), 0),
                           COALESCE(SUM(thoughts_tokens), 0)
                    FROM news_api_usage WHERE utc_date = ? AND model_id = ?
                    """,
                    (utc_date, str(model_id)),
                ).fetchone()
            else:
                daily_calls = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM news_api_usage WHERE utc_date = ?",
                        (utc_date,),
                    ).fetchone()[0]
                )
                hourly_calls = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM news_api_usage WHERE ts_epoch >= ?",
                        (now_epoch - 3600,),
                    ).fetchone()[0]
                )
                tokens_today = conn.execute(
                    """
                    SELECT COALESCE(SUM(prompt_tokens), 0),
                           COALESCE(SUM(candidates_tokens), 0),
                           COALESCE(SUM(thoughts_tokens), 0)
                    FROM news_api_usage WHERE utc_date = ?
                    """,
                    (utc_date,),
                ).fetchone()
        return {
            "utc_date": utc_date,
            "model_id": str(model_id or "ALL"),
            "calls_today": daily_calls,
            "calls_last_hour": hourly_calls,
            "prompt_tokens_today": int(tokens_today[0] or 0),
            "candidates_tokens_today": int(tokens_today[1] or 0),
            "thoughts_tokens_today": int(tokens_today[2] or 0),
        }

    def expire_stale_pending_clusters(
        self,
        *,
        now_epoch: int,
        max_age_sec: int = DEFAULT_PENDING_MAX_AGE_SEC,
        bazaar_max_age_sec: int = BAZAAR_POLICY_PENDING_MAX_AGE_SEC,
    ) -> int:
        """Atomically drop un-analyzable stale backlog from the pending queue.

        A cluster is expired only when it has NO analysis row yet and its reference
        epoch (``published_epoch`` or ``first_seen_epoch``) is older than the normal
        (6h) window, or older than the wider bazaar-policy (12h) window.
        """

        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE news_clusters
                SET needs_analysis = 0
                WHERE needs_analysis = 1
                  AND NOT EXISTS (
                      SELECT 1 FROM news_analyses a
                      WHERE a.cluster_id = news_clusters.cluster_id
                  )
                  AND (
                      (
                          COALESCE(is_bazaar_policy, 0) = 0
                          AND COALESCE(NULLIF(published_epoch, 0), first_seen_epoch) < ?
                      )
                      OR (
                          COALESCE(is_bazaar_policy, 0) = 1
                          AND COALESCE(NULLIF(published_epoch, 0), first_seen_epoch) < ?
                      )
                  )
                """,
                (
                    int(now_epoch) - int(max_age_sec),
                    int(now_epoch) - int(bazaar_max_age_sec),
                ),
            )
        return int(cur.rowcount or 0)

    def fetch_pending_clusters(
        self,
        *,
        limit: int = DEFAULT_BATCH_SIZE,
        now_epoch: int,
        max_age_sec: int = DEFAULT_PENDING_MAX_AGE_SEC,
        gate_uncorroborated_tier2: bool = False,
    ) -> list[dict[str, Any]]:
        """Fetch top priority un-analyzed primary news clusters (6h freshness first)."""

        normal_cutoff = int(now_epoch) - int(max_age_sec)
        bazaar_cutoff = int(now_epoch) - max(
            int(max_age_sec), BAZAAR_POLICY_PENDING_MAX_AGE_SEC
        )
        fetch_lim = max(int(limit) * 4, 40) if gate_uncorroborated_tier2 else int(limit)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT cluster_id, domain, canonical_title, canonical_body,
                       first_seen_epoch, published_epoch, mention_count,
                       source_ids_json, max_reliability, max_relevance, is_bazaar_policy
                FROM news_clusters
                WHERE needs_analysis = 1
                  AND canonical_cluster_id IS NULL
                  AND (
                      published_epoch >= ?
                      OR (COALESCE(is_bazaar_policy, 0) = 1 AND published_epoch >= ?)
                  )
                ORDER BY is_bazaar_policy DESC, max_relevance DESC,
                         published_epoch DESC, mention_count DESC
                LIMIT ?
                """,
                (normal_cutoff, bazaar_cutoff, fetch_lim),
            ).fetchall()
        items = [dict(r) for r in rows]
        if gate_uncorroborated_tier2:
            items = [it for it in items if is_cluster_eligible_for_llm(it)]
        return items[: int(limit)]

    def fetch_recent_canonical_stories(
        self,
        *,
        now_epoch: int,
        window_sec: int = 24 * 3600,
        limit: int = 24,
    ) -> list[dict[str, Any]]:
        """Return recent unique non-noise analyzed stories for Gemini dedup memory."""

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT c.cluster_id, c.story_key, c.domain, c.published_epoch,
                       c.canonical_title, a.relevance, a.summary_fa
                FROM news_clusters c
                JOIN news_analyses a ON a.cluster_id = c.cluster_id
                WHERE c.canonical_cluster_id IS NULL
                  AND COALESCE(c.novelty, 'NEW_CATALYST') IN ('NEW_CATALYST', 'MATERIAL_UPDATE')
                  AND a.relevance != 'NOISE'
                  AND c.published_epoch >= ?
                  AND c.published_epoch <= ?
                ORDER BY CASE WHEN a.relevance = 'HIGH' THEN 0
                              WHEN a.relevance = 'MEDIUM' THEN 1
                              ELSE 2 END,
                         c.published_epoch DESC
                LIMIT ?
                """,
                (now_epoch - window_sec, now_epoch, int(limit)),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            story_key = str(r["story_key"] or "")
            title_s = str(r["canonical_title"] or "")
            item: dict[str, Any] = {
                "cluster_id": int(r["cluster_id"]),
                "story_key": story_key,
                "domain": str(r["domain"]),
                "relevance": str(r["relevance"]),
                "published_utc": _utc_iso(int(r["published_epoch"])),
                "title": title_s[:115],
            }
            # Keep `summary_fa` only when it adds dedup value: no story_key or a
            # very short title cannot describe the event on its own.
            if not story_key or len(title_s) < 25:
                item["summary_fa"] = str(r["summary_fa"] or "")[:100]
            out.append(item)
        return out

    def record_api_usage(
        self,
        *,
        now_epoch: int,
        cluster_count: int,
        prompt_tokens: int = 0,
        candidates_tokens: int = 0,
        thoughts_tokens: int = 0,
        latency_ms: int = 0,
        status: str,
        error_text: str = "",
        model_id: str = GEMINI_MODEL_ID,
    ) -> None:
        utc_date = datetime.fromtimestamp(now_epoch, tz=timezone.utc).strftime("%Y-%m-%d")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO news_api_usage (
                    ts_epoch, utc_date, model_id, cluster_count,
                    prompt_tokens, candidates_tokens, thoughts_tokens,
                    latency_ms, status, error_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_epoch,
                    utc_date,
                    str(model_id or GEMINI_MODEL_ID),
                    int(cluster_count),
                    int(prompt_tokens),
                    int(candidates_tokens),
                    int(thoughts_tokens),
                    int(latency_ms),
                    status,
                    error_text[:400],
                ),
            )

    def save_analyses(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        now_epoch: int,
        default_model_id: str = GEMINI_MODEL_ID,
    ) -> int:
        """Persist structured AI analyses and enqueue causal impact tracking."""

        saved = 0
        with self._connect() as conn:
            theme_stats = compute_theme_sensitivity_table(conn, as_of_epoch=now_epoch)
            for item in items:
                cluster_id = int(item.get("cluster_id", 0))
                if cluster_id <= 0:
                    continue
                cluster_row = conn.execute(
                    "SELECT domain, published_epoch, canonical_title, canonical_body, "
                    "is_bazaar_policy, source_ids_json, mention_count, max_reliability "
                    "FROM news_clusters WHERE cluster_id = ?",
                    (cluster_id,),
                ).fetchone()
                if cluster_row is None:
                    continue

                relevance = str(item.get("relevance") or "LOW").upper()
                if relevance not in ("HIGH", "MEDIUM", "LOW", "NOISE"):
                    relevance = "LOW"
                raw_story_key = str(item.get("story_key") or "").strip().lower()
                story_key = re.sub(r"[^a-z0-9_]+", "_", raw_story_key).strip("_")[:64]
                novelty = str(item.get("novelty") or "NEW_CATALYST").strip().upper()
                if novelty not in (
                    "NEW_CATALYST",
                    "MATERIAL_UPDATE",
                    "DUPLICATE_REHASH",
                    "PRICE_RECAP_ONLY",
                ):
                    novelty = "NEW_CATALYST"
                dup_raw = item.get("duplicate_of_cluster_id")
                try:
                    dup_cid = int(dup_raw) if dup_raw not in (None, "", 0, "0") else 0
                except (TypeError, ValueError):
                    dup_cid = 0
                if dup_cid == cluster_id:
                    dup_cid = 0

                pub_epoch = int(cluster_row["published_epoch"])
                canonical_id: int | None = None
                if dup_cid > 0:
                    target_row = conn.execute(
                        "SELECT cluster_id, canonical_cluster_id FROM news_clusters WHERE cluster_id = ?",
                        (dup_cid,),
                    ).fetchone()
                    if target_row is not None:
                        root_id = int(target_row["canonical_cluster_id"] or target_row["cluster_id"])
                        if root_id != cluster_id:
                            canonical_id = root_id
                            if novelty == "NEW_CATALYST":
                                novelty = "DUPLICATE_REHASH"

                if canonical_id is None and story_key and novelty != "MATERIAL_UPDATE":
                    prior_row = conn.execute(
                        """
                        SELECT cluster_id
                        FROM news_clusters
                        WHERE story_key = ?
                          AND cluster_id != ?
                          AND canonical_cluster_id IS NULL
                          AND published_epoch >= ?
                          AND published_epoch <= ?
                        ORDER BY published_epoch ASC, cluster_id ASC
                        LIMIT 1
                        """,
                        (story_key, cluster_id, pub_epoch - 24 * 3600, pub_epoch + 3600),
                    ).fetchone()
                    if prior_row is not None:
                        canonical_id = int(prior_row["cluster_id"])
                        novelty = "DUPLICATE_REHASH"

                is_duplicate_or_recap = (
                    canonical_id is not None
                    or novelty in ("DUPLICATE_REHASH", "PRICE_RECAP_ONLY")
                )
                if is_duplicate_or_recap and relevance == "HIGH":
                    relevance = "LOW"

                if canonical_id is not None:
                    cur_src_row = conn.execute(
                        "SELECT source_ids_json, mention_count FROM news_clusters WHERE cluster_id = ?",
                        (cluster_id,),
                    ).fetchone()
                    pri_src_row = conn.execute(
                        "SELECT source_ids_json, mention_count FROM news_clusters WHERE cluster_id = ?",
                        (canonical_id,),
                    ).fetchone()
                    if cur_src_row is not None and pri_src_row is not None:
                        try:
                            cur_srcs = list(json.loads(str(cur_src_row["source_ids_json"] or "[]")))
                        except json.JSONDecodeError:
                            cur_srcs = []
                        try:
                            pri_srcs = list(json.loads(str(pri_src_row["source_ids_json"] or "[]")))
                        except json.JSONDecodeError:
                            pri_srcs = []
                        for s in cur_srcs:
                            if s not in pri_srcs:
                                pri_srcs.append(s)
                        new_mentions = int(pri_src_row["mention_count"] or 1) + max(
                            1, int(cur_src_row["mention_count"] or 1)
                        )
                        conn.execute(
                            """
                            UPDATE news_clusters
                            SET source_ids_json = ?, mention_count = ?
                            WHERE cluster_id = ?
                            """,
                            (json.dumps(pri_srcs, ensure_ascii=False), new_mentions, canonical_id),
                        )

                category = str(item.get("category") or "OTHER").upper()
                horizon = str(item.get("horizon") or "INTRADAY").upper()
                xau_dir = str(item.get("xau_direction") or "NEUTRAL").upper()
                fx_dir = str(item.get("iran_fx_direction") or "NEUTRAL").upper()
                abs_dir = str(item.get("abshodeh_direction") or "NEUTRAL").upper()
                imp_mag = _clip(_safe_float(item.get("impact_magnitude"), 0.0), 0.0, 1.0)
                vol_risk = _clip(_safe_float(item.get("volatility_risk"), 0.0), 0.0, 1.0)
                conf = _clip(_safe_float(item.get("confidence"), 0.5), 0.0, 1.0)
                p_up = _clip(_safe_float(item.get("prob_up"), -1.0), 0.0, 1.0) if item.get("prob_up") is not None else None
                p_dn = _clip(_safe_float(item.get("prob_down"), -1.0), 0.0, 1.0) if item.get("prob_down") is not None else None
                p_rg = _clip(_safe_float(item.get("prob_range"), -1.0), 0.0, 1.0) if item.get("prob_range") is not None else None
                if p_up is not None and p_dn is not None and p_rg is not None and (p_up + p_dn + p_rg) > 0.05:
                    tot_p = p_up + p_dn + p_rg
                    prob_up, prob_down, prob_range = round(p_up / tot_p, 3), round(p_dn / tot_p, 3), round(p_rg / tot_p, 3)
                else:
                    primary_dir = xau_dir if str(cluster_row["domain"]) == "GLOBAL" else abs_dir
                    if primary_dir == "BULLISH":
                        prob_up = round(_clip(0.45 + 0.35 * conf * imp_mag, 0.45, 0.85), 3)
                        prob_range = round((1.0 - prob_up) * 0.72, 3)
                        prob_down = round(max(0.0, 1.0 - prob_up - prob_range), 3)
                    elif primary_dir == "BEARISH":
                        prob_down = round(_clip(0.45 + 0.35 * conf * imp_mag, 0.45, 0.85), 3)
                        prob_range = round((1.0 - prob_down) * 0.72, 3)
                        prob_up = round(max(0.0, 1.0 - prob_down - prob_range), 3)
                    else:
                        prob_up, prob_down, prob_range = 0.25, 0.25, 0.50
                bazaar_note = str(item.get("bazaar_status_note_fa") or "")[:160]
                summary_fa = str(item.get("summary_fa") or "")[:360]
                headline_fa = str(item.get("headline_fa") or "")[:240]
                news_detail_fa = str(item.get("news_detail_fa") or "")[:750]
                why_important_fa = str(item.get("why_important_fa") or "")[:480]
                gemini_analysis_fa = str(item.get("gemini_analysis_fa") or "")[:750]
                raw_tg_worthy = item.get("telegram_worthy")
                if is_duplicate_or_recap or relevance != "HIGH":
                    tg_worthy = 0
                elif raw_tg_worthy is None:
                    # Backward compatibility for mock items omitting new field
                    tg_worthy = 1
                else:
                    tg_worthy = 1 if bool(raw_tg_worthy) else 0

                raw_theme = str(item.get("event_theme") or "").strip().upper()
                if raw_theme in EVENT_THEMES and raw_theme != "OTHER_THEME":
                    event_theme = raw_theme
                else:
                    event_theme = infer_event_theme(
                        str(cluster_row["canonical_title"] or ""),
                        str(cluster_row["canonical_body"] or ""),
                        category,
                    )

                raw_esc = str(item.get("escalation_level") or "").strip().upper()
                if raw_esc in ("ROUTINE_IN_REGIME", "REGIME_SHIFT", "DE_ESCALATION_SHIFT"):
                    escalation_level = raw_esc
                else:
                    escalation_level = (
                        "REGIME_SHIFT"
                        if (relevance == "HIGH" and imp_mag >= 0.80 and not is_duplicate_or_recap)
                        else "ROUTINE_IN_REGIME"
                    )

                if item.get("market_surprise_score") is not None:
                    surprise_score = round(
                        _clip(_safe_float(item.get("market_surprise_score"), imp_mag), 0.0, 1.0),
                        3,
                    )
                else:
                    surprise_score = round(imp_mag, 3)

                theme_sens = float(
                    (theme_stats.get(event_theme) or {}).get("market_sensitivity", 0.85)
                )
                eff_sens = (
                    max(theme_sens, 0.85)
                    if escalation_level in ("REGIME_SHIFT", "DE_ESCALATION_SHIFT")
                    else theme_sens
                )
                effective_impact = round(_clip(imp_mag * eff_sens, 0.0, 1.0), 3)

                # Phase 0A: 4-tier action ladder + initial 5-stage scores (age=0).
                event_status = classify_event_status(
                    str(cluster_row["canonical_title"] or ""),
                    str(cluster_row["canonical_body"] or ""),
                    raw_status=str(item.get("event_status") or ""),
                )
                action_ladder = classify_action_ladder(
                    str(cluster_row["canonical_title"] or ""),
                    str(cluster_row["canonical_body"] or ""),
                    category=category,
                    escalation_level=escalation_level,
                    is_bazaar_policy=bool(cluster_row["is_bazaar_policy"]),
                    raw_ladder=str(item.get("action_ladder") or ""),
                    event_status=event_status,
                )
                cluster_source_ids: list[str] = []
                try:
                    parsed_sources = json.loads(
                        str(cluster_row["source_ids_json"] or "[]")
                    )
                except (json.JSONDecodeError, TypeError):
                    parsed_sources = []
                if isinstance(parsed_sources, list):
                    cluster_source_ids = [str(s) for s in parsed_sources if s]
                five_stage = compute_five_stage_cluster_scores(
                    title=str(cluster_row["canonical_title"] or ""),
                    body=str(cluster_row["canonical_body"] or ""),
                    domain=str(cluster_row["domain"] or "GLOBAL"),
                    category=category,
                    event_theme=event_theme,
                    escalation_level=escalation_level,
                    action_ladder=action_ladder,
                    xau_direction=xau_dir,
                    iran_fx_direction=fx_dir,
                    abshodeh_direction=abs_dir,
                    impact_magnitude=imp_mag,
                    novelty=novelty,
                    source_ids=cluster_source_ids,
                    mention_count=int(cluster_row["mention_count"] or 1),
                    max_reliability=_safe_float(cluster_row["max_reliability"], 0.0),
                    is_bazaar_policy=bool(cluster_row["is_bazaar_policy"]),
                    theme_stat=theme_stats.get(event_theme),
                    tape_status="",
                    age_sec=0.0,
                    event_status=event_status,
                )
                action_ladder = str(five_stage["action_ladder"])
                xau_effective_score = float(five_stage["xau_effective_score"])
                herat_effective_score = float(five_stage["herat_effective_score"])

                conn.execute(
                    """
                    INSERT OR REPLACE INTO news_analyses (
                        cluster_id, analyzed_epoch, model_id, relevance, category,
                        horizon, xau_direction, iran_fx_direction, abshodeh_direction,
                        impact_magnitude, volatility_risk, confidence,
                        prob_up, prob_down, prob_range,
                        bazaar_status_note_fa, summary_fa,
                        headline_fa, news_detail_fa, why_important_fa,
                        gemini_analysis_fa, telegram_worthy,
                        event_theme, escalation_level,
                        market_surprise_score, effective_impact,
                        action_ladder, xau_effective_score, herat_effective_score,
                        event_status,
                        raw_response_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cluster_id,
                        now_epoch,
                        str(
                            item.get("_model_id")
                            or default_model_id
                            or GEMINI_MODEL_ID
                        ),
                        relevance,
                        category,
                        horizon,
                        xau_dir,
                        fx_dir,
                        abs_dir,
                        imp_mag,
                        vol_risk,
                        conf,
                        prob_up,
                        prob_down,
                        prob_range,
                        bazaar_note,
                        summary_fa,
                        headline_fa,
                        news_detail_fa,
                        why_important_fa,
                        gemini_analysis_fa,
                        tg_worthy,
                        event_theme,
                        escalation_level,
                        surprise_score,
                        effective_impact,
                        action_ladder,
                        xau_effective_score,
                        herat_effective_score,
                        event_status,
                        json.dumps(dict(item), ensure_ascii=False),
                    ),
                )
                conn.execute(
                    """
                    UPDATE news_clusters
                    SET needs_analysis = 0,
                        analyzed_epoch = ?,
                        story_key = COALESCE(NULLIF(?, ''), story_key),
                        novelty = ?,
                        canonical_cluster_id = ?
                    WHERE cluster_id = ?
                    """,
                    (now_epoch, story_key, novelty, canonical_id, cluster_id),
                )

                if relevance != "NOISE" and not is_duplicate_or_recap:
                    domain = str(cluster_row["domain"])
                    pred_by_symbol = {
                        "XAUUSD": xau_dir,
                        "USDT_IRT": fx_dir,
                        "HERAT_PAPER_TOMORROW": fx_dir,
                        "ABSHODEH_PAPER_TOMORROW": abs_dir,
                    }
                    for sym in IMPACT_SYMBOLS:
                        pred_dir = pred_by_symbol.get(sym, "NEUTRAL")
                        for h_sec, h_label in IMPACT_HORIZONS:
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO news_market_impacts (
                                    cluster_id, domain, symbol, horizon_sec, horizon_label,
                                    published_epoch, target_epoch, actual_outcome,
                                    ai_predicted_direction
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
                                """,
                                (
                                    cluster_id,
                                    domain,
                                    sym,
                                    h_sec,
                                    h_label,
                                    pub_epoch,
                                    pub_epoch + h_sec,
                                    pred_dir,
                                ),
                            )
                saved += 1
        return saved

    def record_run(
        self,
        *,
        now_epoch: int,
        status: str,
        fetched_count: int,
        kept_count: int,
        new_clusters: int,
        analyzed_count: int,
        settled_count: int,
        source_health: Sequence[Mapping[str, Any]],
        duration_ms: int,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO news_runs (
                    ts_epoch, status, fetched_count, kept_count, new_clusters,
                    analyzed_count, settled_count, source_health_json, duration_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_epoch,
                    status,
                    int(fetched_count),
                    int(kept_count),
                    int(new_clusters),
                    int(analyzed_count),
                    int(settled_count),
                    json.dumps(list(source_health), ensure_ascii=False),
                    int(duration_ms),
                ),
            )


def _gemini_response_schema() -> dict[str, Any]:
    return {
        "type": "OBJECT",
        "properties": {
            "items": {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "cluster_id": {"type": "INTEGER"},
                        "relevance": {
                            "type": "STRING",
                            "enum": ["HIGH", "MEDIUM", "LOW", "NOISE"],
                        },
                        "story_key": {"type": "STRING"},
                        "novelty": {
                            "type": "STRING",
                            "enum": [
                                "NEW_CATALYST",
                                "MATERIAL_UPDATE",
                                "DUPLICATE_REHASH",
                                "PRICE_RECAP_ONLY",
                            ],
                        },
                        "duplicate_of_cluster_id": {"type": "INTEGER"},
                        "category": {
                            "type": "STRING",
                            "enum": [
                                "FED_MACRO",
                                "EQUITY_MARKETS",
                                "METALS_EXCHANGE",
                                "ENERGY_COMMODITIES",
                                "GEOPOLITICS",
                                "GOLD_FLOW",
                                "IRAN_FX_POLICY",
                                "IRAN_GOLD_BAZAAR",
                                "OTHER",
                            ],
                        },
                        "horizon": {
                            "type": "STRING",
                            "enum": ["IMMEDIATE", "INTRADAY", "MULTIDAY"],
                        },
                        "xau_direction": {
                            "type": "STRING",
                            "enum": ["BULLISH", "BEARISH", "NEUTRAL", "UNCERTAIN"],
                        },
                        "iran_fx_direction": {
                            "type": "STRING",
                            "enum": ["BULLISH", "BEARISH", "NEUTRAL", "UNCERTAIN"],
                        },
                        "abshodeh_direction": {
                            "type": "STRING",
                            "enum": ["BULLISH", "BEARISH", "NEUTRAL", "UNCERTAIN"],
                        },
                        "impact_magnitude": {"type": "NUMBER"},
                        "volatility_risk": {"type": "NUMBER"},
                        "confidence": {"type": "NUMBER"},
                        "prob_up": {"type": "NUMBER"},
                        "prob_down": {"type": "NUMBER"},
                        "prob_range": {"type": "NUMBER"},
                        "bazaar_status_note_fa": {"type": "STRING"},
                        "summary_fa": {"type": "STRING"},
                        "headline_fa": {"type": "STRING"},
                        "news_detail_fa": {"type": "STRING"},
                        "why_important_fa": {"type": "STRING"},
                        "gemini_analysis_fa": {"type": "STRING"},
                        "telegram_worthy": {"type": "BOOLEAN"},
                        "event_theme": {
                            "type": "STRING",
                            "enum": list(EVENT_THEMES),
                        },
                        "escalation_level": {
                            "type": "STRING",
                            "enum": [
                                "ROUTINE_IN_REGIME",
                                "REGIME_SHIFT",
                                "DE_ESCALATION_SHIFT",
                            ],
                        },
                        "market_surprise_score": {"type": "NUMBER"},
                        "action_ladder": {
                            "type": "STRING",
                            "enum": list(ACTION_LADDER_ORDER),
                        },
                        "event_status": {
                            "type": "STRING",
                            "enum": list(EVENT_STATUS_VALUES),
                        },
                    },
                    "required": [
                        "cluster_id",
                        "relevance",
                        "story_key",
                        "novelty",
                        "duplicate_of_cluster_id",
                        "category",
                        "horizon",
                        "xau_direction",
                        "iran_fx_direction",
                        "abshodeh_direction",
                        "impact_magnitude",
                        "volatility_risk",
                        "confidence",
                        "prob_up",
                        "prob_down",
                        "prob_range",
                        "bazaar_status_note_fa",
                        "summary_fa",
                        "headline_fa",
                        "news_detail_fa",
                        "why_important_fa",
                        "gemini_analysis_fa",
                        "telegram_worthy",
                        "event_theme",
                        "escalation_level",
                        "market_surprise_score",
                    ],
                },
            }
        },
        "required": ["items"],
    }


def _build_news_batch_prompt_payload(
    clusters: Sequence[Mapping[str, Any]],
    *,
    recent_stories: Sequence[Mapping[str, Any]] | None = None,
    regime_memory: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """Shared system + user prompt for every news batch analyzer.

    Both the Gemini escalation path and the DeepSeek Tier-1 screener call this
    helper so prompt building and schema constraints are never duplicated.
    """

    compact_items = []
    for cl in clusters:
        try:
            srcs = json.loads(str(cl.get("source_ids_json") or "[]"))
        except json.JSONDecodeError:
            srcs = []
        mentions = int(cl.get("mention_count") or 1)
        is_bazaar = bool(cl.get("is_bazaar_policy"))
        # Give high-signal items more context, keep low-signal items lean.
        body_limit = (
            900
            if (is_bazaar or mentions >= 2 or float(cl.get("max_relevance") or 0.0) >= 0.72)
            else 550
        )
        item_dict: dict[str, Any] = {
            "cluster_id": int(cl["cluster_id"]),
            "domain": str(cl["domain"]),
            "published_utc": _utc_iso(int(cl["published_epoch"])),
            "sources": srcs[:3],
            "title": str(cl["canonical_title"])[:220],
            "text": str(cl["canonical_body"])[:body_limit],
        }
        if mentions >= 2:
            item_dict["mentions"] = mentions
        if is_bazaar:
            item_dict["is_bazaar_policy"] = True
        compact_items.append(item_dict)

    system_prompt = (
        "You are a quantitative financial & geopolitical risk analyst covering "
        "(1) Global XAUUSD Spot Gold and all major market-moving economies and exchanges:\n"
        "  - Major Economies & Central Banks: US (Fed/FOMC/CPI/PCE/NFP/Yields/DXY), Japan (BoJ/Ueda/Yen/JGB/Carry Trade/Intervention), "
        "Eurozone (ECB/Lagarde/Bunds), UK (BoE/Bailey), China (PBOC/Gold Reserves/Yuan/Stimulus), Switzerland (SNB), Canada (BoC), Australia (RBA);\n"
        "  - Capital / Equity Exchanges (`EQUITY_MARKETS`): S&P 500, Nasdaq, Dow Jones, Nikkei 225, DAX, FTSE 100, Hang Seng, CSI 300, VIX spikes, cross-asset risk-on/risk-off;\n"
        "  - Metals Exchanges (`METALS_EXCHANGE`): COMEX, LBMA, LME (copper/industrial metals), Shanghai Gold Exchange (SGE/SHFE), bullion ETF flows (GLD), silver, platinum, vault/margin shocks;\n"
        "  - Energy Exchanges (`ENERGY_COMMODITIES`): Brent, WTI, NYMEX, Natural Gas/LNG, OPEC+, EIA/IEA inventories & supply shocks (direct inflation/yields channel into Gold);\n"
        "  - Unscheduled geopolitical shocks; AND\n"
        "(2) Iran FX (Herat/Tether USD/IRR) and Tehran Abshodeh Gold Bazaar (including physical market closures, "
        "CBI policy, sanctions/talks, and Middle East escalation).\n"
        "Classify each news item conservatively for short-term market impact AND deduplicate "
        "stories against `recent_stories` and earlier items in `news_items`.\n"
        "Strict Filtering & Telegram Worthiness Rules:\n"
        "- Assign a concise snake_case `story_key` (e.g. `fed_dec_2026_hike_25bps`, `boj_dec_2026_rate_decision`, `hormuz_tanker_fire`) "
        "identifying the core underlying real-world event.\n"
        "- If an item reports the SAME event/announcement already in `recent_stories` or earlier in `news_items` "
        "(including translations between English & Persian or a different media outlet): set "
        "`novelty='DUPLICATE_REHASH'`, `duplicate_of_cluster_id=<existing cluster_id>`, `relevance='LOW'`, `telegram_worthy=false`.\n"
        "- If an item only summarizes minor daily stock ticks, single-company micro noise, or vague analyst chatter: "
        "set `novelty='PRICE_RECAP_ONLY'`, `duplicate_of_cluster_id` (matching cluster_id or 0), `relevance='LOW'` or `'NOISE'`, `telegram_worthy=false`.\n"
        "- Reserve `relevance='HIGH'` AND `telegram_worthy=true` for genuinely market-moving Tier-1 catalysts across the 4 global pillars & Iran:\n"
        "  * Global Central Banks & Macro (`FED_MACRO`): Actual Central Bank rate decisions/surprises/Chair-Governor press-conference pivots/credible intervention or policy leaks (`FOMC`, `ECB`, `BoJ`, `BoE`, `PBOC`, `SNB`, `BoC`), and Tier-1 macro releases/surprises (`CPI`, `PCE`, `NFP`, `GDP`).\n"
        "  * Global Capital Exchanges (`EQUITY_MARKETS`): Broad index regime shocks (S&P/Nasdaq/Nikkei/DAX/FTSE/Hang Seng/CSI 300 >= ~1.5% index move, sovereign bond/yield shocks, VIX/circuit-breaker/liquidity stress).\n"
        "  * Global Metals Exchanges (`METALS_EXCHANGE`): COMEX/LBMA/LME/Shanghai Gold Exchange margin/vault/supply shocks, major silver/copper/gold breakout catalysts, large central-bank/ETF bullion flows.\n"
        "  * Global Energy Exchanges (`ENERGY_COMMODITIES`): Major Brent/WTI/natural-gas shocks, OPEC+ quota surprises, EIA inventory shocks, refinery/Hormuz/pipeline supply disruptions affecting inflation & Gold.\n"
        "  * Geopolitics & Iran: Verified kinetic strikes/ceasefires/Hormuz disruptions, major tariff/sovereign shocks, Tehran Gold Bazaar closures, CBI FX/gold decrees.\n"
        "- Mark `telegram_worthy=false` for routine pre-event previews ('در آستانه تصمیم', 'markets await'), single-company earnings fluff, routine rhetoric without concrete impact, and all rehashes/recaps.\n"
        "- Calendar Anticipation & Pre-Event Scenario Rule (CRITICAL FOR UPCOMING EVENTS):\n"
        "  * Inspect `market_regime_memory.upcoming_macro_radar` (`WATCH_72H`, `BUILDUP_24H`, `IMMINENT_6H`, `CRITICAL_1H`).\n"
        "  * When an article discusses consensus odds, hawkish/dovish leaks, rate expectations, yen/JGB carry-trade risk, "
        "or FX intervention warnings ahead of an approaching Tier-1 event (such as BoJ or FOMC), treat it as actionable "
        "for XAU prediction scenarios rather than discarding it: set `relevance='MEDIUM'` (or `'HIGH'` for credible central-bank leaks "
        "or intervention alerts), keep `telegram_worthy=false` for routine previews, set `action_ladder='L2_SIGNAL_TALKS'`, "
        "assign a realistic directional `xau_direction` + `impact_magnitude` + `prob_up/prob_down/prob_range`, and outline the "
        "upside/downside outcome scenarios in `why_important_fa` and `gemini_analysis_fa`.\n"
        "- Use `novelty='MATERIAL_UPDATE'` ONLY for a genuinely new market-moving twist (e.g. Chair dovish presser shifting direction after hike).\n"
        "- Tehran gold market closure/holiday or supply restriction raises uncertainty and often "
        "adds local premium or widens spreads (reflect in abshodeh_direction and volatility_risk).\n"
        "- Non-market fluff -> relevance=NOISE, telegram_worthy=false, magnitude=0, prob_up=0, prob_down=0, prob_range=1.\n"
        "- Regime Habituation & Market Surprise Rules (CRITICAL):\n"
        "  * Inspect `market_regime_memory.habituated_themes`. Markets grow numb to repeated regional tension themes "
        "(e.g. routine Houthi attacks, minor Hormuz tanker incidents, verbal US-Iran threats).\n"
        "  * Classify `event_theme` cleanly and choose `escalation_level`:\n"
        "    - `ROUTINE_IN_REGIME`: continuation of an ongoing multi-month pattern in a habituated theme without crossing a new threshold.\n"
        "    - `REGIME_SHIFT`: breaks a new qualitative threshold (e.g. full Hormuz blockade, direct strike on sovereign capital/oil/nuclear core hub, Tehran Gold Bazaar closure, surprise FOMC/CBI shift).\n"
        "    - `DE_ESCALATION_SHIFT`: verified ceasefire, nuclear breakthrough, or unexpected peace easing.\n"
        "  * Estimate `market_surprise_score` (0.0-1.0) separately from intrinsic event severity (`impact_magnitude`): "
        "for a `ROUTINE_IN_REGIME` event inside a habituated theme, keep `market_surprise_score <= 0.45` and set `telegram_worthy=false` "
        "(and note explicitly in `gemini_analysis_fa` that in the current regime markets tend to treat routine incidents of this type as priced-in unless wider escalation occurs).\n"
        "  * Set `telegram_worthy=true` ONLY for `REGIME_SHIFT`/`DE_ESCALATION_SHIFT`, Tehran Gold Bazaar / CBI policy decrees, FOMC/US Tier-1 macro surprises, or non-habituated high-surprise shocks.\n"
        "- Estimate prob_up, prob_down, prob_range (summing to 1.0) for the primary market "
        "(XAUUSD for GLOBAL domain; Abshodeh/Iran FX for IRAN domain).\n"
        "- Action Ladder Rules (structural, non-negotiable):\n"
        "  * Classify every item with `action_ladder` on the 4-tier ladder:\n"
        "    - `L1_RHETORIC`: verbal threats, warnings, analyst opinions, speculation, routine commentary.\n"
        "    - `L2_SIGNAL_TALKS`: diplomatic talks, official guidance, draft proposals, pre-event expectations.\n"
        "    - `L3_POLICY_ACTION`: confirmed macro data (CPI/NFP/PCE/GDP), FOMC/ECB/BoJ/BoE rate decisions, "
        "official CBI FX decrees/coin-bar auctions, formal sanctions/tariffs.\n"
        "    - `L4_KINETIC_CLOSURE`: verified military/kinetic strikes, Hormuz blockade, abrupt Tehran/Herat "
        "bazaar closure, emergency sovereign crisis.\n"
        "  * NEVER label unexecuted rhetoric, threats, or speculation as `L4_KINETIC_CLOSURE`; verified "
        "physical execution is required. Default to `L1_RHETORIC`/`L2_SIGNAL_TALKS` when unsure.\n"
        "  * Iran domestic bazaar/CBI policy drives the Herat/Iran FX channel only (never global XAU); "
        "pure US macro (CPI/FOMC) drives global XAU only; direct Middle-East kinetic escalation drives both.\n"
        "- Event Status Rules (structural, non-negotiable):\n"
        "  * `event_status='OCCURRED'`: the event verifiably happened (reported execution, official release).\n"
        "  * `event_status='SPECULATION'`: only analyst commentary, rumors, threats, warnings, or conditional scenarios.\n"
        "  * `event_status='DENIED'`: the report was explicitly denied/debunked/retracted (e.g. تکذیب شد, 'denied').\n"
        "  * `event_status='CANCELLED'`: the announced action was cancelled/postponed/rolled back (e.g. لغو شد).\n"
        "  * `event_status='CORRECTED'`: the original report was formally corrected/revised (e.g. اصلاحیه).\n"
        "  * A DENIED or CANCELLED item must use `action_ladder='L1_RHETORIC'` (never `L4_KINETIC_CLOSURE`), "
        "`relevance='LOW'`/`'NOISE'`, and `telegram_worthy=false`.\n"
        "- Do not fabricate numbers or prices; return strict JSON matching the schema.\n"
        "Persian Writing Quality Rules:\n"
        "- For HIGH and MEDIUM items: write natural, complete journalistic Persian:\n"
        "  * `headline_fa`: crisp Persian news headline (8-16 words).\n"
        "  * `news_detail_fa`: 2-3 complete sentences with full details, key numbers, actors, and concrete context (NOT overly terse).\n"
        "  * `why_important_fa`: 1-2 clear sentences explaining WHY this catalyst matters for global Gold (XAUUSD), Herat/Tether USD, or Tehran Abshodeh.\n"
        "  * `gemini_analysis_fa`: 2-3 insightful sentences giving Gemini's analytical read on market transmission channels, priced-in/habituation risks, and near/medium-term scenario outlook.\n"
        "  * `summary_fa`: 1 concise sentence for compact dashboard table.\n"
        "- For LOW/DUPLICATE_REHASH/PRICE_RECAP_ONLY items: keep detail/why/analysis brief (1 short phrase or empty); for NOISE set them to ''."
    )
    user_payload = json.dumps(
        {
            "market_regime_memory": dict(regime_memory or {}),
            "recent_stories": list(recent_stories or []),
            "news_items": compact_items,
        },
        ensure_ascii=False,
    )
    return system_prompt, user_payload


def _call_gemini_batch(
    clusters: Sequence[Mapping[str, Any]],
    *,
    api_key: str,
    recent_stories: Sequence[Mapping[str, Any]] | None = None,
    regime_memory: Mapping[str, Any] | None = None,
    timeout_sec: int = DEFAULT_GEMINI_TIMEOUT_SEC,
) -> tuple[list[dict[str, Any]], dict[str, int], str | None]:
    """Call Gemini 4 Helium once for up to `DEFAULT_BATCH_SIZE` news clusters."""

    if not api_key:
        return [], {}, "missing_api_key"
    if not clusters:
        return [], {}, None

    system_prompt, user_payload = _build_news_batch_prompt_payload(
        clusters, recent_stories=recent_stories, regime_memory=regime_memory
    )

    body = json.dumps(
        {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_payload}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": _gemini_response_schema(),
                "maxOutputTokens": 8192,
                "thinkingConfig": {"thinkingLevel": "low"},
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")

    req = urllib.request.Request(
        GEMINI_ENDPOINT,
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            resp_raw = resp.read(2_000_000)
        parsed_resp = json.loads(resp_raw.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read(400).decode("utf-8", errors="replace")
        except OSError:
            pass
        return [], {}, f"HTTP_{exc.code}: {err_body[:200]}"
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return [], {}, f"{type(exc).__name__}: {str(exc)[:180]}"

    usage_meta = parsed_resp.get("usageMetadata") or {}
    tokens = {
        "prompt_tokens": int(usage_meta.get("promptTokenCount") or 0),
        "candidates_tokens": int(usage_meta.get("candidatesTokenCount") or 0),
        "thoughts_tokens": int(usage_meta.get("thoughtsTokenCount") or 0),
    }

    candidates = parsed_resp.get("candidates") or []
    if not candidates:
        return [], tokens, "empty_candidates"
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text_out = ""
    for p in parts:
        if isinstance(p, dict) and p.get("text"):
            text_out += str(p["text"])
    if not text_out.strip():
        return [], tokens, "empty_text"
    try:
        decoded = json.loads(text_out)
    except json.JSONDecodeError as exc:
        return [], tokens, f"json_decode_error: {str(exc)[:120]}"

    items = decoded.get("items")
    if not isinstance(items, list):
        return [], tokens, "missing_items_array"
    return [x for x in items if isinstance(x, dict)], tokens, None


def analyze_pending_clusters_with_gemini(
    store: NewsIntelStore,
    *,
    now_epoch: int,
    api_key: str,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_calls_per_cycle: int = DEFAULT_MAX_CALLS_PER_CYCLE,
    daily_call_cap: int = DEFAULT_DAILY_CALL_CAP,
    hourly_call_cap: int = DEFAULT_HOURLY_CALL_CAP,
    coalesce: bool = True,
    min_batch_nonurgent: int = DEFAULT_BATCH_MIN_NONURGENT,
    min_batch_wait_sec: int = DEFAULT_BATCH_MAX_WAIT_SEC,
    expire_stale: bool = True,
    pending_max_age_sec: int = DEFAULT_PENDING_MAX_AGE_SEC,
    gate_uncorroborated_tier2: bool = False,
    radar_events: Sequence[Mapping[str, Any]] = (),
    call_fn=_call_gemini_batch,
) -> dict[str, Any]:
    """Analyze pending clusters with Gemini 4 Helium within strict budget & batching."""

    summary: dict[str, Any] = {
        "calls": 0,
        "analyzed": 0,
        "expired_stale": 0,
        "status": "SKIPPED_NO_PENDING",
    }
    if not api_key:
        summary["status"] = "NO_API_KEY"
        return summary

    if expire_stale:
        expired_stale = store.expire_stale_pending_clusters(
            now_epoch=now_epoch, max_age_sec=pending_max_age_sec
        )
        summary["expired_stale"] = int(expired_stale)
    else:
        summary["expired_stale"] = 0

    accepts_recent = False
    accepts_regime = False
    try:
        sig_params = inspect.signature(call_fn).parameters
        accepts_recent = call_fn is _call_gemini_batch or "recent_stories" in sig_params
        accepts_regime = call_fn is _call_gemini_batch or "regime_memory" in sig_params
    except (TypeError, ValueError):
        accepts_recent = False
        accepts_regime = False

    for _ in range(max_calls_per_cycle):
        budget = store.get_budget_status(now_epoch=now_epoch)
        if budget["calls_today"] >= daily_call_cap:
            summary["status"] = "DAILY_CAP_REACHED"
            break
        if budget["calls_last_hour"] >= hourly_call_cap:
            summary["status"] = "HOURLY_CAP_REACHED"
            break

        pending = store.fetch_pending_clusters(
            limit=batch_size,
            now_epoch=now_epoch,
            max_age_sec=pending_max_age_sec,
            gate_uncorroborated_tier2=gate_uncorroborated_tier2,
        )
        if not pending:
            if summary["calls"] == 0:
                summary["status"] = "NO_PENDING"
            break

        if coalesce and summary["calls"] == 0:
            has_urgent = any(
                bool(p.get("is_bazaar_policy"))
                or float(p.get("max_relevance") or 0.0) >= 0.72
                or float(p.get("max_reliability") or 0.0) >= 0.94
                or int(p.get("mention_count") or 1) >= 2
                for p in pending
            )
            oldest_first_seen = min(
                int(p.get("first_seen_epoch") or p.get("published_epoch") or now_epoch)
                for p in pending
            )
            waited_long_enough = (now_epoch - oldest_first_seen) >= int(min_batch_wait_sec)
            if not has_urgent and len(pending) < int(min_batch_nonurgent) and not waited_long_enough:
                summary["status"] = "BATCHING_WAIT"
                break

        t0 = time.monotonic()
        call_kwargs: dict[str, Any] = {"api_key": api_key}
        if accepts_recent:
            call_kwargs["recent_stories"] = store.fetch_recent_canonical_stories(
                now_epoch=now_epoch
            )
        if accepts_regime:
            call_kwargs["regime_memory"] = build_regime_memory_for_prompt(
                store, now_epoch=now_epoch, radar_events=radar_events
            )
        items, tokens, err = call_fn(pending, **call_kwargs)
        latency_ms = int((time.monotonic() - t0) * 1000)
        summary["calls"] += 1

        if err is not None:
            store.record_api_usage(
                now_epoch=now_epoch,
                cluster_count=len(pending),
                prompt_tokens=int(tokens.get("prompt_tokens", 0)),
                candidates_tokens=int(tokens.get("candidates_tokens", 0)),
                thoughts_tokens=int(tokens.get("thoughts_tokens", 0)),
                latency_ms=latency_ms,
                status="ERROR",
                error_text=err,
            )
            summary["status"] = f"ERROR:{err[:80]}"
            break

        store.record_api_usage(
            now_epoch=now_epoch,
            cluster_count=len(pending),
            prompt_tokens=int(tokens.get("prompt_tokens", 0)),
            candidates_tokens=int(tokens.get("candidates_tokens", 0)),
            thoughts_tokens=int(tokens.get("thoughts_tokens", 0)),
            latency_ms=latency_ms,
            status="OK",
        )
        saved = store.save_analyses(items, now_epoch=now_epoch)
        summary["analyzed"] += saved
        summary["status"] = "OK"
        if len(pending) < batch_size:
            break
    return summary


def _deepseek_schema_contract_text() -> str:
    """Explicit JSON contract for OpenRouter, derived from the Gemini schema."""

    schema = _gemini_response_schema()
    items_spec = ((schema.get("properties") or {}).get("items") or {}) or {}
    item_schema = items_spec.get("items") or {}
    properties = item_schema.get("properties") or {}
    required = set(item_schema.get("required") or [])
    lines = [
        "Strict JSON contract (return exactly one object with an `items` array;",
        "every item must carry ALL of these fields, no extra keys, no markdown):",
    ]
    for name, spec in properties.items():
        spec_map = spec if isinstance(spec, Mapping) else {}
        kind = str(spec_map.get("type") or "STRING")
        duty = "required" if name in required else "optional"
        enum = spec_map.get("enum")
        if isinstance(enum, (list, tuple)) and enum:
            lines.append(f"- {name} ({kind}, {duty}): one of {list(enum)}")
        else:
            lines.append(f"- {name} ({kind}, {duty})")
    lines.append('Top-level shape: {"items": [ { ...26 fields... }, ... ]}.')
    lines.append(
        "The same contract applies verbatim to the concise Tier-1 models "
        f"({OPENROUTER_GPT_LUNA_MODEL_ID}, {OPENROUTER_CLAUDE_HAIKU_MODEL_ID}): "
        "emit every field for every cluster, keep Persian text in the *_fa "
        "fields, and never replace a full analysis with prose or a summary."
    )
    return "\n".join(lines)


def _call_deepseek_news_batch(
    clusters: Sequence[Mapping[str, Any]],
    *,
    api_key: str,
    recent_stories: Sequence[Mapping[str, Any]] | None = None,
    regime_memory: Mapping[str, Any] | None = None,
    model_id: str = OPENROUTER_TIER1_MODEL_ID,
    timeout_sec: int = 45,
) -> tuple[list[dict[str, Any]], dict[str, Any], str | None]:
    """Tier-1 screen of a news batch with the cheap OpenRouter model.

    The historical name is kept for callers; the default Tier-1 model is
    ``openai/gpt-6-luna`` (DeepSeek V4.1 Flash stays available via ``model_id``).
    """

    if not api_key:
        return [], {}, "missing_api_key"
    if not clusters:
        return [], {}, None

    system_prompt, user_payload = _build_news_batch_prompt_payload(
        clusters, recent_stories=recent_stories, regime_memory=regime_memory
    )
    system_prompt = f"{system_prompt}\n{_deepseek_schema_contract_text()}"

    decoded, tokens, err = call_openrouter_json(
        system_prompt=system_prompt,
        user_content=user_payload,
        api_key=api_key,
        model_id=model_id,
        temperature=0.15,
        max_tokens=8192,
        timeout_sec=max(int(timeout_sec or 45), 60),
        reasoning_effort="low",
    )
    if err is not None:
        return [], tokens, err
    if not isinstance(decoded, Mapping):
        return [], tokens, "invalid_json_payload"

    items = decoded.get("items")
    if not isinstance(items, list):
        return [], tokens, "missing_items_array"

    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        entry = dict(item)
        entry["_model_id"] = str(model_id)
        out.append(entry)
    return out, tokens, None


def should_escalate_cluster_to_gemini(
    cluster: Mapping[str, Any],
    tier1_item: Mapping[str, Any],
) -> bool:
    """Premium Gemini escalation gate on top of a DeepSeek Tier-1 verdict."""

    novelty = str(tier1_item.get("novelty") or "").strip().upper()
    if novelty in ("DUPLICATE_REHASH", "PRICE_RECAP_ONLY"):
        return False
    try:
        duplicate_of = int(tier1_item.get("duplicate_of_cluster_id") or 0)
    except (TypeError, ValueError):
        duplicate_of = 0
    if duplicate_of > 0:
        return False

    relevance = str(tier1_item.get("relevance") or "").strip().upper()
    if relevance == "HIGH":
        return True
    if bool(tier1_item.get("telegram_worthy")):
        return True
    if bool(cluster.get("is_bazaar_policy")) or bool(
        str(tier1_item.get("bazaar_status_note_fa") or "").strip()
    ):
        return True
    if str(tier1_item.get("escalation_level") or "").strip().upper() in (
        "REGIME_SHIFT",
        "DE_ESCALATION_SHIFT",
    ):
        return True
    if _safe_float(tier1_item.get("impact_magnitude"), 0.0) >= 0.65:
        return True
    cat = str(tier1_item.get("category") or "").strip().upper()
    if (
        cat in ("FED_MACRO", "EQUITY_MARKETS", "METALS_EXCHANGE", "ENERGY_COMMODITIES")
        and relevance in ("HIGH", "MEDIUM")
        and _safe_float(tier1_item.get("impact_magnitude"), 0.0) >= 0.55
    ):
        return True
    return (
        relevance == "MEDIUM"
        and _safe_float(tier1_item.get("impact_magnitude"), 0.0) >= 0.45
        and _safe_float(tier1_item.get("confidence"), 1.0) < 0.55
    )


def _save_deepseek_tier_with_escalation(
    store: NewsIntelStore,
    *,
    pending: Sequence[Mapping[str, Any]],
    tier1_items: Sequence[Mapping[str, Any]],
    now_epoch: int,
    gemini_api_key: str,
    daily_call_cap: int,
    hourly_call_cap: int,
    recent_stories: Sequence[Mapping[str, Any]] | None,
    regime_memory: Mapping[str, Any] | None,
    accepts_recent_gm: bool,
    accepts_regime_gm: bool,
    gemini_call_fn: Any,
    tier1_model_id: str = OPENROUTER_TIER1_MODEL_ID,
    gemini_budget_available: bool = True,
) -> dict[str, Any]:
    """Persist the Tier-1 OpenRouter batch, overlaying Gemini on escalated clusters.

    ``gemini_budget_available=False`` keeps every Tier-1 analysis untouched and
    simply skips the premium escalation (soft free-credit budget governor).
    """

    items_by_id: dict[int, dict[str, Any]] = {}
    for item in tier1_items:
        if not isinstance(item, Mapping):
            continue
        try:
            cid = int(item.get("cluster_id") or 0)
        except (TypeError, ValueError):
            cid = 0
        if cid <= 0:
            continue
        entry = dict(item)
        entry["_model_id"] = str(tier1_model_id or OPENROUTER_TIER1_MODEL_ID)
        items_by_id[cid] = entry

    escalate_clusters: list[Mapping[str, Any]] = []
    for cluster in pending:
        try:
            cid = int(cluster.get("cluster_id") or 0)
        except (TypeError, ValueError):
            cid = 0
        tier1_item = items_by_id.get(cid)
        if tier1_item is None:
            continue
        if should_escalate_cluster_to_gemini(cluster, tier1_item):
            escalate_clusters.append(cluster)

    gemini_calls = 0
    escalated = 0
    if escalate_clusters and gemini_api_key and gemini_budget_available:
        budget = store.get_budget_status(now_epoch=now_epoch, model_id=GEMINI_MODEL_ID)
        allowed = int(budget["calls_today"]) < int(daily_call_cap) and int(
            budget["calls_last_hour"]
        ) < int(hourly_call_cap)
        if allowed:
            gm_kwargs: dict[str, Any] = {"api_key": gemini_api_key}
            if accepts_recent_gm:
                gm_kwargs["recent_stories"] = recent_stories
            if accepts_regime_gm:
                gm_kwargs["regime_memory"] = regime_memory
            started = time.monotonic()
            gemini_items, g_tokens, g_err = gemini_call_fn(escalate_clusters, **gm_kwargs)
            latency_ms = int((time.monotonic() - started) * 1000)
            gemini_calls = 1
            store.record_api_usage(
                now_epoch=now_epoch,
                cluster_count=len(escalate_clusters),
                prompt_tokens=int(g_tokens.get("prompt_tokens", 0)),
                candidates_tokens=int(g_tokens.get("candidates_tokens", 0)),
                thoughts_tokens=int(g_tokens.get("thoughts_tokens", 0)),
                latency_ms=latency_ms,
                status="ERROR" if g_err is not None else "OK",
                error_text=g_err or "",
                model_id=GEMINI_MODEL_ID,
            )
            if g_err is None:
                escalated = len(escalate_clusters)
                for item in gemini_items:
                    if not isinstance(item, Mapping):
                        continue
                    try:
                        cid = int(item.get("cluster_id") or 0)
                    except (TypeError, ValueError):
                        cid = 0
                    if cid not in items_by_id:
                        continue
                    entry = dict(item)
                    entry["_model_id"] = GEMINI_MODEL_ID
                    items_by_id[cid] = entry

    saved = store.save_analyses(list(items_by_id.values()), now_epoch=now_epoch)
    return {
        "status": "OK",
        "analyzed": saved,
        "gemini_calls": gemini_calls,
        "escalated": escalated,
    }


def _call_fn_accepts_kwarg(call_fn: Any, name: str) -> bool:
    """True when a batch callable explicitly accepts ``name`` as a keyword."""

    try:
        return name in inspect.signature(call_fn).parameters
    except (TypeError, ValueError):
        return False


def _gemini_budget_block(
    db_path: Path | str | None,
    *,
    utc_date: str | None = None,
    daily_budget_usd: float = DEFAULT_GEMINI_DAILY_BUDGET_USD,
) -> dict[str, Any]:
    """Dashboard-ready Gemini free-credit budget block (fail-open)."""

    spend = get_gemini_daily_spend_usd(
        db_path, utc_date=utc_date, daily_budget_usd=daily_budget_usd
    )
    spend_today = round(float(spend.get("spend_usd") or 0.0), 6)
    return {
        "utc_date": str(spend.get("utc_date") or ""),
        "spend_today_usd": spend_today,
        "daily_budget_usd": round(
            float(spend.get("daily_budget_usd") or DEFAULT_GEMINI_DAILY_BUDGET_USD), 6
        ),
        "remaining_usd": round(float(spend.get("remaining_usd") or 0.0), 6),
        "budget_available": bool(spend.get("budget_available", True)),
        "monthly_est_usd": round(spend_today * 30.0, 2),
        "calls_today": int(spend.get("calls_today") or 0),
        "by_model": dict(spend.get("by_model") or {}),
    }


def analyze_pending_clusters_hybrid(
    store: NewsIntelStore,
    *,
    now_epoch: int,
    openrouter_api_key: str,
    gemini_api_key: str = "",
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_calls_per_cycle: int = DEFAULT_MAX_CALLS_PER_CYCLE,
    daily_call_cap: int = DEFAULT_DAILY_CALL_CAP,
    hourly_call_cap: int = DEFAULT_HOURLY_CALL_CAP,
    deepseek_daily_cap: int = DEFAULT_DEEPSEEK_DAILY_CAP,
    deepseek_hourly_cap: int = DEFAULT_DEEPSEEK_HOURLY_CAP,
    coalesce: bool = True,
    min_batch_nonurgent: int = DEFAULT_BATCH_MIN_NONURGENT,
    min_batch_wait_sec: int = DEFAULT_BATCH_MAX_WAIT_SEC,
    expire_stale: bool = True,
    pending_max_age_sec: int = DEFAULT_PENDING_MAX_AGE_SEC,
    gate_uncorroborated_tier2: bool = False,
    tier1_model_id: str = OPENROUTER_TIER1_MODEL_ID,
    gemini_daily_budget_usd: float = DEFAULT_GEMINI_DAILY_BUDGET_USD,
    radar_events: Sequence[Mapping[str, Any]] = (),
    deepseek_call_fn=_call_deepseek_news_batch,
    gemini_call_fn=_call_gemini_batch,
) -> dict[str, Any]:
    """Two-tier hybrid analysis: OpenRouter screens every batch, Gemini escalates.

    Tier 1 (cheap, 24/7): OpenRouter (``openai/gpt-6-luna`` by default, DeepSeek
    V4.1 Flash still selectable) classifies each pending cluster and keeps a full
    26-field analysis. Tier 2 (premium): only clusters that clear
    :func:`should_escalate_cluster_to_gemini` are re-analyzed by Gemini 4
    Hydrogen, whose text overlays the Tier-1 row in place.

    The Gemini free-credit soft budget (:func:`get_gemini_daily_spend_usd`) gates
    the escalation: once today's estimated spend reaches the daily budget the
    Tier-1 OpenRouter analyses are still saved and the tick stays green.

    Every path stays fail-open: an OpenRouter outage falls back to the legacy
    Gemini batch analyzer, and a capped/failing escalation keeps the Tier-1
    analyses instead of dropping the batch.
    """

    summary: dict[str, Any] = {
        "calls": 0,
        "deepseek_calls": 0,
        "gemini_calls": 0,
        "escalated": 0,
        "analyzed": 0,
        "expired_stale": 0,
        "tier1_model_id": str(tier1_model_id or OPENROUTER_TIER1_MODEL_ID),
        "status": "SKIPPED_NO_PENDING",
    }
    gemini_budget = _gemini_budget_block(
        store.db_path, daily_budget_usd=gemini_daily_budget_usd
    )
    gemini_budget_available = bool(gemini_budget.get("budget_available"))
    summary["gemini_budget"] = gemini_budget

    if not openrouter_api_key:
        fallback = analyze_pending_clusters_with_gemini(
            store,
            now_epoch=now_epoch,
            api_key=gemini_api_key,
            batch_size=batch_size,
            max_calls_per_cycle=max_calls_per_cycle,
            daily_call_cap=daily_call_cap,
            hourly_call_cap=hourly_call_cap,
            coalesce=coalesce,
            min_batch_nonurgent=min_batch_nonurgent,
            min_batch_wait_sec=min_batch_wait_sec,
            expire_stale=expire_stale,
            pending_max_age_sec=pending_max_age_sec,
            gate_uncorroborated_tier2=gate_uncorroborated_tier2,
            call_fn=gemini_call_fn,
        )
        fallback["deepseek_calls"] = 0
        fallback["gemini_calls"] = int(fallback.get("calls", 0))
        fallback["escalated"] = 0
        fallback["provider"] = "gemini"
        return fallback

    if expire_stale:
        summary["expired_stale"] = int(
            store.expire_stale_pending_clusters(
                now_epoch=now_epoch, max_age_sec=pending_max_age_sec
            )
        )

    accepts_recent_ds = _call_fn_accepts_kwarg(deepseek_call_fn, "recent_stories")
    accepts_regime_ds = _call_fn_accepts_kwarg(deepseek_call_fn, "regime_memory")
    accepts_model_ds = _call_fn_accepts_kwarg(deepseek_call_fn, "model_id")
    accepts_recent_gm = _call_fn_accepts_kwarg(gemini_call_fn, "recent_stories")
    accepts_regime_gm = _call_fn_accepts_kwarg(gemini_call_fn, "regime_memory")
    recent_stories: Sequence[Mapping[str, Any]] | None = None
    regime_memory: Mapping[str, Any] | None = None

    for _ in range(max(int(max_calls_per_cycle), 1)):
        pending = store.fetch_pending_clusters(
            limit=batch_size,
            now_epoch=now_epoch,
            max_age_sec=pending_max_age_sec,
            gate_uncorroborated_tier2=gate_uncorroborated_tier2,
        )
        if not pending:
            if summary["calls"] == 0:
                summary["status"] = "NO_PENDING"
            break

        if coalesce and summary["calls"] == 0:
            has_urgent = any(
                bool(p.get("is_bazaar_policy"))
                or float(p.get("max_relevance") or 0.0) >= 0.72
                or float(p.get("max_reliability") or 0.0) >= 0.94
                or int(p.get("mention_count") or 1) >= 2
                for p in pending
            )
            oldest_first_seen = min(
                int(p.get("first_seen_epoch") or p.get("published_epoch") or now_epoch)
                for p in pending
            )
            waited_long_enough = (now_epoch - oldest_first_seen) >= int(
                min_batch_wait_sec
            )
            if (
                not has_urgent
                and len(pending) < int(min_batch_nonurgent)
                and not waited_long_enough
            ):
                summary["status"] = "BATCHING_WAIT"
                break

        if recent_stories is None:
            recent_stories = store.fetch_recent_canonical_stories(now_epoch=now_epoch)
        if regime_memory is None:
            regime_memory = build_regime_memory_for_prompt(
                store, now_epoch=now_epoch, radar_events=radar_events
            )

        deepseek_budget = store.get_budget_status(
            now_epoch=now_epoch, model_id=summary["tier1_model_id"]
        )
        deepseek_allowed = (
            int(deepseek_budget["calls_today"]) < int(deepseek_daily_cap)
            and int(deepseek_budget["calls_last_hour"]) < int(deepseek_hourly_cap)
        )

        tier1_items: list[dict[str, Any]] = []
        deepseek_ok = False
        if deepseek_allowed:
            ds_kwargs: dict[str, Any] = {"api_key": openrouter_api_key}
            if accepts_recent_ds:
                ds_kwargs["recent_stories"] = recent_stories
            if accepts_regime_ds:
                ds_kwargs["regime_memory"] = regime_memory
            if accepts_model_ds:
                ds_kwargs["model_id"] = summary["tier1_model_id"]
            t0 = time.monotonic()
            tier1_items, tokens, ds_err = deepseek_call_fn(pending, **ds_kwargs)
            latency_ms = int((time.monotonic() - t0) * 1000)
            summary["deepseek_calls"] += 1
            store.record_api_usage(
                now_epoch=now_epoch,
                cluster_count=len(pending),
                prompt_tokens=int(tokens.get("prompt_tokens", 0)),
                candidates_tokens=int(tokens.get("candidates_tokens", 0)),
                thoughts_tokens=int(tokens.get("thoughts_tokens", 0)),
                latency_ms=latency_ms,
                status="ERROR" if ds_err is not None else "OK",
                error_text=ds_err or "",
                model_id=summary["tier1_model_id"],
            )
            deepseek_ok = ds_err is None and bool(tier1_items)
            if not deepseek_ok:
                summary["status"] = f"DEEPSEEK_ERROR:{(ds_err or 'empty_items')[:80]}"
        else:
            summary["status"] = "DEEPSEEK_CAP_REACHED"

        if deepseek_ok:
            tier_result = _save_deepseek_tier_with_escalation(
                store,
                pending=pending,
                tier1_items=tier1_items,
                now_epoch=now_epoch,
                gemini_api_key=gemini_api_key,
                daily_call_cap=daily_call_cap,
                hourly_call_cap=hourly_call_cap,
                recent_stories=recent_stories,
                regime_memory=regime_memory,
                accepts_recent_gm=accepts_recent_gm,
                accepts_regime_gm=accepts_regime_gm,
                gemini_call_fn=gemini_call_fn,
                tier1_model_id=summary["tier1_model_id"],
                gemini_budget_available=gemini_budget_available,
            )
            summary["analyzed"] += int(tier_result.get("analyzed", 0))
            summary["gemini_calls"] += int(tier_result.get("gemini_calls", 0))
            summary["escalated"] += int(tier_result.get("escalated", 0))
            summary["status"] = str(tier_result.get("status") or "OK")
            if not gemini_budget_available:
                summary["status"] = "TIER1_ONLY_GEMINI_BUDGET_REACHED"
            summary["calls"] = int(summary["deepseek_calls"]) + int(
                summary["gemini_calls"]
            )
            if len(pending) < batch_size:
                break
            continue

        gemini_budget = store.get_budget_status(
            now_epoch=now_epoch, model_id=GEMINI_MODEL_ID
        )
        gemini_allowed = (
            bool(gemini_api_key)
            and gemini_budget_available
            and (
                int(gemini_budget["calls_today"]) < int(daily_call_cap)
                and int(gemini_budget["calls_last_hour"]) < int(hourly_call_cap)
            )
        )
        if not gemini_allowed:
            if not gemini_api_key:
                summary["status"] = "NO_PROVIDER_AVAILABLE"
            elif not gemini_budget_available:
                summary["status"] = "GEMINI_DAILY_BUDGET_REACHED"
            elif int(gemini_budget["calls_today"]) >= int(daily_call_cap):
                summary["status"] = "GEMINI_DAILY_CAP_REACHED"
            else:
                summary["status"] = "GEMINI_HOURLY_CAP_REACHED"
            break

        gm_kwargs: dict[str, Any] = {"api_key": gemini_api_key}
        if accepts_recent_gm:
            gm_kwargs["recent_stories"] = recent_stories
        if accepts_regime_gm:
            gm_kwargs["regime_memory"] = regime_memory
        t0 = time.monotonic()
        gemini_items, g_tokens, g_err = gemini_call_fn(pending, **gm_kwargs)
        latency_ms = int((time.monotonic() - t0) * 1000)
        summary["gemini_calls"] += 1
        store.record_api_usage(
            now_epoch=now_epoch,
            cluster_count=len(pending),
            prompt_tokens=int(g_tokens.get("prompt_tokens", 0)),
            candidates_tokens=int(g_tokens.get("candidates_tokens", 0)),
            thoughts_tokens=int(g_tokens.get("thoughts_tokens", 0)),
            latency_ms=latency_ms,
            status="ERROR" if g_err is not None else "OK",
            error_text=g_err or "",
            model_id=GEMINI_MODEL_ID,
        )
        summary["calls"] = int(summary["deepseek_calls"]) + int(
            summary["gemini_calls"]
        )
        if g_err is not None:
            summary["status"] = f"ERROR:{g_err[:80]}"
            break

        annotated: list[dict[str, Any]] = []
        for item in gemini_items:
            if not isinstance(item, Mapping):
                continue
            entry = dict(item)
            entry["_model_id"] = GEMINI_MODEL_ID
            annotated.append(entry)
        saved = store.save_analyses(annotated, now_epoch=now_epoch)
        summary["analyzed"] += saved
        summary["status"] = "OK"
        if len(pending) < batch_size:
            break

    summary["calls"] = int(summary["deepseek_calls"]) + int(summary["gemini_calls"])
    return summary


def _lookup_closed_rollup_bar(
    ohlcv_conn: sqlite3.Connection,
    *,
    series_code: str,
    as_of_epoch: int,
    min_bar_epoch: int,
    timeframe: str = "5m",
    bar_sec: int = DEFAULT_ROLLUP_BAR_SEC,
) -> tuple[int, float] | None:
    """Strictly causal closed-bar lookup (`bar_epoch + bar_sec <= as_of_epoch`)."""

    max_start_epoch = int(as_of_epoch) - int(bar_sec)
    if max_start_epoch < min_bar_epoch:
        return None
    row = ohlcv_conn.execute(
        """
        SELECT bar_epoch, close
        FROM rollup_bars
        WHERE series_code = ? AND timeframe = ?
          AND bar_epoch <= ? AND bar_epoch >= ?
        ORDER BY bar_epoch DESC
        LIMIT 1
        """,
        (series_code, timeframe, max_start_epoch, int(min_bar_epoch)),
    ).fetchone()
    if row is None:
        return None
    close_val = _safe_float(row[1], 0.0)
    if close_val <= 0.0:
        return None
    return int(row[0]), close_val


def _classify_market_outcome(ret_bps: float, band_bps: float) -> str:
    if ret_bps >= band_bps:
        return "INCREASE"
    if ret_bps <= -band_bps:
        return "DECREASE"
    return "NO_EFFECT"


def _compute_ai_hit(predicted_dir: str, actual_outcome: str) -> int | None:
    pred = str(predicted_dir or "NEUTRAL").upper()
    if pred == "UNCERTAIN":
        return None
    if pred == "BULLISH":
        return 1 if actual_outcome == "INCREASE" else 0
    if pred == "BEARISH":
        return 1 if actual_outcome == "DECREASE" else 0
    if pred == "NEUTRAL":
        return 1 if actual_outcome == "NO_EFFECT" else 0
    return None


def settle_news_market_impacts(
    store: NewsIntelStore,
    *,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    now_epoch: int | None = None,
) -> int:
    """Causally settle pending +30m/+60m/+4h/+24h impact rows against OHLCV bars."""

    now_ts = int(now_epoch if now_epoch is not None else time.time())
    ohlcv_path = Path(ohlcv_db_path)
    if not ohlcv_path.exists():
        return 0

    try:
        ohlcv_conn = sqlite3.connect(f"file:{ohlcv_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return 0

    settled = 0
    try:
        with store._connect() as conn:
            pending = conn.execute(
                """
                SELECT impact_id, symbol, published_epoch, target_epoch,
                       origin_bar_epoch, origin_price, ai_predicted_direction
                FROM news_market_impacts
                WHERE actual_outcome = 'PENDING'
                  AND target_epoch <= ?
                ORDER BY target_epoch ASC
                LIMIT 400
                """,
                (now_ts - DEFAULT_ROLLUP_BAR_SEC,),
            ).fetchall()

            for row in pending:
                imp_id = int(row["impact_id"])
                sym = str(row["symbol"])
                pub_epoch = int(row["published_epoch"])
                target_epoch = int(row["target_epoch"])

                orig_bar_epoch = row["origin_bar_epoch"]
                orig_price = row["origin_price"]
                if orig_bar_epoch is None or orig_price is None:
                    orig = _lookup_closed_rollup_bar(
                        ohlcv_conn,
                        series_code=sym,
                        as_of_epoch=pub_epoch,
                        min_bar_epoch=pub_epoch - 36 * 3600,
                    )
                    if orig is None:
                        if now_ts - target_epoch > 3 * 86400:
                            conn.execute(
                                """
                                UPDATE news_market_impacts
                                SET actual_outcome = 'NO_DATA', settled_epoch = ?
                                WHERE impact_id = ?
                                """,
                                (now_ts, imp_id),
                            )
                            settled += 1
                        continue
                    orig_bar_epoch, orig_price = orig
                    conn.execute(
                        """
                        UPDATE news_market_impacts
                        SET origin_bar_epoch = ?, origin_price = ?
                        WHERE impact_id = ?
                        """,
                        (orig_bar_epoch, orig_price, imp_id),
                    )

                cutoff_epoch = min(now_ts, target_epoch)
                tgt = _lookup_closed_rollup_bar(
                    ohlcv_conn,
                    series_code=sym,
                    as_of_epoch=cutoff_epoch,
                    min_bar_epoch=int(orig_bar_epoch) + DEFAULT_ROLLUP_BAR_SEC,
                )
                if tgt is None:
                    if now_ts - target_epoch > 3 * 86400:
                        conn.execute(
                            """
                            UPDATE news_market_impacts
                            SET actual_outcome = 'NO_DATA', settled_epoch = ?
                            WHERE impact_id = ?
                            """,
                            (now_ts, imp_id),
                        )
                        settled += 1
                    continue

                tgt_bar_epoch, tgt_price = tgt
                ret_bps = (tgt_price - float(orig_price)) / float(orig_price) * 10000.0
                band_bps = IMPACT_NO_EFFECT_BAND_BPS.get(sym, 25.0)
                outcome = _classify_market_outcome(ret_bps, band_bps)
                ai_hit = _compute_ai_hit(str(row["ai_predicted_direction"]), outcome)

                conn.execute(
                    """
                    UPDATE news_market_impacts
                    SET target_bar_epoch = ?,
                        target_price = ?,
                        return_bps = ?,
                        actual_outcome = ?,
                        ai_hit = ?,
                        settled_epoch = ?
                    WHERE impact_id = ?
                    """,
                    (
                        tgt_bar_epoch,
                        tgt_price,
                        round(ret_bps, 2),
                        outcome,
                        ai_hit,
                        now_ts,
                        imp_id,
                    ),
                )
                settled += 1
    finally:
        ohlcv_conn.close()
    return settled


def _direction_sign(direction: str) -> float:
    d = str(direction or "NEUTRAL").upper()
    if d == "BULLISH":
        return 1.0
    if d == "BEARISH":
        return -1.0
    return 0.0


def _open_readonly_sqlite(path: Path | str) -> sqlite3.Connection | None:
    """Open a SQLite file strictly read-only, falling back to `immutable=1`."""

    db_path = Path(path)
    if not db_path.exists():
        return None
    for uri in (
        f"file:{db_path}?mode=ro",
        f"file:{db_path}?mode=ro&immutable=1",
    ):
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=10.0)
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            return conn
        except sqlite3.Error:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
    return None


@contextmanager
def _news_db_connection(store_or_db_path: NewsIntelStore | Path | str):
    """Yield a writable news connection for a store instance or a DB path."""

    if isinstance(store_or_db_path, NewsIntelStore):
        with store_or_db_path._connect() as conn:
            yield conn
        return
    db_path = Path(store_or_db_path)
    if not db_path.exists():
        yield None
        return
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _lookup_reaction_bar(
    ohlcv_conn: sqlite3.Connection,
    *,
    series_code: str,
    published_epoch: int,
    now_ts: int,
    bar_sec: int = DEFAULT_ROLLUP_BAR_SEC,
) -> tuple[int, float] | None:
    """Latest strictly causal closed 5m bar inside the +5m..+15m reaction window."""

    lower_bar_epoch = int(published_epoch) + TAPE_REACTION_MIN_SEC - bar_sec
    upper_bar_epoch = (
        min(int(now_ts), int(published_epoch) + TAPE_REACTION_MAX_SEC) - bar_sec
    )
    if upper_bar_epoch < lower_bar_epoch:
        return None
    row = ohlcv_conn.execute(
        """
        SELECT bar_epoch, close
        FROM rollup_bars
        WHERE series_code = ? AND timeframe = '5m'
          AND bar_epoch >= ? AND bar_epoch <= ?
        ORDER BY bar_epoch DESC
        LIMIT 1
        """,
        (series_code, int(lower_bar_epoch), int(upper_bar_epoch)),
    ).fetchone()
    if row is None:
        return None
    close_val = _safe_float(row[1], 0.0)
    if close_val <= 0.0:
        return None
    return int(row[0]), close_val


def _classify_tape_return(
    ret_bps: float,
    *,
    deadband_bps: float,
    predicted_sign: float,
    elapsed_sec: int,
) -> str:
    """Canonical tape status for one strictly causal 5-15m return."""

    if abs(ret_bps) < deadband_bps:
        # The market genuinely did not move: priced-in/flat only once the full
        # 15m reaction window has elapsed.
        return (
            "TAPE_PRICED_IN_FLAT"
            if elapsed_sec >= TAPE_REACTION_MAX_SEC
            else "TAPE_PENDING"
        )
    if predicted_sign == 0.0:
        return "TAPE_MOVED_NEUTRAL_DIR"
    return "TAPE_CONFIRMED" if ret_bps * predicted_sign > 0 else "TAPE_REVERSED"


def _evaluate_channel_tape(
    ohlcv_conn: sqlite3.Connection,
    *,
    channel: str,
    published_epoch: int,
    now_ts: int,
    predicted_sign: float,
) -> dict[str, Any]:
    """Classify one channel's strictly causal 5-15m tape reaction for a cluster.

    `channel` is `XAU` (XAUUSD, closed Fri 22:00 -> Sun 22:00 UTC) or `HERAT`
    (24/7 USDT_IRT proxy with HERAT_PAPER_TOMORROW fallback).
    """

    pub_epoch = int(published_epoch)
    now = int(now_ts)
    symbol = "XAUUSD" if channel == "XAU" else "USDT_IRT"
    deadband_bps = (
        TAPE_CONFIRMED_DEADBAND_BPS_XAU
        if channel == "XAU"
        else TAPE_CONFIRMED_DEADBAND_BPS_HERAT
    )
    status = "TAPE_PENDING"
    origin: tuple[int, float] | None = None
    reaction: tuple[int, float] | None = None
    ret_bps: float | None = None

    if channel == "XAU":
        if is_global_xau_market_open(pub_epoch):
            origin = _lookup_closed_rollup_bar(
                ohlcv_conn,
                series_code=symbol,
                as_of_epoch=pub_epoch,
                min_bar_epoch=pub_epoch - 3600,
            )
        else:
            status = "TAPE_PENDING_CLOSED"
    else:
        # Herat FX: prefer the 24/7 USDT_IRT proxy, else Herat paper.
        origin = _lookup_closed_rollup_bar(
            ohlcv_conn,
            series_code=symbol,
            as_of_epoch=pub_epoch,
            min_bar_epoch=pub_epoch - 3600,
        )
        if origin is None:
            if is_herat_market_open(pub_epoch):
                alt = _lookup_closed_rollup_bar(
                    ohlcv_conn,
                    series_code="HERAT_PAPER_TOMORROW",
                    as_of_epoch=pub_epoch,
                    min_bar_epoch=pub_epoch - 3600,
                )
                if alt is not None:
                    symbol, origin = "HERAT_PAPER_TOMORROW", alt
            else:
                status = "TAPE_PENDING_CLOSED"

    if status != "TAPE_PENDING_CLOSED":
        if origin is None:
            status = "TAPE_PENDING"
        elif now - pub_epoch < TAPE_REACTION_MIN_SEC:
            status = "TAPE_PENDING"
        else:
            reaction = _lookup_reaction_bar(
                ohlcv_conn,
                series_code=symbol,
                published_epoch=pub_epoch,
                now_ts=now,
            )
            if reaction is None:
                status = "TAPE_PENDING"
            else:
                origin_close = float(origin[1])
                reaction_close = float(reaction[1])
                ret_bps = 10000.0 * (reaction_close / origin_close - 1.0)
                status = _classify_tape_return(
                    ret_bps,
                    deadband_bps=deadband_bps,
                    predicted_sign=predicted_sign,
                    elapsed_sec=now - pub_epoch,
                )

    # ---- Parallel direct Herat paper tape (USDT_IRT vs HERAT_PAPER_TOMORROW) --
    # While Herat is open the 24/7 USDT_IRT proxy can diverge from the real
    # Herat paper market. Observing BOTH tapes on the same cluster exposes a
    # fake USDT-only move instead of silently confirming it.
    herat_direct_origin: tuple[int, float] | None = None
    herat_direct_reaction: tuple[int, float] | None = None
    herat_direct_ret: float | None = None
    herat_direct_status: str | None = None
    if (
        channel == "HERAT"
        and symbol == "USDT_IRT"
        and is_herat_market_open(pub_epoch)
    ):
        herat_direct_origin = _lookup_closed_rollup_bar(
            ohlcv_conn,
            series_code="HERAT_PAPER_TOMORROW",
            as_of_epoch=pub_epoch,
            min_bar_epoch=pub_epoch - 3600,
        )
        if herat_direct_origin is not None and now - pub_epoch >= TAPE_REACTION_MIN_SEC:
            herat_direct_reaction = _lookup_reaction_bar(
                ohlcv_conn,
                series_code="HERAT_PAPER_TOMORROW",
                published_epoch=pub_epoch,
                now_ts=now,
            )
            if herat_direct_reaction is not None:
                herat_direct_ret = 10000.0 * (
                    float(herat_direct_reaction[1]) / float(herat_direct_origin[1])
                    - 1.0
                )
                herat_direct_status = _classify_tape_return(
                    herat_direct_ret,
                    deadband_bps=deadband_bps,
                    predicted_sign=predicted_sign,
                    elapsed_sec=now - pub_epoch,
                )
    usdt_herat_diverged = False
    if ret_bps is not None and herat_direct_ret is not None:
        usdt_herat_diverged = bool(
            abs(ret_bps) >= deadband_bps
            and (
                abs(herat_direct_ret) < 0.5 * deadband_bps
                or ret_bps * herat_direct_ret < 0.0
            )
        )

    return {
        "tape_status": status,
        "symbol": symbol,
        "return_bps": ret_bps,
        "origin_bar_epoch": int(origin[0]) if origin is not None else None,
        "reaction_bar_epoch": int(reaction[0]) if reaction is not None else None,
        "deadband_bps": deadband_bps,
        "herat_direct_return_bps": herat_direct_ret,
        "herat_direct_tape_status": herat_direct_status,
        "herat_direct_origin_bar_epoch": (
            int(herat_direct_origin[0]) if herat_direct_origin is not None else None
        ),
        "herat_direct_reaction_bar_epoch": (
            int(herat_direct_reaction[0])
            if herat_direct_reaction is not None
            else None
        ),
        "usdt_herat_diverged": usdt_herat_diverged,
    }


def update_cluster_tape_confirmations(
    store_or_db_path: NewsIntelStore | Path | str = DEFAULT_NEWS_DB,
    *,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    now_epoch: int | None = None,
    lookback_sec: int = 6 * 3600,
) -> dict[str, int]:
    """Stage 5 live tape: classify 5-15m causal reactions for recent clusters.

    Strictly read-only on the OHLCV database and strictly causal on bar closes
    (`bar_epoch + 300 <= now_ts`), never looking at future reaction bars. Every
    observed `(cluster, channel)` pair is appended to `news_tape_observations`
    while `news_clusters.market_confirm_status` keeps the primary channel's
    latest status for backward compatibility.
    """

    stats = {
        "checked": 0,
        "confirmed": 0,
        "priced_in_flat": 0,
        "reversed": 0,
        "pending": 0,
        "neutral_moved": 0,
    }
    now_ts = int(now_epoch if now_epoch is not None else time.time())
    ohlcv_conn = _open_readonly_sqlite(ohlcv_db_path)
    if ohlcv_conn is None:
        return stats

    try:
        with _news_db_connection(store_or_db_path) as conn:
            if conn is None:
                return stats
            cluster_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(news_clusters)").fetchall()
            }
            if "market_confirm_status" not in cluster_cols:
                return stats
            # Idempotent: a raw DB path may predate the Phase 0A.1 observation log.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS news_tape_observations (
                    obs_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cluster_id INTEGER NOT NULL,
                    channel TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    checked_epoch INTEGER NOT NULL,
                    published_epoch INTEGER NOT NULL,
                    origin_bar_epoch INTEGER,
                    reaction_bar_epoch INTEGER,
                    return_bps REAL,
                    tape_status TEXT NOT NULL,
                    UNIQUE(cluster_id, channel, checked_epoch)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_tape_obs_lookup
                    ON news_tape_observations(cluster_id, channel, checked_epoch DESC)
                """
            )
            analysis_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(news_analyses)").fetchall()
            }
            analysis_extra = ""
            for col_name in (
                "category",
                "event_theme",
                "escalation_level",
                "action_ladder",
                "event_status",
            ):
                if col_name in analysis_cols:
                    analysis_extra += f", a.{col_name}"
            pending_rows = conn.execute(
                f"""
                SELECT c.cluster_id, c.domain, c.published_epoch, c.canonical_title,
                       c.canonical_body, c.is_bazaar_policy,
                       COALESCE(c.market_confirm_status, '') AS confirm_status,
                       a.xau_direction, a.iran_fx_direction, a.abshodeh_direction
                       {analysis_extra}
                FROM news_clusters c
                JOIN news_analyses a ON a.cluster_id = c.cluster_id
                WHERE c.published_epoch >= ?
                  AND c.published_epoch <= ?
                ORDER BY c.published_epoch ASC
                LIMIT 500
                """,
                (now_ts - int(lookback_sec), now_ts),
            ).fetchall()

            for row in pending_rows:
                row_keys = set(row.keys())
                cluster_id = int(row["cluster_id"])
                domain = str(row["domain"] or "").upper()
                pub_epoch = int(row["published_epoch"])
                prev_status = str(row["confirm_status"] or "").strip().upper()
                # Legacy stats semantics: only clusters that were still awaiting a
                # primary-channel verdict are counted, but EVERY recent analyzed
                # cluster is (re-)observed per channel so a late secondary-channel
                # reaction is never lost.
                counts_for_stats = prev_status in (
                    "",
                    "TAPE_PENDING",
                    "TAPE_PENDING_CLOSED",
                )
                if counts_for_stats:
                    stats["checked"] += 1

                title = str(row["canonical_title"] or "")
                body = str(row["canonical_body"] or "")
                category = str(row["category"] or "") if "category" in row_keys else ""
                event_theme = (
                    str(row["event_theme"] or "") if "event_theme" in row_keys else ""
                )
                esc_lvl = (
                    str(row["escalation_level"] or "")
                    if "escalation_level" in row_keys
                    else ""
                )
                stored_ladder = (
                    str(row["action_ladder"] or "")
                    if "action_ladder" in row_keys
                    else ""
                )
                stored_ev_status = (
                    str(row["event_status"] or "")
                    if "event_status" in row_keys
                    else ""
                )
                is_bazaar = bool(row["is_bazaar_policy"])
                ladder = classify_action_ladder(
                    title,
                    body,
                    category=category,
                    escalation_level=esc_lvl,
                    is_bazaar_policy=is_bazaar,
                    raw_ladder=stored_ladder,
                    event_status=classify_event_status(
                        title, body, raw_status=stored_ev_status
                    ),
                )
                sign_herat = _direction_sign(str(row["iran_fx_direction"]))
                if sign_herat == 0.0:
                    sign_herat = _direction_sign(str(row["abshodeh_direction"]))

                primary_channel = "XAU" if domain == "GLOBAL" else "HERAT"
                channel_specs: list[tuple[str, float]] = [
                    (
                        primary_channel,
                        _direction_sign(str(row["xau_direction"]))
                        if primary_channel == "XAU"
                        else sign_herat,
                    )
                ]
                if domain == "GLOBAL":
                    _, w_herat = compute_channel_transmission_weights(
                        domain=domain,
                        category=category,
                        event_theme=event_theme,
                        title=title,
                        action_ladder=ladder,
                        is_bazaar_policy=is_bazaar,
                    )
                    if float(w_herat) > 0.0:
                        # Regional strike: the 24/7 USDT_IRT tape gives the Herat
                        # channel an independent causal status.
                        channel_specs.append(("HERAT", sign_herat))

                primary_result: dict[str, Any] = {}

                def _record_tape_observation(
                    channel_key: str,
                    *,
                    symbol_value: str,
                    tape_status: str,
                    return_bps_value: float | None,
                    origin_epoch: int | None,
                    reaction_epoch: int | None,
                ) -> None:
                    """Append-only per-channel observation (no tick-to-tick bloat)."""

                    rounded = (
                        round(float(return_bps_value), 2)
                        if return_bps_value is not None
                        else None
                    )
                    latest_obs = conn.execute(
                        """
                        SELECT tape_status, reaction_bar_epoch, return_bps
                        FROM news_tape_observations
                        WHERE cluster_id = ? AND channel = ? AND checked_epoch <= ?
                        ORDER BY checked_epoch DESC, obs_id DESC
                        LIMIT 1
                        """,
                        (cluster_id, channel_key, now_ts),
                    ).fetchone()
                    bps_same = (
                        latest_obs is not None
                        and (
                            (latest_obs["return_bps"] is None and rounded is None)
                            or (
                                latest_obs["return_bps"] is not None
                                and rounded is not None
                                and abs(float(latest_obs["return_bps"]) - float(rounded))
                                < 1e-6
                            )
                        )
                    )
                    unchanged = (
                        latest_obs is not None
                        and str(latest_obs["tape_status"] or "").strip().upper()
                        == tape_status
                        and latest_obs["reaction_bar_epoch"] == reaction_epoch
                        and bps_same
                    )
                    if unchanged:
                        return
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO news_tape_observations (
                            cluster_id, channel, symbol, checked_epoch,
                            published_epoch, origin_bar_epoch, reaction_bar_epoch,
                            return_bps, tape_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            cluster_id,
                            channel_key,
                            str(symbol_value),
                            now_ts,
                            pub_epoch,
                            origin_epoch,
                            reaction_epoch,
                            rounded,
                            tape_status,
                        ),
                    )

                for channel, predicted_sign in channel_specs:
                    result = _evaluate_channel_tape(
                        ohlcv_conn,
                        channel=channel,
                        published_epoch=pub_epoch,
                        now_ts=now_ts,
                        predicted_sign=predicted_sign,
                    )
                    if not primary_result:
                        primary_result = result
                    # Append-only without tick bloat: only write a new
                    # observation when this `(cluster_id, channel)` has no prior
                    # row or its status/reaction-bar/return changed.
                    _record_tape_observation(
                        channel,
                        symbol_value=str(result["symbol"]),
                        tape_status=str(result["tape_status"]),
                        return_bps_value=result["return_bps"],
                        origin_epoch=result["origin_bar_epoch"],
                        reaction_epoch=result["reaction_bar_epoch"],
                    )
                    # Dual-tape: when the direct Herat paper market was also
                    # observed, log it as its OWN deduplicated HERAT_DIRECT row
                    # (XAU and HERAT primary rows stay untouched).
                    direct_status = result.get("herat_direct_tape_status")
                    if direct_status is not None:
                        _record_tape_observation(
                            "HERAT_DIRECT",
                            symbol_value="HERAT_PAPER_TOMORROW",
                            tape_status=str(direct_status),
                            return_bps_value=result.get("herat_direct_return_bps"),
                            origin_epoch=result.get("herat_direct_origin_bar_epoch"),
                            reaction_epoch=result.get(
                                "herat_direct_reaction_bar_epoch"
                            ),
                        )

                status = str(primary_result.get("tape_status") or "TAPE_PENDING")
                ret_bps = primary_result.get("return_bps")

                if counts_for_stats:
                    if status == "TAPE_CONFIRMED":
                        stats["confirmed"] += 1
                    elif status == "TAPE_REVERSED":
                        stats["reversed"] += 1
                    elif status == "TAPE_PRICED_IN_FLAT":
                        stats["priced_in_flat"] += 1
                    elif status == "TAPE_MOVED_NEUTRAL_DIR":
                        stats["neutral_moved"] += 1
                    else:
                        stats["pending"] += 1

                # Preserve Telegram publisher confirmation states on the legacy
                # column while still logging per-channel tape observations above.
                if prev_status not in (
                    "PENDING_CONFIRM",
                    "SUPPRESSED_NO_REACTION",
                    "CONFIRMED_BY_MARKET",
                ):
                    conn.execute(
                        """
                        UPDATE news_clusters
                        SET market_confirm_status = ?, market_confirm_bps = ?
                        WHERE cluster_id = ?
                        """,
                        (
                            status,
                            round(ret_bps, 2) if ret_bps is not None else None,
                            cluster_id,
                        ),
                    )
    except (sqlite3.Error, OSError, ValueError):
        return stats
    finally:
        ohlcv_conn.close()
    return stats


def build_news_pod_snapshot(
    db_path: Path | str = DEFAULT_NEWS_DB,
    *,
    as_of_epoch: int,
    freshness_sec: int = DEFAULT_FRESH_RUN_SEC,
) -> dict[str, Any]:
    """Build point-in-time news pod inputs for `global_macro_news_pod` & `iran_news_pod`."""

    path = Path(db_path)
    as_of_ts = int(as_of_epoch)
    default_pod = {
        "status": "NO_DATA",
        "stale": True,
        "freshness_sec": None,
        "shock_band_multiplier": 1.0,
        "directional_bias": 0.0,
        "horizon_bps": {str(h): 0.0 for h in POD_HORIZONS},
        "confidence": 0.0,
        "active_headline_count": 0,
        "bazaar_closure_alert": False,
        "top_headlines_fa": [],
        "summary_fa": "سرویس اخبار پیوسته هنوز داده ثبت نکرده است.",
        "effective_score": 0.0,
        "xau_effective_score": 0.0,
        "herat_effective_score": 0.0,
        "dominant_ladder": "NONE",
        "tape_confirmed_count": 0,
        "priced_in_filtered_count": 0,
        "neutral_moved_count": 0,
        "event_status_counts": {},
        "top_catalysts": [],
    }
    if not path.exists():
        return {
            "available": False,
            "as_of_epoch": as_of_ts,
            "last_run_epoch": None,
            "global_macro_news_pod": dict(default_pod),
            "iran_news_pod": dict(default_pod),
            "combined_shock_multiplier": 1.0,
        }

    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return {
            "available": False,
            "as_of_epoch": as_of_ts,
            "last_run_epoch": None,
            "global_macro_news_pod": dict(default_pod),
            "iran_news_pod": dict(default_pod),
            "combined_shock_multiplier": 1.0,
        }

    try:
        last_run_row = conn.execute(
            """
            SELECT ts_epoch, status
            FROM news_runs
            WHERE ts_epoch <= ?
            ORDER BY ts_epoch DESC
            LIMIT 1
            """,
            (as_of_ts,),
        ).fetchone()
        last_run_epoch = int(last_run_row["ts_epoch"]) if last_run_row is not None else None
        is_stale = (
            last_run_epoch is None or (as_of_ts - last_run_epoch) > freshness_sec
        )

        cluster_cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(news_clusters)").fetchall()
        }
        analysis_cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(news_analyses)").fetchall()
        }
        has_dedup_cols = "canonical_cluster_id" in cluster_cols and "novelty" in cluster_cols
        has_theme_cols = "event_theme" in analysis_cols and "escalation_level" in analysis_cols
        theme_select = (
            ", a.event_theme, a.escalation_level, a.market_surprise_score, a.effective_impact"
            if has_theme_cols
            else ""
        )
        dedup_filter = (
            " AND c.canonical_cluster_id IS NULL "
            "AND COALESCE(c.novelty, 'NEW_CATALYST') NOT IN ('DUPLICATE_REHASH', 'PRICE_RECAP_ONLY')"
            if has_dedup_cols
            else ""
        )
        theme_stats = compute_theme_sensitivity_table(conn, as_of_epoch=as_of_ts)
        extra_cluster_select = ", c.canonical_body, c.source_ids_json"
        if has_dedup_cols:
            extra_cluster_select += ", c.novelty"
        if "market_confirm_status" in cluster_cols:
            extra_cluster_select += ", c.market_confirm_status"
        if "market_confirm_bps" in cluster_cols:
            extra_cluster_select += ", c.market_confirm_bps"
        phase0a_select = ""
        for col_name in (
            "action_ladder",
            "xau_effective_score",
            "herat_effective_score",
            "event_status",
        ):
            if col_name in analysis_cols:
                phase0a_select += f", a.{col_name}"
        rows = conn.execute(
            f"""
            SELECT c.cluster_id, c.domain, c.canonical_title, c.published_epoch,
                   c.mention_count, c.max_reliability, c.is_bazaar_policy
                   {extra_cluster_select},
                   a.analyzed_epoch, a.relevance, a.category, a.horizon,
                   a.xau_direction, a.iran_fx_direction, a.abshodeh_direction,
                   a.impact_magnitude, a.volatility_risk, a.confidence,
                   a.bazaar_status_note_fa, a.summary_fa
                   {theme_select}{phase0a_select}
            FROM news_clusters c
            JOIN news_analyses a ON a.cluster_id = c.cluster_id
            WHERE c.published_epoch <= ?
              AND a.analyzed_epoch <= ?
              AND c.published_epoch >= ?
              AND a.relevance != 'NOISE'
              {dedup_filter}
            ORDER BY c.published_epoch DESC
            LIMIT 120
            """,
            (as_of_ts, as_of_ts, as_of_ts - 36 * 3600),
        ).fetchall()
        # Phase 0A.1: latest strictly causal per-channel tape observation. Rows
        # are folded oldest -> newest so the latest `checked_epoch <= as_of_ts`
        # wins for each `(cluster_id, channel)` pair. `clusters_with_any_obs`
        # records pairs that have ANY observation row (even strictly after
        # `as_of_ts`) so an early causal replay never falls back to a future
        # verdict stored on `news_clusters.market_confirm_status`.
        tape_obs: dict[tuple[int, str], dict[str, Any]] = {}
        clusters_with_any_obs: set[tuple[int, str]] = set()
        table_names = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            ).fetchall()
        }
        if "news_tape_observations" in table_names and rows:
            cluster_ids = [int(r["cluster_id"]) for r in rows]
            placeholders = ",".join("?" for _ in cluster_ids)
            for obs_key in conn.execute(
                f"""
                SELECT DISTINCT cluster_id, channel
                FROM news_tape_observations
                WHERE cluster_id IN ({placeholders})
                """,
                cluster_ids,
            ).fetchall():
                clusters_with_any_obs.add(
                    (int(obs_key[0]), str(obs_key[1]).upper())
                )
            for obs in conn.execute(
                f"""
                SELECT cluster_id, channel, tape_status, return_bps
                FROM news_tape_observations
                WHERE cluster_id IN ({placeholders})
                  AND checked_epoch <= ?
                ORDER BY checked_epoch ASC, obs_id ASC
                """,
                [*cluster_ids, as_of_ts],
            ).fetchall():
                tape_obs[(int(obs["cluster_id"]), str(obs["channel"]).upper())] = {
                    "tape_status": str(obs["tape_status"] or "").strip().upper(),
                    "return_bps": _safe_float(obs["return_bps"], 0.0),
                }
    except (sqlite3.Error, OSError, ValueError) as exc:
        # A corrupt/locked/unreadable news DB must degrade the news pods, never
        # crash the market pods that run beside them.
        return {
            "available": False,
            "degraded": True,
            "error": f"{type(exc).__name__}: {exc}",
            "as_of_epoch": as_of_ts,
            "last_run_epoch": None,
            "global_macro_news_pod": dict(default_pod),
            "iran_news_pod": dict(default_pod),
            "combined_shock_multiplier": 1.0,
        }
    finally:
        conn.close()

    # Phase 0A: pre-compute the 5-stage dual-channel score for every cluster so
    # both pods aggregate from one deterministic, fully auditable breakdown.
    scored_rows: list[dict[str, Any]] = []
    for r in rows:
        r_keys = set(r.keys())
        raw_theme = str(r["event_theme"] or "") if "event_theme" in r_keys else ""
        if raw_theme in EVENT_THEMES and raw_theme != "OTHER_THEME":
            ev_theme = raw_theme
        else:
            ev_theme = infer_event_theme(
                str(r["canonical_title"] or ""),
                str(r["canonical_body"] or "") if "canonical_body" in r_keys else "",
                str(r["category"] or "OTHER"),
            )
        esc_lvl = (
            str(r["escalation_level"] or "ROUTINE_IN_REGIME").upper()
            if "escalation_level" in r_keys
            else "ROUTINE_IN_REGIME"
        )
        tape_status = (
            str(r["market_confirm_status"] or "").strip().upper()
            if "market_confirm_status" in r_keys
            else ""
        )
        tape_bps = (
            _safe_float(r["market_confirm_bps"], 0.0)
            if "market_confirm_bps" in r_keys
            else 0.0
        )
        novelty = (
            str(r["novelty"] or "NEW_CATALYST")
            if "novelty" in r_keys
            else "NEW_CATALYST"
        )
        source_ids = (
            _coerce_source_ids(str(r["source_ids_json"] or "[]"))
            if "source_ids_json" in r_keys
            else []
        )
        cluster_id = int(r["cluster_id"])
        domain = str(r["domain"] or "GLOBAL").upper()
        title = str(r["canonical_title"] or "")
        body = str(r["canonical_body"] or "") if "canonical_body" in r_keys else ""
        raw_event_status = (
            str(r["event_status"] or "") if "event_status" in r_keys else ""
        )
        event_status = classify_event_status(
            title, body, raw_status=raw_event_status
        )
        # Strictly causal per-channel tape lookup:
        # 1. If a `checked_epoch <= as_of_ts` observation exists for `(cid, ch)`, use it.
        # 2. Else if ANY observation exists for `(cid, ch)` (strictly after `as_of_ts`),
        #    return `("", 0.0)` — never leak a future verdict from `news_clusters`.
        # 3. Else (truly legacy DB with no `news_tape_observations` for this channel),
        #    fall back to `news_clusters.market_confirm_*` ONLY for `primary_channel`.
        primary_channel = "XAU" if domain == "GLOBAL" else "HERAT"

        def _resolve_channel_tape(ch: str) -> tuple[str, float]:
            obs = tape_obs.get((cluster_id, ch))
            if obs is not None:
                return str(obs["tape_status"]), float(obs["return_bps"])
            if (cluster_id, ch) in clusters_with_any_obs:
                return "", 0.0
            if ch == primary_channel:
                return tape_status, tape_bps
            return "", 0.0

        xau_tape_status, xau_tape_bps = _resolve_channel_tape("XAU")
        herat_tape_status, herat_tape_bps = _resolve_channel_tape("HERAT")
        effective_tape_status = (
            xau_tape_status if primary_channel == "XAU" else herat_tape_status
        )
        effective_tape_bps = (
            xau_tape_bps if primary_channel == "XAU" else herat_tape_bps
        )
        age_sec = max(0, as_of_ts - int(r["published_epoch"]))
        scores = compute_five_stage_cluster_scores(
            title=title,
            body=body,
            domain=domain,
            category=str(r["category"] or "OTHER"),
            event_theme=ev_theme,
            escalation_level=esc_lvl,
            action_ladder=(
                str(r["action_ladder"] or "") if "action_ladder" in r_keys else ""
            ),
            xau_direction=str(r["xau_direction"] or "NEUTRAL"),
            iran_fx_direction=str(r["iran_fx_direction"] or "NEUTRAL"),
            abshodeh_direction=str(r["abshodeh_direction"] or "NEUTRAL"),
            impact_magnitude=_safe_float(r["impact_magnitude"], 0.0),
            novelty=novelty,
            source_ids=source_ids,
            mention_count=int(r["mention_count"] or 1),
            max_reliability=_safe_float(r["max_reliability"], 0.0),
            is_bazaar_policy=bool(r["is_bazaar_policy"]),
            theme_stat=theme_stats.get(ev_theme),
            tape_status=effective_tape_status,
            age_sec=float(age_sec),
            event_status=event_status,
            xau_tape_status=xau_tape_status,
            herat_tape_status=herat_tape_status,
        )
        scored_rows.append(
            {
                "cluster_id": cluster_id,
                "title": title,
                "event_theme": ev_theme,
                "category": str(r["category"] or ""),
                "event_status": str(scores["event_status"]),
                "is_factually_verified": bool(scores["is_factually_verified"]),
                "rumor_moving_tape": bool(scores["rumor_moving_tape"]),
                "tape_status": effective_tape_status,
                "tape_bps": round(effective_tape_bps, 2),
                "xau_tape_status": str(scores["xau_tape_status"]),
                "herat_tape_status": str(scores["herat_tape_status"]),
                "xau_tape_bps": round(xau_tape_bps, 2),
                "herat_tape_bps": round(herat_tape_bps, 2),
                "age_sec": age_sec,
                "action_ladder": str(scores["action_ladder"]),
                "xau_effective_score": float(scores["xau_effective_score"]),
                "herat_effective_score": float(scores["herat_effective_score"]),
                "m_ladder": float(scores["m_ladder"]),
                "m_novelty_src": float(scores["m_novelty_src"]),
                "m_novelty_src_xau": float(scores["m_novelty_src_xau"]),
                "m_novelty_src_herat": float(scores["m_novelty_src_herat"]),
                "m_theme_30d": float(scores["m_theme_30d"]),
                "m_tape": float(scores["m_tape"]),
                "m_tape_xau": float(scores["m_tape_xau"]),
                "m_tape_herat": float(scores["m_tape_herat"]),
                "m_event_status": float(scores["m_event_status"]),
                "w_xau": float(scores["w_xau"]),
                "w_herat": float(scores["w_herat"]),
            }
        )

    event_status_by_cluster = {
        int(item["cluster_id"]): str(item["event_status"]) for item in scored_rows
    }

    def _sublinear_aggregate(values: Sequence[float]) -> float:
        """Dominant-catalyst + sub-linear reinforcement (prevents weak-rumor stacking)."""

        pos = sorted((float(v) for v in values if float(v) > 0.0), reverse=True)
        neg = sorted((-float(v) for v in values if float(v) < 0.0), reverse=True)
        pos_agg = (
            min(1.0, pos[0] + 0.35 * sum(pos[1:]), 1.45 * pos[0]) if pos else 0.0
        )
        neg_agg = (
            min(1.0, neg[0] + 0.35 * sum(neg[1:]), 1.45 * neg[0]) if neg else 0.0
        )
        return round(_clip(pos_agg - neg_agg, -1.0, 1.0), 4)

    def _five_stage_pack(channel: str) -> dict[str, Any]:
        score_key = (
            "xau_effective_score" if channel == "GLOBAL" else "herat_effective_score"
        )
        weight_key = "w_xau" if channel == "GLOBAL" else "w_herat"
        tape_key = "xau_tape_status" if channel == "GLOBAL" else "herat_tape_status"
        tape_bps_key = "xau_tape_bps" if channel == "GLOBAL" else "herat_tape_bps"
        m_nov_key = (
            "m_novelty_src_xau" if channel == "GLOBAL" else "m_novelty_src_herat"
        )
        m_tape_key = "m_tape_xau" if channel == "GLOBAL" else "m_tape_herat"
        eff_values: list[float] = []
        ladder_totals: dict[str, float] = {}
        event_status_counts: dict[str, int] = {}
        tape_confirmed = 0
        priced_in = 0
        neutral_moved = 0
        catalysts: list[dict[str, Any]] = []
        for item in scored_rows:
            # Dual-channel isolation: zero-weight clusters never leak across pods.
            if float(item[weight_key]) <= 0.0:
                continue
            eff = float(item[score_key])
            eff_values.append(eff)
            status = str(item["event_status"])
            event_status_counts[status] = event_status_counts.get(status, 0) + 1
            if abs(eff) > 0.0:
                ladder_totals[item["action_ladder"]] = (
                    ladder_totals.get(item["action_ladder"], 0.0) + abs(eff)
                )
            item_tape_status = str(item[tape_key])
            if item_tape_status == "TAPE_CONFIRMED":
                tape_confirmed += 1
            elif item_tape_status == "TAPE_MOVED_NEUTRAL_DIR":
                neutral_moved += 1
            elif item_tape_status in ("TAPE_PRICED_IN_FLAT", "TAPE_REVERSED"):
                priced_in += 1
            catalysts.append(
                {
                    "cluster_id": int(item["cluster_id"]),
                    "title": str(item["title"]),
                    "action_ladder": str(item["action_ladder"]),
                    "tape_status": item_tape_status,
                    "tape_bps": float(item[tape_bps_key]),
                    "effective_score": round(eff, 4),
                    "age_min": round(float(item["age_sec"]) / 60.0, 1),
                    "m_ladder": float(item["m_ladder"]),
                    "m_novelty_src": float(item[m_nov_key]),
                    "m_theme_30d": float(item["m_theme_30d"]),
                    "m_tape": float(item[m_tape_key]),
                    "event_status": status,
                    "is_factually_verified": bool(item["is_factually_verified"]),
                }
            )
        catalysts.sort(key=lambda c: abs(float(c["effective_score"])), reverse=True)
        dominant = "NONE"
        if ladder_totals:
            dominant = max(ladder_totals.items(), key=lambda kv: kv[1])[0]
        agg = _sublinear_aggregate(eff_values)
        return {
            "effective_score": agg,
            "xau_effective_score": agg if channel == "GLOBAL" else 0.0,
            "herat_effective_score": agg if channel == "IRAN" else 0.0,
            "dominant_ladder": dominant,
            "tape_confirmed_count": tape_confirmed,
            "priced_in_filtered_count": priced_in,
            "neutral_moved_count": neutral_moved,
            "event_status_counts": event_status_counts,
            "top_catalysts": catalysts[:4],
        }

    def _aggregate_for_domain(target_domain: str) -> dict[str, Any]:
        weighted_dir = 0.0
        total_weight = 0.0
        high_dir = 0.0
        high_fx_dir = 0.0
        high_weight = 0.0
        high_count = 0
        high_top_title = ""
        high_best_score = -1.0
        max_vol_risk = 0.0
        max_imp_mag = 0.0
        bazaar_alert = False
        active_items: list[dict[str, Any]] = []

        for r in rows:
            domain = str(r["domain"])
            if target_domain == "GLOBAL" and domain != "GLOBAL":
                continue
            if target_domain == "IRAN" and domain != "IRAN":
                if str(r["category"]) != "GEOPOLITICS" or float(r["impact_magnitude"]) < 0.55:
                    continue

            age_sec = max(0, as_of_ts - int(r["published_epoch"]))
            h_type = str(r["horizon"])
            half_life = 18 * 3600.0 if h_type == "MULTIDAY" else 4 * 3600.0
            decay = math.exp(-math.log(2.0) * age_sec / half_life)

            r_keys = set(r.keys())
            row_event_status = event_status_by_cluster.get(
                int(r["cluster_id"]), "OCCURRED"
            )
            is_denied_or_cancelled = row_event_status in ("DENIED", "CANCELLED")
            raw_theme = str(r["event_theme"] or "") if "event_theme" in r_keys else ""
            if raw_theme in EVENT_THEMES and raw_theme != "OTHER_THEME":
                ev_theme = raw_theme
            else:
                ev_theme = infer_event_theme(
                    str(r["canonical_title"] or ""), "", str(r["category"] or "OTHER")
                )
            esc_lvl = (
                str(r["escalation_level"] or "ROUTINE_IN_REGIME").upper()
                if "escalation_level" in r_keys
                else "ROUTINE_IN_REGIME"
            )
            sens = float((theme_stats.get(ev_theme) or {}).get("market_sensitivity", 0.85))
            eff_sens = (
                max(sens, 0.85)
                if esc_lvl in ("REGIME_SHIFT", "DE_ESCALATION_SHIFT")
                else sens
            )

            imp_raw = _clip(float(r["impact_magnitude"]), 0.0, 1.0)
            vol_raw = _clip(float(r["volatility_risk"]), 0.0, 1.0)
            imp = _clip(imp_raw * eff_sens, 0.0, 1.0)
            vol_risk = _clip(vol_raw * (0.35 + 0.65 * eff_sens), 0.0, 1.0)
            conf = _clip(float(r["confidence"]), 0.1, 1.0)
            rel = _clip(float(r["max_reliability"]), 0.3, 1.0)
            multi_boost = 1.0 + 0.12 * min(4, max(0, int(r["mention_count"]) - 1))

            dir_str = (
                str(r["xau_direction"])
                if target_domain == "GLOBAL"
                else str(r["abshodeh_direction"])
            )
            sign = _direction_sign(dir_str)
            if is_denied_or_cancelled:
                # A denied/cancelled event must never push direction or shock.
                sign = 0.0
            weight = decay * (0.2 + imp) * conf * rel * multi_boost
            weighted_dir += sign * weight * imp
            total_weight += weight

            if (
                str(r["relevance"]).upper() == "HIGH"
                and age_sec <= 12 * 3600
                and not is_denied_or_cancelled
            ):
                high_count += 1
                high_dir += sign * weight * imp
                fx_sign = _direction_sign(str(r["iran_fx_direction"]))
                high_fx_dir += fx_sign * weight * imp
                high_weight += weight
                item_sc = weight * (imp + vol_risk)
                if item_sc > high_best_score:
                    high_best_score = item_sc
                    high_top_title = str(r["canonical_title"])

            if age_sec <= 3 * 3600 and not is_denied_or_cancelled:
                max_vol_risk = max(max_vol_risk, vol_risk * (0.6 + 0.4 * decay))
                max_imp_mag = max(max_imp_mag, imp * (0.6 + 0.4 * decay))

            note_fa = str(r["bazaar_status_note_fa"] or "")
            if (
                target_domain == "IRAN"
                and age_sec <= 12 * 3600
                and str(r["category"]) == "IRAN_GOLD_BAZAAR"
                and imp >= 0.50
                and row_event_status not in ("DENIED", "CANCELLED")
                and (
                    "تعطیل" in note_fa
                    or "توقف" in note_fa
                    or "تعطیل" in str(r["canonical_title"])
                )
            ):
                bazaar_alert = True

            active_items.append(
                {
                    "cluster_id": int(r["cluster_id"]),
                    "title": str(r["canonical_title"]),
                    "summary_fa": str(r["summary_fa"]),
                    "category": str(r["category"]),
                    "direction": dir_str,
                    "impact_magnitude": round(imp, 3),
                    "volatility_risk": round(vol_risk, 3),
                    "age_min": round(age_sec / 60.0, 1),
                    "bazaar_status_note_fa": note_fa,
                    "score": weight * (imp + vol_risk),
                }
            )

        active_items.sort(key=lambda x: float(x["score"]), reverse=True)
        bias = _clip(weighted_dir / max(0.35, total_weight), -1.0, 1.0)
        if is_stale:
            shock_mult = 1.0
        elif max_vol_risk >= 0.78 or max_imp_mag >= 0.80 or bazaar_alert:
            shock_mult = 1.30
        elif max_vol_risk >= 0.52 or max_imp_mag >= 0.55:
            shock_mult = 1.15
        else:
            shock_mult = 1.0

        h_scale = {"30m": 0.45, "60m": 0.75, "240m": 1.0}
        horizon_bps = {
            h: round(_clip(bias * 28.0 * h_scale.get(h, 1.0), -35.0, 35.0), 2)
            for h in POD_HORIZONS
        }
        status = "STALE" if is_stale else "OK"
        avg_conf = (
            _clip(0.45 + 0.35 * min(1.0, total_weight), 0.35, 0.85)
            if active_items
            else 0.50
        )
        top_summary = (
            active_items[0]["summary_fa"]
            if active_items
            else "وضعیت خبری آرام — بدون شوک معنادار"
        )
        return {
            "status": status,
            "stale": bool(is_stale),
            "freshness_sec": (as_of_ts - last_run_epoch) if last_run_epoch is not None else None,
            "shock_band_multiplier": shock_mult,
            "directional_bias": round(bias, 4),
            "horizon_bps": horizon_bps,
            "confidence": round(avg_conf, 3),
            "active_headline_count": len(active_items),
            "max_volatility_risk": round(max_vol_risk, 3),
            "bazaar_closure_alert": bool(bazaar_alert),
            "top_headlines_fa": [
                {k: v for k, v in item.items() if k != "score"}
                for item in active_items[:4]
            ],
            "summary_fa": top_summary,
            "high_impact_count": high_count,
            "high_top_title_fa": high_top_title,
            "high_xau_bias": (
                round(_clip(high_dir / max(0.35, high_weight), -1.0, 1.0), 4)
                if target_domain == "GLOBAL" and high_count > 0
                else 0.0
            ),
            "high_fx_bias": (
                round(_clip(high_fx_dir / max(0.35, high_weight), -1.0, 1.0), 4)
                if target_domain == "IRAN" and high_count > 0
                else 0.0
            ),
            "high_abshodeh_bias": (
                round(_clip(high_dir / max(0.35, high_weight), -1.0, 1.0), 4)
                if target_domain == "IRAN" and high_count > 0
                else 0.0
            ),
        }

    global_pack = _aggregate_for_domain("GLOBAL")
    iran_pack = _aggregate_for_domain("IRAN")
    # Phase 0A: attach the 5-stage dual-channel pack to each pod. A GLOBAL
    # Middle-East L3/L4 cluster (w_herat > 0) contributes to iran_news_pod, while
    # an IRAN domestic/CBI cluster (w_xau == 0.0) never pollutes the global pod.
    for pack, channel, score_key in (
        (global_pack, "GLOBAL", "xau_effective_score"),
        (iran_pack, "IRAN", "herat_effective_score"),
    ):
        phase0a_pack = _five_stage_pack(channel)
        pack.update(phase0a_pack)
        pack[score_key] = phase0a_pack["effective_score"]
    combined_mult = max(
        float(global_pack["shock_band_multiplier"]),
        float(iran_pack["shock_band_multiplier"]),
    )
    return {
        "available": True,
        "as_of_epoch": as_of_ts,
        "last_run_epoch": last_run_epoch,
        "global_macro_news_pod": global_pack,
        "iran_news_pod": iran_pack,
        "combined_shock_multiplier": combined_mult,
    }


HYBRID_AI_ROLE_BY_MODEL: dict[str, str] = {
    OPENROUTER_GPT_LUNA_MODEL_ID: "gpt_luna",
    OPENROUTER_CLAUDE_HAIKU_MODEL_ID: "claude_haiku",
    OPENROUTER_DEEPSEEK_MODEL_ID: "deepseek",
    OPENROUTER_DEEPSEEK_LEGACY_MODEL_ID: "deepseek",
    GEMINI_HELIUM_MODEL_ID: "gemini_helium",
    GEMINI_HELIUM_ALIAS_MODEL_ID: "gemini_helium",
    GEMINI_HYDROGEN_MODEL_ID: "gemini_hydrogen",
    GEMINI_NEON_MODEL_ID: "gemini_neon",
}
HYBRID_AI_ROLES: tuple[str, ...] = (
    "gpt_luna",
    "claude_haiku",
    "deepseek",
    "gemini_helium",
    "gemini_hydrogen",
    "gemini_neon",
    "other",
)


def _is_gemini_model_id(model_id: str) -> bool:
    """True for any Gemini model id written by either API surface."""

    value = str(model_id or "").strip()
    return value.startswith("models/gemini-") or value.lower().startswith(
        "google/gemini"
    )


def _build_hybrid_ai_usage_summary(
    conn: sqlite3.Connection,
    *,
    utc_date: str,
) -> dict[str, Any]:
    """Today's hybrid LLM spend grouped by role (OpenRouter vs Gemini tiers)."""

    roles: dict[str, dict[str, Any]] = {
        role: {
            "calls": 0,
            "prompt_tokens": 0,
            "candidates_tokens": 0,
            "thoughts_tokens": 0,
            "est_cost_usd": 0.0,
        }
        for role in HYBRID_AI_ROLES
    }
    total_cost = 0.0
    gemini_cost = 0.0
    openrouter_cost = 0.0
    try:
        rows = conn.execute(
            """
            SELECT model_id, prompt_tokens, candidates_tokens, thoughts_tokens
            FROM news_api_usage WHERE utc_date = ?
            """,
            (utc_date,),
        ).fetchall()
    except sqlite3.Error:
        rows = []

    for row in rows:
        model_id = str(row["model_id"] or "")
        role = HYBRID_AI_ROLE_BY_MODEL.get(model_id, "other")
        bucket = roles[role]
        prompt = int(row["prompt_tokens"] or 0)
        candidates = int(row["candidates_tokens"] or 0)
        thoughts = int(row["thoughts_tokens"] or 0)
        cost = estimate_call_cost_usd(
            model_id,
            prompt_tokens=prompt,
            candidates_tokens=candidates,
            thoughts_tokens=thoughts,
        )
        bucket["calls"] += 1
        bucket["prompt_tokens"] += prompt
        bucket["candidates_tokens"] += candidates
        bucket["thoughts_tokens"] += thoughts
        bucket["est_cost_usd"] = float(bucket["est_cost_usd"]) + cost
        total_cost += cost
        if _is_gemini_model_id(model_id):
            gemini_cost += cost
        else:
            openrouter_cost += cost

    for bucket in roles.values():
        bucket["est_cost_usd"] = round(float(bucket["est_cost_usd"]), 6)

    gemini_budget = _gemini_budget_block(_connection_db_path(conn), utc_date=utc_date)

    summary: dict[str, Any] = {
        "utc_date": utc_date,
        "total_est_cost_usd": round(total_cost, 6),
        "gemini_total_est_cost_usd": round(gemini_cost, 6),
        "openrouter_total_est_cost_usd": round(openrouter_cost, 6),
        "gemini_budget": gemini_budget,
        "roles": roles,
    }
    summary.update(roles)
    return summary


def _connection_db_path(conn: sqlite3.Connection) -> str | None:
    """Filesystem path behind a SQLite connection (``None`` for in-memory)."""

    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if str(row[1] if not isinstance(row, sqlite3.Row) else row["name"]) == "main":
                path = str(row[2] if not isinstance(row, sqlite3.Row) else row["file"])
                return path or None
    except (sqlite3.Error, IndexError, TypeError, ValueError):
        return None
    return None


def build_news_dashboard_summary(
    db_path: Path | str = DEFAULT_NEWS_DB,
    *,
    as_of_epoch: int | None = None,
) -> dict[str, Any]:
    """Build rich dashboard & backtest study summary from `news_intel.sqlite3`."""

    path = Path(db_path)
    now_ts = int(as_of_epoch if as_of_epoch is not None else time.time())
    if not path.exists():
        return {"available": False, "db_path": str(path)}

    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return {"available": False, "db_path": str(path)}

    try:
        pod_snap = build_news_pod_snapshot(path, as_of_epoch=now_ts)
        utc_date = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%d")

        cluster_cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(news_clusters)").fetchall()
        }
        has_dedup_cols = "canonical_cluster_id" in cluster_cols and "novelty" in cluster_cols
        has_tg_cols = "telegram_sent_epoch" in cluster_cols

        counts_row = conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM news_raw_items) AS raw_total,
                (SELECT COUNT(*) FROM news_raw_items WHERE filter_status = 'KEPT') AS raw_kept,
                (SELECT COUNT(*) FROM news_clusters) AS cluster_total,
                (SELECT COUNT(*) FROM news_analyses) AS analysis_total
            """
        ).fetchone()
        counts: dict[str, Any] = dict(counts_row) if counts_row is not None else {}
        if has_dedup_cols:
            extra_counts = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN c.canonical_cluster_id IS NULL
                              AND COALESCE(c.novelty, 'NEW_CATALYST') IN ('NEW_CATALYST', 'MATERIAL_UPDATE')
                              AND a.relevance = 'HIGH' THEN 1 ELSE 0 END) AS high_unique,
                    SUM(CASE WHEN c.canonical_cluster_id IS NULL
                              AND COALESCE(c.novelty, 'NEW_CATALYST') IN ('NEW_CATALYST', 'MATERIAL_UPDATE')
                              AND a.relevance = 'MEDIUM' THEN 1 ELSE 0 END) AS medium_unique,
                    SUM(CASE WHEN c.canonical_cluster_id IS NULL
                              AND COALESCE(c.novelty, 'NEW_CATALYST') IN ('NEW_CATALYST', 'MATERIAL_UPDATE')
                              AND a.relevance = 'LOW' THEN 1 ELSE 0 END) AS low_unique,
                    SUM(CASE WHEN a.relevance = 'NOISE' THEN 1 ELSE 0 END) AS noise_count,
                    SUM(CASE WHEN c.canonical_cluster_id IS NOT NULL
                              OR c.novelty IN ('DUPLICATE_REHASH', 'PRICE_RECAP_ONLY') THEN 1 ELSE 0 END) AS duplicates_merged
                FROM news_clusters c
                LEFT JOIN news_analyses a ON a.cluster_id = c.cluster_id
                """
            ).fetchone()
            if extra_counts is not None:
                counts.update({k: int(extra_counts[k] or 0) for k in extra_counts.keys()})
        if has_tg_cols:
            tg_counts = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN telegram_sent_epoch IS NOT NULL AND telegram_sent_epoch > 0 THEN 1 ELSE 0 END) AS telegram_sent_count,
                    SUM(CASE WHEN telegram_sent_epoch IS NOT NULL AND telegram_sent_epoch < 0 THEN 1 ELSE 0 END) AS telegram_suppressed_count
                FROM news_clusters
                """
            ).fetchone()
            if tg_counts is not None:
                counts.update({k: int(tg_counts[k] or 0) for k in tg_counts.keys()})

        budget_row = conn.execute(
            """
            SELECT COUNT(*) AS calls_today,
                   COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                   COALESCE(SUM(candidates_tokens), 0) AS candidates_tokens,
                   COALESCE(SUM(thoughts_tokens), 0) AS thoughts_tokens,
                   SUM(CASE WHEN status = 'ERROR' THEN 1 ELSE 0 END) AS err_today
            FROM news_api_usage WHERE utc_date = ? AND model_id = ?
            """,
            (utc_date, GEMINI_MODEL_ID),
        ).fetchone()
        hybrid_ai = _build_hybrid_ai_usage_summary(conn, utc_date=utc_date)

        last_run = conn.execute(
            "SELECT * FROM news_runs ORDER BY ts_epoch DESC LIMIT 1"
        ).fetchone()
        source_health: list[dict[str, Any]] = []
        if last_run is not None:
            try:
                source_health = list(json.loads(str(last_run["source_health_json"])))
            except json.JSONDecodeError:
                source_health = []

        has_confirm_cols = "market_confirm_status" in cluster_cols and "market_confirm_bps" in cluster_cols
        theme_stats = compute_theme_sensitivity_table(conn, as_of_epoch=now_ts)
        select_extra = (
            ", c.story_key, c.novelty, c.canonical_cluster_id"
            ", (SELECT COUNT(*) FROM news_clusters ch WHERE ch.canonical_cluster_id = c.cluster_id) AS child_dups"
            if has_dedup_cols
            else ""
        )
        select_confirm = (
            ", c.market_confirm_status, c.market_confirm_bps" if has_confirm_cols else ""
        )
        select_tg = (
            ", c.telegram_sent_epoch, c.telegram_message_id" if has_tg_cols else ""
        )
        where_primary = (
            "WHERE c.canonical_cluster_id IS NULL AND COALESCE(c.novelty, 'NEW_CATALYST') != 'PRICE_RECAP_ONLY'"
            if has_dedup_cols
            else ""
        )
        recent_rows = conn.execute(
            f"""
            SELECT c.cluster_id, c.domain, c.canonical_title, c.published_epoch,
                   c.mention_count, c.source_ids_json, c.is_bazaar_policy
                   {select_extra}
                   {select_confirm}
                   {select_tg},
                   a.*
            FROM news_clusters c
            JOIN news_analyses a ON a.cluster_id = c.cluster_id
            {where_primary}
            ORDER BY c.published_epoch DESC
            LIMIT 120
            """
        ).fetchall()

        recent_feed: list[dict[str, Any]] = []
        cluster_ids = [int(r["cluster_id"]) for r in recent_rows]
        impacts_by_cluster: dict[int, dict[str, dict[str, Any]]] = {}
        if cluster_ids:
            placeholders = ",".join("?" for _ in cluster_ids)
            imp_rows = conn.execute(
                f"""
                SELECT cluster_id, symbol, horizon_label, actual_outcome, return_bps, ai_hit
                FROM news_market_impacts
                WHERE cluster_id IN ({placeholders})
                  AND symbol IN ('XAUUSD', 'ABSHODEH_PAPER_TOMORROW')
                """,
                cluster_ids,
            ).fetchall()
            for ir in imp_rows:
                cid = int(ir["cluster_id"])
                sym = str(ir["symbol"])
                hl = str(ir["horizon_label"])
                impacts_by_cluster.setdefault(cid, {})[f"{sym}:{hl}"] = {
                    "outcome": str(ir["actual_outcome"]),
                    "return_bps": ir["return_bps"],
                    "ai_hit": ir["ai_hit"],
                }

        row_keys = set(recent_rows[0].keys()) if recent_rows else set()
        for r in recent_rows:
            cid = int(r["cluster_id"])
            try:
                srcs = json.loads(str(r["source_ids_json"]))
            except json.JSONDecodeError:
                srcs = []
            primary_sym = (
                "XAUUSD" if str(r["domain"]) == "GLOBAL" else "ABSHODEH_PAPER_TOMORROW"
            )
            imp_map = impacts_by_cluster.get(cid, {})
            tg_ep = r["telegram_sent_epoch"] if "telegram_sent_epoch" in row_keys else None
            mentions = int(r["mention_count"] or 1)
            child_dups = int(r["child_dups"] or 0) if "child_dups" in row_keys else 0
            recent_feed.append(
                {
                    "cluster_id": cid,
                    "domain": str(r["domain"]),
                    "title": str(r["canonical_title"]),
                    "summary_fa": str(r["summary_fa"]),
                    "headline_fa": str(r["headline_fa"] or "") if "headline_fa" in row_keys else "",
                    "news_detail_fa": str(r["news_detail_fa"] or "") if "news_detail_fa" in row_keys else "",
                    "why_important_fa": str(r["why_important_fa"] or "") if "why_important_fa" in row_keys else "",
                    "gemini_analysis_fa": str(r["gemini_analysis_fa"] or "") if "gemini_analysis_fa" in row_keys else "",
                    "telegram_worthy": bool(r["telegram_worthy"]) if "telegram_worthy" in row_keys else (str(r["relevance"]) == "HIGH"),
                    "event_theme": (
                        str(r["event_theme"] or "")
                        if ("event_theme" in row_keys and str(r["event_theme"] or "") in EVENT_THEMES and str(r["event_theme"] or "") != "OTHER_THEME")
                        else infer_event_theme(str(r["canonical_title"]), "", str(r["category"]))
                    ),
                    "event_theme_fa": EVENT_THEME_LABELS_FA.get(
                        str(r["event_theme"] or "")
                        if ("event_theme" in row_keys and str(r["event_theme"] or "") in EVENT_THEMES and str(r["event_theme"] or "") != "OTHER_THEME")
                        else infer_event_theme(str(r["canonical_title"]), "", str(r["category"])),
                        "سایر موضوعات خبری",
                    ),
                    "escalation_level": (
                        str(r["escalation_level"] or "ROUTINE_IN_REGIME")
                        if "escalation_level" in row_keys
                        else "ROUTINE_IN_REGIME"
                    ),
                    "market_surprise_score": (
                        r["market_surprise_score"]
                        if "market_surprise_score" in row_keys
                        else None
                    ),
                    "effective_impact": (
                        r["effective_impact"]
                        if "effective_impact" in row_keys
                        else None
                    ),
                    "market_confirm_status": (
                        str(r["market_confirm_status"] or "")
                        if "market_confirm_status" in row_keys
                        else ""
                    ),
                    "market_confirm_bps": (
                        r["market_confirm_bps"]
                        if "market_confirm_bps" in row_keys
                        else None
                    ),
                    "bazaar_status_note_fa": str(r["bazaar_status_note_fa"]),
                    "published_utc": _utc_iso(int(r["published_epoch"])),
                    "published_epoch": int(r["published_epoch"]),
                    "age_min": round(max(0, now_ts - int(r["published_epoch"])) / 60.0, 1),
                    "mentions": mentions,
                    "merged_duplicates": max(0, mentions - 1) + child_dups,
                    "sources": srcs,
                    "relevance": str(r["relevance"]),
                    "category": str(r["category"]),
                    "horizon": str(r["horizon"]),
                    "xau_direction": str(r["xau_direction"]),
                    "iran_fx_direction": str(r["iran_fx_direction"]),
                    "abshodeh_direction": str(r["abshodeh_direction"]),
                    "impact_magnitude": float(r["impact_magnitude"]),
                    "volatility_risk": float(r["volatility_risk"]),
                    "prob_up": r["prob_up"] if "prob_up" in row_keys else None,
                    "prob_down": r["prob_down"] if "prob_down" in row_keys else None,
                    "prob_range": r["prob_range"] if "prob_range" in row_keys else None,
                    "is_bazaar_policy": bool(r["is_bazaar_policy"]),
                    "story_key": str(r["story_key"] or "") if "story_key" in row_keys else "",
                    "novelty": str(r["novelty"] or "NEW_CATALYST") if "novelty" in row_keys else "NEW_CATALYST",
                    "telegram_sent": bool(tg_ep is not None and int(tg_ep) > 0),
                    "telegram_suppressed": bool(tg_ep is not None and int(tg_ep) < 0),
                    "impact_30m": imp_map.get(f"{primary_sym}:30m"),
                    "impact_60m": imp_map.get(f"{primary_sym}:60m"),
                    "impact_4h": imp_map.get(f"{primary_sym}:4h"),
                }
            )

        if has_dedup_cols:
            score_rows = conn.execute(
                """
                SELECT i.horizon_label, i.horizon_sec, i.symbol,
                       COUNT(*) AS total_rows,
                       SUM(CASE WHEN i.actual_outcome IN ('INCREASE', 'DECREASE', 'NO_EFFECT') THEN 1 ELSE 0 END) AS settled_rows,
                       SUM(CASE WHEN i.actual_outcome = 'INCREASE' THEN 1 ELSE 0 END) AS increase_cnt,
                       SUM(CASE WHEN i.actual_outcome = 'DECREASE' THEN 1 ELSE 0 END) AS decrease_cnt,
                       SUM(CASE WHEN i.actual_outcome = 'NO_EFFECT' THEN 1 ELSE 0 END) AS no_effect_cnt,
                       AVG(CASE WHEN i.return_bps IS NOT NULL THEN ABS(i.return_bps) END) AS avg_abs_bps,
                       SUM(CASE WHEN i.ai_hit = 1 THEN 1 ELSE 0 END) AS ai_hits,
                       SUM(CASE WHEN i.ai_hit IN (0, 1) THEN 1 ELSE 0 END) AS ai_graded
                FROM news_market_impacts i
                JOIN news_clusters c ON c.cluster_id = i.cluster_id
                WHERE c.canonical_cluster_id IS NULL
                  AND COALESCE(c.novelty, 'NEW_CATALYST') NOT IN ('DUPLICATE_REHASH', 'PRICE_RECAP_ONLY')
                GROUP BY i.horizon_label, i.horizon_sec, i.symbol
                ORDER BY i.symbol ASC, i.horizon_sec ASC
                """
            ).fetchall()
        else:
            score_rows = conn.execute(
                """
                SELECT horizon_label, horizon_sec, symbol,
                       COUNT(*) AS total_rows,
                       SUM(CASE WHEN actual_outcome IN ('INCREASE', 'DECREASE', 'NO_EFFECT') THEN 1 ELSE 0 END) AS settled_rows,
                       SUM(CASE WHEN actual_outcome = 'INCREASE' THEN 1 ELSE 0 END) AS increase_cnt,
                       SUM(CASE WHEN actual_outcome = 'DECREASE' THEN 1 ELSE 0 END) AS decrease_cnt,
                       SUM(CASE WHEN actual_outcome = 'NO_EFFECT' THEN 1 ELSE 0 END) AS no_effect_cnt,
                       AVG(CASE WHEN return_bps IS NOT NULL THEN ABS(return_bps) END) AS avg_abs_bps,
                       SUM(CASE WHEN ai_hit = 1 THEN 1 ELSE 0 END) AS ai_hits,
                       SUM(CASE WHEN ai_hit IN (0, 1) THEN 1 ELSE 0 END) AS ai_graded
                FROM news_market_impacts
                GROUP BY horizon_label, horizon_sec, symbol
                ORDER BY symbol ASC, horizon_sec ASC
                """
            ).fetchall()

        scorecard: list[dict[str, Any]] = []
        for sr in score_rows:
            graded = int(sr["ai_graded"] or 0)
            hits = int(sr["ai_hits"] or 0)
            scorecard.append(
                {
                    "symbol": str(sr["symbol"]),
                    "horizon_label": str(sr["horizon_label"]),
                    "total": int(sr["total_rows"] or 0),
                    "settled": int(sr["settled_rows"] or 0),
                    "increase": int(sr["increase_cnt"] or 0),
                    "decrease": int(sr["decrease_cnt"] or 0),
                    "no_effect": int(sr["no_effect_cnt"] or 0),
                    "avg_abs_bps": (
                        round(float(sr["avg_abs_bps"]), 1)
                        if sr["avg_abs_bps"] is not None
                        else None
                    ),
                    "ai_hits": hits,
                    "ai_graded": graded,
                    "ai_hit_pct": round(100.0 * hits / graded, 1) if graded > 0 else None,
                }
            )
    finally:
        conn.close()

    # Legacy XAU cloud strategist was removed in the V3.3 migration; the
    # dashboard summary keeps the same key with an explicit unavailable state.
    xau_strat: dict[str, Any] = {"available": False, "status": "MIGRATED_TO_V33"}

    return {
        "available": True,
        "db_path": str(path),
        "generated_utc": _utc_iso(now_ts),
        "last_run_epoch": pod_snap.get("last_run_epoch"),
        "last_run_utc": (
            _utc_iso(int(pod_snap["last_run_epoch"]))
            if pod_snap.get("last_run_epoch")
            else None
        ),
        "counts": counts,
        "budget": {
            "utc_date": utc_date,
            "daily_cap": DEFAULT_DAILY_CALL_CAP,
            "calls_today": int(budget_row["calls_today"] or 0),
            "errors_today": int(budget_row["err_today"] or 0),
            "prompt_tokens": int(budget_row["prompt_tokens"] or 0),
            "candidates_tokens": int(budget_row["candidates_tokens"] or 0),
            "thoughts_tokens": int(budget_row["thoughts_tokens"] or 0),
        },
        "global_macro_news_pod": pod_snap["global_macro_news_pod"],
        "iran_news_pod": pod_snap["iran_news_pod"],
        "combined_shock_multiplier": pod_snap["combined_shock_multiplier"],
        "xau_strategist": xau_strat,
        "hybrid_ai": hybrid_ai,
        "source_health": source_health,
        "recent_feed": recent_feed,
        "scorecard": scorecard,
        "theme_sensitivity": sorted(
            theme_stats.values(),
            key=lambda row: (-int(row["n_settled"]), float(row["market_sensitivity"])),
        ),
    }


def _atomic_write_json(path: Path | str, payload: Mapping[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)


def run_news_intel_cycle(
    *,
    db_path: Path | str = DEFAULT_NEWS_DB,
    latest_json_path: Path | str = DEFAULT_NEWS_LATEST_JSON,
    env_path: Path | str = DEFAULT_NEWS_ENV_PATH,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    sidecar_path: Path | str = DEFAULT_MACRO_SIDECAR,
    macro_calendar_db_path: Path | str = DEFAULT_MACRO_CALENDAR_DB,
    sources: Sequence[NewsSourceSpec] = NEWS_SOURCES,
    scrape: bool = True,
    analyze: bool = True,
    settle: bool = True,
    now_epoch: int | None = None,
    daily_call_cap: int = DEFAULT_DAILY_CALL_CAP,
    max_calls_per_cycle: int = DEFAULT_MAX_CALLS_PER_CYCLE,
) -> dict[str, Any]:
    """Execute one full continuous news intelligence cycle safely and atomically."""

    t0 = time.monotonic()
    now_ts = int(now_epoch if now_epoch is not None else time.time())
    store = NewsIntelStore(db_path)

    radar_events: list[dict[str, Any]] = []
    try:
        radar_events = load_approaching_macro_radar(
            macro_calendar_db_path, now_epoch=now_ts
        )
    except Exception:  # noqa: BLE001 - fail-open radar lookup
        radar_events = []

    all_candidates: list[RawNewsCandidate] = []
    source_health: list[dict[str, Any]] = []

    if scrape:
        for src in sources:
            cands, err = fetch_source_candidates(src, now_epoch=now_ts)
            source_health.append(
                {
                    "source_id": src.source_id,
                    "title_fa": src.title_fa,
                    "domain": src.domain,
                    "status": "ERROR" if err else "OK",
                    "fetched": len(cands),
                    "error": err or "",
                }
            )
            all_candidates.extend(cands)

        for radar_src, _radar_ev in build_dynamic_radar_sources(
            radar_events, store, now_epoch=now_ts
        ):
            cands, err = fetch_source_candidates(radar_src, now_epoch=now_ts)
            source_health.append(
                {
                    "source_id": radar_src.source_id,
                    "title_fa": radar_src.title_fa,
                    "domain": radar_src.domain,
                    "status": "ERROR" if err else "OK",
                    "fetched": len(cands),
                    "error": err or "",
                }
            )
            all_candidates.extend(cands)

        cal_cands = extract_calendar_candidates(sidecar_path, now_epoch=now_ts)
        source_health.append(
            {
                "source_id": CALENDAR_SOURCE.source_id,
                "title_fa": CALENDAR_SOURCE.title_fa,
                "domain": "BOTH",
                "status": "OK" if Path(sidecar_path).exists() else "MISSING",
                "fetched": len(cal_cands),
                "error": "",
            }
        )
        all_candidates.extend(cal_cands)

    ingest_stats = store.ingest_candidates(
        all_candidates, now_epoch=now_ts, radar_events=radar_events
    )

    ai_stats: dict[str, Any] = {"calls": 0, "analyzed": 0, "status": "SKIPPED"}
    if analyze:
        gemini_api_key = load_gemini_api_key(env_path)
        openrouter_api_key = load_openrouter_api_key(env_path)
        if openrouter_api_key:
            ai_stats = analyze_pending_clusters_hybrid(
                store,
                now_epoch=now_ts,
                openrouter_api_key=openrouter_api_key,
                gemini_api_key=gemini_api_key,
                daily_call_cap=daily_call_cap,
                max_calls_per_cycle=max_calls_per_cycle,
                gate_uncorroborated_tier2=True,
                radar_events=radar_events,
            )
        else:
            ai_stats = analyze_pending_clusters_with_gemini(
                store,
                now_epoch=now_ts,
                api_key=gemini_api_key,
                daily_call_cap=daily_call_cap,
                max_calls_per_cycle=max_calls_per_cycle,
                gate_uncorroborated_tier2=True,
                radar_events=radar_events,
            )

    settled_count = 0
    tape_confirm_stats: dict[str, int] = {
        "checked": 0,
        "confirmed": 0,
        "priced_in_flat": 0,
        "reversed": 0,
        "pending": 0,
    }
    if settle:
        settled_count = settle_news_market_impacts(
            store, ohlcv_db_path=ohlcv_db_path, now_epoch=now_ts
        )
        # Phase 0A live 5-15m tape confirmation: fail-open, never blocks a cycle.
        try:
            tape_confirm_stats = update_cluster_tape_confirmations(
                store, ohlcv_db_path=ohlcv_db_path, now_epoch=now_ts
            )
        except Exception:  # noqa: BLE001 - news cycle must never crash
            tape_confirm_stats = {
                "checked": 0,
                "confirmed": 0,
                "priced_in_flat": 0,
                "reversed": 0,
                "pending": 0,
                "error": 1,
            }

    duration_ms = int((time.monotonic() - t0) * 1000)
    ok_sources = sum(1 for sh in source_health if sh["status"] == "OK")
    run_status = "OK" if (not scrape or ok_sources > 0) else "ALL_SOURCES_FAILED"

    store.record_run(
        now_epoch=now_ts,
        status=run_status,
        fetched_count=ingest_stats["received"],
        kept_count=ingest_stats["kept_new"],
        new_clusters=ingest_stats["new_clusters"],
        analyzed_count=int(ai_stats.get("analyzed", 0)),
        settled_count=settled_count,
        source_health=source_health,
        duration_ms=duration_ms,
    )

    summary = build_news_dashboard_summary(db_path, as_of_epoch=now_ts)
    summary["active_macro_radar"] = [
        {
            "radar_key": str(ev.get("radar_key") or ""),
            "country": str(ev.get("country") or ""),
            "theme": str(ev.get("theme") or ""),
            "title_en": str(ev.get("title_en") or ""),
            "importance": str(ev.get("importance") or ""),
            "stage": str(ev.get("stage") or ""),
            "hours_to_event": ev.get("hours_to_event"),
            "refresh_interval_sec": ev.get("refresh_interval_sec"),
        }
        for ev in radar_events
    ]
    summary["last_cycle"] = {
        "status": run_status,
        "duration_ms": duration_ms,
        "ingest": ingest_stats,
        "gemini": ai_stats,
        "settled_count": settled_count,
        "tape_confirm": tape_confirm_stats,
    }
    _atomic_write_json(latest_json_path, summary)
    return summary


def retro_consolidate_recent_clusters(
    db_path: Path | str = DEFAULT_NEWS_DB,
    *,
    lookback_sec: int = 48 * 3600,
    now_epoch: int | None = None,
) -> dict[str, int]:
    """Idempotently retroactively merge duplicate & recap clusters in SQLite."""

    now_ts = int(now_epoch if now_epoch is not None else time.time())
    store = NewsIntelStore(db_path)
    stats = {"scanned": 0, "marked_recap": 0, "merged_duplicates": 0, "downgraded_high": 0}

    with store._connect() as conn:
        rows = conn.execute(
            """
            SELECT c.cluster_id, c.domain, c.canonical_title, c.canonical_body,
                   c.tokens_json, c.published_epoch, c.mention_count,
                   c.source_ids_json, c.is_bazaar_policy, c.needs_analysis,
                   c.novelty, c.canonical_cluster_id,
                   a.relevance AS analysis_relevance
            FROM news_clusters c
            LEFT JOIN news_analyses a ON a.cluster_id = c.cluster_id
            WHERE c.published_epoch >= ?
            ORDER BY c.published_epoch ASC, c.cluster_id ASC
            """,
            (now_ts - int(lookback_sec),),
        ).fetchall()

        primaries: list[dict[str, Any]] = []
        for row in rows:
            stats["scanned"] += 1
            cid = int(row["cluster_id"])
            title = str(row["canonical_title"] or "")
            body = str(row["canonical_body"] or "")
            pub_ep = int(row["published_epoch"])
            try:
                src_ids = list(json.loads(str(row["source_ids_json"] or "[]")))
            except json.JSONDecodeError:
                src_ids = []
            try:
                toks = set(json.loads(str(row["tokens_json"] or "[]")))
            except json.JSONDecodeError:
                toks = _tokenize_for_dedup(f"{title} {body[:400]}")

            raw_row = conn.execute(
                """
                SELECT source_id, source_type, tier, reliability, language, external_id, url, raw_meta_json
                FROM news_raw_items WHERE cluster_id = ? ORDER BY raw_id ASC LIMIT 1
                """,
                (cid,),
            ).fetchone()
            src_id = str(raw_row["source_id"]) if raw_row is not None else (str(src_ids[0]) if src_ids else "")
            try:
                raw_meta = json.loads(str(raw_row["raw_meta_json"])) if raw_row is not None else {}
            except (json.JSONDecodeError, TypeError):
                raw_meta = {}
            if src_id.startswith("rss_gnews_") and not raw_meta.get("gnews_publisher"):
                _, inferred_pub = _split_gnews_publisher(title)
                if inferred_pub:
                    raw_meta["gnews_publisher"] = inferred_pub

            cand = RawNewsCandidate(
                source_id=src_id,
                external_id=str(raw_row["external_id"]) if raw_row is not None else str(cid),
                domain=str(row["domain"]),
                source_type=str(raw_row["source_type"]) if raw_row is not None else "rss",
                tier=int(raw_row["tier"]) if raw_row is not None else 2,
                reliability=float(raw_row["reliability"]) if raw_row is not None else 0.85,
                language=str(raw_row["language"]) if raw_row is not None else "en",
                url=str(raw_row["url"]) if raw_row is not None else "",
                title=title,
                body=body,
                published_epoch=pub_ep,
                raw_meta=raw_meta,
            )
            _, keep, is_bazaar, reason = score_relevance_and_filter(cand)
            eff_domain = _resolve_effective_domain(cand, is_bazaar)

            if not keep and reason.startswith(
                ("price_recap_", "untrusted_gnews_publisher", "noise_")
            ):
                if str(row["novelty"] or "") != "PRICE_RECAP_ONLY":
                    conn.execute(
                        "UPDATE news_clusters SET novelty = 'PRICE_RECAP_ONLY', needs_analysis = 0 WHERE cluster_id = ?",
                        (cid,),
                    )
                    stats["marked_recap"] += 1
                if str(row["analysis_relevance"] or "") == "HIGH":
                    conn.execute(
                        "UPDATE news_analyses SET relevance = 'LOW' WHERE cluster_id = ?",
                        (cid,),
                    )
                    stats["downgraded_high"] += 1
                continue

            if row["canonical_cluster_id"] is not None:
                continue

            concepts = _extract_concept_tokens(f"{title} {body[:160]}")
            matched_pri: dict[str, Any] | None = None
            for pri in primaries:
                if _should_merge_clusters(
                    title,
                    toks,
                    concepts,
                    eff_domain,
                    pri["title"],
                    pri["tokens"],
                    pri["concepts"],
                    pri["domain"],
                    pub_ep - pri["published_epoch"],
                ):
                    matched_pri = pri
                    break

            if matched_pri is not None:
                pri_id = int(matched_pri["cluster_id"])
                for s in src_ids:
                    if s not in matched_pri["source_ids"]:
                        matched_pri["source_ids"].append(s)
                matched_pri["mention_count"] += max(1, int(row["mention_count"] or 1))
                conn.execute(
                    """
                    UPDATE news_clusters
                    SET source_ids_json = ?, mention_count = ?
                    WHERE cluster_id = ?
                    """,
                    (
                        json.dumps(matched_pri["source_ids"], ensure_ascii=False),
                        matched_pri["mention_count"],
                        pri_id,
                    ),
                )
                conn.execute(
                    """
                    UPDATE news_clusters
                    SET canonical_cluster_id = ?, novelty = 'DUPLICATE_REHASH', needs_analysis = 0
                    WHERE cluster_id = ?
                    """,
                    (pri_id, cid),
                )
                if str(row["analysis_relevance"] or "") == "HIGH":
                    conn.execute(
                        "UPDATE news_analyses SET relevance = 'LOW' WHERE cluster_id = ?",
                        (cid,),
                    )
                    stats["downgraded_high"] += 1
                stats["merged_duplicates"] += 1
            else:
                if eff_domain != str(row["domain"]):
                    conn.execute(
                        "UPDATE news_clusters SET domain = ? WHERE cluster_id = ?",
                        (eff_domain, cid),
                    )
                primaries.append(
                    {
                        "cluster_id": cid,
                        "domain": eff_domain,
                        "title": title,
                        "published_epoch": pub_ep,
                        "tokens": toks,
                        "concepts": concepts,
                        "source_ids": list(src_ids),
                        "mention_count": int(row["mention_count"] or 1),
                    }
                )
    return stats


def backfill_event_themes(
    db_path: Path | str = DEFAULT_NEWS_DB,
    *,
    now_epoch: int | None = None,
) -> int:
    """Idempotently populate `event_theme`, `escalation_level`, & `effective_impact`."""

    now_ts = int(now_epoch if now_epoch is not None else time.time())
    store = NewsIntelStore(db_path)
    updated = 0
    with store._connect() as conn:
        theme_stats = compute_theme_sensitivity_table(conn, as_of_epoch=now_ts)
        rows = conn.execute(
            """
            SELECT a.analysis_id, a.cluster_id, a.category, a.relevance,
                   a.impact_magnitude, a.event_theme, a.escalation_level,
                   a.market_surprise_score, a.effective_impact,
                   c.canonical_title, c.canonical_body, c.canonical_cluster_id, c.novelty
            FROM news_analyses a
            JOIN news_clusters c ON c.cluster_id = a.cluster_id
            WHERE a.event_theme IS NULL
               OR a.event_theme = ''
               OR a.event_theme = 'OTHER_THEME'
               OR a.effective_impact IS NULL
            """
        ).fetchall()
        for r in rows:
            cur_th = str(r["event_theme"] or "").strip().upper()
            if cur_th in EVENT_THEMES and cur_th != "OTHER_THEME":
                theme = cur_th
            else:
                theme = infer_event_theme(
                    str(r["canonical_title"] or ""),
                    str(r["canonical_body"] or ""),
                    str(r["category"] or "OTHER"),
                )
            imp_mag = _clip(_safe_float(r["impact_magnitude"], 0.0), 0.0, 1.0)
            esc_lvl = str(r["escalation_level"] or "").strip().upper()
            if esc_lvl not in ("ROUTINE_IN_REGIME", "REGIME_SHIFT", "DE_ESCALATION_SHIFT"):
                is_dup = r["canonical_cluster_id"] is not None or str(r["novelty"] or "") in (
                    "DUPLICATE_REHASH",
                    "PRICE_RECAP_ONLY",
                )
                esc_lvl = (
                    "REGIME_SHIFT"
                    if (
                        str(r["relevance"] or "") == "HIGH"
                        and imp_mag >= 0.80
                        and not is_dup
                        and not (theme in DEFAULT_HABITUATED_THEMES and DEFAULT_HABITUATED_THEMES[theme][2])
                    )
                    else "ROUTINE_IN_REGIME"
                )
            sens = float((theme_stats.get(theme) or {}).get("market_sensitivity", 0.85))
            eff_sens = (
                max(sens, 0.85)
                if esc_lvl in ("REGIME_SHIFT", "DE_ESCALATION_SHIFT")
                else sens
            )
            eff_imp = round(_clip(imp_mag * eff_sens, 0.0, 1.0), 3)
            surprise = (
                round(_clip(float(r["market_surprise_score"]), 0.0, 1.0), 3)
                if r["market_surprise_score"] is not None
                else round(imp_mag * eff_sens, 3)
            )
            conn.execute(
                """
                UPDATE news_analyses
                SET event_theme = ?,
                    escalation_level = ?,
                    market_surprise_score = ?,
                    effective_impact = ?
                WHERE analysis_id = ?
                """,
                (theme, esc_lvl, surprise, eff_imp, int(r["analysis_id"])),
            )
            updated += 1
    return updated
