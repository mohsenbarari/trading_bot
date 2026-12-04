"""Causal Herat dollar & melted-gold OHLCV candlestick engine (stdlib only).

This module powers the Stage 5A/5B chart studio.  It is imported by the
estimator dashboard, so it must run on a bare Python install: every import here
is part of the standard library and ``EstimatorSnapshotV2`` is never touched.

Two storage layers are merged into one causal series:

* ``herat-abshodeh-ohlcv.sqlite3`` — a compact canonical one-minute OHLCV store
  that :mod:`scripts.refresh_herat_abshodeh_charts` backfills from the Postgres
  ``market_archive`` (106 days of melted-gold and Herat dollar history).
* ``market-store.sqlite`` — the hot observation store written by the market
  pipeline.  Its eligible ticks are re-read on every query so a chart is never
  more than one minute behind, even before the SQLite backfill has ever run.

A causal rolling-median despiker guards both paths: historical ``USD_HERAT``
carries rare unrejected typos (e.g. ``62,900`` while the market trades above
``190,000``) and a chart must never draw those as real candles.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import deque
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import sqlite3
import statistics
from typing import Any, Mapping, Sequence

from core.market_intelligence.macro_event_intelligence import tehran_datetime_fields


try:  # The factor module is stdlib-only; the fallback keeps this module standalone.
    from core.market_intelligence.private_gold_factor_features import (
        MESGHAL_705_FINE_GRAMS as _MESGHAL_FINE_GRAMS,
        TROY_OUNCE_GRAMS as _TROY_OUNCE_GRAMS,
    )
except ImportError:  # pragma: no cover - defensive, the import above always works
    _TROY_OUNCE_GRAMS = 31.1034768
    _MESGHAL_FINE_GRAMS = 4.6083 * 0.705


CHART_ENGINE_VERSION = "herat-gold-chart-engine/v1"

# ``gold-parity-v1``: one 17-carat Mesghal holds ``4.6083 * 0.705`` fine grams,
# one troy ounce ``31.1034768`` grams.  The quotient is the Toman-per-Mesghal-750
# factor used by the Nowcast parity, so a charted parity matches it to the Toman.
MESGHAL_750_TROY_OUNCE_FACTOR = _MESGHAL_FINE_GRAMS / _TROY_OUNCE_GRAMS

CHART_DB_ENV = "HERAT_GOLD_CHART_DB"
DEFAULT_CHART_DB_PATH = Path(
    "/srv/trading-bot/production-data/market-pipeline/snapshots/"
    "herat-abshodeh-ohlcv.sqlite3"
)
CHART_DB_FILE_MODE = 0o644
MARKET_STORE_ENV = "MARKET_PIPELINE_MARKET_STORE_PATH"
DEFAULT_MARKET_STORE_PATH = Path(
    "/srv/trading-bot/market-data/market-store/market-store.sqlite"
)

BAR_SECONDS = 60
TEHRAN_OFFSET_SECONDS = 12_600
TEHRAN_DAY_SECONDS = 86_400
MAX_BARS_DEFAULT = 750

TIMEFRAME_SECONDS: dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "1h": 3_600,
    "4h": 14_400,
    "1d": 86_400,
}
TIMEFRAME_ORDER: tuple[str, ...] = ("1m", "5m", "15m", "1h", "4h", "1d")

RANGE_SECONDS: dict[str, int] = {
    "1d": 86_400,
    "3d": 3 * 86_400,
    "7d": 7 * 86_400,
    "30d": 30 * 86_400,
    "all": 120 * 86_400,
}

OVERLAY_NONE = "NONE"
OVERLAY_CARRY_FORWARD_SECONDS = 14_400
XAU_GAP_FILL_SECONDS = 3_600

DESPIKE_WINDOW_MAXLEN = 25
DESPIKE_WINDOW_SECONDS = 14_400
DESPIKE_MIN_WINDOW = 5

# Million-offset tick normalization.  The private melted-gold channel publishes
# whole-Toman typos that are ~1M away from a live book which itself moves in
# 100k steps, so a relative tolerance alone can never separate them.
ABSHODEH_SERIES_PREFIX = "ABSHODEH_"
MILLION_OFFSET_TOMAN = 1_000_000.0
MILLION_OFFSET_SPIKE_TOMAN = 620_000
MILLION_OFFSET_TOLERANCE_TOMAN = 260_000
MILLION_OFFSET_STEPS: tuple[int, ...] = (-2, -1, 1, 2)
# Only an active intraday tape (<= 1h since the newest accepted tick) may be
# repaired; a longer gap is an overnight open and keeps the old behaviour.
MILLION_OFFSET_ACTIVE_GAP_SECONDS = 3_600
MILLION_OFFSET_REJECT_GAP_SECONDS = 1_800
# Inside an active `ABSHODEH_*` tape a 1.4% move is already far beyond intraday
# noise, so an unrepairable spike is rejected instead of drawn.
ABSHODEH_MILLION_REJECT_REL_TOL = 0.014
PHYSICAL_SIBLING_JUMP_TOMAN = 550_000


# Canonical Melted Gold (Abshodeh) series codes.
ABSHODEH_PAPER_TOMORROW = "ABSHODEH_PAPER_TOMORROW"
ABSHODEH_PHYSICAL_TOMORROW = "ABSHODEH_PHYSICAL_TOMORROW"
ABSHODEH_PHYSICAL_TODAY = "ABSHODEH_PHYSICAL_TODAY"
ABSHODEH_PAPER_TODAY = "ABSHODEH_PAPER_TODAY"
ABSHODEH_SWIM_TOMORROW = "ABSHODEH_SWIM_TOMORROW"
# Canonical Herat dollar series codes.
HERAT_PAPER_TOMORROW = "HERAT_PAPER_TOMORROW"
HERAT_PAPER_TODAY = "HERAT_PAPER_TODAY"
HERAT_CASH = "HERAT_CASH"
HERAT_TRADES = "HERAT_TRADES"
# Companion / cross-market overlays.
USDT_IRT = "USDT_IRT"
XAUUSD = "XAUUSD"
PARITY_ABSHODEH = "PARITY_ABSHODEH"

_ABSHODEH_UNIT = {
    "family": "ABSHODEH",
    "unit": "TOMAN_PER_MESGHAL_750",
    "unit_label_fa": "تومان (مثقال ۷۵۰)",
    "min_valid_price": 60_000_000.0,
    "max_valid_price": 250_000_000.0,
    "despike_rel_tol": 0.045,
}

_HERAT_UNIT = {
    "family": "HERAT",
    "unit": "TOMAN_PER_USD",
    "unit_label_fa": "تومان (دلار)",
    "min_valid_price": 150_000.0,
    "max_valid_price": 600_000.0,
    "despike_rel_tol": 0.055,
}

_COMPANION_TETHER_UNIT = {
    "family": "COMPANION",
    "unit": "TOMAN_PER_USDT",
    "unit_label_fa": "تومان",
    "min_valid_price": 150_000.0,
    "max_valid_price": 600_000.0,
    "despike_rel_tol": 0.055,
}

_COMPANION_OUNCE_UNIT = {
    "family": "COMPANION",
    "unit": "USD_PER_TROY_OUNCE",
    "unit_label_fa": "دلار",
    "min_valid_price": 1_800.0,
    "max_valid_price": 8_000.0,
    "despike_rel_tol": 0.04,
}


def _series(
    label_fa: str,
    short_fa: str,
    unit_block: Mapping[str, Any],
    *,
    synthetic: bool = False,
) -> dict[str, Any]:
    spec = dict(unit_block)
    spec["label_fa"] = label_fa
    spec["short_fa"] = short_fa
    spec["synthetic"] = synthetic
    return spec


CHART_SERIES_SPECS: dict[str, dict[str, Any]] = {
    ABSHODEH_PAPER_TOMORROW: _series(
        "آبشده کاغذی فردایی (مرجع)", "آبشده کاغذ فردا", _ABSHODEH_UNIT
    ),
    ABSHODEH_PHYSICAL_TOMORROW: _series(
        "آبشده فیزیکی فردا", "فیزیکی فردا", _ABSHODEH_UNIT
    ),
    ABSHODEH_PHYSICAL_TODAY: _series("آبشده نقد حاضر", "نقد حاضر", _ABSHODEH_UNIT),
    ABSHODEH_PAPER_TODAY: _series("آبشده کاغذ روز", "کاغذ روز", _ABSHODEH_UNIT),
    ABSHODEH_SWIM_TOMORROW: _series(
        "آبشده کاغذ شنا فردا", "شنا فردا", _ABSHODEH_UNIT
    ),
    HERAT_PAPER_TOMORROW: _series(
        "دلار هرات فردایی (کاغذی)", "هرات فردایی", _HERAT_UNIT
    ),
    HERAT_PAPER_TODAY: _series("دلار هرات امروز (کاغذی)", "هرات امروز", _HERAT_UNIT),
    HERAT_CASH: _series("دلار هرات نقدی", "هرات نقدی", _HERAT_UNIT),
    HERAT_TRADES: _series("معاملات قطعی دلار هرات", "معاملات هرات", _HERAT_UNIT),
    USDT_IRT: _series("تتر والکس (USDT/IRT)", "تتر والکس", _COMPANION_TETHER_UNIT),
    XAUUSD: _series("اونس جهانی طلا (XAU/USD)", "اونس جهانی", _COMPANION_OUNCE_UNIT),
    PARITY_ABSHODEH: _series(
        "نرخ برابری جهانی (اونس × هرات)", "برابری جهانی", _ABSHODEH_UNIT, synthetic=True
    ),
}

STORED_SERIES_CODES: tuple[str, ...] = tuple(
    code for code, spec in CHART_SERIES_SPECS.items() if not spec["synthetic"]
)

OVERLAY_CODES: tuple[str, ...] = (
    OVERLAY_NONE,
    USDT_IRT,
    XAUUSD,
    PARITY_ABSHODEH,
    HERAT_PAPER_TOMORROW,
    ABSHODEH_PAPER_TOMORROW,
)

# Instruments read from ``market-store.sqlite`` for the live tail.  The public
# aggregate melted-gold quote is deliberately excluded: it is a different
# (public) market and must never be blended into the private channel series.
LIVE_TAIL_INSTRUMENTS: tuple[str, ...] = (
    "MELTED_GOLD_PRIVATE",
    "USD_HERAT",
    "USDT_IRT",
    "XAUUSD",
    "PAXG_USD_PROXY",
)

FORECAST_HORIZONS: tuple[tuple[str, int, str], ...] = (
    ("nowcast", 0, "نرخ منصفانه مدل"),
    ("15m", 900, "پیش‌بینی ۱۵دقیقه"),
    ("2h", 7_200, "پیش‌بینی ۲ساعت"),
    ("1d", 86_400, "پیش‌بینی ۱روز"),
)



# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------


def _code(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip().upper()


def _number(value: Any, default: float | None = None) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return number


def utc_datetime(moment: datetime) -> datetime:
    """Return one aware UTC datetime (a naive input is treated as UTC)."""

    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def iso_utc(moment: datetime) -> str:
    return utc_datetime(moment).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch_seconds(value: Any) -> float | None:
    """Coerce a datetime / ISO string / epoch number into UTC epoch seconds."""

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return utc_datetime(value).timestamp()
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if "T" not in text and " " not in text:
        return _number(text)
    try:
        return utc_datetime(datetime.fromisoformat(text)).timestamp()
    except (TypeError, ValueError):
        return None


def bucket_epoch(epoch: float, timeframe: str) -> int:
    """Left edge of the bucket that contains ``epoch`` for one timeframe."""

    step = TIMEFRAME_SECONDS[timeframe]
    moment = int(float(epoch))
    if timeframe == "1d":
        return (
            (moment + TEHRAN_OFFSET_SECONDS) // TEHRAN_DAY_SECONDS
        ) * TEHRAN_DAY_SECONDS - TEHRAN_OFFSET_SECONDS
    return (moment // step) * step


def minute_epoch(epoch: float) -> int:
    return (int(float(epoch)) // BAR_SECONDS) * BAR_SECONDS


def resolve_chart_db_path(path: Path | str | None = None) -> Path:
    if path is not None:
        return Path(path)
    env_value = os.environ.get(CHART_DB_ENV) or os.environ.get(
        "HERAT_GOLD_CHART_DB_PATH"
    )
    if env_value:
        return Path(env_value)
    return DEFAULT_CHART_DB_PATH


def resolve_market_store_path(path: Path | str | None = None) -> Path:
    if path is not None:
        return Path(path)
    env_value = os.environ.get(MARKET_STORE_ENV) or os.environ.get(
        "MARKET_PIPELINE_PRIVATE_MARKET_STORE_PATH"
    )
    if env_value:
        return Path(env_value)
    return DEFAULT_MARKET_STORE_PATH


def chart_series_catalog() -> list[dict[str, Any]]:
    """Ordered catalog for the Chart Studio selector (Persian labels first)."""

    catalog: list[dict[str, Any]] = []
    for code in STORED_SERIES_CODES:
        spec = CHART_SERIES_SPECS[code]
        catalog.append(
            {
                "code": code,
                "label_fa": spec["label_fa"],
                "short_fa": spec["short_fa"],
                "family": spec["family"],
                "unit": spec["unit"],
                "unit_label_fa": spec["unit_label_fa"],
            }
        )
    return catalog


# ---------------------------------------------------------------------------
# Series mapping helpers (pure functions: one observation -> zero..two codes)
# ---------------------------------------------------------------------------


def map_melted_gold_series(settlement: Any, trade_form: Any) -> tuple[str, ...]:
    """Map one melted-gold observation to its canonical submarket series."""

    term = _code(settlement)
    form = _code(trade_form)
    if form == "PAPER_NORMAL" and term == "TOMORROW":
        return (ABSHODEH_PAPER_TOMORROW,)
    if form == "PHYSICAL" and term == "TOMORROW":
        return (ABSHODEH_PHYSICAL_TOMORROW,)
    if form == "PHYSICAL" and term in {"TODAY", "CASH"}:
        return (ABSHODEH_PHYSICAL_TODAY,)
    if form == "PAPER_NORMAL" and term in {"TODAY", "CASH"}:
        return (ABSHODEH_PAPER_TODAY,)
    if form == "PAPER_SWIM" and term == "TOMORROW":
        return (ABSHODEH_SWIM_TOMORROW,)
    return ()


def map_herat_series(
    settlement: Any, trade_form: Any, event_type: Any = None
) -> tuple[str, ...]:
    """Map one ``USD_HERAT`` observation to its canonical dollar series.

    Early archive rows have ``settlement`` NULL/``UNKNOWN`` while being plain
    paper quotes; those fold into ``HERAT_PAPER_TOMORROW`` so the paper tomorrow
    line stays continuous across the whole 106-day archive.
    """

    term = _code(settlement)
    form = _code(trade_form)
    kind = _code(event_type)
    codes: list[str] = []
    if form == "PHYSICAL" or term == "CASH":
        codes.append(HERAT_CASH)
    elif term == "TODAY":
        codes.append(HERAT_PAPER_TODAY)
    else:
        codes.append(HERAT_PAPER_TOMORROW)
    if kind == "TRADE":
        codes.append(HERAT_TRADES)
    return tuple(codes)


def map_companion_series(
    instrument: Any, *, xau_silent_seconds: float | None = None
) -> tuple[str, ...]:
    """Map one companion quote to its canonical overlay series.

    ``PAXG_USD_PROXY`` only feeds the ounce line while ``XAUUSD`` itself has been
    silent for more than an hour, which keeps weekend charts continuous without
    ever mixing the token proxy into the live ``XAUUSD`` tape.
    """

    code = _code(instrument)
    if code == USDT_IRT:
        return (USDT_IRT,)
    if code == XAUUSD:
        return (XAUUSD,)
    if code == "PAXG_USD_PROXY":
        if xau_silent_seconds is not None and xau_silent_seconds > XAU_GAP_FILL_SECONDS:
            return (XAUUSD,)
        return ()
    return ()


def map_observation_series(
    instrument: Any,
    settlement: Any = None,
    trade_form: Any = None,
    event_type: Any = None,
    *,
    xau_silent_seconds: float | None = None,
) -> tuple[str, ...]:
    """Map one market observation to zero, one or two chart series codes."""

    code = _code(instrument)
    if code == "USD_HERAT":
        return map_herat_series(settlement, trade_form, event_type)
    if code == "MELTED_GOLD_PRIVATE":
        return map_melted_gold_series(settlement, trade_form)
    return map_companion_series(code, xau_silent_seconds=xau_silent_seconds)


# ---------------------------------------------------------------------------
# Causal rolling-median tick despiker
# ---------------------------------------------------------------------------


def _million_offset_candidate(value: float, median_price: float) -> float | None:
    """The unique whole-Toman ``+-1M`` repair of ``value`` nearest ``median``."""

    candidates: list[float] = []
    for step in MILLION_OFFSET_STEPS:
        candidate = float(value) - step * MILLION_OFFSET_TOMAN
        if abs(candidate - median_price) <= MILLION_OFFSET_TOLERANCE_TOMAN:
            candidates.append(candidate)
    return candidates[0] if len(candidates) == 1 else None


class CausalTickDespiker:
    """Reject implausible ticks using only strictly prior accepted prices.

    The window is size- *and* age-bounded: a tick is compared against accepted
    prices from the previous four hours only, so an overnight gap and the
    legitimate morning gap-open can never be mistaken for a typo.
    """

    def __init__(
        self,
        specs: Mapping[str, Mapping[str, Any]] | None = None,
        *,
        window_maxlen: int = DESPIKE_WINDOW_MAXLEN,
        window_seconds: float = DESPIKE_WINDOW_SECONDS,
        min_window: int = DESPIKE_MIN_WINDOW,
    ) -> None:
        self._specs = dict(specs if specs is not None else CHART_SERIES_SPECS)
        self.window_maxlen = int(window_maxlen)
        self.window_seconds = float(window_seconds)
        self.min_window = int(min_window)
        self._windows: dict[str, deque[tuple[float, float]]] = {}

    def window(self, series_code: str) -> tuple[tuple[float, float], ...]:
        return tuple(self._windows.get(_code(series_code), ()))

    def window_size(self, series_code: str) -> int:
        return len(self._windows.get(_code(series_code), ()))

    def last_accepted(self, series_code: str) -> tuple[float, float] | None:
        window = self._windows.get(_code(series_code))
        return window[-1] if window else None

    def seed(self, series_code: str, epoch: Any, price: Any) -> bool:
        """Prime the window with an already accepted historical price."""

        code = _code(series_code)
        if code not in self._specs:
            return False
        moment = epoch_seconds(epoch)
        value = _number(price)
        if moment is None or value is None:
            return False
        window = self._windows.setdefault(code, deque(maxlen=self.window_maxlen))
        window.append((moment, float(value)))
        return True

    def _macro_parity_status(self, offset: float) -> bool | None:
        """Return ``True`` if macro parity jumped >=500k, ``False`` if flat, ``None`` if unavailable."""

        xau_win = self._windows.get(XAUUSD)
        fx_win = self._windows.get(HERAT_PAPER_TOMORROW) or self._windows.get(USDT_IRT)
        if not xau_win or not fx_win or len(xau_win) < 4 or len(fx_win) < 4:
            return None
        xau_prices = [price for _, price in xau_win]
        fx_prices = [price for _, price in fx_win]
        recent_parity = (
            statistics.median(xau_prices[-2:])
            * statistics.median(fx_prices[-2:])
            * MESGHAL_750_TROY_OUNCE_FACTOR
        )
        older_parity = (
            statistics.median(xau_prices[:-2])
            * statistics.median(fx_prices[:-2])
            * MESGHAL_750_TROY_OUNCE_FACTOR
        )
        jump = recent_parity - older_parity
        if offset > 0.0 and jump >= 500_000.0:
            return True
        if offset < 0.0 and jump <= -500_000.0:
            return True
        return False

    def _sibling_or_macro_jumped(self, code: str, offset: float) -> bool:
        """True only when an unpoisoned companion market confirms the jump."""

        parity_moved = self._macro_parity_status(offset)
        if parity_moved is not None:
            return parity_moved
        return self._physical_sibling_jumped(code, offset)

    def _physical_sibling_jumped(self, code: str, offset: float) -> bool:
        """True when ``ABSHODEH_PHYSICAL_TOMORROW`` moved the same way recently."""

        if code == ABSHODEH_PHYSICAL_TOMORROW:
            return False
        sibling = self._windows.get(ABSHODEH_PHYSICAL_TOMORROW)
        if not sibling or len(sibling) < 2:
            return False
        prices = [price for _, price in sibling]
        if len(prices) >= 6:
            recent_level = statistics.median(prices[-3:])
            reference = statistics.median(prices[:-3])
        else:
            recent_level = prices[-1]
            reference = statistics.median(prices[:-1])
        jump = recent_level - reference
        if offset > 0.0 and jump >= PHYSICAL_SIBLING_JUMP_TOMAN:
            return True
        if offset < 0.0 and jump <= -PHYSICAL_SIBLING_JUMP_TOMAN:
            return True
        return False

    def normalize(self, series_code: str, epoch: Any, price: Any) -> float | None:
        """Return the accepted price, a repaired one, or ``None`` if rejected.

        Behaviour is unchanged for every non-``ABSHODEH_*`` series, for a young
        window, and across a gap longer than the rolling horizon, so an
        overnight open is never mistaken for a typo.  Inside an active
        ``ABSHODEH_*`` tape a whole-Toman ``+-1M`` offset is repaired onto the
        rolling median (and recorded), because the relative tolerance alone is
        blind to it.
        """

        code = _code(series_code)
        spec = self._specs.get(code)
        if spec is None:
            return None
        moment = epoch_seconds(epoch)
        value = _number(price)
        if moment is None or value is None:
            return None
        if value < float(spec["min_valid_price"]) or value > float(
            spec["max_valid_price"]
        ):
            return None
        window = self._windows.setdefault(code, deque(maxlen=self.window_maxlen))
        horizon = moment - self.window_seconds
        while window and window[0][0] < horizon:
            window.popleft()
        if len(window) >= self.min_window:
            median_price = statistics.median(entry[1] for entry in window)
            if median_price > 0.0:
                newest_epoch = window[-1][0]
                active_gap = int(moment) - int(newest_epoch)
                offset = value - median_price
                if (
                    code.startswith(ABSHODEH_SERIES_PREFIX)
                    and active_gap <= MILLION_OFFSET_ACTIVE_GAP_SECONDS
                    and abs(offset) >= MILLION_OFFSET_SPIKE_TOMAN
                    and not self._sibling_or_macro_jumped(code, offset)
                ):
                    repaired = _million_offset_candidate(value, median_price)
                    if repaired is not None:
                        window.append((moment, repaired))
                        return repaired
                    if (
                        active_gap <= MILLION_OFFSET_REJECT_GAP_SECONDS
                        and abs(offset) / median_price
                        > ABSHODEH_MILLION_REJECT_REL_TOL
                    ):
                        return None
                if abs(offset) / median_price > float(spec["despike_rel_tol"]):
                    return None
        window.append((moment, float(value)))
        return float(value)

    def accept(self, series_code: str, epoch: Any, price: Any) -> bool:
        """Return ``True`` when the tick is plausible *and* record it."""

        return self.normalize(series_code, epoch, price) is not None

    def would_accept(self, series_code: str, epoch: Any, price: Any) -> bool:
        """Evaluate one tick without mutating this despiker."""

        clone = CausalTickDespiker(
            self._specs,
            window_maxlen=self.window_maxlen,
            window_seconds=self.window_seconds,
            min_window=self.min_window,
        )
        for code, window in self._windows.items():
            clone._windows[code] = deque(window, maxlen=self.window_maxlen)
        return clone.normalize(series_code, epoch, price) is not None


# ---------------------------------------------------------------------------
# Canonical one-minute SQLite store
# ---------------------------------------------------------------------------


CHART_STORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS minute_bars (
    series_code TEXT NOT NULL,
    bar_epoch INTEGER NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    tick_count INTEGER NOT NULL,
    trade_count INTEGER NOT NULL DEFAULT 0,
    buy_count INTEGER NOT NULL DEFAULT 0,
    sell_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (series_code, bar_epoch)
);
CREATE TABLE IF NOT EXISTS sync_watermarks (
    source_name TEXT PRIMARY KEY,
    last_epoch INTEGER NOT NULL,
    last_cursor TEXT NOT NULL DEFAULT '',
    updated_at_utc TEXT NOT NULL
);
"""

