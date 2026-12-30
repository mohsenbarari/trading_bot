"""Shared constants, data contracts, sanity guards, and benchmark slices for V4.0."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
import fcntl
import math
import numbers
from pathlib import Path
import threading
from typing import Final, Iterator

ENGINE_VERSION: Final[str] = "4.1.0"
SCHEMA_VERSION: Final[str] = "v4_brain_1"

# Isolated V4 data root — never writes to /srv/trading-bot/market-data/v33-brain/
V4_DATA_DIR: Final[Path] = Path("/srv/trading-bot/market-data/v4-brain")
V4_ARCHIVE_CACHE_DIR: Final[Path] = V4_DATA_DIR / "archive_cache"
V4_OHLCV_DB: Final[Path] = V4_DATA_DIR / "v4_ohlcv_1m.sqlite3"
V4_XAU_INSTITUTIONAL_DB: Final[Path] = V4_DATA_DIR / "xau_institutional_ohlcv.sqlite3"
V4_INTERMARKET_DB: Final[Path] = V4_DATA_DIR / "intermarket_v4_1h.sqlite3"
V4_MASTER_DB: Final[Path] = V4_DATA_DIR / "master_v4_brain.sqlite3"
V4_ESTIMATOR_CONTEXT_JSON: Final[Path] = V4_DATA_DIR / "estimator_context_snapshot.json"
V4_ENV_PATH: Final[Path] = V4_DATA_DIR / ".v4_env"

# Upstream read-only sources (never modified by V4)
DEFAULT_SOURCE_OHLCV_DB: Final[Path] = Path(
    "/srv/trading-bot/production-data/market-pipeline/snapshots/herat-abshodeh-ohlcv.sqlite3"
)
DEFAULT_MARKET_STORE_DB: Final[Path] = Path(
    "/srv/trading-bot/market-data/market-store/market-store.sqlite"
)
DEFAULT_NEWS_V33_DB: Final[Path] = Path(
    "/srv/trading-bot/market-data/v33-brain/news_intel.sqlite3"
)
DEFAULT_MACRO_V33_DB: Final[Path] = Path(
    "/srv/trading-bot/market-data/v33-brain/macro_calendar.sqlite3"
)
DEFAULT_NEWS_ENV_PATH: Final[Path] = Path(
    "/srv/trading-bot/market-data/v33-brain/.news_ai.env"
)

HORIZONS_MINUTES: Final[tuple[int, ...]] = (30, 60, 120, 240)
HORIZONS_SECONDS: Final[tuple[int, ...]] = tuple(h * 60 for h in HORIZONS_MINUTES)
# Horizon-scaled neutral deadzone (volatility scales ~ sqrt(h))
HORIZON_FLAT_BPS: Final[dict[int, float]] = {30: 1.0, 60: 1.5, 120: 2.0, 240: 3.0}

DESK_KEYS: Final[tuple[str, ...]] = (
    "HERAT",
    "XAU",
    "ABSHODEH",
    "ABSHODEH_PRICE",
    "NEWS_EVENTS",
)

DESK_DB_FILENAMES: Final[dict[str, str]] = {
    "HERAT": "herat_v4_desk.sqlite3",
    "XAU": "xau_v4_desk.sqlite3",
    "ABSHODEH": "abshodeh_v4_desk.sqlite3",
    "ABSHODEH_PRICE": "abshodeh_price_v4_desk.sqlite3",
    "NEWS_EVENTS": "news_v4_desk.sqlite3",
}

# Standard mesghal gold parity: (18/24) * (4.6083 / 31.1034768) * (705/750)
# Locked to exact V3.3/V3.5 empirical conversion factor used by Iranian gold desk.
PARITY_FACTOR: Final[float] = 0.10445300121560687

# Known sentinel values to reject globally. Empty in V4.0.1 because 100,000,000 Toman
# is a real, heavily traded Abshodeh level (576+ 1m bars); PRICE_BOUNDS protects other assets.
SENTINEL_BAD_SPOTS: Final[frozenset[int]] = frozenset()

# Strict sanity bounds per asset (in native units)
PRICE_BOUNDS: Final[dict[str, tuple[float, float]]] = {
    "HERAT": (10_000.0, 500_000.0),          # toman per USD
    "USDT_IRT": (10_000.0, 500_000.0),       # toman per USDT
    "XAU": (500.0, 15_000.0),                # USD per troy ounce
    "XAUUSD": (500.0, 15_000.0),
    "PAXG": (500.0, 15_000.0),
    "ABSHODEH": (5_000_000.0, 300_000_000.0),        # toman per mesghal
    "ABSHODEH_PRICE": (5_000_000.0, 300_000_000.0),
}

# Bubble in bps relative to theoretical parity (allow wide extreme shocks, reject garbage)
BUBBLE_BPS_MIN: Final[float] = -2_500.0
BUBBLE_BPS_MAX: Final[float] = 2_500.0
RETURN_BPS_ABS_MAX: Final[float] = 2_000.0
AUDIT_LOG_RETENTION_DAYS: Final[int] = 30

# Canonical Herat rolling-median typo bounds (shared across sync, offer engine, and real-data gate)
HERAT_TYPO_LO: Final[float] = 0.65
HERAT_TYPO_HI: Final[float] = 1.35

_LOCK_TLS = threading.local()


@contextmanager
def v4_brain_lock(
    data_dir: Path | str = V4_DATA_DIR,
    *,
    blocking: bool = False,
) -> Iterator[bool]:
    """Re-entrant thread-local + cross-process ``flock`` guarding ``data_dir``.

    Yields ``True`` when the lock is acquired, ``False`` if ``blocking=False`` and
    another process already holds ``.v4_brain.lock``.
    """
    root = Path(data_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock_key = str(root / ".v4_brain.lock")
    held: dict[str, int] = getattr(_LOCK_TLS, "held", None)
    if held is None:
        held = {}
        _LOCK_TLS.held = held
    if held.get(lock_key, 0) > 0:
        held[lock_key] += 1
        try:
            yield True
        finally:
            held[lock_key] -= 1
            if held[lock_key] <= 0:
                held.pop(lock_key, None)
        return

    fh = open(lock_key, "a+", encoding="utf-8")
    acquired = False
    try:
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(fh.fileno(), flags)
            acquired = True
        except BlockingIOError:
            acquired = False
        if acquired:
            held[lock_key] = 1
        yield acquired
    finally:
        if acquired:
            held.pop(lock_key, None)
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()

# Canonical 1m OHLCV series codes in v4_ohlcv_1m.sqlite3
SERIES_ABSHODEH_REVERSE_TOMORROW: Final[str] = "ABSHODEH_REVERSE_TOMORROW"
SERIES_ABSHODEH_PHYSICAL_DAT: Final[str] = "ABSHODEH_PHYSICAL_DAY_AFTER_TOMORROW"

# 8 Yahoo Finance intermarket companion symbols
INTERMARKET_SYMBOLS: Final[dict[str, str]] = {
    "DXY": "DX-Y.NYB",
    "US10Y": "^TNX",
    "USDJPY": "JPY=X",
    "SILVER": "SI=F",
    "OIL_WTI": "CL=F",
    "SPX": "^GSPC",
    "VIX": "^VIX",
    "COMEX_GC": "GC=F",
}


@dataclass(frozen=True)
class HistoricalSlice:
    """Named UTC time slice for multi-regime benchmarking."""

    slice_id: str
    label: str
    start_iso: str
    end_iso: str


# 6 historical slices covering Aug 2026 -> Dec 2026 across distinct market regimes
BENCHMARK_SLICES_6: Final[tuple[HistoricalSlice, ...]] = (
    HistoricalSlice("S1_AUG_LATE", "Late Aug 2026 baseline", "2026-08-20T00:00:00Z", "2026-09-10T00:00:00Z"),
    HistoricalSlice("S2_SEP_MID", "Sep 2026 macro & FX shift", "2026-09-10T00:00:00Z", "2026-10-05T00:00:00Z"),
    HistoricalSlice("S3_OCT_VOL", "Oct 2026 mid-autumn regime", "2026-10-05T00:00:00Z", "2026-11-01T00:00:00Z"),
    HistoricalSlice("S4_NOV_EAR", "Nov 2026 pre-holiday", "2026-11-01T00:00:00Z", "2026-11-25T00:00:00Z"),
    HistoricalSlice("S5_DEC_EAR", "Early-mid Dec 2026", "2026-11-25T00:00:00Z", "2026-12-16T00:00:00Z"),
    HistoricalSlice("S6_DEC_LAT", "Late Dec 2026 keshik & live", "2026-12-16T00:00:00Z", "2026-12-29T00:00:00Z"),
)


def desk_db_path(desk_key: str, *, base_dir: Path | None = None) -> Path:
    """Return the SQLite path for a given desk key."""
    key = str(desk_key).strip().upper()
    if key not in DESK_DB_FILENAMES:
        raise ValueError(f"Unknown desk key: {desk_key!r}")
    root = Path(base_dir) if base_dir is not None else V4_DATA_DIR
    return root / DESK_DB_FILENAMES[key]


def is_finite_number(value: object) -> bool:
    """Return True if value is a finite real number (including NumPy scalars & Decimal, excluding bool/np.bool_)."""
    if isinstance(value, bool) or type(value).__name__ in ("bool", "bool_"):
        return False
    try:
        if isinstance(value, Decimal):
            return value.is_finite() and math.isfinite(float(value))
        if not isinstance(value, numbers.Real):
            return False
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def is_valid_price(asset: str, value: object) -> bool:
    """Validate price against finiteness, positivity, sentinel values, and strict asset bounds."""
    if not is_finite_number(value):
        return False
    num = float(value)  # type: ignore[arg-type]
    if num <= 0.0:
        return False
    if SENTINEL_BAD_SPOTS and int(round(num)) in SENTINEL_BAD_SPOTS and abs(num - round(num)) < 1e-6:
        return False
    bounds = PRICE_BOUNDS.get(str(asset).strip().upper())
    if bounds is None:
        return False
    lo, hi = bounds
    return lo <= num <= hi


def is_valid_bubble_bps(value: object) -> bool:
    """Validate bubble in bps."""
    if not is_finite_number(value):
        return False
    num = float(value)  # type: ignore[arg-type]
    return BUBBLE_BPS_MIN <= num <= BUBBLE_BPS_MAX


def is_valid_return_bps(value: object) -> bool:
    """Validate log/simple return in bps."""
    if not is_finite_number(value):
        return False
    num = float(value)  # type: ignore[arg-type]
    return -RETURN_BPS_ABS_MAX <= num <= RETURN_BPS_ABS_MAX


def is_valid_horizon(horizon_min: object) -> bool:
    """Validate prediction horizon in minutes (including NumPy integers, excluding bool/np.bool_)."""
    if isinstance(horizon_min, bool) or type(horizon_min).__name__ in ("bool", "bool_") or not isinstance(horizon_min, numbers.Integral):
        return False
    return int(horizon_min) in HORIZONS_MINUTES
