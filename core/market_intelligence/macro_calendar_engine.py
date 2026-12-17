"""V3.1 Phase 0B Macro Calendar, Equity Watch & Event-Clock Sniper.

Pure Python stdlib module (imports cleanly under system ``/usr/bin/python3``
without ``numpy``/``pandas``/``scipy``/``lightgbm``/``requests``/``httpx``).

Responsibilities:

1. **35-day, 6-economy master calendar** - TradingView + FairEconomy live feeds
   are normalised onto the shared vocabulary (``US``/``CN``/``EU``/``JP``/``UK``/
   ``IR``) and merged with official structural schedules (PBOC monthly gold
   reserves, Iran Sunday/Tuesday bullion auctions, quarterly IAEA board window,
   operator-supplied ``iran-custom-events.json``).
2. **US equity / mega-cap tech / IPO watch** - a read-only hypothesis tagger
   (``equity_regime_tag``) that never lifts a number, only labels the tape.
3. **Horizon-aware pre-event volatility shield** - a ``30m`` horizon can be
   clear while ``60m``/``240m`` still span a red event; a missing ``Actual``
   keeps the shield alive past ``T+5m`` instead of blindly releasing it.
4. **Event-clock sniper** - 25s polling around release windows with an explicit
   latency audit (fetch / parse-store / analysis / source-to-detect).

Strict isolation: this module writes ONLY ``macro_calendar.sqlite3`` and
``macro_calendar_latest.json``. Every network call has an ``8.0s`` timeout and
accepts injectable ``fetch_text`` / ``post_json`` callbacks for offline tests.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable, Iterable, Mapping, Sequence
import urllib.parse
import urllib.request

from core.market_intelligence import macro_event_intelligence as macro_events
from core.market_intelligence.v33_brain.contracts import (
    DEFAULT_POD_OUTPUT_DIR,
    HORIZON_SECONDS,
    TEHRAN_TZ,
)


MACRO_CALENDAR_SCHEMA_VERSION = "v3_macro_calendar_v1"

DEFAULT_MACRO_CALENDAR_DB = DEFAULT_POD_OUTPUT_DIR / "macro_calendar.sqlite3"
DEFAULT_MACRO_CALENDAR_LATEST_JSON = DEFAULT_POD_OUTPUT_DIR / "macro_calendar_latest.json"
DEFAULT_MACRO_SIDECAR_PATH = Path(
    "/srv/trading-bot/production-data/market-pipeline/snapshots/latest-macro-event-intelligence.json"
)
DEFAULT_CUSTOM_IRAN_EVENTS_PATH = Path(
    "/srv/trading-bot/production-data/market-pipeline/snapshots/iran-custom-events.json"
)

PRIORITY_ECONOMIES: tuple[str, ...] = ("US", "CN", "EU", "JP", "UK", "IR")
RADAR_EXTRA_ECONOMIES: tuple[str, ...] = ("CH", "CA", "AU")
RADAR_ECONOMIES: tuple[str, ...] = PRIORITY_ECONOMIES + RADAR_EXTRA_ECONOMIES

COUNTRY_NORMALIZATION: dict[str, str] = {
    "US": "US",
    "USA": "US",
    "CN": "CN",
    "CHN": "CN",
    "EU": "EU",
    "EUR": "EU",
    "EA": "EU",
    "DE": "EU",
    "DEU": "EU",
    "FR": "EU",
    "JP": "JP",
    "JPN": "JP",
    "GB": "UK",
    "GBR": "UK",
    "UK": "UK",
    "CH": "CH",
    "CHE": "CH",
    "CA": "CA",
    "CAN": "CA",
    "AU": "AU",
    "AUS": "AU",
    "IR": "IR",
    "IRN": "IR",
}

ECONOMY_TIMEZONES: dict[str, str] = {
    "US": "America/New_York",
    "CN": "Asia/Shanghai",
    "EU": "Europe/Frankfurt",
    "JP": "Asia/Tokyo",
    "UK": "Europe/London",
    "CH": "Europe/Zurich",
    "CA": "America/Toronto",
    "AU": "Australia/Sydney",
    "IR": "Asia/Tehran",
}

ECONOMY_LABELS_FA: dict[str, str] = {
    "US": "آمریکا",
    "CN": "چین",
    "EU": "اروپا",
    "JP": "ژاپن",
    "UK": "بریتانیا",
    "IR": "ایران",
}

CALENDAR_LOOKBACK_DAYS = 3
CALENDAR_LOOKAHEAD_DAYS = 35
REGULAR_REFRESH_INTERVAL_SEC = 1_800
SNIPER_PRE_WINDOW_SEC = 120
SNIPER_POST_WINDOW_SEC = 1_200
SNIPER_POLL_INTERVAL_SEC = 25

SHIELD_PRE_BLACKOUT_SEC = 1_800
SHIELD_POST_BASE_SEC = 300
SHIELD_DELAYED_ACTUAL_MAX_SEC = 1_800
POST_RELEASE_REACTION_WINDOW_SEC = 900

DEFAULT_FETCH_TIMEOUT_SEC = 8.0
COMPANION_TOLERANCE_SEC = 300
SNIPER_ACTUAL_GRACE_SEC = 180

TRADINGVIEW_CALENDAR_URL = "https://economic-calendar.tradingview.com/events"
TRADINGVIEW_AMERICA_SCANNER_URL = "https://scanner.tradingview.com/america/scan"
FAIRECONOMY_THISWEEK_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FAIRECONOMY_NEXTWEEK_URL = "https://nfs.faireconomy.media/ff_calendar_nextweek.json"

US_MEGACAP_TICKERS: tuple[str, ...] = (
    "NASDAQ:NVDA",
    "NASDAQ:AAPL",
    "NASDAQ:MSFT",
    "NASDAQ:META",
    "NASDAQ:AMZN",
    "NASDAQ:GOOGL",
)

EQUITY_TECH_IPO_SHOCK_KEYWORDS: tuple[str, ...] = (
    "spacex",
    "anthropic",
    "openai",
    "jensen huang",
    "nvidia china",
    "chip ban",
    "export control",
    "semiconductor",
    "mega ipo",
    "ipo filing",
    "ai bubble",
    "nasdaq crash",
    "s&p plunge",
    "circuit breaker",
    "جنسن هوانگ",
    "انویدیا",
    "اسپیس ایکس",
    "آنتروپیک",
    "اوپن ای آی",
    "عرضه اولیه",
    "بورس آمریکا",
    "سقوط نزدک",
)

_FEED_COUNTRY_ALIASES: dict[str, str] = {
    "USD": "US",
    "USDT": "US",
    "GBP": "UK",
    "JPY": "JP",
    "CNY": "CN",
    "CNH": "CN",
    "IRR": "IR",
    "IRT": "IR",
    "EZ": "EU",
    "EC": "EU",
    "EURO": "EU",
}


# ---------------------------------------------------------------------------
# Time / number / text helpers (pure stdlib)
# ---------------------------------------------------------------------------


def _epoch_now() -> int:
    return int(time.time())


def _as_epoch(value: object) -> int | None:
    """Parse an epoch number or ISO-8601 string into an int epoch."""

    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        numeric = float(value)
        if not math.isfinite(numeric) or numeric <= 0.0:
            return None
        return int(numeric)
    text = str(value).strip()
    if not text:
        return None
    try:
        numeric = float(text)
    except ValueError:
        numeric = math.nan
    if math.isfinite(numeric) and numeric > 0.0:
        return int(numeric)
    parsed = macro_events._parse_utc(text)
    if parsed is None:
        return None
    return int(parsed.timestamp())


def _utc_iso(epoch: object) -> str:
    moment = _as_epoch(epoch)
    if moment is None:
        return ""
    return (
        datetime.fromtimestamp(moment, timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _tehran_fields(epoch: object) -> dict[str, str]:
    moment = _as_epoch(epoch)
    if moment is None:
        return {"fa_date": "", "fa_time": "", "fa_datetime": "", "fa_weekday": ""}
    return macro_events.tehran_datetime_fields(
        datetime.fromtimestamp(moment, timezone.utc)
    )


def _utc_date_key(epoch: object) -> str:
    moment = _as_epoch(epoch)
    if moment is None:
        return ""
    return datetime.fromtimestamp(moment, timezone.utc).strftime("%Y%m%d")


def _num(value: object) -> float | None:
    """Finite float or ``None`` (never raises)."""

    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(str(value).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) else None


def _round(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(float(value), digits)


def _close(left: object, right: object, tolerance: float = 1e-9) -> bool:
    a = _num(left)
    b = _num(right)
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return abs(a - b) <= tolerance


def _slug(text: object) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    if base:
        return base[:48].strip("-")
    digest = hashlib.sha1(str(text or "").encode("utf-8")).hexdigest()[:10]
    return digest


def normalize_country(country: object) -> str:
    """Normalise any feed country token onto the 6-economy vocabulary."""

    raw = str(country or "").strip().upper()
    if not raw:
        return "GLOBAL"
    if raw in COUNTRY_NORMALIZATION:
        return COUNTRY_NORMALIZATION[raw]
    if raw in _FEED_COUNTRY_ALIASES:
        return _FEED_COUNTRY_ALIASES[raw]
    return raw


def _title_key(title: object) -> str:
    return macro_events.normalize_event_title(title)


def _importance_level(raw: object) -> str:
    """``HIGH`` / ``MEDIUM`` / ``LOW`` from TradingView/FairEconomy tokens."""

    if isinstance(raw, bool):
        return "LOW"
    if isinstance(raw, (int, float)):
        numeric = float(raw)
        if numeric >= 0.5:
            return "HIGH"
        if numeric >= -0.5:
            return "MEDIUM"
        return "LOW"
    text = str(raw if raw is not None else "").strip().lower()
    if text in {"high", "3", "1", "1.0", "h", "important", "critical"}:
        return "HIGH"
    if text in {"medium", "2", "0", "0.0", "m", "moderate", "mid"}:
        return "MEDIUM"
    return "LOW"


def parse_calendar_value(value: object, unit: object = "") -> tuple[float | None, str]:
    """Parse ``"250K"`` / ``"3.2%"`` / numbers into ``(value, unit)``."""

    try:
        return macro_events.parse_indicator_value(value, unit)
    except (TypeError, ValueError):
        return _num(value), str(unit or "")


def _title_fa(archetype: str, title: str) -> str:
    special = _SPECIAL_TITLES_FA.get(archetype)
    if special:
        return special
    profile = macro_events.HISTORICAL_GOLD_IMPACT_PROFILES.get(archetype)
    if profile:
        return str(profile.get("title_fa") or "")
    return macro_events.translate_event_title_to_fa(title)


_SPECIAL_TITLES_FA: dict[str, str] = {
    "CN_PBOC_GOLD_RESERVES": "ذخایر طلای بانک مرکزی چین (PBOC)",
    "CN_LPR": "تصمیم نرخ بهره LPR چین",
    "IR_GOLD_COIN_AUCTION": "حراج شمش و سکه مرکز مبادله ارز و طلای ایران",
    "IR_CBI_FX_SUPPLY": "عرضه ارز / مداخله بانک مرکزی ایران",
    "IR_IAEA_BOARD": "نشست فصلی شورای حکام آژانس بین‌المللی انرژی اتمی",
    "US_MEGACAP_EARNINGS": "گزارش درآمد شرکت‌های بزرگ فناوری آمریکا",
}

_RED_ARCHETYPES: frozenset[str] = frozenset(
    {
        "US_FOMC",
        "US_CPI",
        "US_NFP",
        "US_UNRATE",
        "US_AHE",
        "US_PCE",
        "US_ISM_MFG",
        "US_ISM_SVC",
        "CN_PBOC_GOLD_RESERVES",
        "CN_LPR",
        "IR_GOLD_COIN_AUCTION",
        "IR_CBI_FX_SUPPLY",
    }
)

_RED_TITLE_PATTERNS: dict[str, tuple[str, ...]] = {
    "US": (
        "fomc",
        "fed interest rate",
        "federal funds rate",
        "fed chair",
        "powell",
        "interest rate decision",
        "interest rate",
        "policy rate",
        "monetary policy",
        "non farm payroll",
        "nonfarm payroll",
        "nfp",
        "unemployment rate",
        "average hourly earnings",
        "cpi",
        "consumer price index",
        "core pce",
        "pce price",
        "ism manufacturing",
        "ism services",
        "ism non manufacturing",
        "gdp",
        "gross domestic product",
    ),
    "EU": (
        "ecb interest rate",
        "ecb rate decision",
        "ecb rate",
        "deposit facility",
        "ecb press conference",
        "ecb monetary policy",
        "main refinancing",
        "interest rate decision",
        "interest rate",
        "policy rate",
        "monetary policy",
        "inflation rate",
        "cpi",
        "hicp",
        "flash inflation",
        "gdp",
        "gross domestic product",
    ),
    "UK": (
        "boe interest rate",
        "boe rate decision",
        "boe policy rate",
        "bank of england rate",
        "bank rate",
        "interest rate decision",
        "interest rate",
        "policy rate",
        "monetary policy",
        "inflation rate",
        "cpi",
        "gdp",
        "gross domestic product",
    ),
    "JP": (
        "boj interest rate",
        "boj rate decision",
        "boj policy rate",
        "boj press conference",
        "bank of japan rate",
        "interest rate decision",
        "interest rate",
        "policy rate",
        "monetary policy",
        "core cpi",
        "tokyo cpi",
        "national cpi",
        "cpi",
        "gdp",
        "gross domestic product",
    ),
    "CN": (
        "pboc gold reserves",
        "pboc lpr",
        "lpr",
        "loan prime",
        "interest rate",
        "policy rate",
        "gdp",
        "gross domestic product",
    ),
    "IR": (),
}

_ORANGE_KEYWORDS: tuple[str, ...] = (
    "ppi",
    "producer price",
    "jolts",
    "job openings",
    "adp",
    "jobless claims",
    "unemployment claims",
    "initial claims",
    "continuing claims",
    "challenger",
    "uom",
    "michigan",
    "consumer sentiment",
    "consumer confidence",
    "durable goods",
    "trade balance",
    "balance of trade",
    "pmi",
    "retail sales",
    "industrial production",
    "employment change",
    "building permits",
    "housing starts",
    "existing home sales",
    "new home sales",
    "factory orders",
    "business confidence",
    "zew",
    "ifo",
    "tankan",
    "gdp",
    "cpi",
    "inflation",
    "interest rate",
    "exports",
    "imports",
    "manufacturing",
    "services",
    "non manufacturing",
    "current account",
    "foreign reserves",
    "gold reserves",
    "budget",
    "crude oil inventories",
    "natural gas",
)

_BUILTIN_PRE_EVENT_PROFILES: dict[str, dict[str, Any]] = {
    "CN_PBOC_GOLD_RESERVES": {
        "code": "CN_PBOC_GOLD_RESERVES",
        "title_en": "PBOC Gold Reserves",
        "title_fa": _SPECIAL_TITLES_FA["CN_PBOC_GOLD_RESERVES"],
        "countries": ("CN",),
        "gold_polarity": "DIRECT_GOLD",
        "mean_4h_range_bps": 55.0,
        "beat_4h_bps": 19.0,
        "miss_4h_bps": -14.0,
        "polarity_note_fa": (
            "افزایش ذخایر طلای پبوک ← تقاضای رسمی بانک مرکزی و حمایت از اونس؛ "
            "توقف خرید ← فشار نزولی ملایم"
        ),
    },
    "CN_LPR": {
        "code": "CN_LPR",
        "title_en": "PBOC LPR Rate Decision",
        "title_fa": _SPECIAL_TITLES_FA["CN_LPR"],
        "countries": ("CN",),
        "gold_polarity": "INVERSE_GOLD",
        "mean_4h_range_bps": 60.0,
        "beat_4h_bps": -13.0,
        "miss_4h_bps": 16.0,
        "polarity_note_fa": (
            "کاهش LPR ← تسهیل پولی چین و حمایت از طلا؛ تثبیت یا افزایش ← فشار ملایم"
        ),
    },
    "US_MEGACAP_EARNINGS": {
        "code": "US_MEGACAP_EARNINGS",
        "title_en": "US Mega-Cap Tech Earnings",
        "title_fa": _SPECIAL_TITLES_FA["US_MEGACAP_EARNINGS"],
        "countries": ("US",),
        "gold_polarity": "INVERSE_GOLD",
        "mean_4h_range_bps": 90.0,
        "beat_4h_bps": -24.0,
        "miss_4h_bps": 28.0,
        "polarity_note_fa": (
            "درآمد بهتر از انتظار ← رالی ریسک‌پذیری و جذب سرمایه از طلا؛ "
            "ناامیدی ← چرخش تدافعی به پناهگاه امن"
        ),
    },
    "IR_IAEA_BOARD": {
        "code": "IR_IAEA_BOARD",
        "title_en": "IAEA Board of Governors",
        "title_fa": _SPECIAL_TITLES_FA["IR_IAEA_BOARD"],
        "countries": ("IR",),
        "gold_polarity": "MIXED_FX",
        "mean_4h_range_bps": 120.0,
        "beat_4h_bps": 30.0,
        "miss_4h_bps": -30.0,
        "polarity_note_fa": (
            "تشديد مواضع شورای حکام ← ریسک ژئوپلیتیک و تقاضای پناهگاه امن؛ "
            "تنش‌زدایی ← آرامش موقت"
        ),
    },
}


def _detect_special_archetype(country: object, title_key: str) -> str:
    code = normalize_country(country)
    padded = f" {title_key} "
    if code == "IR":
        if " iaea " in padded or "board of governors" in padded or "nuclear talks" in padded:
            return "IR_IAEA_BOARD"
        if any(
            token in padded
            for token in ("gold coin auction", "bullion auction", "coin auction")
        ):
            return "IR_GOLD_COIN_AUCTION"
        if any(
            token in padded
            for token in ("fx supply", "currency supply", "cbi fx")
        ):
            return "IR_CBI_FX_SUPPLY"
    if code == "CN":
        if " gold reserves " in padded or (
            "pboc" in padded and "reserve" in padded
        ):
            return "CN_PBOC_GOLD_RESERVES"
        if " lpr " in padded or "loan prime" in padded:
            return "CN_LPR"
    if code == "US" and "earnings release" in padded:
        return "US_MEGACAP_EARNINGS"
    return ""


def _resolve_archetype(country: object, title: object, archetype: object = "") -> str:
    if archetype:
        return str(archetype)
    code = normalize_country(country)
    key = _title_key(title)
    special = _detect_special_archetype(code, key)
    if special:
        return special
    profile_country = "GB" if code == "UK" else code
    return str(macro_events.match_event_archetype(profile_country, title) or "")


def _has_orange_keyword(title_key: str) -> bool:
    padded = f" {title_key} "
    return any(token in padded for token in _ORANGE_KEYWORDS)


def classify_event_importance(
    country: object,
    title: object,
    raw_importance: object,
    archetype: object = "",
) -> str | None:
    """``RED_TIER1`` / ``ORANGE_TIER2`` / ``None`` (drop routine noise)."""

    code = normalize_country(country)
    if code not in PRIORITY_ECONOMIES:
        return None
    level = _importance_level(raw_importance)
    key = _title_key(title)
    padded = f" {key} "
    arch = _resolve_archetype(code, title, archetype)
    if arch == "US_RETAIL":
        return "RED_TIER1" if level == "HIGH" else "ORANGE_TIER2"
    if arch == "US_MEGACAP_EARNINGS":
        return "ORANGE_TIER2"
    if arch in _RED_ARCHETYPES:
        return "RED_TIER1"
    if code == "IR" and arch == "IR_IAEA_BOARD":
        return "ORANGE_TIER2"
    gdp_release = ("gdp" in padded or "gross domestic product" in padded) and (
        "price index" not in padded
    )
    if code in ("EU", "UK", "JP", "CN"):
        # Eurozone/UK/Japan/China GDP is Tier-1 only when it is the headline
        # HIGH-importance release (a revised/medium GDP stays Tier-2).
        if gdp_release and level == "HIGH":
            return "RED_TIER1"
        patterns = tuple(
            token
            for token in _RED_TITLE_PATTERNS.get(code, ())
            if token not in ("gdp", "gross domestic product")
        )
    else:
        patterns = _RED_TITLE_PATTERNS.get(code, ())
    if code == "CN" and "manufacturing pmi" in padded and level == "HIGH":
        return "RED_TIER1"
    if any(token in padded for token in patterns):
        return "RED_TIER1"
    if code == "IR":
        return "ORANGE_TIER2" if level in ("HIGH", "MEDIUM") else None
    if level in ("HIGH", "MEDIUM") and (arch or _has_orange_keyword(key)):
        return "ORANGE_TIER2"
    return None


def compute_channel_map(
    country: object,
    title: object,
    archetype: object = "",
    event_category: object = "",
) -> list[str]:
    """Which internal channels one event may block / inform."""

    code = normalize_country(country)
    arch = _resolve_archetype(code, title, archetype)
    key = _title_key(title)
    if arch == "IR_GOLD_COIN_AUCTION":
        return ["BUBBLE", "HERAT"]
    if arch == "IR_CBI_FX_SUPPLY":
        return ["HERAT", "BUBBLE"]
    if arch == "IR_IAEA_BOARD" or (code == "IR" and "nuclear" in key):
        return ["HERAT", "XAU"]
    if arch == "US_MEGACAP_EARNINGS":
        return ["XAU"]
    return ["XAU"]


def _scenario_profile(archetype: str) -> dict[str, Any]:
    profile = macro_events.HISTORICAL_GOLD_IMPACT_PROFILES.get(archetype)
    if profile is not None:
        return dict(profile)
    return dict(_BUILTIN_PRE_EVENT_PROFILES.get(archetype) or {})


def _profile_scale_bps(profile: Mapping[str, Any]) -> float:
    for key in (
        "mean_4h_range_bps",
        "mean_abs_24h_bps",
        "mean_abs_4h_bps",
        "mean_abs_1h_bps",
    ):
        value = _num(profile.get(key))
        if value is not None and value > 0.0:
            return float(value)
    return 60.0


def _weighted_side_bps(profile: Mapping[str, Any], side: str) -> float | None:
    weights = {"1h": 0.5, "4h": 1.0, "24h": 1.5}
    samples: list[tuple[float, float]] = []
    for horizon, weight in weights.items():
        value = _num(profile.get(f"{side}_{horizon}_bps"))
        if value is not None:
            samples.append((value, weight))
    if not samples:
        return None
    total = sum(weight for _, weight in samples)
    return round(sum(value * weight for value, weight in samples) / total, 2)


def _scenario_deltas(profile: Mapping[str, Any]) -> tuple[float, float]:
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
        amplitude = round(0.35 * _profile_scale_bps(profile), 2)
        bullish, bearish = amplitude, -amplitude
    return round(float(bullish), 2), round(float(bearish), 2)


def _xau_bias(bps: float) -> str:
    if bps > 0.0:
        return "BULLISH"
    if bps < 0.0:
        return "BEARISH"
    return "NEUTRAL"


def build_pre_event_scenarios(
    archetype: object,
    country: object,
    title: object,
    forecast: float | None = None,
    previous: float | None = None,
) -> dict[str, Any]:
    """Deterministic three-scenario pre-event prior (``experimental_prior``)."""

    code = normalize_country(country)
    arch = _resolve_archetype(code, title, archetype)
    profile = _scenario_profile(arch)
    polarity = str(profile.get("gold_polarity") or "MIXED_FX")
    scale = round(_profile_scale_bps(profile), 2)
    note = str(profile.get("polarity_note_fa") or "").strip()

    def entry(
        label: str, xau_bps: float, bubble_bps: float, condition_fa: str
    ) -> dict[str, Any]:
        body = condition_fa or note
        if note and condition_fa:
            body = f"{condition_fa} — {note}"
        return {
            "label_fa": label,
            "xau_bias": _xau_bias(xau_bps),
            "expected_xau_bps": round(float(xau_bps), 2),
            "expected_bubble_bps": round(float(bubble_bps), 2),
            "note_fa": body[:280],
        }

    if polarity in macro_events.DOMESTIC_POLARITIES:
        domestic = profile.get("domestic_scenarios") or {}

        def domestic_entry(code_name: str, label: str) -> dict[str, Any]:
            block = domestic.get(code_name) or {}
            return entry(
                label,
                0.0,
                _num(block.get("coin_bubble_bps")) or 0.0,
                str(block.get("condition_fa") or ""),
            )

        above = domestic_entry("BULLISH_GOLD", "بالاتر از پیش‌بینی")
        inline = domestic_entry("INLINE", "مطابق انتظار")
        below = domestic_entry("BEARISH_GOLD", "پایین‌تر از پیش‌بینی")
    else:
        bullish, bearish = _scenario_deltas(profile)
        if polarity == "DIRECT_GOLD":
            above_bps, below_bps = bullish, bearish
        elif polarity == "INVERSE_GOLD":
            above_bps, below_bps = bearish, bullish
        else:
            above_bps = round(0.5 * max(abs(bullish), abs(bearish)), 2)
            below_bps = -above_bps
        inline_bps = round(0.1 * (above_bps + below_bps), 2)
        above = entry("بالاتر از پیش‌بینی", above_bps, 0.0, "")
        inline = entry(
            "مطابق انتظار", inline_bps, 0.0, "داده مطابق پیش‌بینی؛ نوسان اولیه محدود"
        )
        below = entry("پایین‌تر از پیش‌بینی", below_bps, 0.0, "")

    return {
        "archetype": arch,
        "country": code,
        "title_en": str(title or ""),
        "title_fa": _title_fa(arch, str(title or "")),
        "polarity": polarity,
        "historical_scale_bps": scale,
        "forecast": None if forecast is None else round(float(forecast), 4),
        "previous": None if previous is None else round(float(previous), 4),
        "experimental_prior": True,
        "ABOVE_FORECAST": above,
        "INLINE": inline,
        "BELOW_FORECAST": below,
    }


def canonical_event_id(
    country: object, archetype: object, title: object, event_epoch: object
) -> str:
    """Deterministic ``country-title_slug-utc_date`` key.

    Uses the normalised title slug (falling back to ``archetype`` only when the
    title is empty) so simultaneous same-archetype sub-indicators (e.g.
    ``CPI YoY`` and ``Core CPI MoM`` at 13:30 UTC) keep distinct IDs and link
    as companions, while same-day time shifts still resolve to the same event.
    """

    code = normalize_country(country)
    date_key = _utc_date_key(event_epoch) or "00000000"
    title_str = str(title or "").strip()
    if title_str:
        norm = _slug(title_str).replace("nonfarm-", "non-farm-")
        label = norm
    else:
        label = re.sub(r"[^A-Za-z0-9]+", "_", str(archetype or "")).strip("_")
    if not label:
        label = "event"
    return f"{code}-{label[:48].strip('-_')}-{date_key}"


def build_calendar_event(
    *,
    country: object,
    title_en: object,
    event_epoch: object,
    importance: object = "ORANGE_TIER2",
    archetype: object = "",
    event_category: object = "",
    source: object = "",
    is_exact_time: bool = False,
    forecast: object = None,
    previous: object = None,
    actual: object = None,
    unit: object = "",
    schedule_confirmed: bool | None = None,
    raw_payload: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one canonical calendar-event document (JSON-serialisable).

    ``schedule_confirmed`` records whether the event instant comes from an
    official confirmed schedule. Unconfirmed recurring placeholders (e.g. the
    Sun/Tue Iran auction watch) are explicitly marked ``False`` so downstream
    shields and the bubble desk never treat them as dated/blocking events.
    """

    code = normalize_country(country)
    title = str(title_en or "").strip()
    epoch = _as_epoch(event_epoch)
    arch = _resolve_archetype(code, title, archetype)
    level = str(importance or "").strip().upper()
    if level not in {"RED_TIER1", "ORANGE_TIER2"}:
        level = classify_event_importance(code, title, importance, arch) or "ORANGE_TIER2"
    forecast_value = _num(forecast)
    previous_value = _num(previous)
    actual_value = _num(actual)
    fields = _tehran_fields(epoch)
    event_id = canonical_event_id(code, arch, title, epoch)
    if schedule_confirmed is None:
        confirmed = str(source or "") != "recurring_watch_ir_auction"
    else:
        confirmed = bool(schedule_confirmed)
    payload: dict[str, Any] = (
        dict(raw_payload) if isinstance(raw_payload, Mapping) else {}
    )
    payload.setdefault("schedule_confirmed", bool(confirmed))
    return {
        "event_id": event_id,
        "country": code,
        "raw_country": str(country or ""),
        "source": str(source or ""),
        "timezone": ECONOMY_TIMEZONES.get(code, "UTC"),
        "is_exact_time": bool(is_exact_time),
        "schedule_confirmed": bool(confirmed),
        "raw_payload": payload,
        "event_epoch": int(epoch or 0),
        "event_time_utc": _utc_iso(epoch),
        "tehran_dt_fa": fields["fa_datetime"],
        "tehran_date_fa": fields["fa_date"],
        "tehran_weekday_fa": fields["fa_weekday"],
        "title_en": title,
        "title_fa": _title_fa(arch, title),
        "archetype": arch,
        "event_category": str(event_category or ""),
        "importance": level,
        "previous": previous_value,
        "forecast": forecast_value,
        "actual": actual_value,
        "unit": str(unit or ""),
        "channel_map": compute_channel_map(code, title, arch, event_category),
        "pre_event_scenarios": build_pre_event_scenarios(
            arch, code, title, forecast_value, previous_value
        ),
        "companion_indicators": [],
        "schedule_revision_history": [],
    }