_UPSERT_MINUTE_BAR = """
INSERT INTO minute_bars(
    series_code, bar_epoch, open, high, low, close,
    tick_count, trade_count, buy_count, sell_count
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(series_code, bar_epoch) DO UPDATE SET
    high = MAX(minute_bars.high, excluded.high),
    low = MIN(minute_bars.low, excluded.low),
    close = excluded.close,
    tick_count = minute_bars.tick_count + excluded.tick_count,
    trade_count = minute_bars.trade_count + excluded.trade_count,
    buy_count = minute_bars.buy_count + excluded.buy_count,
    sell_count = minute_bars.sell_count + excluded.sell_count
"""


def initialize_chart_store(
    path: Path | str, *, create: bool = True
) -> sqlite3.Connection:
    """Create (or open) the canonical chart store with WAL journalling."""

    db_path = Path(path)
    if create:
        db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(db_path))
    connection.execute("PRAGMA busy_timeout=5000")
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.executescript(CHART_STORE_SCHEMA)
    connection.commit()
    try:
        os.chmod(db_path, CHART_DB_FILE_MODE)
    except OSError:  # pragma: no cover - a read-only parent is not fatal here
        pass
    return connection


def open_chart_store_readonly(
    path: Path | str | None,
) -> sqlite3.Connection | None:
    """Open an existing chart store read-only, or ``None`` when it is absent."""

    if path is None:
        return None
    db_path = Path(path)
    if not db_path.is_file():
        return None
    try:
        connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        connection.execute("PRAGMA busy_timeout=5000")
        row = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='minute_bars'"
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        connection.close()
        return None
    return connection


