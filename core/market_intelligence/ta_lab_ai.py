"""Causal CPU-AI layers plus a purged expanding walk-forward quantile benchmark.

Layers:

* ``CausalRegimeHMM`` - 3-state Gaussian HMM with a strictly causal forward
  filter (``filter_proba`` never calls ``predict_proba``/``predict``).
* ``causal_ruptures_break_features`` - PELT change-point recency features that
  only ever inspect a trailing window.
* ``causal_stumpy_analog_features`` - z-normalised ``stumpy.mass`` analog
  search whose matches and forward outcomes all mature strictly before ``t``.
* ``build_tri_asset_features`` - cross-market alignment/bubble context.
* Purged expanding walk-forward quantile benchmark (``zero_return``,
  ``ta_rule_score``, ``lgbm_ta_quantile``, optional ``granite_ttm_ta`` and the
  validation-tuned ``ta_regime_ensemble``).
"""

from __future__ import annotations

import math
from typing import Any, Sequence

import numpy as np
from scipy.optimize import minimize
from scipy.signal import fftconvolve
from scipy.special import logsumexp
from sklearn.linear_model import RidgeCV

from core.market_intelligence.ta_lab_data import (
    ALL_ASSETS,
    COMPANION_MAX_STALENESS_SECONDS,
    TIMEFRAME_SECONDS,
    AssetBars,
    align_companion_series,
    compute_parity_and_bubble,
)
from core.market_intelligence.ta_lab_indicators import (
    _causal_roll_mean,
    _causal_roll_std,
)

EPS = 1e-12
TWO_PI = 2.0 * math.pi

BULL_CALM = "BULL_CALM"
RANGE_COMPRESSED = "RANGE_COMPRESSED"
HIGH_VOL_BEAR = "HIGH_VOL_BEAR"
REGIME_NAMES: tuple[str, ...] = (BULL_CALM, RANGE_COMPRESSED, HIGH_VOL_BEAR)

REGIME_FEATURE_NAMES: tuple[str, ...] = (
    "ret_1_bps",
    "realized_vol_12_bps",
    "atr_pct_bps",
    "ema_21_slope_bps",
)

HMM_FEATURE_NAMES: tuple[str, ...] = (
    "hmm_p_bull",
    "hmm_p_range",
    "hmm_p_bear",
)

NON_STATIONARY_ML_EXCLUDE: frozenset[str] = frozenset({"atr_14", "parity_toman"})

ZERO_RETURN = "zero_return"
TA_RULE = "ta_rule_score"
LGBM_QUANTILE = "lgbm_ta_quantile"
GRANITE_TTM = "granite_ttm_ta"
REGIME_ENSEMBLE = "ta_regime_ensemble"

HORIZONS_BY_TIMEFRAME: dict[str, tuple[int, ...]] = {
    "15m": (4, 16),
    "1h": (4, 12),
    "4h": (6,),
}

ANALOG_FEATURE_NAMES: tuple[str, ...] = (
    "analog_mean_ret_bps",
    "analog_up_prob",
    "analog_p10_bps",
    "analog_p90_bps",
    "analog_best_dist",
)
ANALOG_NEUTRAL: tuple[float, ...] = (0.0, 0.5, 0.0, 0.0, 10.0)


def _quantile_bin_probs(scores: np.ndarray, edges: np.ndarray) -> np.ndarray:
    bins = np.clip(np.digitize(scores, edges), 0, 2)
    proba = np.zeros((scores.shape[0], 3), dtype=np.float64)
    proba[np.arange(scores.shape[0]), bins] = 1.0
    return proba
