"""Causal historical dataset builder for the isolated Pod V3.2 training run.

Everything in this module is strictly read-only: the 5m OHLCV rollup and the
news/macro SQLite archives are opened with
``sqlite3.connect(f"file:{path}?mode=ro", uri=True)`` and never written.

Labels use exact synchronized bars at ``origin_close_epoch + h * 60`` for
``h in (30, 60, 240)`` with ``close_epoch = bar_epoch + 300`` converted exactly
once.  Features are built only from closed bars at or before the origin close,
so no future bar can leak into a decision.
"""

from __future__ import annotations

import bisect
import math
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

import numpy as np

from core.market_intelligence.pod_v32.clock_calendar import (
    classify_venue_instant,
    jalali_of_gregorian_date,
)
from core.market_intelligence.pod_v32.contracts import compute_official_parity_toman

TEHRAN_TZ = ZoneInfo("Asia/Tehran")

DEFAULT_OHLCV_DB = (
    "/srv/trading-bot/production-data/market-pipeline/snapshots/"
    "herat-abshodeh-ohlcv.sqlite3"
)
DEFAULT_NEWS_DB = (
    "/srv/trading-bot/market-data/research-models/pod-orchestrator/news_intel.sqlite3"
)
DEFAULT_MACRO_DB = (
    "/srv/trading-bot/market-data/research-models/pod-orchestrator/macro_calendar.sqlite3"
)
DEFAULT_PATTERN_V1_DB = (
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/pattern_registry.sqlite3"
)
DEFAULT_PATTERN_V2_DB = (
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab-v2-final/pattern_registry.sqlite3"
)

BAR_SECONDS = 300
ANCHOR_SECONDS = 900
HORIZONS: tuple[int, ...] = (30, 60, 240)
XAU_MAX_CARRY_SECONDS = 3 * 86400
XAU_OPEN_MAX_AGE_SECONDS = 1800
LABEL_PUBLICATION_LAG_SECONDS = 60

SERIES_CODES: tuple[str, ...] = (
    "ABSHODEH_PAPER_TOMORROW",
    "ABSHODEH_PHYSICAL_TOMORROW",
    "ABSHODEH_SWIM_TOMORROW",
    "ABSHODEH_PAPER_TODAY",
    "HERAT_PAPER_TOMORROW",
    "HERAT_CASH",
    "HERAT_PAPER_TODAY",
    "HERAT_TRADES",
    "XAUUSD",
    "USDT_IRT",
)

FEATURE_BLOCKS: Mapping[str, tuple[str, ...]] = {
    "xau_tech": (
        "xau_r5_bps",
        "xau_r15_bps",
        "xau_r30_bps",
        "xau_r60_bps",
        "xau_r240_bps",
        "xau_rsi14",
        "xau_atr14_ratio",
        "xau_pos_60m",
        "xau_pos_240m",
        "xau_pos_24h",
        "xau_ema_ratio",
        "xau_vol_60m",
        "xau_vol_240m",
        "xau_is_open",
        "xau_london_ny_overlap",
        "xau_carry_age_sec_log",
    ),
    "herat_tech": (
        "herat_r5_bps",
        "herat_r15_bps",
        "herat_r30_bps",
        "herat_r60_bps",
        "herat_r240_bps",
        "herat_rsi14",
        "herat_pos_60m",
        "herat_pos_240m",
        "herat_pos_1d",
        "herat_vol_60m",
        "herat_vol_240m",
        "herat_post_gap_bps",
        "herat_minutes_since_open",
    ),
    "herat_patterns": (
        "herat_trades_imb_15m",
        "herat_trades_imb_60m",
        "herat_trades_imb_240m",
        "herat_carry_tmr_cash_bps",
        "herat_carry_tmr_cash_excess_bps",
        "herat_carry_tmr_today_bps",
        "herat_carry_tmr_today_excess_bps",
        "usdt_herat_catchup_5m_bps",
        "usdt_herat_catchup_15m_bps",
        "usdt_herat_catchup_60m_bps",
        "usdt_herat_basis_bps",
        "usdt_herat_valid",
    ),
    "abs_tech": (
        "abs_r5_bps",
        "abs_r15_bps",
        "abs_r30_bps",
        "abs_r60_bps",
        "abs_r240_bps",
        "abs_bubble_z_288",
        "abs_bubble_z_1440",
        "abs_bubble_vel_15m",
        "abs_bubble_vel_60m",
        "abs_rsi14",
        "abs_pos_60m",
        "abs_pos_240m",
        "abs_bubble_vol_60m",
        "abs_bubble_vol_240m",
        "abs_spread_phys_tmr_bps",
        "abs_spread_swim_bps",
        "abs_spread_tdy_bps",
        "abs_rollup_imb_15m",
        "abs_rollup_imb_60m",
    ),
    "news_features": (
        "news_xau_direction",
        "news_fx_direction",
        "news_abs_direction",
        "news_impact",
        "news_volatility_risk",
        "news_count_60m",
        "news_count_240m",
        "macro_surprise",
        "macro_upcoming_120m",
        "macro_just_released_30m",
    ),
    "time_context": (
        "tehran_hour",
        "tehran_minute",
        "jalali_weekday",
        "bubble_regime_low",
        "bubble_regime_neutral",
        "bubble_regime_high",
        "is_xau_open",
    ),
}



def _read_only(path: str | Path) -> sqlite3.Connection:
    target = Path(path)
    if not target.exists():
        raise FileNotFoundError(f"read-only sqlite archive not found: {target}")
    return sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=5.0)


@dataclass(frozen=True)
class OhlcvSeries:
    """One 5m series aligned on exact close epochs (``bar_epoch + 300``)."""

    code: str
    close_epochs: np.ndarray
    close: np.ndarray
    high: np.ndarray
    low: np.ndarray
    buy_count: np.ndarray
    sell_count: np.ndarray

    def exact(self, epoch: int) -> int | None:
        position = int(np.searchsorted(self.close_epochs, int(epoch), side="left"))
        if position < len(self.close_epochs) and int(self.close_epochs[position]) == int(epoch):
            return position
        return None

    def last_at_or_before(self, epoch: int) -> int | None:
        position = int(np.searchsorted(self.close_epochs, int(epoch), side="right")) - 1
        return position if position >= 0 else None

    def value_at_or_before(self, epoch: int) -> tuple[float, int] | None:
        position = self.last_at_or_before(epoch)
        if position is None:
            return None
        return float(self.close[position]), int(self.close_epochs[position])


@dataclass(frozen=True)
class OhlcvGrid:
    series: Mapping[str, OhlcvSeries]
    source_path: str = ""

    def get(self, code: str) -> OhlcvSeries:
        try:
            return self.series[code]
        except KeyError as exc:  # pragma: no cover - guarded by callers
            raise KeyError(f"series {code!r} was not loaded") from exc