def _assign_canonical_ids(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Disambiguate same-country/slug/day collisions with the exact hour."""

    rows = [dict(event) for event in events if event.get("event_id")]
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(str(row["event_id"]), []).append(row)
    for base, items in groups.items():
        if len(items) < 2:
            continue
        for row in items:
            moment = _as_epoch(row.get("event_epoch"))
            if moment is None:
                continue
            hour = datetime.fromtimestamp(moment, timezone.utc).strftime("%H%M")
            row["event_id"] = f"{base}-{hour}utc"
    deduped: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = str(row["event_id"])
        existing = deduped.get(key)
        if existing is None:
            deduped[key] = row
            continue
        for field in ("actual", "forecast", "previous", "unit", "title_fa"):
            if existing.get(field) in (None, "") and row.get(field) not in (None, ""):
                existing[field] = row.get(field)
    return sorted(deduped.values(), key=lambda item: int(item.get("event_epoch") or 0))


def link_companion_indicators(
    events: Sequence[Mapping[str, Any]],
    *,
    tolerance_sec: int = COMPANION_TOLERANCE_SEC,
) -> dict[str, list[dict[str, Any]]]:
    """Group same-economy companion releases (NFP + U3 + AHE at 13:30 UTC)."""

    by_country: dict[str, list[Mapping[str, Any]]] = {}
    for event in events:
        epoch = _as_epoch(event.get("event_epoch"))
        if epoch is None or not event.get("event_id"):
            continue
        by_country.setdefault(str(event.get("country") or ""), []).append(event)
    linked: dict[str, list[dict[str, Any]]] = {}
    for items in by_country.values():
        ordered = sorted(items, key=lambda item: int(_as_epoch(item.get("event_epoch")) or 0))
        clusters: list[list[Mapping[str, Any]]] = []
        anchor: int | None = None
        for event in ordered:
            epoch = int(_as_epoch(event.get("event_epoch")) or 0)
            if anchor is None or abs(epoch - anchor) > int(tolerance_sec):
                clusters.append([event])
                anchor = epoch
            else:
                clusters[-1].append(event)
        for cluster in clusters:
            if len(cluster) < 2:
                continue
            for event in cluster:
                event_id = str(event.get("event_id"))
                linked[event_id] = [
                    {
                        "event_id": str(sibling.get("event_id")),
                        "title_en": str(sibling.get("title_en") or ""),
                        "archetype": str(sibling.get("archetype") or ""),
                        "actual": _num(sibling.get("actual")),
                        "forecast": _num(sibling.get("forecast")),
                        "previous": _num(sibling.get("previous")),
                    }
                    for sibling in cluster
                    if str(sibling.get("event_id")) != event_id
                ]
    return linked


def _window_bounds(now_epoch: int, lookback_days: int, lookahead_days: int) -> tuple[int, int]:
    now_ts = int(now_epoch)
    return now_ts - int(lookback_days) * 86_400, now_ts + int(lookahead_days) * 86_400


def generate_official_recurring_events(
    now_epoch: int,
    *,
    lookback_days: int = CALENDAR_LOOKBACK_DAYS,
    lookahead_days: int = CALENDAR_LOOKAHEAD_DAYS,
    custom_iran_events_path: Path | str | None = DEFAULT_CUSTOM_IRAN_EVENTS_PATH,
) -> list[dict[str, Any]]:
    """PBOC monthly gold reserves + Iran auctions + IAEA window + custom events."""

    start, end = _window_bounds(now_epoch, lookback_days, lookahead_days)
    events: list[dict[str, Any]] = []

    # 1) PBOC monthly gold reserves - 7th of every month at 08:00 UTC.
    start_dt = datetime.fromtimestamp(start, timezone.utc)
    end_dt = datetime.fromtimestamp(end, timezone.utc)
    year, month = start_dt.year, start_dt.month
    while (year, month) <= (end_dt.year, end_dt.month):
        moment = datetime(year, month, 7, 8, 0, tzinfo=timezone.utc)
        epoch = int(moment.timestamp())
        if start <= epoch <= end:
            events.append(
                build_calendar_event(
                    country="CN",
                    title_en="PBOC Gold Reserves",
                    event_epoch=epoch,
                    importance="RED_TIER1",
                    archetype="CN_PBOC_GOLD_RESERVES",
                    event_category="CENTRAL_BANK_GOLD",
                    source="official_schedule_pboc",
                    is_exact_time=False,
                )
            )
        month += 1
        if month > 12:
            month = 1
            year += 1

    # 2) Iran bullion/coin auctions - Sunday & Tuesday 12:00 Tehran.
    # These are *unconfirmed recurring placeholders*: no official dated schedule
    # has verified them, so they are demoted to a non-blocking watch tier.
    first_day = datetime.fromtimestamp(start, TEHRAN_TZ).date()
    last_day = datetime.fromtimestamp(end, TEHRAN_TZ).date()
    day = first_day
    while day <= last_day:
        if day.weekday() in (6, 1):
            moment = datetime(day.year, day.month, day.day, 12, 0, tzinfo=TEHRAN_TZ)
            epoch = int(moment.timestamp())
            if start <= epoch <= end:
                events.append(
                    build_calendar_event(
                        country="IR",
                        title_en=(
                            "Iran Center for Gold & Currency Exchange "
                            "bullion/coin auction"
                        ),
                        event_epoch=epoch,
                        importance="ORANGE_TIER2",
                        archetype="IR_GOLD_COIN_AUCTION",
                        event_category="IR_DOMESTIC_AUCTION",
                        source="recurring_watch_ir_auction",
                        is_exact_time=False,
                        schedule_confirmed=False,
                        raw_payload={"recurring": True, "schedule_confirmed": False},
                    )
                )
        day += timedelta(days=1)

    # 3) IAEA Board of Governors - first Monday of Mar/Jun/Sep/Nov, 09:00 UTC.
    for year in sorted({start_dt.year, end_dt.year}):
        for month in (3, 6, 9, 11):
            first = datetime(year, month, 1, 9, 0, tzinfo=timezone.utc)
            moment = first + timedelta(days=(0 - first.weekday()) % 7)
            epoch = int(moment.timestamp())
            if start <= epoch <= end:
                events.append(
                    build_calendar_event(
                        country="IR",
                        title_en="IAEA Board of Governors quarterly meeting",
                        event_epoch=epoch,
                        importance="ORANGE_TIER2",
                        archetype="IR_IAEA_BOARD",
                        event_category="GEOPOLITICAL",
                        source="official_schedule_iaea",
                        is_exact_time=False,
                    )
                )

    # 4) Operator-supplied Iran holidays / special CBI events (fail-open).
    events.extend(
        load_custom_iran_calendar_events(
            custom_iran_events_path, start_epoch=start, end_epoch=end
        )
    )
    return _assign_canonical_ids(events)


def load_custom_iran_calendar_events(
    path: Path | str | None,
    *,
    start_epoch: int | None = None,
    end_epoch: int | None = None,
) -> list[dict[str, Any]]:
    """Fail-open read of ``iran-custom-events.json`` (operator controlled)."""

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
        epoch = _as_epoch(
            item.get("event_time_utc") or item.get("date") or item.get("time")
        )
        title = str(item.get("title_en") or item.get("title_fa") or item.get("title") or "").strip()
        if epoch is None or not title:
            continue
        if start_epoch is not None and epoch < int(start_epoch):
            continue
        if end_epoch is not None and epoch > int(end_epoch):
            continue
        archetype = str(item.get("archetype") or "").strip()
        event = build_calendar_event(
            country=item.get("country") or "IR",
            title_en=title,
            event_epoch=epoch,
            importance=item.get("importance") or "HIGH",
            archetype=archetype,
            event_category=item.get("category") or "CUSTOM_IR",
            source="custom_iran_events",
            is_exact_time=bool(item.get("is_exact_time", True)),
        )
        if str(item.get("title_fa") or "").strip():
            event["title_fa"] = str(item["title_fa"]).strip()
        events.append(event)
    return events


# ---------------------------------------------------------------------------
# Live feed fetchers (explicit timeout + injectable callbacks)
# ---------------------------------------------------------------------------


def _default_fetch_text(url: str, timeout: float = DEFAULT_FETCH_TIMEOUT_SEC) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; trading-bot-macro-calendar/1.0)",
        "Accept": "application/json,text/plain,*/*",
    }
    if "tradingview.com" in url:
        headers["Origin"] = "https://www.tradingview.com"
        headers["Referer"] = "https://www.tradingview.com/"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=float(timeout)) as response:
        raw = response.read()
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _default_post_json(
    url: str, payload: Mapping[str, Any], timeout: float = DEFAULT_FETCH_TIMEOUT_SEC
) -> str:
    body = json.dumps(dict(payload)).encode("utf-8")
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; trading-bot-macro-calendar/1.0)",
        "Content-Type": "application/json",
        "Accept": "application/json, */*",
    }
    if "tradingview.com" in url:
        headers["Origin"] = "https://www.tradingview.com"
        headers["Referer"] = "https://www.tradingview.com/"
    request = urllib.request.Request(url, data=body, method="POST", headers=headers)
    with urllib.request.urlopen(request, timeout=float(timeout)) as response:
        raw = response.read()
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _call_fetch_text(
    fetch_text: Callable[..., str] | None, url: str, timeout: float
) -> str:
    if fetch_text is None:
        return _default_fetch_text(url, timeout)
    try:
        return fetch_text(url, timeout=timeout)
    except TypeError:
        return fetch_text(url)


def _call_post_json(
    post_json: Callable[..., str] | None,
    url: str,
    payload: Mapping[str, Any],
    timeout: float,
) -> str:
    if post_json is None:
        return _default_post_json(url, payload, timeout)
    try:
        return post_json(url, payload, timeout=timeout)
    except TypeError:
        return post_json(url, payload)


def _load_json_text(text: object) -> Any:
    if isinstance(text, (dict, list)):
        return text
    if isinstance(text, (bytes, bytearray)):
        text = text.decode("utf-8", errors="replace")
    try:
        return json.loads(str(text or ""))
    except (ValueError, TypeError):
        return None


def _normalize_feed_row(
    raw: object, *, source: str, now_epoch: int, default_country: object = None
) -> dict[str, Any] | None:
    """One live calendar row -> canonical event (or ``None`` when noise)."""

    if not isinstance(raw, Mapping):
        return None
    title = str(
        raw.get("title") or raw.get("event") or raw.get("name") or ""
    ).strip()
    epoch = _as_epoch(
        raw.get("date")
        or raw.get("event_time_utc")
        or raw.get("datetime")
        or raw.get("timestamp")
        or raw.get("time")
    )
    if not title or epoch is None:
        return None
    country = (
        raw.get("country")
        or raw.get("country_code")
        or raw.get("region")
        or default_country
    )
    unit_hint = str(raw.get("unit") or "")
    actual, unit_actual = parse_calendar_value(raw.get("actual"), unit_hint)
    forecast, unit_forecast = parse_calendar_value(
        raw.get("forecast"), unit_hint or unit_actual
    )
    previous, unit_previous = parse_calendar_value(
        raw.get("previous"), unit_hint or unit_actual or unit_forecast
    )
    unit = unit_actual or unit_forecast or unit_previous or unit_hint
    archetype = str(raw.get("archetype") or "")
    importance_raw = raw.get("importance")
    if importance_raw is None:
        importance_raw = raw.get("impact")
    if importance_raw is None:
        importance_raw = raw.get("volatility")
    code = normalize_country(country)
    importance = classify_event_importance(code, title, importance_raw, archetype)
    if importance is None:
        return None
    event = build_calendar_event(
        country=code,
        title_en=title,
        event_epoch=epoch,
        importance=importance,
        archetype=archetype,
        event_category="MACRO_RELEASE",
        source=source,
        is_exact_time=True,
        forecast=forecast,
        previous=previous,
        actual=actual,
        unit=unit,
    )
    return event


def _fetch_tradingview_window(
    start_epoch: int,
    end_epoch: int,
    *,
    timeout: float = DEFAULT_FETCH_TIMEOUT_SEC,
    fetch_text: Callable[..., str] | None = None,
    now_epoch: int | None = None,
) -> tuple[list[dict[str, Any]], float]:
    params = urllib.parse.urlencode(
        {
            "countries": "US,CN,EU,DE,JP,GB",
            "from": datetime.fromtimestamp(int(start_epoch), timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.000Z"
            ),
            "to": datetime.fromtimestamp(int(end_epoch), timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.000Z"
            ),
        }
    )
    url = f"{TRADINGVIEW_CALENDAR_URL}?{params}"
    observed = int(now_epoch if now_epoch is not None else _epoch_now())
    started = time.monotonic()
    try:
        text = _call_fetch_text(fetch_text, url, float(timeout))
    except Exception:  # noqa: BLE001 - live feeds always fail open
        return [], round((time.monotonic() - started) * 1000.0, 2)
    elapsed = round((time.monotonic() - started) * 1000.0, 2)
    payload = _load_json_text(text)
    rows: object = payload
    if isinstance(payload, Mapping):
        rows = payload.get("result") or payload.get("events") or payload.get("data") or []
    events: list[dict[str, Any]] = []
    for raw in rows if isinstance(rows, (list, tuple)) else []:
        event = _normalize_feed_row(
            raw, source="tradingview_calendar", now_epoch=observed
        )
        if event is not None:
            events.append(event)
    return _assign_canonical_ids(events), elapsed


def fetch_tradingview_35d_calendar(
    now_epoch: int,
    *,
    lookback_days: int = CALENDAR_LOOKBACK_DAYS,
    lookahead_days: int = CALENDAR_LOOKAHEAD_DAYS,
    timeout: float = DEFAULT_FETCH_TIMEOUT_SEC,
    fetch_text: Callable[..., str] | None = None,
) -> tuple[list[dict[str, Any]], float]:
    """35-day TradingView pull for the 6 priority economies."""

    start, end = _window_bounds(now_epoch, lookback_days, lookahead_days)
    return _fetch_tradingview_window(
        start,
        end,
        timeout=timeout,
        fetch_text=fetch_text,
        now_epoch=now_epoch,
    )


def fetch_faireconomy_calendars(
    *,
    timeout: float = DEFAULT_FETCH_TIMEOUT_SEC,
    fetch_text: Callable[..., str] | None = None,
    now_epoch: int | None = None,
) -> tuple[list[dict[str, Any]], float]:
    """This-week + next-week FairEconomy backup feeds (per-URL fail-open)."""

    observed = int(now_epoch if now_epoch is not None else _epoch_now())
    events: list[dict[str, Any]] = []
    elapsed_ms = 0.0
    for url in (FAIRECONOMY_THISWEEK_URL, FAIRECONOMY_NEXTWEEK_URL):
        started = time.monotonic()
        try:
            text = _call_fetch_text(fetch_text, url, float(timeout))
        except Exception:  # noqa: BLE001
            elapsed_ms += (time.monotonic() - started) * 1000.0
            continue
        elapsed_ms += (time.monotonic() - started) * 1000.0
        payload = _load_json_text(text)
        rows = payload.get("events") if isinstance(payload, Mapping) else payload
        for raw in rows if isinstance(rows, (list, tuple)) else []:
            event = _normalize_feed_row(
                raw, source="faireconomy_calendar", now_epoch=observed
            )
            if event is not None:
                events.append(event)
    return _assign_canonical_ids(events), round(elapsed_ms, 2)


def _parse_megacap_payload(payload: object) -> list[dict[str, Any]]:
    rows: object = payload
    if isinstance(payload, Mapping):
        rows = payload.get("data") or []
    parsed: list[dict[str, Any]] = []
    for raw in rows if isinstance(rows, (list, tuple)) else []:
        if not isinstance(raw, Mapping):
            continue
        symbol = str(raw.get("s") or raw.get("symbol") or "").strip().upper()
        cells = raw.get("d")
        if not symbol or not isinstance(cells, (list, tuple)):
            continue

        def cell(index: int) -> object:
            return cells[index] if len(cells) > index else None

        ticker = symbol.split(":")[-1]
        parsed.append(
            {
                "symbol": symbol,
                "ticker": ticker,
                "close": _round(_num(cell(0)), 4),
                "change_pct_1d": _round(_num(cell(1)), 2),
                "next_earnings_epoch": _as_epoch(cell(2)),
                "last_earnings_epoch": _as_epoch(cell(3)),
                "market_cap": _round(_num(cell(4)), 2),
            }
        )
    return parsed


def fetch_us_megacap_watch(
    *,
    timeout: float = DEFAULT_FETCH_TIMEOUT_SEC,
    post_json: Callable[..., str] | None = None,
) -> tuple[list[dict[str, Any]], float]:
    """TradingView America scanner pull for the mega-cap tech watch list."""

    payload = {
        "symbols": {"tickers": list(US_MEGACAP_TICKERS), "query": {"types": []}},
        "columns": [
            "close",
            "change",
            "earnings_release_next_date",
            "earnings_release_date",
            "market_cap_basic",
        ],
    }
    started = time.monotonic()
    try:
        text = _call_post_json(
            post_json, TRADINGVIEW_AMERICA_SCANNER_URL, payload, float(timeout)
        )
    except Exception:  # noqa: BLE001 - the scanner always fails open
        return [], round((time.monotonic() - started) * 1000.0, 2)
    elapsed = round((time.monotonic() - started) * 1000.0, 2)
    return _parse_megacap_payload(_load_json_text(text)), elapsed


def megacap_earnings_events(
    megacap_rows: Sequence[Mapping[str, Any]],
    *,
    now_epoch: int,
    lookback_days: int = CALENDAR_LOOKBACK_DAYS,
    lookahead_days: int = CALENDAR_LOOKAHEAD_DAYS,
) -> list[dict[str, Any]]:
    """Convert scanner next-earnings epochs into scheduled calendar events."""

    start, end = _window_bounds(now_epoch, lookback_days, lookahead_days)
    events: list[dict[str, Any]] = []
    for row in megacap_rows or ():
        if not isinstance(row, Mapping):
            continue
        epoch = _as_epoch(row.get("next_earnings_epoch"))
        if epoch is None or not (start <= epoch <= end):
            continue
        ticker = str(row.get("ticker") or "").strip().upper() or "MEGA_CAP"
        events.append(
            build_calendar_event(
                country="US",
                title_en=f"{ticker} Earnings Release",
                event_epoch=epoch,
                importance="HIGH",
                archetype="US_MEGACAP_EARNINGS",
                event_category="EARNINGS",
                source="tradingview_america_scanner",
                is_exact_time=False,
            )
        )
    return _assign_canonical_ids(events)


def load_sidecar_snapshot(
    sidecar_path: Path | str = DEFAULT_MACRO_SIDECAR_PATH,
) -> dict[str, Any]:
    """Fail-open read of ``latest-macro-event-intelligence.json`` (read-only)."""

    path = Path(sidecar_path)
    snapshot: dict[str, Any] = {
        "available": False,
        "path": str(path),
        "generated_at_utc": "",
        "calendar_events": [],
        "iran_domestic_events": [],
        "spotlight_events": [],
        "global_markets": {},
        "news_items": [],
    }
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return snapshot
    if not isinstance(payload, Mapping):
        return snapshot
    snapshot["available"] = True
    snapshot["generated_at_utc"] = str(payload.get("generated_at_utc") or "")
    calendar = payload.get("calendar")
    if isinstance(calendar, Mapping) and isinstance(calendar.get("events"), list):
        snapshot["calendar_events"] = [dict(item) for item in calendar["events"] if isinstance(item, Mapping)]
    iran = payload.get("iran_domestic")
    if isinstance(iran, Mapping) and isinstance(iran.get("events"), list):
        snapshot["iran_domestic_events"] = [dict(item) for item in iran["events"] if isinstance(item, Mapping)]
    spotlight = payload.get("spotlight_events")
    if isinstance(spotlight, list):
        snapshot["spotlight_events"] = [dict(item) for item in spotlight if isinstance(item, Mapping)]
    markets = payload.get("global_markets")
    if isinstance(markets, Mapping):
        snapshot["global_markets"] = dict(markets)
    news = payload.get("news")
    if isinstance(news, Mapping) and isinstance(news.get("items"), list):
        snapshot["news_items"] = [dict(item) for item in news["items"] if isinstance(item, Mapping)]
    return snapshot


_INDEX_ALIASES: dict[str, str] = {
    "SP:SPX": "SPX",
    "SPX": "SPX",
    "S&P500": "SPX",
    "NASDAQ:NDX": "NDX",
    "NDX": "NDX",
    "CBOE:VIX": "VIX",
    "VIX": "VIX",
    "TVC:US10Y": "US10Y",
    "US10Y": "US10Y",
    "TVC:DXY": "DXY",
    "DXY": "DXY",
    "OANDA:XAUUSD": "XAUUSD",
    "XAUUSD": "XAUUSD",
}

_EQUITY_REGIME_LABELS_FA: dict[str, str] = {
    "PHASE1_MARGIN_CALL_LIQUIDATION": (
        "فاز ۱ — فروش اجباری و لیکوییدیشن مارجین کال؛ طلا نیز همراه سهام فروخته می‌شود"
    ),
    "PHASE2_SAFE_HAVEN_ROTATION": (
        "فاز ۲ — چرخش سرمایه از سهام به پناهگاه امن؛ حمایت از اونس"
    ),
    "TECH_SHOCK_WATCH": "رصد شوک فناوری/عرضه اولیه؛ بدون بایاس ثابت روی اونس",
    "RISK_ON_EQUITY_RALLY": "رالی ریسک‌پذیری سهام؛ ریسک جذب سرمایه از طلا",
    "EQUITY_NORMAL": "وضعیت عادی سهام آمریکا؛ بدون سیگنال شوک",
}


def _flatten_quotes(global_markets: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(global_markets, Mapping):
        return []
    quotes: list[dict[str, Any]] = []
    raw_quotes = global_markets.get("quotes")
    if isinstance(raw_quotes, (list, tuple)):
        quotes.extend(dict(item) for item in raw_quotes if isinstance(item, Mapping))
    groups = global_markets.get("groups")
    if isinstance(groups, (list, tuple)):
        for group in groups:
            if not isinstance(group, Mapping):
                continue
            for item in group.get("items") or []:
                if isinstance(item, Mapping):
                    quotes.append(dict(item))
    return quotes


def _scan_headlines(
    headlines: Sequence[Mapping[str, Any] | str] | None,
) -> list[str]:
    matched: list[str] = []
    seen: set[str] = set()
    for headline in headlines or ():
        if isinstance(headline, Mapping):
            text = str(
                headline.get("title") or headline.get("text") or headline.get("headline") or ""
            ).strip()
        else:
            text = str(headline or "").strip()
        if not text:
            continue
        lowered = text.lower()
        if not any(keyword in lowered for keyword in EQUITY_TECH_IPO_SHOCK_KEYWORDS):
            continue
        key = lowered[:120]
        if key in seen:
            continue
        seen.add(key)
        matched.append(text)
        if len(matched) >= 8:
            break
    return matched


def evaluate_us_equity_watch(
    global_markets: Mapping[str, Any] | None,
    megacap_rows: Sequence[Mapping[str, Any]] | None = None,
    headlines: Sequence[Mapping[str, Any] | str] | None = None,
    *,
    now_epoch: int,
) -> dict[str, Any]:
    """Read-only US equity / mega-cap / IPO regime tag (hypothesis, no boost)."""

    quotes = _flatten_quotes(global_markets)
    indices: dict[str, dict[str, Any]] = {}
    for quote in quotes:
        symbol = str(quote.get("symbol") or quote.get("s") or "").strip().upper()
        key = _INDEX_ALIASES.get(symbol)
        if key is None or key in indices:
            continue
        indices[key] = {
            "symbol": symbol,
            "price": _round(_num(quote.get("price") or quote.get("close")), 4),
            "change_pct_1d": _round(
                _num(
                    quote.get("change_pct_1d")
                    if quote.get("change_pct_1d") is not None
                    else quote.get("change")
                ),
                2,
            ),
        }
    for key in ("SPX", "NDX", "VIX", "US10Y", "DXY", "XAUUSD"):
        indices.setdefault(
            key, {"symbol": "", "price": None, "change_pct_1d": None}
        )

    megacaps: list[dict[str, Any]] = []
    for row in megacap_rows or ():
        if not isinstance(row, Mapping):
            continue
        ticker = str(row.get("ticker") or row.get("symbol") or "").split(":")[-1].upper()
        if not ticker:
            continue
        megacaps.append(
            {
                "ticker": ticker,
                "close": _round(_num(row.get("close")), 4),
                "change_pct_1d": _round(_num(row.get("change_pct_1d")), 2),
                "next_earnings_epoch": _as_epoch(row.get("next_earnings_epoch")),
                "market_cap": _round(_num(row.get("market_cap")), 2),
            }
        )
    order = {ticker.split(":")[-1]: index for index, ticker in enumerate(US_MEGACAP_TICKERS)}
    megacaps.sort(key=lambda row: order.get(row["ticker"], 99))
    big_movers = [
        row
        for row in megacaps
        if row["change_pct_1d"] is not None and abs(row["change_pct_1d"]) >= 4.0
    ]
    shock_headlines = _scan_headlines(headlines)

    spx_chg = indices["SPX"]["change_pct_1d"]
    ndx_chg = indices["NDX"]["change_pct_1d"]
    vix_price = indices["VIX"]["price"]
    xau_chg = indices["XAUUSD"]["change_pct_1d"]

    tag = "EQUITY_NORMAL"
    severe_equity_drop = (spx_chg is not None and spx_chg <= -2.0) or (
        ndx_chg is not None and ndx_chg <= -2.5
    )
    moderate_equity_drop = (spx_chg is not None and spx_chg <= -1.2) or (
        ndx_chg is not None and ndx_chg <= -1.5
    )
    equity_rally = (spx_chg is not None and spx_chg >= 1.2) or (
        ndx_chg is not None and ndx_chg >= 1.5
    )
    if (
        severe_equity_drop
        and vix_price is not None
        and xau_chg is not None
        and vix_price >= 25.0
        and xau_chg <= -0.5
    ):
        tag = "PHASE1_MARGIN_CALL_LIQUIDATION"
    elif (
        moderate_equity_drop
        and vix_price is not None
        and xau_chg is not None
        and vix_price >= 20.0
        and xau_chg >= 0.5
    ):
        tag = "PHASE2_SAFE_HAVEN_ROTATION"
    elif big_movers or shock_headlines:
        tag = "TECH_SHOCK_WATCH"
    elif equity_rally and vix_price is not None and 0.0 < vix_price < 18.0:
        tag = "RISK_ON_EQUITY_RALLY"

    summary_fa = _EQUITY_REGIME_LABELS_FA.get(tag, "")
    parts = []
    if spx_chg is not None:
        parts.append(f"S&P 500 {spx_chg:+.2f}%")
    if ndx_chg is not None:
        parts.append(f"Nasdaq 100 {ndx_chg:+.2f}%")
    if vix_price is not None:
        parts.append(f"VIX {vix_price:.2f}")
    if xau_chg is not None:
        parts.append(f"XAU {xau_chg:+.2f}%")
    if parts:
        summary_fa = f"{summary_fa} ({'، '.join(parts)})"

    return {
        "as_of_epoch": int(now_epoch),
        "equity_regime_tag": tag,
        "regime_label_fa": _EQUITY_REGIME_LABELS_FA.get(tag, ""),
        "experimental_prior": True,
        "indices": indices,
        "megacaps": megacaps,
        "big_movers": big_movers,
        "tech_ipo_shock_headlines": shock_headlines,
        "summary_fa": summary_fa,
    }


def _event_json_field(event: Mapping[str, Any], field: str, default: Any) -> Any:
    value = event.get(field)
    if value is None:
        raw = event.get(f"{field}_json")
        if isinstance(raw, str) and raw.strip():
            try:
                value = json.loads(raw)
            except ValueError:
                value = None
    return default if value is None else value


def _compact_event(event: Mapping[str, Any], tick_epoch: int) -> dict[str, Any]:
    epoch = _as_epoch(event.get("event_epoch")) or 0
    channel_map = _event_json_field(event, "channel_map", [])
    scenarios = _event_json_field(event, "pre_event_scenarios", {})
    actual_epoch = _as_epoch(event.get("initial_actual_epoch"))
    # A future-dated actual is not causally observable yet: hide it completely
    # so ``has_actual`` and every downstream shield verdict stay identical to
    # the ``initial_actual=None`` case.
    actual_is_future = actual_epoch is not None and actual_epoch > int(tick_epoch)
    return {
        "event_id": str(event.get("event_id") or ""),
        "country": str(event.get("country") or ""),
        "title_en": str(event.get("title_en") or ""),
        "title_fa": str(event.get("title_fa") or ""),
        "event_epoch": int(epoch),
        "tehran_dt_fa": str(event.get("tehran_dt_fa") or ""),
        "minutes_to_event": round((epoch - int(tick_epoch)) / 60.0, 1),
        "channel_map": [str(item) for item in channel_map]
        if isinstance(channel_map, (list, tuple))
        else [],
        "initial_actual": (
            None if actual_is_future else _num(event.get("initial_actual"))
        ),
        "forecast": _num(event.get("forecast")),
        "pre_event_scenarios": dict(scenarios) if isinstance(scenarios, Mapping) else {},
    }


def evaluate_horizon_event_shields(
    events: Sequence[Mapping[str, Any]],
    *,
    tick_epoch: int,
    horizons: Mapping[str, tuple[int, int]] | None = None,
    channel: str | None = None,
) -> dict[str, Any]:
    """Horizon-aware pre-event volatility shield with delayed-actual extension."""

    tick = int(tick_epoch)
    channel_key = str(channel or "").strip().upper() or None
    horizon_windows: dict[str, tuple[int, int]] = {}
    if horizons:
        for label, window in horizons.items():
            origin, target = window
            horizon_windows[str(label)] = (int(origin), int(target))
    else:
        for label in ("30m", "60m", "240m"):
            horizon_windows[label] = (tick, tick + HORIZON_SECONDS[label])

    red_events: list[Mapping[str, Any]] = []
    for event in events or ():
        if str(event.get("importance") or "") != "RED_TIER1":
            continue
        # Unconfirmed recurring placeholders must never block a horizon: they are
        # a watch hint (``ORANGE_TIER2`` / ``recurring_watch_*``), not a dated
        # release. An omitted ``is_exact_time`` is still a valid confirmed event.
        if (
            event.get("schedule_confirmed") is False
            or str(event.get("source") or "") == "recurring_watch_ir_auction"
        ):
            continue
        event_channels = _event_json_field(event, "channel_map", [])
        if channel_key is not None and channel_key not in [
            str(item) for item in event_channels
        ]:
            continue
        if _as_epoch(event.get("event_epoch")) is None:
            continue
        red_events.append(event)

    verdicts: dict[str, dict[str, Any]] = {}
    blocking_ids: dict[str, dict[str, Any]] = {}
    spanning_ids: dict[str, dict[str, Any]] = {}
    any_active = False
    any_spanning = False

    for label, (origin, target) in horizon_windows.items():
        blocking: list[dict[str, Any]] = []
        blocking_reasons: list[str] = []
        spanning: list[dict[str, Any]] = []
        post_release = False
        for event in red_events:
            ev_epoch = int(_as_epoch(event.get("event_epoch")) or 0)
            if ev_epoch <= 0:
                continue
            initial_actual = _num(event.get("initial_actual"))
            actual_epoch = _as_epoch(event.get("initial_actual_epoch"))
            actual_is_future = actual_epoch is not None and actual_epoch > tick
            has_actual = (initial_actual is not None) and (not actual_is_future)
            compact = _compact_event(event, tick)
            spans = origin < ev_epoch <= target
            if spans:
                spanning.append(compact)
                spanning_ids.setdefault(compact["event_id"], compact)
            pre_blackout = (
                ev_epoch - SHIELD_PRE_BLACKOUT_SEC <= tick <= ev_epoch + SHIELD_POST_BASE_SEC
            )
            delayed_extension = (
                ev_epoch + SHIELD_POST_BASE_SEC < tick <= ev_epoch + SHIELD_DELAYED_ACTUAL_MAX_SEC
                and not has_actual
            )
            in_post_release = (
                has_actual
                and actual_epoch is not None
                and 0 <= tick - actual_epoch <= POST_RELEASE_REACTION_WINDOW_SEC
            )
            if pre_blackout:
                blocking.append(compact)
                blocking_reasons.append("PRE_EVENT_VOLATILITY_SHIELD")
                blocking_ids.setdefault(compact["event_id"], compact)
            elif delayed_extension:
                blocking.append(compact)
                blocking_reasons.append("DELAYED_ACTUAL_SHIELD_EXTENSION")
                blocking_ids.setdefault(compact["event_id"], compact)
            if in_post_release:
                post_release = True

        if blocking:
            mode = "ACTIVE_ABSTAIN_SHIELD"
            reason = blocking_reasons[0]
        elif post_release:
            mode = "POST_RELEASE_REACTION_WINDOW"
            reason = ""
        elif spanning:
            mode = "HORIZON_SPANS_RED_EVENT"
            reason = ""
        else:
            mode = "CLEAR"
            reason = ""

        spans_red_event = bool(spanning)
        if mode == "ACTIVE_ABSTAIN_SHIELD":
            widen = 1.35
        elif spans_red_event:
            widen = 1.25
        else:
            widen = 1.0
        if mode == "ACTIVE_ABSTAIN_SHIELD":
            any_active = True
        if spans_red_event:
            any_spanning = True

        verdicts[label] = {
            "horizon": label,
            "origin_epoch": int(origin),
            "target_epoch": int(target),
            "shield_mode": mode,
            "enforce_abstain": mode == "ACTIVE_ABSTAIN_SHIELD",
            "abstain_reason": reason,
            "spans_red_event": spans_red_event,
            "widen_band_prior": widen,
            "experimental_prior": True,
            "blocking_events": blocking,
            "spanning_events": spanning,
        }

    top_event: dict[str, Any] | None = None
    for source in (blocking_ids, spanning_ids):
        if source:
            top_event = min(source.values(), key=lambda item: item["event_epoch"])
            break
    active_event_cluster_key = (
        f"EVENT:{top_event['event_id']}" if top_event is not None else None
    )
    return {
        "tick_epoch": tick,
        "channel": channel_key,
        "horizons": verdicts,
        "any_active_abstain": any_active,
        "any_spanning_red": any_spanning,
        "active_event_cluster_key": active_event_cluster_key,
        "experimental_prior": True,
    }


# ---------------------------------------------------------------------------
# Isolated SQLite store
# ---------------------------------------------------------------------------

_EVENT_COLUMNS: tuple[str, ...] = (
    "event_id",
    "country",
    "raw_country",
    "source",
    "timezone",
    "is_exact_time",
    "event_epoch",
    "event_time_utc",
    "tehran_dt_fa",
    "schedule_revision_history_json",
    "title_en",
    "title_fa",
    "archetype",
    "event_category",
    "importance",
    "previous",
    "forecast",
    "forecast_updated_epoch",
    "initial_actual",
    "initial_actual_epoch",
    "revised_actual",
    "revised_actual_epoch",
    "unit",
    "surprise_abs",
    "surprise_z",
    "initial_surprise_z",
    "companion_indicators_json",
    "channel_map_json",
    "pre_event_scenarios_json",
    "updated_epoch",
)

_MACRO_CALENDAR_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS macro_calendar_events (
    event_id TEXT PRIMARY KEY,
    country TEXT NOT NULL DEFAULT '',
    raw_country TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    timezone TEXT NOT NULL DEFAULT '',
    is_exact_time INTEGER NOT NULL DEFAULT 0,
    event_epoch INTEGER NOT NULL DEFAULT 0,
    event_time_utc TEXT NOT NULL DEFAULT '',
    tehran_dt_fa TEXT NOT NULL DEFAULT '',
    schedule_revision_history_json TEXT NOT NULL DEFAULT '[]',
    title_en TEXT NOT NULL DEFAULT '',
    title_fa TEXT NOT NULL DEFAULT '',
    archetype TEXT NOT NULL DEFAULT '',
    event_category TEXT NOT NULL DEFAULT '',
    importance TEXT NOT NULL DEFAULT '',
    previous REAL,
    forecast REAL,
    forecast_updated_epoch INTEGER NOT NULL DEFAULT 0,
    initial_actual REAL,
    initial_actual_epoch INTEGER,
    revised_actual REAL,
    revised_actual_epoch INTEGER,
    unit TEXT NOT NULL DEFAULT '',
    surprise_abs REAL,
    surprise_z REAL,
    initial_surprise_z REAL,
    companion_indicators_json TEXT NOT NULL DEFAULT '[]',
    channel_map_json TEXT NOT NULL DEFAULT '[]',
    pre_event_scenarios_json TEXT NOT NULL DEFAULT '{}',
    updated_epoch INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_macro_cal_epoch ON macro_calendar_events(event_epoch ASC);
CREATE INDEX IF NOT EXISTS idx_macro_cal_imp ON macro_calendar_events(importance, event_epoch ASC);
CREATE TABLE IF NOT EXISTS us_equity_watch_snapshots (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_epoch INTEGER NOT NULL,
    equity_regime_tag TEXT NOT NULL DEFAULT '',
    spx_chg_pct REAL,
    ndx_chg_pct REAL,
    vix_price REAL,
    us10y_price REAL,
    dxy_price REAL,
    xau_chg_pct REAL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS macro_calendar_latency_log (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_epoch INTEGER NOT NULL,
    run_mode TEXT NOT NULL DEFAULT '',
    event_id TEXT NOT NULL DEFAULT '',
    source_release_epoch INTEGER,
    fetch_ms REAL,
    parse_store_ms REAL,
    analysis_ms REAL,
    desk_rerun_ms REAL,
    publish_ms REAL,
    source_to_detect_sec REAL,
    sources_json TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS macro_calendar_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
"""


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _event_richness(event: Mapping[str, Any]) -> int:
    """Score how much release detail an event carries (actual > forecast > prev)."""

    score = 0
    for field, weight in (("actual", 4), ("forecast", 2), ("previous", 1)):
        value = event.get(field)
        if value is not None and str(value).strip() != "":
            score += weight
    return score


def _schedule_confirmed_value(event: Mapping[str, Any]) -> bool:
    """Normalised ``schedule_confirmed`` flag (recurring watches default False)."""

    value = event.get("schedule_confirmed")
    if value is None:
        return str(event.get("source") or "") != "recurring_watch_ir_auction"
    return bool(value)


def _surprise_z(
    actual: float | None,
    forecast: float | None,
    scenarios: Mapping[str, Any],
    *,
    previous: float | None = None,
) -> float | None:
    """Relative surprise normalised by the archetype's historical scale (bps).

    When ``forecast == 0.0`` (common for MoM CPI / retail sales), falls back to
    ``abs(previous)`` when non-zero else ``1.0`` so a ``0.0% -> +0.4%`` shock
    is still scored instead of silently becoming ``None``.
    """

    if actual is None or forecast is None:
        return None
    denom = abs(float(forecast))
    if denom <= 1e-12:
        prev_val = _num(previous)
        denom = abs(float(prev_val)) if (prev_val is not None and abs(prev_val) > 1e-12) else 1.0
    scale_bps = _num(scenarios.get("historical_scale_bps")) or 60.0
    if scale_bps <= 0.0:
        scale_bps = 60.0
    surprise_bps = (float(actual) - float(forecast)) / denom * 10_000.0
    return round(surprise_bps / scale_bps, 4)


class MacroCalendarStore:
    """Isolated ``macro_calendar.sqlite3`` writer (never touches other DBs)."""

    def __init__(self, db_path: Path | str = DEFAULT_MACRO_CALENDAR_DB) -> None:
        self.db_path = Path(db_path)
        self._conn: sqlite3.Connection | None = None

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_MACRO_CALENDAR_SCHEMA_DDL)
        conn.commit()
        self._conn = conn
        return conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "MacroCalendarStore":
        self._connect()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def init_schema(self) -> None:
        self._connect()

    def _prepare_event(
        self,
        event: Mapping[str, Any],
        observed: int,
        companions: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        code = normalize_country(event.get("country"))
        title = str(event.get("title_en") or "")
        arch = _resolve_archetype(code, title, event.get("archetype") or "")
        forecast = _num(event.get("forecast"))
        previous = _num(event.get("previous"))
        actual = _num(event.get("actual"))
        epoch = _as_epoch(event.get("event_epoch")) or 0
        # Never record a release actual before the event could have occurred:
        # a feed revision observed more than 60s before the scheduled instant is
        # a parse/look-ahead artefact, not a real release.
        if actual is not None and epoch > 0 and observed < epoch - 60:
            actual = None
        fields = _tehran_fields(epoch)
        scenarios = event.get("pre_event_scenarios")
        if not isinstance(scenarios, Mapping) or not scenarios:
            scenarios = build_pre_event_scenarios(arch, code, title, forecast, previous)
        channel_map = event.get("channel_map")
        if not isinstance(channel_map, (list, tuple)) or not channel_map:
            channel_map = compute_channel_map(
                code, title, arch, event.get("event_category")
            )
        initial = _num(event.get("initial_actual"))
        if initial is None:
            initial = actual
        event_id = str(event.get("event_id") or "") or canonical_event_id(
            code, arch, title, epoch
        )
        effective = initial
        return {
            "event_id": event_id,
            "country": code,
            "raw_country": str(event.get("raw_country") or event.get("country") or ""),
            "source": str(event.get("source") or ""),
            "timezone": str(event.get("timezone") or ECONOMY_TIMEZONES.get(code, "UTC")),
            "is_exact_time": bool(event.get("is_exact_time")),
            "event_epoch": int(epoch),
            "event_time_utc": str(event.get("event_time_utc") or _utc_iso(epoch)),
            "tehran_dt_fa": str(event.get("tehran_dt_fa") or fields["fa_datetime"]),
            "schedule_revision_history_json": _json_dump(
                list(event.get("schedule_revision_history") or [])
            ),
            "title_en": title,
            "title_fa": str(event.get("title_fa") or _title_fa(arch, title)),
            "archetype": arch,
            "event_category": str(event.get("event_category") or ""),
            "importance": str(event.get("importance") or "ORANGE_TIER2"),
            "previous": previous,
            "forecast": forecast,
            "forecast_updated_epoch": observed if forecast is not None else 0,
            "initial_actual": initial,
            "initial_actual_epoch": observed if initial is not None else None,
            "revised_actual": None,
            "revised_actual_epoch": None,
            "unit": str(event.get("unit") or ""),
            "surprise_abs": (
                None
                if effective is None or forecast is None
                else round(effective - forecast, 6)
            ),
            "surprise_z": _surprise_z(effective, forecast, scenarios, previous=previous),
            "initial_surprise_z": _surprise_z(effective, forecast, scenarios, previous=previous),
            "companion_indicators_json": _json_dump(list(companions)),
            "channel_map_json": _json_dump([str(item) for item in channel_map]),
            "pre_event_scenarios_json": _json_dump(dict(scenarios)),
            "updated_epoch": observed,
            "_incoming_actual": actual,
            "_scenarios": dict(scenarios),
        }

    def _merge_event(
        self, old: Mapping[str, Any], new: dict[str, Any], observed: int
    ) -> dict[str, Any]:
        old_epoch = int(old.get("event_epoch") or 0)
        new_epoch = int(new.get("event_epoch") or 0)
        try:
            history = list(json.loads(str(old.get("schedule_revision_history_json") or "[]")))
        except ValueError:
            history = []
        if old_epoch > 0 and new_epoch > 0 and old_epoch != new_epoch:
            history.append(
                {
                    "observed_epoch": observed,
                    "old_event_epoch": old_epoch,
                    "new_event_epoch": new_epoch,
                    "source": str(new.get("source") or ""),
                }
            )
        forecast = _num(old.get("forecast"))
        forecast_updated = int(old.get("forecast_updated_epoch") or 0)
        initial = _num(old.get("initial_actual"))
        initial_epoch = old.get("initial_actual_epoch")
        revised = _num(old.get("revised_actual"))
        revised_epoch = old.get("revised_actual_epoch")
        incoming = _num(new.get("_incoming_actual"))
        # Reject premature pre-event actuals: a release actual observed more than
        # 60s before the scheduled instant cannot be real (feed look-ahead bug).
        if incoming is not None and new_epoch > 0 and observed < new_epoch - 60:
            incoming = None
        newly_released = False
        if incoming is not None:
            if initial is None:
                initial = incoming
                initial_epoch = observed
                newly_released = True
            elif abs(incoming - initial) > 1e-9:
                if revised is None or abs(incoming - revised) > 1e-9:
                    revised = incoming
                    revised_epoch = observed
        if initial is not None and old.get("forecast") is not None:
            # Freeze the pre-release consensus forecast once the release actual
            # is known: post-release feed revisions must not rewrite consensus.
            forecast = _num(old.get("forecast"))
            forecast_updated = int(old.get("forecast_updated_epoch") or 0)
        elif new.get("forecast") is not None and not _close(
            new.get("forecast"), old.get("forecast")
        ):
            forecast = _num(new.get("forecast"))
            forecast_updated = observed
        scenarios = new.get("_scenarios") or {}
        if not scenarios:
            try:
                scenarios = dict(
                    json.loads(str(old.get("pre_event_scenarios_json") or "{}"))
                )
            except ValueError:
                scenarios = {}
        merged = dict(new)
        merged["initial_actual"] = initial
        merged["initial_actual_epoch"] = initial_epoch
        merged["revised_actual"] = revised
        merged["revised_actual_epoch"] = revised_epoch
        merged["forecast"] = forecast
        merged["forecast_updated_epoch"] = forecast_updated
        merged["schedule_revision_history_json"] = _json_dump(history)
        effective = revised if revised is not None else initial
        merged["surprise_abs"] = (
            None
            if effective is None or forecast is None
            else round(effective - forecast, 6)
        )
        prev_eff = merged.get("previous") if merged.get("previous") is not None else old.get("previous")
        merged["surprise_z"] = _surprise_z(effective, forecast, scenarios, previous=prev_eff)
        merged["initial_surprise_z"] = _surprise_z(initial, forecast, scenarios, previous=prev_eff)
        for field in (
            "title_en",
            "title_fa",
            "archetype",
            "event_category",
            "importance",
            "unit",
            "raw_country",
            "timezone",
            "event_time_utc",
            "tehran_dt_fa",
        ):
            if not merged.get(field) and old.get(field):
                merged[field] = old.get(field)
        if merged.get("previous") is None and old.get("previous") is not None:
            merged["previous"] = old.get("previous")
        if merged.get("channel_map_json") in (None, "", "[]") and old.get(
            "channel_map_json"
        ) not in (None, "", "[]"):
            merged["channel_map_json"] = old.get("channel_map_json")
        if merged.get("pre_event_scenarios_json") in (None, "", "{}") and old.get(
            "pre_event_scenarios_json"
        ) not in (None, "", "{}"):
            merged["pre_event_scenarios_json"] = old.get("pre_event_scenarios_json")
        if merged.get("companion_indicators_json") in (None, "", "[]") and old.get(
            "companion_indicators_json"
        ) not in (None, "", "[]"):
            merged["companion_indicators_json"] = old.get("companion_indicators_json")
        merged["updated_epoch"] = observed
        merged["_newly_released"] = newly_released
        return merged

    def _params(self, row: Mapping[str, Any]) -> list[Any]:
        params: list[Any] = []
        for column in _EVENT_COLUMNS:
            value = row.get(column)
            if column == "is_exact_time":
                value = 1 if value else 0
            elif column.endswith("_json") and not isinstance(value, str):
                if value is None:
                    value = "{}" if column.startswith("pre_event") else "[]"
                else:
                    value = _json_dump(value)
            params.append(value)
        return params

    def _insert(self, conn: sqlite3.Connection, row: Mapping[str, Any]) -> None:
        columns = ",".join(_EVENT_COLUMNS)
        placeholders = ",".join("?" * len(_EVENT_COLUMNS))
        conn.execute(
            f"INSERT INTO macro_calendar_events ({columns}) VALUES ({placeholders})",
            self._params(row),
        )

    def _update(self, conn: sqlite3.Connection, row: Mapping[str, Any]) -> None:
        assignments = ",".join(
            f"{column} = ?" for column in _EVENT_COLUMNS if column != "event_id"
        )
        params = [
            params_value
            for column, params_value in zip(_EVENT_COLUMNS, self._params(row))
            if column != "event_id"
        ]
        params.append(str(row.get("event_id") or ""))
        conn.execute(
            f"UPDATE macro_calendar_events SET {assignments} WHERE event_id = ?",
            params,
        )

    def upsert_events(
        self, events: Iterable[Mapping[str, Any]], observed_epoch: int
    ) -> dict[str, Any]:
        """Immutable ``initial_actual`` + revision-safe upsert."""

        observed = int(observed_epoch)
        inputs: list[dict[str, Any]] = []
        for event in events or ():
            if not isinstance(event, Mapping):
                continue
            epoch = _as_epoch(event.get("event_epoch"))
            if epoch is None:
                continue
            row = dict(event)
            if not row.get("event_id"):
                row["event_id"] = canonical_event_id(
                    row.get("country"), row.get("archetype"), row.get("title_en"), epoch
                )
            inputs.append(row)
        # Collapse duplicate batch items that describe the same release (same
        # country/archetype/epoch/title) keeping the richest copy so a forecast-
        # only duplicate can never clobber a forecast+previous+actual sibling.
        deduped_inputs: dict[tuple[str, str, int, str], dict[str, Any]] = {}
        for row in inputs:
            dedupe_key = (
                normalize_country(row.get("country")),
                str(row.get("archetype") or "").strip(),
                int(_as_epoch(row.get("event_epoch")) or 0),
                str(row.get("title_en") or "").strip().lower(),
            )
            existing_row = deduped_inputs.get(dedupe_key)
            if existing_row is None:
                deduped_inputs[dedupe_key] = row
                continue
            if _event_richness(row) > _event_richness(existing_row):
                richest, poorer = row, existing_row
            else:
                richest, poorer = existing_row, row
            merged_row = dict(richest)
            for field in (
                "actual",
                "forecast",
                "previous",
                "unit",
                "title_fa",
                "channel_map",
                "pre_event_scenarios",
                "event_category",
            ):
                if merged_row.get(field) in (None, "", [], {}) and poorer.get(
                    field
                ) not in (None, "", [], {}):
                    merged_row[field] = poorer.get(field)
            deduped_inputs[dedupe_key] = merged_row
        inputs = list(deduped_inputs.values())
        companions = link_companion_indicators(inputs)
        conn = self._connect()
        inserted = 0
        updated = 0
        newly_released: list[str] = []
        for row in inputs:
            event_id = str(row["event_id"])
            prepared = self._prepare_event(row, observed, companions.get(event_id, []))
            existing = conn.execute(
                "SELECT * FROM macro_calendar_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            if existing is None:
                self._insert(conn, prepared)
                inserted += 1
                if prepared.get("initial_actual") is not None:
                    newly_released.append(event_id)
                continue
            merged = self._merge_event(dict(existing), prepared, observed)
            self._update(conn, merged)
            updated += 1
            if merged.get("_newly_released"):
                newly_released.append(event_id)
        conn.commit()
        return {
            "inserted": inserted,
            "updated": updated,
            "newly_released": newly_released,
            "total": inserted + updated,
        }

    @staticmethod
    def _row_to_event(row: Mapping[str, Any]) -> dict[str, Any]:
        data = dict(row)
        for field, fallback in (
            ("channel_map", []),
            ("pre_event_scenarios", {}),
            ("companion_indicators", []),
            ("schedule_revision_history", []),
        ):
            key = f"{field}_json"
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                try:
                    data[field] = json.loads(value)
                    continue
                except ValueError:
                    pass
            data[field] = fallback
        initial = _num(data.get("initial_actual"))
        revised = _num(data.get("revised_actual"))
        data["actual"] = revised if revised is not None else initial
        data["schedule_confirmed"] = _schedule_confirmed_value(data)
        return data

    def get_events(
        self,
        *,
        start_epoch: int | None = None,
        end_epoch: int | None = None,
        importance: str | None = None,
        channel: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        conn = self._connect()
        clauses: list[str] = []
        args: list[Any] = []
        if start_epoch is not None:
            clauses.append("event_epoch >= ?")
            args.append(int(start_epoch))
        if end_epoch is not None:
            clauses.append("event_epoch <= ?")
            args.append(int(end_epoch))
        if importance:
            clauses.append("importance = ?")
            args.append(str(importance))
        sql = "SELECT * FROM macro_calendar_events"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY event_epoch ASC, event_id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(int(limit))
        rows = [self._row_to_event(row) for row in conn.execute(sql, args).fetchall()]
        if channel:
            key = str(channel).upper()
            rows = [
                row for row in rows if key in [str(item) for item in row.get("channel_map") or []]
            ]
        return rows

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        row = conn.execute(
            "SELECT * FROM macro_calendar_events WHERE event_id = ?", (str(event_id),)
        ).fetchone()
        return None if row is None else self._row_to_event(dict(row))

    def save_equity_watch(self, snapshot: Mapping[str, Any]) -> None:
        indices = snapshot.get("indices")
        indices = indices if isinstance(indices, Mapping) else {}

        def block(key: str, field: str) -> float | None:
            item = indices.get(key)
            return _num(item.get(field)) if isinstance(item, Mapping) else None

        conn = self._connect()
        conn.execute(
            "INSERT INTO us_equity_watch_snapshots "
            "(ts_epoch, equity_regime_tag, spx_chg_pct, ndx_chg_pct, vix_price, "
            "us10y_price, dxy_price, xau_chg_pct, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                int(snapshot.get("as_of_epoch") or _epoch_now()),
                str(snapshot.get("equity_regime_tag") or ""),
                block("SPX", "change_pct_1d"),
                block("NDX", "change_pct_1d"),
                block("VIX", "price"),
                block("US10Y", "price"),
                block("DXY", "price"),
                block("XAUUSD", "change_pct_1d"),
                _json_dump(dict(snapshot)),
            ),
        )
        conn.commit()

    def log_latency(
        self, rows: Iterable[Mapping[str, Any]], *, run_epoch: int, run_mode: str
    ) -> int:
        conn = self._connect()
        count = 0
        for row in rows or ():
            conn.execute(
                "INSERT INTO macro_calendar_latency_log "
                "(run_epoch, run_mode, event_id, source_release_epoch, fetch_ms, "
                "parse_store_ms, analysis_ms, desk_rerun_ms, publish_ms, "
                "source_to_detect_sec, sources_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(run_epoch),
                    str(run_mode),
                    str(row.get("event_id") or ""),
                    _as_epoch(row.get("source_release_epoch")),
                    _num(row.get("fetch_ms")),
                    _num(row.get("parse_store_ms")),
                    _num(row.get("analysis_ms")),
                    _num(row.get("desk_rerun_ms")),
                    _num(row.get("publish_ms")),
                    _num(row.get("source_to_detect_sec")),
                    _json_dump(list(row.get("sources") or [])),
                ),
            )
            count += 1
        conn.commit()
        return count

    def recent_latency(self, limit: int = 10) -> list[dict[str, Any]]:
        conn = self._connect()
        rows = conn.execute(
            "SELECT * FROM macro_calendar_latency_log ORDER BY log_id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_meta(self, key: str) -> str | None:
        conn = self._connect()
        row = conn.execute(
            "SELECT value FROM macro_calendar_meta WHERE key = ?", (str(key),)
        ).fetchone()
        return None if row is None else str(row["value"])

    def set_meta(self, key: str, value: object) -> None:
        conn = self._connect()
        conn.execute(
            "INSERT INTO macro_calendar_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(key), str(value)),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Event-clock sniper
# ---------------------------------------------------------------------------


def should_activate_sniper(
    db_path: Path | str = DEFAULT_MACRO_CALENDAR_DB,
    *,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """True when a ``RED_TIER1`` release window is open (25s polling)."""

    now_ts = int(now_epoch if now_epoch is not None else _epoch_now())
    inactive: dict[str, Any] = {
        "active": False,
        "recommended_poll_sec": REGULAR_REFRESH_INTERVAL_SEC,
        "target_events": [],
        "now_epoch": now_ts,
    }
    path = Path(db_path)
    if not path.exists():
        return inactive
    try:
        store = MacroCalendarStore(path)
        events = store.get_events(importance="RED_TIER1")
        store.close()
    except (sqlite3.Error, OSError):
        return inactive
    targets: list[dict[str, Any]] = []
    for event in events:
        epoch = _as_epoch(event.get("event_epoch")) or 0
        if epoch <= 0:
            continue
        if not (
            epoch - SNIPER_PRE_WINDOW_SEC
            <= now_ts
            <= epoch + SNIPER_POST_WINDOW_SEC
        ):
            continue
        initial = _num(event.get("initial_actual"))
        actual_epoch = _as_epoch(event.get("initial_actual_epoch"))
        if initial is None or (
            actual_epoch is not None
            and now_ts - actual_epoch <= SNIPER_ACTUAL_GRACE_SEC
        ):
            targets.append(
                {
                    "event_id": str(event.get("event_id") or ""),
                    "country": str(event.get("country") or ""),
                    "title_en": str(event.get("title_en") or ""),
                    "title_fa": str(event.get("title_fa") or ""),
                    "event_epoch": int(epoch),
                    "tehran_dt_fa": str(event.get("tehran_dt_fa") or ""),
                    "minutes_to_event": round((epoch - now_ts) / 60.0, 1),
                    "has_actual": initial is not None,
                }
            )
    return {
        "active": bool(targets),
        "recommended_poll_sec": (
            SNIPER_POLL_INTERVAL_SEC if targets else REGULAR_REFRESH_INTERVAL_SEC
        ),
        "target_events": targets,
        "now_epoch": now_ts,
    }


def run_event_clock_sniper_poll(
    db_path: Path | str = DEFAULT_MACRO_CALENDAR_DB,
    *,
    now_epoch: int | None = None,
    timeout: float = 6.0,
    fetch_text: Callable[..., str] | None = None,
) -> dict[str, Any]:
    """Narrow +/-2h pull around the release clock with a latency audit."""

    observed = int(now_epoch if now_epoch is not None else _epoch_now())
    store = MacroCalendarStore(db_path)
    try:
        store.init_schema()
        fetch_started = time.monotonic()
        tv_events, tv_ms = _fetch_tradingview_window(
            observed - 7_200,
            observed + 7_200,
            timeout=float(timeout),
            fetch_text=fetch_text,
            now_epoch=observed,
        )
        fe_events, fe_ms = fetch_faireconomy_calendars(
            timeout=float(timeout), fetch_text=fetch_text, now_epoch=observed
        )
        fetch_ms = round((time.monotonic() - fetch_started) * 1000.0, 2)
        parse_started = time.monotonic()
        upsert = store.upsert_events(
            _assign_canonical_ids(list(tv_events) + list(fe_events)), observed
        )
        parse_store_ms = round((time.monotonic() - parse_started) * 1000.0, 2)
        analysis_started = time.monotonic()
        sniper = should_activate_sniper(db_path, now_epoch=observed)
        released: list[dict[str, Any]] = []
        for event_id in upsert.get("newly_released") or []:
            event = store.get_event(str(event_id))
            if event is None:
                continue
            epoch = _as_epoch(event.get("event_epoch")) or observed
            released.append(
                {
                    "event_id": str(event_id),
                    "country": str(event.get("country") or ""),
                    "title_en": str(event.get("title_en") or ""),
                    "title_fa": str(event.get("title_fa") or ""),
                    "event_epoch": int(epoch),
                    "source_release_epoch": int(epoch),
                    "initial_actual": _num(event.get("initial_actual")),
                    "revised_actual": _num(event.get("revised_actual")),
                    "forecast": _num(event.get("forecast")),
                    "surprise_z": _num(event.get("surprise_z")),
                    "source_to_detect_sec": round(max(0.0, float(observed - epoch)), 2),
                }
            )
        analysis_ms = round((time.monotonic() - analysis_started) * 1000.0, 2)
        latency = {
            "fetch_ms": fetch_ms,
            "parse_store_ms": parse_store_ms,
            "analysis_ms": analysis_ms,
            "tv_fetch_ms": tv_ms,
            "faireconomy_fetch_ms": fe_ms,
            "sources": ["tradingview_calendar", "faireconomy_calendar"],
        }
        store.log_latency(
            [
                {
                    "event_id": item["event_id"],
                    "source_release_epoch": item["source_release_epoch"],
                    "fetch_ms": fetch_ms,
                    "parse_store_ms": parse_store_ms,
                    "analysis_ms": analysis_ms,
                    "source_to_detect_sec": item["source_to_detect_sec"],
                    "sources": latency["sources"],
                }
                for item in released
            ],
            run_epoch=observed,
            run_mode="SNIPER_POLL",
        )
        return {
            "status": "OK",
            "run_mode": "SNIPER_POLL",
            "sniper_active": bool(sniper.get("active")),
            "recommended_poll_sec": sniper.get("recommended_poll_sec"),
            "target_events": sniper.get("target_events"),
            "newly_released": released,
            "upsert": upsert,
            "latency": latency,
        }
    except Exception as exc:  # noqa: BLE001 - never break the daemon tick
        return {
            "status": "ERROR",
            "run_mode": "SNIPER_POLL",
            "error": f"{type(exc).__name__}: {exc}",
            "newly_released": [],
            "latency": {},
        }
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Roadmaps, summary & smart-cadence cycle
# ---------------------------------------------------------------------------


def _roadmap_event(event: Mapping[str, Any]) -> dict[str, Any]:
    code = str(event.get("country") or "")
    channel_map = event.get("channel_map")
    if not isinstance(channel_map, (list, tuple)):
        channel_map = _event_json_field(event, "channel_map", [])
    scenarios = event.get("pre_event_scenarios")
    if not isinstance(scenarios, Mapping):
        scenarios = _event_json_field(event, "pre_event_scenarios", {})
    return {
        "event_id": str(event.get("event_id") or ""),
        "country": code,
        "economy_label_fa": ECONOMY_LABELS_FA.get(code, code),
        "title_en": str(event.get("title_en") or ""),
        "title_fa": str(event.get("title_fa") or ""),
        "archetype": str(event.get("archetype") or ""),
        "importance": str(event.get("importance") or ""),
        "event_epoch": int(_as_epoch(event.get("event_epoch")) or 0),
        "event_time_utc": str(event.get("event_time_utc") or ""),
        "tehran_dt_fa": str(event.get("tehran_dt_fa") or ""),
        "is_exact_time": bool(event.get("is_exact_time")),
        "schedule_confirmed": _schedule_confirmed_value(event),
        "channel_map": [str(item) for item in channel_map]
        if isinstance(channel_map, (list, tuple))
        else [],
        "forecast": _num(event.get("forecast")),
        "previous": _num(event.get("previous")),
        "initial_actual": _num(event.get("initial_actual")),
        "pre_event_scenarios": dict(scenarios)
        if isinstance(scenarios, Mapping)
        else {},
    }


def _iso_week_key(epoch: int) -> str:
    calendar = datetime.fromtimestamp(int(epoch), timezone.utc).isocalendar()
    return f"{calendar.year}-W{calendar.week:02d}"


def build_monthly_roadmap(
    db_path: Path | str = DEFAULT_MACRO_CALENDAR_DB,
    *,
    as_of_epoch: int | None = None,
    days_ahead: int = CALENDAR_LOOKAHEAD_DAYS,
) -> dict[str, Any]:
    """30-35 day forward roadmap grouped by ISO week and by economy."""

    as_of = int(as_of_epoch if as_of_epoch is not None else _epoch_now())
    end = as_of + int(days_ahead) * 86_400
    store = MacroCalendarStore(db_path)
    try:
        events = store.get_events(start_epoch=as_of, end_epoch=end)
    finally:
        store.close()
    events = [
        event
        for event in events
        if str(event.get("importance") or "") in {"RED_TIER1", "ORANGE_TIER2"}
    ]
    by_week: dict[str, dict[str, Any]] = {}
    by_economy: dict[str, dict[str, Any]] = {
        code: {"label_fa": ECONOMY_LABELS_FA[code], "count": 0, "red_tier1": 0}
        for code in PRIORITY_ECONOMIES
    }
    red: list[dict[str, Any]] = []
    for event in events:
        code = str(event.get("country") or "")
        if code in by_economy:
            by_economy[code]["count"] += 1
            if str(event.get("importance")) == "RED_TIER1":
                by_economy[code]["red_tier1"] += 1
        week_key = _iso_week_key(int(event.get("event_epoch") or as_of))
        bucket = by_week.setdefault(week_key, {"week": week_key, "events": []})
        bucket["events"].append(_roadmap_event(event))
        if str(event.get("importance")) == "RED_TIER1":
            red.append(_roadmap_event(event))
    weeks = [by_week[key] for key in sorted(by_week)]
    return {
        "as_of_epoch": as_of,
        "generated_utc": _utc_iso(as_of),
        "days_ahead": int(days_ahead),
        "window_end_epoch": end,
        "event_count": len(events),
        "red_tier1_count": len(red),
        "orange_tier2_count": len(events) - len(red),
        "by_economy": by_economy,
        "by_week": weeks,
        "red_tier1": red,
    }


def build_weekly_roadmap(
    db_path: Path | str = DEFAULT_MACRO_CALENDAR_DB,
    *,
    as_of_epoch: int | None = None,
) -> dict[str, Any]:
    """Rolling 7-day roadmap with red-tier spotlights and pre-event priors."""

    as_of = int(as_of_epoch if as_of_epoch is not None else _epoch_now())
    end = as_of + 7 * 86_400
    store = MacroCalendarStore(db_path)
    try:
        events = store.get_events(start_epoch=as_of, end_epoch=end)
    finally:
        store.close()
    events = [
        event
        for event in events
        if str(event.get("importance") or "") in {"RED_TIER1", "ORANGE_TIER2"}
    ]
    compact = [_roadmap_event(event) for event in events]
    spotlights = [item for item in compact if item["importance"] == "RED_TIER1"]
    return {
        "as_of_epoch": as_of,
        "generated_utc": _utc_iso(as_of),
        "window_end_epoch": end,
        "event_count": len(compact),
        "red_tier1_count": len(spotlights),
        "events": compact,
        "spotlights": spotlights,
    }


def _latency_audit(db_path: Path | str) -> dict[str, Any]:
    store = MacroCalendarStore(db_path)
    try:
        rows = store.recent_latency(limit=10)
    except sqlite3.Error:
        rows = []
    finally:
        store.close()
    detects = [
        float(row["source_to_detect_sec"])
        for row in rows
        if row.get("source_to_detect_sec") is not None
    ]
    return {
        "count": len(rows),
        "recent": rows,
        "max_source_to_detect_sec": max(detects) if detects else None,
        "avg_fetch_ms": (
            round(sum(float(row.get("fetch_ms") or 0.0) for row in rows) / len(rows), 2)
            if rows
            else None
        ),
    }


def build_macro_calendar_summary(
    db_path: Path | str = DEFAULT_MACRO_CALENDAR_DB,
    *,
    as_of_epoch: int | None = None,
    last_cycle: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Counts + sniper state + weekly/monthly roadmaps + latency audit."""

    as_of = int(as_of_epoch if as_of_epoch is not None else _epoch_now())
    db = Path(db_path)
    store = MacroCalendarStore(db)
    try:
        events = store.get_events()
    finally:
        store.close()
    by_economy = {
        code: {"label_fa": ECONOMY_LABELS_FA[code], "count": 0}
        for code in PRIORITY_ECONOMIES
    }
    red = 0
    orange = 0
    released = 0
    for event in events:
        code = str(event.get("country") or "")
        if code in by_economy:
            by_economy[code]["count"] += 1
        importance = str(event.get("importance") or "")
        if importance == "RED_TIER1":
            red += 1
        elif importance == "ORANGE_TIER2":
            orange += 1
        if _num(event.get("initial_actual")) is not None:
            released += 1
    upcoming_red = sorted(
        (
            event
            for event in events
            if str(event.get("importance") or "") == "RED_TIER1"
            and int(event.get("event_epoch") or 0) >= as_of
        ),
        key=lambda item: int(item.get("event_epoch") or 0),
    )
    return {
        "schema_version": MACRO_CALENDAR_SCHEMA_VERSION,
        "generated_utc": _utc_iso(as_of),
        "as_of_epoch": as_of,
        "available": db.exists() and bool(events),
        "last_cycle": dict(last_cycle or {}),
        "counts": {
            "total": len(events),
            "red_tier1": red,
            "orange_tier2": orange,
            "released": released,
            "by_economy": by_economy,
        },
        "next_red_tier1": (
            _roadmap_event(upcoming_red[0]) if upcoming_red else None
        ),
        "sniper": should_activate_sniper(db, now_epoch=as_of),
        "weekly_roadmap": build_weekly_roadmap(db, as_of_epoch=as_of),
        "monthly_roadmap": build_monthly_roadmap(db, as_of_epoch=as_of),
        "latency_audit": _latency_audit(db),
    }


def _write_json_atomic(path: Path | str, payload: Mapping[str, Any]) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(
        f".{target.name}.tmp-{os.getpid()}-{int(time.time() * 1000)}"
    )
    data = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass
    return target


_RADAR_ENTITY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "US": ("fed", "fomc", "powell", "federal reserve", "u.s.", "us ", "america", "treasury", "dollar", "eia"),
    "JP": ("boj", "bank of japan", "ueda", "japan", "japanese", "yen", "jpy", "jgb", "tokyo"),
    "EU": ("ecb", "lagarde", "eurozone", "euro area", "european central bank", "euro"),
    "UK": ("boe", "bank of england", "bailey", "uk ", "britain", "british", "sterling", "mpc"),
    "CN": ("pboc", "china", "chinese", "yuan", "cny", "beijing"),
    "CH": ("snb", "swiss national bank", "switzerland", "swiss", "chf", "franc"),
    "CA": ("boc", "bank of canada", "canada", "canadian", "cad", "loonie"),
    "AU": ("rba", "reserve bank of australia", "australia", "australian", "aud"),
    "IR": ("iran", "tehran", "cbi", "ایران", "تهران", "بانک مرکزی"),
}

_RADAR_TOPIC_KEYWORDS: dict[str, tuple[str, ...]] = {
    "RATE": ("rate", "hike", "cut", "policy", "hawkish", "dovish", "yield", "press conference", "intervention", "carry trade", "نرخ بهره"),
    "CPI": ("cpi", "inflation", "pce", "price index", "core", "تورم"),
    "JOBS": ("payroll", "nfp", "unemployment", "jobs", "claims", "wage", "اشتغال"),
    "GDP": ("gdp", "gross domestic product", "growth", "تولید ناخالص"),
    "PMI": ("pmi", "ism", "manufacturing", "services", "tankan", "شاخص مدیران"),
    "GOLD_RESERVES": ("gold reserves", "pboc gold", "ذخایر طلا"),
    "ENERGY": ("crude oil", "inventories", "eia", "opec", "brent", "wti", "natural gas"),
    "MACRO": ("central bank", "rate", "inflation", "gdp", "policy", "treasury", "gold"),
}

_RADAR_QUERY_BY_PAIR: dict[tuple[str, str], str] = {
    ("JP", "RATE"): '("Bank of Japan" OR BOJ OR Ueda) ("rate" OR "hike" OR "yen" OR "gold")',
    ("JP", "CPI"): '(Japan OR Tokyo) (CPI OR inflation) (BOJ OR yen)',
    ("US", "RATE"): '("Federal Reserve" OR FOMC OR Powell) ("rate" OR "gold" OR "dollar")',
    ("US", "CPI"): '(US OR America) (CPI OR PCE OR inflation) (Fed OR gold)',
    ("US", "JOBS"): '(US OR payrolls OR NFP OR unemployment) (Fed OR gold)',
    ("US", "ENERGY"): '(EIA OR OPEC OR "crude oil inventories") (WTI OR Brent OR oil OR inflation)',
    ("EU", "RATE"): '(ECB OR Lagarde) ("rate" OR "inflation" OR "euro" OR "gold")',
    ("UK", "RATE"): '("Bank of England" OR BOE OR Bailey) ("rate" OR "inflation" OR "pound")',
    ("CH", "RATE"): '(SNB OR "Swiss National Bank") ("rate" OR "franc" OR "gold")',
    ("CA", "RATE"): '("Bank of Canada" OR BOC) ("rate" OR "inflation" OR "oil")',
    ("AU", "RATE"): '(RBA OR "Reserve Bank of Australia") ("rate" OR "inflation" OR "gold")',
    ("CN", "GOLD_RESERVES"): '(PBOC OR China) ("gold reserves" OR "LPR" OR "rate" OR "yuan" OR "stimulus")',
    ("CN", "RATE"): '(PBOC OR China) ("gold reserves" OR "LPR" OR "rate" OR "yuan" OR "stimulus")',
}

_RADAR_COUNTRY_TOKEN: dict[str, str] = {
    "US": '(US OR "Federal Reserve")',
    "JP": '(Japan OR BOJ)',
    "EU": '(Eurozone OR ECB)',
    "UK": '(UK OR "Bank of England")',
    "CN": '(China OR PBOC)',
    "CH": '(Switzerland OR SNB)',
    "CA": '(Canada OR "Bank of Canada")',
    "AU": '(Australia OR RBA)',
}

_RADAR_THEME_TOKEN: dict[str, str] = {
    "RATE": '("rate" OR "policy")',
    "CPI": '(CPI OR inflation)',
    "JOBS": '(payrolls OR NFP OR unemployment)',
    "GDP": 'GDP',
    "PMI": '(PMI OR ISM OR Tankan)',
    "GOLD_RESERVES": '"gold reserves"',
    "ENERGY": '(EIA OR OPEC OR "crude oil")',
    "MACRO": '(inflation OR rate OR gold)',
}


def _classify_radar_theme(country: str, title_en: object, archetype: object) -> str:
    code = normalize_country(country)
    arch = str(archetype or "").strip().upper()
    padded = f" {_title_key(title_en)} "
    if code == "CN" and ("GOLD_RESERVES" in arch or "gold reserves" in padded):
        return "GOLD_RESERVES"
    if (
        "crude oil inventories" in padded
        or "eia crude" in padded
        or "opec" in padded
        or "natural gas storage" in padded
    ):
        return "ENERGY"
    if (
        "interest rate" in padded
        or "policy rate" in padded
        or "boj" in padded
        or "fomc" in padded
        or "snb" in padded
        or "rba" in padded
        or "boc" in padded
        or "bank rate" in padded
        or "lpr" in padded
        or "press conference" in padded
        or "monetary policy" in padded
        or arch in {"US_FOMC", "CN_LPR"}
    ):
        return "RATE"
    if "cpi" in padded or "inflation" in padded or "pce" in padded or "hicp" in padded or arch in {"US_CPI", "US_PCE"}:
        return "CPI"
    if "payroll" in padded or " nfp " in padded or "unemployment" in padded or "claims" in padded or "earnings" in padded or arch in {"US_NFP", "US_UNRATE", "US_AHE"}:
        return "JOBS"
    if " gdp " in padded or "gross domestic product" in padded:
        return "GDP"
    if " pmi " in padded or " ism " in padded or "tankan" in padded or arch in {"US_ISM_MFG", "US_ISM_SVC"}:
        return "PMI"
    return "MACRO"


def _radar_stage(delta_sec: int) -> tuple[str, int, float, int]:
    if delta_sec <= 3600:
        return "CRITICAL_1H", 4, 0.45, 180
    if delta_sec <= 6 * 3600:
        return "IMMINENT_6H", 3, 0.35, 300
    if delta_sec <= 24 * 3600:
        return "BUILDUP_24H", 2, 0.25, 900
    return "WATCH_72H", 1, 0.15, 1800


def load_approaching_macro_radar(
    db_path: Path | str = DEFAULT_MACRO_CALENDAR_DB,
    *,
    now_epoch: int | None = None,
    horizon_hours: float = 72.0,
    post_event_hours: float = 2.0,
    max_items: int = 6,
) -> list[dict[str, Any]]:
    """Return deduplicated approaching macro events with escalating anticipation stages."""

    path = Path(db_path)
    if not path.exists():
        return []
    now = int(now_epoch if now_epoch is not None else _epoch_now())
    lo = now - int(max(0.0, float(post_event_hours)) * 3600)
    hi = now + int(max(0.0, float(horizon_hours)) * 3600)
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            """
            SELECT event_id, country, title_en, title_fa, archetype, event_category,
                   importance, event_epoch, event_time_utc, forecast, previous,
                   initial_actual, initial_actual_epoch
            FROM macro_calendar_events
            WHERE event_epoch BETWEEN ? AND ?
              AND importance IN ('RED_TIER1', 'ORANGE_TIER2')
            ORDER BY event_epoch ASC, event_id ASC
            """,
            (lo, hi),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()

    by_pair: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        country = normalize_country(row["country"])
        if country not in RADAR_ECONOMIES:
            continue
        imp = str(row["importance"] or "").upper()
        theme = _classify_radar_theme(country, row["title_en"], row["archetype"])
        if imp != "RED_TIER1" and theme not in {"RATE", "CPI", "GOLD_RESERVES", "ENERGY"}:
            continue
        ev_epoch = int(row["event_epoch"])
        delta_sec = ev_epoch - now
        stage, stage_rank, boost, refresh_sec = _radar_stage(delta_sec)
        pair = (country, theme)
        imp_rank = 0 if imp == "RED_TIER1" else 1
        sort_key = (-stage_rank, imp_rank, abs(delta_sec), ev_epoch)
        existing = by_pair.get(pair)
        if existing is not None and existing["_sort_key"] <= sort_key:
            continue
        if country == "IR":
            query_en = ""
        else:
            query_en = _RADAR_QUERY_BY_PAIR.get(pair) or (
                f"{_RADAR_COUNTRY_TOKEN.get(country, country)} "
                f"{_RADAR_THEME_TOKEN.get(theme, 'gold')}"
            )
        ia_ep = row["initial_actual_epoch"]
        initial_actual = (
            _num(row["initial_actual"])
            if ia_ep is not None and int(ia_ep) <= now
            else None
        )
        by_pair[pair] = {
            "_sort_key": sort_key,
            "radar_key": f"{country.lower()}_{theme.lower()}",
            "country": country,
            "theme": theme,
            "event_id": str(row["event_id"]),
            "title_en": str(row["title_en"] or ""),
            "title_fa": str(row["title_fa"] or ""),
            "importance": imp,
            "event_epoch": ev_epoch,
            "event_time_utc": str(row["event_time_utc"] or ""),
            "hours_to_event": round(delta_sec / 3600.0, 1),
            "stage": stage,
            "relevance_boost": boost,
            "refresh_interval_sec": refresh_sec,
            "forecast": _num(row["forecast"]),
            "previous": _num(row["previous"]),
            "initial_actual": initial_actual,
            "query_en": query_en,
            "entity_keywords": _RADAR_ENTITY_KEYWORDS.get(country, ()),
            "topic_keywords": _RADAR_TOPIC_KEYWORDS.get(theme, _RADAR_TOPIC_KEYWORDS["MACRO"]),
        }

    ranked = sorted(by_pair.values(), key=lambda item: item["_sort_key"])
    for item in ranked:
        item.pop("_sort_key", None)
    return ranked[: max(0, int(max_items))]


def run_macro_calendar_cycle(
    *,
    db_path: Path | str = DEFAULT_MACRO_CALENDAR_DB,
    latest_json_path: Path | str = DEFAULT_MACRO_CALENDAR_LATEST_JSON,
    sidecar_path: Path | str = DEFAULT_MACRO_SIDECAR_PATH,
    custom_iran_events_path: Path | str | None = DEFAULT_CUSTOM_IRAN_EVENTS_PATH,
    now_epoch: int | None = None,
    force: bool = False,
    timeout: float = DEFAULT_FETCH_TIMEOUT_SEC,
    fetch_text: Callable[..., str] | None = None,
    post_json: Callable[..., str] | None = None,
) -> dict[str, Any]:
    """Smart-cadence cycle: 30m full refresh, 25s sniper, instant summary."""

    observed = int(now_epoch if now_epoch is not None else _epoch_now())
    errors: list[str] = []
    store = MacroCalendarStore(db_path)
    store.init_schema()
    try:
        raw_last = store.get_meta("last_full_refresh_epoch")
    except sqlite3.Error:
        raw_last = None
    last_full = int(raw_last) if str(raw_last or "").isdigit() else 0
    sniper_before = should_activate_sniper(db_path, now_epoch=observed)
    if bool(force) or last_full <= 0 or observed - last_full >= REGULAR_REFRESH_INTERVAL_SEC:
        mode = "FULL_REFRESH"
    elif bool(sniper_before.get("active")):
        mode = "SNIPER_POLL"
    else:
        mode = "CACHED"

    upsert_stats: dict[str, Any] = {
        "inserted": 0,
        "updated": 0,
        "newly_released": [],
        "total": 0,
    }
    fetch_ms = 0.0
    parse_store_ms = 0.0
    megacap_rows: list[dict[str, Any]] = []
    sniper_cycle: dict[str, Any] | None = None
    sidecar = load_sidecar_snapshot(sidecar_path)
    try:
        if mode == "FULL_REFRESH":
            tv_events, tv_ms = fetch_tradingview_35d_calendar(
                observed, timeout=timeout, fetch_text=fetch_text
            )
            fe_events, fe_ms = fetch_faireconomy_calendars(
                timeout=timeout, fetch_text=fetch_text, now_epoch=observed
            )
            megacap_rows, megacap_ms = fetch_us_megacap_watch(
                timeout=timeout, post_json=post_json
            )
            official = generate_official_recurring_events(
                observed, custom_iran_events_path=custom_iran_events_path
            )
            earnings = megacap_earnings_events(megacap_rows, now_epoch=observed)
            sidecar_iran: list[dict[str, Any]] = []
            for raw_ir in sidecar.get("iran_domestic_events") or ():
                norm_ir = _normalize_feed_row(
                    raw_ir, source="sidecar_iran_domestic", now_epoch=observed, default_country="IR"
                )
                if norm_ir is not None:
                    sidecar_iran.append(norm_ir)
            sidecar_fallback: list[dict[str, Any]] = []
            if not tv_events and not fe_events:
                for raw_ev in sidecar.get("calendar_events") or ():
                    norm_ev = _normalize_feed_row(
                        raw_ev, source="sidecar_calendar_fallback", now_epoch=observed
                    )
                    if norm_ev is not None:
                        sidecar_fallback.append(norm_ev)
            parse_started = time.monotonic()
            upsert_stats = store.upsert_events(
                _assign_canonical_ids(
                    list(tv_events)
                    + list(fe_events)
                    + list(sidecar_fallback)
                    + list(official)
                    + list(sidecar_iran)
                    + list(earnings)
                ),
                observed,
            )
            parse_store_ms = round((time.monotonic() - parse_started) * 1000.0, 2)
            fetch_ms = round(tv_ms + fe_ms + megacap_ms, 2)
            # In live runs, only advance the 30m cadence watermark when at least
            # one external calendar feed succeeded so transient outages retry.
            if tv_events or fe_events or fetch_text is not None:
                store.set_meta("last_full_refresh_epoch", observed)
            if megacap_rows:
                store.set_meta("last_megacap_rows_json", _json_dump(megacap_rows))
        elif mode == "SNIPER_POLL":
            store.close()
            sniper_cycle = run_event_clock_sniper_poll(
                db_path,
                now_epoch=observed,
                timeout=min(float(timeout), 6.0),
                fetch_text=fetch_text,
            )
            upsert_stats = dict(sniper_cycle.get("upsert") or upsert_stats)
            latency = sniper_cycle.get("latency") or {}
            fetch_ms = float(latency.get("fetch_ms") or 0.0)
            parse_store_ms = float(latency.get("parse_store_ms") or 0.0)
            if sniper_cycle.get("status") != "OK":
                errors.append(str(sniper_cycle.get("error") or "sniper poll failed"))
            megacap_rows, _ = fetch_us_megacap_watch(
                timeout=timeout, post_json=post_json
            )
            if megacap_rows:
                store.set_meta("last_megacap_rows_json", _json_dump(megacap_rows))
        else:
            # CACHED mode: zero external HTTP calls — reuse cached mega-cap snapshot.
            cached_mc_raw = store.get_meta("last_megacap_rows_json")
            if cached_mc_raw:
                parsed_mc = _load_json_text(cached_mc_raw)
                if isinstance(parsed_mc, list):
                    megacap_rows = [
                        dict(item) for item in parsed_mc if isinstance(item, Mapping)
                    ]
    except Exception as exc:  # noqa: BLE001 - a feed can never break the cycle
        errors.append(f"{type(exc).__name__}: {exc}")
        megacap_rows = []

    analysis_started = time.monotonic()
    headlines = list(sidecar.get("news_items") or [])
    try:
        equity_watch = evaluate_us_equity_watch(
            sidecar.get("global_markets"),
            megacap_rows,
            headlines,
            now_epoch=observed,
        )
        store.save_equity_watch(equity_watch)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"{type(exc).__name__}: {exc}")
        equity_watch = {
            "as_of_epoch": observed,
            "equity_regime_tag": "EQUITY_NORMAL",
            "experimental_prior": True,
            "indices": {},
            "megacaps": [],
            "big_movers": [],
            "tech_ipo_shock_headlines": [],
            "summary_fa": "",
        }

    try:
        events = store.get_events()
        horizon_shields = evaluate_horizon_event_shields(events, tick_epoch=observed)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"{type(exc).__name__}: {exc}")
        horizon_shields = {
            "tick_epoch": observed,
            "horizons": {},
            "any_active_abstain": False,
            "any_spanning_red": False,
            "active_event_cluster_key": None,
            "experimental_prior": True,
        }
    analysis_ms = round((time.monotonic() - analysis_started) * 1000.0, 2)
    if mode == "FULL_REFRESH":
        try:
            released_ids = list(upsert_stats.get("newly_released") or [])
            lat_rows: list[dict[str, Any]] = []
            for ev_id in released_ids:
                ev_obj = store.get_event(str(ev_id))
                ev_ep = _as_epoch((ev_obj or {}).get("event_epoch")) or observed
                lat_rows.append(
                    {
                        "event_id": str(ev_id),
                        "source_release_epoch": int(ev_ep),
                        "fetch_ms": fetch_ms,
                        "parse_store_ms": parse_store_ms,
                        "analysis_ms": analysis_ms,
                        "source_to_detect_sec": round(
                            max(0.0, float(observed - ev_ep)), 2
                        ),
                        "sources": [
                            "tradingview_calendar",
                            "faireconomy_calendar",
                            "tradingview_america_scanner",
                        ],
                    }
                )
            if not lat_rows:
                lat_rows.append(
                    {
                        "event_id": "",
                        "source_release_epoch": None,
                        "fetch_ms": fetch_ms,
                        "parse_store_ms": parse_store_ms,
                        "analysis_ms": analysis_ms,
                        "source_to_detect_sec": None,
                        "sources": [
                            "tradingview_calendar",
                            "faireconomy_calendar",
                            "tradingview_america_scanner",
                        ],
                    }
                )
            store.log_latency(lat_rows, run_epoch=observed, run_mode="REGULAR_REFRESH")
        except sqlite3.Error:
            pass
    sniper_after = should_activate_sniper(db_path, now_epoch=observed)
    last_cycle = {
        "status": "OK" if not errors else "DEGRADED",
        "mode": mode,
        "tick_epoch": observed,
        "force": bool(force),
        "fetched_events": int(upsert_stats.get("total") or 0),
        "inserted": int(upsert_stats.get("inserted") or 0),
        "updated": int(upsert_stats.get("updated") or 0),
        "newly_released": list(upsert_stats.get("newly_released") or []),
        "sniper_active": bool(sniper_after.get("active")),
        "next_poll_sec": sniper_after.get("recommended_poll_sec"),
        "sniper_cycle_status": (sniper_cycle or {}).get("status"),
        "fetch_ms": round(fetch_ms, 2),
        "parse_store_ms": round(parse_store_ms, 2),
        "errors": errors,
        "non_binding": True,
    }
    summary = build_macro_calendar_summary(
        db_path, as_of_epoch=observed, last_cycle=last_cycle
    )
    summary["sniper"] = sniper_after
    summary["horizon_shields"] = horizon_shields
    summary["equity_watch"] = equity_watch
    summary["sidecar"] = {
        "available": bool(sidecar.get("available")),
        "path": str(sidecar_path),
    }
    summary["last_cycle"] = last_cycle
    try:
        _write_json_atomic(latest_json_path, summary)
    except OSError as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
        summary["last_cycle"]["status"] = "DEGRADED"
    store.close()
    return summary