class CausalRegimeHMM:
    """Three-state Gaussian HMM with a strictly causal forward filter."""

    n_components = 3

    def __init__(self, *, seed: int = 0, n_iter: int = 100, tol: float = 1e-3) -> None:
        self.seed = int(seed)
        self.n_iter = int(n_iter)
        self.tol = float(tol)
        self.is_fitted_ = False
        self.model: Any | None = None
        self.means_: np.ndarray | None = None
        self.vars_: np.ndarray | None = None
        self.startprob_: np.ndarray | None = None
        self.transmat_: np.ndarray | None = None
        self._mean: np.ndarray | None = None
        self._std: np.ndarray | None = None
        self._fallback = False
        self._fallback_edges: np.ndarray | None = None
        self._fallback_map: np.ndarray | None = None

    # ------------------------------------------------------------------ fit
    def fit(self, X_train: np.ndarray) -> "CausalRegimeHMM":
        X = np.asarray(X_train, dtype=np.float64)
        if X.ndim != 2:
            raise ValueError("X_train must be two-dimensional")
        n_samples = X.shape[0]
        self._mean = X.mean(axis=0)
        self._std = np.where(X.std(axis=0) < 1e-6, 1.0, X.std(axis=0))
        Z = np.nan_to_num(
            (X - self._mean) / self._std, nan=0.0, posinf=0.0, neginf=0.0
        )

        if n_samples < max(10, 4 * self.n_components):
            self._fit_fallback(Z)
            return self

        try:
            from hmmlearn.hmm import GaussianHMM

            model = GaussianHMM(
                n_components=self.n_components,
                covariance_type="diag",
                n_iter=self.n_iter,
                tol=self.tol,
                random_state=self.seed,
            )
            model.fit(Z)
            means = np.asarray(model.means_, dtype=np.float64)
            covars = np.asarray(model.covars_, dtype=np.float64)
            if covars.ndim == 3:
                # ``hmmlearn`` exposes full matrices even for ``diag`` covariances.
                covars = np.diagonal(covars, axis1=1, axis2=2)
            startprob = np.asarray(model.startprob_, dtype=np.float64)
            transmat = np.asarray(model.transmat_, dtype=np.float64)
            if not (
                np.isfinite(means).all()
                and np.isfinite(covars).all()
                and np.isfinite(startprob).all()
                and np.isfinite(transmat).all()
            ):
                raise ValueError("non-finite HMM parameters")
            self.model = model
            self._apply_canonical_order(means, covars, startprob, transmat)
            self._fallback = False
            self.is_fitted_ = True
            return self
        except Exception:
            self._fit_fallback(Z)
            return self

    def _fit_fallback(self, Z: np.ndarray) -> None:
        score = Z[:, 0]
        edges = np.quantile(score, [1.0 / 3.0, 2.0 / 3.0])
        bins = np.clip(np.digitize(score, edges), 0, 2)
        bin_means = np.asarray(
            [score[bins == b].mean() if (bins == b).any() else 0.0 for b in range(3)]
        )
        order = np.argsort(bin_means)
        mapping = np.empty(3, dtype=np.int64)
        mapping[order[0]] = 2
        mapping[order[1]] = 1
        mapping[order[2]] = 0
        self._fallback_edges = edges
        self._fallback_map = mapping
        self._fallback = True
        self.model = None
        self.means_ = None
        self.vars_ = None
        self.startprob_ = np.full(3, 1.0 / 3.0)
        self.transmat_ = np.full((3, 3), 1.0 / 3.0)
        self.is_fitted_ = True
    def _apply_canonical_order(
        self,
        means: np.ndarray,
        covars: np.ndarray,
        startprob: np.ndarray,
        transmat: np.ndarray,
    ) -> None:
        n_states = means.shape[0]
        std = self._std if self._std is not None else np.ones(means.shape[1])
        mean_std = self._mean if self._mean is not None else np.zeros(means.shape[1])
        mean_ret_unstd = means[:, 0] * std[0] + mean_std[0]
        vol_component = 1 if covars.shape[1] > 1 else 0
        mean_vol_unstd = np.abs(covars[:, vol_component]) * (std[vol_component] ** 2)

        bear = int(np.argmin(mean_ret_unstd))
        bull = int(np.argmax(mean_ret_unstd))
        if mean_ret_unstd[bull] <= 0.0:
            candidates = [i for i in range(n_states) if i != bear] or [bull]
            bull = int(min(candidates, key=lambda i: mean_vol_unstd[i]))
        if bull == bear:
            bull = int(max(range(n_states), key=lambda i: mean_ret_unstd[i]))
            if bull == bear:
                bull = (bear + 1) % n_states
        remaining = [i for i in range(n_states) if i not in (bull, bear)]
        range_idx = remaining[0] if remaining else (bear if bull != bear else 0)

        perm = np.asarray([bull, range_idx, bear], dtype=np.int64)
        self.means_ = means[perm]
        self.vars_ = np.maximum(covars[perm], 1e-8)
        self.startprob_ = np.maximum(startprob[perm], 1e-12)
        self.transmat_ = np.maximum(transmat[np.ix_(perm, perm)], 1e-12)

    # ------------------------------------------------------------- filtering
    def filter_proba(self, X_seq: np.ndarray) -> np.ndarray:
        """Return causal filtered regime probabilities of shape ``(T, 3)``."""

        if not self.is_fitted_:
            raise RuntimeError("CausalRegimeHMM must be fitted before filtering")
        X = np.asarray(X_seq, dtype=np.float64)
        if X.ndim == 1:
            X = X[None, :]
        Z = np.nan_to_num(
            (X - self._mean) / self._std, nan=0.0, posinf=0.0, neginf=0.0
        )
        n_steps = Z.shape[0]
        if n_steps == 0:
            return np.zeros((0, self.n_components), dtype=np.float64)

        if self._fallback:
            raw = _quantile_bin_probs(Z[:, 0], self._fallback_edges)
            if self._fallback_map is None:
                return raw
            out = np.zeros_like(raw)
            for bin_idx in range(3):
                out[:, int(self._fallback_map[bin_idx])] += raw[:, bin_idx]
            return out

        means = self.means_
        variances = np.maximum(self.vars_, 1e-8)
        log_start = np.log(self.startprob_)
        log_trans = np.log(self.transmat_)

        delta = Z[:, None, :] - means[None, :, :]
        log_emission = -0.5 * np.sum(
            np.log(TWO_PI * variances)[None, :, :]
            + (delta * delta) / variances[None, :, :],
            axis=2,
        )

        proba = np.zeros((n_steps, self.n_components), dtype=np.float64)
        log_alpha = log_start + log_emission[0]
        weights = np.exp(log_alpha - log_alpha.max())
        proba[0] = weights / weights.sum()
        log_alpha = np.log(np.maximum(proba[0], 1e-300))
        for t in range(1, n_steps):
            log_pred = logsumexp(log_alpha[:, None] + log_trans, axis=0)
            log_alpha = log_pred + log_emission[t]
            weights = np.exp(log_alpha - log_alpha.max())
            proba[t] = weights / weights.sum()
            log_alpha = np.log(np.maximum(proba[t], 1e-300))
        return proba

    def regime_names(self) -> tuple[str, ...]:
        return REGIME_NAMES
def causal_ruptures_break_features(
    ret_1_bps: np.ndarray,
    realized_vol_12_bps: np.ndarray,
    *,
    window: int = 96,
    step: int = 4,
    penalty: float = 8.0,
) -> np.ndarray:
    """PELT change-point recency features ``(N, 2)`` using trailing windows only."""

    ret = np.asarray(ret_1_bps, dtype=np.float64)
    vol = np.asarray(realized_vol_12_bps, dtype=np.float64)
    n = min(ret.shape[0], vol.shape[0])
    features = np.zeros((n, 2), dtype=np.float64)
    if n == 0:
        return features
    signal = np.column_stack([ret[:n], vol[:n]])

    import ruptures as rpt

    last_break_idx = -1
    last_eval = -1

    def _fill(upto: int) -> None:
        for b in range(last_eval, upto):
            if last_break_idx >= 0:
                bars_since = b - last_break_idx
                features[b, 0] = float(bars_since)
                features[b, 1] = 1.0 if bars_since <= 6 else 0.0

    for t in range(step, n, step):
        window_start = max(0, t + 1 - window)
        sub = signal[window_start : t + 1]
        if sub.shape[0] >= 24:
            mean = sub.mean(axis=0)
            std = sub.std(axis=0)
            std = np.where(std < 1e-9, 1.0, std)
            standardized = (sub - mean) / std
            try:
                breakpoints = rpt.Pelt(model="l2", min_size=8, jump=2).fit(
                    standardized
                ).predict(pen=penalty)
            except Exception:
                breakpoints = []
            interior = [
                int(b)
                for b in breakpoints
                if int(b) < standardized.shape[0]
            ]
            if interior:
                last_break_idx = window_start + interior[-1]
        last_eval = t
        _fill(min(n, t + step))
    if last_eval >= 0:
        _fill(n)
    return features


_STUMPY_CACHE: list[Any] = []

_NUMPY_ALIASES: dict[str, str] = {
    "trapz": "trapezoid",
    "in1d": "isin",
    "row_stack": "vstack",
    "product": "prod",
    "cumproduct": "cumprod",
    "sometrue": "any",
    "alltrue": "all",
    "round_": "round",
    "float_": "float64",
    "complex_": "complex128",
    "NaN": "nan",
    "Inf": "inf",
    "PINF": "inf",
    "NINF": "inf",
    "bool8": "bool_",
    "int0": "intp",
    "uint0": "uintp",
    "msort": "sort",
}


def _import_stumpy() -> Any | None:
    """Import ``stumpy`` behind the removed-NumPy-alias shim (cached)."""

    if _STUMPY_CACHE:
        return _STUMPY_CACHE[0]
    for alias, target in _NUMPY_ALIASES.items():
        if hasattr(np, alias):
            continue
        try:
            setattr(np, alias, getattr(np, target))
        except AttributeError:  # pragma: no cover - defensive
            continue
    try:
        import stumpy as _stumpy

        _STUMPY_CACHE.append(_stumpy)
        return _stumpy
    except Exception:  # pragma: no cover - optional dependency
        _STUMPY_CACHE.append(None)
        return None


