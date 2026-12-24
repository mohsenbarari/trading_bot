"""Shared production runtime primitives for the V3.3 Specialist Desks.

Pure NumPy implementation with optional (guarded) ``sklearn``, ``torch``,
``lightgbm``, ``numba`` and ``scipy``.  Works identically under the system
Python, ``/root/tb-test-venv/bin/python`` and the bubble-lab venv.

All models serialize to plain Python dicts/lists/NumPy arrays via
``to_state()`` / ``from_state()`` (no closures, lambdas or custom pickle hooks).
"""

from __future__ import annotations

import json
import math
import os
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
import sqlite3

import threading

import numpy as np

from . import contracts
from .clock_calendar import (
    NY_TZ,
    VENUE_GLOBAL_XAU,
    gregorian_to_jalali,
    is_venue_open_at,
)
from .. import llm_router

# Optional dependencies (all guarded: may be absent in production/test venv)
try:
    from numba import njit as _numba_njit
except ImportError:  # pragma: no cover
    _numba_njit = None


def njit(*args: Any, **kwargs: Any) -> Any:
    """No-op ``numba.njit`` decorator when numba is unavailable."""

    if _numba_njit is not None:
        return _numba_njit(*args, **kwargs)
    if len(args) == 1 and callable(args[0]) and not kwargs:
        return args[0]

    def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        return fn

    return _decorator


_TORCH_THREADS_SET = False
_TORCH_INIT_LOCK = threading.Lock()
_LLM_BUDGET_LOCK = threading.Lock()


def _import_torch() -> Any | None:
    global _TORCH_THREADS_SET
    try:
        import torch  # type: ignore
        if not _TORCH_THREADS_SET:
            with _TORCH_INIT_LOCK:
                if not _TORCH_THREADS_SET:
                    try:
                        torch.set_num_threads(max(1, min(2, int(os.cpu_count() or 1))))
                    except Exception:
                        pass
                    _TORCH_THREADS_SET = True
        return torch
    except Exception:
        return None


def _import_lightgbm() -> Any | None:
    try:
        import lightgbm as lgb  # type: ignore
        return lgb
    except Exception:
        return None


def _import_sklearn_linear() -> tuple[Any, Any] | tuple[None, None]:
    try:
        from sklearn.linear_model import HuberRegressor, Ridge  # type: ignore
        return HuberRegressor, Ridge
    except Exception:
        return None, None


MIN_SIGMA_BPS = 5.0
DEFAULT_FLAT_THRESH_BPS = 5.0
DEADBAND_BPS = 15.0
CLAMP_VOL_MULT = 2.0
MAX_LLM_ADJ_MULT = 1.25
DEFAULT_LLM_DAILY_BUDGET_USD = 2.0
CONFORMAL_SHRINK_W = 40.0


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or isinstance(value, bool):
            return float(default)
        f = float(value)
        return f if math.isfinite(f) else float(default)
    except (TypeError, ValueError):
        return float(default)


def safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return int(default)
        return int(float(value))
    except (TypeError, ValueError):
        return int(default)


def clip(value: float, lo: float, hi: float) -> float:
    return float(min(hi, max(lo, value)))


def safe_div(a: Any, b: Any, fill: float = 0.0) -> Any:
    a_arr = np.asarray(a, dtype=np.float64)
    b_arr = np.asarray(b, dtype=np.float64)
    out = np.full(np.broadcast(a_arr, b_arr).shape, float(fill), dtype=np.float64)
    ok = np.isfinite(a_arr) & np.isfinite(b_arr) & (np.abs(b_arr) > 1e-12)
    with np.errstate(divide="ignore", invalid="ignore"):
        vals = a_arr / b_arr
    out = np.where(ok, vals, out)
    out = np.where(np.isfinite(out), out, float(fill))
    return float(out) if out.ndim == 0 else out


def san_finite_array(arr: Any, fill: float = 0.0) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float64)
    return np.nan_to_num(a, nan=float(fill), posinf=float(fill), neginf=float(fill))


