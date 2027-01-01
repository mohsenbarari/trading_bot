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

from bisect import bisect_left, bisect_right
from collections import deque
from datetime import datetime, timezone
import logging
import math
import os
from pathlib import Path
import sqlite3
import statistics
from typing import Any, Callable, Mapping, Sequence

from core.market_intelligence.macro_event_intelligence import tehran_datetime_fields


from core.market_intelligence.v33_brain.contracts import (
    MESGHAL_705_FINE_GRAMS as _MESGHAL_FINE_GRAMS,
    TROY_OUNCE_GRAMS as _TROY_OUNCE_GRAMS,
)


logger = logging.getLogger(__name__)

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

# Stage 9C: the private-gold online-calibration ledger keeps every published
# prediction (``private_gold_prediction_ledger``).  The chart engine only ever
# reads it, and only to draw the *historical* 15-minute forecast track beside
# the candle that actually closed when that prediction matured.
CALIBRATION_LEDGER_ENV = "PRIVATE_GOLD_CALIBRATION_LEDGER"
DEFAULT_CALIBRATION_LEDGER_PATH = Path(
    "/srv/trading-bot/market-data/state/coin-estimator/coin-estimator/"
    "private-gold-calibration.sqlite3"
)
FORECAST_15M_HORIZON_SECONDS = 900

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

# The live archive is already longer than four months and keeps growing.  A
# fixed ``"all"`` window would silently truncate the oldest bars, so ``"all"``
# is an open-ended request (``RANGE_SECONDS["all"] == 0``) that starts at the
# first stored bar.  ``ALL_RANGE_FLOOR_SECONDS`` only sets the *timeframe*
# selection floor, never the visible history.
ALL_RANGE_FLOOR_SECONDS = 120 * 86_400

RANGE_SECONDS: dict[str, int] = {
    "6h": 6 * 3_600,
    "1d": 86_400,
    "3d": 3 * 86_400,
    "7d": 7 * 86_400,
    "30d": 30 * 86_400,
    "90d": 90 * 86_400,
    "all": 0,
}

# Pre-aggregated rollups keep ``"all"``/``"90d"`` requests off the hot
# one-minute rows: the chart store maintains them incrementally on every write.
ROLLUP_TIMEFRAMES: tuple[str, ...] = ("5m", "15m", "1h", "4h", "1d")

OVERLAY_NONE = "NONE"
OVERLAY_CARRY_FORWARD_SECONDS = 14_400
# ``XAUUSD`` (and therefore the ounce×Herat parity overlay) is closed for the
# whole 48h weekend while Iranian melted gold keeps trading Saturday/Sunday.
# A 4h carry-forward therefore left ``134/411`` weekend parity points ``null``;
# the XAU/parity tolerance is widened to three days so a weekend overlay stays
# continuous while a genuinely dead series still expires.
XAU_PARITY_CARRY_FORWARD_SECONDS = 72 * 3_600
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


def resolve_calibration_ledger_path(path: Path | str | None = None) -> Path:
    """Resolve the private-gold calibration ledger written by the estimator."""

    if path is not None:
        return Path(path)
    env_value = os.environ.get(CALIBRATION_LEDGER_ENV)
    if env_value:
        return Path(env_value)
    return DEFAULT_CALIBRATION_LEDGER_PATH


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

    Execution ``TRADE`` facts stay *isolated* in the visual-only
    ``HERAT_TRADES`` series and are never folded into ``HERAT_PAPER_TOMORROW`` /
    ``HERAT_PAPER_TODAY`` / ``HERAT_CASH``.  Those three candles (and every ML /
    specialist feature derived from them) therefore remain quote/offer-only,
    while the executed tape still has its own chart line.
    """

    term = _code(settlement)
    form = _code(trade_form)
    kind = _code(event_type)
    if kind == "TRADE":
        return (HERAT_TRADES,)
    if form == "PHYSICAL" or term == "CASH":
        return (HERAT_CASH,)
    if term == "TODAY":
        return (HERAT_PAPER_TODAY,)
    return (HERAT_PAPER_TOMORROW,)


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
CREATE TABLE IF NOT EXISTS rollup_bars (
    timeframe TEXT NOT NULL,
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
    PRIMARY KEY (timeframe, series_code, bar_epoch)
);
"""

_ROLLUP_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS rollup_bars (
    timeframe TEXT NOT NULL,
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
    PRIMARY KEY (timeframe, series_code, bar_epoch)
)
"""

_ROLLUP_SELECT = (
    "SELECT bar_epoch, open, high, low, close, "
    "tick_count, trade_count, buy_count, sell_count "
    "FROM rollup_bars WHERE timeframe = ? AND series_code = ? AND bar_epoch >= ? "
    "ORDER BY bar_epoch ASC"
)

_ROLLUP_INSERT = """
INSERT OR REPLACE INTO rollup_bars(
    timeframe, series_code, bar_epoch, open, high, low, close,
    tick_count, trade_count, buy_count, sell_count
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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


def _chrono_safe_close(connection: sqlite3.Connection | None) -> None:
    """Close a probe connection without ever masking the caller's error."""

    if connection is None:
        return
    try:
        connection.close()
    except sqlite3.Error:  # pragma: no cover - an already closed handle is fine
        pass


def _connect_readonly_sqlite(
    path: Path | str | None,
    probe: Callable[[sqlite3.Connection], bool],
) -> sqlite3.Connection | None:
    """Open ``path`` read-only and validate it with ``probe``.

    The dashboard systemd unit mounts the snapshots directory read-only
    (``ReadOnlyPaths=...``) while the store is ``journal_mode=WAL`` and the
    five-minute sync closes cleanly (SQLite then removes ``-shm``/``-wal``).
    A ``mode=ro`` open on such a mount cannot create the ``-shm`` sibling, and
    SQLite only raises ``OperationalError: unable to open database file`` when
    the *first SQL statement* runs inside ``probe`` — not inside ``connect``.
    The ``immutable=1`` fallback then reads the committed ``.sqlite3`` pages
    (the writer checkpoints ``TRUNCATE`` on close, so no committed row is in a
    live WAL) instead of returning ``None`` and silently losing the history.
    """

    if path is None:
        return None
    db_path = Path(path)
    if not db_path.is_file():
        return None
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        connection.execute("PRAGMA busy_timeout=5000")
        if probe(connection):
            return connection
        _chrono_safe_close(connection)
        return None
    except sqlite3.Error:
        _chrono_safe_close(connection)
    fallback: sqlite3.Connection | None = None
    try:
        fallback = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
        if not probe(fallback):
            _chrono_safe_close(fallback)
            return None
    except sqlite3.Error:
        _chrono_safe_close(fallback)
        return None
    wal_path = Path(f"{db_path}-wal")
    try:
        wal_size = wal_path.stat().st_size
    except OSError:
        wal_size = 0
    if wal_size > 0:
        logger.warning(
            "chart store %s opened with the immutable read-only fallback while "
            "its WAL holds %d bytes; uncheckpointed rows may be invisible",
            db_path,
            wal_size,
        )
    return fallback


def open_chart_store_readonly(
    path: Path | str | None,
) -> sqlite3.Connection | None:
    """Open an existing chart store read-only, or ``None`` when it is absent."""

    return _connect_readonly_sqlite(path, _has_minute_bars)


def _has_minute_bars(connection: sqlite3.Connection) -> bool:
    """Probe: does this handle expose the canonical ``minute_bars`` table?

    ``sqlite3.Error`` deliberately propagates: the read-only WAL ``-shm``
    failure only surfaces on the first statement, and
    :func:`_connect_readonly_sqlite` must catch it (not read it as "empty").
    """

    row = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='minute_bars'"
    ).fetchone()
    return row is not None