def _zdist_vectorized(query: np.ndarray, series: np.ndarray, m: int) -> np.ndarray:
    windows = np.lib.stride_tricks.sliding_window_view(series, m)
    q_centered = (query - query.mean()) / (query.std() + EPS)
    window_mean = windows.mean(axis=1, keepdims=True)
    window_std = windows.std(axis=1, keepdims=True)
    normalized = (windows - window_mean) / (window_std + EPS)
    return np.sqrt(((normalized - q_centered) ** 2).sum(axis=1))


def _zdist_fft(query: np.ndarray, series: np.ndarray, m: int) -> np.ndarray:
    """FFT/vectorised MASS z-normalised Euclidean distance (O(N log N))."""

    length = series.shape[0]
    n_windows = length - m + 1
    if n_windows <= 0:
        return np.zeros(0, dtype=np.float64)
    query = np.asarray(query, dtype=np.float64)
    query_std = float(query.std())
    if query_std < 1e-12 or length < m + 2:
        return _zdist_vectorized(query, np.asarray(series, dtype=np.float64), m)
    normalized_query = (query - query.mean()) / query_std

    index = np.arange(n_windows)
    ends = index + m - 1
    cumulative = np.cumsum(np.concatenate(([0.0], series)))
    cumulative_sq = np.cumsum(np.concatenate(([0.0], series * series)))
    window_sum = cumulative[ends + 1] - cumulative[index]
    window_sum_sq = cumulative_sq[ends + 1] - cumulative_sq[index]
    window_mean = window_sum / m
    window_var = np.maximum(window_sum_sq / m - window_mean * window_mean, 0.0)
    window_std = np.sqrt(window_var)

    dot = fftconvolve(series, normalized_query[::-1], mode="valid")
    correlation = dot / (m * window_std + EPS)
    distance_sq = np.maximum(2.0 * m * (1.0 - np.clip(correlation, -1.0, 1.0)), 0.0)
    distance = np.sqrt(distance_sq)
    distance = np.where(window_std < 1e-12, 2.0 * m, distance)
    return distance