def read_watermark(
    connection: sqlite3.Connection, source_name: str
) -> tuple[int, str] | None:
    row = connection.execute(
        "SELECT last_epoch, last_cursor FROM sync_watermarks WHERE source_name = ?",
        (_watermark_key(source_name),),
    ).fetchone()
    if row is None:
        return None
    return int(row[0]), str(row[1] or "")


def _watermark_key(source_name: str) -> str:
    """Watermark keys keep their configured spelling (``pg_scrubbed_gold``)."""

    return str(source_name or "").strip()


def write_watermark(
    connection: sqlite3.Connection,
    source_name: str,
    last_epoch: int | float,
    cursor: str = "",
    *,
    now: datetime | None = None,
) -> None:
    connection.execute(
        "INSERT INTO sync_watermarks(source_name, last_epoch, last_cursor, updated_at_utc) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(source_name) DO UPDATE SET "
        "last_epoch = excluded.last_epoch, "
        "last_cursor = excluded.last_cursor, "
        "updated_at_utc = excluded.updated_at_utc",
        (
            _watermark_key(source_name),
            int(float(last_epoch)),
            str(cursor or ""),
            iso_utc(now or datetime.now(timezone.utc)),
        ),
    )


def seed_despiker_from_store(
    connection: sqlite3.Connection,
    despiker: CausalTickDespiker,
    series_codes: Sequence[str] | None = None,
    *,
    limit: int = DESPIKE_WINDOW_MAXLEN,
) -> dict[str, int]:
    """Seed the despiker with the newest stored closes so a restart is causal."""

    codes = (
        [_code(code) for code in series_codes]
        if series_codes is not None
        else list(STORED_SERIES_CODES)
    )
    seeded: dict[str, int] = {}
    for code in codes:
        try:
            rows = connection.execute(
                "SELECT bar_epoch, close FROM minute_bars "
                "WHERE series_code = ? ORDER BY bar_epoch DESC LIMIT ?",
                (code, int(limit)),
            ).fetchall()
        except sqlite3.Error:
            rows = []
        for bar_epoch, close in reversed(rows):
            despiker.seed(code, int(bar_epoch), close)
        seeded[code] = len(rows)
    return seeded