def _has_prediction_ledger(connection: sqlite3.Connection) -> bool:
    """Probe: does this handle expose ``private_gold_prediction_ledger``?

    ``sqlite3.Error`` deliberately propagates for the same reason as
    :func:`_has_minute_bars`: the WAL ``-shm`` failure must reach
    :func:`_connect_readonly_sqlite` so its ``immutable=1`` fallback can run.
    """

    row = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name='private_gold_prediction_ledger'"
    ).fetchone()
    return row is not None


def open_calibration_ledger_readonly(
    path: Path | str | None = None,
) -> sqlite3.Connection | None:
    """Open the private-gold calibration ledger read-only, or ``None``."""

    return _connect_readonly_sqlite(
        resolve_calibration_ledger_path(path), _has_prediction_ledger
    )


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


# ---------------------------------------------------------------------------
# Pre-aggregated rollups (``rollup_bars``)
# ---------------------------------------------------------------------------


def ensure_rollup_table(connection: sqlite3.Connection) -> bool:
    """Create ``rollup_bars`` when missing; ``False`` on a read-only store."""

    try:
        connection.execute(_ROLLUP_TABLE_SQL)
    except sqlite3.Error:
        return False
    return True


def _rollup_has_series(
    store: sqlite3.Connection, timeframe: str, series_code: str
) -> bool:
    """True when ``rollup_bars`` already holds rows for ``(timeframe, series)``."""

    try:
        row = store.execute(
            "SELECT 1 FROM rollup_bars WHERE timeframe = ? AND series_code = ? LIMIT 1",
            (str(timeframe), _code(series_code)),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _rollup_latest_epoch(
    store: sqlite3.Connection, timeframe: str, series_code: str
) -> int | None:
    try:
        row = store.execute(
            "SELECT MAX(bar_epoch) FROM rollup_bars "
            "WHERE timeframe = ? AND series_code = ?",
            (str(timeframe), _code(series_code)),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None or row[0] is None:
        return None
    return int(row[0])


def _minute_rows_from_store(
    store: sqlite3.Connection, series_code: str, since_epoch: float | int
) -> list[tuple[int, list[float]]]:
    """Read canonical one-minute bars as ``aggregate_bars`` input rows."""

    rows: list[tuple[int, list[float]]] = []
    try:
        cursor = store.execute(_MINUTE_SELECT, (_code(series_code), int(since_epoch)))
    except sqlite3.Error:  # pragma: no cover - a broken store simply has no history
        return rows
    try:
        for stored in cursor:
            rows.append(
                (
                    int(stored[0]),
                    [
                        float(stored[1]),
                        float(stored[2]),
                        float(stored[3]),
                        float(stored[4]),
                        int(stored[5]),
                        int(stored[6]),
                        int(stored[7]),
                        int(stored[8]),
                    ],
                )
            )
    finally:
        cursor.close()
    return rows


def rollup_rows_for_bars(
    bars: Sequence[Mapping[str, Any]], timeframe: str, series_code: str
) -> list[tuple[Any, ...]]:
    """Render rolled-up bars as ``rollup_bars`` insert tuples."""

    code = _code(series_code)
    return [
        (
            str(timeframe),
            code,
            int(bar["t"]),
            float(bar["o"]),
            float(bar["h"]),
            float(bar["l"]),
            float(bar["c"]),
            int(bar["v"]),
            int(bar["trades"]),
            int(bar["buys"]),
            int(bar["sells"]),
        )
        for bar in bars
    ]


def rebuild_rollup_bars(
    connection: sqlite3.Connection,
    series_codes: Sequence[str] | None = None,
    *,
    since_epoch: int | None = None,
) -> dict[str, int]:
    """Rebuild (or incrementally refresh) the pre-aggregated rollup table.

    ``since_epoch`` limits the rebuild to the buckets touched by new writes; the
    partial trailing bucket is always recomputed from its own left edge so the
    rollup stays byte-identical to ``aggregate_bars(minute_bars)``.
    """

    if not ensure_rollup_table(connection):
        return {}
    if series_codes is None:
        codes = [
            _code(row[0])
            for row in connection.execute(
                "SELECT DISTINCT series_code FROM minute_bars ORDER BY series_code"
            ).fetchall()
            if _code(row[0])
        ]
    else:
        codes = list(dict.fromkeys(_code(code) for code in series_codes if _code(code)))
    written: dict[str, int] = {timeframe: 0 for timeframe in ROLLUP_TIMEFRAMES}
    for code in codes:
        for timeframe in ROLLUP_TIMEFRAMES:
            if since_epoch is None:
                connection.execute(
                    "DELETE FROM rollup_bars WHERE timeframe = ? AND series_code = ?",
                    (timeframe, code),
                )
                minute_rows = _minute_rows_from_store(connection, code, 0)
            else:
                aligned = bucket_epoch(int(since_epoch), timeframe)
                connection.execute(
                    "DELETE FROM rollup_bars WHERE timeframe = ? AND series_code = ? "
                    "AND bar_epoch >= ?",
                    (timeframe, code, aligned),
                )
                minute_rows = _minute_rows_from_store(connection, code, aligned)
            bars = aggregate_bars(minute_rows, timeframe)
            if not bars:
                continue
            connection.executemany(
                _ROLLUP_INSERT, rollup_rows_for_bars(bars, timeframe, code)
            )
            written[timeframe] = written.get(timeframe, 0) + len(bars)
    return written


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
        series_counts: dict[str, int] = {}
        for series_code, _bar_epoch, *_rest in rows:
            series_counts[series_code] = series_counts.get(series_code, 0) + 1
        rollup_rows: dict[str, int] = {}
        if rows:
            # Keep the pre-aggregated rollups in lock-step with the canonical
            # one-minute rows so ``"all"``/``"90d"`` reads never touch them.
            rollup_rows = rebuild_rollup_bars(
                self.connection,
                sorted(series_counts),
                since_epoch=min(row[1] for row in rows),
            )
        if source_name and max_epoch is not None:
            write_watermark(self.connection, source_name, max_epoch, cursor, now=now)
        self.connection.commit()
        return {
            "bars_written": len(rows),
            "ticks_accepted": accepted,
            "ticks_rejected": rejected,
            "ticks_skipped": skipped,
            "repaired_million_offsets": repaired_million_offsets,
            "series_counts": series_counts,
            "rollup_rows": dict(rollup_rows),
            "min_bar_epoch": min((row[1] for row in rows), default=None),
            "max_bar_epoch": max((row[1] for row in rows), default=None),
            "watermark_epoch": max_epoch,
        }

    def close(self) -> None:
        if self._owns_connection:
            # ``PRAGMA wal_checkpoint(TRUNCATE)`` pushes every committed page
            # back into the main ``.sqlite3`` file and truncates ``-wal`` to
            # zero bytes, so a read-only ``immutable=1`` reader on a read-only
            # mount still sees 100% of the rows this writer committed.
            try:
                self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self.connection.commit()
            except sqlite3.Error:  # pragma: no cover - nothing to checkpoint
                pass
            self.connection.close()

    def __enter__(self) -> "ChartStoreWriter":
        return self

    def __exit__(self, *_exc_info: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Live tail reader (market-store.sqlite)
# ---------------------------------------------------------------------------


def _has_market_observations(connection: sqlite3.Connection) -> bool:
    """Probe: does this hot store expose ``market_observations``?

    Errors propagate so the shared read-only helper can retry with
    ``immutable=1`` instead of treating a WAL ``-shm`` failure as "no table".
    """

    row = connection.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name='market_observations'"
    ).fetchone()
    return row is not None


def open_market_store_readonly(
    path: Path | str | None = None,
) -> sqlite3.Connection | None:
    market_store = resolve_market_store_path(path)
    return _connect_readonly_sqlite(market_store, _has_market_observations)


def _series_instrument(series_code: str) -> str | None:
    """Map one chart series code onto the hot-store instrument it comes from."""

    code = _code(series_code)
    if code.startswith(ABSHODEH_SERIES_PREFIX):
        return "MELTED_GOLD_PRIVATE"
    if code.startswith("HERAT_"):
        return "USD_HERAT"
    if code == USDT_IRT:
        return USDT_IRT
    if code == XAUUSD:
        return XAUUSD
    return None


def _live_instruments_for(wanted: set[str] | None) -> tuple[str, ...]:
    """Only the instruments that can actually feed the requested series codes."""

    if wanted is None:
        return LIVE_TAIL_INSTRUMENTS
    instruments: list[str] = []
    if any(code.startswith(ABSHODEH_SERIES_PREFIX) for code in wanted):
        instruments.append("MELTED_GOLD_PRIVATE")
    if any(code.startswith("HERAT_") for code in wanted):
        instruments.append("USD_HERAT")
    if USDT_IRT in wanted:
        instruments.append(USDT_IRT)
    if XAUUSD in wanted:
        instruments.append(XAUUSD)
        instruments.append("PAXG_USD_PROXY")
    return tuple(instruments)


def _instrument_since_epoch(
    instrument: str,
    per_series_since: Mapping[str, float] | None,
    since_epoch: float,
) -> float:
    """Per-instrument floor so a silent instrument never drags the others back."""

    moments: list[float] = []
    for code, value in (per_series_since or {}).items():
        if value is None:
            continue
        mapped = _series_instrument(code)
        if instrument == "PAXG_USD_PROXY" and mapped == XAUUSD:
            mapped = "PAXG_USD_PROXY"
        if mapped == instrument:
            moments.append(float(value))
    if moments:
        return max(0.0, min(moments))
    return max(0.0, float(since_epoch))


def read_market_store_ticks(
    market_store_path: Path | str | None = None,
    *,
    since_epoch: float,
    until_epoch: float | None = None,
    series_codes: Sequence[str] | None = None,
    per_series_since: Mapping[str, float] | None = None,
    despiker: CausalTickDespiker | None = None,
    connection: sqlite3.Connection | None = None,
) -> tuple[list[tuple[str, int, float, bool, str]], dict[str, Any]]:
    """Read eligible ticks from the hot store, mapped and despiked.

    Every requested instrument is read through its own composite-index range
    scan (``quality_state``, ``instrument``, ``event_time_utc``), so a weekend
    that leaves ``XAUUSD`` silent for 34 hours can never force a full-table scan
    of ``MELTED_GOLD_PRIVATE`` or ``USD_HERAT``.  ``per_series_since`` gives each
    series its own floor; the rows are then replayed strictly in event-time
    order so the despiker only ever sees the past.  Companion quotes are taken
    from their ``MID`` side only, and the PAXG proxy is folded into the ounce
    line exclusively while ``XAUUSD`` itself has been silent for over an hour.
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
        "instruments": [],
        "instrument_rows": {},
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
    instruments = _live_instruments_for(wanted)
    diagnostics["instruments"] = list(instruments)
    local_despiker = despiker if despiker is not None else CausalTickDespiker()
    ticks: list[tuple[str, int, float, bool, str]] = []
    seeded_xau = local_despiker.last_accepted(XAUUSD)
    last_xau_epoch: float | None = (
        float(seeded_xau[0]) if seeded_xau is not None else None
    )
    until_iso: str | None = None
    if until_epoch is not None:
        until_iso = datetime.fromtimestamp(
            float(until_epoch), tz=timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
    pending: list[tuple[str, float, float, str, tuple[str, str, str]]] = []
    try:
        obs_cols = {
            str(r[1])
            for r in store.execute("PRAGMA table_info(market_observations)").fetchall()
        }
        has_cond_col = "is_conditional" in obs_cols
        for instrument in instruments:
            inst_since = _instrument_since_epoch(
                instrument, per_series_since, since_epoch
            )
            if instrument == "PAXG_USD_PROXY" and last_xau_epoch is not None:
                # The proxy is only a gap-filler: anything at or before
                # ``last_xau_epoch + XAU_GAP_FILL_SECONDS`` can never map.
                inst_since = max(
                    inst_since, float(last_xau_epoch) + XAU_GAP_FILL_SECONDS
                )
            if until_epoch is not None and inst_since >= float(until_epoch):
                diagnostics["instrument_rows"][instrument] = 0
                continue
            sql = (
                "SELECT instrument, event_time_utc, price_num, settlement_term, "
                "trade_form, event_type, side FROM market_observations "
                "WHERE quality_state = 'ELIGIBLE' AND instrument = ? "
                "AND event_time_utc >= ?"
            )
            if has_cond_col:
                sql += " AND COALESCE(is_conditional, 0) = 0"
            parameters: list[Any] = [
                instrument,
                datetime.fromtimestamp(
                    max(0.0, float(inst_since)), tz=timezone.utc
                ).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ]
            if until_iso is not None:
                sql += " AND event_time_utc < ?"
                parameters.append(until_iso)
            sql += " ORDER BY event_time_utc ASC, id ASC"
            rows_seen = 0
            xau_seen: float | None = None
            cursor = store.execute(sql, parameters)
            try:
                for row in cursor:
                    rows_seen += 1
                    moment = epoch_seconds(row[1])
                    price = _number(row[2])
                    if moment is None or price is None:
                        continue
                    pending.append(
                        (
                            _code(row[0]),
                            float(moment),
                            float(price),
                            "" if row[3] is None else str(row[3]),
                            tuple(
                                "" if raw is None else str(raw)
                                for raw in (row[4], row[5], row[6])
                            ),
                        )
                    )
                    if instrument == XAUUSD and (
                        xau_seen is None or float(moment) > xau_seen
                    ):
                        xau_seen = float(moment)
            finally:
                cursor.close()
            diagnostics["instrument_rows"][instrument] = rows_seen
            if xau_seen is not None:
                last_xau_epoch = xau_seen
        pending.sort(key=lambda item: (item[1], item[0]))
        for instrument, moment_f, price_f, settlement, packed in pending:
            diagnostics["rows"] += 1
            moment = int(moment_f)
            price = float(price_f)
            trade_form, event_type, side = packed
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
    chart_store: sqlite3.Connection | None = None,
    market_store: sqlite3.Connection | None = None,
) -> tuple[dict[str, list[tuple[int, list[float]]]], dict[str, Any]]:
    """Load canonical one-minute bars for ``series_codes``.

    Stored history is read first; the live tail then fills every minute after the
    newest stored bar so a missing (or stale) SQLite backfill still yields a
    complete live chart.  Each series keeps its *own* live-tail cutoff, so an
    instrument that is closed for a weekend never drags the others back in time.
    """

    codes = list(dict.fromkeys(_code(code) for code in series_codes))
    start = int(float(window_start_epoch))
    local_despiker = despiker if despiker is not None else CausalTickDespiker()
    minute_buckets: dict[str, dict[int, list[float]]] = {code: {} for code in codes}
    per_series_latest: dict[str, int | None] = {code: None for code in codes}
    diagnostics: dict[str, Any] = {
        "chart_db_available": False,
        "stored_bars": 0,
        "latest_stored_epoch": None,
        "live_tail": {"available": False, "ticks": 0, "rejected_spikes": 0},
    }
    latest_stored: int | None = None
    store = chart_store
    owned_store = False
    if store is None:
        store = open_chart_store_readonly(
            chart_db_path if chart_db_path is not None else resolve_chart_db_path()
        )
        owned_store = True
    try:
        if store is not None:
            diagnostics["chart_db_available"] = True
            row = store.execute("SELECT MAX(bar_epoch) FROM minute_bars").fetchone()
            if row is not None and row[0] is not None:
                latest_stored = int(row[0])
            diagnostics["latest_stored_epoch"] = latest_stored
            for code in codes:
                for bar_epoch, values in _minute_rows_from_store(store, code, start):
                    minute_buckets[code][int(bar_epoch)] = values
                    diagnostics["stored_bars"] += 1
                    latest = per_series_latest.get(code)
                    if latest is None or int(bar_epoch) > latest:
                        per_series_latest[code] = int(bar_epoch)
            seed_despiker_from_store(store, local_despiker, codes)
    finally:
        if owned_store and store is not None:
            store.close()
    live_start = start
    per_series_cutoff: dict[str, int | None] = {}
    per_series_start: dict[str, int] = {}
    for code in codes:
        stored_latest = per_series_latest.get(code)
        if stored_latest is None:
            stored_latest = max(minute_buckets.get(code, {}), default=None)
        cutoff = None if stored_latest is None else int(stored_latest) + BAR_SECONDS
        per_series_cutoff[code] = cutoff
        per_series_start[code] = start if cutoff is None else max(start, cutoff)
    if per_series_start:
        live_start = min(per_series_start.values())
    elif latest_stored is not None:
        live_start = max(start, latest_stored + BAR_SECONDS)
    diagnostics["live_start_epoch"] = live_start
    if live_start <= int(float(now_epoch)):
        ticks, live_diagnostics = read_market_store_ticks(
            market_store_path,
            since_epoch=live_start,
            until_epoch=float(now_epoch) + 1.0,
            series_codes=codes,
            per_series_since=per_series_start,
            despiker=local_despiker,
            connection=market_store,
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


def _stored_bounds(
    store: sqlite3.Connection, series_code: str
) -> tuple[int | None, int | None]:
    """(earliest, newest) stored one-minute epochs for one series."""

    try:
        row = store.execute(
            "SELECT MIN(bar_epoch), MAX(bar_epoch) FROM minute_bars "
            "WHERE series_code = ?",
            (_code(series_code),),
        ).fetchone()
    except sqlite3.Error:  # pragma: no cover - a broken store has no history
        return None, None
    if row is None or row[0] is None:
        return None, None
    return int(row[0]), int(row[1])


def _merge_tick_into_bars(
    buckets: dict[int, dict[str, Any]],
    moment: int,
    price: float,
    is_trade: bool,
    side: str,
    timeframe: str,
) -> None:
    """Fold one live tick into the timeframe bucket it belongs to."""

    bucket = bucket_epoch(moment, timeframe)
    entry = buckets.get(bucket)
    if entry is None:
        buckets[bucket] = {
            "t": bucket,
            "o": price,
            "h": price,
            "l": price,
            "c": price,
            "v": 1,
            "trades": 1 if is_trade else 0,
            "buys": 1 if side == "BUY" else 0,
            "sells": 1 if side == "SELL" else 0,
        }
        return
    entry["h"] = max(float(entry["h"]), price)
    entry["l"] = min(float(entry["l"]), price)
    entry["c"] = price
    entry["v"] = int(entry["v"]) + 1
    if is_trade:
        entry["trades"] = int(entry["trades"]) + 1
    if side == "BUY":
        entry["buys"] = int(entry["buys"]) + 1
    elif side == "SELL":
        entry["sells"] = int(entry["sells"]) + 1


def load_series_bars(
    series_codes: Sequence[str],
    *,
    timeframe: str = "5m",
    chart_db_path: Path | str | None = None,
    market_store_path: Path | str | None = None,
    window_start_epoch: float,
    now_epoch: float,
    despiker: CausalTickDespiker | None = None,
    chart_store: sqlite3.Connection | None = None,
    market_store: sqlite3.Connection | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """Load already-aggregated chart bars for ``series_codes`` at ``timeframe``.

    The pre-aggregated ``rollup_bars`` table is used whenever it exists (and is
    kept current by rolling up only the trailing minute rows), so an ``"all"``
    request reads a few hundred rollup rows instead of 200k+ one-minute rows.
    Legacy stores without rollups transparently fall back to ``aggregate_bars``.
    """

    if timeframe not in TIMEFRAME_SECONDS:
        raise ValueError(f"unsupported timeframe: {timeframe!r}")
    codes = list(dict.fromkeys(_code(code) for code in series_codes))
    start = int(float(window_start_epoch))
    local_despiker = despiker if despiker is not None else CausalTickDespiker()
    per_code: dict[str, dict[int, dict[str, Any]]] = {code: {} for code in codes}
    per_series_latest: dict[str, int | None] = {code: None for code in codes}
    diagnostics: dict[str, Any] = {
        "chart_db_available": False,
        "stored_bars": 0,
        "latest_stored_epoch": None,
        "rollup_timeframes": [],
        "live_tail": {"available": False, "ticks": 0, "rejected_spikes": 0},
    }
    used_rollup = False
    store = chart_store
    owned_store = False
    if store is None:
        store = open_chart_store_readonly(
            chart_db_path if chart_db_path is not None else resolve_chart_db_path()
        )
        owned_store = True
    try:
        if store is not None:
            diagnostics["chart_db_available"] = True
            newest: int | None = None
            for code in codes:
                _earliest, latest = _stored_bounds(store, code)
                per_series_latest[code] = latest
                if latest is not None and (newest is None or latest > newest):
                    newest = latest
            diagnostics["latest_stored_epoch"] = newest
            for code in codes:
                buckets = per_code[code]
                if timeframe != "1m" and _rollup_has_series(store, timeframe, code):
                    used_rollup = True
                    aligned = bucket_epoch(start, timeframe) if start > 0 else 0
                    for row in store.execute(_ROLLUP_SELECT, (timeframe, code, aligned)):
                        buckets[int(row[0])] = {
                            "t": int(row[0]),
                            "o": float(row[1]),
                            "h": float(row[2]),
                            "l": float(row[3]),
                            "c": float(row[4]),
                            "v": int(row[5]),
                            "trades": int(row[6]),
                            "buys": int(row[7]),
                            "sells": int(row[8]),
                        }
                    rollup_latest = _rollup_latest_epoch(store, timeframe, code)
                    latest = per_series_latest.get(code)
                    if latest is not None and (
                        rollup_latest is None or latest >= rollup_latest
                    ):
                        # Minutes landed in (or after) the newest rollup bucket:
                        # recompute that bucket only and drop the stale tail.
                        floor = aligned if rollup_latest is None else rollup_latest
                        for bar in aggregate_bars(
                            _minute_rows_from_store(store, code, floor), timeframe
                        ):
                            buckets[int(bar["t"])] = bar
                else:
                    minute_rows = _minute_rows_from_store(store, code, start)
                    for bar in aggregate_bars(minute_rows, timeframe):
                        buckets[int(bar["t"])] = bar
                diagnostics["stored_bars"] += len(buckets)
            seed_despiker_from_store(store, local_despiker, codes)
    finally:
        if owned_store and store is not None:
            store.close()
    if used_rollup:
        diagnostics["rollup_timeframes"] = [timeframe]
    per_series_cutoff: dict[str, int | None] = {}
    per_series_since: dict[str, int] = {}
    for code in codes:
        stored_latest = per_series_latest.get(code)
        if stored_latest is None:
            stored_latest = max(per_code.get(code, {}), default=None)
        cutoff = None if stored_latest is None else int(stored_latest) + BAR_SECONDS
        per_series_cutoff[code] = cutoff
        per_series_since[code] = start if cutoff is None else max(start, cutoff)
    live_start = min(per_series_since.values()) if per_series_since else start
    diagnostics["live_start_epoch"] = live_start
    if live_start <= int(float(now_epoch)):
        ticks, live_diagnostics = read_market_store_ticks(
            market_store_path,
            since_epoch=live_start,
            until_epoch=float(now_epoch) + 1.0,
            series_codes=codes,
            per_series_since=per_series_since,
            despiker=local_despiker,
            connection=market_store,
        )
        diagnostics["live_tail"] = live_diagnostics
        already_stored = 0
        for code, moment, price, is_trade, side in ticks:
            cutoff = per_series_cutoff.get(code)
            if cutoff is not None and int(moment) < cutoff:
                already_stored += 1
                continue
            buckets = per_code.setdefault(code, {})
            _merge_tick_into_bars(
                buckets, int(moment), float(price), is_trade, side, timeframe
            )
        diagnostics["live_tail"]["already_stored_ticks"] = already_stored
    return (
        {
            code: [buckets[key] for key in sorted(buckets)]
            for code, buckets in per_code.items()
        },
        diagnostics,
    )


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


def sma_series(
    values: Sequence[float], period: int = 20
) -> list[float | None]:
    """Simple moving average aligned one-to-one with ``values``."""

    span = max(1, int(period))
    output: list[float | None] = []
    running = 0.0
    for index, value in enumerate(values):
        running += float(value)
        if index >= span:
            running -= float(values[index - span])
        if index < span - 1:
            output.append(None)
            continue
        output.append(round(running / span, 4))
    return output


def vwap_series(
    bars: Sequence[Mapping[str, Any]], timeframe: str
) -> list[float | None]:
    """Volume-weighted average price anchored to each Tehran session.

    Intraday timeframes reset every Tehran midnight; ``1d`` (or wider) bars are
    cumulative across the visible window.
    """

    output: list[float | None] = []
    session: int | None = None
    cumulative_pv = 0.0
    cumulative_volume = 0.0
    for bar in bars:
        moment = int(bar["t"])
        if timeframe != "1d":
            anchor = bucket_epoch(moment, "1d")
            if anchor != session:
                session = anchor
                cumulative_pv = 0.0
                cumulative_volume = 0.0
        typical = (
            float(bar["h"]) + float(bar["l"]) + float(bar["c"])
        ) / 3.0
        weight = max(1.0, float(bar.get("v") or 0.0))
        cumulative_pv += typical * weight
        cumulative_volume += weight
        output.append(
            round(cumulative_pv / cumulative_volume, 2) if cumulative_volume else None
        )
    return output


def rsi_series(
    values: Sequence[float], period: int = 14
) -> list[float | None]:
    """Wilder RSI in ``0..100``; ``None`` until ``period`` changes exist."""

    span = max(1, int(period))
    output: list[float | None] = []
    if not values:
        return output
    gains = 0.0
    losses = 0.0
    average_gain: float | None = None
    average_loss: float | None = None
    for index in range(len(values)):
        if index == 0:
            output.append(None)
            continue
        change = float(values[index]) - float(values[index - 1])
        gain = max(change, 0.0)
        loss = max(-change, 0.0)
        if average_gain is None:
            gains += gain
            losses += loss
            if index < span:
                output.append(None)
                continue
            average_gain = gains / span
            average_loss = losses / span
        else:
            average_gain = (average_gain * (span - 1) + gain) / span
            average_loss = (average_loss * (span - 1) + loss) / span
        if average_loss == 0.0:
            output.append(100.0 if average_gain > 0.0 else 50.0)
            continue
        ratio = average_gain / average_loss
        output.append(round(100.0 - 100.0 / (1.0 + ratio), 2))
    return output


def _ema_unrounded(values: Sequence[float], span: int) -> list[float]:
    alpha = 2.0 / (float(span) + 1.0)
    output: list[float] = []
    current: float | None = None
    for value in values:
        current = (
            float(value)
            if current is None
            else alpha * float(value) + (1.0 - alpha) * current
        )
        output.append(current)
    return output


def macd_series(
    values: Sequence[float],
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> dict[str, list[float | None]]:
    """MACD line, signal line and histogram, aligned with ``values``."""

    if not values:
        return {"line": [], "signal": [], "hist": []}
    fast_ema = _ema_unrounded(values, fast)
    slow_ema = _ema_unrounded(values, slow)
    line = [round(fast_ema[index] - slow_ema[index], 4) for index in range(len(values))]
    signal_line = [
        round(value, 4) for value in _ema_unrounded(line, signal)
    ]
    hist = [round(line[index] - signal_line[index], 4) for index in range(len(line))]
    return {"line": line, "signal": signal_line, "hist": hist}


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


def _overlay_carry_tolerance(overlay_code: str, timeframe: str) -> float:
    """Carry-forward window for one overlay at one chart timeframe.

    A coarse timeframe needs at least two buckets of slack, and ``XAUUSD`` (the
    ounce leg of the parity overlay) is closed for the whole 48h weekend while
    Iranian melted gold trades — so those two overlays get a three-day window.
    """

    tf_sec = TIMEFRAME_SECONDS.get(str(timeframe or "5m").strip().lower(), 300)
    base = float(max(OVERLAY_CARRY_FORWARD_SECONDS, tf_sec * 2))
    if _code(overlay_code) in {XAUUSD, PARITY_ABSHODEH}:
        return max(base, float(XAU_PARITY_CARRY_FORWARD_SECONDS))
    return base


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
        xau_values = carried_values(
            target_times,
            xau_bars,
            tolerance=_overlay_carry_tolerance(XAUUSD, timeframe),
        )
        herat_values = carried_values(
            target_times,
            herat_bars,
            tolerance=_overlay_carry_tolerance(HERAT_PAPER_TOMORROW, timeframe),
        )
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
    tolerance = _overlay_carry_tolerance(overlay_code, timeframe)
    return [
        {"t": moment, "value": None if value is None else round(value, 2)}
        for moment, value in zip(
            target_times, carried_values(target_times, source_bars, tolerance=tolerance)
        )
    ]


def overlay_points_from_bars(
    overlay_code: str,
    bars: Sequence[Mapping[str, Any]],
    bars_by_series: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    timeframe: str = "5m",
) -> list[dict[str, Any]]:
    """Align an already-aggregated overlay series (or the parity) onto ``bars``."""

    target_times = [int(bar["t"]) for bar in bars]
    if overlay_code == PARITY_ABSHODEH:
        xau_values = carried_values(
            target_times,
            bars_by_series.get(XAUUSD) or (),
            tolerance=_overlay_carry_tolerance(XAUUSD, timeframe),
        )
        herat_values = carried_values(
            target_times,
            bars_by_series.get(HERAT_PAPER_TOMORROW) or (),
            tolerance=_overlay_carry_tolerance(HERAT_PAPER_TOMORROW, timeframe),
        )
        points: list[dict[str, Any]] = []
        for moment, xau_value, herat_value in zip(
            target_times, xau_values, herat_values
        ):
            parity = parity_price_toman(xau_value, herat_value)
            points.append(
                {"t": moment, "value": None if parity is None else round(parity, 2)}
            )
        return points
    source_bars = bars_by_series.get(overlay_code) or ()
    tolerance = _overlay_carry_tolerance(overlay_code, timeframe)
    return [
        {"t": moment, "value": None if value is None else round(value, 2)}
        for moment, value in zip(
            target_times, carried_values(target_times, source_bars, tolerance=tolerance)
        )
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


def _forecast_15m_entry(
    origin_t: int, base_price_toman: Any, calibrated_pred_bps: Any
) -> dict[str, Any] | None:
    """One ledger row -> the historical 15-minute forecast point it produced."""

    base_price = _number(base_price_toman)
    pred_bps = _number(calibrated_pred_bps)
    if base_price is None or pred_bps is None or base_price <= 0.0:
        return None
    origin_epoch = int(origin_t)
    return {
        "t": origin_epoch + FORECAST_15M_HORIZON_SECONDS,
        "origin_t": origin_epoch,
        "origin_fa_time": tehran_datetime_fields(
            datetime.fromtimestamp(origin_epoch, tz=timezone.utc)
        )["fa_time"],
        "pred_price": int(round(base_price * math.exp(pred_bps / 10_000.0))),
        "base_price": int(round(base_price)),
        "pred_bps": round(pred_bps, 2),
    }


def _align_forecast_15m_entry(
    closes_t: Sequence[int],
    bars: Sequence[Mapping[str, Any]],
    entry: Mapping[str, Any],
    tf_sec: int,
    best: dict[int, tuple[int, Mapping[str, Any]]],
) -> None:
    """Bisect one matured forecast onto AT MOST ONE chart bar."""

    target = int(entry["t"])
    if tf_sec <= 300:
        # Intraday charts map a bare ``target_epoch`` to the single bar whose
        # close sits closest to it (``tol`` absorbs a missing minute).  Mapping
        # more than one bar would paint a fake flat five-minute plateau.
        tol = max(tf_sec, 240)
        position = bisect_left(closes_t, target)
        chosen: int | None = None
        chosen_gap = 0
        for index in (position - 1, position):
            if index < 0 or index >= len(closes_t):
                continue
            gap = abs(closes_t[index] - target)
            if gap > tol:
                continue
            if chosen is None or gap < chosen_gap:
                chosen = index
                chosen_gap = gap
        if chosen is None:
            return
        existing = best.get(chosen)
        if existing is not None:
            existing_gap, existing_entry = existing
            if chosen_gap > existing_gap:
                return
            if chosen_gap == existing_gap and int(entry["origin_t"]) < int(
                existing_entry["origin_t"]
            ):
                return
        best[chosen] = (chosen_gap, entry)
        return
    # ``15m`` and coarser: the target closes at the *end* of its bucket, so the
    # containing bar is the first bar whose close is at or after the target.
    index = bisect_left(closes_t, target)
    if index >= len(closes_t):
        return
    if not int(bars[index]["t"]) < target <= closes_t[index]:
        return
    existing = best.get(index)
    if existing is not None and int(entry["origin_t"]) <= int(existing[1]["origin_t"]):
        return
    best[index] = (0, entry)


def load_forecast_15m_history(
    bars: Sequence[Mapping[str, Any]],
    timeframe: str,
    *,
    series_code: str = ABSHODEH_PAPER_TOMORROW,
    calibration_ledger_path: Path | str | None = None,
    ledger_connection: sqlite3.Connection | None = None,
) -> list[dict[str, Any] | None]:
    """Align every matured 15-minute ledger prediction onto its closing bar.

    The live online-calibration ledger records a prediction at
    ``bar_end_epoch`` (the origin, e.g. ``11:00``) for ``origin + 900s``
    (``11:15``).  Once the chart holds the candle that closed at ``11:15``, the
    prediction must be drawn *beside that candle* so the operator can audit
    predicted-vs-actual price, direction and error without leaving the chart.

    Every list index mirrors ``bars`` exactly; unmapped bars stay ``None`` so the
    payload never invents a forecast where the model published none.
    """

    if not bars or _code(series_code) != ABSHODEH_PAPER_TOMORROW:
        return []
    tf_sec = TIMEFRAME_SECONDS.get(str(timeframe or "5m").strip().lower(), 300)
    connection = ledger_connection
    owned = connection is None
    if owned:
        connection = open_calibration_ledger_readonly(calibration_ledger_path)
    entries: list[dict[str, Any]] = []
    try:
        if connection is None:
            return []
        first_t = int(bars[0]["t"])
        last_t = int(bars[-1]["t"])
        rows = connection.execute(
            "SELECT bar_end_epoch, base_price_toman, calibrated_pred_bps "
            "FROM private_gold_prediction_ledger "
            "WHERE horizon = '15m' AND bar_end_epoch BETWEEN ? AND ? "
            "ORDER BY bar_end_epoch ASC",
            (
                first_t - FORECAST_15M_HORIZON_SECONDS - tf_sec,
                last_t + tf_sec,
            ),
        ).fetchall()
        for row in rows:
            entry = _forecast_15m_entry(int(row[0]), row[1], row[2])
            if entry is not None:
                entries.append(entry)
    except (sqlite3.Error, TypeError, ValueError):
        return []
    finally:
        if owned:
            _chrono_safe_close(connection)
    if not entries:
        return []
    closes_t = [int(bar["t"]) + tf_sec for bar in bars]
    # A target that closes *after* the newest chart bar is a forward forecast
    # (``forecast_points``), never a historical marker beside a real candle.
    limit = closes_t[-1]
    best: dict[int, tuple[int, Mapping[str, Any]]] = {}
    for entry in entries:
        if int(entry["t"]) > limit:
            continue
        _align_forecast_15m_entry(closes_t, bars, entry, tf_sec, best)
    if not best:
        return []
    aligned: list[dict[str, Any] | None] = [None] * len(bars)
    for index, (_gap, entry) in best.items():
        aligned[index] = dict(entry)
    if all(item is None for item in aligned):
        return []
    return aligned


def effective_timeframe(
    timeframe: str,
    range_code: str,
    max_bars: int,
    *,
    actual_span_seconds: float | None = None,
) -> str:
    """Upgrade the timeframe until the payload stays under ``max_bars``.

    ``"all"`` is open-ended: it uses the *real* archive span (floored at
    ``ALL_RANGE_FLOOR_SECONDS``) to pick a timeframe, so the payload is bounded
    without ever dropping the oldest stored bars.
    """

    if range_code == "all":
        range_seconds = max(
            int(ALL_RANGE_FLOOR_SECONDS), int(actual_span_seconds or 0)
        )
    else:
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


def _needed_series(code: str, overlay: str | None) -> list[str]:
    """Every stored series a single document needs to be drawn."""

    needed: list[str] = [code]
    if overlay is not None and overlay != code:
        if overlay == PARITY_ABSHODEH:
            needed.extend([XAUUSD, HERAT_PAPER_TOMORROW])
        else:
            needed.append(overlay)
    return needed


def _series_span_seconds(
    store: sqlite3.Connection, series_code: str, now_epoch: float
) -> float | None:
    """Real stored lookback for one series, used to size an ``"all"`` request."""

    earliest, _latest = _stored_bounds(store, series_code)
    if earliest is None:
        return None
    return max(0.0, float(now_epoch) - float(earliest))


def _chart_document(
    *,
    code: str,
    overlay: str | None,
    requested_timeframe: str,
    effective: str,
    range_key: str,
    range_seconds: int,
    window_start: float,
    bars_by_code: Mapping[str, Sequence[Mapping[str, Any]]],
    diagnostics: Mapping[str, Any],
    moment_now: datetime,
    cap: int,
    gold_intel: Mapping[str, Any] | None,
    calibration_ledger_path: Path | str | None = None,
    ledger_connection: sqlite3.Connection | None = None,
    forecast_15m_history: Sequence[Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Assemble one Chart Studio document from already-aggregated bars."""

    spec = CHART_SERIES_SPECS[code]
    bars = list(bars_by_code.get(code) or ())
    if len(bars) > cap:
        bars = bars[-cap:]
    payload = [bar_payload(bar, effective) for bar in bars]
    closes = [float(bar["c"]) for bar in bars]
    bb_upper, bb_lower = bollinger_bands(closes)
    overlay_series: list[dict[str, Any]] = []
    if overlay is not None:
        overlay_series = overlay_points_from_bars(
            overlay, bars, bars_by_code, timeframe=effective
        )
    if forecast_15m_history is None:
        forecast_15m_history = load_forecast_15m_history(
            bars,
            effective,
            series_code=code,
            calibration_ledger_path=calibration_ledger_path,
            ledger_connection=ledger_connection,
        )
    last_bar_epoch = int(bars[-1]["t"]) if bars else None
    if range_key == "all":
        span_seconds = (
            max(0, int(bars[-1]["t"]) - int(bars[0]["t"])) if bars else 0
        )
        start_utc = (
            iso_utc(datetime.fromtimestamp(int(bars[0]["t"]), tz=timezone.utc))
            if bars
            else iso_utc(datetime.fromtimestamp(window_start, tz=timezone.utc))
        )
    else:
        span_seconds = int(range_seconds)
        start_utc = iso_utc(datetime.fromtimestamp(window_start, tz=timezone.utc))
    return {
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
            "start_utc": start_utc,
            "end_utc": iso_utc(moment_now),
            "seconds": span_seconds,
            "archive_days": (
                round(span_seconds / 86_400.0, 1) if span_seconds > 0 else 0.0
            ),
            "is_full_archive": bool(range_key == "all"),
        },
        "bars": payload,
        "ema20": ema_series(closes, 20),
        "ema50": ema_series(closes, 50),
        "ema200": ema_series(closes, 200),
        "sma20": sma_series(closes, 20),
        "vwap": vwap_series(bars, effective),
        "rsi14": rsi_series(closes, 14),
        "macd": macd_series(closes),
        "bb_upper": bb_upper,
        "bb_lower": bb_lower,
        "overlay": overlay_series,
        "forecast_points": forecast_points(code, last_bar_epoch, gold_intel),
        "forecast_15m_history": list(forecast_15m_history or []),
        "summary": _summary(bars, payload),
        "diagnostics": dict(diagnostics),
        "options": {
            "timeframes": list(TIMEFRAME_ORDER),
            "ranges": list(RANGE_SECONDS),
            "overlays": list(OVERLAY_CODES),
            "max_bars": cap,
        },
    }

def query_chart_bundle(
    requests: Sequence[tuple[str, str, str | None]],
    *,
    timeframe: str = "5m",
    range_code: str = "3d",
    max_bars: int = MAX_BARS_DEFAULT,
    chart_db_path: Path | str | None = None,
    market_store_path: Path | str | None = None,
    gold_intel: Mapping[str, Any] | None = None,
    now_utc: datetime | None = None,
    calibration_ledger_path: Path | str | None = None,
) -> dict[str, dict[str, Any]]:
    """Build several chart documents from ONE chart-store and ONE hot-store read.

    ``requests`` is a sequence of ``(key, series_code, overlay_code)`` tuples.
    Every unique series is loaded exactly once, so a ``compare`` page (melted
    gold + Herat + parity + tether + ounce) no longer scans SQLite three times.
    """

    requested_timeframe = str(timeframe or "5m").strip().lower()
    if requested_timeframe not in TIMEFRAME_SECONDS:
        raise ValueError(f"unsupported timeframe: {timeframe!r}")
    range_key = str(range_code or "3d").strip().lower()
    if range_key not in RANGE_SECONDS:
        raise ValueError(f"unsupported range: {range_code!r}")
    cap = max(10, int(max_bars))
    moment_now = utc_datetime(now_utc or datetime.now(timezone.utc))
    now_epoch = moment_now.timestamp()
    range_seconds = RANGE_SECONDS[range_key]
    window_start = 0.0 if range_key == "all" else now_epoch - float(range_seconds)
    normalized: list[tuple[str, str, str | None]] = []
    for entry in requests:
        values = list(entry)
        while len(values) < 3:
            values.append(None)
        key, series_code, overlay_code = values[0], values[1], values[2]
        code = _code(series_code)
        spec = CHART_SERIES_SPECS.get(code)
        if spec is None or spec["synthetic"]:
            raise ValueError(f"unknown chart series: {series_code!r}")
        overlay = _normalize_overlay(overlay_code)
        if overlay == code:
            overlay = None
        normalized.append((str(key), code, overlay))
    resolved_chart_db = (
        chart_db_path if chart_db_path is not None else resolve_chart_db_path()
    )
    chart_store = open_chart_store_readonly(resolved_chart_db)
    market_store = open_market_store_readonly(market_store_path)
    ledger_connection: sqlite3.Connection | None = None
    if any(code == ABSHODEH_PAPER_TOMORROW for _key, code, _overlay in normalized):
        ledger_connection = open_calibration_ledger_readonly(calibration_ledger_path)
    try:
        effective_by_code: dict[str, str] = {}
        for _key, code, _overlay in normalized:
            if code in effective_by_code:
                continue
            span: float | None = None
            if range_key == "all" and chart_store is not None:
                span = _series_span_seconds(chart_store, code, now_epoch)
            effective_by_code[code] = effective_timeframe(
                requested_timeframe, range_key, cap, actual_span_seconds=span
            )
        groups: dict[str, set[str]] = {}
        for _key, code, overlay in normalized:
            bucket = groups.setdefault(effective_by_code[code], set())
            bucket.update(_needed_series(code, overlay))
        frames: dict[str, tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]] = {}
        for group_timeframe, codes in groups.items():
            frames[group_timeframe] = load_series_bars(
                sorted(codes),
                timeframe=group_timeframe,
                chart_db_path=resolved_chart_db,
                market_store_path=market_store_path,
                window_start_epoch=window_start,
                now_epoch=now_epoch,
                chart_store=chart_store,
                market_store=market_store,
            )
        documents: dict[str, dict[str, Any]] = {}
        for key, code, overlay in normalized:
            effective = effective_by_code[code]
            bars_by_code, diagnostics = frames[effective]
            documents[key] = _chart_document(
                code=code,
                overlay=overlay,
                requested_timeframe=requested_timeframe,
                effective=effective,
                range_key=range_key,
                range_seconds=range_seconds,
                window_start=window_start,
                bars_by_code=bars_by_code,
                diagnostics=diagnostics,
                moment_now=moment_now,
                cap=cap,
                gold_intel=gold_intel,
                calibration_ledger_path=calibration_ledger_path,
                ledger_connection=ledger_connection,
            )
        return documents
    finally:
        if ledger_connection is not None:
            ledger_connection.close()
        if chart_store is not None:
            chart_store.close()
        if market_store is not None:
            market_store.close()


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
    calibration_ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Return one causal OHLCV chart document for the Chart Studio.

    The document carries Jalali-stamped bars, EMA20/50/200, SMA20, session VWAP,
    RSI14, MACD, Bollinger bands, an optional cross-market overlay, the model
    forecast trajectory and a summary.  History comes from the canonical
    one-minute store (read through the pre-aggregated ``rollup_bars`` table) and
    the live tail is merged from ``market-store.sqlite`` on every call, so a
    chart never waits for the next backfill to show the current price.
    """

    documents = query_chart_bundle(
        [("main", series_code, overlay_code)],
        timeframe=timeframe,
        range_code=range_code,
        max_bars=max_bars,
        chart_db_path=chart_db_path,
        market_store_path=market_store_path,
        gold_intel=gold_intel,
        now_utc=now_utc,
        calibration_ledger_path=calibration_ledger_path,
    )
    return documents["main"]