def sanitize_json(obj: Any) -> Any:
    """Recursively convert numpy / non-finite values into JSON-safe objects."""

    if isinstance(obj, Mapping):
        return {str(k): sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [sanitize_json(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return sanitize_json(obj.tolist())
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, (np.floating, float)):
        v = float(obj)
        return v if math.isfinite(v) else None
    if isinstance(obj, Path):
        return str(obj)
    return obj


def canonical_json_safe(payload: Any) -> str:
    return json.dumps(sanitize_json(payload), ensure_ascii=False, sort_keys=True)


def split_tag_for_epoch(epoch: int) -> str:
    return "MAIN" if int(epoch) < int(contracts.BLIND_CUTOFF_EPOCH) else "BLIND"


def ttl_for_horizon(horizon_min: int) -> int:
    return int(contracts.TTL_BY_HORIZON_SEC.get(int(horizon_min), 900))


def tehran_parts(epoch: int) -> dict[str, Any]:
    dt = datetime.fromtimestamp(int(epoch), tz=contracts.TEHRAN_TZ)
    jy, jm, jd = gregorian_to_jalali(dt.year, dt.month, dt.day)
    jalali_weekday = (dt.weekday() + 2) % 7  # Sat=0 .. Fri=6
    minute_of_day = dt.hour * 60 + dt.minute
    return {
        "dt": dt,
        "date": dt.strftime("%Y-%m-%d"),
        "hour": dt.hour,
        "minute": dt.minute,
        "minute_of_day": minute_of_day,
        "jalali_weekday": int(jalali_weekday),
        "jalali_date": f"{jy:04d}-{jm:02d}-{jd:02d}",
    }


def utc_parts(epoch: int) -> dict[str, Any]:
    dt = datetime.fromtimestamp(int(epoch), tz=timezone.utc)
    return {
        "dt": dt,
        "date": dt.strftime("%Y-%m-%d"),
        "hour": dt.hour,
        "minute": dt.minute,
        "weekday": dt.weekday(),  # Mon=0 .. Sun=6
        "minute_of_day": dt.hour * 60 + dt.minute,
    }


def is_xau_daily_maintenance(epoch: int) -> bool:
    """Mon-Thu 17:00..17:59 America/New_York daily maintenance break (DST-aware)."""

    T = int(epoch)
    if not is_venue_open_at(VENUE_GLOBAL_XAU, T):
        return False
    et = datetime.fromtimestamp(T, tz=NY_TZ)
    if et.weekday() == 4 and et.hour >= 17:
        return False
    return et.weekday() in (0, 1, 2, 3) and et.hour == 17


def is_xau_weekend_closed(epoch: int) -> bool:
    """True during Fri >= 17:00 ET .. Sun < 18:00 ET (or XAU holiday)."""

    T = int(epoch)
    return not is_venue_open_at(VENUE_GLOBAL_XAU, T)


def is_xau_market_open(epoch: int) -> bool:
    """Strict global XAU market-open check anchored on ``clock_calendar``.

    The venue calendar defines the DST-aware weekly Sun 18:00 ET -> Fri 17:00 ET
    session.  The production desk additionally treats the Mon-Thu 17:00..17:59 ET
    daily maintenance window as closed.
    """

    T = int(epoch)
    if is_xau_weekend_closed(T):
        return False
    if is_xau_daily_maintenance(T):
        return False
    return True


def is_xau_closed_for_relay(epoch: int) -> bool:
    """True when XAU is closed for weekend, holiday, or daily maintenance."""

    T = int(epoch)
    return is_xau_weekend_closed(T) or is_xau_daily_maintenance(T)


# ---------------------------------------------------------------------------
# EWMA / rolling helpers
# ---------------------------------------------------------------------------
def ema_series(values: np.ndarray, span: int) -> np.ndarray:
    x = np.asarray(values, dtype=np.float64)
    n = len(x)
    if n == 0:
        return x.copy()
    alpha = 2.0 / (float(max(1, span)) + 1.0)
    out = np.empty(n, dtype=np.float64)
    out[0] = x[0] if np.isfinite(x[0]) else 0.0
    for i in range(1, n):
        v = x[i] if np.isfinite(x[i]) else out[i - 1]
        out[i] = alpha * v + (1.0 - alpha) * out[i - 1]
    return out


def rolling_mean(values: np.ndarray, window: int) -> np.ndarray:
    x = np.asarray(values, dtype=np.float64)
    n = len(x)
    w = max(1, int(window))
    out = np.zeros(n, dtype=np.float64)
    if n == 0:
        return out
    cs = np.concatenate([[0.0], np.cumsum(np.where(np.isfinite(x), x, 0.0))])
    cnt = np.concatenate([[0], np.cumsum(np.isfinite(x).astype(np.int64))])
    idx = np.arange(n)
    lo = np.maximum(0, idx - w + 1)
    sm = cs[idx + 1] - cs[lo]
    cn = cnt[idx + 1] - cnt[lo]
    return np.where(cn > 0, sm / np.maximum(cn, 1), 0.0)


def rolling_std(values: np.ndarray, window: int) -> np.ndarray:
    x = np.asarray(values, dtype=np.float64)
    n = len(x)
    w = max(1, int(window))
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    fin = np.isfinite(x)
    if not np.any(fin):
        return np.zeros(n, dtype=np.float64)
    # Strictly causal local-anchor calculation: output[i] depends ONLY on x[:i+1].
    if w <= 512:
        # Build causal forward-filled anchor so even x[i]=NaN uses a past value <= i.
        idx_all = np.arange(n)
        last_fin_idx = np.maximum.accumulate(np.where(fin, idx_all, -1))
        anchor = np.where(last_fin_idx >= 0, x[np.maximum(last_fin_idx, 0)], 0.0)
        xp = np.concatenate([np.full(w - 1, np.nan, dtype=np.float64), x])
        win = np.lib.stride_tricks.sliding_window_view(xp, w)
        fw = np.isfinite(win)
        cnt = fw.sum(axis=1).astype(np.float64)
        safe_cnt = np.maximum(cnt, 1.0)
        d0 = np.where(fw, win - anchor[:, None], 0.0)
        mu = d0.sum(axis=1) / safe_cnt
        dc = np.where(fw, d0 - mu[:, None], 0.0)
        var = np.maximum((dc * dc).sum(axis=1) / safe_cnt, 0.0)
        return np.where(cnt > 0.0, np.sqrt(var), 0.0)
    # For large windows (w > 512), shift by the FIRST finite element (strictly <= i
    # for every index with cnt > 0) so appending future values never alters past outputs.
    first_fin = int(np.argmax(fin))
    x0 = float(x[first_fin])
    xc = np.where(fin, x - x0, 0.0)
    cs = np.concatenate([[0.0], np.cumsum(xc)])
    cs2 = np.concatenate([[0.0], np.cumsum(xc * xc)])
    ccnt = np.concatenate([[0.0], np.cumsum(fin.astype(np.float64))])
    idx = np.arange(n)
    lo = np.maximum(0, idx - w + 1)
    cnt = ccnt[idx + 1] - ccnt[lo]
    safe_cnt = np.maximum(cnt, 1.0)
    mean = (cs[idx + 1] - cs[lo]) / safe_cnt
    var = np.maximum((cs2[idx + 1] - cs2[lo]) / safe_cnt - mean * mean, 0.0)
    return np.where(cnt > 0.0, np.sqrt(var), 0.0)


def rolling_min(values: np.ndarray, window: int) -> np.ndarray:
    x = np.asarray(values, dtype=np.float64)
    n = len(x)
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    w = max(1, int(window))
    out = np.zeros(n, dtype=np.float64)
    dq: deque[tuple[int, float]] = deque()
    for i, val in enumerate(x.tolist()):
        lo = i - w + 1
        while dq and dq[0][0] < lo:
            dq.popleft()
        if math.isfinite(val):
            while dq and dq[-1][1] >= val:
                dq.pop()
            dq.append((i, val))
        out[i] = dq[0][1] if dq else 0.0
    return out


def rolling_max(values: np.ndarray, window: int) -> np.ndarray:
    x = np.asarray(values, dtype=np.float64)
    n = len(x)
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    w = max(1, int(window))
    out = np.zeros(n, dtype=np.float64)
    dq: deque[tuple[int, float]] = deque()
    for i, val in enumerate(x.tolist()):
        lo = i - w + 1
        while dq and dq[0][0] < lo:
            dq.popleft()
        if math.isfinite(val):
            while dq and dq[-1][1] <= val:
                dq.pop()
            dq.append((i, val))
        out[i] = dq[0][1] if dq else 0.0
    return out


def rsi_from_returns(returns_bps: np.ndarray, period: int = 14) -> np.ndarray:
    r = np.asarray(returns_bps, dtype=np.float64)
    n = len(r)
    out = np.full(n, 50.0, dtype=np.float64)
    if n == 0:
        return out
    alpha = 1.0 / max(1, int(period))
    r_safe = np.where(np.isfinite(r), r, 0.0)
    up = np.maximum(r_safe, 0.0)
    dn = np.maximum(-r_safe, 0.0)
    eu = float(up[0])
    ed = float(dn[0])
    for i in range(1, n):
        if math.isfinite(float(r[i])):
            eu = alpha * float(up[i]) + (1.0 - alpha) * eu
            ed = alpha * float(dn[i]) + (1.0 - alpha) * ed
        if eu <= 1e-12 and ed <= 1e-12:
            out[i] = 50.0
        elif ed <= 1e-12:
            out[i] = 100.0
        else:
            rs = eu / ed
            out[i] = 100.0 - 100.0 / (1.0 + rs)
    return np.clip(out, 0.0, 100.0)


# ---------------------------------------------------------------------------
# Live-data normalisation (strictly causal filters)
# ---------------------------------------------------------------------------
def _array_from_any(value: Any, dtype: Any = np.float64) -> np.ndarray:
    if value is None:
        return np.asarray([], dtype=dtype)
    if isinstance(value, np.ndarray):
        return value.astype(dtype, copy=False)
    if isinstance(value, (list, tuple)):
        return np.asarray(value, dtype=dtype)
    return np.asarray([value], dtype=dtype)


def _fit_len(arr: np.ndarray, n: int, fallback: np.ndarray, dtype: Any) -> np.ndarray:
    if len(arr) == n:
        return arr.astype(dtype, copy=False)
    if len(arr) > n:
        return arr[:n].astype(dtype, copy=False)
    out = fallback.astype(dtype, copy=True)
    if len(arr) > 0:
        out[:len(arr)] = arr.astype(dtype, copy=False)
    return out


def empty_bar_series() -> dict[str, np.ndarray]:
    return {
        "bar_epoch": np.asarray([], dtype=np.int64),
        "open": np.asarray([], dtype=np.float64),
        "high": np.asarray([], dtype=np.float64),
        "low": np.asarray([], dtype=np.float64),
        "close": np.asarray([], dtype=np.float64),
        "tick_count": np.asarray([], dtype=np.int64),
        "trade_count": np.asarray([], dtype=np.int64),
        "buy_count": np.asarray([], dtype=np.int64),
        "sell_count": np.asarray([], dtype=np.int64),
    }


def normalize_bar_series(raw: Any) -> dict[str, np.ndarray]:
    """Accept lab/live bar containers and return a canonical sorted dict."""

    if raw is None:
        raw = {}
    epochs = np.asarray([], dtype=np.int64)
    close = np.asarray([], dtype=np.float64)
    open_ = high = low = np.asarray([], dtype=np.float64)
    tick = trade = buy = sell = np.asarray([], dtype=np.int64)
    if isinstance(raw, Mapping):
        lower = {str(k).lower(): v for k, v in raw.items()}
        for ek in ("bar_epoch", "bar_epochs", "epoch", "epochs", "close_epochs", "t"):
            if ek in lower:
                epochs = _array_from_any(lower[ek], np.int64)
                break
        for pk in ("close", "close_prices", "price", "prices", "mid"):
            if pk in lower:
                close = _array_from_any(lower[pk], np.float64)
                break
        if len(epochs) == 0 and raw and all(str(k).lstrip("-").isdigit() for k in raw):
            items = sorted((int(k), float(v)) for k, v in raw.items())
            epochs = np.asarray([i[0] for i in items], dtype=np.int64)
            close = np.asarray([i[1] for i in items], dtype=np.float64)
        open_ = _array_from_any(lower.get("open"), np.float64)
        high = _array_from_any(lower.get("high"), np.float64)
        low = _array_from_any(lower.get("low"), np.float64)
        tick = _array_from_any(lower.get("tick_count", lower.get("ticks")), np.int64)
        trade = _array_from_any(lower.get("trade_count", lower.get("trades")), np.int64)
        buy = _array_from_any(lower.get("buy_count"), np.int64)
        sell = _array_from_any(lower.get("sell_count"), np.int64)
    elif isinstance(raw, (tuple, list)) and len(raw) == 2:
        epochs = _array_from_any(raw[0], np.int64)
        close = _array_from_any(raw[1], np.float64)
    else:
        return empty_bar_series()

    n = min(len(epochs), len(close))
    epochs = epochs[:n].astype(np.int64)
    close = close[:n].astype(np.float64)
    if n == 0:
        return empty_bar_series()
    open_ = _fit_len(open_, n, close, np.float64)
    high = _fit_len(high, n, close, np.float64)
    low = _fit_len(low, n, close, np.float64)
    tick = _fit_len(tick, n, np.zeros(n), np.int64)
    trade = _fit_len(trade, n, np.zeros(n), np.int64)
    buy = _fit_len(buy, n, np.zeros(n), np.int64)
    sell = _fit_len(sell, n, np.zeros(n), np.int64)
    ok = np.isfinite(close) & (close > 0) & (epochs >= 0)
    epochs, close = epochs[ok], close[ok]
    open_, high, low = open_[ok], high[ok], low[ok]
    tick, trade, buy, sell = tick[ok], trade[ok], buy[ok], sell[ok]
    order = np.argsort(epochs, kind="stable")
    epochs = epochs[order]; close = close[order]
    open_ = open_[order]; high = high[order]; low = low[order]
    tick = tick[order]; trade = trade[order]; buy = buy[order]; sell = sell[order]
    if len(epochs) > 1:
        keep = np.ones(len(epochs), dtype=bool)
        keep[:-1] = epochs[:-1] != epochs[1:]
        epochs, close = epochs[keep], close[keep]
        open_, high, low = open_[keep], high[keep], low[keep]
        tick, trade, buy, sell = tick[keep], trade[keep], buy[keep], sell[keep]
    return {
        "bar_epoch": epochs.astype(np.int64), "open": open_, "high": high,
        "low": low, "close": close, "tick_count": tick.astype(np.int64),
        "trade_count": trade.astype(np.int64), "buy_count": buy.astype(np.int64),
        "sell_count": sell.astype(np.int64),
    }


def normalize_bars_collection(live_data: Any, default_code: str | None = None) -> dict[str, dict[str, np.ndarray]]:
    if live_data is None:
        return {}
    container: Any = live_data
    if isinstance(live_data, Mapping):
        for key in ("bars", "minute_bars", "ohlcv", "series"):
            if key in live_data and isinstance(live_data[key], Mapping):
                container = live_data[key]
                break
    if not isinstance(container, Mapping):
        return {default_code: normalize_bar_series(container)} if default_code else {}
    lower_keys = {str(k).lower() for k in container.keys()}
    if ("bar_epoch" in lower_keys or "epochs" in lower_keys or "epoch" in lower_keys) and any(
        k in lower_keys for k in ("close", "close_prices", "price")
    ):
        return {default_code: normalize_bar_series(container)} if default_code else {}
    out: dict[str, dict[str, np.ndarray]] = {}
    for code, raw in container.items():
        if str(code) in (
            "offers", "news", "macro", "intermarket", "spot_price_toman",
            "spot_price_usd", "spot", "origin_epoch", "paxg", "ticks",
        ):
            continue
        series = normalize_bar_series(raw)
        if len(series["bar_epoch"]) > 0 or code == default_code:
            out[str(code)] = series
    return out


def filter_bars_causal(bars: Mapping[str, np.ndarray] | None, T: int, bar_seconds: int = 60) -> dict[str, np.ndarray]:
    """Keep only completed bars: ``bar_epoch + bar_seconds <= T``."""

    if not bars or len(bars.get("bar_epoch", [])) == 0:
        return empty_bar_series()
    ep = np.asarray(bars["bar_epoch"], dtype=np.int64)
    idx = int(np.searchsorted(ep, int(T) - int(bar_seconds), side="right"))
    if idx <= 0:
        return empty_bar_series()
    return {k: np.asarray(v[:idx]) for k, v in bars.items()}


def resample_bars(bars: Mapping[str, np.ndarray], tf_sec: int) -> dict[str, np.ndarray]:
    """Aggregate minute bars into causal time buckets (deterministic)."""

    ep = np.asarray(bars.get("bar_epoch", []), dtype=np.int64)
    tf = max(60, int(tf_sec))
    if len(ep) == 0:
        return {
            "bucket": np.asarray([], dtype=np.int64),
            "start_epoch": np.asarray([], dtype=np.int64),
            "end_epoch": np.asarray([], dtype=np.int64),
            "open": np.asarray([], dtype=np.float64),
            "high": np.asarray([], dtype=np.float64),
            "low": np.asarray([], dtype=np.float64),
            "close": np.asarray([], dtype=np.float64),
            "tick_count": np.asarray([], dtype=np.int64),
        }
    b = (ep // tf).astype(np.int64)
    uniq, first_idx = np.unique(b, return_index=True)
    o = np.asarray(bars["open"], dtype=np.float64)
    h = np.asarray(bars["high"], dtype=np.float64)
    l = np.asarray(bars["low"], dtype=np.float64)
    c = np.asarray(bars["close"], dtype=np.float64)
    tc = np.asarray(bars.get("tick_count", np.zeros(len(ep))), dtype=np.int64)
    # sorted buckets => contiguous segments; vectorised group boundaries
    boundaries = np.concatenate([[0], np.where(b[1:] != b[:-1])[0] + 1, [len(b)]])
    starts, ends = boundaries[:-1], boundaries[1:]
    last_idx = ends - 1
    start = (uniq * tf).astype(np.int64)
    return {
        "bucket": uniq,
        "start_epoch": start,
        "end_epoch": (start + tf).astype(np.int64),
        "open": o[first_idx],
        "high": np.asarray([np.nanmax(h[a:e]) for a, e in zip(starts, ends)], dtype=np.float64),
        "low": np.asarray([np.nanmin(l[a:e]) for a, e in zip(starts, ends)], dtype=np.float64),
        "close": c[last_idx],
        "tick_count": np.asarray([int(np.nansum(tc[a:e])) for a, e in zip(starts, ends)], dtype=np.int64),
    }


def latest_bar_at(bars: Mapping[str, np.ndarray] | None, T: int, bar_seconds: int = 60) -> tuple[int | None, float | None, int | None]:
    if not bars or len(bars.get("bar_epoch", [])) == 0:
        return None, None, None
    ep = np.asarray(bars["bar_epoch"], dtype=np.int64)
    idx = int(np.searchsorted(ep, int(T) - int(bar_seconds), side="right")) - 1
    if idx < 0:
        return None, None, None
    return int(ep[idx]), float(bars["close"][idx]), int(T) - (int(ep[idx]) + int(bar_seconds))


def _parse_side_array(values: Any) -> np.ndarray:
    arr = np.asarray(values)
    if arr.ndim == 0:
        arr = arr.reshape(1)
    if arr.size == 0:
        return np.zeros(0, dtype=np.int8)
    if np.issubdtype(arr.dtype, np.number) or np.issubdtype(arr.dtype, np.bool_):
        f = np.asarray(arr, dtype=np.float64)
        return np.where(np.isfinite(f) & (f > 0), 1, np.where(np.isfinite(f) & (f < 0), -1, 0)).astype(np.int8)
    out = np.zeros(len(arr), dtype=np.int8)
    s_arr = np.char.strip(np.char.upper(np.asarray(arr, dtype=str)))
    buy = np.isin(s_arr, ("1", "BUY", "BID", "+1"))
    sell = np.isin(s_arr, ("-1", "SELL", "ASK"))
    out[buy] = 1
    out[sell] = -1
    return out





def _empty_offer_stream() -> dict[str, np.ndarray]:
    return {
        "epoch_s": np.asarray([], dtype=np.int64),
        "available_epoch_s": np.asarray([], dtype=np.int64),
        "seq": np.asarray([], dtype=np.int64),
        "submarket_id": np.asarray([], dtype=np.int8),
        "tab_id": np.asarray([], dtype=np.int8),
        "side": np.asarray([], dtype=np.int8),
        "price_toman": np.asarray([], dtype=np.float64),
        "price_usd": np.asarray([], dtype=np.float64),
        "price": np.asarray([], dtype=np.float64),
        "qty": np.asarray([], dtype=np.float64),
    }


def normalize_offer_stream(raw: Any, source_code: str | None = None) -> dict[str, np.ndarray]:
    if not isinstance(raw, Mapping):
        return _empty_offer_stream()
    lower = {str(k).lower(): v for k, v in raw.items()}
    ep = None
    for k in ("epoch_s", "epoch", "event_epoch", "bar_epoch", "timestamp"):
        if k in lower:
            ep = _array_from_any(lower[k], np.int64)
            break
    if ep is None or len(ep) == 0:
        return _empty_offer_stream()
    n = len(ep)
    avail = _array_from_any(
        lower.get("available_epoch_s", lower.get("available_epoch", lower.get("available_at_epoch", ep))),
        np.int64,
    )
    if len(avail) != n:
        avail = ep.copy()
    seq = _array_from_any(lower.get("seq", lower.get("source_sequence", lower.get("id"))), np.int64)
    if len(seq) != n:
        seq = np.arange(n, dtype=np.int64)
    side = _parse_side_array(lower.get("side", np.ones(n, dtype=np.int8)))
    if len(side) != n:
        side = np.ones(n, dtype=np.int8)
    price = _array_from_any(lower.get("price", lower.get("price_toman", lower.get("price_usd"))), np.float64)
    if len(price) != n:
        price = np.zeros(n, dtype=np.float64)
    price_toman = _array_from_any(lower.get("price_toman", price), np.float64)
    if len(price_toman) != n:
        price_toman = price.copy()
    price_usd = _array_from_any(lower.get("price_usd", price), np.float64)
    if len(price_usd) != n:
        price_usd = price.copy()
    sub = _array_from_any(lower.get("submarket_id", lower.get("submarket", lower.get("sub"))), np.int64)
    if len(sub) != n:
        sub = np.zeros(n, dtype=np.int64)
    tab = _array_from_any(lower.get("tab_id", lower.get("tab")), np.int64)
    if len(tab) != n:
        tab = np.where(sub == 0, 0, np.where(sub == 1, 1, np.where(np.isin(sub, (2, 3)), 2, 3))).astype(np.int64)
    qty = _array_from_any(lower.get("qty", lower.get("quantity")), np.float64)
    if len(qty) != n:
        qty = np.ones(n, dtype=np.float64)
    st_raw = lower.get("settlement_term")
    tf_raw = lower.get("trade_form")
    qk_raw = lower.get("quote_kind")
    st_arr: np.ndarray | None = None
    tf_arr: np.ndarray | None = None
    qk_arr: np.ndarray | None = None
    if st_raw is not None:
        cand = np.asarray(list(st_raw) if not isinstance(st_raw, np.ndarray) else st_raw, dtype=object)
        if len(cand) == n:
            st_arr = cand
    if tf_raw is not None:
        cand = np.asarray(list(tf_raw) if not isinstance(tf_raw, np.ndarray) else tf_raw, dtype=object)
        if len(cand) == n:
            tf_arr = cand
    if qk_raw is not None:
        cand = np.asarray(list(qk_raw) if not isinstance(qk_raw, np.ndarray) else qk_raw, dtype=object)
        if len(cand) == n:
            qk_arr = cand
    ok = np.isfinite(ep) & (ep >= 0) & np.isfinite(price) & (price > 0)
    if not np.any(ok):
        return _empty_offer_stream()
    ep = ep[ok].astype(np.int64)
    avail = avail[ok].astype(np.int64)
    seq = seq[ok].astype(np.int64)
    side = side[ok].astype(np.int8)
    price = price[ok].astype(np.float64)
    price_toman = price_toman[ok].astype(np.float64)
    price_usd = price_usd[ok].astype(np.float64)
    sub = sub[ok].astype(np.int8)
    tab = tab[ok].astype(np.int8)
    qty = qty[ok].astype(np.float64)
    order = np.lexsort((seq, ep))
    ep, avail, seq, side = ep[order], avail[order], seq[order], side[order]
    price, price_toman, price_usd = price[order], price_toman[order], price_usd[order]
    sub, tab, qty = sub[order], tab[order], qty[order]
    if source_code:
        code = source_code.upper()
        if code in ("USD_HERAT", "WALLEX_PUBLIC_API", "USDT_IRT", "USDT"):
            price_toman = np.where(price_toman > 0, price_toman, price)
            price = price_toman
        elif code in ("BINANCE_PAXG_PUBLIC_API", "PAXG_USD_PROXY", "XAUUSD", "PAXG"):
            price_usd = np.where(price_usd > 0, price_usd, price)
            price = price_usd
    out_stream: dict[str, np.ndarray] = {
        "epoch_s": ep, "available_epoch_s": avail, "seq": seq,
        "submarket_id": sub, "tab_id": tab, "side": side,
        "price_toman": price_toman, "price_usd": price_usd,
        "price": price, "qty": qty,
    }
    if st_arr is not None:
        out_stream["settlement_term"] = np.asarray(
            [str(v or "") for v in st_arr[ok][order]], dtype=object
        )
    if tf_arr is not None:
        out_stream["trade_form"] = np.asarray(
            [str(v or "") for v in tf_arr[ok][order]], dtype=object
        )
    if qk_arr is not None:
        out_stream["quote_kind"] = np.asarray(
            [str(v or "") for v in qk_arr[ok][order]], dtype=object
        )
    return out_stream


def normalize_offers_collection(live_data: Any) -> dict[str, dict[str, np.ndarray]]:
    if not isinstance(live_data, Mapping):
        return {}
    raw = None
    for key in ("offers", "offer_streams", "streams"):
        if key in live_data and isinstance(live_data[key], Mapping):
            raw = live_data[key]
            break
    if raw is None:
        known = (
            "USD_HERAT", "PRIVATE_GOLD_CHANNEL", "WALLEX_PUBLIC_API",
            "USDT_IRT", "BINANCE_PAXG_PUBLIC_API", "PAXG_USD_PROXY", "XAUUSD",
        )
        raw = {k: v for k, v in live_data.items() if k in known}
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, dict[str, np.ndarray]] = {}
    for code, stream in raw.items():
        if not isinstance(stream, Mapping):
            continue
        norm = normalize_offer_stream(stream, source_code=str(code))
        if len(norm["epoch_s"]) > 0:
            out[str(code)] = norm
    return out


def slice_offers_window(
    stream: Mapping[str, np.ndarray] | None, T: int, lookback_sec: int
) -> dict[str, np.ndarray]:
    """Fast O(log N + K) causal offer window slice in ``[T - lookback_sec, T]``."""
    if not stream or len(stream.get("epoch_s", [])) == 0:
        return _empty_offer_stream()
    ep = np.asarray(stream["epoch_s"], dtype=np.int64)
    T_i = int(T)
    lo = int(np.searchsorted(ep, T_i - max(0, int(lookback_sec)), side="left"))
    hi = int(np.searchsorted(ep, T_i, side="right"))
    if hi <= lo:
        return _empty_offer_stream()
    avail = np.asarray(stream.get("available_epoch_s", ep), dtype=np.int64)
    mask = avail[lo:hi] <= T_i
    if np.all(mask):
        return {
            k: (v[lo:hi] if hasattr(v, "__len__") and not isinstance(v, (str, bytes)) and len(v) == len(ep) else v)
            for k, v in stream.items()
        }
    sel = lo + np.where(mask)[0]
    if sel.size == 0:
        return _empty_offer_stream()
    return {
        k: (v[sel] if hasattr(v, "__len__") and not isinstance(v, (str, bytes)) and len(v) == len(ep) else v)
        for k, v in stream.items()
    }


def filter_offers_causal(stream: Mapping[str, np.ndarray] | None, T: int) -> dict[str, np.ndarray]:
    if not stream or len(stream.get("epoch_s", [])) == 0:
        return _empty_offer_stream()
    ep = np.asarray(stream["epoch_s"], dtype=np.int64)
    idx_hi = int(np.searchsorted(ep, int(T), side="right"))
    if idx_hi <= 0:
        return _empty_offer_stream()
    avail = np.asarray(stream.get("available_epoch_s", ep), dtype=np.int64)
    mask = avail[:idx_hi] <= int(T)
    sel = np.where(mask)[0]
    if len(sel) == 0:
        return _empty_offer_stream()
    return {k: np.asarray(v[sel]) for k, v in stream.items()}



def _ai_snapshot_from_row(ai: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "ai_analyzed_epoch": safe_int(ai.get("analyzed_epoch"), 0),
        "ai_model_id": str(ai.get("model_id") or ""),
        "ai_relevance": str(ai.get("relevance") or "").upper(),
        "ai_category": str(ai.get("category") or "").upper(),
        "ai_xau_direction": str(ai.get("xau_direction") or "").upper(),
        "ai_iran_fx_direction": str(ai.get("iran_fx_direction") or "").upper(),
        "ai_abshodeh_direction": str(ai.get("abshodeh_direction") or "").upper(),
        "ai_herat_effective_score": safe_float(ai.get("herat_effective_score"), 0.0),
        "ai_xau_effective_score": safe_float(ai.get("xau_effective_score"), 0.0),
        "ai_escalation_level": str(ai.get("escalation_level") or "").upper(),
        "ai_impact_magnitude": safe_float(ai.get("impact_magnitude"), 0.0),
        "ai_volatility_risk": safe_float(ai.get("volatility_risk"), 0.0),
        "ai_confidence": safe_float(ai.get("confidence"), 0.0),
        "ai_prob_up": safe_float(ai.get("prob_up"), 0.0),
        "ai_prob_down": safe_float(ai.get("prob_down"), 0.0),
        "ai_prob_range": safe_float(ai.get("prob_range"), 0.0),
        "ai_action_ladder": str(ai.get("action_ladder") or "").upper(),
        "ai_event_status": str(ai.get("event_status") or "").upper(),
        "ai_market_surprise_score": safe_float(ai.get("market_surprise_score"), 0.0),
        "ai_headline_fa": str(ai.get("headline_fa") or ""),
        "ai_why_important_fa": str(ai.get("why_important_fa") or ""),
        "ai_analysis_fa": str(ai.get("gemini_analysis_fa") or ai.get("summary_fa") or ""),
    }


def resolve_causal_ai_fields(item: Mapping[str, Any], T_int: int) -> dict[str, Any]:
    """Return latest AI analysis snapshot with ``analyzed_epoch <= T_int``."""

    hist = item.get("_ai_history")
    if isinstance(hist, Sequence) and not isinstance(hist, (str, bytes)):
        best: dict[str, Any] | None = None
        for an_ep, snap in hist:
            if safe_int(an_ep, 0) <= int(T_int) and isinstance(snap, Mapping):
                best = dict(snap)
        return best or {}
    an_ep = safe_int(item.get("ai_analyzed_epoch"), 0)
    if an_ep > 0 and an_ep <= int(T_int):
        return {k: v for k, v in item.items() if str(k).startswith("ai_")}
    if an_ep == 0 and any(str(k).startswith("ai_") for k in item.keys()):
        return {k: v for k, v in item.items() if str(k).startswith("ai_")}
    return {}


def normalize_news_items(
    news: Any, *, max_analyzed_epoch: int | None = None
) -> list[dict[str, Any]]:
    if news is None:
        return []
    if (
        max_analyzed_epoch is None
        and isinstance(news, Mapping)
        and isinstance(news.get("normalized_items"), list)
    ):
        return list(news["normalized_items"])
    items: list[Any] = []
    analyses_by_cid: dict[int, Mapping[str, Any]] = {}
    analyses_hist_by_cid: dict[int, list[tuple[int, int, dict[str, Any]]]] = {}
    if isinstance(news, Mapping):
        raw_analyses = news.get("analyses")
        if isinstance(raw_analyses, Sequence) and not isinstance(raw_analyses, (str, bytes)):
            best_key_by_cid: dict[int, tuple[int, int]] = {}
            for arow in raw_analyses:
                if not isinstance(arow, Mapping):
                    continue
                an_ep = safe_int(arow.get("analyzed_epoch"), 0)
                if max_analyzed_epoch is not None and an_ep > int(max_analyzed_epoch):
                    continue
                cid = safe_int(arow.get("cluster_id"), 0)
                if cid <= 0:
                    continue
                aid = safe_int(arow.get("analysis_id"), 0)
                ak = (an_ep, aid)
                analyses_hist_by_cid.setdefault(cid, []).append(
                    (an_ep, aid, _ai_snapshot_from_row(arow))
                )
                if cid not in best_key_by_cid or ak >= best_key_by_cid[cid]:
                    best_key_by_cid[cid] = ak
                    analyses_by_cid[cid] = arow
        for key in ("raw_items", "items", "news", "clusters"):
            if key in news and isinstance(news[key], Sequence):
                items = list(news[key])
                break
    elif isinstance(news, Sequence) and not isinstance(news, (str, bytes)):
        items = list(news)
    for cid_k, hist_rows in analyses_hist_by_cid.items():
        hist_rows.sort(key=lambda t: (t[0], t[1]))
    out: list[dict[str, Any]] = []
    for idx, raw in enumerate(items):
        if not isinstance(raw, Mapping):
            continue
        pub = safe_int(raw.get(
            "published_epoch",
            raw.get("pub_epoch", raw.get("first_seen_epoch", raw.get("analyzed_epoch", 0))),
        ))
        if pub <= 0:
            avail0 = safe_int(raw.get("available_epoch", raw.get("fetched_epoch", 0)))
            if avail0 > 180:
                pub = avail0 - 180
            else:
                continue
        available = max(
            pub + 180,
            safe_int(raw.get("fetched_epoch"), 0),
            safe_int(raw.get("available_epoch"), 0),
        )
        title = str(raw.get("title_norm") or raw.get("title") or raw.get("title_fa") or raw.get("title_text") or raw.get("canonical_title") or "")
        body = str(raw.get("body") or raw.get("summary") or raw.get("description") or raw.get("canonical_body") or "")
        raw_cid = raw.get("cluster_id")
        cid_int = safe_int(raw_cid, 0)
        if cid_int > 0:
            cid_val: Any = cid_int
        elif isinstance(raw_cid, str) and raw_cid.strip() and not raw_cid.strip().lstrip("+-").isdigit():
            cid_val = raw_cid.strip()
        else:
            cid_val = f"unclustered_{safe_int(raw.get('raw_id'), idx + 1)}_{idx}"
        rec = dict(raw)
        rec.update({
            "raw_id": raw.get("raw_id", idx + 1),
            "published_epoch": pub,
            "available_epoch": available,
            "effective_pub_epoch": available,
            "title": title,
            "body": body,
            "domain": str(raw.get("domain") or "IRAN").upper(),
            "source_id": str(raw.get("source_id") or ""),
            "cluster_id": cid_val,
        })
        ai = analyses_by_cid.get(cid_int) if cid_int > 0 else None
        if ai is not None:
            rec.update(_ai_snapshot_from_row(ai))
        if cid_int > 0 and cid_int in analyses_hist_by_cid:
            rec["_ai_history"] = [
                (ep, snap) for ep, _aid, snap in analyses_hist_by_cid[cid_int]
            ]
        out.append(rec)
    out.sort(key=lambda r: (int(r["published_epoch"]), safe_int(r.get("raw_id"))))
    return out


def normalize_macro_events(macro: Any) -> list[dict[str, Any]]:
    if macro is None:
        return []
    events: Sequence[Any] = ()
    if isinstance(macro, Mapping):
        if "events" in macro and isinstance(macro["events"], Sequence):
            events = macro["events"]
        else:
            return []
    elif isinstance(macro, Sequence) and not isinstance(macro, (str, bytes)):
        events = macro
    out: list[dict[str, Any]] = []
    for idx, raw in enumerate(events):
        if not isinstance(raw, Mapping):
            continue
        ep = safe_int(raw.get("event_epoch", raw.get("scheduled_epoch", raw.get("epoch", 0))))
        if ep <= 0:
            continue
        rec = dict(raw)
        rec.update({
            "event_id": str(raw.get("event_id") or f"ev_{idx}"),
            "event_epoch": ep,
            "event_category": str(raw.get("event_category") or raw.get("category") or ""),
            "importance": str(raw.get("importance") or ""),
            "archetype": str(raw.get("archetype") or ""),
            "title_en": str(raw.get("title_en") or raw.get("title") or ""),
            "country": str(raw.get("country") or ""),
        })
        out.append(rec)
    out.sort(key=lambda r: int(r["event_epoch"]))
    return out


# ---------------------------------------------------------------------------
# Prediction / result dataclasses (exact db_store column names)
# ---------------------------------------------------------------------------
def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(float(x) / math.sqrt(2.0)))


def probabilities_from_prediction(
    pred_bps: float, sigma_bps: float, *,
    deadband_bps: float = DEFAULT_FLAT_THRESH_BPS,
    q10: float | None = None, q50: float | None = None, q90: float | None = None,
) -> tuple[float, float, float]:
    """Return (p_up, p_down, p_flat) summing to exactly 1.0."""

    p = safe_float(pred_bps, 0.0)
    sig = max(MIN_SIGMA_BPS, safe_float(sigma_bps, MIN_SIGMA_BPS))
    db = max(0.0, safe_float(deadband_bps, DEFAULT_FLAT_THRESH_BPS))
    z_hi = (db - p) / sig
    z_lo = (-db - p) / sig
    p_flat = max(0.0, _norm_cdf(z_hi) - _norm_cdf(z_lo))
    p_up = max(0.0, 1.0 - _norm_cdf(z_hi))
    p_down = max(0.0, _norm_cdf(z_lo))
    total = p_up + p_down + p_flat
    if not math.isfinite(total) or total <= 1e-12:
        return 0.0, 0.0, 1.0
    return round(p_up / total, 6), round(p_down / total, 6), round(p_flat / total, 6)


def direction_label(pred_bps: float, deadband_bps: float = DEFAULT_FLAT_THRESH_BPS) -> str:
    p = safe_float(pred_bps, 0.0)
    if p >= deadband_bps:
        return "UP"
    if p <= -deadband_bps:
        return "DOWN"
    return "FLAT"


def quantiles_from_pred(pred_bps: float, sigma_bps: float, *,
                        q10: float | None = None, q50: float | None = None,
                        q90: float | None = None, z: float = 1.2816) -> tuple[float, float, float, float]:
    p = safe_float(pred_bps, 0.0)
    sig = max(MIN_SIGMA_BPS, safe_float(sigma_bps, MIN_SIGMA_BPS))
    a = p - z * sig if q10 is None else safe_float(q10, p - z * sig)
    b = p if q50 is None else safe_float(q50, p)
    c = p + z * sig if q90 is None else safe_float(q90, p + z * sig)
    if a > b:
        a = b
    if c < b:
        c = b
    sig_out = max(MIN_SIGMA_BPS, (c - a) / 2.5631)
    return float(a), float(b), float(c), float(sig_out)


def confidence_from_pred(pred_bps: float, sigma_bps: float) -> float:
    p = abs(safe_float(pred_bps, 0.0))
    s = max(MIN_SIGMA_BPS, safe_float(sigma_bps, MIN_SIGMA_BPS))
    return float(clip(1.0 - math.exp(-p / s), 0.0, 1.0))



@dataclass
class HorizonPrediction:
    """One horizon prediction matching ``db_store`` signal table columns."""

    origin_epoch: int
    split_tag: str
    spot_price: float
    horizon_min: int
    ttl_sec: int
    expires_epoch: int
    model_name: str
    direction: str
    pred_return_bps: float
    pred_delta: float
    q10_bps: float
    q50_bps: float
    q90_bps: float
    sigma_bps: float
    confidence: float
    p_up: float = 0.0
    p_down: float = 0.0
    p_flat: float = 1.0
    regime_tag: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    is_weekend_closed: int = 0

    def to_row(self, desk_key: str) -> dict[str, Any]:
        key = str(desk_key).strip().upper()
        price_col = "spot_price_usd" if key == "XAU" else "spot_price_toman"
        delta_col = "pred_delta_usd" if key == "XAU" else "pred_delta_toman"
        payload = dict(self.payload)
        payload.setdefault("p_up", float(self.p_up))
        payload.setdefault("p_down", float(self.p_down))
        payload.setdefault("p_flat", float(self.p_flat))
        if key == "XAU":
            payload.setdefault("is_weekend_closed", int(self.is_weekend_closed))
        return {
            "origin_epoch": int(self.origin_epoch),
            "split_tag": str(self.split_tag),
            price_col: float(self.spot_price),
            "horizon_min": int(self.horizon_min),
            "ttl_sec": int(self.ttl_sec),
            "expires_epoch": int(self.expires_epoch),
            "model_name": str(self.model_name),
            "direction": str(self.direction),
            "pred_return_bps": float(self.pred_return_bps),
            delta_col: float(self.pred_delta),
            "q10_bps": float(self.q10_bps),
            "q50_bps": float(self.q50_bps),
            "q90_bps": float(self.q90_bps),
            "sigma_bps": float(self.sigma_bps),
            "confidence": float(self.confidence),
            "regime_tag": str(self.regime_tag or ""),
            "payload_json": canonical_json_safe(payload),
        }

    def to_compact(self) -> dict[str, Any]:
        return {
            "horizon_min": int(self.horizon_min),
            "model_name": self.model_name,
            "direction": self.direction,
            "pred_return_bps": round(float(self.pred_return_bps), 4),
            "q10_bps": round(float(self.q10_bps), 4),
            "q50_bps": round(float(self.q50_bps), 4),
            "q90_bps": round(float(self.q90_bps), 4),
            "sigma_bps": round(float(self.sigma_bps), 4),
            "confidence": round(float(self.confidence), 4),
            "p_up": float(self.p_up),
            "p_down": float(self.p_down),
            "p_flat": float(self.p_flat),
            "is_weekend_closed": int(self.is_weekend_closed),
        }


@dataclass
class DeskTickResult:
    desk_key: str
    origin_epoch: int
    split_tag: str
    spot_price: float
    is_weekend_closed: int = 0
    pod_signals: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    desk_brain_signals: list[dict[str, Any]] = field(default_factory=list)
    predictions: dict[int, HorizonPrediction] = field(default_factory=dict)
    b0_predictions: dict[int, HorizonPrediction] = field(default_factory=dict)
    relay_summary: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        tables = dict(self.pod_signals)
        tables["desk_brain_signals"] = list(self.desk_brain_signals)
        pod_aliases = {
            "pod1": tables.get("pod1_tech_signals", []),
            "pod2": tables.get("pod2_pattern_signals", []),
            "pod3": tables.get("pod3_news_signals", []),
            "pod4": tables.get("pod4_time_signals", []),
            "desk_brain": list(self.desk_brain_signals),
        }
        relay_map = dict(self.relay_summary)
        relay_rows = [dict(info) for info in relay_map.values() if isinstance(info, Mapping)]
        b0_objs = self.b0_predictions if self.b0_predictions else self.predictions
        return {
            "desk_key": self.desk_key,
            "origin_epoch": int(self.origin_epoch),
            "split_tag": self.split_tag,
            "spot_price": float(self.spot_price),
            "is_weekend_closed": int(self.is_weekend_closed),
            "pod_signals": pod_aliases,
            "pod_tables": {k: v for k, v in tables.items() if k != "desk_brain_signals"},
            "desk_brain_signals": list(self.desk_brain_signals),
            "tables": tables,
            "predictions": {str(h): p.to_compact() for h, p in self.predictions.items()},
            "prediction_objects": self.predictions,
            "b0_predictions": {str(h): p.to_compact() for h, p in b0_objs.items()},
            "b0_prediction_objects": b0_objs,
            "relay_summary": relay_map,
            "relay_rows": relay_rows,
            "meta": self.meta,
            "signals": [r for rows in tables.values() for r in rows],
        }



def make_horizon_prediction(
    *, desk_key: str, origin_epoch: int, spot_price: float, horizon_min: int,
    model_name: str, pred_bps: float, sigma_bps: float,
    q10_bps: float | None = None, q50_bps: float | None = None, q90_bps: float | None = None,
    payload: Mapping[str, Any] | None = None, regime_tag: str = "",
    is_weekend_closed: int = 0, confidence: float | None = None,
    deadband_bps: float = DEFAULT_FLAT_THRESH_BPS,
    force_zero: bool = False,
) -> HorizonPrediction:
    T = int(origin_epoch)
    h = int(horizon_min)
    ttl = ttl_for_horizon(h)
    expires = T + ttl
    if force_zero or int(is_weekend_closed):
        p = a = b = c = sig = 0.0
        direction = "FLAT"
        p_up = p_down = 0.0
        p_flat = 1.0
        conf = 0.0
    else:
        p = safe_float(pred_bps, 0.0)
        sig_in = max(MIN_SIGMA_BPS, safe_float(sigma_bps, MIN_SIGMA_BPS))
        a, b, c, sig = quantiles_from_pred(p, sig_in, q10=q10_bps, q50=q50_bps, q90=q90_bps)
        p = float(clip(b, a, c))
        direction = direction_label(p, deadband_bps)
        p_up, p_down, p_flat = probabilities_from_prediction(
            p, sig, deadband_bps=deadband_bps, q10=a, q50=b, q90=c
        )
        conf = confidence_from_pred(p, sig) if confidence is None else float(clip(confidence, 0.0, 1.0))
    step = safe_float(spot_price, 0.0)
    delta = step * p / 1e4 if step > 0 else 0.0
    return HorizonPrediction(
        origin_epoch=T, split_tag=split_tag_for_epoch(T), spot_price=step,
        horizon_min=h, ttl_sec=ttl, expires_epoch=expires,
        model_name=str(model_name), direction=direction,
        pred_return_bps=float(p), pred_delta=float(delta),
        q10_bps=float(a), q50_bps=float(b), q90_bps=float(c),
        sigma_bps=float(sig), confidence=float(conf),
        p_up=float(p_up), p_down=float(p_down), p_flat=float(p_flat),
        regime_tag=str(regime_tag or ""), payload=dict(payload or {}),
        is_weekend_closed=int(is_weekend_closed),
    )


def compact_relay_summary(
    *, desk_key: str, origin_epoch: int, split_tag: str, horizon_min: int,
    tier: str, desk_model_name: str, expires_epoch: int, ttl_sec: int,
    pred_bps: float, sigma_bps: float, direction: str, confidence: float,
    q10_bps: float = 0.0, q50_bps: float = 0.0, q90_bps: float = 0.0,
    is_weekend_closed: int = 0, news_active: int = 0, macro_active: int = 0,
) -> dict[str, Any]:
    age = max(0, int(origin_epoch) - int(origin_epoch))
    denom = max(1, int(ttl_sec))
    return {
        "master_origin_epoch": int(origin_epoch),
        "split_tag": split_tag,
        "horizon_min": int(horizon_min),
        "desk_key": str(desk_key).upper(),
        "tier": str(tier),
        "desk_model_name": str(desk_model_name),
        "desk_origin_epoch": int(origin_epoch),
        "desk_expires_epoch": int(expires_epoch),
        "ttl_sec": int(ttl_sec),
        "age_sec": age,
        "remaining_frac": 1.0,
        "is_fresh": 1,
        "is_weekend_closed": int(is_weekend_closed),
        "pred_simple_bps": float(pred_bps),
        "pred_log_bps": float(pred_bps),
        "q10_log_bps": float(q10_bps),
        "q50_log_bps": float(q50_bps),
        "q90_log_bps": float(q90_bps),
        "sigma_bps": float(sigma_bps),
        "confidence": float(confidence),
        "direction": str(direction),
        "news_active": int(news_active),
        "macro_active": int(macro_active),
        "payload_json": canonical_json_safe({
            "desk_key": str(desk_key).upper(),
            "model_name": desk_model_name,
            "is_weekend_closed": int(is_weekend_closed),
        }),
    }



# ---------------------------------------------------------------------------
# B0 Huber combiner + vol-stratified conformal bands
# ---------------------------------------------------------------------------
class B0HuberCombiner:
    """Regularized Huber combiner on standardized features (pure numpy fallback)."""

    def __init__(
        self,
        alpha: float = 200.0,
        epsilon: float = 1.35,
        *,
        vol_norm_target: bool = False,
        exempt_rare_indices: Sequence[int] = (),
        zero_indices: Sequence[int] = (),
        shrink_intercept: bool = False,
    ) -> None:
        self.alpha = float(alpha)
        self.epsilon = float(epsilon)
        self.vol_norm_target = bool(vol_norm_target)
        self.exempt_rare_indices = tuple(int(i) for i in (exempt_rare_indices or ()))
        self.zero_indices = tuple(int(i) for i in (zero_indices or ()))
        self.shrink_intercept = bool(shrink_intercept)
        self.mean: np.ndarray | None = None
        self.std: np.ndarray | None = None
        self.coef_: np.ndarray | None = None
        self.y_mean: float = 0.0
        self.intercept_: float = 0.0
        self.used_vol_norm: bool = False
        self.kind = "unfitted"

    def fit(
        self, X: np.ndarray, y: np.ndarray, vol: np.ndarray | None = None
    ) -> "B0HuberCombiner":
        X = np.asarray(X, dtype=np.float64)
        y = np.asarray(y, dtype=np.float64)
        if X.ndim == 1:
            X = X.reshape(-1, 1)
        ok = np.isfinite(y) & np.all(np.isfinite(X), axis=1)
        v_arr: np.ndarray | None = None
        if self.vol_norm_target and vol is not None:
            vc = np.asarray(vol, dtype=np.float64)
            if len(vc) == len(y):
                ok = ok & np.isfinite(vc)
                v_arr = np.maximum(vc[ok], MIN_SIGMA_BPS)
        X, y = X[ok], y[ok]
        d = X.shape[1] if X.ndim == 2 else 0
        if len(y) < 5 or d == 0:
            self.mean = np.zeros(max(d, 0))
            self.std = np.ones(max(d, 0))
            self.coef_ = np.zeros(max(d, 0))
            self.y_mean = float(np.mean(y)) if len(y) else 0.0
            self.intercept_ = self.y_mean
            self.used_vol_norm = False
            self.kind = "zero"
            return self
        if v_arr is not None:
            yf = y / v_arr
            self.used_vol_norm = True
        else:
            yf = y
            self.used_vol_norm = False
        self.mean = X.mean(axis=0)
        sd_raw = X.std(axis=0)
        bad = ~np.isfinite(sd_raw) | (sd_raw < 1e-4)
        if len(X) >= 100:
            min_support = max(5, int(0.005 * len(X)))
            med = np.median(X, axis=0)
            support = np.sum(np.abs(X - med[None, :]) > 1e-9, axis=0)
            support_bad = support < min_support
            for idx in self.exempt_rare_indices:
                if 0 <= idx < d and sd_raw[idx] >= 1e-4 and support[idx] >= 3:
                    support_bad[idx] = False
            bad = bad | support_bad
        for idx in self.zero_indices:
            if 0 <= idx < d:
                bad[idx] = True
        self.std = np.where(bad, 0.0, sd_raw)
        active = self.std > 1e-12
        denom = np.where(active, self.std, 1.0)
        Xs = np.where(active, np.clip((X - self.mean) / denom, -5.0, 5.0), 0.0)
        self.y_mean = float(np.mean(yf))
        yc = yf - self.y_mean
        Huber, Ridge = _import_sklearn_linear()
        if Huber is not None:
            try:
                m = Huber(alpha=self.alpha, epsilon=self.epsilon, max_iter=1000)
                m.fit(Xs, yc)
                coef = np.asarray(m.coef_, dtype=np.float64).copy()
                coef[~active] = 0.0
                self.coef_ = coef
                raw_int = float(self.y_mean + safe_float(getattr(m, "intercept_", 0.0), 0.0))
                if self.shrink_intercept:
                    shrink_fac = float(len(y)) / (float(len(y)) + 5.0 * max(self.alpha, 1.0))
                    raw_int = float(raw_int * shrink_fac)
                self.intercept_ = raw_int
                self.kind = "huber"
                return self
            except Exception:
                pass
        if Ridge is not None:
            try:
                m = Ridge(alpha=self.alpha, fit_intercept=True)
                m.fit(Xs, yc)
                coef = np.asarray(m.coef_, dtype=np.float64).copy()
                coef[~active] = 0.0
                self.coef_ = coef
                raw_int = float(self.y_mean + safe_float(getattr(m, "intercept_", 0.0), 0.0))
                if self.shrink_intercept:
                    shrink_fac = float(len(y)) / (float(len(y)) + 5.0 * max(self.alpha, 1.0))
                    raw_int = float(raw_int * shrink_fac)
                self.intercept_ = raw_int
                self.kind = "ridge"
                return self
            except Exception:
                pass
        w = np.zeros(d, dtype=np.float64)
        b_int = 0.0
        A_reg = np.eye(d) * max(self.alpha, 1e-6)
        mad0 = float(np.median(np.abs(yc - np.median(yc))))
        sigma = max(1.4826 * mad0, 1e-3)
        for _ in range(40):
            resid = yc - (Xs @ w + b_int)
            mad = float(np.median(np.abs(resid)))
            if math.isfinite(mad) and mad > 1e-6:
                sigma = max(1.4826 * mad, 1e-3)
            scaled_r = np.abs(resid) / sigma
            weights = np.where(
                scaled_r <= self.epsilon,
                1.0,
                self.epsilon / np.maximum(scaled_r, 1e-9),
            )
            w_sum = max(float(np.sum(weights)), 1e-9)
            b_new = float(np.sum(weights * (yc - Xs @ w)) / w_sum)
            Xw = Xs * weights[:, None]
            try:
                w_new = np.linalg.solve(Xs.T @ Xw + A_reg, Xw.T @ (yc - b_new))
            except np.linalg.LinAlgError:
                w_new = np.linalg.lstsq(Xs.T @ Xw + A_reg, Xw.T @ (yc - b_new), rcond=None)[0]
            if max(float(np.max(np.abs(w_new - w))), abs(b_new - b_int)) < 1e-7:
                w, b_int = w_new, b_new
                break
            w, b_int = w_new, b_new
        w = np.asarray(w, dtype=np.float64)
        w[~active] = 0.0
        self.coef_ = w
        raw_int = float(self.y_mean + b_int)
        if self.shrink_intercept:
            shrink_fac = float(len(y)) / (float(len(y)) + 5.0 * max(self.alpha, 1.0))
            raw_int = float(raw_int * shrink_fac)
        self.intercept_ = raw_int
        self.kind = "numpy_huber"
        return self

    def predict(self, X: np.ndarray, vol: np.ndarray | float | None = None) -> np.ndarray:
        X = np.asarray(X, dtype=np.float64)
        if X.ndim == 1:
            X = X.reshape(1, -1)
        if self.coef_ is None or self.mean is None or self.std is None:
            return np.zeros(len(X), dtype=np.float64)
        active = self.std > 1e-12
        denom = np.where(active, self.std, 1.0)
        Xs = np.where(active, np.clip((X - self.mean) / denom, -5.0, 5.0), 0.0)
        out = self.intercept_ + Xs @ self.coef_
        if self.used_vol_norm and vol is not None:
            v = np.maximum(np.asarray(vol, dtype=np.float64), MIN_SIGMA_BPS)
            if v.ndim == 0:
                out = out * float(v)
            else:
                out = out * v[:len(out)]
        return out

    def to_state(self) -> dict[str, Any]:
        return {
            "alpha": self.alpha, "epsilon": self.epsilon,
            "vol_norm_target": self.vol_norm_target,
            "exempt_rare_indices": list(self.exempt_rare_indices),
            "zero_indices": list(self.zero_indices),
            "shrink_intercept": bool(self.shrink_intercept),
            "used_vol_norm": self.used_vol_norm,
            "mean": None if self.mean is None else self.mean.tolist(),
            "std": None if self.std is None else self.std.tolist(),
            "coef": None if self.coef_ is None else self.coef_.tolist(),
            "y_mean": self.y_mean,
            "intercept_": self.intercept_,
            "kind": self.kind,
        }

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> "B0HuberCombiner":
        obj = cls(
            alpha=safe_float(state.get("alpha"), 200.0),
            epsilon=safe_float(state.get("epsilon"), 1.35),
            vol_norm_target=bool(state.get("vol_norm_target", False)),
            exempt_rare_indices=state.get("exempt_rare_indices") or (),
            zero_indices=state.get("zero_indices") or (),
            shrink_intercept=bool(state.get("shrink_intercept", False)),
        )
        obj.mean = None if state.get("mean") is None else np.asarray(state["mean"], dtype=np.float64)
        obj.std = None if state.get("std") is None else np.asarray(state["std"], dtype=np.float64)
        obj.coef_ = None if state.get("coef") is None else np.asarray(state["coef"], dtype=np.float64)
        obj.y_mean = safe_float(state.get("y_mean"), 0.0)
        obj.intercept_ = safe_float(state.get("intercept_", obj.y_mean), obj.y_mean)
        obj.used_vol_norm = bool(state.get("used_vol_norm", False))
        obj.kind = str(state.get("kind") or "unfitted")
        return obj


def select_b0_alpha_oof(
    X5: np.ndarray, y: np.ndarray, ev: np.ndarray, max_abs: np.ndarray,
    fit5_idx: np.ndarray, purge_5: int, *,
    exempt_rare_indices: Sequence[int] = (),
    zero_indices: Sequence[int] = (),
    origins: np.ndarray | None = None,
    horizon_min: int = 0,
    alpha_grid: Sequence[float] = (200.0, 600.0, 1800.0, 5000.0),
    epsilon: float = 1.35,
) -> tuple[B0HuberCombiner, np.ndarray, np.ndarray, float, dict[str, float]]:
    """Select B0HuberCombiner alpha via purged expanding OOF normalized MAE."""

    L = len(fit5_idx)
    blocks: list[tuple[np.ndarray, np.ndarray]] = []
    use_ts_purge = (
        origins is not None
        and len(origins) == len(y)
        and int(horizon_min) > 0
    )

    def _split_block(c_tr: int, c_hi: int) -> tuple[np.ndarray, np.ndarray] | None:
        idx_b = fit5_idx[c_tr + purge_5:c_hi]
        if len(idx_b) == 0:
            return None
        if use_ts_purge and origins is not None:
            t_cut = int(origins[idx_b[0]])
            cand_tr = fit5_idx[:c_tr + purge_5]
            tr_b = cand_tr[(origins[cand_tr].astype(np.int64) + int(horizon_min) * 60) < t_cut]
        else:
            tr_b = fit5_idx[:c_tr]
        if len(tr_b) >= 5:
            return (tr_b, idx_b)
        return None

    if L >= 120 + 3 * purge_5:
        c0 = int(L * 0.25)
        c1 = int(L * 0.50)
        c2 = int(L * 0.75)
        for c_tr, c_hi in ((c0, c1), (c1, c2), (c2, L)):
            blk = _split_block(c_tr, c_hi)
            if blk is not None:
                blocks.append(blk)
    elif L >= 80 + 2 * purge_5:
        c1 = int(L * 0.40)
        c2 = int(L * 0.70)
        for c_tr, c_hi in ((c1, c2), (c2, L)):
            blk = _split_block(c_tr, c_hi)
            if blk is not None:
                blocks.append(blk)
    elif L >= 40 + purge_5:
        cut5 = int(L * 0.65)
        blk = _split_block(cut5, L)
        if blk is not None and len(blk[1]) >= 10:
            blocks.append(blk)

    if not blocks:
        m5 = B0HuberCombiner(
            alpha=600.0, epsilon=epsilon, vol_norm_target=True,
            exempt_rare_indices=exempt_rare_indices, zero_indices=zero_indices,
            shrink_intercept=True,
        ).fit(X5[fit5_idx], y[fit5_idx], vol=ev[fit5_idx])
        p_cal = np.clip(m5.predict(X5[fit5_idx], vol=ev[fit5_idx]), -max_abs[fit5_idx], max_abs[fit5_idx])
        return m5, fit5_idx, p_cal, 600.0, {}

    oof_mae_by_alpha: dict[str, float] = {}
    best_alpha = float(alpha_grid[0])
    best_obj = float("inf")
    best_cal_idx = fit5_idx
    best_p_cal = np.zeros(len(fit5_idx), dtype=np.float64)
    for cand in alpha_grid:
        ca = float(cand)
        parts_idx: list[np.ndarray] = []
        parts_p: list[np.ndarray] = []
        for tr_b, idx_b in blocks:
            mb = B0HuberCombiner(
                alpha=ca, epsilon=epsilon, vol_norm_target=True,
                exempt_rare_indices=exempt_rare_indices, zero_indices=zero_indices,
                shrink_intercept=True,
            ).fit(X5[tr_b], y[tr_b], vol=ev[tr_b])
            parts_idx.append(idx_b)
            parts_p.append(np.clip(mb.predict(X5[idx_b], vol=ev[idx_b]), -max_abs[idx_b], max_abs[idx_b]))
        cal_idx = np.concatenate(parts_idx)
        p_cal = np.concatenate(parts_p)
        err_n = np.abs(y[cal_idx] - p_cal) / np.maximum(ev[cal_idx], MIN_SIGMA_BPS)
        score = float(np.mean(err_n[np.isfinite(err_n)])) if np.any(np.isfinite(err_n)) else float("inf")
        oof_mae_by_alpha[f"{ca:g}"] = round(score, 6)
        obj = score - 1e-5 * math.log(max(ca, 1.0))
        if obj < best_obj:
            best_obj = obj
            best_alpha = ca
            best_cal_idx = cal_idx
            best_p_cal = p_cal

    m5 = B0HuberCombiner(
        alpha=best_alpha, epsilon=epsilon, vol_norm_target=True,
        exempt_rare_indices=exempt_rare_indices, zero_indices=zero_indices,
        shrink_intercept=True,
    ).fit(X5[fit5_idx], y[fit5_idx], vol=ev[fit5_idx])
    return m5, best_cal_idx, best_p_cal, float(best_alpha), oof_mae_by_alpha



def vol_stratified_conformal(
    train_resid: np.ndarray, train_vol: np.ndarray, train_vol_mult: np.ndarray,
    test_mid: np.ndarray, test_vol: np.ndarray, test_vol_mult: np.ndarray,
    *, normalized: bool = False,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Vol-stratified conformal q10/q50/q90 bands around ``test_mid``."""

    tr_resid = np.asarray(train_resid, dtype=np.float64)
    tr_vol = np.asarray(train_vol, dtype=np.float64)
    tr_vm = np.asarray(train_vol_mult, dtype=np.float64)
    test_mid = np.atleast_1d(np.asarray(test_mid, dtype=np.float64))
    test_vol = np.atleast_1d(np.asarray(test_vol, dtype=np.float64))
    test_vol_mult = np.atleast_1d(np.asarray(test_vol_mult, dtype=np.float64))
    n_te = len(test_mid)
    ok = np.isfinite(tr_resid) & np.isfinite(tr_vol)
    r_pool = tr_resid[ok]
    if normalized:
        min_q = 0.25
        if len(r_pool) >= 10:
            n_g = len(r_pool)
            q_lo_g = max(0.0, 0.10 - 0.90 / max(n_g, 1))
            q_hi_g = min(1.0, 0.90 * (1.0 + 1.0 / max(n_g, 1)))
            gq10 = min(-min_q, float(np.quantile(r_pool, q_lo_g)))
            gq90 = max(min_q, float(np.quantile(r_pool, q_hi_g)))
        else:
            gq10, gq90 = -1.2816, 1.2816
        if int(ok.sum()) >= 40:
            qs = np.quantile(tr_vol[ok], np.linspace(0.0, 1.0, 5))
            edges = np.unique(np.round(qs, 3))
        else:
            edges = np.asarray([-1e18, 1e18], dtype=np.float64)
        if len(edges) < 3:
            bounds = [(-1e18, 1e18)]
        else:
            bounds = [(edges[i], edges[i + 1]) for i in range(len(edges) - 1)]
            bounds[0] = (-1e18, bounds[0][1])
            bounds[-1] = (bounds[-1][0], 1e18)
        strata: list[dict[str, float]] = []
        for k, (lo, hi) in enumerate(bounds):
            m = ok & (tr_vol >= lo) if k == len(bounds) - 1 else ok & (tr_vol >= lo) & (tr_vol < hi)
            n_s = int(m.sum())
            if n_s >= 10:
                rr = tr_resid[m]
                q_lo_s = max(0.0, 0.10 - 0.90 / max(n_s, 1))
                q_hi_s = min(1.0, 0.90 * (1.0 + 1.0 / max(n_s, 1)))
                e10 = min(0.0, float(np.quantile(rr, q_lo_s)))
                e90 = max(0.0, float(np.quantile(rr, q_hi_s)))
                q10s = (n_s * e10 + CONFORMAL_SHRINK_W * gq10) / (n_s + CONFORMAL_SHRINK_W)
                q90s = (n_s * e90 + CONFORMAL_SHRINK_W * gq90) / (n_s + CONFORMAL_SHRINK_W)
            else:
                q10s, q90s = gq10, gq90
            strata.append({"lo": float(lo), "hi": float(hi), "q10": q10s, "q90": q90s})
        vm_fin = tr_vm[np.isfinite(tr_vm) & (tr_vm > 1e-6)]
        scale = float(np.median(vm_fin)) if len(vm_fin) else MIN_SIGMA_BPS
        scale = max(scale, MIN_SIGMA_BPS)
        q10_out = np.empty(n_te, dtype=np.float64)
        q50_out = np.empty(n_te, dtype=np.float64)
        q90_out = np.empty(n_te, dtype=np.float64)
        for j in range(n_te):
            v = float(test_vol[j]) if j < len(test_vol) else 0.0
            st = strata[-1]
            for s in strata:
                if s["lo"] <= v < s["hi"]:
                    st = s
                    break
            vm = float(test_vol_mult[j]) if j < len(test_vol_mult) else scale
            vm = clip(max(MIN_SIGMA_BPS, vm), 0.35 * scale, 4.0 * scale)
            mid = float(test_mid[j])
            q10_out[j] = mid + vm * st["q10"]
            q90_out[j] = mid + vm * st["q90"]
            q50_out[j] = mid
        q10_out = np.minimum(q10_out, q50_out)
        q90_out = np.maximum(q90_out, q50_out)
        sigma = np.maximum(MIN_SIGMA_BPS, (q90_out - q10_out) / 2.5631)
        return q10_out, q50_out, q90_out, sigma

    if len(r_pool) >= 10:
        n_g = len(r_pool)
        q_lo_g = max(0.0, 0.10 - 0.90 / max(n_g, 1))
        q_hi_g = min(1.0, 0.90 * (1.0 + 1.0 / max(n_g, 1)))
        gq10 = min(-MIN_SIGMA_BPS, float(np.quantile(r_pool, q_lo_g)))
        gq90 = max(MIN_SIGMA_BPS, float(np.quantile(r_pool, q_hi_g)))
    else:
        gq10, gq90 = -30.0, 30.0
    if int(ok.sum()) >= 40:
        qs = np.quantile(tr_vol[ok], np.linspace(0.0, 1.0, 5))
        edges = np.unique(np.round(qs, 3))
    else:
        edges = np.asarray([-1e18, 1e18], dtype=np.float64)
    if len(edges) < 3:
        bounds = [(-1e18, 1e18)]
    else:
        bounds = [(edges[i], edges[i + 1]) for i in range(len(edges) - 1)]
        bounds[0] = (-1e18, bounds[0][1])
        bounds[-1] = (bounds[-1][0], 1e18)
    strata = []
    for k, (lo, hi) in enumerate(bounds):
        m = ok & (tr_vol >= lo) if k == len(bounds) - 1 else ok & (tr_vol >= lo) & (tr_vol < hi)
        n_s = int(m.sum())
        if n_s >= 10:
            rr = tr_resid[m]
            q_lo_s = max(0.0, 0.10 - 0.90 / max(n_s, 1))
            q_hi_s = min(1.0, 0.90 * (1.0 + 1.0 / max(n_s, 1)))
            e10 = min(0.0, float(np.quantile(rr, q_lo_s)))
            e90 = max(0.0, float(np.quantile(rr, q_hi_s)))
            q10s = (n_s * e10 + CONFORMAL_SHRINK_W * gq10) / (n_s + CONFORMAL_SHRINK_W)
            q90s = (n_s * e90 + CONFORMAL_SHRINK_W * gq90) / (n_s + CONFORMAL_SHRINK_W)
        else:
            q10s, q90s = gq10, gq90
        strata.append({"lo": float(lo), "hi": float(hi), "q10": q10s, "q90": q90s})
    # Avoid double-scaling: if already stratified into multiple vol strata, apply
    # only a gentle bounded relative adjustment instead of multiplying by vm/scale^2.
    scale = float(np.sqrt(np.mean(np.square(tr_vm)))) if len(tr_vm) else 1.0
    scale = scale if scale > 1e-6 else 1.0
    use_vm_scale = len(strata) == 1
    q10_out = np.empty(n_te, dtype=np.float64)
    q50_out = np.empty(n_te, dtype=np.float64)
    q90_out = np.empty(n_te, dtype=np.float64)
    for j in range(n_te):
        v = float(test_vol[j]) if j < len(test_vol) else 0.0
        st = strata[-1]
        for s in strata:
            if s["lo"] <= v < s["hi"]:
                st = s
                break
        vm = float(test_vol_mult[j]) if j < len(test_vol_mult) else scale
        cm = clip(vm / scale, 0.4, 2.0) if use_vm_scale else 1.0
        mid = float(test_mid[j])
        q10_out[j] = mid + cm * st["q10"]
        q90_out[j] = mid + cm * st["q90"]
        # Preserve point prediction mid; never inject noisy stratum residual medians into q50.
        q50_out[j] = mid
    q10_out = np.minimum(q10_out, q50_out)
    q90_out = np.maximum(q90_out, q50_out)
    sigma = np.maximum(MIN_SIGMA_BPS, (q90_out - q10_out) / 2.5631)
    return q10_out, q50_out, q90_out, sigma



class TabularRidgeModel:
    """Pure-NumPy winsorized ridge (serializable plain state)."""

    def __init__(self, alpha: float = 60.0, fit_intercept: bool = True,
                 clip_scale: float = 3.5, zero_row_preserve: bool = False,
                 nonneg_indices: Sequence[int] | None = None,
                 zero_indices: Sequence[int] | None = None) -> None:
        self.alpha = float(alpha)
        self.fit_intercept = bool(fit_intercept)
        self.clip_scale = float(clip_scale)
        self.zero_row_preserve = bool(zero_row_preserve)
        self.nonneg_indices = tuple(int(i) for i in (nonneg_indices or ()))
        self.zero_indices = tuple(int(i) for i in (zero_indices or ()))
        self.mean: np.ndarray | None = None
        self.scale: np.ndarray | None = None
        self.coef: np.ndarray | None = None
        self.intercept: float = 0.0
        self.pred_clip: float = 100.0
        self.n_features: int = 0

    def fit(self, X: np.ndarray, y: np.ndarray) -> "TabularRidgeModel":
        X = np.asarray(X, dtype=np.float64)
        y = np.asarray(y, dtype=np.float64)
        if X.ndim == 1:
            X = X.reshape(1, -1)
        if X.ndim != 2 or X.shape[0] == 0:
            self.mean = np.zeros(X.shape[1] if X.ndim == 2 else 0)
            self.scale = np.ones(X.shape[1] if X.ndim == 2 else 0)
            self.coef = np.zeros_like(self.scale)
            self.n_features = len(self.scale)
            return self
        ok = np.isfinite(y) & np.all(np.isfinite(X), axis=1)
        X, y = X[ok], y[ok]
        self.n_features = X.shape[1]
        if len(y) < 2:
            self.mean = np.zeros(self.n_features)
            self.scale = np.ones(self.n_features)
            self.coef = np.zeros(self.n_features)
            self.intercept = 0.0
            return self
        if self.fit_intercept:
            self.mean = X.mean(axis=0)
            s = X.std(axis=0)
            self.scale = np.where(s > 1e-6, s, 1.0)
            Xs = np.clip((X - self.mean) / self.scale, -self.clip_scale, self.clip_scale)
            self.intercept = float(np.mean(y))
            yc = y - self.intercept
        else:
            self.mean = np.zeros(self.n_features)
            s = np.sqrt(np.mean(X ** 2, axis=0))
            self.scale = np.where(s > 1e-6, s, 1.0)
            Xs = np.clip(X / self.scale, -self.clip_scale, self.clip_scale)
            self.intercept = 0.0
            yc = y
        d = Xs.shape[1]
        zero_set = {i for i in self.zero_indices if 0 <= i < d}
        nn_set = {i for i in self.nonneg_indices if 0 <= i < d and i not in zero_set}
        lam = max(self.alpha, 1e-9)
        if zero_set:
            Xs = Xs.copy()
            for zi in zero_set:
                Xs[:, zi] = 0.0
        A = Xs.T @ Xs + np.eye(d) * lam
        b = Xs.T @ yc
        if nn_set:
            # Projected coordinate descent on strictly convex ridge objective
            coef = np.zeros(d, dtype=np.float64)
            diag = np.maximum(np.diag(A), 1e-12)
            for _ in range(80):
                max_delta = 0.0
                for j in range(d):
                    if j in zero_set:
                        continue
                    old = coef[j]
                    r = b[j] - (float(A[j] @ coef) - A[j, j] * old)
                    new = r / diag[j]
                    if j in nn_set and new < 0.0:
                        new = 0.0
                    coef[j] = new
                    if abs(new - old) > max_delta:
                        max_delta = abs(new - old)
                if max_delta < 1e-7:
                    break
        else:
            try:
                coef = np.linalg.solve(A, b)
            except np.linalg.LinAlgError:
                coef = np.linalg.lstsq(A, b, rcond=None)[0]
        if zero_set:
            for zi in zero_set:
                coef[zi] = 0.0
        self.coef = np.asarray(coef, dtype=np.float64)
        y_sd = float(np.std(y)) if len(y) > 2 else 20.0
        self.pred_clip = max(20.0, 3.0 * (y_sd if y_sd > 1e-6 else 20.0))
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        X = np.asarray(X, dtype=np.float64)
        if X.ndim == 1:
            X = X.reshape(1, -1)
        if self.coef is None or self.scale is None:
            return np.zeros(len(X), dtype=np.float64)
        Xc = (X - self.mean) if (self.fit_intercept and self.mean is not None) else X
        Xs = np.clip(Xc / self.scale, -self.clip_scale, self.clip_scale)
        raw = self.intercept + Xs @ self.coef
        out = np.clip(raw, -self.pred_clip, self.pred_clip)
        if self.zero_row_preserve:
            zero_row = np.all(np.abs(X) <= 1e-9, axis=1)
            out = np.where(zero_row, 0.0, out)
        return np.nan_to_num(out, nan=0.0, posinf=0.0, neginf=0.0)

    def to_state(self) -> dict[str, Any]:
        return {
            "alpha": self.alpha, "fit_intercept": self.fit_intercept,
            "clip_scale": self.clip_scale, "zero_row_preserve": self.zero_row_preserve,
            "nonneg_indices": list(self.nonneg_indices),
            "zero_indices": list(self.zero_indices),
            "mean": None if self.mean is None else self.mean.tolist(),
            "scale": None if self.scale is None else self.scale.tolist(),
            "coef": None if self.coef is None else self.coef.tolist(),
            "intercept": self.intercept, "pred_clip": self.pred_clip,
            "n_features": self.n_features,
        }

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> "TabularRidgeModel":
        obj = cls(
            alpha=safe_float(state.get("alpha"), 60.0),
            fit_intercept=bool(state.get("fit_intercept", True)),
            clip_scale=safe_float(state.get("clip_scale"), 3.5),
            zero_row_preserve=bool(state.get("zero_row_preserve", False)),
            nonneg_indices=state.get("nonneg_indices") or (),
            zero_indices=state.get("zero_indices") or (),
        )
        obj.mean = None if state.get("mean") is None else np.asarray(state["mean"], dtype=np.float64)
        obj.scale = None if state.get("scale") is None else np.asarray(state["scale"], dtype=np.float64)
        obj.coef = None if state.get("coef") is None else np.asarray(state["coef"], dtype=np.float64)
        obj.intercept = safe_float(state.get("intercept"), 0.0)
        obj.pred_clip = safe_float(state.get("pred_clip"), 100.0)
        obj.n_features = safe_int(state.get("n_features"), 0)
        return obj



def stability_top_k(
    Z: np.ndarray, y: np.ndarray, k: int = 24, *, purge_gap: int = 0
) -> np.ndarray:
    """Purged sign-consistent half-split linear+nonlinear pruning with dedup."""

    Z = np.asarray(Z, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64)
    d = Z.shape[1] if Z.ndim == 2 else 0
    if d == 0:
        return np.zeros(0, dtype=np.int64)
    ok = np.isfinite(y) & np.all(np.isfinite(Z), axis=1)
    active = np.any(np.abs(Z) > 1e-9, axis=1)
    if int(np.sum(ok & active)) >= 10:
        ok = ok & active
    Z, y = Z[ok], y[ok]
    n = len(y)
    target_k = min(max(0, int(k)), d)
    if target_k == 0:
        return np.zeros(0, dtype=np.int64)

    def _corr(Xa: np.ndarray, ya: np.ndarray) -> np.ndarray:
        if len(ya) < 3:
            return np.zeros(d, dtype=np.float64)
        yc = ya - ya.mean()
        ys = yc.std()
        if ys < 1e-12:
            return np.zeros(d, dtype=np.float64)
        Xc = Xa - Xa.mean(axis=0)
        xs = Xc.std(axis=0)
        valid_col = xs > 1e-12
        xs_safe = np.where(valid_col, xs, 1.0)
        c = (Xc * yc[:, None]).mean(axis=0) / (xs_safe * ys)
        return np.where(valid_col & np.isfinite(c), c, 0.0)

    def _nl_quartile_score(Xa: np.ndarray, ya: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        lifts = np.zeros(d, dtype=np.float64)
        signs = np.zeros(d, dtype=np.float64)
        na = len(ya)
        if na < 20:
            return lifts, signs
        ys = float(np.std(ya))
        if ys < 1e-12:
            return lifts, signs
        yc = ya - float(np.mean(ya))
        for j in range(d):
            col = Xa[:, j]
            if float(np.std(col)) < 1e-12:
                continue
            qs = np.quantile(col, (0.25, 0.50, 0.75))
            if qs[2] <= qs[0] + 1e-12:
                # Sparse binary-like feature: compare active vs inactive median.
                hi_m = col > qs[2]
                lo_m = ~hi_m
                if int(hi_m.sum()) >= 3 and int(lo_m.sum()) >= 3:
                    diff = float(np.mean(yc[hi_m]) - np.mean(yc[lo_m]))
                    lifts[j] = abs(diff) / (2.0 * ys)
                    signs[j] = 1.0 if diff > 0 else (-1.0 if diff < 0 else 0.0)
                continue
            b0 = col <= qs[0]
            b1 = (col > qs[0]) & (col <= qs[1])
            b2 = (col > qs[1]) & (col <= qs[2])
            b3 = col > qs[2]
            means = []
            for bm in (b0, b1, b2, b3):
                if int(bm.sum()) >= 2:
                    means.append(float(np.mean(yc[bm])))
            if len(means) >= 2:
                lifts[j] = float(np.std(means)) / ys
                top_m = float(np.mean(yc[b3])) if int(b3.sum()) >= 2 else means[-1]
                bot_m = float(np.mean(yc[b0])) if int(b0.sum()) >= 2 else means[0]
                diff = top_m - bot_m
                signs[j] = 1.0 if diff > 0 else (-1.0 if diff < 0 else 0.0)
        return lifts, signs

    def _dedup_pick(ranked: list[int], existing: list[int], limit: int) -> list[int]:
        chosen = list(existing)
        chosen_set = set(chosen)
        if len(chosen) >= limit:
            return chosen[:limit]
        col_std = Z.std(axis=0)
        # Pre-normalize only columns we inspect for fast pairwise corr checks.
        norm_cache: dict[int, np.ndarray] = {}

        def _col_u(idx: int) -> np.ndarray | None:
            if idx in norm_cache:
                return norm_cache[idx]
            sd = float(col_std[idx])
            if sd < 1e-12:
                return None
            u = (Z[:, idx] - float(Z[:, idx].mean())) / sd
            norm_cache[idx] = u
            return u

        deferred: list[int] = []
        for ii in ranked:
            if ii in chosen_set:
                continue
            ui = _col_u(ii)
            if ui is None:
                continue
            collinear = False
            for c_idx in chosen:
                uc = _col_u(c_idx)
                if uc is None:
                    continue
                if abs(float(np.mean(ui * uc))) > 0.92:
                    collinear = True
                    break
            if collinear:
                deferred.append(ii)
                continue
            chosen.append(ii)
            chosen_set.add(ii)
            if len(chosen) >= limit:
                return chosen
        for ii in deferred:
            if ii not in chosen_set:
                chosen.append(ii)
                chosen_set.add(ii)
            if len(chosen) >= limit:
                break
        return chosen

    if n < 10:
        if n >= 3:
            c_full = np.abs(_corr(Z, y))
            return np.argsort(-c_full, kind="stable")[:target_k].astype(np.int64)
        return np.arange(target_k, dtype=np.int64)
    mid = n // 2
    half_purge = max(1 if int(purge_gap) > 0 else 0, min(int(purge_gap) // 2, max(0, mid - 5)))
    Z1, y1 = Z[:mid - half_purge], y[:mid - half_purge]
    Z2, y2 = Z[mid + half_purge:], y[mid + half_purge:]
    c1 = _corr(Z1, y1)
    c2 = _corr(Z2, y2)
    nl1, ns1 = _nl_quartile_score(Z1, y1)
    nl2, ns2 = _nl_quartile_score(Z2, y2)
    c_full = _corr(Z, y)
    col_std = Z.std(axis=0)
    non_const = col_std > 1e-12
    lin_same = (c1 * c2) > 0.0
    lin_score = np.where(lin_same & non_const, np.minimum(np.abs(c1), np.abs(c2)), 0.0)
    nl_same = (ns1 * ns2) > 0.0
    nl_score = np.where(nl_same & non_const, 0.70 * np.minimum(nl1, nl2), 0.0)
    score = np.maximum(lin_score, nl_score)
    stable_idx = [int(i) for i in np.argsort(-score, kind="stable") if score[i] > 0.0]
    chosen = _dedup_pick(stable_idx, [], target_k)
    if len(chosen) < target_k:
        sign_flip = (c1 * c2) < 0.0
        fb_raw = np.where(sign_flip, 0.25 * np.abs(c_full), np.abs(c_full))
        fallback_score = np.where(non_const, fb_raw, -1.0)
        fb_ranked = [int(i) for i in np.argsort(-fallback_score, kind="stable") if fallback_score[i] >= 0.0]
        chosen = _dedup_pick(fb_ranked, chosen, target_k)
    if len(chosen) < target_k:
        chosen_set = set(chosen)
        for i in range(d):
            if i not in chosen_set:
                chosen.append(i)
                chosen_set.add(i)
            if len(chosen) >= target_k:
                break
    return np.asarray(chosen[:target_k], dtype=np.int64)


class PrunedVolNormLGBM:
    """Volatility-normalized, stability-pruned LightGBM with numpy ridge fallback."""

    def __init__(self, top_k: int = 24, alpha: float = 30.0, n_estimators: int = 80,
                 max_depth: int = 3, learning_rate: float = 0.05, seed: int = 42,
                 backend: str = "auto", clip_z: float = 4.5, vol_floor: float = 8.0,
                 horizon_min: int = 30, z_clip: float = 6.0) -> None:
        self.top_k = int(top_k)
        self.alpha = float(alpha)
        self.n_estimators = int(n_estimators)
        self.max_depth = int(max_depth)
        self.learning_rate = float(learning_rate)
        self.seed = int(seed)
        self.backend = str(backend)
        self.clip_z = float(clip_z)
        self.vol_floor = float(vol_floor)
        self.horizon_min = int(horizon_min)
        self.z_clip = float(z_clip)
        self.median: np.ndarray | None = None
        self.iqr: np.ndarray | None = None
        self.selected: np.ndarray | None = None
        self.model_str: str | None = None
        self.ridge_mean: np.ndarray | None = None
        self.coef: np.ndarray | None = None
        self.intercept: float = 0.0
        self.output_shrink: float = 1.0
        self.n_features: int = 0
        self._booster: Any = None

    def _transform(self, X: np.ndarray) -> np.ndarray:
        X = np.asarray(X, dtype=np.float64)
        if X.ndim == 1:
            X = X.reshape(1, -1)
        Xi = np.where(np.isfinite(X), X, self.median if self.median is not None else 0.0)
        Z = (Xi - self.median) / self.iqr
        return np.clip(Z, -self.z_clip, self.z_clip)



    def fit(self, X: np.ndarray, y: np.ndarray, vol: np.ndarray | None = None,
            feature_names: Sequence[str] | None = None,
            row_mask: np.ndarray | None = None) -> "PrunedVolNormLGBM":
        X = np.asarray(X, dtype=np.float64)
        y = np.asarray(y, dtype=np.float64)
        if X.ndim == 1:
            X = X.reshape(-1, 1)
        if X.ndim != 2 or X.shape[0] == 0:
            self.median = np.zeros(0); self.iqr = np.ones(0)
            self.selected = np.zeros(0, dtype=np.int64)
            self.coef = np.zeros(0); self.n_features = 0
            return self
        self.n_features = X.shape[1]
        if vol is not None:
            v = np.maximum(np.asarray(vol, dtype=np.float64), self.vol_floor)
            z = np.clip(y / v, -8.0, 8.0)
        else:
            z = y.copy()
        ok = np.isfinite(z) & np.all(np.isfinite(X), axis=1)
        if row_mask is not None:
            rm = np.asarray(row_mask, dtype=bool)
            if len(rm) == len(ok):
                ok = ok & rm
                if int(np.sum(ok)) < 16:
                    self.median = np.zeros(self.n_features)
                    self.iqr = np.ones(self.n_features)
                    self.selected = np.zeros(0, dtype=np.int64)
                    self.model_str = None
                    self.ridge_mean = np.zeros(0)
                    self.coef = np.zeros(0)
                    self.intercept = 0.0
                    self.output_shrink = 1.0
                    return self
        Xf, zf = X[ok], z[ok]
        if len(zf) == 0:
            self.median = np.zeros(self.n_features); self.iqr = np.ones(self.n_features)
            self.selected = np.arange(min(self.top_k, self.n_features), dtype=np.int64)
            self.coef = np.zeros(len(self.selected)); self.intercept = 0.0
            return self
        med = np.median(Xf, axis=0)
        q75 = np.percentile(Xf, 75.0, axis=0)
        q25 = np.percentile(Xf, 25.0, axis=0)
        scale = q75 - q25
        sd = np.std(Xf, axis=0)
        scale = np.where(scale > 1e-9, scale, np.where(sd > 1e-9, sd, 1.0))
        self.median = np.where(np.isfinite(med), med, 0.0)
        self.iqr = np.where(np.isfinite(scale) & (scale > 1e-9), scale, 1.0)
        Zf = self._transform(Xf)
        n_eff = int(Xf.shape[0])
        # Consistent with 15-minute origin spacing used by purge_gap.
        overlap = max(1.0, float(self.horizon_min) / 15.0)
        n_indep = max(1.0, float(n_eff) / overlap)
        if n_indep < 1500.0:
            eff_top_k = min(self.top_k, max(8, int(n_indep) // 30))
            eff_n_est = min(self.n_estimators, max(20, int(n_indep) // 10))
            eff_min_child = max(15, min(60, int(n_eff) // 14))
            eff_reg_lambda = max(12.0, 6.0 * math.sqrt(overlap))
            eff_lr = 0.035
        else:
            eff_top_k = self.top_k
            eff_n_est = self.n_estimators
            eff_min_child = 20
            eff_reg_lambda = 10.0 * math.sqrt(overlap)
            eff_lr = self.learning_rate
        self.output_shrink = float(clip(math.sqrt(n_indep / (n_indep + 250.0)), 0.50, 1.0)) if n_eff >= 10 else 1.0
        purge_gap = max(0, min(n_eff // 10, int(round(self.horizon_min / 15.0))))
        self.selected = stability_top_k(Zf, zf, eff_top_k, purge_gap=purge_gap)
        Zs = Zf[:, self.selected]
        zclip_hi = float(np.quantile(zf, 0.995)) if len(zf) > 20 else 8.0
        zclip_lo = float(np.quantile(zf, 0.005)) if len(zf) > 20 else -8.0
        zw = np.clip(zf, zclip_lo, zclip_hi)
        self.model_str = None
        # Always fit and retain the lightweight ridge backup for lightgbm-absent envs.
        self.ridge_mean = Zs.mean(axis=0)
        Zc = Zs - self.ridge_mean
        self.intercept = float(np.mean(zw)) if len(zw) else 0.0
        zwc = zw - self.intercept
        d = Zc.shape[1]
        A = Zc.T @ Zc + np.eye(d) * max(self.alpha, 1e-6)
        b = Zc.T @ zwc
        try:
            coef = np.linalg.solve(A, b)
        except np.linalg.LinAlgError:
            coef = np.linalg.lstsq(A, b, rcond=None)[0]
        self.coef = np.asarray(coef, dtype=np.float64)
        lgb = _import_lightgbm() if self.backend != "ridge" else None
        if lgb is not None and len(zw) >= 16:
            try:
                model = lgb.LGBMRegressor(
                    objective="huber", n_estimators=min(eff_n_est, 120),
                    max_depth=self.max_depth, num_leaves=7,
                    min_child_samples=eff_min_child, colsample_bytree=0.8,
                    subsample=0.8, subsample_freq=1, learning_rate=eff_lr,
                    reg_alpha=3.0, reg_lambda=eff_reg_lambda, verbose=-1, n_jobs=1,
                    random_state=self.seed,
                )
                model.fit(Zs, zw)
                self.model_str = model.booster_.model_to_string()
                self._booster = None
            except Exception:
                self.model_str = None
        return self



    def predict_z(self, X: np.ndarray) -> np.ndarray:
        X = np.asarray(X, dtype=np.float64)
        if X.ndim == 1:
            X = X.reshape(1, -1)
        if self.median is None or self.selected is None or len(self.selected) == 0:
            return np.zeros(len(X), dtype=np.float64)
        Z = self._transform(X)[:, self.selected]
        raw: np.ndarray | None = None
        if self.model_str is not None:
            try:
                if self._booster is None:
                    lgb = _import_lightgbm()
                    if lgb is None:
                        raise RuntimeError("lightgbm unavailable at predict")
                    self._booster = lgb.Booster(model_str=self.model_str)
                raw = np.asarray(self._booster.predict(Z), dtype=np.float64)
            except Exception:
                raw = None
        if raw is None:
            Zc = (Z - self.ridge_mean) if self.ridge_mean is not None else Z
            raw = np.full(len(X), self.intercept, dtype=np.float64)
            if self.coef is not None and len(self.coef) == Zc.shape[1]:
                raw = raw + Zc @ self.coef
        raw = raw * float(self.output_shrink)
        return np.nan_to_num(np.clip(raw, -self.clip_z, self.clip_z), nan=0.0)

    def predict_bps(self, X: np.ndarray, vol: np.ndarray | float) -> np.ndarray:
        z = self.predict_z(X)
        v = np.maximum(np.asarray(vol, dtype=np.float64), self.vol_floor)
        if v.ndim == 0:
            v = np.full(len(z), float(v))
        return z * v

    def to_state(self) -> dict[str, Any]:
        return {
            "top_k": self.top_k, "alpha": self.alpha,
            "n_estimators": self.n_estimators, "max_depth": self.max_depth,
            "learning_rate": self.learning_rate, "seed": self.seed,
            "backend": self.backend, "clip_z": self.clip_z, "vol_floor": self.vol_floor,
            "horizon_min": self.horizon_min, "z_clip": self.z_clip,
            "median": None if self.median is None else self.median.tolist(),
            "iqr": None if self.iqr is None else self.iqr.tolist(),
            "selected": None if self.selected is None else self.selected.tolist(),
            "model_str": self.model_str,
            "ridge_mean": None if self.ridge_mean is None else self.ridge_mean.tolist(),
            "coef": None if self.coef is None else self.coef.tolist(),
            "intercept": self.intercept, "output_shrink": float(self.output_shrink),
            "n_features": self.n_features,
        }

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> "PrunedVolNormLGBM":
        obj = cls(
            top_k=safe_int(state.get("top_k"), 24),
            alpha=safe_float(state.get("alpha"), 30.0),
            n_estimators=safe_int(state.get("n_estimators"), 80),
            max_depth=safe_int(state.get("max_depth"), 3),
            learning_rate=safe_float(state.get("learning_rate"), 0.05),
            seed=safe_int(state.get("seed"), 42),
            backend=str(state.get("backend") or "auto"),
            clip_z=safe_float(state.get("clip_z"), 4.5),
            vol_floor=safe_float(state.get("vol_floor"), 8.0),
            horizon_min=safe_int(state.get("horizon_min"), 30),
            z_clip=safe_float(state.get("z_clip"), 6.0),
        )
        obj.median = None if state.get("median") is None else np.asarray(state["median"], dtype=np.float64)
        obj.iqr = None if state.get("iqr") is None else np.asarray(state["iqr"], dtype=np.float64)
        obj.selected = None if state.get("selected") is None else np.asarray(state["selected"], dtype=np.int64)
        obj.model_str = state.get("model_str")
        obj.ridge_mean = None if state.get("ridge_mean") is None else np.asarray(state["ridge_mean"], dtype=np.float64)
        obj.coef = None if state.get("coef") is None else np.asarray(state["coef"], dtype=np.float64)
        obj.intercept = safe_float(state.get("intercept"), 0.0)
        obj.output_shrink = safe_float(state.get("output_shrink"), 1.0)
        obj.n_features = safe_int(state.get("n_features"), 0)
        return obj



# ---------------------------------------------------------------------------
# Compact CPU PyTorch sequence regressor (TCN / GRU-Attention) + ridge fallback
# ---------------------------------------------------------------------------
class PyTorchSequenceRegressor:
    """TCN or GRU+Attention regressor predicting monotone quantile triplets.

    ``predict_quantiles(X_seq, X_tab)`` returns ``(N, K, 3)`` ordered as
    ``[q10, q50, q90]`` in original target bps units.  Serializes via plain
    dict/list state (``state_dict`` buffers converted to nested lists).
    """

    def __init__(self, backend: str = "tcn", seq_channels: int = 8, tab_dim: int = 0,
                 n_targets: int = 1, seq_len: int = 64, hidden: int = 24,
                 epochs: int = 5, batch_size: int = 128, lr: float = 1.5e-3,
                 weight_decay: float = 1e-2, seed: int = 42, min_torch_rows: int = 24,
                 dropout: float = 0.1, purge_bars: int = 0,
                 dilations: tuple[tuple[int, ...], tuple[int, ...]] = ((1, 2), (1, 3)),
                 zero_y_mean: bool = False, vol_normalized: bool = False) -> None:
        self.backend = str(backend)
        self.seq_channels = int(seq_channels)
        self.tab_dim = int(tab_dim)
        self.n_targets = int(n_targets)
        self.seq_len = int(seq_len)
        self.hidden = int(hidden)
        self.epochs = int(epochs)
        self.batch_size = int(batch_size)
        self.lr = float(lr)
        self.weight_decay = float(weight_decay)
        self.seed = int(seed)
        self.min_torch_rows = int(min_torch_rows)
        self.dropout = float(dropout)
        self.purge_bars = max(0, int(purge_bars))
        self.dilations = (tuple(int(d) for d in dilations[0]), tuple(int(d) for d in dilations[1]))
        self.zero_y_mean = bool(zero_y_mean)
        self.vol_normalized = bool(vol_normalized)
        self.mode = "unfitted"
        self.seq_mean: np.ndarray | None = None
        self.seq_std: np.ndarray | None = None
        self.tab_mean: np.ndarray | None = None
        self.tab_std: np.ndarray | None = None
        self.y_mean: np.ndarray | None = None
        self.y_scale: np.ndarray | None = None
        self.state_dict_list: dict[str, Any] | None = None
        self.ridge_states: list[dict[str, Any]] = []
        self.resid_q10: list[float] = []
        self.resid_q90: list[float] = []
        self.q_scale: list[float] = []
        self.q10_scale: list[float] = []
        self.q90_scale: list[float] = []
        self._torch_model: Any = None

    def _fallback_features(self, X_seq: np.ndarray, X_tab: np.ndarray) -> np.ndarray:
        seq = np.asarray(X_seq, dtype=np.float64)
        tab = np.asarray(X_tab, dtype=np.float64)
        if tab.ndim == 1:
            tab = tab.reshape(len(seq), -1)
        if seq.ndim != 3:
            seq = seq.reshape(len(tab) if tab.size else 1, 1, -1)
        last = np.nan_to_num(seq[:, -1, :], nan=0.0, posinf=0.0, neginf=0.0)
        mean = np.nan_to_num(np.nanmean(seq, axis=1), nan=0.0, posinf=0.0, neginf=0.0)
        std = np.nan_to_num(np.nanstd(seq, axis=1), nan=0.0, posinf=0.0, neginf=0.0)
        tab_c = np.nan_to_num(tab, nan=0.0, posinf=0.0, neginf=0.0)
        return np.concatenate([tab_c, last, mean, std], axis=1)

    def _standardize_seq(self, X_seq: np.ndarray) -> np.ndarray:
        seq = np.asarray(X_seq, dtype=np.float64)
        if self.seq_mean is not None and self.seq_std is not None:
            seq = (seq - self.seq_mean[None, None, :]) / self.seq_std[None, None, :]
        return np.clip(np.nan_to_num(seq, nan=0.0, posinf=0.0, neginf=0.0), -5.0, 5.0).astype(np.float32)

    def _standardize_tab(self, X_tab: np.ndarray) -> np.ndarray:
        tab = np.asarray(X_tab, dtype=np.float64)
        if self.tab_mean is not None and self.tab_std is not None and tab.size:
            tab = (tab - self.tab_mean[None, :]) / self.tab_std[None, :]
        return np.clip(np.nan_to_num(tab, nan=0.0, posinf=0.0, neginf=0.0), -5.0, 5.0).astype(np.float32)

    def fit(self, X_seq: np.ndarray, X_tab: np.ndarray | None, Y: np.ndarray) -> "PyTorchSequenceRegressor":
        X_seq = np.asarray(X_seq, dtype=np.float64)
        if X_seq.ndim != 3:
            raise ValueError("X_seq must have shape (N, L, C)")
        n, L, C = X_seq.shape
        if X_tab is None:
            X_tab_arr = np.zeros((n, 0), dtype=np.float64)
        else:
            X_tab_arr = np.asarray(X_tab, dtype=np.float64)
            if X_tab_arr.ndim == 1:
                X_tab_arr = X_tab_arr.reshape(n, -1)
        Y_arr = np.asarray(Y, dtype=np.float64)
        if Y_arr.ndim == 1:
            Y_arr = Y_arr.reshape(n, 1)
        if Y_arr.ndim != 2 or Y_arr.shape[0] != n:
            Y_arr = Y_arr.reshape(n, -1) if Y_arr.size else np.full((n, 1), np.nan)
        self.seq_channels = C
        self.tab_dim = int(X_tab_arr.shape[1])
        self.seq_len = L
        self.n_targets = int(Y_arr.shape[1])
        # Filter out all-NaN target rows (e.g. ~31% closed weekend bars on XAU)
        # before computing scalers and chronological split indices.
        any_valid = np.any(np.isfinite(Y_arr), axis=1)
        if int(np.sum(any_valid)) > 0 and not np.all(any_valid):
            X_seq = X_seq[any_valid]
            X_tab_arr = X_tab_arr[any_valid]
            Y_arr = Y_arr[any_valid]
            n = len(X_seq)
        if n == 0:
            q_def = 1.2816 if self.vol_normalized else 30.0
            self.mode = "zero"
            self.seq_mean = np.zeros(C); self.seq_std = np.ones(C)
            self.tab_mean = np.zeros(self.tab_dim); self.tab_std = np.ones(self.tab_dim)
            self.y_mean = np.zeros(self.n_targets); self.y_scale = np.ones(self.n_targets)
            self.ridge_states = []
            self.resid_q10 = [-q_def] * self.n_targets
            self.resid_q90 = [q_def] * self.n_targets
            return self
        # Split indices computed FIRST so scalers/winsorization fit strictly on train slice.
        n_fit_stat = n
        if n >= 200 and self.purge_bars > 0:
            n_fit_stat = max(20, int(round(0.80 * n)))
        elif n >= 80 + 2 * self.purge_bars and self.purge_bars > 0:
            n_fit_stat = max(20, int(round(0.75 * n)))
        elif n >= 40:
            n_val_est = max(4, int(round(0.15 * n)))
            n_fit_stat = max(10, n - n_val_est - self.purge_bars)
        X_seq_stat = X_seq[:n_fit_stat]
        X_tab_stat = X_tab_arr[:n_fit_stat]
        Y_stat = Y_arr[:n_fit_stat]
        self.seq_mean = np.nanmean(X_seq_stat, axis=(0, 1))
        self.seq_mean = np.where(np.isfinite(self.seq_mean), self.seq_mean, 0.0)
        sq = np.nanstd(X_seq_stat, axis=(0, 1))
        self.seq_std = np.where(np.isfinite(sq) & (sq > 1e-6), sq, 1.0)
        if self.tab_dim:
            tm = np.nanmean(X_tab_stat, axis=0)
            ts = np.nanstd(X_tab_stat, axis=0)
            self.tab_mean = np.where(np.isfinite(tm), tm, 0.0)
            self.tab_std = np.where(np.isfinite(ts) & (ts > 1e-6), ts, 1.0)
        else:
            self.tab_mean = np.zeros(0); self.tab_std = np.ones(0)
        ym = np.zeros(self.n_targets)
        ys = np.ones(self.n_targets)
        for k in range(self.n_targets):
            col = Y_stat[:, k]
            fin = col[np.isfinite(col)]
            if len(fin):
                ym[k] = 0.0 if self.zero_y_mean else float(np.mean(fin))
                sd = float(np.std(fin))
                ys[k] = sd if sd > 1e-6 else 1.0
        self.y_mean = ym
        self.y_scale = ys



        torch = _import_torch()
        finite_counts = np.sum(np.isfinite(Y_arr), axis=0)
        use_torch = (
            torch is not None and self.backend in ("tcn", "gru", "gru_attn", "gru_attention")
            and n >= self.min_torch_rows and L >= 4 and int(np.sum(finite_counts > 0)) > 0
        )
        if not use_torch:
            self._fit_ridge_fallback(X_seq, X_tab_arr, Y_arr)
            return self
        try:
            self._fit_torch(torch, X_seq, X_tab_arr, Y_arr)
            return self
        except Exception:
            self._fit_ridge_fallback(X_seq, X_tab_arr, Y_arr)
            return self

    def _fit_ridge_fallback(self, X_seq: np.ndarray, X_tab: np.ndarray, Y: np.ndarray) -> None:
        F = self._fallback_features(X_seq, X_tab)
        q_def = 1.2816 if self.vol_normalized else 30.0
        sig_min = 0.25 if self.vol_normalized else MIN_SIGMA_BPS
        self.ridge_states = []
        self.resid_q10 = []
        self.resid_q90 = []
        for k in range(self.n_targets):
            col = Y[:, k]
            ok = np.isfinite(col)
            if int(ok.sum()) < 2:
                m = TabularRidgeModel(alpha=50.0, fit_intercept=not self.zero_y_mean).fit(F[:1], np.zeros(1))
                self.ridge_states.append(m.to_state())
                self.resid_q10.append(-q_def); self.resid_q90.append(q_def)
                continue
            m = TabularRidgeModel(alpha=50.0, fit_intercept=not self.zero_y_mean).fit(F[ok], col[ok])
            pred = m.predict(F[ok])
            resid = col[ok] - pred
            self.ridge_states.append(m.to_state())
            if len(resid) >= 5:
                self.resid_q10.append(float(np.quantile(resid, 0.10)))
                self.resid_q90.append(float(np.quantile(resid, 0.90)))
            else:
                sd = max(float(np.std(resid)) if len(resid) else q_def / 1.2816, sig_min)
                self.resid_q10.append(-1.2816 * sd); self.resid_q90.append(1.2816 * sd)
        self.mode = "ridge_fallback"
        self.state_dict_list = None



    @staticmethod
    def _build_torch_model(torch: Any, cfg: Mapping[str, Any]) -> Any:
        import torch.nn as nn
        import torch.nn.functional as F

        backend = str(cfg.get("backend") or "tcn")
        n_ch = int(cfg["seq_channels"])
        tab_dim = int(cfg["tab_dim"])
        n_t = int(cfg["n_targets"])
        hidden = int(cfg["hidden"])
        drop = float(cfg.get("dropout", 0.1))

        class CausalConv(nn.Module):
            def __init__(self, in_ch: int, out_ch: int, k: int, dil: int) -> None:
                super().__init__()
                self.pad = (k - 1) * dil
                self.conv = nn.Conv1d(in_ch, out_ch, k, dilation=dil)

            def forward(self, x: Any) -> Any:
                return self.conv(F.pad(x, (self.pad, 0)))

        class TCNBlock(nn.Module):
            def __init__(self, ch: int, dil: int) -> None:
                super().__init__()
                self.c1 = CausalConv(ch, ch, 3, dil)
                self.n1 = nn.LayerNorm(ch)
                self.c2 = CausalConv(ch, ch, 3, dil)
                self.n2 = nn.LayerNorm(ch)
                self.drop = nn.Dropout(drop)

            def forward(self, x: Any) -> Any:
                h = self.c1(x)
                h = F.gelu(self.n1(h.transpose(1, 2)).transpose(1, 2))
                h = self.drop(h)
                h = self.c2(h)
                h = F.gelu(self.n2(h.transpose(1, 2)).transpose(1, 2))
                return x + self.drop(h)

        def monotone(raw: Any) -> Any:
            r = raw.view(-1, n_t, 3)
            q50 = r[:, :, 1]
            d10 = F.softplus(r[:, :, 0]) + 0.05
            d90 = F.softplus(r[:, :, 2]) + 0.05
            return torch.stack([q50 - d10, q50, q50 + d90], dim=2)

        if backend == "tcn":
            dils = cfg.get("dilations") or ((1, 2), (1, 3))
            d1 = tuple(int(v) for v in dils[0])
            d2 = tuple(int(v) for v in dils[1])

            class MultiScaleTCN(nn.Module):
                def __init__(self) -> None:
                    super().__init__()
                    ch = max(12, min(24, hidden))
                    self.in_proj = nn.Conv1d(n_ch, ch, 1)
                    self.branch1 = nn.ModuleList([TCNBlock(ch, d) for d in d1])
                    self.branch2 = nn.ModuleList([TCNBlock(ch, d) for d in d2])
                    self.head_seq = nn.Sequential(nn.Linear(ch * 4, 48), nn.GELU(), nn.Dropout(drop))
                    tab_h = 24 if tab_dim > 0 else 0
                    self.head_tab = nn.Sequential(nn.Linear(tab_dim, 24), nn.GELU(), nn.Dropout(max(0.20, drop))) if tab_dim > 0 else None
                    self.head_out = nn.Linear(48 + tab_h, n_t * 3)

                def forward(self, x_seq: Any, x_tab: Any) -> Any:
                    h = self.in_proj(x_seq.transpose(1, 2))
                    h1 = h
                    for blk in self.branch1:
                        h1 = blk(h1)
                    h2 = h
                    for blk in self.branch2:
                        h2 = blk(h2)
                    rep = torch.cat([h1[:, :, -1], h1.mean(dim=2), h2[:, :, -1], h2.mean(dim=2)], dim=1)
                    seq = self.head_seq(rep)
                    if self.head_tab is not None:
                        seq = torch.cat([seq, self.head_tab(x_tab)], dim=1)
                    return monotone(self.head_out(seq))
            return MultiScaleTCN()

        class GRUAttn(nn.Module):
            def __init__(self) -> None:
                super().__init__()
                hid = max(16, min(32, hidden))
                self.gru = nn.GRU(n_ch, hid, num_layers=1, batch_first=True)
                self.attn = nn.Sequential(nn.Linear(hid, hid), nn.Tanh(), nn.Linear(hid, 1))
                self.head_seq = nn.Sequential(nn.Linear(hid * 2, 48), nn.GELU(), nn.Dropout(drop))
                tab_h = 24 if tab_dim > 0 else 0
                self.head_tab = nn.Sequential(nn.Linear(tab_dim, 24), nn.GELU(), nn.Dropout(max(0.20, drop))) if tab_dim > 0 else None
                self.head_out = nn.Linear(48 + tab_h, n_t * 3)

            def forward(self, x_seq: Any, x_tab: Any) -> Any:
                h, _ = self.gru(x_seq)
                last = h[:, -1, :]
                w = torch.softmax(self.attn(h), dim=1)
                pooled = torch.sum(h * w, dim=1)
                seq = self.head_seq(torch.cat([last, pooled], dim=1))
                if self.head_tab is not None:
                    seq = torch.cat([seq, self.head_tab(x_tab)], dim=1)
                return monotone(self.head_out(seq))
        return GRUAttn()



    def _fit_torch(self, torch: Any, X_seq: np.ndarray, X_tab: np.ndarray, Y: np.ndarray) -> None:
        import copy
        import torch.nn.functional as F

        n = len(X_seq)
        torch.manual_seed(self.seed)
        S = torch.from_numpy(self._standardize_seq(X_seq))
        Ttab = torch.from_numpy(self._standardize_tab(X_tab)) if self.tab_dim else torch.zeros((n, 0))
        pb = self.purge_bars
        if n >= 200 and pb > 0:
            n_fit = max(20, int(round(0.80 * n)))
            v0 = min(n, n_fit + pb)
            v1 = min(n, v0 + max(8, int(round(0.10 * n))))
            c0 = min(n, v1 + pb)
            c1 = n
        elif n >= 80 + 2 * pb and pb > 0:
            n_fit = max(20, int(round(0.75 * n)))
            v0 = min(n, n_fit + pb)
            v1 = min(n, v0 + max(8, int(round(0.125 * n))))
            c0 = min(n, v1 + pb)
            c1 = n
        elif n >= 40:
            n_val_est = max(4, int(round(0.15 * n)))
            n_fit = max(10, n - n_val_est - pb)
            v0 = min(n, n_fit + pb)
            v1 = n
            c0 = v0
            c1 = v1
        else:
            n_fit = n
            v0 = v1 = c0 = c1 = n
        # Normalised target: winsorization bounds computed strictly on [:n_fit].
        Yn = np.zeros_like(Y, dtype=np.float64)
        M = np.isfinite(Y).astype(np.float64)
        for k in range(self.n_targets):
            ok_fit = np.isfinite(Y[:n_fit, k])
            ok_all = np.isfinite(Y[:, k])
            if np.any(ok_all):
                if np.any(ok_fit):
                    lo_w = float(np.percentile(Y[:n_fit, k][ok_fit], 1.0))
                    hi_w = float(np.percentile(Y[:n_fit, k][ok_fit], 99.0))
                else:
                    lo_w = float(np.percentile(Y[ok_all, k], 1.0))
                    hi_w = float(np.percentile(Y[ok_all, k], 99.0))
                zw = np.clip(Y[ok_all, k], lo_w, hi_w)
                Yn[ok_all, k] = (zw - self.y_mean[k]) / self.y_scale[k]
        Yt = torch.from_numpy(Yn.astype(np.float32))
        Mt = torch.from_numpy(M.astype(np.float32))
        cfg = {
            "backend": self.backend, "seq_channels": self.seq_channels,
            "tab_dim": self.tab_dim, "n_targets": self.n_targets,
            "hidden": self.hidden, "dropout": self.dropout,
            "dilations": self.dilations,
        }
        model = self._build_torch_model(torch, cfg)
        opt = torch.optim.AdamW(model.parameters(), lr=self.lr, weight_decay=self.weight_decay)
        n_ep = max(1, self.epochs)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=n_ep, eta_min=self.lr * 0.1)
        # Gentle recency weight across training slice (oldest ~0.35 -> newest 1.0)
        if n_fit > 1:
            pos = np.arange(n_fit, dtype=np.float64) / float(n_fit - 1)
            sw_np = np.clip(np.exp(-1.05 * (1.0 - pos)), 0.35, 1.0).astype(np.float32)
        else:
            sw_np = np.ones(max(1, n_fit), dtype=np.float32)
        SWt = torch.from_numpy(sw_np)

        def loss_fn(pred: Any, y: Any, mask: Any, sample_w: Any = None) -> Any:
            q10, q50, q90 = pred[:, :, 0], pred[:, :, 1], pred[:, :, 2]
            def pin(q: Any, a: float) -> Any:
                d = y - q
                return torch.where(d >= 0, a * d, (a - 1.0) * d)
            pin_l = (pin(q10, 0.1) + pin(q50, 0.5) + pin(q90, 0.9)) / 3.0
            hub = F.huber_loss(q50, y, delta=1.5, reduction="none")
            elem = pin_l + 0.35 * hub
            if sample_w is not None:
                mw = mask * sample_w[:, None]
            else:
                mw = mask
            # Equalize contribution across horizons so sparser 120m/240m horizons
            # aren't drowned out by 30m/60m.
            per_k_sum = (elem * mw).sum(dim=0)
            per_k_den = mw.sum(dim=0)
            active_k = per_k_den > 0.0
            if bool(active_k.any()):
                return (per_k_sum[active_k] / per_k_den[active_k]).mean()
            return (elem * mw).sum() / mw.sum().clamp(min=1.0)

        rng = np.random.default_rng(self.seed)
        best_state = copy.deepcopy(model.state_dict())
        best_loss = float("inf")
        has_val = (v1 - v0) >= 4
        eff_bs = min(max(16, self.batch_size), max(32, n_fit // 12)) if n_fit >= 64 else max(16, self.batch_size)
        for _epoch in range(n_ep):
            model.train()
            perm = rng.permutation(n_fit)
            for b0 in range(0, n_fit, eff_bs):
                idx = perm[b0:b0 + eff_bs]
                if len(idx) == 0:
                    continue
                opt.zero_grad()
                out = model(S[idx], Ttab[idx])
                loss = loss_fn(out, Yt[idx], Mt[idx], SWt[idx])
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                opt.step()
            sched.step()
            model.eval()
            with torch.no_grad():
                if has_val:
                    vout = model(S[v0:v1], Ttab[v0:v1])
                    vloss = float(loss_fn(vout, Yt[v0:v1], Mt[v0:v1]).item())
                else:
                    vout = model(S, Ttab)
                    vloss = float(loss_fn(vout, Yt, Mt).item())
            if np.isfinite(vloss) and vloss < best_loss:
                best_loss = vloss
                best_state = copy.deepcopy(model.state_dict())
        model.load_state_dict(best_state)
        model.eval()
        q_scales = [1.0] * int(self.n_targets)
        q10_scales = [1.0] * int(self.n_targets)
        q90_scales = [1.0] * int(self.n_targets)
        cal_s, cal_e = (c0, c1) if (c1 - c0) >= 10 else (v0, v1)
        if (cal_e - cal_s) >= 10:
            with torch.no_grad():
                cout = model(S[cal_s:cal_e], Ttab[cal_s:cal_e]).numpy().astype(np.float64)
            y_mean = np.asarray(self.y_mean, dtype=np.float64)
            y_scale = np.asarray(self.y_scale, dtype=np.float64)
            for k in range(self.n_targets):
                ok_c = np.isfinite(Y[cal_s:cal_e, k])
                if int(np.sum(ok_c)) < 10:
                    continue
                yv = Y[cal_s:cal_e, k][ok_c]
                pq10 = cout[ok_c, k, 0] * y_scale[k] + y_mean[k]
                pq50 = cout[ok_c, k, 1] * y_scale[k] + y_mean[k]
                pq90 = cout[ok_c, k, 2] * y_scale[k] + y_mean[k]
                dn_hw = np.maximum(pq50 - pq10, 1e-6)
                up_hw = np.maximum(pq90 - pq50, 1e-6)
                hw = np.maximum(0.5 * (pq90 - pq10), 1e-6)
                ratio = np.abs(yv - pq50) / hw
                q80 = float(np.quantile(ratio, 0.80))
                if math.isfinite(q80):
                    q_scales[k] = float(clip(q80, 0.70, 3.0))
                dn_r = np.maximum(pq50 - yv, 0.0) / dn_hw
                up_r = np.maximum(yv - pq50, 0.0) / up_hw
                d90 = float(np.quantile(dn_r, 0.90))
                u90 = float(np.quantile(up_r, 0.90))
                if math.isfinite(d90):
                    q10_scales[k] = float(clip(d90, 0.70, 3.0))
                if math.isfinite(u90):
                    q90_scales[k] = float(clip(u90, 0.70, 3.0))
        self.q_scale = q_scales
        self.q10_scale = q10_scales
        self.q90_scale = q90_scales
        self._torch_model = model
        self.state_dict_list = {
            k: v.detach().cpu().numpy().astype(np.float32).tolist()
            for k, v in model.state_dict().items()
        }
        self.mode = "torch"
        self.ridge_states = []
        self.resid_q10 = []
        self.resid_q90 = []

    def _ensure_torch_model(self) -> Any:
        if self.mode != "torch" or self.state_dict_list is None:
            return None
        if self._torch_model is not None:
            return self._torch_model
        torch = _import_torch()
        if torch is None:
            return None
        cfg = {
            "backend": self.backend, "seq_channels": self.seq_channels,
            "tab_dim": self.tab_dim, "n_targets": self.n_targets,
            "hidden": self.hidden, "dropout": self.dropout,
            "dilations": self.dilations,
        }
        model = self._build_torch_model(torch, cfg)
        sd = {}
        for k, v in self.state_dict_list.items():
            arr = np.asarray(v, dtype=np.float32)
            sd[k] = torch.from_numpy(arr)
        model.load_state_dict(sd)
        model.eval()
        self._torch_model = model
        return model



    def predict_quantiles(self, X_seq: np.ndarray, X_tab: np.ndarray | None = None) -> np.ndarray:
        X_seq = np.asarray(X_seq, dtype=np.float64)
        if X_seq.ndim == 2:
            X_seq = X_seq.reshape(1, *X_seq.shape)
        n = len(X_seq)
        if X_tab is None:
            X_tab_arr = np.zeros((n, max(0, self.tab_dim)), dtype=np.float64)
        else:
            X_tab_arr = np.asarray(X_tab, dtype=np.float64)
            if X_tab_arr.ndim == 1:
                X_tab_arr = X_tab_arr.reshape(1, -1)
            if len(X_tab_arr) == 1 and n > 1:
                X_tab_arr = np.repeat(X_tab_arr, n, axis=0)
        K = max(1, self.n_targets)
        if self.mode == "torch":
            model = self._ensure_torch_model()
            torch = _import_torch()
            if model is None or torch is None:
                return self._zero_quantiles(n, K)
            S = torch.from_numpy(self._standardize_seq(X_seq))
            Tt = torch.from_numpy(self._standardize_tab(X_tab_arr)) if self.tab_dim else torch.zeros((n, 0))
            with torch.no_grad():
                out = model(S, Tt).numpy().astype(np.float64)
            y_mean = np.asarray(self.y_mean, dtype=np.float64)
            y_scale = np.asarray(self.y_scale, dtype=np.float64)
            q10 = out[:, :, 0] * y_scale[None, :] + y_mean[None, :]
            q50 = out[:, :, 1] * y_scale[None, :] + y_mean[None, :]
            q90 = out[:, :, 2] * y_scale[None, :] + y_mean[None, :]
            q10s = np.asarray(
                [
                    clip(safe_float(self.q10_scale[k], 1.0), 0.70, 3.0) if k < len(self.q10_scale)
                    else (clip(safe_float(self.q_scale[k], 1.0), 0.70, 3.0) if k < len(self.q_scale) else 1.0)
                    for k in range(K)
                ],
                dtype=np.float64,
            )
            q90s = np.asarray(
                [
                    clip(safe_float(self.q90_scale[k], 1.0), 0.70, 3.0) if k < len(self.q90_scale)
                    else (clip(safe_float(self.q_scale[k], 1.0), 0.70, 3.0) if k < len(self.q_scale) else 1.0)
                    for k in range(K)
                ],
                dtype=np.float64,
            )
            q10 = q50 - np.maximum(q50 - q10, 0.0) * q10s[None, :]
            q90 = q50 + np.maximum(q90 - q50, 0.0) * q90s[None, :]
            q10 = np.minimum(q10, q50)
            q90 = np.maximum(q90, q50)
            return np.stack([q10, q50, q90], axis=2)
        if self.mode == "ridge_fallback" and len(self.ridge_states) == K:
            F = self._fallback_features(X_seq, X_tab_arr)
            q_def = 1.2816 if self.vol_normalized else 30.0
            out = np.zeros((n, K, 3), dtype=np.float64)
            for k in range(K):
                m = TabularRidgeModel.from_state(self.ridge_states[k])
                p = m.predict(F)
                a = min(self.resid_q10[k] if k < len(self.resid_q10) else -q_def, 0.0)
                b = max(self.resid_q90[k] if k < len(self.resid_q90) else q_def, 0.0)
                out[:, k, 0] = p + a
                out[:, k, 1] = p
                out[:, k, 2] = p + b
            return out
        return self._zero_quantiles(n, K)

    def _zero_quantiles(self, n: int, K: int) -> np.ndarray:
        q_def = 1.2816 if self.vol_normalized else 30.0
        out = np.zeros((n, K, 3), dtype=np.float64)
        out[:, :, 0] = -q_def
        out[:, :, 2] = q_def
        return out

    def to_state(self) -> dict[str, Any]:
        return {
            "backend": self.backend, "seq_channels": self.seq_channels,
            "tab_dim": self.tab_dim, "n_targets": self.n_targets,
            "seq_len": self.seq_len, "hidden": self.hidden, "epochs": self.epochs,
            "batch_size": self.batch_size, "lr": self.lr,
            "weight_decay": self.weight_decay, "seed": self.seed,
            "min_torch_rows": self.min_torch_rows, "dropout": self.dropout,
            "purge_bars": self.purge_bars,
            "dilations": [list(self.dilations[0]), list(self.dilations[1])],
            "zero_y_mean": self.zero_y_mean,
            "vol_normalized": self.vol_normalized,
            "mode": self.mode,
            "seq_mean": None if self.seq_mean is None else self.seq_mean.tolist(),
            "seq_std": None if self.seq_std is None else self.seq_std.tolist(),
            "tab_mean": None if self.tab_mean is None else self.tab_mean.tolist(),
            "tab_std": None if self.tab_std is None else self.tab_std.tolist(),
            "y_mean": None if self.y_mean is None else self.y_mean.tolist(),
            "y_scale": None if self.y_scale is None else self.y_scale.tolist(),
            "state_dict_list": self.state_dict_list,
            "ridge_states": [dict(s) for s in self.ridge_states],
            "resid_q10": list(self.resid_q10), "resid_q90": list(self.resid_q90),
            "q_scale": list(self.q_scale),
            "q10_scale": list(self.q10_scale),
            "q90_scale": list(self.q90_scale),
        }

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> "PyTorchSequenceRegressor":
        raw_dils = state.get("dilations")
        if isinstance(raw_dils, Sequence) and len(raw_dils) == 2:
            dils = (tuple(int(v) for v in raw_dils[0]), tuple(int(v) for v in raw_dils[1]))
        else:
            dils = ((1, 2), (1, 3))
        obj = cls(
            backend=str(state.get("backend") or "tcn"),
            seq_channels=safe_int(state.get("seq_channels"), 8),
            tab_dim=safe_int(state.get("tab_dim"), 0),
            n_targets=safe_int(state.get("n_targets"), 1),
            seq_len=safe_int(state.get("seq_len"), 64),
            hidden=safe_int(state.get("hidden"), 24),
            epochs=safe_int(state.get("epochs"), 5),
            batch_size=safe_int(state.get("batch_size"), 128),
            lr=safe_float(state.get("lr"), 1.5e-3),
            weight_decay=safe_float(state.get("weight_decay"), 1e-2),
            seed=safe_int(state.get("seed"), 42),
            min_torch_rows=safe_int(state.get("min_torch_rows"), 24),
            dropout=safe_float(state.get("dropout"), 0.1),
            purge_bars=safe_int(state.get("purge_bars"), 0),
            dilations=dils,
            zero_y_mean=bool(state.get("zero_y_mean", False)),
            vol_normalized=bool(state.get("vol_normalized", False)),
        )
        obj.mode = str(state.get("mode") or "unfitted")
        for name in ("seq_mean", "seq_std", "tab_mean", "tab_std", "y_mean", "y_scale"):
            val = state.get(name)
            setattr(obj, name, None if val is None else np.asarray(val, dtype=np.float64))
        obj.state_dict_list = state.get("state_dict_list")
        obj.ridge_states = [dict(s) for s in (state.get("ridge_states") or [])]
        obj.resid_q10 = [safe_float(v) for v in (state.get("resid_q10") or [])]
        obj.resid_q90 = [safe_float(v) for v in (state.get("resid_q90") or [])]
        obj.q_scale = [clip(safe_float(v, 1.0), 0.70, 3.0) for v in (state.get("q_scale") or [])]
        obj.q10_scale = [clip(safe_float(v, 1.0), 0.70, 3.0) for v in (state.get("q10_scale") or [])]
        obj.q90_scale = [clip(safe_float(v, 1.0), 0.70, 3.0) for v in (state.get("q90_scale") or [])]
        obj._torch_model = None
        return obj



# ---------------------------------------------------------------------------
# Strictly causal trailing Pod scorecard (target_epoch < T only)
# ---------------------------------------------------------------------------
_POD_TABLES = {
    "pod1": "pod1_tech_signals",
    "pod2": "pod2_pattern_signals",
    "pod3": "pod3_news_signals",
    "pod4": "pod4_time_signals",
}


def compute_rolling_pod_scorecard_arrays(
    origins: np.ndarray,
    horizons: Sequence[int],
    oof_preds: Sequence[np.ndarray],
    Y: np.ndarray,
    valid_mask: np.ndarray,
    active_masks: Sequence[np.ndarray] | None = None,
    *,
    half_life_sec: float = 7.0 * 86400.0,
    mae_window: int = 120,
    dir_window: int = 200,
    dir_min_pred_bps: float = 10.0,
) -> tuple[np.ndarray, np.ndarray]:
    """Pure-NumPy mirror of ``CausalPodScorecard`` for zero train/serve skew.

    Returns ``(w_mat, hw_mat)`` each shaped ``(N, H, P)`` where ``w_mat`` holds
    normalized inverse-MAE weights and ``hw_mat`` holds normalized shrunk
    directional-hit excess weights using strictly ``target_epoch < origin[i]``.
    """

    orig = np.asarray(origins, dtype=np.int64)
    N = len(orig)
    H = len(horizons)
    P = len(oof_preds)
    w_mat = np.full((N, H, P), 1.0 / max(1, P), dtype=np.float64)
    hw_mat = np.zeros((N, H, P), dtype=np.float64)
    if N == 0 or H == 0 or P == 0:
        return w_mat, hw_mat
    hl = max(1.0, float(half_life_sec))
    ln2 = math.log(2.0)
    preds_arr = [np.asarray(p, dtype=np.float64) for p in oof_preds]
    for hi, h in enumerate(horizons):
        h_sec = int(h) * 60
        tgts = orig + h_sec
        ok_base = (
            np.asarray(valid_mask, dtype=bool)
            & np.isfinite(Y[:, hi])
        )
        # Pre-filter active settled indices per pod.
        pod_act: list[np.ndarray] = []
        for k in range(P):
            ok_k = ok_base & np.isfinite(preds_arr[k][:, hi])
            if active_masks is not None and k < len(active_masks) and active_masks[k] is not None:
                am = np.asarray(active_masks[k], dtype=bool)
                if am.ndim == 2:
                    ok_k = ok_k & am[:, hi]
                elif am.ndim == 1:
                    ok_k = ok_k & am
            pod_act.append(np.nonzero(ok_k)[0])
        # Track pointers monotonically since orig and tgts are sorted (stable).
        order_check = bool(np.all(np.diff(orig) >= 0)) if N > 1 else True
        if not order_check:
            sort_ord = np.argsort(orig, kind="stable")
        else:
            sort_ord = np.arange(N, dtype=np.int64)
        ends = [0] * P
        for i in sort_ord.tolist():
            T_i = int(orig[i])
            inv = np.zeros(P, dtype=np.float64)
            hit = np.zeros(P, dtype=np.float64)
            for k in range(P):
                act_idx = pod_act[k]
                if act_idx.size == 0:
                    continue
                if order_check:
                    e = ends[k]
                    while e < act_idx.size and int(tgts[act_idx[e]]) < T_i:
                        e += 1
                    ends[k] = e
                    if e == 0:
                        continue
                    sel_all = act_idx[:e]
                else:
                    sel_all = act_idx[tgts[act_idx] < T_i]
                    if sel_all.size == 0:
                        continue
                    sel_all = sel_all[np.argsort(tgts[sel_all], kind="stable")]
                sel_mae = sel_all[-mae_window:] if mae_window > 0 else sel_all
                dt = np.maximum(float(T_i) - tgts[sel_mae].astype(np.float64), 0.0)
                dw = np.maximum(np.exp(-ln2 * dt / hl), 1e-9)
                ae = np.abs(preds_arr[k][sel_mae, hi] - Y[sel_mae, hi])
                mae = float(np.sum(dw * ae) / np.sum(dw))
                if math.isfinite(mae) and mae > 1e-6:
                    inv[k] = 1.0 / max(mae, 1.0)
                sel_dir = sel_all[-dir_window:] if dir_window > 0 else sel_all
                pd_v = preds_arr[k][sel_dir, hi]
                ac_v = Y[sel_dir, hi]
                dm = (np.abs(pd_v) >= float(dir_min_pred_bps)) & (ac_v != 0.0)
                n_dir = int(dm.sum())
                if n_dir >= 10:
                    hr = float(np.mean(np.sign(pd_v[dm]) == np.sign(ac_v[dm])))
                    shrunk_hr = (n_dir * hr + 20.0 * 0.5) / (n_dir + 20.0)
                    hit[k] = max(0.0, shrunk_hr - 0.5)
            inv_s = float(inv.sum())
            hit_s = float(hit.sum())
            w_mat[i, hi, :] = (inv / inv_s) if inv_s > 1e-9 else (1.0 / P)
            hw_mat[i, hi, :] = (hit / hit_s) if hit_s > 1e-9 else 0.0
    return w_mat, hw_mat


class CausalPodScorecard:
    """Reads pod1..pod4 + settled_outcomes strictly with ``target_epoch < T``."""

    def __init__(self, desk_key: str, desk_db_path: Path | str | None = None,
                 desk_conn: sqlite3.Connection | None = None, *,
                 half_life_sec: float = 7.0 * 86400.0, mae_window: int = 120,
                 dir_window: int = 200, dir_min_pred_bps: float = 10.0) -> None:
        self.desk_key = str(desk_key).strip().upper()
        self.desk_db_path = Path(desk_db_path) if desk_db_path is not None else None
        self.desk_conn = desk_conn
        self.half_life_sec = max(1.0, float(half_life_sec))
        self.mae_window = int(mae_window)
        self.dir_window = int(dir_window)
        self.dir_min_pred_bps = float(dir_min_pred_bps)

    def _target_expr(self) -> tuple[str, str]:
        if self.desk_key == "ABSHODEH":
            return "actual_bubble_delta_bps", "is_bubble_valid"
        return "actual_return_bps", "is_valid"

    def _load_conn(self, conn: sqlite3.Connection | None = None) -> tuple[sqlite3.Connection | None, bool]:
        if conn is not None:
            return conn, False
        if self.desk_conn is not None:
            return self.desk_conn, False
        if self.desk_db_path is not None and self.desk_db_path.exists():
            try:
                uri = f"{self.desk_db_path.resolve().as_uri()}?mode=ro"
                c = sqlite3.connect(uri, uri=True, timeout=15.0)
                c.execute("PRAGMA busy_timeout=15000")
                c.row_factory = sqlite3.Row
                return c, True
            except sqlite3.Error:
                return None, False
        return None, False

    @staticmethod
    def _empty_score() -> dict[str, Any]:
        out: dict[str, Any] = {}
        for pod in _POD_TABLES:
            out[pod] = {
                str(h): {
                    "n_settled_le_T": 0, "mae_50_bps": None,
                    "dir_hit_rate_10bps": None, "n_dir": 0,
                    "max_target_epoch_used": None, "causal_ok": True,
                }
                for h in contracts.HORIZONS_MINUTES
            }
        out["_causal_ok_all"] = True
        return out



    def score_at(self, T: int, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        T_int = int(T)
        tgt_col, valid_col = self._target_expr()
        out: dict[str, Any] = {pod: {} for pod in _POD_TABLES}
        any_violation = False
        c, own = self._load_conn(conn)
        if c is None:
            return self._empty_score()
        try:
            cutoff_30d = T_int - 30 * 86400
            settled_rows = c.execute(
                f"SELECT origin_epoch, horizon_min, target_epoch, {tgt_col} AS actual, "
                f"{valid_col} AS valid FROM settled_outcomes "
                "WHERE target_epoch IS NOT NULL AND target_epoch >= ? AND target_epoch < ? "
                "ORDER BY target_epoch ASC",
                (cutoff_30d, T_int),
            ).fetchall()
            if len(settled_rows) < 20:
                settled_rows = c.execute(
                    f"SELECT origin_epoch, horizon_min, target_epoch, {tgt_col} AS actual, "
                    f"{valid_col} AS valid FROM settled_outcomes "
                    "WHERE target_epoch IS NOT NULL AND target_epoch < ? "
                    "ORDER BY target_epoch ASC",
                    (T_int,),
                ).fetchall()
            settled: dict[tuple[int, int], tuple[int, float]] = {}
            min_origin = T_int
            for r in settled_rows:
                try:
                    if int(r["valid"] or 0) != 1:
                        continue
                    actual = r["actual"]
                    if actual is None or not math.isfinite(float(actual)):
                        continue
                    tgt = int(r["target_epoch"])
                    if tgt < T_int:
                        orig = int(r["origin_epoch"])
                        settled[(orig, int(r["horizon_min"]))] = (tgt, float(actual))
                        if orig < min_origin:
                            min_origin = orig
                except (KeyError, TypeError, ValueError):
                    continue
            if not settled:
                return self._empty_score()
            for pod, table in _POD_TABLES.items():
                try:
                    sig_rows = c.execute(
                        f"SELECT origin_epoch, horizon_min, pred_return_bps, regime_tag, model_name FROM {table} "
                        "WHERE horizon_min IN (30,60,120,240) AND origin_epoch >= ? AND origin_epoch <= ? "
                        "ORDER BY origin_epoch ASC",
                        (min_origin, T_int),
                    ).fetchall()
                except sqlite3.Error:
                    try:
                        sig_rows = c.execute(
                            f"SELECT origin_epoch, horizon_min, pred_return_bps, regime_tag, '' FROM {table} "
                            "WHERE horizon_min IN (30,60,120,240) AND origin_epoch >= ? AND origin_epoch <= ? "
                            "ORDER BY origin_epoch ASC",
                            (min_origin, T_int),
                        ).fetchall()
                    except sqlite3.Error:
                        sig_rows = []
                latest: dict[tuple[int, int], tuple[int, int, float]] = {}
                for row_i, r in enumerate(sig_rows):
                    try:
                        rtag = str(r[3] or "").upper()
                        if (
                            "WEEKEND_CLOSED" in rtag
                            or "MAINT_BREAK" in rtag
                            or "NO_NEWS" in rtag
                            or "STALE_OFFERS" in rtag
                            or "STALE_BARS" in rtag
                        ):
                            continue
                        pred = float(r[2])
                        if not math.isfinite(pred):
                            continue
                        mname = str(r[4] or "").upper()
                        rank = 0 if ("FALLBACK" in mname or "WEEKEND" in mname or "MAINT" in mname or "ZERO" in mname) else 1
                        key = (int(r[0]), int(r[1]))
                        prev = latest.get(key)
                        cand = (rank, row_i, pred)
                        if prev is None or (cand[0], cand[1]) >= (prev[0], prev[1]):
                            latest[key] = cand
                    except (TypeError, ValueError):
                        continue
                for h in contracts.HORIZONS_MINUTES:
                    pairs: list[tuple[int, float, float]] = []
                    for (origin, hh), (_rank, _ri, pred) in latest.items():
                        if hh != int(h):
                            continue
                        s = settled.get((origin, hh))
                        if s is not None:
                            pairs.append((s[0], pred, s[1]))
                    pairs.sort(key=lambda x: x[0])
                    rec = {
                        "n_settled_le_T": int(len(pairs)),
                        "mae_50_bps": None, "dir_hit_rate_10bps": None,
                        "n_dir": 0, "max_target_epoch_used": None, "causal_ok": True,
                    }
                    if pairs:
                        max_tgt = max(p[0] for p in pairs)
                        rec["max_target_epoch_used"] = int(max_tgt)
                        if max_tgt >= T_int:
                            rec["causal_ok"] = False
                            any_violation = True
                    pairs_mae = pairs[-self.mae_window:] if self.mae_window > 0 else pairs
                    if pairs_mae:
                        tgts = np.asarray([p[0] for p in pairs_mae], dtype=np.float64)
                        preds = np.asarray([p[1] for p in pairs_mae], dtype=np.float64)
                        acts = np.asarray([p[2] for p in pairs_mae], dtype=np.float64)
                        decay = np.exp(-math.log(2.0) * np.maximum(T_int - tgts, 0.0) / self.half_life_sec)
                        w = np.maximum(decay, 1e-9)
                        rec["mae_50_bps"] = float(np.sum(w * np.abs(preds - acts)) / np.sum(w))
                    dir_pairs = pairs[-self.dir_window:] if self.dir_window > 0 else pairs
                    if dir_pairs:
                        preds = np.asarray([p[1] for p in dir_pairs], dtype=np.float64)
                        acts = np.asarray([p[2] for p in dir_pairs], dtype=np.float64)
                        mask = (np.abs(preds) >= self.dir_min_pred_bps) & (acts != 0.0)
                        rec["n_dir"] = int(mask.sum())
                        if mask.any():
                            rec["dir_hit_rate_10bps"] = float(
                                np.mean(np.sign(preds[mask]) == np.sign(acts[mask]))
                            )
                    out[pod][str(h)] = rec
        finally:
            if own:
                try:
                    c.close()
                except sqlite3.Error:
                    pass
        out["_causal_ok_all"] = bool(not any_violation)
        return out

    def weight_vectors(self, T: int, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        sc = self.score_at(T, conn=conn)
        pods = list(_POD_TABLES.keys())
        mae_w: dict[int, np.ndarray] = {}
        hit_w: dict[int, np.ndarray] = {}
        for h in contracts.HORIZONS_MINUTES:
            inv = np.zeros(len(pods), dtype=np.float64)
            hit = np.zeros(len(pods), dtype=np.float64)
            for k, pod in enumerate(pods):
                rec = sc.get(pod, {}).get(str(h), {})
                mae = rec.get("mae_50_bps")
                if mae is not None and float(mae) > 1e-6:
                    inv[k] = 1.0 / max(float(mae), 1.0)
                hr = rec.get("dir_hit_rate_10bps")
                n_dir = safe_int(rec.get("n_dir"), 0)
                if hr is not None and n_dir >= 10:
                    shrunk_hr = (n_dir * float(hr) + 20.0 * 0.5) / (n_dir + 20.0)
                    hit[k] = max(0.0, shrunk_hr - 0.5)
            inv = inv / inv.sum() if inv.sum() > 1e-9 else np.full(len(pods), 1.0 / len(pods))
            hit = hit / hit.sum() if hit.sum() > 1e-9 else np.zeros(len(pods))
            mae_w[int(h)] = inv
            hit_w[int(h)] = hit
        return {"mae_w": mae_w, "hit_w": hit_w, "score": sc}



# ---------------------------------------------------------------------------
# Desk Head LLM (openai/gpt-6-luna ONLY; fail-open to deterministic B0)
# ---------------------------------------------------------------------------
_LLM_SPEND_MEMORY: dict[tuple[str, str], float] = {}
_LLM_CALLS_MEMORY: dict[tuple[str, str], int] = {}


def _ensure_meta_table(conn: sqlite3.Connection | None) -> bool:
    if conn is None:
        return False
    if _meta_table_exists(conn):
        return True
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS v33_runtime_meta ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_epoch INTEGER NOT NULL DEFAULT 0)"
        )
        conn.commit()
        return True
    except sqlite3.Error:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        return False


def _meta_table_exists(conn: sqlite3.Connection) -> bool:
    try:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='v33_runtime_meta'"
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def _meta_read(conn: sqlite3.Connection, key: str) -> str | None:
    if conn is None or not _meta_table_exists(conn):
        return None
    try:
        row = conn.execute("SELECT value FROM v33_runtime_meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row[0])
    except sqlite3.Error:
        return None


def _meta_write(conn: sqlite3.Connection, key: str, value: str, epoch: int) -> None:
    if conn is None or not _ensure_meta_table(conn):
        return
    try:
        conn.execute(
            "INSERT INTO v33_runtime_meta (key, value, updated_epoch) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_epoch=excluded.updated_epoch",
            (key, str(value), int(epoch)),
        )
        conn.commit()
    except sqlite3.Error:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass


def _open_runtime_conn(runtime_conn: sqlite3.Connection | None,
                       runtime_db_path: Path | str | None) -> tuple[sqlite3.Connection | None, bool]:
    if runtime_conn is not None:
        try:
            runtime_conn.execute("PRAGMA busy_timeout=15000")
        except sqlite3.Error:
            pass
        return runtime_conn, False
    if runtime_db_path is not None:
        try:
            p = Path(runtime_db_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            c = sqlite3.connect(str(p), timeout=15.0)
            c.execute("PRAGMA busy_timeout=15000")
            try:
                c.execute("PRAGMA journal_mode=WAL")
            except sqlite3.Error:
                pass
            c.execute(
                "CREATE TABLE IF NOT EXISTS v33_runtime_meta ("
                "key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_epoch INTEGER NOT NULL DEFAULT 0)"
            )
            c.commit()
            return c, True
        except sqlite3.Error:
            return None, False
    return None, False


def _get_llm_spend(runtime_conn: sqlite3.Connection | None, day: str,
                   desk_key: str = "GLOBAL") -> float:
    mem_key = (str(desk_key).strip().upper(), str(day))
    with _LLM_BUDGET_LOCK:
        mem_val = safe_float(_LLM_SPEND_MEMORY.get(mem_key, 0.0), 0.0)
        if runtime_conn is not None:
            val = _meta_read(runtime_conn, f"llm_spend_usd:{day}")
            if val is not None:
                return max(safe_float(val, 0.0), mem_val)
        return mem_val


def _record_llm_spend(runtime_conn: sqlite3.Connection | None, day: str,
                      cost_usd: float, epoch: int,
                      desk_key: str = "GLOBAL",
                      count_call: bool = True) -> float:
    mem_key = (str(desk_key).strip().upper(), str(day))
    cost = max(0.0, safe_float(cost_usd, 0.0))
    with _LLM_BUDGET_LOCK:
        if runtime_conn is not None and _ensure_meta_table(runtime_conn):
            try:
                runtime_conn.execute("BEGIN IMMEDIATE")
                row_s = runtime_conn.execute(
                    "SELECT value FROM v33_runtime_meta WHERE key = ?",
                    (f"llm_spend_usd:{day}",),
                ).fetchone()
                prev = safe_float(row_s[0], 0.0) if row_s is not None else 0.0
                total = round(prev + cost, 6)
                runtime_conn.execute(
                    "INSERT INTO v33_runtime_meta (key, value, updated_epoch) VALUES (?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_epoch=excluded.updated_epoch",
                    (f"llm_spend_usd:{day}", f"{total:.6f}", int(epoch)),
                )
                if count_call:
                    row_c = runtime_conn.execute(
                        "SELECT value FROM v33_runtime_meta WHERE key = ?",
                        (f"llm_calls:{day}",),
                    ).fetchone()
                    calls = (safe_int(row_c[0], 0) if row_c is not None else 0) + 1
                    runtime_conn.execute(
                        "INSERT INTO v33_runtime_meta (key, value, updated_epoch) VALUES (?,?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_epoch=excluded.updated_epoch",
                        (f"llm_calls:{day}", str(calls), int(epoch)),
                    )
                runtime_conn.commit()
                _LLM_SPEND_MEMORY[mem_key] = total
                return total
            except sqlite3.Error:
                try:
                    runtime_conn.rollback()
                except sqlite3.Error:
                    pass
                prev = safe_float(_LLM_SPEND_MEMORY.get(mem_key, 0.0), 0.0)
                total = round(prev + cost, 6)
                _LLM_SPEND_MEMORY[mem_key] = total
                return total
        prev = safe_float(_LLM_SPEND_MEMORY.get(mem_key, 0.0), 0.0)
        total = round(prev + cost, 6)
        _LLM_SPEND_MEMORY[mem_key] = total
        if count_call:
            _LLM_CALLS_MEMORY[mem_key] = int(_LLM_CALLS_MEMORY.get(mem_key, 0)) + 1
        return total


def validate_llm_model_id(model_id: str | None = None) -> str:
    """Enforce allowed V3.3 production LLM ids (never deepseek)."""

    resolved = str(model_id if model_id is not None else contracts.V33_LLM_MODEL_ID).strip()
    lowered = resolved.lower()
    for sub in contracts.V33_FORBIDDEN_LLM_SUBSTRINGS:
        if str(sub).lower() in lowered:
            raise ValueError(f"forbidden LLM model id rejected: {resolved!r}")
    if resolved not in contracts.V33_ALLOWED_LLM_MODEL_IDS:
        allowed = ", ".join(sorted(contracts.V33_ALLOWED_LLM_MODEL_IDS))
        raise ValueError(f"LLM model id must be one of ({allowed}), got {resolved!r}")
    return resolved


def _normalize_b0_map(b0_predictions: Any) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    src = b0_predictions
    if isinstance(src, Mapping) and "predictions" in src and isinstance(src["predictions"], Mapping):
        src = src["predictions"]
    if not isinstance(src, Mapping):
        src = {}
    for h in contracts.HORIZONS_MINUTES:
        item = src.get(h, src.get(str(h)))
        if item is None:
            continue
        if isinstance(item, Mapping):
            pred = safe_float(item.get("pred_bps", item.get("pred_return_bps", item.get("q50_bps"))), 0.0)
            sigma = max(MIN_SIGMA_BPS, safe_float(item.get("sigma_bps"), MIN_SIGMA_BPS))
            q10 = safe_float(item.get("q10_bps"), pred - 1.2816 * sigma)
            q50 = safe_float(item.get("q50_bps", item.get("pred_bps", pred)), pred)
            q90 = safe_float(item.get("q90_bps"), pred + 1.2816 * sigma)
            if q10 > q50:
                q10 = q50
            if q90 < q50:
                q90 = q50
            out[str(h)] = {
                "pred_bps": pred, "sigma_bps": sigma,
                "q10_bps": q10, "q50_bps": q50, "q90_bps": q90,
                "max_abs_bps": max(MIN_SIGMA_BPS, safe_float(item.get("max_abs_bps"), CLAMP_VOL_MULT * sigma)),
            }
        else:
            try:
                pred = safe_float(getattr(item, "pred_return_bps", 0.0), 0.0)
                sigma = max(MIN_SIGMA_BPS, safe_float(getattr(item, "sigma_bps", MIN_SIGMA_BPS), MIN_SIGMA_BPS))
                q10 = safe_float(getattr(item, "q10_bps", pred - 1.2816 * sigma), pred - 1.2816 * sigma)
                q50 = safe_float(getattr(item, "q50_bps", pred), pred)
                q90 = safe_float(getattr(item, "q90_bps", pred + 1.2816 * sigma), pred + 1.2816 * sigma)
                out[str(h)] = {
                    "pred_bps": pred, "sigma_bps": sigma,
                    "q10_bps": min(q10, q50), "q50_bps": q50, "q90_bps": max(q90, q50),
                    "max_abs_bps": CLAMP_VOL_MULT * sigma,
                }
            except Exception:
                continue
    return out



def _fallback_b0_predictions(b0_map: Mapping[str, Mapping[str, float]], *,
                             used: bool = False, error: str | None = None,
                             llm_calls: int = 0, reason: str = "",
                             spend_today: float = 0.0,
                             budget_exceeded: bool = False,
                             weekend: bool = False,
                             model_id: str | None = None) -> dict[str, Any]:
    preds: dict[str, dict[str, Any]] = {}
    for h, item in b0_map.items():
        preds[str(h)] = {
            "pred_bps": float(item["pred_bps"]),
            "q10_bps": float(item["q10_bps"]),
            "q50_bps": float(item["q50_bps"]),
            "q90_bps": float(item["q90_bps"]),
            "sigma_bps": float(item["sigma_bps"]),
            "max_abs_bps": float(item["max_abs_bps"]),
            "adj_bps": 0.0, "veto_neutral": False,
            "clamp_activated": False, "confidence_mult": 1.0,
        }
    return {
        "used": bool(used), "tier": "DESK_HEAD_LIVE" if used else "B0_NUMERIC",
        "model_id": str(model_id or contracts.V33_LLM_MODEL_ID), "llm_calls": int(llm_calls),
        "error": error, "reason_fa": str(reason or ""), "confidence_mult": 1.0,
        "clamp_activated": False, "predictions": preds,
        "spend_usd_today": float(spend_today),
        "budget_exceeded": bool(budget_exceeded),
        "is_weekend_closed": 1 if weekend else 0,
    }


def clamp_adjustment_bps(adj_bps: Any, b0_sigma: Any) -> tuple[float, bool]:
    sig = max(MIN_SIGMA_BPS, safe_float(b0_sigma, MIN_SIGMA_BPS))
    try:
        if adj_bps is None or isinstance(adj_bps, bool):
            return 0.0, True
        raw = float(adj_bps)
        if not math.isfinite(raw):
            return 0.0, True
    except (TypeError, ValueError):
        return 0.0, True
    lim = MAX_LLM_ADJ_MULT * sig
    clamped = clip(raw, -lim, lim)
    return float(clamped), bool(abs(clamped - raw) > 1e-9)


def _apply_llm_response(
    obj: Mapping[str, Any],
    b0_map: Mapping[str, Mapping[str, float]],
    *,
    max_adj_mult: float = MAX_LLM_ADJ_MULT,
) -> dict[str, Any] | None:
    if not isinstance(obj, Mapping):
        return None
    adj_raw = obj.get("adjustments")
    fc_raw = obj.get("forecasts")
    has_adj = isinstance(adj_raw, Mapping) and len(adj_raw) > 0
    has_fc = isinstance(fc_raw, Mapping) and len(fc_raw) > 0
    if not has_adj and not has_fc:
        return None
    cm = clip(safe_float(obj.get("confidence_mult"), 1.0), 0.5, 2.0)
    reason = str(obj.get("reason_fa") or "")[:600]
    preds: dict[str, dict[str, Any]] = {}
    clamp_any = False
    eff_max_adj_mult = max(0.0, float(max_adj_mult))
    any_matched = False
    for h, item in b0_map.items():
        b = dict(item)
        adj = 0.0
        veto = False
        found = False
        adj_present = False
        if has_adj and isinstance(adj_raw, Mapping):
            src_item = adj_raw.get(str(h), adj_raw.get(int(h) if str(h).isdigit() else h))
            if isinstance(src_item, Mapping):
                veto = bool(src_item.get("veto_neutral", False))
                if "adj_bps" in src_item and src_item.get("adj_bps") is not None:
                    adj = src_item.get("adj_bps", 0.0)
                    adj_present = True
                elif not veto:
                    adj = 0.0
                    adj_present = True
                found = True
        if not found and has_fc and isinstance(fc_raw, Mapping):
            src_item = fc_raw.get(str(h), fc_raw.get(int(h) if str(h).isdigit() else h))
            if isinstance(src_item, Mapping):
                target = src_item.get("pred_bps")
                if target is not None:
                    adj = safe_float(target, b["pred_bps"]) - b["pred_bps"]
                    adj_present = True
                    found = True
        if not found:
            preds[str(h)] = {
                **b, "adj_bps": 0.0, "veto_neutral": False,
                "clamp_activated": False, "confidence_mult": cm,
            }
            continue
        any_matched = True
        if veto and not adj_present:
            adj_c, adj_clamped = 0.0, False
        else:
            sig = max(MIN_SIGMA_BPS, safe_float(b["sigma_bps"], MIN_SIGMA_BPS))
            if eff_max_adj_mult == MAX_LLM_ADJ_MULT:
                adj_c, adj_clamped = clamp_adjustment_bps(adj, sig)
            else:
                try:
                    raw_a = float(adj) if not isinstance(adj, bool) and adj is not None else 0.0
                    if not math.isfinite(raw_a):
                        adj_c, adj_clamped = 0.0, True
                    else:
                        lim_a = eff_max_adj_mult * sig
                        adj_c = clip(raw_a, -lim_a, lim_a)
                        adj_clamped = bool(abs(adj_c - raw_a) > 1e-9)
                except (TypeError, ValueError):
                    adj_c, adj_clamped = 0.0, True
        clamp_any = clamp_any or adj_clamped
        lim = max(MIN_SIGMA_BPS, safe_float(b.get("max_abs_bps"), CLAMP_VOL_MULT * b["sigma_bps"]))
        # Never permit LLM to shrink conformal intervals below B0 width.
        width_mult = clip(1.0 / cm, 1.0, 1.8)
        outer_clamped = False
        if veto:
            veto_wm = max(1.0, width_mult)
            final = 0.0
            q50 = 0.0
            q10 = -max(MIN_SIGMA_BPS, b["pred_bps"] - b["q10_bps"]) * veto_wm
            q90 = max(MIN_SIGMA_BPS, b["q90_bps"] - b["pred_bps"]) * veto_wm
            sig = max(MIN_SIGMA_BPS, b["sigma_bps"], (q90 - q10) / 2.5631)
            eff_adj = -b["pred_bps"]
        else:
            raw_final = b["pred_bps"] + adj_c
            final = clip(raw_final, -lim, lim) if math.isfinite(raw_final) else 0.0
            if abs(final - raw_final) > 1e-9:
                outer_clamped = True
                clamp_any = True
            q10 = final + (b["q10_bps"] - b["pred_bps"]) * width_mult
            q90 = final + (b["q90_bps"] - b["pred_bps"]) * width_mult
            q50 = final
            if q10 > q50:
                q10 = q50
            if q90 < q50:
                q90 = q50
            sig = max(MIN_SIGMA_BPS, (q90 - q10) / 2.5631)
            eff_adj = final - b["pred_bps"]
        preds[str(h)] = {
            "pred_bps": float(final), "q10_bps": float(q10), "q50_bps": float(q50),
            "q90_bps": float(q90), "sigma_bps": float(sig),
            "max_abs_bps": float(lim), "adj_bps": float(eff_adj),
            "veto_neutral": bool(veto),
            "clamp_activated": bool(adj_clamped or outer_clamped),
            "confidence_mult": float(cm),
        }
    if not any_matched:
        return None
    return {
        "predictions": preds, "confidence_mult": cm, "reason_fa": reason,
        "clamp_activated": bool(clamp_any),
    }



def call_desk_head_llm(
    desk_key: str, origin_epoch: int, b0_predictions: Any,
    dossier: Mapping[str, Any] | None = None, *,
    use_llm: bool = False, api_key: str | None = None,
    env_path: Path | str | None = None, model_id: str | None = None,
    daily_budget_usd: float = DEFAULT_LLM_DAILY_BUDGET_USD,
    runtime_conn: sqlite3.Connection | None = None,
    runtime_db_path: Path | str | None = None,
    budget_conn: sqlite3.Connection | None = None,
    budget_db_path: Path | str | None = None,
    http_call: Callable[..., Any] | None = None,
    max_tokens: int = 1200, timeout_sec: int = 30, utc_date: str | None = None,
    system_prompt_extra: str = "",
) -> dict[str, Any]:
    """One gated Desk/Master LLM adjustment (fail-open to backup/B0)."""

    resolved_model = validate_llm_model_id(model_id)
    is_gemini = resolved_model.startswith("models/gemini-")
    T = int(origin_epoch)
    b0_map = _normalize_b0_map(b0_predictions)
    is_xau = str(desk_key).strip().upper() == "XAU"
    weekend = bool(is_xau and is_xau_weekend_closed(T))
    maint = bool(is_xau and (not weekend) and is_xau_daily_maintenance(T))
    day = str(utc_date or datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    use_central_budget = (budget_conn is not None) or (budget_db_path is not None)
    if use_central_budget:
        conn, own_conn = _open_runtime_conn(budget_conn, budget_db_path)
        dk = "GLOBAL"
    else:
        conn, own_conn = _open_runtime_conn(runtime_conn, runtime_db_path)
        dk = str(desk_key).strip().upper()
    try:
        spend = _get_llm_spend(conn, day, desk_key=dk)
        if weekend or maint:
            return _fallback_b0_predictions(
                b0_map, used=False,
                error="xau_weekend_closed" if weekend else "xau_daily_maintenance",
                llm_calls=0, spend_today=spend, weekend=weekend, model_id=resolved_model,
            )
        if not use_llm:
            return _fallback_b0_predictions(
                b0_map, used=False, error=None, llm_calls=0, spend_today=spend,
                model_id=resolved_model,
            )
        budget = max(0.0, safe_float(daily_budget_usd, DEFAULT_LLM_DAILY_BUDGET_USD))
        if spend >= budget:
            return _fallback_b0_predictions(
                b0_map, used=False, error="daily_budget_exceeded", llm_calls=0,
                spend_today=spend, budget_exceeded=True, model_id=resolved_model,
            )
        key = str(api_key or "").strip()
        if not key:
            try:
                key = str(
                    (llm_router.load_gemini_api_key(env_path) if is_gemini else llm_router.load_openrouter_api_key(env_path))
                    or ""
                ).strip()
            except Exception:
                key = ""
        if not key and not is_gemini:
            return _fallback_b0_predictions(
                b0_map, used=False, error="missing_api_key", llm_calls=0, spend_today=spend,
                model_id=resolved_model,
            )
        system_prompt = (
            "You are the V3.3 Desk Head risk reviewer. Never invent prices. "
            "Return ONLY JSON with adjustments per horizon (adj_bps, veto_neutral), "
            "confidence_mult (0.5..2.0) and reason_fa. Adjust the deterministic B0 "
            "anchor by at most +/-1.25*sigma_bps; final is clamped to +/-2*sigma_bps."
        )
        if str(system_prompt_extra or "").strip():
            system_prompt = f"{system_prompt} {str(system_prompt_extra).strip()}"
        user_obj = {
            "desk_key": str(desk_key).upper(), "origin_epoch": T, "model_id": resolved_model,
            "b0_anchor": {h: {k: round(float(v), 4) for k, v in item.items()} for h, item in b0_map.items()},
            "dossier": sanitize_json(dict(dossier or {})),
            "output_schema": {
                "adjustments": {str(h): {"adj_bps": "float", "veto_neutral": "bool"} for h in contracts.HORIZONS_MINUTES},
                "confidence_mult": "float 0.5..2.0", "reason_fa": "short Persian explanation",
            },
        }
        user_content = json.dumps(user_obj, ensure_ascii=False, separators=(",", ":"))

        def _invoke_once(target_model: str, target_key: str) -> tuple[dict[str, Any] | None, float, str | None]:
            target_is_gemini = target_model.startswith("models/gemini-")
            try:
                if http_call is not None:
                    result = http_call(
                        system_prompt=system_prompt, user_content=user_content, api_key=target_key,
                        model_id=target_model, temperature=0.1,
                        max_tokens=int(max_tokens), timeout_sec=int(timeout_sec),
                    )
                elif target_is_gemini:
                    result = llm_router.call_gemini_json(
                        system_prompt=system_prompt, user_content=user_content, api_key=target_key,
                        model_id=target_model, temperature=0.1,
                        max_output_tokens=int(max_tokens), thinking_level="low",
                        timeout_sec=int(timeout_sec),
                    )
                else:
                    result = llm_router.call_openrouter_json(
                        system_prompt=system_prompt, user_content=user_content, api_key=target_key,
                        model_id=target_model, temperature=0.1,
                        max_tokens=int(max_tokens), timeout_sec=int(timeout_sec),
                    )
            except Exception as exc:
                return None, _record_llm_spend(conn, day, 0.0, T, desk_key=dk, count_call=False), f"llm_call_exception: {type(exc).__name__}"

            obj: Any = None
            tokens: Mapping[str, Any] = {}
            err: str | None = None
            if isinstance(result, tuple) and len(result) >= 3:
                obj, tokens, err = result[0], result[1], result[2]
            elif isinstance(result, Mapping):
                obj = result
            else:
                err = "invalid_llm_return"
            if not isinstance(tokens, Mapping):
                tokens = {}
            cost = 0.0
            billed = tokens.get("billed_cost_usd")
            if isinstance(billed, (int, float)) and not isinstance(billed, bool) and math.isfinite(float(billed)):
                cost = float(billed)
            else:
                try:
                    cost = float(llm_router.estimate_call_cost_usd(
                        target_model,
                        prompt_tokens=safe_int(tokens.get("prompt_tokens"), 0),
                        candidates_tokens=safe_int(tokens.get("candidates_tokens"), 0),
                        thoughts_tokens=safe_int(tokens.get("thoughts_tokens"), 0),
                    ))
                except Exception:
                    cost = 0.0
            spend_after_call = _record_llm_spend(conn, day, cost, T, desk_key=dk)
            if err or not isinstance(obj, Mapping):
                return None, spend_after_call, str(err or "invalid_llm_response")[:220]
            parsed_obj = _apply_llm_response(obj, b0_map)
            if parsed_obj is None:
                return None, spend_after_call, "invalid_llm_response"
            return parsed_obj, spend_after_call, None

        total_calls = 0
        spend_after = spend
        parsed: dict[str, Any] | None = None
        effective_model = resolved_model
        primary_error: str | None = None

        if key:
            total_calls += 1
            parsed, spend_after, primary_error = _invoke_once(resolved_model, key)
        else:
            primary_error = "missing_api_key"

        # Automatic cross-provider fail-open backup for Gemini Master Brain calls
        # when primary Gemini call failed (key missing, API error, or bad JSON).
        if parsed is None and is_gemini and http_call is None:
            try:
                backup_key = str(llm_router.load_openrouter_api_key(env_path) or "").strip()
            except Exception:
                backup_key = ""
            if backup_key and spend_after < budget:
                total_calls += 1
                backup_model = contracts.V33_LLM_MODEL_ID
                backup_parsed, spend_after, backup_err = _invoke_once(backup_model, backup_key)
                if backup_parsed is not None:
                    parsed = backup_parsed
                    effective_model = backup_model
                elif primary_error is None:
                    primary_error = backup_err

        if parsed is None:
            return _fallback_b0_predictions(
                b0_map, used=False, error=str(primary_error or "invalid_llm_response")[:220],
                llm_calls=total_calls, spend_today=spend_after, model_id=resolved_model,
            )
        return {
            "used": True, "tier": "DESK_HEAD_LIVE", "model_id": effective_model,
            "llm_calls": total_calls, "error": None, "reason_fa": parsed["reason_fa"],
            "confidence_mult": float(parsed["confidence_mult"]),
            "clamp_activated": bool(parsed["clamp_activated"]),
            "predictions": parsed["predictions"],
            "spend_usd_today": float(spend_after),
            "budget_exceeded": False, "is_weekend_closed": 0,
        }
    finally:
        if own_conn and conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


# ---------------------------------------------------------------------------
# Fast causality helper used by tests
# ---------------------------------------------------------------------------
def _to_comparable(obj: Any) -> Any:
    if isinstance(obj, Mapping):
        return {str(k): _to_comparable(v) for k, v in obj.items()}
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    if isinstance(obj, np.generic):
        return obj.item()
    if isinstance(obj, (list, tuple)):
        return [_to_comparable(v) for v in obj]
    if isinstance(obj, HorizonPrediction):
        return _to_comparable(obj.to_row("HERAT"))
    if isinstance(obj, DeskTickResult):
        return _to_comparable(obj.to_dict())
    if hasattr(obj, "__dict__") and not isinstance(obj, (str, bytes, int, float, bool, type(None))):
        return _to_comparable(vars(obj))
    return obj


def max_nested_diff(a: Any, b: Any) -> float:
    """Maximum absolute numeric difference between two nested structures."""

    a = _to_comparable(a)
    b = _to_comparable(b)
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        if set(a.keys()) != set(b.keys()):
            return math.inf
        return max([max_nested_diff(a[k], b[k]) for k in a] or [0.0])
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return math.inf
        return max([max_nested_diff(x, y) for x, y in zip(a, b)] or [0.0])
    if (isinstance(a, (int, float)) and not isinstance(a, bool)
            and isinstance(b, (int, float)) and not isinstance(b, bool)):
        fa, fb = float(a), float(b)
        if math.isnan(fa) and math.isnan(fb):
            return 0.0
        if not (math.isfinite(fa) and math.isfinite(fb)):
            return 0.0 if fa == fb else math.inf
        return abs(fa - fb)
    if a == b:
        return 0.0
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b))
    return math.inf


def zero_future_diff_check(before: Any, after: Any, *, atol: float = 0.0) -> bool:
    """True iff every nested numeric/string value is identical (0.0 diff)."""

    return bool(max_nested_diff(before, after) <= float(atol))