def _coerce_tick(
    tick: Any,
) -> tuple[str, float | None, float | None, bool, str]:
    if isinstance(tick, Mapping):
        return (
            _code(tick.get("series_code")),
            epoch_seconds(tick.get("epoch", tick.get("bar_epoch"))),
            _number(tick.get("price")),
            bool(tick.get("is_trade")),
            _code(tick.get("side")),
        )
    series_code, epoch, price, is_trade, side = tick
    return (
        _code(series_code),
        epoch_seconds(epoch),
        _number(price),
        bool(is_trade),
        _code(side),
    )


class ChartStoreWriter:
    """Aggregate chronological ticks into canonical one-minute OHLCV bars.

    Ticks already covered by a ``source_name`` watermark are skipped, so an
    overlapping source re-read (the backfill deliberately re-reads the last
    ``120`` seconds) can never double-count a boundary minute.  Ticks that
    genuinely extend an already written minute are merged into it.
    """

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        connection: sqlite3.Connection | None = None,
        despiker: CausalTickDespiker | None = None,
        create: bool = True,
    ) -> None:
        self.db_path = (
            Path(db_path) if db_path is not None else resolve_chart_db_path()
        )
        self._owns_connection = connection is None
        self.connection = (
            connection
            if connection is not None
            else initialize_chart_store(self.db_path, create=create)
        )
        self.despiker = despiker if despiker is not None else CausalTickDespiker()

    def write_ticks(
        self,
        ticks: Iterable[Any],
        *,
        source_name: str | None = None,
        cursor: str = "",
        now: datetime | None = None,
        despike: bool = True,
    ) -> dict[str, Any]:
        """Write chronological ticks as one-minute bars.

        ``despike=False`` is for callers that already pushed the ticks through a
        seeded :class:`CausalTickDespiker` (the live tail reader does).
        """

        watermark = (
            read_watermark(self.connection, source_name) if source_name else None
        )
        watermark_epoch = int(watermark[0]) if watermark is not None else None
        buckets: dict[tuple[str, int], list[float]] = {}
        accepted = 0
        rejected = 0
        repaired_million_offsets = 0
        skipped = 0
        max_epoch: int | None = watermark_epoch
        for tick in ticks:
            series_code, moment, price, is_trade, side = _coerce_tick(tick)
            if (
                moment is None
                or price is None
                or series_code not in CHART_SERIES_SPECS
            ):
                skipped += 1
                continue
            if watermark_epoch is not None and int(moment) <= watermark_epoch:
                skipped += 1
                continue
            if despike:
                repaired = self.despiker.normalize(series_code, moment, price)
                if repaired is None:
                    rejected += 1
                    continue
                if repaired != price:
                    repaired_million_offsets += 1
                price = repaired
            accepted += 1
            bar_epoch = minute_epoch(moment)
            bucket = buckets.get((series_code, bar_epoch))
            value = float(price)
            if bucket is None:
                buckets[(series_code, bar_epoch)] = [
                    value,
                    value,
                    value,
                    value,
                    1.0,
                    1.0 if is_trade else 0.0,
                    1.0 if side == "BUY" else 0.0,
                    1.0 if side == "SELL" else 0.0,
                ]
            else:
                bucket[1] = max(bucket[1], value)
                bucket[2] = min(bucket[2], value)
                bucket[3] = value
                bucket[4] += 1.0
                if is_trade:
                    bucket[5] += 1.0
                if side == "BUY":
                    bucket[6] += 1.0
                elif side == "SELL":
                    bucket[7] += 1.0
            if max_epoch is None or int(moment) > max_epoch:
                max_epoch = int(moment)
        rows = [
            (
                series_code,
                bar_epoch,
                bucket[0],
                bucket[1],
                bucket[2],
                bucket[3],
                int(bucket[4]),
                int(bucket[5]),
                int(bucket[6]),
                int(bucket[7]),
            )
            for (series_code, bar_epoch), bucket in sorted(
                buckets.items(), key=lambda item: (item[0][1], item[0][0])
            )
        ]
        if rows:
            self.connection.executemany(_UPSERT_MINUTE_BAR, rows)
        if source_name and max_epoch is not None:
            write_watermark(self.connection, source_name, max_epoch, cursor, now=now)
        self.connection.commit()
        series_counts: dict[str, int] = {}
        for series_code, _bar_epoch, *_rest in rows:
            series_counts[series_code] = series_counts.get(series_code, 0) + 1
        return {
            "bars_written": len(rows),
            "ticks_accepted": accepted,
            "ticks_rejected": rejected,
            "ticks_skipped": skipped,
            "repaired_million_offsets": repaired_million_offsets,
            "series_counts": series_counts,
            "min_bar_epoch": min((row[1] for row in rows), default=None),
            "max_bar_epoch": max((row[1] for row in rows), default=None),
            "watermark_epoch": max_epoch,
        }

    def close(self) -> None:
        if self._owns_connection:
            self.connection.close()

    def __enter__(self) -> "ChartStoreWriter":
        return self

    def __exit__(self, *_exc_info: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Live tail reader (market-store.sqlite)
# ---------------------------------------------------------------------------


def _has_market_observations(connection: sqlite3.Connection) -> bool:
    try:
        row = connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='market_observations'"
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def open_market_store_readonly(
    path: Path | str | None = None,
) -> sqlite3.Connection | None:
    market_store = resolve_market_store_path(path)
    if not market_store.is_file():
        return None
    try:
        connection = sqlite3.connect(f"file:{market_store}?mode=ro", uri=True)
        connection.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:  # pragma: no cover - a locked store simply has no tail
        return None
    if not _has_market_observations(connection):
        connection.close()
        return None
    return connection


def read_market_store_ticks(
    market_store_path: Path | str | None = None,
    *,
    since_epoch: float,
    until_epoch: float | None = None,
    series_codes: Sequence[str] | None = None,
    despiker: CausalTickDespiker | None = None,
    connection: sqlite3.Connection | None = None,
) -> tuple[list[tuple[str, int, float, bool, str]], dict[str, Any]]:
    """Read eligible ticks from the hot store, mapped and despiked.

    The rows are replayed strictly in event-time order so the despiker only ever
    sees the past.  Companion quotes are taken from their ``MID`` side only, and
    the PAXG proxy is folded into the ounce line exclusively while ``XAUUSD``
    itself has been silent for more than an hour.
    """

    diagnostics: dict[str, Any] = {
        "available": False,
        "rows": 0,
        "ticks": 0,
        "rejected_spikes": 0,
        "repaired_million_offsets": 0,
        "skipped": 0,
        "xau_gap_fill_ticks": 0,
        "since_utc": None,
    }
    wanted = {_code(code) for code in series_codes} if series_codes else None
    owned = False
    store = connection
    if store is None:
        store = open_market_store_readonly(market_store_path)
        owned = True
    if store is None:
        return [], diagnostics
    since_iso = datetime.fromtimestamp(
        max(0.0, float(since_epoch)), tz=timezone.utc
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    diagnostics["available"] = True
    diagnostics["since_utc"] = since_iso
    placeholders = ", ".join("?" for _ in LIVE_TAIL_INSTRUMENTS)
    sql = (
        "SELECT instrument, event_time_utc, price_num, settlement_term, "
        "trade_form, event_type, side FROM market_observations "
        f"WHERE quality_state = 'ELIGIBLE' AND instrument IN ({placeholders}) "
        "AND event_time_utc >= ?"
    )
    parameters: list[Any] = list(LIVE_TAIL_INSTRUMENTS)
    parameters.append(since_iso)
    if until_epoch is not None:
        sql += " AND event_time_utc < ?"
        parameters.append(
            datetime.fromtimestamp(
                float(until_epoch), tz=timezone.utc
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
    sql += " ORDER BY event_time_utc ASC, id ASC"
    local_despiker = despiker if despiker is not None else CausalTickDespiker()
    ticks: list[tuple[str, int, float, bool, str]] = []
    last_xau_epoch: float | None = None
    try:
        cursor = store.execute(sql, parameters)
        for row in cursor:
            diagnostics["rows"] += 1
            instrument = _code(row[0])
            moment = epoch_seconds(row[1])
            price = _number(row[2])
            if moment is None or price is None:
                diagnostics["skipped"] += 1
                continue
            settlement, trade_form, event_type, side = row[3], row[4], row[5], row[6]
            side_code = _code(side)
            if instrument in {USDT_IRT, XAUUSD, "PAXG_USD_PROXY"} and side_code not in {
                "MID",
                "UNKNOWN",
                "",
            }:
                diagnostics["skipped"] += 1
                continue
            gap = (
                float("inf")
                if last_xau_epoch is None
                else float(moment - last_xau_epoch)
            )
            mapped = map_observation_series(
                instrument,
                settlement,
                trade_form,
                event_type,
                xau_silent_seconds=gap if instrument == "PAXG_USD_PROXY" else None,
            )
            if instrument == "PAXG_USD_PROXY" and mapped:
                diagnostics["xau_gap_fill_ticks"] += 1
            if not mapped:
                diagnostics["skipped"] += 1
                continue
            if instrument == XAUUSD:
                last_xau_epoch = float(moment)
            is_trade = _code(event_type) == "TRADE"
            for code in mapped:
                if wanted is not None and code not in wanted:
                    continue
                repaired = local_despiker.normalize(code, moment, price)
                if repaired is None:
                    diagnostics["rejected_spikes"] += 1
                    continue
                if repaired != price:
                    diagnostics["repaired_million_offsets"] += 1
                ticks.append((code, int(moment), float(repaired), is_trade, side_code))
                diagnostics["ticks"] += 1
        cursor.close()
    finally:
        if owned:
            store.close()
    return ticks, diagnostics


# ---------------------------------------------------------------------------
# Minute-bar loading (stored history + live tail) and timeframe rollup
# ---------------------------------------------------------------------------

_MINUTE_SELECT = (
    "SELECT bar_epoch, open, high, low, close, "
    "tick_count, trade_count, buy_count, sell_count "
    "FROM minute_bars WHERE series_code = ? AND bar_epoch >= ? "
    "ORDER BY bar_epoch ASC"
)


def load_series_minute_bars(
    series_codes: Sequence[str],
    *,
    chart_db_path: Path | str | None = None,
    market_store_path: Path | str | None = None,
    window_start_epoch: float,
    now_epoch: float,
    despiker: CausalTickDespiker | None = None,
) -> tuple[dict[str, list[tuple[int, list[float]]]], dict[str, Any]]:
    """Load canonical one-minute bars for ``series_codes``.

    Stored history is read first; the live tail then fills every minute after the
    newest stored bar so a missing (or stale) SQLite backfill still yields a
    complete live chart.
    """

    codes = list(dict.fromkeys(_code(code) for code in series_codes))
    start = int(float(window_start_epoch))
    local_despiker = despiker if despiker is not None else CausalTickDespiker()
    minute_buckets: dict[str, dict[int, list[float]]] = {code: {} for code in codes}
    diagnostics: dict[str, Any] = {
        "chart_db_available": False,
        "stored_bars": 0,
        "latest_stored_epoch": None,
        "live_tail": {"available": False, "ticks": 0, "rejected_spikes": 0},
    }
    latest_stored: int | None = None
    store = open_chart_store_readonly(
        chart_db_path if chart_db_path is not None else resolve_chart_db_path()
    )
    try:
        if store is not None:
            diagnostics["chart_db_available"] = True
            row = store.execute("SELECT MAX(bar_epoch) FROM minute_bars").fetchone()
            if row is not None and row[0] is not None:
                latest_stored = int(row[0])
            diagnostics["latest_stored_epoch"] = latest_stored
            for code in codes:
                for stored in store.execute(_MINUTE_SELECT, (code, start)):
                    minute_buckets[code][int(stored[0])] = [
                        float(stored[1]),
                        float(stored[2]),
                        float(stored[3]),
                        float(stored[4]),
                        int(stored[5]),
                        int(stored[6]),
                        int(stored[7]),
                        int(stored[8]),
                    ]
                    diagnostics["stored_bars"] += 1
            seed_despiker_from_store(store, local_despiker, codes)
    finally:
        if store is not None:
            store.close()
    live_start = start
    per_series_cutoff: dict[str, int | None] = {}
    per_series_start: list[int] = []
    for code in codes:
        stored_latest = max(minute_buckets.get(code, {}), default=None)
        cutoff = None if stored_latest is None else int(stored_latest) + BAR_SECONDS
        per_series_cutoff[code] = cutoff
        per_series_start.append(start if cutoff is None else max(start, cutoff))
    if per_series_start:
        live_start = min(per_series_start)
    elif latest_stored is not None:
        live_start = max(start, latest_stored + BAR_SECONDS)
    diagnostics["live_start_epoch"] = live_start
    if live_start <= int(float(now_epoch)):
        ticks, live_diagnostics = read_market_store_ticks(
            market_store_path,
            since_epoch=live_start,
            until_epoch=float(now_epoch) + 1.0,
            series_codes=codes,
            despiker=local_despiker,
        )
        diagnostics["live_tail"] = live_diagnostics
        already_stored = 0
        for code, moment, price, is_trade, side in ticks:
            cutoff = per_series_cutoff.get(code)
            if cutoff is not None and int(moment) < cutoff:
                already_stored += 1
                continue
            bucket = minute_buckets.setdefault(code, {})
            bar_epoch = minute_epoch(moment)
            entry = bucket.get(bar_epoch)
            if entry is None:
                bucket[bar_epoch] = [
                    price,
                    price,
                    price,
                    price,
                    1.0,
                    1.0 if is_trade else 0.0,
                    1.0 if side == "BUY" else 0.0,
                    1.0 if side == "SELL" else 0.0,
                ]
            else:
                entry[1] = max(entry[1], price)
                entry[2] = min(entry[2], price)
                entry[3] = price
                entry[4] += 1.0
                if is_trade:
                    entry[5] += 1.0
                if side == "BUY":
                    entry[6] += 1.0
                elif side == "SELL":
                    entry[7] += 1.0
        diagnostics["live_tail"]["already_stored_ticks"] = already_stored
    ordered = {
        code: sorted(buckets.items(), key=lambda item: item[0])
        for code, buckets in minute_buckets.items()
    }
    return ordered, diagnostics


def aggregate_bars(
    minute_bars: Sequence[tuple[int, list[float]]], timeframe: str
) -> list[dict[str, Any]]:
    """Roll canonical one-minute bars up into one chart timeframe."""

    if timeframe not in TIMEFRAME_SECONDS:
        raise ValueError(f"unsupported timeframe: {timeframe!r}")
    bars: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for bar_epoch, values in minute_bars:
        bucket = bucket_epoch(bar_epoch, timeframe)
        if current is None or current["t"] != bucket:
            if current is not None:
                bars.append(current)
            current = {
                "t": bucket,
                "o": values[0],
                "h": values[1],
                "l": values[2],
                "c": values[3],
                "v": int(values[4]),
                "trades": int(values[5]),
                "buys": int(values[6]),
                "sells": int(values[7]),
            }
            continue
        current["h"] = max(current["h"], values[1])
        current["l"] = min(current["l"], values[2])
        current["c"] = values[3]
        current["v"] += int(values[4])
        current["trades"] += int(values[5])
        current["buys"] += int(values[6])
        current["sells"] += int(values[7])
    if current is not None:
        bars.append(current)
    return bars


def bar_payload(bar: Mapping[str, Any], timeframe: str) -> dict[str, Any]:
    """Render one bar with Jalali timestamps for the canvas chart."""

    moment = datetime.fromtimestamp(int(bar["t"]), tz=timezone.utc)
    fields = tehran_datetime_fields(moment)
    fa_dt = fields["fa_date"] if timeframe == "1d" else fields["fa_datetime"]
    return {
        "t": int(bar["t"]),
        "fa_dt": fa_dt,
        "fa_time": fields["fa_time"],
        "o": round(float(bar["o"]), 2),
        "h": round(float(bar["h"]), 2),
        "l": round(float(bar["l"]), 2),
        "c": round(float(bar["c"]), 2),
        "v": int(bar["v"]),
        "trades": int(bar["trades"]),
        "buys": int(bar["buys"]),
        "sells": int(bar["sells"]),
    }


# ---------------------------------------------------------------------------
# Technical indicators, overlay alignment and forecast projection
# ---------------------------------------------------------------------------


def ema_series(values: Sequence[float], span: int) -> list[float]:
    """Exponential moving average aligned one-to-one with ``values``."""

    if not values:
        return []
    alpha = 2.0 / (float(span) + 1.0)
    current = float(values[0])
    output: list[float] = []
    for value in values:
        current = alpha * float(value) + (1.0 - alpha) * current
        output.append(round(current, 2))
    return output


def bollinger_bands(
    values: Sequence[float],
    *,
    period: int = 20,
    min_bars: int = 5,
    num_std: float = 2.0,
) -> tuple[list[float | None], list[float | None]]:
    """Population-standard-deviation Bollinger bands, causal and aligned."""

    upper: list[float | None] = []
    lower: list[float | None] = []
    for index in range(len(values)):
        if index < min_bars - 1:
            upper.append(None)
            lower.append(None)
            continue
        window = [
            float(value) for value in values[max(0, index - period + 1) : index + 1]
        ]
        mean = statistics.fmean(window)
        deviation = statistics.pstdev(window) if len(window) > 1 else 0.0
        upper.append(round(mean + num_std * deviation, 2))
        lower.append(round(mean - num_std * deviation, 2))
    return upper, lower


def carried_values(
    target_times: Sequence[int],
    source_bars: Sequence[Mapping[str, Any]],
    *,
    tolerance: float = OVERLAY_CARRY_FORWARD_SECONDS,
) -> list[float | None]:
    """Carry the newest prior close forward within the tolerance window."""

    times = [int(bar["t"]) for bar in source_bars]
    values: list[float | None] = []
    for moment in target_times:
        index = bisect_right(times, int(moment)) - 1
        if index >= 0 and int(moment) - times[index] <= tolerance:
            values.append(float(source_bars[index]["c"]))
        else:
            values.append(None)
    return values


def parity_price_toman(
    xau_usd: float | None, herat_toman: float | None
) -> float | None:
    """Toman price of one 750-fineness Mesghal implied by ounce and Herat FX."""

    if xau_usd is None or herat_toman is None:
        return None
    return float(xau_usd) * float(herat_toman) * MESGHAL_750_TROY_OUNCE_FACTOR


def overlay_points(
    overlay_code: str,
    bars: Sequence[Mapping[str, Any]],
    minute_bars_by_series: Mapping[str, Sequence[tuple[int, list[float]]]],
    timeframe: str,
) -> list[dict[str, Any]]:
    """Align one overlay series (or the synthetic parity) onto the main bars."""

    target_times = [int(bar["t"]) for bar in bars]
    if overlay_code == PARITY_ABSHODEH:
        xau_bars = aggregate_bars(minute_bars_by_series.get(XAUUSD, ()), timeframe)
        herat_bars = aggregate_bars(
            minute_bars_by_series.get(HERAT_PAPER_TOMORROW, ()), timeframe
        )
        xau_values = carried_values(target_times, xau_bars)
        herat_values = carried_values(target_times, herat_bars)
        points: list[dict[str, Any]] = []
        for moment, xau_value, herat_value in zip(
            target_times, xau_values, herat_values
        ):
            parity = parity_price_toman(xau_value, herat_value)
            points.append(
                {"t": moment, "value": None if parity is None else round(parity, 2)}
            )
        return points
    source_bars = aggregate_bars(minute_bars_by_series.get(overlay_code, ()), timeframe)
    return [
        {"t": moment, "value": None if value is None else round(value, 2)}
        for moment, value in zip(target_times, carried_values(target_times, source_bars))
    ]


def forecast_points(
    series_code: str,
    last_bar_epoch: int | None,
    gold_intel: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Project the live Nowcast plus forecast horizons onto the chart timeline."""

    if series_code != ABSHODEH_PAPER_TOMORROW or last_bar_epoch is None:
        return []
    if not isinstance(gold_intel, Mapping):
        return []
    if _code(gold_intel.get("status")) != "OK":
        return []
    fair_value = gold_intel.get("fair_value")
    nowcast: float | None = None
    if isinstance(fair_value, Mapping):
        nowcast = _number(fair_value.get("nowcast_fair_price_toman"))
    if nowcast is None:
        nowcast = _number(gold_intel.get("nowcast_fair_price_toman"))
    horizons = gold_intel.get("horizons")
    horizons = horizons if isinstance(horizons, Mapping) else {}
    points: list[dict[str, Any]] = []
    if nowcast is not None and nowcast > 0.0:
        points.append(
            {
                "horizon": "nowcast",
                "label_fa": FORECAST_HORIZONS[0][2],
                "t": int(last_bar_epoch),
                "price": int(round(nowcast)),
            }
        )
    for horizon, offset, label_fa in FORECAST_HORIZONS[1:]:
        block = horizons.get(horizon)
        price = (
            _number(block.get("pred_target_price_toman"))
            if isinstance(block, Mapping)
            else None
        )
        if price is None or price <= 0.0:
            continue
        points.append(
            {
                "horizon": horizon,
                "label_fa": label_fa,
                "t": int(last_bar_epoch) + int(offset),
                "price": int(round(price)),
            }
        )
    return points


def effective_timeframe(
    timeframe: str, range_code: str, max_bars: int
) -> str:
    """Upgrade the timeframe until the payload stays under ``max_bars``."""

    range_seconds = RANGE_SECONDS[range_code]
    position = TIMEFRAME_ORDER.index(timeframe)
    while (
        range_seconds // TIMEFRAME_SECONDS[TIMEFRAME_ORDER[position]] > max_bars
        and position < len(TIMEFRAME_ORDER) - 1
    ):
        position += 1
    return TIMEFRAME_ORDER[position]


def _normalize_overlay(overlay_code: Any) -> str | None:
    code = _code(overlay_code)
    if not code or code == OVERLAY_NONE:
        return None
    if code not in CHART_SERIES_SPECS:
        raise ValueError(f"unsupported chart overlay: {overlay_code!r}")
    return code


def _summary(
    bars: Sequence[Mapping[str, Any]], payload: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    if not bars:
        return {
            "last_price": None,
            "first_price": None,
            "change_abs": None,
            "change_pct": None,
            "high_price": None,
            "low_price": None,
            "total_ticks": 0,
            "total_trades": 0,
            "bar_count": 0,
            "first_fa_dt": None,
            "last_fa_dt": None,
        }
    first_price = float(bars[0]["c"])
    last_price = float(bars[-1]["c"])
    change_abs = last_price - first_price
    change_pct = (change_abs / first_price * 100.0) if first_price else 0.0
    return {
        "last_price": round(last_price, 2),
        "first_price": round(first_price, 2),
        "change_abs": round(change_abs, 2),
        "change_pct": round(change_pct, 2),
        "high_price": round(max(float(bar["h"]) for bar in bars), 2),
        "low_price": round(min(float(bar["l"]) for bar in bars), 2),
        "total_ticks": sum(int(bar["v"]) for bar in bars),
        "total_trades": sum(int(bar["trades"]) for bar in bars),
        "bar_count": len(bars),
        "first_fa_dt": payload[0]["fa_dt"],
        "last_fa_dt": payload[-1]["fa_dt"],
    }


# ---------------------------------------------------------------------------
# Public query API
# ---------------------------------------------------------------------------


def query_chart_data(
    series_code: str = ABSHODEH_PAPER_TOMORROW,
    timeframe: str = "5m",
    range_code: str = "3d",
    overlay_code: str | None = None,
    *,
    max_bars: int = MAX_BARS_DEFAULT,
    chart_db_path: Path | str | None = None,
    market_store_path: Path | str | None = None,
    gold_intel: Mapping[str, Any] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Return one causal OHLCV chart document for the Chart Studio.

    The document carries Jalali-stamped bars, EMA20/EMA50, Bollinger bands, an
    optional cross-market overlay, the model forecast trajectory and a summary.
    History comes from the canonical one-minute store; the live tail is merged
    from ``market-store.sqlite`` on every call, so a chart never waits for the
    next backfill to show the current price.
    """

    code = _code(series_code)
    spec = CHART_SERIES_SPECS.get(code)
    if spec is None or spec["synthetic"]:
        raise ValueError(f"unknown chart series: {series_code!r}")
    requested_timeframe = str(timeframe or "5m").strip().lower()
    if requested_timeframe not in TIMEFRAME_SECONDS:
        raise ValueError(f"unsupported timeframe: {timeframe!r}")
    range_key = str(range_code or "3d").strip().lower()
    if range_key not in RANGE_SECONDS:
        raise ValueError(f"unsupported range: {range_code!r}")
    cap = max(10, int(max_bars))
    effective = effective_timeframe(requested_timeframe, range_key, cap)
    overlay = _normalize_overlay(overlay_code)
    if overlay == code:
        overlay = None
    moment_now = utc_datetime(now_utc or datetime.now(timezone.utc))
    now_epoch = moment_now.timestamp()
    range_seconds = RANGE_SECONDS[range_key]
    window_start = now_epoch - range_seconds
    needed: list[str] = [code]
    if overlay is not None:
        if overlay == PARITY_ABSHODEH:
            needed.extend([XAUUSD, HERAT_PAPER_TOMORROW])
        else:
            needed.append(overlay)
    minute_bars_by_series, diagnostics = load_series_minute_bars(
        needed,
        chart_db_path=chart_db_path,
        market_store_path=market_store_path,
        window_start_epoch=window_start,
        now_epoch=now_epoch,
    )
    bars = aggregate_bars(minute_bars_by_series.get(code, ()), effective)
    if len(bars) > cap:
        bars = bars[-cap:]
    payload = [bar_payload(bar, effective) for bar in bars]
    closes = [float(bar["c"]) for bar in bars]
    bb_upper, bb_lower = bollinger_bands(closes)
    overlay_series: list[dict[str, Any]] = []
    if overlay is not None:
        overlay_series = overlay_points(overlay, bars, minute_bars_by_series, effective)
    last_bar_epoch = int(bars[-1]["t"]) if bars else None
    document = {
        "schema_version": CHART_ENGINE_VERSION,
        "generated_at_utc": iso_utc(moment_now),
        "series": {
            "code": code,
            "label_fa": spec["label_fa"],
            "short_fa": spec["short_fa"],
            "family": spec["family"],
            "unit": spec["unit"],
            "unit_label_fa": spec["unit_label_fa"],
        },
        "timeframe": effective,
        "requested_timeframe": requested_timeframe,
        "effective_timeframe": effective,
        "range_code": range_key,
        "overlay_code": overlay or OVERLAY_NONE,
        "overlay_label_fa": (
            CHART_SERIES_SPECS[overlay]["label_fa"] if overlay is not None else None
        ),
        "window": {
            "start_utc": iso_utc(
                datetime.fromtimestamp(window_start, tz=timezone.utc)
            ),
            "end_utc": iso_utc(moment_now),
            "seconds": int(range_seconds),
        },
        "bars": payload,
        "ema20": ema_series(closes, 20),
        "ema50": ema_series(closes, 50),
        "bb_upper": bb_upper,
        "bb_lower": bb_lower,
        "overlay": overlay_series,
        "forecast_points": forecast_points(code, last_bar_epoch, gold_intel),
        "summary": _summary(bars, payload),
        "diagnostics": diagnostics,
        "options": {
            "timeframes": list(TIMEFRAME_ORDER),
            "ranges": list(RANGE_SECONDS),
            "overlays": list(OVERLAY_CODES),
            "max_bars": cap,
        },
    }
    return document
