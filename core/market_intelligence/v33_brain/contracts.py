"""Shared V3.3 Master Brain contracts, paths, constants, and time helpers.

Zero dependencies on legacy ``pod_orchestrator``, ``pod_v32``, ``bubble_lab``,
``ta_lab``, or ``private_gold_factor_*`` modules.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "v33_brain_v1"

V33_DATA_DIR = Path("/srv/trading-bot/market-data/v33-brain")
DEFAULT_POD_OUTPUT_DIR = V33_DATA_DIR
DEFAULT_OHLCV_DB = Path(
    "/srv/trading-bot/production-data/market-pipeline/snapshots/herat-abshodeh-ohlcv.sqlite3"
)
DEFAULT_NEWS_DB = V33_DATA_DIR / "news_intel.sqlite3"
DEFAULT_NEWS_LATEST_JSON = V33_DATA_DIR / "news_intel_latest.json"
DEFAULT_NEWS_ENV_PATH = V33_DATA_DIR / ".news_ai.env"
DEFAULT_REGIME_OVERRIDES_PATH = V33_DATA_DIR / "news_regime_overrides.json"
DEFAULT_MACRO_CALENDAR_DB = V33_DATA_DIR / "macro_calendar.sqlite3"
DEFAULT_MACRO_CALENDAR_LATEST_JSON = V33_DATA_DIR / "macro_calendar_latest.json"
DEFAULT_VIP_TELEGRAM_LATEST_JSON = V33_DATA_DIR / "vip_telegram_latest.json"

BLIND_CUTOFF_EPOCH = 1796947200  # 2026-12-11 00:00:00 UTC
PURGE_SEC = 14400

MESGHAL_705_FINE_GRAMS = 4.6083 * 0.705
TROY_OUNCE_GRAMS = 31.1034768
PARITY_FACTOR = MESGHAL_705_FINE_GRAMS / TROY_OUNCE_GRAMS

HORIZONS_MINUTES = (30, 60, 120, 240)
POD_HORIZONS: tuple[str, ...] = ("30m", "60m", "120m", "240m")
HORIZON_MINUTES: dict[str, int] = {
    "30m": 30,
    "60m": 60,
    "120m": 120,
    "240m": 240,
}
HORIZON_SECONDS: dict[str, int] = {
    "30m": 1_800,
    "60m": 3_600,
    "120m": 7_200,
    "240m": 14_400,
}
DEADBANDS_BPS: dict[int, float] = {
    30: 10.0,
    60: 15.0,
    120: 20.0,
    240: 25.0,
}

# Fixed +03:30 Tehran offset (Iran stopped DST transitions in 2022).
TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))


def utc_now_iso() -> str:
    """UTC timestamp in the project's ISO-8601 style."""

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def epoch_to_utc_iso(epoch: int | float | None) -> str:
    """Convert a unix epoch to ISO-8601 UTC (empty string when invalid)."""

    try:
        value = float(epoch)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(value) or value <= 0:
        return ""
    return datetime.fromtimestamp(value, tz=timezone.utc).replace(
        microsecond=0
    ).isoformat()


def _json_default(value: Any) -> Any:
    if isinstance(value, (frozenset, set)):
        return sorted(value)
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, tuple):
        return list(value)
    raise TypeError(f"value of type {type(value).__name__} is not JSON serializable")


def canonical_json(payload: Any) -> str:
    """Canonical JSON used for stable SHA-256 identity and parity fixtures."""

    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
        default=_json_default,
    )