def causal_stumpy_analog_features(
    close: np.ndarray,
    *,
    m: int = 24,
    horizon_bars: int = 4,
    min_history: int = 96,
    top_k: int = 10,
    max_history: int = 2500,
) -> tuple[list[str], np.ndarray, list[dict[str, Any]]]:
    """Historical chart-analog statistics whose outcomes mature before ``t``."""

    names = list(ANALOG_FEATURE_NAMES)
    series = np.asarray(close, dtype=np.float64)
    n = series.shape[0]
    matrix = np.tile(np.asarray(ANALOG_NEUTRAL, dtype=np.float64), (n, 1)) if n else np.zeros((0, 5))
    latest: list[dict[str, Any]] = []
    if n == 0:
        return names, matrix, latest

    log_close = np.log(np.maximum(series, EPS))
    stumpy = _import_stumpy()
    half_exclusion = max(1, m // 2)

    for t in range(min_history, n):
        hist_start = max(0, t - max_history)
        hist_end = t - m - horizon_bars + 1
        if hist_end - hist_start < m:
            continue
        query = log_close[t - m + 1 : t + 1]
        if query.std() < 1e-8:
            continue
        sub = log_close[hist_start : hist_end + m - 1]
        distances: np.ndarray
        if stumpy is not None and sub.shape[0] <= 256:
            try:
                distances = np.asarray(stumpy.mass(query, sub), dtype=np.float64)
            except Exception:  # pragma: no cover - degenerate window
                distances = _zdist_fft(query, sub, m)
        else:
            # Long histories/degenerate windows: fast FFT (MASS-equivalent)
            # z-normalised distance, far faster than numba ``stumpy.mass``
            # whose ``rolling_isconstant`` pre-processing dominates on CPU.
            distances = _zdist_fft(query, sub, m)
        if distances.size == 0:
            continue

        chosen: list[int] = []
        for candidate in np.argsort(distances, kind="stable"):
            start = int(candidate)
            if all(abs(start - existing) >= half_exclusion for existing in chosen):
                chosen.append(start)
                if len(chosen) >= top_k:
                    break
        valid = [
            s
            for s in chosen
            if hist_start + s + m - 1 + horizon_bars <= t
        ]
        if not valid:
            continue
        distance_values = distances[valid]
        ends = np.asarray([hist_start + s + m - 1 for s in valid], dtype=np.int64)
        realized = 10000.0 * (log_close[ends + horizon_bars] - log_close[ends])
        matrix[t, 0] = float(realized.mean())
        matrix[t, 1] = float(np.mean(realized > 0.0))
        matrix[t, 2] = float(np.percentile(realized, 10))
        matrix[t, 3] = float(np.percentile(realized, 90))
        matrix[t, 4] = float(distance_values.min())
        if t == n - 1:
            for j in np.argsort(distance_values, kind="stable")[:5]:
                distance = float(distance_values[int(j)])
                latest.append(
                    {
                        "match_end_idx": int(ends[int(j)]),
                        "distance": distance,
                        "similarity_pct": float(100.0 / (1.0 + distance)),
                        "realized_ret_bps": float(realized[int(j)]),
                    }
                )
    return names, matrix, latest
def build_tri_asset_features(
    target_asset: str,
    bars: AssetBars,
    bars_by_asset: dict[str, AssetBars],
    *,
    timeframe: str | None = None,
) -> tuple[list[str], np.ndarray, dict[str, Any]]:
    """Cross-market alignment, parity, and bubble context for ``target_asset``."""

    n = bars.n_bars
    names: list[str] = []
    columns: list[np.ndarray] = []
    meta: dict[str, Any] = {"timeframe": timeframe or bars.timeframe}
    if n == 0:
        return names, np.zeros((0, 0), dtype=np.float64), meta

    aligned: dict[str, dict[str, np.ndarray]] = {}

    def _aligned(asset: str) -> dict[str, np.ndarray] | None:
        if asset in aligned:
            return aligned[asset]
        companion = bars_by_asset.get(asset)
        if companion is None or companion.n_bars == 0:
            return None
        result = align_companion_series(
            bars.bar_epoch,
            companion,
            max_staleness_seconds=COMPANION_MAX_STALENESS_SECONDS.get(asset, 18 * 3600),
        )
        aligned[asset] = result
        return result

    for asset in ALL_ASSETS:
        if asset == target_asset:
            continue
        series = _aligned(asset)
        if series is None:
            continue
        names.extend(
            [
                f"{asset}_ret_1_bps",
                f"{asset}_ret_4_bps",
                f"{asset}_ret_12_bps",
                f"{asset}_is_fresh",
                f"{asset}_staleness_hours",
            ]
        )
        columns.extend(
            [
                np.nan_to_num(series["ret_1_bps"], nan=0.0, posinf=0.0, neginf=0.0),
                np.nan_to_num(series["ret_4_bps"], nan=0.0, posinf=0.0, neginf=0.0),
                np.nan_to_num(series["ret_12_bps"], nan=0.0, posinf=0.0, neginf=0.0),
                series["is_fresh"],
                np.nan_to_num(series["staleness_hours"], nan=0.0, posinf=0.0, neginf=0.0),
            ]
        )

    def _close_and_fresh(asset: str) -> tuple[np.ndarray, np.ndarray] | None:
        if asset == target_asset:
            return bars.close.astype(np.float64), np.ones(n, dtype=np.float64)
        series = _aligned(asset)
        if series is None:
            return None
        return (
            np.nan_to_num(series["close"], nan=0.0, posinf=0.0, neginf=0.0),
            series["is_fresh"],
        )

    def _causal_return(asset: str, lag: int) -> np.ndarray | None:
        if asset == target_asset:
            log_close = np.log(np.maximum(bars.close, EPS))
            out = np.zeros(n, dtype=np.float64)
            if n > lag:
                out[lag:] = 10000.0 * (log_close[lag:] - log_close[:-lag])
            return out
        series = _aligned(asset)
        if series is None:
            return None
        key = f"ret_{lag}_bps"
        return np.nan_to_num(series[key], nan=0.0, posinf=0.0, neginf=0.0)

    xau = _close_and_fresh("XAUUSD")
    herat = _close_and_fresh("HERAT_PAPER_TOMORROW")
    abshodeh = _close_and_fresh("ABSHODEH_PAPER_TOMORROW")
    bubble: np.ndarray | None = None
    parity: np.ndarray | None = None
    if xau is not None and herat is not None and abshodeh is not None:
        parity_raw, bubble_raw = compute_parity_and_bubble(
            abshodeh[0], herat[0], xau[0]
        )
        fresh_all = xau[1] * herat[1] * abshodeh[1]
        bubble = np.where(fresh_all > 0.0, bubble_raw, 0.0)
        parity = np.nan_to_num(parity_raw, nan=0.0, posinf=0.0, neginf=0.0)
        bubble_mean = _causal_roll_mean(bubble, 48)
        bubble_std = _causal_roll_std(bubble, 48)
        bubble_z = (bubble - bubble_mean) / (bubble_std + EPS)
        names.extend(["parity_toman", "bubble_bps", "bubble_z_48"])
        columns.extend([parity, bubble, bubble_z])

        usdt = _close_and_fresh("USDT_IRT")
        if usdt is not None:
            spread = 10000.0 * (usdt[0] / np.maximum(herat[0], EPS) - 1.0)
            spread = np.where((usdt[1] * herat[1]) > 0.0, spread, 0.0)
            names.append("usdt_herat_spread_bps")
            columns.append(spread)

    pushes: list[np.ndarray] = []
    for asset in ("XAUUSD", "HERAT_PAPER_TOMORROW", "ABSHODEH_PAPER_TOMORROW"):
        ret_4 = _causal_return(asset, 4)
        ret_1 = _causal_return(asset, 1)
        if ret_4 is None or ret_1 is None:
            continue
        vol = _causal_roll_std(ret_1, 48)
        pushes.append(np.tanh(ret_4 / (vol + EPS)))
    if pushes:
        alignment = 100.0 * np.mean(np.vstack(pushes), axis=0)
        alignment = np.clip(alignment, -100.0, 100.0)
    else:
        alignment = np.zeros(n, dtype=np.float64)
    names.append("tri_asset_alignment_score")
    columns.append(alignment)

    directions: dict[str, Any] = {}
    for asset in ("XAUUSD", "HERAT_PAPER_TOMORROW", "ABSHODEH_PAPER_TOMORROW"):
        ret_4 = _causal_return(asset, 4)
        if ret_4 is None:
            continue
        value = float(ret_4[-1])
        directions[asset] = {
            "ret_4_bps": value,
            "direction": "UP" if value > 1.0 else ("DOWN" if value < -1.0 else "FLAT"),
        }
    meta.update(
        {
            "bar_epoch": int(bars.bar_epoch[-1]),
            "close": float(bars.close[-1]),
            "alignment_score": float(alignment[-1]),
            "directions": directions,
            "bubble_bps": float(bubble[-1]) if bubble is not None else None,
            "parity_toman": float(parity[-1]) if parity is not None else None,
        }
    )
    return names, np.column_stack(columns), meta
def forward_return_bps(close: np.ndarray, horizon_bars: int) -> np.ndarray:
    """Target ``y_bps[t] = 10000 * ln(close[t+H] / close[t])`` (``NaN`` if immature)."""

    series = np.asarray(close, dtype=np.float64)
    n = series.shape[0]
    y = np.full(n, np.nan, dtype=np.float64)
    if horizon_bars <= 0 or n <= horizon_bars:
        return y
    log_close = np.log(np.maximum(series, EPS))
    y[:-horizon_bars] = 10000.0 * (log_close[horizon_bars:] - log_close[:-horizon_bars])
    return y


def build_purged_folds(
    n_bars: int,
    horizon_bars: int,
    *,
    n_folds: int = 3,
    min_train_frac: float = 0.5,
    val_frac_of_train: float = 0.15,
    embargo_bars: int | None = None,
) -> list[dict[str, np.ndarray]]:
    """Expanding walk-forward folds with strict label-maturity purging."""

    n_bars = int(n_bars)
    horizon_bars = int(horizon_bars)
    embargo = max(4, int(embargo_bars) if embargo_bars is not None else horizon_bars + 4)
    if n_bars < 120 or n_folds < 1:
        return []

    train_min = max(60, int(round(min_train_frac * n_bars)))
    train_min = min(train_min, n_bars // 2)
    val_size = max(8, int(round(val_frac_of_train * train_min)))
    last_usable = n_bars - horizon_bars
    eval_space = last_usable - (
        train_min + 2 * (horizon_bars + embargo) + val_size
    )
    if eval_space < 2 * n_folds:
        return []

    block = eval_space // n_folds
    if block < 2:
        return []

    folds: list[dict[str, np.ndarray]] = []
    for k in range(n_folds):
        eval_start = train_min + 2 * (horizon_bars + embargo) + val_size + k * block
        eval_end = (
            eval_start + block if k < n_folds - 1 else last_usable
        )
        val_end = eval_start - horizon_bars - embargo
        val_start = val_end - val_size
        train_end = val_start - horizon_bars - embargo
        if train_end < max(30, embargo + 2) or val_start <= 0:
            continue
        if val_end - val_start < 5 or eval_end - eval_start < 2:
            continue
        train_idx = np.arange(0, train_end, dtype=np.int64)
        val_idx = np.arange(val_start, val_end, dtype=np.int64)
        eval_idx = np.arange(eval_start, eval_end, dtype=np.int64)
        if train_idx[-1] + horizon_bars + embargo > val_idx[0]:
            continue
        if val_idx[-1] + horizon_bars + embargo > eval_idx[0]:
            continue
        folds.append(
            {
                "train_idx": train_idx,
                "val_idx": val_idx,
                "eval_idx": eval_idx,
                "horizon_bars": np.asarray(horizon_bars),
                "embargo_bars": np.asarray(embargo),
            }
        )
    return folds


def _pinball_loss(y: np.ndarray, prediction: np.ndarray, alpha: float) -> float:
    delta = y - prediction
    return float(np.mean(np.maximum(alpha * delta, (alpha - 1.0) * delta)))


def _sorted_quantiles(
    p10: np.ndarray, p50: np.ndarray, p90: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    stacked = np.sort(np.vstack([p10, p50, p90]), axis=0)
    return stacked[0], stacked[1], stacked[2]


def evaluate_predictions(
    actual: np.ndarray,
    p10: np.ndarray,
    p50: np.ndarray,
    p90: np.ndarray,
    *,
    atr_pct_bps: np.ndarray | None = None,
    regimes: np.ndarray | None = None,
) -> dict[str, Any]:
    """Benchmark metrics for one pooled set of quantile predictions."""

    actual = np.asarray(actual, dtype=np.float64)
    p10 = np.asarray(p10, dtype=np.float64)
    p50 = np.asarray(p50, dtype=np.float64)
    p90 = np.asarray(p90, dtype=np.float64)
    mask = (
        np.isfinite(actual)
        & np.isfinite(p10)
        & np.isfinite(p50)
        & np.isfinite(p90)
    )
    count = int(mask.sum())
    if count == 0:
        return {
            "n": 0,
            "mae_bps": 0.0,
            "zero_mae_bps": 0.0,
            "skill_pct": 0.0,
            "dir_acc": 0.0,
            "dir_n": 0,
            "p10_p90_coverage": 0.0,
            "avg_pinball_loss": 0.0,
            "regime_skills": {},
        }

    y = actual[mask]
    q10 = p10[mask]
    q50 = p50[mask]
    q90 = p90[mask]
    mae = float(np.mean(np.abs(y - q50)))
    zero_mae = float(np.mean(np.abs(y)))
    skill = 100.0 * (1.0 - mae / zero_mae) if zero_mae > 1e-12 else 0.0

    if atr_pct_bps is not None:
        atr_values = np.asarray(atr_pct_bps, dtype=np.float64)[mask]
        threshold = max(5.0, 0.5 * float(np.median(atr_values)))
    else:
        threshold = 5.0
    direction_mask = np.abs(y) >= threshold
    dir_n = int(direction_mask.sum())
    if dir_n > 0:
        dir_acc = float(
            np.mean(np.sign(y[direction_mask]) == np.sign(q50[direction_mask]))
        )
    else:
        dir_acc = 0.0

    coverage = float(np.mean((y >= q10) & (y <= q90)))
    pinball = float(
        np.mean(
            [
                _pinball_loss(y, q10, 0.10),
                _pinball_loss(y, q50, 0.50),
                _pinball_loss(y, q90, 0.90),
            ]
        )
    )

    regime_skills: dict[str, Any] = {}
    if regimes is not None:
        labels = np.asarray(regimes)[mask]
        for index, name in enumerate(REGIME_NAMES):
            subset = labels == index
            if subset.sum() < 5:
                continue
            subset_mae = float(np.mean(np.abs(y[subset] - q50[subset])))
            subset_zero = float(np.mean(np.abs(y[subset])))
            regime_skills[name] = (
                100.0 * (1.0 - subset_mae / subset_zero)
                if subset_zero > 1e-12
                else 0.0
            )

    return {
        "n": count,
        "mae_bps": mae,
        "zero_mae_bps": zero_mae,
        "skill_pct": skill,
        "dir_acc": dir_acc,
        "dir_n": dir_n,
        "p10_p90_coverage": coverage,
        "avg_pinball_loss": pinball,
        "regime_skills": regime_skills,
    }
RULE_INPUTS: tuple[str, ...] = (
    "ema_21_dist_bps",
    "macd_hist_atr",
    "supertrend_dir",
    "bos_signal",
    "rsi_bull_div",
    "rsi_bear_div",
    "analog_mean_ret_bps",
    "bubble_z_48",
    "XAUUSD_ret_4_bps",
)


def _rule_matrix(
    feature_matrix: np.ndarray, feature_names: list[str], train_idx: np.ndarray
) -> np.ndarray | None:
    indices = [feature_names.index(name) for name in RULE_INPUTS if name in feature_names]
    if len(indices) < 2:
        return None
    raw = feature_matrix[:, indices]
    mean = raw[train_idx].mean(axis=0)
    std = raw[train_idx].std(axis=0)
    std = np.where(std < 1e-9, 1.0, std)
    return (raw - mean) / std


def _solve_shrunk_mae_weights(
    predictions: Sequence[np.ndarray], target: np.ndarray
) -> np.ndarray:
    """SLSQP weights minimising validation MAE with ``0.0 <= sum(w) <= 1.0``."""

    usable = [np.asarray(p, dtype=np.float64) for p in predictions]
    target = np.asarray(target, dtype=np.float64)
    if not usable:
        return np.zeros(0, dtype=np.float64)
    k = len(usable)
    matrix = np.column_stack(usable)
    zero_mae = float(np.mean(np.abs(target)))

    def mae_for(weights: np.ndarray) -> float:
        return float(np.mean(np.abs(matrix @ weights - target)))

    candidates: list[np.ndarray] = [np.zeros(k, dtype=np.float64)]
    for idx in range(k):
        for scale in (0.25, 0.5, 0.75, 1.0):
            vec = np.zeros(k, dtype=np.float64)
            vec[idx] = scale
            candidates.append(vec)

    if k > 1:
        start = np.full(k, 0.5 / k)

        def objective(weights: np.ndarray) -> float:
            return mae_for(weights) + 1e-4 * float(np.sum(weights * weights))

        constraints = [
            {"type": "ineq", "fun": lambda w: 1.0 - float(np.sum(w))},
        ]
        try:
            result = minimize(
                objective,
                start,
                method="SLSQP",
                bounds=[(0.0, 1.0)] * k,
                constraints=constraints,
                options={"maxiter": 200, "ftol": 1e-9},
            )
            if result.success:
                slsqp_w = np.clip(result.x, 0.0, 1.0)
                total = float(slsqp_w.sum())
                if total > 1.0:
                    slsqp_w = slsqp_w / total
                candidates.append(slsqp_w)
        except Exception:  # pragma: no cover - numerical fallback
            pass

    best_w = np.zeros(k, dtype=np.float64)
    best_mae = zero_mae
    margin = 0.005 * zero_mae
    for cand in candidates[1:]:
        cand_mae = mae_for(cand)
        if cand_mae < best_mae - margin and cand_mae < best_mae:
            best_mae = cand_mae
            best_w = cand
    return best_w


def _conformal_scale(
    center: np.ndarray, half_width: np.ndarray, target: np.ndarray, coverage: float = 0.80
) -> float:
    mask = np.isfinite(target) & np.isfinite(center) & (half_width > 1e-9)
    if mask.sum() < 5:
        return 1.0
    residuals = np.abs(target[mask] - center[mask])
    widths = half_width[mask]
    for scale in np.linspace(0.4, 4.5, 83):
        if float(np.mean(residuals <= widths * scale)) >= coverage:
            return float(scale)
    fallback = float(np.percentile(residuals / widths, coverage * 100.0))
    return float(np.clip(fallback, 0.4, 6.0))


def _granite_ttm_predictions(
    close: np.ndarray,
    train_idx: np.ndarray,
    val_idx: np.ndarray,
    eval_idx: np.ndarray,
    horizon_bars: int,
    *,
    seed: int = 0,
) -> tuple[tuple[np.ndarray, np.ndarray, np.ndarray], tuple[np.ndarray, np.ndarray, np.ndarray]] | None:
    """Optional Granite TTM-r2 helper returning ``((val_p10..90), (eval_p10..90))``."""

    try:  # pragma: no cover - optional heavy CPU path
        from core.market_intelligence.bubble_lab_models import GraniteTTMHarness

        context_length = 512
        prediction_length = 96
        series = np.log(np.maximum(np.asarray(close, dtype=np.float64), EPS))
        train_values = series[train_idx]
        mean = float(train_values.mean())
        std = float(train_values.std())
        std = std if std > 1e-9 else 1.0
        level = (series - mean) / std
        step = min(prediction_length, max(int(horizon_bars), 1)) - 1

        def context_window(origin: int) -> np.ndarray:
            start = origin - context_length + 1
            if start >= 0:
                window = level[start : origin + 1]
            else:
                pad = np.full(-start, level[0], dtype=np.float64)
                window = np.concatenate([pad, level[: origin + 1]])
            return window.astype(np.float32)[:, None]

        def masked_windows(
            indices: np.ndarray, max_allowed_bar: int
        ) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
            context: list[np.ndarray] = []
            targets: list[np.ndarray] = []
            observed: list[np.ndarray] = []
            cutoff = min(int(max_allowed_bar), level.shape[0] - 1)
            for origin in indices:
                origin = int(origin)
                if origin < 16 or origin + 1 > cutoff:
                    continue
                context.append(context_window(origin))
                fut = np.zeros(prediction_length, dtype=np.float32)
                obs = np.zeros(prediction_length, dtype=np.float32)
                avail_end = min(cutoff + 1, origin + 1 + prediction_length)
                k_len = avail_end - (origin + 1)
                if k_len > 0:
                    fut[:k_len] = level[origin + 1 : avail_end].astype(np.float32)
                    obs[:k_len] = 1.0
                if obs[step] > 0.0:
                    targets.append(fut)
                    observed.append(obs)
                else:
                    context.pop()
            if not context:
                return None
            return np.stack(context), np.stack(targets), np.stack(observed)

        def build_contexts(indices: np.ndarray) -> np.ndarray:
            return np.stack([context_window(int(origin)) for origin in indices])

        train_cutoff = int(train_idx[-1]) + int(horizon_bars)
        val_cutoff = int(val_idx[-1]) + int(horizon_bars)
        train_set = masked_windows(train_idx, train_cutoff)
        val_set = masked_windows(val_idx, val_cutoff)
        if train_set is None:
            return None
        harness = GraniteTTMHarness(
            context_length=context_length,
            prediction_length=prediction_length,
            num_channels=1,
            max_epochs=2,
            seed=seed,
        )
        if val_set is None:
            harness.fit(train_set[0], train_set[1], train_set[2])
        else:
            harness.fit(
                train_set[0],
                train_set[1],
                train_set[2],
                val_context=val_set[0],
                val_targets=val_set[1],
                val_observed=val_set[2],
            )

        def to_bps(indices: np.ndarray) -> np.ndarray:
            contexts = build_contexts(indices)
            prediction = harness.predict(contexts)[:, step]
            current = level[np.asarray(indices, dtype=np.int64)]
            return 10000.0 * (prediction.astype(np.float64) - current) * std

        val_pred = to_bps(val_idx)
        eval_pred = to_bps(eval_idx)
        val_actual = forward_return_bps(close, horizon_bars)[val_idx]
        usable = np.isfinite(val_actual) & np.isfinite(val_pred)
        if usable.sum() < 10:
            return None
        residuals = val_actual[usable] - val_pred[usable]
        low, mid, high = np.percentile(residuals, [10, 50, 90])
        val_tuple = (val_pred + float(low), val_pred + float(mid), val_pred + float(high))
        eval_tuple = (eval_pred + float(low), eval_pred + float(mid), eval_pred + float(high))
        return val_tuple, eval_tuple
    except Exception:
        return None








def _fit_predict_fold(
    feature_names: list[str],
    feature_matrix: np.ndarray,
    y: np.ndarray,
    train_idx: np.ndarray,
    val_idx: np.ndarray,
    eval_idx: np.ndarray,
    regime_matrix: np.ndarray,
    *,
    horizon_bars: int,
    close: np.ndarray,
    seed: int = 0,
    n_jobs: int = 8,
    run_ttm: bool = False,
) -> tuple[dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]], np.ndarray]:
    """Fit every model on one fold and predict on its held-out ``eval_idx``."""

    n_eval = int(eval_idx.shape[0])
    try:
        hmm = CausalRegimeHMM(seed=seed).fit(regime_matrix[train_idx])
        hmm_proba = hmm.filter_proba(regime_matrix)
        regimes = np.argmax(hmm_proba[eval_idx], axis=1).astype(np.int64)
    except Exception:  # pragma: no cover - defensive
        hmm_proba = np.full((feature_matrix.shape[0], 3), 1.0 / 3.0, dtype=np.float64)
        regimes = np.zeros(n_eval, dtype=np.int64)

    ml_col_idx = [
        idx for idx, name in enumerate(feature_names) if name not in NON_STATIONARY_ML_EXCLUDE
    ]
    ml_matrix = np.column_stack([feature_matrix[:, ml_col_idx], hmm_proba]).astype(np.float64)

    train_mask = np.isfinite(y[train_idx])
    val_mask = np.isfinite(y[val_idx])
    ytr = y[train_idx][train_mask]
    yval = y[val_idx][val_mask]
    Xtr = ml_matrix[train_idx][train_mask]
    Xval = ml_matrix[val_idx][val_mask]
    Xval_full = ml_matrix[val_idx]
    Xev = ml_matrix[eval_idx]
    yval_full = y[val_idx]

    predictions: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}

    # ---------------------------------------------------------- zero return
    if ytr.size >= 5:
        zero_low, zero_high = np.percentile(ytr, [10.0, 90.0])
    else:
        zero_low = zero_high = 0.0
    predictions[ZERO_RETURN] = (
        np.full(n_eval, float(zero_low)),
        np.zeros(n_eval),
        np.full(n_eval, float(zero_high)),
    )

    # ------------------------------------------------------------ rule ridge
    rule_X = _rule_matrix(feature_matrix, feature_names, train_idx)
    rule_p50_val = np.zeros(val_idx.shape[0], dtype=np.float64)
    rule_p50_eval = np.zeros(n_eval, dtype=np.float64)
    if rule_X is not None and ytr.size >= 10:
        try:
            ridge = RidgeCV(alphas=(0.1, 1.0, 10.0, 100.0))
            ridge.fit(rule_X[train_idx][train_mask], ytr)
            rule_p50_val = np.asarray(ridge.predict(rule_X[val_idx]), dtype=np.float64)
            rule_p50_eval = np.asarray(
                ridge.predict(rule_X[eval_idx]), dtype=np.float64
            )
        except Exception:  # pragma: no cover - degenerate fold
            rule_p50_val = np.zeros(val_idx.shape[0], dtype=np.float64)
            rule_p50_eval = np.zeros(n_eval, dtype=np.float64)
    rule_residual = yval_full - rule_p50_val
    rule_residual = rule_residual[np.isfinite(rule_residual)]
    if rule_residual.size >= 5:
        rule_low, rule_high = np.percentile(rule_residual, [10.0, 90.0])
    else:
        rule_low = rule_high = 0.0
    predictions[TA_RULE] = (
        rule_p50_eval + float(rule_low),
        rule_p50_eval,
        rule_p50_eval + float(rule_high),
    )

    candidate_val = [rule_p50_val]
    candidate_eval = [rule_p50_eval]
    candidate_half_val = [
        np.full(val_idx.shape[0], float(rule_high - rule_low) / 2.0)
    ]
    candidate_half_eval = [np.full(n_eval, float(rule_high - rule_low) / 2.0)]
    # ------------------------------------------------------------ LightGBM
    if ytr.size >= 40 and Xtr.shape[1] >= 4:
        try:
            import lightgbm as lgb

            quantiles: list[tuple[np.ndarray, np.ndarray]] = []
            for alpha in (0.10, 0.50, 0.90):
                model = lgb.LGBMRegressor(
                    objective="quantile",
                    alpha=alpha,
                    n_estimators=300,
                    learning_rate=0.03,
                    num_leaves=7,
                    max_depth=4,
                    min_child_samples=40,
                    subsample=0.8,
                    subsample_freq=1,
                    colsample_bytree=0.7,
                    reg_lambda=10.0,
                    reg_alpha=1.0,
                    random_state=seed,
                    n_jobs=n_jobs,
                    verbosity=-1,
                    deterministic=True,
                    force_col_wise=True,
                )
                if yval.size >= 10:
                    model.fit(
                        Xtr,
                        ytr,
                        eval_set=[(Xval, yval)],
                        callbacks=[lgb.early_stopping(30, verbose=False)],
                    )
                else:
                    model.fit(Xtr, ytr)
                quantiles.append(
                    (
                        np.asarray(model.predict(Xval_full), dtype=np.float64),
                        np.asarray(model.predict(Xev), dtype=np.float64),
                    )
                )
            p10_val, p50_val, p90_val = _sorted_quantiles(
                quantiles[0][0], quantiles[1][0], quantiles[2][0]
            )
            p10_eval, p50_eval, p90_eval = _sorted_quantiles(
                quantiles[0][1], quantiles[1][1], quantiles[2][1]
            )
            predictions[LGBM_QUANTILE] = (p10_eval, p50_eval, p90_eval)
            candidate_val.append(p50_val)
            candidate_eval.append(p50_eval)
            candidate_half_val.append((p90_val - p10_val) / 2.0)
            candidate_half_eval.append((p90_eval - p10_eval) / 2.0)
        except Exception:  # pragma: no cover - LightGBM optional
            pass

    # ------------------------------------------------------- Granite TTM-r2
    if run_ttm:
        ttm = _granite_ttm_predictions(
            close, train_idx, val_idx, eval_idx, horizon_bars, seed=seed
        )
        if ttm is not None:
            (ttm_val_p10, ttm_val_p50, ttm_val_p90), (p10_eval, p50_eval, p90_eval) = ttm
            predictions[GRANITE_TTM] = (p10_eval, p50_eval, p90_eval)
            candidate_val.append(ttm_val_p50)
            candidate_eval.append(p50_eval)
            candidate_half_val.append((ttm_val_p90 - ttm_val_p10) / 2.0)
            candidate_half_eval.append((p90_eval - p10_eval) / 2.0)

    # ------------------------------------------------------ regime ensemble
    valid_val = np.isfinite(yval_full)
    if valid_val.sum() >= 10:
        weights = _solve_shrunk_mae_weights(
            [candidate[valid_val] for candidate in candidate_val],
            yval_full[valid_val],
        )
    else:  # pragma: no cover - tiny fold
        weights = np.full(len(candidate_val), 1.0 / len(candidate_val))
    if weights.size != len(candidate_val):
        weights = np.full(len(candidate_val), 1.0 / len(candidate_val))

    ensemble_center_val = np.zeros(val_idx.shape[0], dtype=np.float64)
    ensemble_half_val = np.zeros(val_idx.shape[0], dtype=np.float64)
    ensemble_center_eval = np.zeros(n_eval, dtype=np.float64)
    ensemble_half_eval = np.zeros(n_eval, dtype=np.float64)
    for weight, center_val, half_val, center_eval, half_eval in zip(
        weights,
        candidate_val,
        candidate_half_val,
        candidate_eval,
        candidate_half_eval,
    ):
        ensemble_center_val += weight * center_val
        ensemble_half_val += weight * half_val
        ensemble_center_eval += weight * center_eval
        ensemble_half_eval += weight * half_eval

    w_sum = float(np.sum(weights))
    y_ref = yval_full[valid_val] if valid_val.sum() >= 10 else ytr
    if y_ref.size >= 5:
        emp_half = float(np.percentile(y_ref, 90.0) - np.percentile(y_ref, 10.0)) / 2.0
    else:
        emp_half = float(zero_high - zero_low) / 2.0
    emp_half = max(emp_half, 1e-6)
    if w_sum > 1e-6:
        ensemble_half_val = np.maximum(ensemble_half_val / w_sum, 1e-6)
        ensemble_half_eval = np.maximum(ensemble_half_eval / w_sum, 1e-6)
    else:
        ensemble_half_val = np.full(val_idx.shape[0], emp_half, dtype=np.float64)
        ensemble_half_eval = np.full(n_eval, emp_half, dtype=np.float64)

    scale = _conformal_scale(ensemble_center_val, ensemble_half_val, yval_full)
    predictions[REGIME_ENSEMBLE] = (
        ensemble_center_eval - ensemble_half_eval * scale,
        ensemble_center_eval,
        ensemble_center_eval + ensemble_half_eval * scale,
    )

    for name, (p10, p50, p90) in list(predictions.items()):
        low, mid, high = _sorted_quantiles(p10, p50, p90)
        predictions[name] = (
            np.nan_to_num(low, nan=0.0),
            np.nan_to_num(mid, nan=0.0),
            np.nan_to_num(high, nan=0.0),
        )
    return predictions, regimes
