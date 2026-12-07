"""Read-only OHLCV loading, causal companion alignment, and parity math for the TA lab.

This module is deliberately side-effect free: it only ever opens the production
snapshot SQLite store in strict read-only mode (``mode=ro`` with an
``immutable=1`` fallback for read-only mounts that lack a ``-shm`` sidecar) and
never writes to it.  Every join implemented here is strictly causal: a target
bar can only observe companion bars whose ``bar_epoch`` is ``<=`` the target
epoch (an as-of join implemented with ``np.searchsorted(..., side="right")``).

Run with the isolated lab interpreter::

    /srv/trading-bot/market-data/bubble-lab-venv/bin/python
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3
from typing import Sequence

import numpy as np

DEFAULT_OHLCV_DB = Path(
    "/srv/trading-bot/production-data/market-pipeline/snapshots/herat-abshodeh-ohlcv.sqlite3"
)

PRIMARY_ASSETS: tuple[str, ...] = (
    "XAUUSD",
    "HERAT_PAPER_TOMORROW",
    "ABSHODEH_PAPER_TOMORROW",
)
ALL_ASSETS: tuple[str, ...] = (
    "XAUUSD",
    "HERAT_PAPER_TOMORROW",
    "ABSHODEH_PAPER_TOMORROW",
    "USDT_IRT",
)
TIMEFRAMES: tuple[str, ...] = ("15m", "1h", "4h")
TIMEFRAME_SECONDS: dict[str, int] = {"15m": 900, "1h": 3600, "4h": 14400}

#: Fine grams in one mesghal of 705 gold.
MESGHAL_705_FINE_GRAMS = 4.6083 * 0.705
TROY_OUNCE_GRAMS = 31.1034768
OUNCE_TO_MESGHAL_705 = TROY_OUNCE_GRAMS / MESGHAL_705_FINE_GRAMS

#: Maximum age an as-of companion observation may have before it is masked.
COMPANION_MAX_STALENESS_SECONDS: dict[str, int] = {
    "XAUUSD": 72 * 3600,
    "USDT_IRT": 12 * 3600,
    "HERAT_PAPER_TOMORROW": 18 * 3600,
    "ABSHODEH_PAPER_TOMORROW": 18 * 3600,
}


@dataclass(frozen=True)
class AssetBars:
    """Immutable, column-oriented OHLCV bundle for one ``(asset, timeframe)``."""

    asset: str
    timeframe: str
    bar_epoch: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    tick_count: np.ndarray
    trade_count: np.ndarray
    buy_count: np.ndarray
    sell_count: np.ndarray

    @property
    def n_bars(self) -> int:
        return int(self.bar_epoch.shape[0])


def _empty_bars(asset: str, timeframe: str) -> AssetBars:
    zeros = np.zeros(0, dtype=np.float64)
    return AssetBars(
        asset=asset,
        timeframe=timeframe,
        bar_epoch=np.zeros(0, dtype=np.int64),
        open=zeros,
        high=zeros.copy(),
        low=zeros.copy(),
        close=zeros.copy(),
        tick_count=zeros.copy(),
        trade_count=zeros.copy(),
        buy_count=zeros.copy(),
        sell_count=zeros.copy(),
    )
def _readonly_uri(db_path: Path | str) -> str:
    return f"file:{Path(db_path)}?mode=ro"


def open_readonly_ohlcv(db_path: Path | str) -> sqlite3.Connection:
    """Open the OHLCV snapshot strictly read-only, with an immutable fallback."""

    uri = _readonly_uri(db_path)
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error:
        raise
    try:
        connection.execute("SELECT 1 FROM rollup_bars LIMIT 1").fetchall()
        return connection
    except sqlite3.OperationalError:
        connection.close()
    # ``mode=ro`` fails on the first statement when a WAL store is mounted
    # read-only without its ``-shm`` sidecar; ``immutable=1`` reads the frozen
    # file snapshot instead.
    fallback = sqlite3.connect(
        f"file:{Path(db_path)}?mode=ro&immutable=1", uri=True, timeout=5.0
    )
    fallback.execute("SELECT 1 FROM rollup_bars LIMIT 1").fetchall()
    return fallback


def _clean_positive(values: np.ndarray) -> np.ndarray:
    values = np.asarray(values, dtype=np.float64)
    return np.where(np.isfinite(values) & (values > 0.0), values, np.nan)


def _clean_counts(values: np.ndarray) -> np.ndarray:
    values = np.asarray(values, dtype=np.float64)
    return np.where(np.isfinite(values) & (values >= 0.0), values, 0.0)


def _keep_last_per_epoch(epoch: np.ndarray) -> np.ndarray:
    """Return ascending indices that keep the *last* row of each equal epoch."""

    if epoch.size <= 1:
        return np.arange(epoch.size, dtype=np.int64)
    reversed_epoch = epoch[::-1]
    _, first_in_reversed = np.unique(reversed_epoch, return_index=True)
    return np.sort(epoch.size - 1 - first_in_reversed)
def load_asset_bars(db_path: Path | str, timeframe: str, asset: str) -> AssetBars:
    """Load, sanitise, and de-duplicate one asset's bars from ``rollup_bars``."""

    connection = open_readonly_ohlcv(db_path)
    try:
        rows = connection.execute(
            """
            SELECT bar_epoch, open, high, low, close,
                   tick_count, trade_count, buy_count, sell_count
            FROM rollup_bars
            WHERE timeframe = ? AND series_code = ?
            ORDER BY bar_epoch ASC
            """,
            (str(timeframe), str(asset)),
        ).fetchall()
    finally:
        connection.close()

    if not rows:
        return _empty_bars(asset, timeframe)

    epoch = np.asarray([int(row[0]) for row in rows], dtype=np.int64)
    ohlc = np.empty((len(rows), 4), dtype=np.float64)
    counts = np.empty((len(rows), 4), dtype=np.float64)
    for i, row in enumerate(rows):
        for j in range(4):
            ohlc[i, j] = np.nan if row[1 + j] is None else float(row[1 + j])
            counts[i, j] = np.nan if row[5 + j] is None else float(row[5 + j])

    open_ = _clean_positive(ohlc[:, 0])
    high = _clean_positive(ohlc[:, 1])
    low = _clean_positive(ohlc[:, 2])
    close = _clean_positive(ohlc[:, 3])

    valid = (
        np.isfinite(open_)
        & np.isfinite(high)
        & np.isfinite(low)
        & np.isfinite(close)
    )
    if not valid.any():
        return _empty_bars(asset, timeframe)

    epoch = epoch[valid]
    open_ = open_[valid]
    high = high[valid]
    low = low[valid]
    close = close[valid]
    counts = counts[valid]

    high = np.maximum.reduce([high, open_, close])
    low = np.minimum.reduce([low, open_, close])

    keep = _keep_last_per_epoch(epoch)
    epoch = epoch[keep]
    open_ = open_[keep]
    high = high[keep]
    low = low[keep]
    close = close[keep]
    counts = counts[keep]

    return AssetBars(
        asset=asset,
        timeframe=timeframe,
        bar_epoch=epoch,
        open=open_,
        high=high,
        low=low,
        close=close,
        tick_count=_clean_counts(counts[:, 0]),
        trade_count=_clean_counts(counts[:, 1]),
        buy_count=_clean_counts(counts[:, 2]),
        sell_count=_clean_counts(counts[:, 3]),
    )