def load_ohlcv_grid(path: str | Path = DEFAULT_OHLCV_DB) -> OhlcvGrid:
    """Load every configured 5m series read-only, converting ``close_epoch`` once."""

    connection = _read_only(path)
    try:
        loaded: dict[str, OhlcvSeries] = {}
        for code in SERIES_CODES:
            rows = connection.execute(
                "SELECT bar_epoch, close, high, low, buy_count, sell_count "
                "FROM rollup_bars WHERE timeframe = '5m' AND series_code = ? "
                "ORDER BY bar_epoch",
                (code,),
            ).fetchall()
            if not rows:
                loaded[code] = OhlcvSeries(
                    code=code,
                    close_epochs=np.zeros(0, dtype=np.int64),
                    close=np.zeros(0, dtype=np.float64),
                    high=np.zeros(0, dtype=np.float64),
                    low=np.zeros(0, dtype=np.float64),
                    buy_count=np.zeros(0, dtype=np.int64),
                    sell_count=np.zeros(0, dtype=np.int64),
                )
                continue
            array = np.asarray(rows, dtype=np.float64)
            loaded[code] = OhlcvSeries(
                code=code,
                close_epochs=(array[:, 0].astype(np.int64) + BAR_SECONDS),
                close=array[:, 1],
                high=array[:, 2],
                low=array[:, 3],
                buy_count=array[:, 4].astype(np.int64),
                sell_count=array[:, 5].astype(np.int64),
            )
        return OhlcvGrid(series=loaded, source_path=str(path))
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Causal numeric helpers (operate on already-closed arrays)
# ---------------------------------------------------------------------------
def _return_bps(series: OhlcvSeries, index: int, minutes: int) -> float:
    close_ep = int(series.close_epochs[index])
    target = close_ep - minutes * 60
    position = int(np.searchsorted(series.close_epochs, target, side="right")) - 1
    if position < 0:
        return 0.0
    max_gap_seconds = max(int(minutes) * 60 + 900, 1800)
    if close_ep - int(series.close_epochs[position]) > max_gap_seconds:
        return 0.0
    start = float(series.close[position])
    end = float(series.close[index])
    if start <= 0.0 or end <= 0.0:
        return 0.0
    return 10000.0 * math.log(end / start)


def _rsi(series: OhlcvSeries, index: int, period: int = 14) -> float:
    start = max(0, index - period)
    window = series.close[start : index + 1]
    if len(window) < 3:
        return 50.0
    diffs = np.diff(window)
    gains = float(np.mean(np.clip(diffs, 0.0, None)))
    losses = float(np.mean(np.clip(-diffs, 0.0, None)))
    if losses <= 0.0:
        return 100.0 if gains > 0.0 else 50.0
    rs = gains / losses
    return 100.0 - 100.0 / (1.0 + rs)


def _range_position(series: OhlcvSeries, index: int, bars: int) -> float:
    start = max(0, index - bars + 1)
    window = series.close[start : index + 1]
    low = float(np.min(window))
    high = float(np.max(window))
    if high - low <= 1e-12:
        return 0.0
    return 2.0 * (float(series.close[index]) - low) / (high - low) - 1.0


def _realized_vol(series: OhlcvSeries, index: int, bars: int) -> float:
    start = max(1, index - bars + 1)
    window = series.close[start - 1 : index + 1]
    if len(window) < 3:
        return 0.0
    returns = np.diff(np.log(np.clip(window, 1e-9, None))) * 10000.0
    return float(np.std(returns, ddof=0))


def _ema_ratio(series: OhlcvSeries, index: int, fast: int = 12, slow: int = 48) -> float:
    start = max(0, index - slow * 3)
    window = series.close[start : index + 1]
    if len(window) < slow:
        return 1.0
    fast_ema = float(window[-fast:].mean())
    slow_ema = float(window[-slow:].mean())
    if slow_ema <= 0.0:
        return 1.0
    return fast_ema / slow_ema


def _atr_ratio(series: OhlcvSeries, index: int, period: int = 14) -> float:
    start = max(1, index - period)
    highs = series.high[start : index + 1]
    lows = series.low[start : index + 1]
    closes = series.close[start - 1 : index]
    if len(highs) < 2 or len(closes) != len(highs):
        return 0.0
    true_range = np.maximum(
        highs - lows,
        np.maximum(np.abs(highs - closes), np.abs(lows - closes)),
    )
    close = float(series.close[index])
    if close <= 0.0:
        return 0.0
    return float(np.mean(true_range)) / close


def _is_london_ny_overlap(epoch: int) -> bool:
    utc_hour = datetime.utcfromtimestamp(int(epoch)).hour
    return 12 <= utc_hour < 16


def _is_xau_fresh_at_epoch(epoch: int, bar_epoch: int) -> bool:
    """``P1-04``: XAU carry freshness depends on whether the venue is open.

    While XAU is trading a bar older than ``XAU_OPEN_MAX_AGE_SECONDS`` is stale
    and must not be used; while it is closed (weekend/holiday) the multi-day
    carry window applies instead.
    """

    age = int(epoch) - int(bar_epoch)
    if age < 0:
        return False
    if classify_venue_instant("XAU", int(epoch)).is_open:
        return age <= XAU_OPEN_MAX_AGE_SECONDS
    return age <= XAU_MAX_CARRY_SECONDS


def _jalali_weekday(epoch: int) -> int:
    moment = datetime.fromtimestamp(int(epoch), TEHRAN_TZ)
    # Persian week starts on Saturday; ``date.weekday()`` is Monday == 0.
    return (moment.weekday() + 2) % 7

# ---------------------------------------------------------------------------
# News / macro causal lookup
# ---------------------------------------------------------------------------
_DIRECTION_SIGN = {
    "BULLISH": 1.0,
    "UP": 1.0,
    "BEARISH": -1.0,
    "DOWN": -1.0,
    "NEUTRAL": 0.0,
    "MIXED": 0.0,
    "": 0.0,
}