def _fold_summary(fold: dict[str, np.ndarray]) -> dict[str, Any]:
    train_idx = fold["train_idx"]
    val_idx = fold["val_idx"]
    eval_idx = fold["eval_idx"]
    horizon = int(fold["horizon_bars"])
    embargo = int(fold["embargo_bars"])
    return {
        "train": [int(train_idx[0]), int(train_idx[-1])],
        "val": [int(val_idx[0]), int(val_idx[-1])],
        "eval": [int(eval_idx[0]), int(eval_idx[-1])],
        "horizon_bars": horizon,
        "embargo_bars": embargo,
        "purged_train_val": bool(int(train_idx[-1]) + horizon + embargo <= int(val_idx[0])),
        "purged_val_eval": bool(int(val_idx[-1]) + horizon + embargo <= int(eval_idx[0])),
    }


def run_purged_quantile_benchmark(
    feature_names: list[str],
    feature_matrix: np.ndarray,
    close: np.ndarray,
    regime_matrix: np.ndarray,
    *,
    timeframe: str,
    horizon_bars: int,
    n_folds: int = 3,
    seed: int = 0,
    n_jobs: int = 8,
    run_ttm: bool = False,
    atr_pct_bps: np.ndarray | None = None,
) -> dict[str, Any]:
    """Purged expanding walk-forward benchmark for one ``(asset, timeframe, H)``."""

    close = np.asarray(close, dtype=np.float64)
    n_bars = int(close.shape[0])
    y = forward_return_bps(close, horizon_bars)
    folds = build_purged_folds(n_bars, horizon_bars, n_folds=n_folds)
    pooled: dict[str, dict[str, list[np.ndarray]]] = {}
    fold_summaries: list[dict[str, Any]] = []

    for fold in folds:
        predictions, regimes = _fit_predict_fold(
            feature_names,
            feature_matrix,
            y,
            fold["train_idx"],
            fold["val_idx"],
            fold["eval_idx"],
            regime_matrix,
            horizon_bars=horizon_bars,
            close=close,
            seed=seed,
            n_jobs=n_jobs,
            run_ttm=run_ttm,
        )
        eval_idx = fold["eval_idx"]
        y_eval = y[eval_idx]
        for model, (p10, p50, p90) in predictions.items():
            accumulator = pooled.setdefault(
                model,
                {
                    "y": [],
                    "p10": [],
                    "p50": [],
                    "p90": [],
                    "atr": [],
                    "regime": [],
                },
            )
            accumulator["y"].append(y_eval)
            accumulator["p10"].append(p10)
            accumulator["p50"].append(p50)
            accumulator["p90"].append(p90)
            accumulator["regime"].append(regimes)
            if atr_pct_bps is not None:
                accumulator["atr"].append(np.asarray(atr_pct_bps)[eval_idx])
        fold_summaries.append(_fold_summary(fold))

    models: dict[str, Any] = {}
    for model, accumulator in pooled.items():
        if not accumulator["y"]:
            continue
        atr_cat = (
            np.concatenate(accumulator["atr"]) if accumulator["atr"] else None
        )
        models[model] = evaluate_predictions(
            np.concatenate(accumulator["y"]),
            np.concatenate(accumulator["p10"]),
            np.concatenate(accumulator["p50"]),
            np.concatenate(accumulator["p90"]),
            atr_pct_bps=atr_cat,
            regimes=np.concatenate(accumulator["regime"]),
        )

    return {
        "timeframe": timeframe,
        "n_bars": n_bars,
        "horizon_bars": int(horizon_bars),
        "horizon_hours": float(horizon_bars)
        * float(TIMEFRAME_SECONDS.get(timeframe, 3600))
        / 3600.0,
        "n_folds": len(folds),
        "folds": fold_summaries,
        "models": models,
    }