def load_all_market_bars(
    db_path: Path | str,
    timeframes: Sequence[str] = TIMEFRAMES,
    assets: Sequence[str] = ALL_ASSETS,
) -> dict[tuple[str, str], AssetBars]:
    """Load every requested ``(timeframe, asset)`` combination."""

    bars: dict[tuple[str, str], AssetBars] = {}
    for timeframe in timeframes:
        for asset in assets:
            bars[(str(timeframe), str(asset))] = load_asset_bars(
                db_path, str(timeframe), str(asset)
            )
    return bars
def _lagged_return_bps(log_close: np.ndarray, lag: int) -> np.ndarray:
    """Causal ``10000 * (log(c[t]) - log(c[t-lag]))`` with warmup ``NaN``."""

    out = np.full(log_close.shape[0], np.nan, dtype=np.float64)
    if log_close.shape[0] > lag:
        out[lag:] = 10000.0 * (log_close[lag:] - log_close[:-lag])
    return out


def align_companion_series(
    target_epochs: np.ndarray,
    companion: AssetBars,
    *,
    max_staleness_seconds: int,
) -> dict[str, np.ndarray]:
    """Strictly causal as-of join of a companion series onto ``target_epochs``."""

    target = np.asarray(target_epochs, dtype=np.int64)
    n_target = target.shape[0]
    n_companion = companion.n_bars

    if n_companion == 0 or n_target == 0:
        nan = np.full(n_target, np.nan, dtype=np.float64)
        return {
            "bar_epoch": nan.copy(),
            "close": nan.copy(),
            "ret_1_bps": nan.copy(),
            "ret_4_bps": nan.copy(),
            "ret_12_bps": nan.copy(),
            "staleness_seconds": nan.copy(),
            "staleness_hours": nan.copy(),
            "is_fresh": np.zeros(n_target, dtype=np.float64),
        }

    # side="right" - 1 gives the newest companion bar whose epoch is <= target.
    idx = np.searchsorted(companion.bar_epoch, target, side="right") - 1
    safe = np.clip(idx, 0, n_companion - 1)
    staleness = target - companion.bar_epoch[safe]
    is_fresh = (idx >= 0) & (staleness <= int(max_staleness_seconds))
    fresh_mask = is_fresh.astype(np.float64)

    log_close = np.log(companion.close)
    rets = {
        "ret_1_bps": _lagged_return_bps(log_close, 1),
        "ret_4_bps": _lagged_return_bps(log_close, 4),
        "ret_12_bps": _lagged_return_bps(log_close, 12),
    }

    safe_epoch = np.where(is_fresh, companion.bar_epoch[safe], np.nan)
    safe_close = np.where(is_fresh, companion.close[safe], np.nan)
    staleness_seconds = np.where(is_fresh, staleness.astype(np.float64), np.nan)

    aligned: dict[str, np.ndarray] = {
        "bar_epoch": safe_epoch.astype(np.float64),
        "close": safe_close.astype(np.float64),
        "staleness_seconds": staleness_seconds,
        "staleness_hours": staleness_seconds / 3600.0,
        "is_fresh": fresh_mask,
    }
    for name, series in rets.items():
        values = series[safe].copy()
        values[~is_fresh] = np.nan
        aligned[name] = values
    return aligned


def compute_parity_and_bubble(
    abshodeh_close: np.ndarray,
    herat_close: np.ndarray,
    xau_close: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Return ``(parity_toman, bubble_bps)`` from the XAU * Herat parity anchor."""

    abs_close = np.asarray(abshodeh_close, dtype=np.float64)
    herat = np.asarray(herat_close, dtype=np.float64)
    xau = np.asarray(xau_close, dtype=np.float64)

    usable = (
        np.isfinite(abs_close)
        & np.isfinite(herat)
        & np.isfinite(xau)
        & (abs_close > 0.0)
        & (herat > 0.0)
        & (xau > 0.0)
    )
    parity = np.full(usable.shape[0], np.nan, dtype=np.float64)
    bubble = np.full(usable.shape[0], np.nan, dtype=np.float64)
    if usable.any():
        parity[usable] = (xau[usable] * herat[usable]) / OUNCE_TO_MESGHAL_705
        bubble[usable] = 10000.0 * (abs_close[usable] / parity[usable] - 1.0)
    return parity, bubble