@dataclass(frozen=True)
class NewsArchive:
    published: np.ndarray
    analyzed: np.ndarray
    xau_direction: np.ndarray
    fx_direction: np.ndarray
    abs_direction: np.ndarray
    impact: np.ndarray
    volatility: np.ndarray

    def features(self, cutoff: int) -> tuple[float, ...]:
        usable = (self.published <= cutoff) & (self.analyzed <= cutoff)
        if not bool(usable.any()):
            return (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        analyzed = self.analyzed[usable]
        order = np.argsort(analyzed)
        xau = self.xau_direction[usable][order]
        fx = self.fx_direction[usable][order]
        abs_direction = self.abs_direction[usable][order]
        impact = self.impact[usable][order]
        volatility = self.volatility[usable][order]
        analyzed = analyzed[order]
        count_60 = float(np.sum((cutoff - analyzed >= 0) & (cutoff - analyzed <= 3600)))
        count_240 = float(np.sum((cutoff - analyzed >= 0) & (cutoff - analyzed <= 14400)))
        recent = (cutoff - analyzed >= 0) & (cutoff - analyzed <= 14400)
        if not bool(recent.any()):
            return (0.0, 0.0, 0.0, 0.0, 0.0, count_60, count_240)
        return (
            float(np.mean(xau[recent])),
            float(np.mean(fx[recent])),
            float(np.mean(abs_direction[recent])),
            float(np.mean(impact[recent])),
            float(np.mean(volatility[recent])),
            count_60,
            count_240,
        )


@dataclass(frozen=True)
class MacroArchive:
    event_epoch: np.ndarray
    surprise_z: np.ndarray
    actual_epoch: np.ndarray
    forecast_updated: np.ndarray

    def features(self, cutoff: int) -> tuple[float, float, float]:
        forecast_known = self.forecast_updated <= cutoff
        actual_known = (self.actual_epoch > 0) & (self.actual_epoch <= cutoff)
        upcoming = (
            forecast_known
            & (self.event_epoch >= cutoff)
            & (self.event_epoch <= cutoff + 14400)
        )
        just_released = (
            actual_known
            & (self.event_epoch >= cutoff - 1800)
            & (self.event_epoch <= cutoff)
        )
        surprise = 0.0
        if bool(just_released.any()):
            surprise = float(np.mean(self.surprise_z[just_released]))
        return (surprise, float(np.sum(upcoming)), float(np.sum(just_released)))


def load_news_archive(path: str | Path = DEFAULT_NEWS_DB) -> NewsArchive:
    connection = _read_only(path)
    try:
        rows = connection.execute(
            "SELECT c.published_epoch, a.analyzed_epoch, a.xau_direction, "
            "a.iran_fx_direction, a.abshodeh_direction, a.impact_magnitude, "
            "a.volatility_risk FROM news_analyses a "
            "JOIN news_clusters c ON c.cluster_id = a.cluster_id "
            "ORDER BY a.analyzed_epoch"
        ).fetchall()
    finally:
        connection.close()
    columns: list[list[float]] = [[] for _ in range(7)]
    for row in rows:
        columns[0].append(float(row[0]))
        columns[1].append(float(row[1]))
        for offset, value in ((2, row[2]), (3, row[3]), (4, row[4])):
            columns[offset].append(_DIRECTION_SIGN.get(str(value).upper(), 0.0))
        columns[5].append(float(row[5] or 0.0))
        columns[6].append(float(row[6] or 0.0))
    arrays = [np.asarray(values, dtype=np.float64) for values in columns]
    return NewsArchive(*arrays)


def load_macro_archive(path: str | Path = DEFAULT_MACRO_DB) -> MacroArchive:
    connection = _read_only(path)
    try:
        rows = connection.execute(
            "SELECT event_epoch, initial_surprise_z, surprise_z, "
            "initial_actual_epoch, forecast_updated_epoch "
            "FROM macro_calendar_events"
        ).fetchall()
    finally:
        connection.close()
    event_epoch: list[float] = []
    surprise: list[float] = []
    actual_epoch: list[float] = []
    forecast_updated: list[float] = []
    for row in rows:
        event_epoch.append(float(row[0] or 0.0))
        # Exact causal release: zero initial surprise is genuine 0.0, never fall
        # back to post-revision surprise_z which leaks future macro edits.
        surprise.append(float(row[1]) if row[1] is not None else 0.0)
        actual_epoch.append(float(row[3] or 0.0))
        forecast_updated.append(float(row[4] or 0.0))
    return MacroArchive(
        event_epoch=np.asarray(event_epoch, dtype=np.float64),
        surprise_z=np.asarray(surprise, dtype=np.float64),
        actual_epoch=np.asarray(actual_epoch, dtype=np.float64),
        forecast_updated=np.asarray(forecast_updated, dtype=np.float64),
    )

# ---------------------------------------------------------------------------
# Origin-time feature blocks (strictly ``<= origin_close_epoch``)
# ---------------------------------------------------------------------------
def _fresh_value(
    series: OhlcvSeries, epoch: int, max_age: int = 1800
) -> tuple[float, int] | None:
    pair = series.value_at_or_before(epoch)
    if pair is None:
        return None
    value, bar_epoch = pair
    if int(epoch) - bar_epoch > max_age:
        return None
    return value, bar_epoch


def _carry_bps(series_a: OhlcvSeries, series_b: OhlcvSeries, epoch: int) -> float:
    a = _fresh_value(series_a, epoch)
    b = _fresh_value(series_b, epoch)
    if a is None or b is None or a[0] <= 0.0 or b[0] <= 0.0:
        return 0.0
    return 10000.0 * math.log(a[0] / b[0])


def _rolling_median_carry(
    series_a: OhlcvSeries,
    series_b: OhlcvSeries,
    epoch: int,
    days: int = 10,
) -> float:
    """Causal 10-day rolling median of a synthetic carry series."""

    window_start = int(epoch) - days * 86400
    left = int(np.searchsorted(series_a.close_epochs, window_start, side="left"))
    right = int(np.searchsorted(series_a.close_epochs, int(epoch), side="right"))
    if right - left < 12:
        return 0.0
    values: list[float] = []
    for index in range(left, right):
        stamp = int(series_a.close_epochs[index])
        price_a = float(series_a.close[index])
        b_index = series_b.last_at_or_before(stamp)
        if b_index is None or stamp - int(series_b.close_epochs[b_index]) > 1800:
            continue
        price_b = float(series_b.close[b_index])
        if price_a > 0.0 and price_b > 0.0:
            values.append(10000.0 * math.log(price_a / price_b))
    if len(values) < 12:
        return 0.0
    return float(np.median(np.asarray(values, dtype=np.float64)))


def _trade_imbalance(series: OhlcvSeries, epoch: int, bars: int) -> float:
    index = series.last_at_or_before(epoch)
    if index is None:
        return 0.0
    start = max(0, index - bars + 1)
    buy = float(np.sum(series.buy_count[start : index + 1]))
    sell = float(np.sum(series.sell_count[start : index + 1]))
    total = buy + sell
    return (buy - sell) / total if total > 0.0 else 0.0


def _xau_block(grid: OhlcvGrid, epoch: int) -> tuple[np.ndarray, bool]:
    series = grid.get("XAUUSD")
    names = FEATURE_BLOCKS["xau_tech"]
    instant = classify_venue_instant("XAU", int(epoch))
    index = series.last_at_or_before(epoch)
    values = np.zeros(len(names), dtype=np.float64)
    values[names.index("xau_is_open")] = 1.0 if instant.is_open else 0.0
    if index is None:
        return values, instant.is_open
    carry_age = max(0, int(epoch) - int(series.close_epochs[index]))
    values[names.index("xau_carry_age_sec_log")] = math.log1p(carry_age)
    if not instant.is_open:
        return values, instant.is_open
    # ``P1-04``: an *open* XAU venue must never be fed a stale carry price.
    if carry_age > XAU_OPEN_MAX_AGE_SECONDS:
        return values, instant.is_open
    values[names.index("xau_r5_bps")] = _return_bps(series, index, 5)
    values[names.index("xau_r15_bps")] = _return_bps(series, index, 15)
    values[names.index("xau_r30_bps")] = _return_bps(series, index, 30)
    values[names.index("xau_r60_bps")] = _return_bps(series, index, 60)
    values[names.index("xau_r240_bps")] = _return_bps(series, index, 240)
    values[names.index("xau_rsi14")] = _rsi(series, index)
    values[names.index("xau_atr14_ratio")] = _atr_ratio(series, index)
    values[names.index("xau_pos_60m")] = _range_position(series, index, 12)
    values[names.index("xau_pos_240m")] = _range_position(series, index, 48)
    values[names.index("xau_pos_24h")] = _range_position(series, index, 288)
    values[names.index("xau_ema_ratio")] = _ema_ratio(series, index)
    values[names.index("xau_vol_60m")] = _realized_vol(series, index, 12)
    values[names.index("xau_vol_240m")] = _realized_vol(series, index, 48)
    values[names.index("xau_london_ny_overlap")] = (
        1.0 if _is_london_ny_overlap(epoch) else 0.0
    )
    return values, instant.is_open


def _herat_blocks(
    grid: OhlcvGrid, epoch: int, carry_cache: _CarryCache | None = None
) -> tuple[np.ndarray, np.ndarray]:
    tech_names = FEATURE_BLOCKS["herat_tech"]
    pattern_names = FEATURE_BLOCKS["herat_patterns"]
    tech = np.zeros(len(tech_names), dtype=np.float64)
    patterns = np.zeros(len(pattern_names), dtype=np.float64)
    series = grid.get("HERAT_PAPER_TOMORROW")
    index = series.last_at_or_before(epoch)
    if index is None:
        return tech, patterns
    instant = classify_venue_instant("HERAT", int(epoch))
    tech[tech_names.index("herat_r5_bps")] = _return_bps(series, index, 5)
    tech[tech_names.index("herat_r15_bps")] = _return_bps(series, index, 15)
    tech[tech_names.index("herat_r30_bps")] = _return_bps(series, index, 30)
    tech[tech_names.index("herat_r60_bps")] = _return_bps(series, index, 60)
    tech[tech_names.index("herat_r240_bps")] = _return_bps(series, index, 240)
    tech[tech_names.index("herat_rsi14")] = _rsi(series, index)
    tech[tech_names.index("herat_pos_60m")] = _range_position(series, index, 12)
    tech[tech_names.index("herat_pos_240m")] = _range_position(series, index, 48)
    tech[tech_names.index("herat_pos_1d")] = _range_position(series, index, 288)
    tech[tech_names.index("herat_vol_60m")] = _realized_vol(series, index, 12)
    tech[tech_names.index("herat_vol_240m")] = _realized_vol(series, index, 48)
    if index > 0:
        previous = float(series.close[index - 1])
        gap = int(series.close_epochs[index]) - int(series.close_epochs[index - 1])
        current = float(series.close[index])
        if gap > BAR_SECONDS and previous > 0.0 and current > 0.0:
            tech[tech_names.index("herat_post_gap_bps")] = 10000.0 * math.log(
                current / previous
            )
    if instant.session_start_epoch is not None:
        tech[tech_names.index("herat_minutes_since_open")] = (
            float(int(epoch) - int(instant.session_start_epoch)) / 60.0
        )
    trades = grid.get("HERAT_TRADES")
    patterns[pattern_names.index("herat_trades_imb_15m")] = _trade_imbalance(
        trades, epoch, 3
    )
    patterns[pattern_names.index("herat_trades_imb_60m")] = _trade_imbalance(
        trades, epoch, 12
    )
    patterns[pattern_names.index("herat_trades_imb_240m")] = _trade_imbalance(
        trades, epoch, 48
    )
    cash = grid.get("HERAT_CASH")
    today = grid.get("HERAT_PAPER_TODAY")
    carry_cash = _carry_bps(series, cash, epoch)
    carry_today = _carry_bps(series, today, epoch)
    cache = carry_cache or _CarryCache()
    patterns[pattern_names.index("herat_carry_tmr_cash_bps")] = carry_cash
    patterns[pattern_names.index("herat_carry_tmr_cash_excess_bps")] = carry_cash - (
        cache.median_at(series, cash, epoch)
    )
    patterns[pattern_names.index("herat_carry_tmr_today_bps")] = carry_today
    patterns[pattern_names.index("herat_carry_tmr_today_excess_bps")] = carry_today - (
        cache.median_at(series, today, epoch)
    )
    usdt = grid.get("USDT_IRT")
    usdt_value = _fresh_value(usdt, epoch)
    herat_value = _fresh_value(series, epoch)
    if usdt_value is not None and herat_value is not None:
        patterns[pattern_names.index("usdt_herat_valid")] = 1.0
        patterns[pattern_names.index("usdt_herat_basis_bps")] = 10000.0 * math.log(
            usdt_value[0] / herat_value[0]
        )
        for minutes, name in (
            (5, "usdt_herat_catchup_5m_bps"),
            (15, "usdt_herat_catchup_15m_bps"),
            (60, "usdt_herat_catchup_60m_bps"),
        ):
            # ``P1-04``: anchor the lookback at ``epoch - minutes`` and only
            # accept a bar that is at or before it and within 1800s of it.  The
            # previous check compared the *recent* bar age to 1800s, which
            # forced the 60m catch-up to 0.0 for an exact 5m grid.
            target_back = int(epoch) - minutes * 60
            usdt_back = usdt.last_at_or_before(target_back)
            herat_back = series.last_at_or_before(target_back)
            if usdt_back is None or herat_back is None:
                continue
            if not 0 <= target_back - int(usdt.close_epochs[usdt_back]) <= 1800:
                continue
            if not 0 <= target_back - int(series.close_epochs[herat_back]) <= 1800:
                continue
            if usdt.close[usdt_back] <= 0.0 or series.close[herat_back] <= 0.0:
                continue
            usdt_return = 10000.0 * math.log(
                float(usdt.close[usdt.last_at_or_before(epoch)]) / float(usdt.close[usdt_back])
            )
            herat_return = 10000.0 * math.log(
                float(series.close[index]) / float(series.close[herat_back])
            )
            patterns[pattern_names.index(name)] = usdt_return - herat_return
    return tech, patterns


class _BubbleSeriesCache:
    """``P1-03``: true causal bubble series aligned on closed Abshodeh 5m bars.

    At every closed ``ABSHODEH_PAPER_TOMORROW`` bar ``t`` the latest
    ``HERAT_PAPER_TOMORROW`` bar at or before ``t`` (within 1800s) and the latest
    ``XAUUSD`` bar at or before ``t`` (fresh per :func:`_is_xau_fresh_at_epoch`)
    define the official parity; ``bubble_bps = 10000 * ln(abs_close / parity)``.
    Bars that cannot be priced causally stay ``np.nan`` and are skipped.
    """

    def __init__(self) -> None:
        self._signature: tuple[tuple[int, int, int], ...] | None = None
        self._cache: tuple[np.ndarray, np.ndarray] | None = None

    @staticmethod
    def _grid_signature(grid: OhlcvGrid) -> tuple[tuple[int, int, int], ...]:
        signature: list[tuple[int, int, int]] = []
        for code in (
            "ABSHODEH_PAPER_TOMORROW",
            "HERAT_PAPER_TOMORROW",
            "XAUUSD",
        ):
            epochs = grid.get(code).close_epochs
            signature.append(
                (
                    int(len(epochs)),
                    int(epochs[0]) if len(epochs) else 0,
                    int(epochs[-1]) if len(epochs) else 0,
                )
            )
        return tuple(signature)

    def series(self, grid: OhlcvGrid) -> tuple[np.ndarray, np.ndarray]:
        signature = self._grid_signature(grid)
        if self._signature == signature and self._cache is not None:
            return self._cache
        abshodeh = grid.get("ABSHODEH_PAPER_TOMORROW")
        herat = grid.get("HERAT_PAPER_TOMORROW")
        xau = grid.get("XAUUSD")
        epochs = np.asarray(abshodeh.close_epochs, dtype=np.int64)
        bubble = np.full(len(epochs), np.nan, dtype=np.float64)
        for index in range(len(epochs)):
            stamp = int(epochs[index])
            abs_close = float(abshodeh.close[index])
            if abs_close <= 0.0:
                continue
            herat_index = herat.last_at_or_before(stamp)
            if herat_index is None:
                continue
            if not 0 <= stamp - int(herat.close_epochs[herat_index]) <= 1800:
                continue
            xau_index = xau.last_at_or_before(stamp)
            if xau_index is None:
                continue
            if not _is_xau_fresh_at_epoch(stamp, int(xau.close_epochs[xau_index])):
                continue
            herat_close = float(herat.close[herat_index])
            xau_close = float(xau.close[xau_index])
            if herat_close <= 0.0 or xau_close <= 0.0:
                continue
            parity = compute_official_parity_toman(xau_close, herat_close)
            if not math.isfinite(parity) or parity <= 0.0:
                continue
            bubble[index] = 10000.0 * math.log(abs_close / parity)
        self._signature = signature
        self._cache = (epochs, bubble)
        return self._cache


def _abs_block(
    grid: OhlcvGrid, epoch: int, bubble_cache: _BubbleSeriesCache | None = None
) -> np.ndarray:
    names = FEATURE_BLOCKS["abs_tech"]
    values = np.zeros(len(names), dtype=np.float64)
    series = grid.get("ABSHODEH_PAPER_TOMORROW")
    index = series.last_at_or_before(epoch)
    if index is None:
        return values
    values[names.index("abs_r5_bps")] = _return_bps(series, index, 5)
    values[names.index("abs_r15_bps")] = _return_bps(series, index, 15)
    values[names.index("abs_r30_bps")] = _return_bps(series, index, 30)
    values[names.index("abs_r60_bps")] = _return_bps(series, index, 60)
    values[names.index("abs_r240_bps")] = _return_bps(series, index, 240)
    cache = bubble_cache if bubble_cache is not None else _BubbleSeriesCache()
    bubble_epochs, bubble_bps = cache.series(grid)
    current_epoch = int(series.close_epochs[index])
    stop = int(np.searchsorted(bubble_epochs, current_epoch, side="right"))
    current_bubble = float(bubble_bps[stop - 1]) if stop > 0 else float("nan")
    for bars, name in ((288, "abs_bubble_z_288"), (1440, "abs_bubble_z_1440")):
        start = max(0, stop - bars)
        window = bubble_bps[start:stop]
        finite = window[np.isfinite(window)]
        if len(finite) < 12 or not math.isfinite(current_bubble):
            continue
        mean = float(np.mean(finite))
        sigma = float(np.std(finite, ddof=0))
        if sigma > 1e-12:
            values[names.index(name)] = (current_bubble - mean) / sigma

    def _bubble_back(seconds: int) -> float:
        target = int(epoch) - int(seconds)
        position = int(np.searchsorted(bubble_epochs, target, side="right")) - 1
        if position < 0 or position >= stop:
            return float("nan")
        value = float(bubble_bps[position])
        if not math.isfinite(value):
            return float("nan")
        if target - int(bubble_epochs[position]) > int(seconds):
            return float("nan")
        return value

    for seconds, name in ((900, "abs_bubble_vel_15m"), (3600, "abs_bubble_vel_60m")):
        back = _bubble_back(seconds)
        if math.isfinite(current_bubble) and math.isfinite(back):
            values[names.index(name)] = current_bubble - back
    values[names.index("abs_rsi14")] = _rsi(series, index)
    values[names.index("abs_pos_60m")] = _range_position(series, index, 12)
    values[names.index("abs_pos_240m")] = _range_position(series, index, 48)
    for bars, name in (
        (12, "abs_bubble_vol_60m"),
        (48, "abs_bubble_vol_240m"),
    ):
        start = max(0, stop - bars)
        window = bubble_bps[start:stop]
        if len(window) < 2:
            continue
        diffs = np.diff(window)
        diffs = diffs[np.isfinite(diffs)]
        if len(diffs) < 3:
            continue
        values[names.index(name)] = float(np.std(diffs, ddof=0))
    for code, name in (
        ("ABSHODEH_PHYSICAL_TOMORROW", "abs_spread_phys_tmr_bps"),
        ("ABSHODEH_SWIM_TOMORROW", "abs_spread_swim_bps"),
        ("ABSHODEH_PAPER_TODAY", "abs_spread_tdy_bps"),
    ):
        other = grid.get(code)
        other_value = _fresh_value(other, epoch)
        if other_value is not None and other_value[0] > 0.0:
            values[names.index(name)] = 10000.0 * math.log(
                other_value[0] / float(series.close[index])
            )
    values[names.index("abs_rollup_imb_15m")] = _trade_imbalance(series, epoch, 3)
    values[names.index("abs_rollup_imb_60m")] = _trade_imbalance(series, epoch, 12)
    return values


def _time_block(
    epoch: int, is_xau_open: bool, regime_bin: str
) -> np.ndarray:
    names = FEATURE_BLOCKS["time_context"]
    values = np.zeros(len(names), dtype=np.float64)
    moment = datetime.fromtimestamp(int(epoch), TEHRAN_TZ)
    values[names.index("tehran_hour")] = float(moment.hour)
    values[names.index("tehran_minute")] = float(moment.minute)
    values[names.index("jalali_weekday")] = float(_jalali_weekday(epoch))
    values[names.index("bubble_regime_low")] = 1.0 if regime_bin == "LOW" else 0.0
    values[names.index("bubble_regime_neutral")] = (
        1.0 if regime_bin == "NEUTRAL" else 0.0
    )
    values[names.index("bubble_regime_high")] = 1.0 if regime_bin == "HIGH" else 0.0
    values[names.index("is_xau_open")] = 1.0 if is_xau_open else 0.0
    return values


class _CarryCache:
    """Vectorized causal carry median cache per (paper, other) pair."""

    def __init__(self) -> None:
        self._series: dict[tuple[str, str], tuple[np.ndarray, np.ndarray]] = {}

    def _build(
        self, series_a: OhlcvSeries, series_b: OhlcvSeries
    ) -> tuple[np.ndarray, np.ndarray]:
        key = (series_a.code, series_b.code)
        cached = self._series.get(key)
        if cached is not None:
            return cached
        if len(series_a.close_epochs) == 0 or len(series_b.close_epochs) == 0:
            empty = np.zeros(0, dtype=np.float64)
            self._series[key] = (series_a.close_epochs, empty)
            return self._series[key]
        # ``P0-04``: never clip a missing prior bar onto bar 0.  A ``-1`` search
        # position means "no bar at or before this instant" and must be invalid.
        raw_pos = (
            np.searchsorted(series_b.close_epochs, series_a.close_epochs, side="right")
            - 1
        )
        has_prior = raw_pos >= 0
        safe_pos = np.where(has_prior, raw_pos, 0)
        age = series_a.close_epochs - series_b.close_epochs[safe_pos]
        price_a = series_a.close
        price_b = series_b.close[safe_pos]
        carry = np.full(len(series_a.close_epochs), np.nan, dtype=np.float64)
        valid = (
            has_prior
            & (age >= 0)
            & (age <= 1800)
            & (price_a > 0.0)
            & (price_b > 0.0)
        )
        carry[valid] = 10000.0 * np.log(price_a[valid] / price_b[valid])
        self._series[key] = (series_a.close_epochs, carry)
        return self._series[key]

    def median_at(
        self, series_a: OhlcvSeries, series_b: OhlcvSeries, epoch: int, days: int = 10
    ) -> float:
        stamps, carry = self._build(series_a, series_b)
        if len(stamps) == 0:
            return 0.0
        right = int(np.searchsorted(stamps, int(epoch), side="right"))
        left = int(np.searchsorted(stamps, int(epoch) - days * 86400, side="left"))
        window = carry[left:right]
        window = window[np.isfinite(window)]
        if len(window) < 12:
            return 0.0
        return float(np.median(window))


@dataclass(frozen=True)
class AnchorLabel:
    target_close_epoch: int
    target_abshodeh_toman: float
    target_bubble_bps: float
    r_a_bps: float
    r_x_bps: float
    r_h_bps: float
    delta_b_bps: float
    is_xau_open_target: bool


def compute_anchor_label(
    grid: OhlcvGrid, origin_close_epoch: int, horizon_minutes: int
) -> AnchorLabel | None:
    """Exact synchronized signed-lag label; ``None`` if any bar is missing."""

    abshodeh = grid.get("ABSHODEH_PAPER_TOMORROW")
    herat = grid.get("HERAT_PAPER_TOMORROW")
    xau = grid.get("XAUUSD")
    origin_index = abshodeh.exact(origin_close_epoch)
    herat_origin_index = herat.exact(origin_close_epoch)
    if origin_index is None or herat_origin_index is None:
        return None
    xau_origin = xau.value_at_or_before(origin_close_epoch)
    if xau_origin is None:
        return None
    origin_abshodeh = float(abshodeh.close[origin_index])
    origin_herat = float(herat.close[herat_origin_index])
    origin_xau = xau_origin[0]
    if origin_abshodeh <= 0.0 or origin_herat <= 0.0 or origin_xau <= 0.0:
        return None
    target = int(origin_close_epoch) + 60 * int(horizon_minutes)
    target_index = abshodeh.exact(target)
    herat_target_index = herat.exact(target)
    if target_index is None or herat_target_index is None:
        return None
    target_abshodeh = float(abshodeh.close[target_index])
    target_herat = float(herat.close[herat_target_index])
    if target_abshodeh <= 0.0 or target_herat <= 0.0:
        return None
    xau_origin_open = classify_venue_instant("XAU", origin_close_epoch).is_open
    xau_target_open = classify_venue_instant("XAU", target).is_open
    if xau_target_open:
        target_xau_index = xau.exact(target)
        if target_xau_index is None:
            return None
        target_xau = float(xau.close[target_xau_index])
    elif not xau_origin_open:
        target_xau = origin_xau
    else:
        carried = xau.value_at_or_before(target)
        if carried is None:
            return None
        target_xau = carried[0]
    if target_xau <= 0.0:
        return None
    r_a = 10000.0 * math.log(target_abshodeh / origin_abshodeh)
    r_h = 10000.0 * math.log(target_herat / origin_herat)
    if not xau_origin_open and not xau_target_open:
        r_x = 0.0
    else:
        r_x = 10000.0 * math.log(target_xau / origin_xau)
    delta_b = r_a - (r_x + r_h)
    if abs(r_a - (r_x + r_h + delta_b)) >= 1e-8:
        raise AssertionError("outcome accounting identity violated")
    parity_target = compute_official_parity_toman(target_xau, target_herat)
    return AnchorLabel(
        target_close_epoch=target,
        target_abshodeh_toman=target_abshodeh,
        target_bubble_bps=10000.0 * math.log(target_abshodeh / parity_target),
        r_a_bps=r_a,
        r_x_bps=r_x,
        r_h_bps=r_h,
        delta_b_bps=delta_b,
        is_xau_open_target=xau_target_open,
    )


@dataclass(frozen=True)
class AnchorRow:
    """One (origin anchor, horizon) row with causal features and exact labels."""

    anchor_id: str
    origin_close_epoch: int
    target_close_epoch: int
    horizon_minutes: int
    tehran_session_id: str
    label_available_epoch: int
    origin_abshodeh_toman: float
    origin_herat_toman: float
    origin_xau_usd: float
    origin_parity_toman: float
    origin_bubble_bps: float
    target_abshodeh_toman: float
    target_bubble_bps: float
    r_a_bps: float
    r_x_bps: float
    r_h_bps: float
    delta_b_bps: float
    is_xau_open_origin: bool
    is_xau_open_target: bool
    bubble_regime_bin: str
    features: Mapping[str, np.ndarray]
    fold_id: str | None = None

    def feature_vector(self, blocks: Sequence[str]) -> np.ndarray:
        parts = [np.asarray(self.features[name], dtype=np.float64) for name in blocks]
        return np.concatenate(parts) if parts else np.zeros(0, dtype=np.float64)

    @property
    def origin_bubble_ratio(self) -> float:
        return self.origin_abshodeh_toman / self.origin_parity_toman


@dataclass(frozen=True)
class TrainingDataset:
    rows: tuple[AnchorRow, ...]
    sessions: tuple[str, ...]
    feature_names: Mapping[str, tuple[str, ...]]
    splits: "SplitPlan | None" = None
    source_notes: Mapping[str, Any] = field(default_factory=dict)

    def for_horizon(self, horizon_minutes: int) -> tuple[AnchorRow, ...]:
        return tuple(row for row in self.rows if row.horizon_minutes == int(horizon_minutes))

    def anchors(self) -> tuple[int, ...]:
        return tuple(sorted({row.origin_close_epoch for row in self.rows}))

    @property
    def n_rows(self) -> int:
        return len(self.rows)

    def feature_matrix(
        self, horizon_minutes: int, blocks: Sequence[str]
    ) -> tuple[np.ndarray, tuple[str, ...]]:
        rows = self.for_horizon(horizon_minutes)
        names: list[str] = []
        for block in blocks:
            names.extend(self.feature_names[block])
        if not rows:
            return np.zeros((0, len(names)), dtype=np.float64), tuple(names)
        matrix = np.vstack([row.feature_vector(blocks) for row in rows])
        return matrix, tuple(names)


def _regime_bin(history: Sequence[float], value: float) -> str:
    if len(history) < 20:
        return "NEUTRAL"
    array = np.asarray(history, dtype=np.float64)
    mean = float(np.mean(array))
    sigma = float(np.std(array, ddof=0))
    if sigma <= 1e-9:
        return "NEUTRAL"
    z = (value - mean) / sigma
    if z < -1.0:
        return "LOW"
    if z > 1.0:
        return "HIGH"
    return "NEUTRAL"


def candidate_anchor_epochs(
    grid: OhlcvGrid, *, start_epoch: int | None = None, end_epoch: int | None = None
) -> list[int]:
    """Canonical 15m anchors with exact Abshodeh/Herat bars and a known XAU."""

    abshodeh = grid.get("ABSHODEH_PAPER_TOMORROW")
    herat = grid.get("HERAT_PAPER_TOMORROW")
    xau = grid.get("XAUUSD")
    anchors: list[int] = []
    for epoch in abshodeh.close_epochs.tolist():
        epoch = int(epoch)
        if epoch % ANCHOR_SECONDS != 0:
            continue
        if start_epoch is not None and epoch < int(start_epoch):
            continue
        if end_epoch is not None and epoch > int(end_epoch):
            continue
        instant = classify_venue_instant("TEHRAN", epoch)
        if not instant.is_open or not instant.first_completed_bar_available:
            continue
        if herat.exact(epoch) is None:
            continue
        xau_pair = xau.value_at_or_before(epoch)
        if xau_pair is None:
            continue
        if not _is_xau_fresh_at_epoch(epoch, int(xau_pair[1])):
            continue
        anchors.append(epoch)
    return anchors


def build_dataset(
    *,
    ohlcv_db: str | Path = DEFAULT_OHLCV_DB,
    news_db: str | Path = DEFAULT_NEWS_DB,
    macro_db: str | Path = DEFAULT_MACRO_DB,
    horizons: Sequence[int] = HORIZONS,
    start_epoch: int | None = None,
    end_epoch: int | None = None,
    grid: OhlcvGrid | None = None,
    news: NewsArchive | None = None,
    macro: MacroArchive | None = None,
    with_splits: bool = True,
) -> TrainingDataset:
    """Build the full causal dataset; labels are exact and features are causal."""

    grid = grid or load_ohlcv_grid(ohlcv_db)
    news = news or load_news_archive(news_db)
    macro = macro or load_macro_archive(macro_db)
    anchors = candidate_anchor_epochs(grid, start_epoch=start_epoch, end_epoch=end_epoch)
    carry = _CarryCache()
    bubble = _BubbleSeriesCache()
    abshodeh = grid.get("ABSHODEH_PAPER_TOMORROW")
    herat = grid.get("HERAT_PAPER_TOMORROW")
    rows: list[AnchorRow] = []
    history: list[float] = []
    for epoch in anchors:
        abshodeh_index = abshodeh.exact(epoch)
        herat_index = herat.exact(epoch)
        if abshodeh_index is None or herat_index is None:
            continue
        origin_abshodeh = float(abshodeh.close[abshodeh_index])
        origin_herat = float(herat.close[herat_index])
        xau_pair = grid.get("XAUUSD").value_at_or_before(epoch)
        if xau_pair is None:
            continue
        if not _is_xau_fresh_at_epoch(epoch, int(xau_pair[1])):
            # Weekend carry is allowed, a stale open-market XAU price is not.
            continue
        origin_xau = xau_pair[0]
        if origin_abshodeh <= 0.0 or origin_herat <= 0.0 or origin_xau <= 0.0:
            continue
        parity = compute_official_parity_toman(origin_xau, origin_herat)
        origin_bubble = 10000.0 * math.log(origin_abshodeh / parity)
        regime = _regime_bin(history, origin_bubble)
        history.append(origin_bubble)
        xau_block, xau_open = _xau_block(grid, epoch)
        herat_tech, herat_patterns = _herat_blocks(grid, epoch, carry)
        abs_values = _abs_block(grid, epoch, bubble)
        news_values = np.asarray(news.features(epoch), dtype=np.float64)
        macro_values = np.asarray(macro.features(epoch), dtype=np.float64)
        news_block = np.concatenate([news_values, macro_values])
        time_block = _time_block(epoch, xau_open, regime)
        features: dict[str, np.ndarray] = {
            "xau_tech": xau_block.astype(np.float32),
            "herat_tech": herat_tech.astype(np.float32),
            "herat_patterns": herat_patterns.astype(np.float32),
            "abs_tech": abs_values.astype(np.float32),
            "news_features": news_block.astype(np.float32),
            "time_context": time_block.astype(np.float32),
        }
        session_id = datetime.fromtimestamp(epoch, TEHRAN_TZ).date().isoformat()
        for horizon in horizons:
            label = compute_anchor_label(grid, epoch, horizon)
            if label is None:
                continue
            rows.append(
                AnchorRow(
                    anchor_id=f"{epoch}-{int(horizon)}",
                    origin_close_epoch=int(epoch),
                    target_close_epoch=label.target_close_epoch,
                    horizon_minutes=int(horizon),
                    tehran_session_id=session_id,
                    label_available_epoch=(
                        int(label.target_close_epoch) + LABEL_PUBLICATION_LAG_SECONDS
                    ),
                    origin_abshodeh_toman=origin_abshodeh,
                    origin_herat_toman=origin_herat,
                    origin_xau_usd=origin_xau,
                    origin_parity_toman=parity,
                    origin_bubble_bps=origin_bubble,
                    target_abshodeh_toman=label.target_abshodeh_toman,
                    target_bubble_bps=label.target_bubble_bps,
                    r_a_bps=label.r_a_bps,
                    r_x_bps=label.r_x_bps,
                    r_h_bps=label.r_h_bps,
                    delta_b_bps=label.delta_b_bps,
                    is_xau_open_origin=xau_open,
                    is_xau_open_target=label.is_xau_open_target,
                    bubble_regime_bin=regime,
                    features=features,
                )
            )
    rows.sort(key=lambda row: (row.origin_close_epoch, row.horizon_minutes))
    sessions = tuple(sorted({row.tehran_session_id for row in rows}))
    dataset = TrainingDataset(
        rows=tuple(rows),
        sessions=sessions,
        feature_names=FEATURE_BLOCKS,
        source_notes={
            "ohlcv_db": str(ohlcv_db),
            "news_db": str(news_db),
            "macro_db": str(macro_db),
            "n_anchors": len({row.origin_close_epoch for row in rows}),
        },
    )
    if with_splits:
        return assign_fold_ids(dataset, build_chronological_splits(dataset))
    return dataset


def build_live_anchor_rows(
    grid: OhlcvGrid,
    news: NewsArchive | None,
    macro: MacroArchive | None,
    origin_close_epoch: int,
    *,
    horizons: Sequence[int] = HORIZONS,
) -> list[AnchorRow]:
    """Build causally eligible, unmatured rows for exactly one live anchor.

    The regime history is rebuilt from ``candidate_anchor_epochs`` up to
    ``origin_close_epoch - 1`` (never including the live anchor), so
    ``_regime_bin`` and every feature helper are identical to ``build_dataset``
    and a live row is bit-for-bit equal to its historical counterpart.  Label
    fields are unmatured placeholders until settlement overwrites them.
    """

    epoch = int(origin_close_epoch)
    abshodeh = grid.get("ABSHODEH_PAPER_TOMORROW")
    herat = grid.get("HERAT_PAPER_TOMORROW")
    xau_series = grid.get("XAUUSD")
    abshodeh_index = abshodeh.exact(epoch)
    herat_index = herat.exact(epoch)
    xau_pair = xau_series.value_at_or_before(epoch)
    if abshodeh_index is None or herat_index is None or xau_pair is None:
        return []
    if not _is_xau_fresh_at_epoch(epoch, int(xau_pair[1])):
        return []
    origin_abshodeh = float(abshodeh.close[abshodeh_index])
    origin_herat = float(herat.close[herat_index])
    origin_xau = float(xau_pair[0])
    if origin_abshodeh <= 0.0 or origin_herat <= 0.0 or origin_xau <= 0.0:
        return []

    parity = compute_official_parity_toman(origin_xau, origin_herat)
    origin_bubble = 10000.0 * math.log(origin_abshodeh / parity)

    history: list[float] = []
    for prior_epoch in candidate_anchor_epochs(grid, end_epoch=epoch - 1):
        prior_index = abshodeh.exact(prior_epoch)
        prior_herat_index = herat.exact(prior_epoch)
        if prior_index is None or prior_herat_index is None:
            continue
        prior_xau = xau_series.value_at_or_before(prior_epoch)
        if prior_xau is None:
            continue
        if not _is_xau_fresh_at_epoch(prior_epoch, int(prior_xau[1])):
            continue
        prior_abshodeh = float(abshodeh.close[prior_index])
        prior_herat = float(herat.close[prior_herat_index])
        prior_xau_usd = float(prior_xau[0])
        if prior_abshodeh <= 0.0 or prior_herat <= 0.0 or prior_xau_usd <= 0.0:
            continue
        prior_parity = compute_official_parity_toman(prior_xau_usd, prior_herat)
        history.append(10000.0 * math.log(prior_abshodeh / prior_parity))

    regime = _regime_bin(history, origin_bubble)
    xau_block, xau_open = _xau_block(grid, epoch)
    herat_tech, herat_patterns = _herat_blocks(grid, epoch, _CarryCache())
    abs_values = _abs_block(grid, epoch, _BubbleSeriesCache())
    news_values = (
        np.asarray(news.features(epoch), dtype=np.float64)
        if news is not None
        else np.zeros(7, dtype=np.float64)
    )
    macro_values = (
        np.asarray(macro.features(epoch), dtype=np.float64)
        if macro is not None
        else np.zeros(3, dtype=np.float64)
    )
    news_block = np.concatenate([news_values, macro_values])
    time_block = _time_block(epoch, xau_open, regime)
    features: dict[str, np.ndarray] = {
        "xau_tech": xau_block.astype(np.float32),
        "herat_tech": herat_tech.astype(np.float32),
        "herat_patterns": herat_patterns.astype(np.float32),
        "abs_tech": abs_values.astype(np.float32),
        "news_features": news_block.astype(np.float32),
        "time_context": time_block.astype(np.float32),
    }
    session_id = datetime.fromtimestamp(epoch, TEHRAN_TZ).date().isoformat()
    rows: list[AnchorRow] = []
    for horizon in horizons:
        target = epoch + 60 * int(horizon)
        rows.append(
            AnchorRow(
                anchor_id=f"{epoch}-{int(horizon)}",
                origin_close_epoch=epoch,
                target_close_epoch=target,
                horizon_minutes=int(horizon),
                tehran_session_id=session_id,
                label_available_epoch=target,
                origin_abshodeh_toman=origin_abshodeh,
                origin_herat_toman=origin_herat,
                origin_xau_usd=origin_xau,
                origin_parity_toman=parity,
                origin_bubble_bps=origin_bubble,
                target_abshodeh_toman=origin_abshodeh,
                target_bubble_bps=origin_bubble,
                r_a_bps=0.0,
                r_x_bps=0.0,
                r_h_bps=0.0,
                delta_b_bps=0.0,
                is_xau_open_origin=xau_open,
                is_xau_open_target=xau_open,
                bubble_regime_bin=regime,
                features=features,
            )
        )
    return rows


HOLDOUT_SESSIONS = 40
EMBARGO_SESSIONS = 2
WARMUP_SESSIONS = 24
N_FOLDS = 6
FOLD_SESSIONS = 7
FIT_EMBARGO_SECONDS = 86400
MIN_TOTAL_SESSIONS = 48


@dataclass(frozen=True)
class FoldSpec:
    name: str
    val_sessions: tuple[str, ...]
    train_sessions: tuple[str, ...]
    inner_tr_sessions: tuple[str, ...]
    inner_es_sessions: tuple[str, ...]
    val_start_epoch: int
    fit_cutoff_epoch: int

    def combined_sessions(self) -> frozenset[str]:
        return frozenset(self.val_sessions) | frozenset(self.train_sessions)


@dataclass(frozen=True)
class SplitPlan:
    sessions: tuple[str, ...]
    warmup_sessions: tuple[str, ...]
    dev_sessions: tuple[str, ...]
    folds: tuple[FoldSpec, ...]
    embargo_sessions: tuple[str, ...]
    holdout_groups: Mapping[str, tuple[str, ...]]
    holdout_sessions: tuple[str, ...]
    holdout_start_epoch: int
    training_cutoff_epoch: int
    session_start_epoch: Mapping[str, int]

    def fold(self, name: str) -> FoldSpec:
        for fold in self.folds:
            if fold.name == name:
                return fold
        raise KeyError(name)

    def dev_overlap(self) -> frozenset[str]:
        return frozenset(self.warmup_sessions) | frozenset(self.dev_sessions)


def _session_start_epochs(dataset: TrainingDataset) -> dict[str, int]:
    starts: dict[str, int] = {}
    for row in dataset.rows:
        current = starts.get(row.tehran_session_id)
        if current is None or row.origin_close_epoch < current:
            starts[row.tehran_session_id] = row.origin_close_epoch
    return starts


def build_chronological_splits(dataset: TrainingDataset) -> SplitPlan:
    """66-session Dev pool, 2-session embargo and 40-session untouched holdout.

    With the canonical 108 sessions this yields warmup ``0..23`` and six
    seven-session folds; on a shorter archive the same 40-session holdout and
    24h fold embargo are kept while the six folds shrink evenly, so the pipeline
    still runs without ever leaking a session across a boundary.
    """

    sessions = tuple(sorted(dataset.sessions))
    if len(sessions) < MIN_TOTAL_SESSIONS:
        raise ValueError(
            f"chronological splits need >= {MIN_TOTAL_SESSIONS} sessions, "
            f"got {len(sessions)}"
        )
    starts = _session_start_epochs(dataset)
    holdout_sessions = sessions[-HOLDOUT_SESSIONS:]
    embargo_sessions = sessions[
        -(HOLDOUT_SESSIONS + EMBARGO_SESSIONS) : -HOLDOUT_SESSIONS
    ]
    dev_sessions = sessions[: -(HOLDOUT_SESSIONS + EMBARGO_SESSIONS)]
    if len(dev_sessions) < N_FOLDS + 1:
        raise ValueError("development pool is too small for six folds")
    warmup_count = min(WARMUP_SESSIONS, len(dev_sessions) - N_FOLDS)
    warmup_sessions = dev_sessions[:warmup_count]
    fold_region = dev_sessions[warmup_count:]
    base, remainder = divmod(len(fold_region), N_FOLDS)
    folds: list[FoldSpec] = []
    cursor = 0
    for index in range(N_FOLDS):
        size = base + (1 if index < remainder else 0)
        val = fold_region[cursor : cursor + size]
        cursor += size
        if not val:
            continue
        train = dev_sessions[: warmup_count + (cursor - size)]
        if len(train) < 2:
            raise ValueError("each fold needs at least two training sessions")
        inner_cut = max(1, int(round(0.8 * len(train))))
        inner_tr = train[:inner_cut]
        inner_es = train[inner_cut:] or train[-1:]
        val_start = min(starts[name] for name in val)
        folds.append(
            FoldSpec(
                name=f"W{index + 1}",
                val_sessions=tuple(val),
                train_sessions=tuple(train),
                inner_tr_sessions=tuple(inner_tr),
                inner_es_sessions=tuple(inner_es),
                val_start_epoch=int(val_start),
                fit_cutoff_epoch=int(val_start) - FIT_EMBARGO_SECONDS,
            )
        )
    groups: dict[str, tuple[str, ...]] = {}
    for index in range(4):
        start = index * (HOLDOUT_SESSIONS // 4)
        stop = start + (HOLDOUT_SESSIONS // 4)
        groups[f"H{index + 1}"] = tuple(holdout_sessions[start:stop])
    holdout_start = int(min(starts[name] for name in holdout_sessions))
    return SplitPlan(
        sessions=sessions,
        warmup_sessions=tuple(warmup_sessions),
        dev_sessions=tuple(dev_sessions),
        folds=tuple(folds),
        embargo_sessions=tuple(embargo_sessions),
        holdout_groups=groups,
        holdout_sessions=tuple(holdout_sessions),
        holdout_start_epoch=holdout_start,
        training_cutoff_epoch=int(holdout_start - 2 * 86400),
        session_start_epoch=starts,
    )


def assign_fold_ids(dataset: TrainingDataset, plan: SplitPlan) -> TrainingDataset:
    session_fold: dict[str, str] = {}
    for fold in plan.folds:
        for session in fold.val_sessions:
            session_fold[session] = fold.name
    rows = tuple(
        replace(row, fold_id=session_fold.get(row.tehran_session_id))
        for row in dataset.rows
    )
    return replace(dataset, rows=rows, splits=plan)