def forecast_latest(
    feature_names: list[str],
    feature_matrix: np.ndarray,
    close: np.ndarray,
    regime_matrix: np.ndarray,
    *,
    horizon_bars: int,
    seed: int = 0,
    n_jobs: int = 8,
    run_ttm: bool = False,
) -> dict[str, Any] | None:
    """Fit on matured history only and forecast the current (immature) bar."""

    close = np.asarray(close, dtype=np.float64)
    n_bars = int(close.shape[0])
    usable = n_bars - int(horizon_bars)
    if usable < 120:
        return None
    embargo = max(int(horizon_bars), 2)
    val_size = max(int(round(0.20 * usable)), 20)
    val_end = usable
    val_start = val_end - val_size
    train_end = val_start - int(horizon_bars) - embargo
    if train_end < 50 or val_end - val_start < 10:
        return None
    y = forward_return_bps(close, horizon_bars)
    train_idx = np.arange(0, train_end, dtype=np.int64)
    val_idx = np.arange(val_start, val_end, dtype=np.int64)
    eval_idx = np.asarray([n_bars - 1], dtype=np.int64)
    predictions, regimes = _fit_predict_fold(
        feature_names,
        feature_matrix,
        y,
        train_idx,
        val_idx,
        eval_idx,
        regime_matrix,
        horizon_bars=horizon_bars,
        close=close,
        seed=seed,
        n_jobs=n_jobs,
        run_ttm=run_ttm,
    )
    last_close = float(close[-1])
    output: dict[str, Any] = {}
    for model, (p10, p50, p90) in predictions.items():
        output[model] = {
            "ret_bps": {
                "p10": float(p10[0]),
                "p50": float(p50[0]),
                "p90": float(p90[0]),
            },
            "target_price": {
                "p10": float(last_close * math.exp(float(p10[0]) / 10000.0)),
                "p50": float(last_close * math.exp(float(p50[0]) / 10000.0)),
                "p90": float(last_close * math.exp(float(p90[0]) / 10000.0)),
            },
        }
    return {
        "horizon_bars": int(horizon_bars),
        "regime_index": int(regimes[0]),
        "regime": REGIME_NAMES[int(regimes[0])],
        "models": output,
    }



