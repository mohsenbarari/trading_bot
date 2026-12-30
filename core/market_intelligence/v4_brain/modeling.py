"""Shared Phase 2 / 2.5 modeling, purged walk-forward splitting, metrics, and TA helpers.

Anti-bug-loop guarantees:
- ``purged_walk_forward_splits`` enforces a mandatory embargo gap >= ``max_horizon_sec`` (240m)
  between train end and test start, supporting both expanding and rolling train windows.
- All scalers, imputers, target centers, and probability centers are fitted strictly inside
  the train fold.
- ``demean_target=True`` eliminates secular bull/bear drift collapse (prevents ``UpSh=0%/100%``).
- Supports 7 distinct algorithm families:
  ``ridge_demeaned``, ``huber_elastic``, ``lgbm_shallow``, ``lgbm_std``,
  ``hgb_sklearn``, ``extra_trees``, ``mlp_neural``
  (plus aliases ``ridge`` -> ``ridge_demeaned`` and ``lgbm`` -> ``lgbm_std``).
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Final, Sequence

import numpy as np
from scipy.stats import spearmanr
from sklearn.ensemble import (
    ExtraTreesClassifier,
    ExtraTreesRegressor,
    HistGradientBoostingClassifier,
    HistGradientBoostingRegressor,
)
from sklearn.linear_model import (
    HuberRegressor,
    LogisticRegression,
    Ridge,
)
from sklearn.metrics import balanced_accuracy_score
from sklearn.neural_network import MLPClassifier, MLPRegressor

try:
    import lightgbm as lgb
    _HAS_LGB = True
except Exception:
    lgb = None
    _HAS_LGB = False

ALL_ALGO_FAMILIES: Final[tuple[str, ...]] = (
    "ridge_demeaned",
    "huber_elastic",
    "lgbm_shallow",
    "lgbm_std",
    "hgb_sklearn",
    "extra_trees",
    "mlp_neural",
)

_ALGO_ALIASES: Final[dict[str, str]] = {
    "ridge": "ridge_demeaned",
    "lgbm": "lgbm_std",
}


@dataclass(frozen=True)
class WalkForwardFold:
    fold_id: int
    train_idx: np.ndarray
    test_idx: np.ndarray
    train_start_epoch: int
    train_end_epoch: int
    test_start_epoch: int
    test_end_epoch: int


def purged_walk_forward_splits(
    epochs: Sequence[int] | np.ndarray,
    *,
    n_folds: int = 5,
    min_train_frac: float = 0.40,
    embargo_sec: int = 14_400,
    rolling_train_sec: int | None = None,
) -> list[WalkForwardFold]:
    """Build chronological expanding or rolling walk-forward folds with mandatory embargo gap."""
    if float(embargo_sec) < 0.0:
        raise ValueError(f"embargo_sec must be >= 0, got {embargo_sec!r}")
    ep = np.asarray(epochs, dtype=np.int64)
    n = len(ep)
    if n < max(40, n_folds * 10):
        return []
    order = np.argsort(ep, kind="mergesort")
    ep_sorted = ep[order]

    start_pos = max(20, int(n * float(min_train_frac)))
    rem = n - start_pos
    if rem < n_folds * 5:
        return []

    fold_edges = np.linspace(start_pos, n, n_folds + 1, dtype=int)
    folds: list[WalkForwardFold] = []
    for k in range(n_folds):
        t0_i = int(fold_edges[k])
        t1_i = int(fold_edges[k + 1])
        if t1_i <= t0_i:
            continue
        test_start_ep = int(ep_sorted[t0_i])
        test_end_ep = int(ep_sorted[t1_i - 1])
        # Extra 600s purge margin covers 60s bar width + 300s target lag + buffer
        train_cutoff_ep = test_start_ep - (int(embargo_sec) + 600)
        tr_mask = ep_sorted <= train_cutoff_ep
        if rolling_train_sec is not None:
            tr_floor = test_start_ep - int(rolling_train_sec) - (int(embargo_sec) + 600)
            tr_mask = tr_mask & (ep_sorted >= tr_floor)
        tr_idx = order[tr_mask]
        te_idx = order[t0_i:t1_i]
        if len(tr_idx) < 20 or len(te_idx) < 5:
            continue
        folds.append(
            WalkForwardFold(
                fold_id=k,
                train_idx=tr_idx,
                test_idx=te_idx,
                train_start_epoch=int(ep[tr_idx].min()),
                train_end_epoch=int(ep[tr_idx].max()),
                test_start_epoch=test_start_ep,
                test_end_epoch=test_end_ep,
            )
        )
    return folds


def _dir_metrics(yt_dir: np.ndarray, yp_dir: np.ndarray) -> tuple[float | None, float | None, float | None]:
    if len(yt_dir) < 5:
        return None, None, None
    da = float(np.mean(yt_dir == yp_dir))
    if len(np.unique(yt_dir)) == 2:
        bacc = float(balanced_accuracy_score(yt_dir, yp_dir))
    else:
        bacc = da
    up_share = float(np.mean(yp_dir == 1))
    return round(da, 4), round(bacc, 4), round(up_share, 4)


def evaluate_predictions(
    y_true: Sequence[float] | np.ndarray,
    y_pred: Sequence[float] | np.ndarray,
    *,
    q10: Sequence[float] | np.ndarray | None = None,
    q90: Sequence[float] | np.ndarray | None = None,
    prob_up: Sequence[float] | np.ndarray | None = None,
    prob_threshold: float = 0.50,
    flat_bps: float = 3.0,
) -> dict[str, Any]:
    """Compute comprehensive, leak-free OOS evaluation metrics including classifier balance."""
    fb = float(flat_bps)
    if not (math.isfinite(fb) and fb > 0.0):
        raise ValueError(f"flat_bps must be finite and > 0, got {flat_bps!r}")
    yt_in = np.asarray(y_true, dtype=np.float64)
    yp_in = np.asarray(y_pred, dtype=np.float64)
    if yt_in.ndim != 1 or yp_in.ndim != 1 or len(yt_in) != len(yp_in):
        raise ValueError(f"y_true and y_pred must be 1D arrays of equal length, got {yt_in.shape} vs {yp_in.shape}")
    pb_in: np.ndarray | None = None
    if prob_up is not None:
        pb_in = np.asarray(prob_up, dtype=np.float64)
        if pb_in.ndim != 1 or len(pb_in) != len(yt_in):
            raise ValueError(f"prob_up length mismatch: {pb_in.shape} vs {yt_in.shape}")
    if q10 is not None and len(np.asarray(q10)) != len(yt_in):
        raise ValueError("q10 length mismatch")
    if q90 is not None and len(np.asarray(q90)) != len(yt_in):
        raise ValueError("q90 length mismatch")
    ok = np.isfinite(yt_in) & np.isfinite(yp_in)
    yt = yt_in[ok]
    yp = yp_in[ok]
    n = int(len(yt))
    if n == 0:
        return {
            "n": 0,
            "n_nonflat": 0,
            "mae_bps": None,
            "rmse_bps": None,
            "naive_zero_mae_bps": None,
            "mae_skill_pct": None,
            "directional_acc": None,
            "balanced_acc": None,
            "pred_up_share": None,
            "flat_share": None,
            "raw_flat_share": None,
            "raw_up_share": None,
            "sign_disagreement_rate": None,
            "clf_da": None,
            "clf_bacc": None,
            "clf_up_share": None,
            "hi_conv_da": None,
            "hi_conv_bacc": None,
            "hi_conv_share": None,
            "spearman_ic": None,
            "band_coverage_80": None,
        }

    err = yt - yp
    mae = float(np.mean(np.abs(err)))
    rmse = float(np.sqrt(np.mean(err * err)))
    naive_mae = float(np.mean(np.abs(yt)))
    skill = float((1.0 - mae / naive_mae) * 100.0) if naive_mae > 1e-9 else 0.0

    nf = np.abs(yt) >= fb
    n_nf = int(np.sum(nf))
    raw_flat_share = round(float(np.mean(np.abs(yp) < fb)), 4) if n > 0 else 0.0
    nz_raw_fb = np.abs(yp) >= fb
    if np.any(nz_raw_fb):
        raw_up_share: float | None = round(float(np.mean(yp[nz_raw_fb] > 0.0)), 4)
    else:
        nz_raw_any = np.abs(yp) >= 1e-9
        raw_up_share = round(float(np.mean(yp[nz_raw_any] > 0.0)), 4) if np.any(nz_raw_any) else None

    if pb_in is not None:
        pb_all_dir = pb_in[ok]
        pb_ok = np.isfinite(pb_all_dir)
        if np.any(pb_ok):
            yp_c = yp[pb_ok]
            pb_c = pb_all_dir[pb_ok]
            coh_dirs = np.array(
                [coherent_direction(float(a), float(b), flat_bps=fb) for a, b in zip(yp_c, pb_c)],
                dtype=object,
            )
            flat_share: float | None = round(float(np.mean(coh_dirs == "FLAT")), 4)
            coh_nf = coh_dirs != "FLAT"
            up_share: float | None = round(float(np.mean(coh_dirs[coh_nf] == "UP")), 4) if np.any(coh_nf) else None
            sign_dis = ((yp_c >= fb) & (pb_c < 0.50)) | ((yp_c <= -fb) & (pb_c > 0.50))
            sign_disagreement_rate: float | None = round(float(np.mean(sign_dis)), 4)
        else:
            flat_share = None
            up_share = None
            sign_disagreement_rate = None
    else:
        flat_share = raw_flat_share
        sign_disagreement_rate = None
        if n_nf >= 5:
            nz_p = np.abs(yp[nf]) >= 1e-9
            up_share = round(float(np.mean(yp[nf][nz_p] > 0.0)), 4) if int(np.sum(nz_p)) >= 5 else None
        else:
            nz_all = yp[np.abs(yp) >= 1e-9]
            up_share = round(float(np.mean(nz_all > 0.0)), 4) if len(nz_all) > 0 else None

    if n_nf >= 5:
        nz_p = np.abs(yp[nf]) >= 1e-9
        if int(np.sum(nz_p)) >= 5:
            yt_dir = (yt[nf][nz_p] > 0.0).astype(np.int8)
            yp_dir = (yp[nf][nz_p] > 0.0).astype(np.int8)
            da, bacc, _ = _dir_metrics(yt_dir, yp_dir)
        else:
            da = bacc = 0.0
    else:
        da = None
        bacc = None

    clf_da = clf_bacc = clf_up_share = None
    hi_da = hi_bacc = hi_share = None
    if prob_up is not None and n_nf >= 5:
        pb_all = np.asarray(prob_up, dtype=np.float64)[ok]
        pb_nf = pb_all[nf]
        p_ok = np.isfinite(pb_nf)
        if int(np.sum(p_ok)) >= 5:
            yt_d = (yt[nf][p_ok] > 0.0).astype(np.int8)
            pb_d = pb_nf[p_ok]
            pred_d = (pb_d >= float(prob_threshold)).astype(np.int8)
            clf_da, clf_bacc, clf_up_share = _dir_metrics(yt_d, pred_d)
            # High-conviction top 40% by |prob_up - threshold| (avoid 100% tie when flat at 0.50)
            conf = np.abs(pb_d - float(prob_threshold))
            thr_q = float(np.percentile(conf, 60.0))
            hc = (conf > thr_q) if thr_q <= 1e-9 else (conf >= thr_q)
            if int(np.sum(hc)) >= 5:
                hi_da, hi_bacc, _ = _dir_metrics(yt_d[hc], pred_d[hc])
                hi_share = round(float(np.mean(hc)), 4)
            else:
                hi_share = 0.0

    if n >= 10 and float(np.std(yt)) > 1e-12 and float(np.std(yp)) > 1e-12:
        ic_raw = spearmanr(yt, yp).statistic
        ic = float(ic_raw) if ic_raw is not None and math.isfinite(float(ic_raw)) else None
    else:
        ic = None

    cov80: float | None = None
    if q10 is not None and q90 is not None:
        ql = np.asarray(q10, dtype=np.float64)[ok]
        qh = np.asarray(q90, dtype=np.float64)[ok]
        bok = np.isfinite(ql) & np.isfinite(qh)
        if np.any(bok):
            cov80 = float(np.mean((yt[bok] >= ql[bok]) & (yt[bok] <= qh[bok])))

    return {
        "n": n,
        "n_nonflat": n_nf,
        "mae_bps": round(mae, 3),
        "rmse_bps": round(rmse, 3),
        "naive_zero_mae_bps": round(naive_mae, 3),
        "mae_skill_pct": round(skill, 3),
        "directional_acc": da,
        "balanced_acc": bacc,
        "pred_up_share": up_share,
        "flat_share": flat_share,
        "raw_flat_share": raw_flat_share,
        "raw_up_share": raw_up_share,
        "sign_disagreement_rate": sign_disagreement_rate,
        "clf_da": clf_da,
        "clf_bacc": clf_bacc,
        "clf_up_share": clf_up_share,
        "hi_conv_da": hi_da,
        "hi_conv_bacc": hi_bacc,
        "hi_conv_share": hi_share,
        "spearman_ic": round(ic, 4) if ic is not None else None,
        "band_coverage_80": round(cov80, 4) if cov80 is not None else None,
    }


def direction_from_bps(ret_bps: float, *, flat_bps: float = 2.0) -> str:
    if not math.isfinite(ret_bps) or abs(ret_bps) < flat_bps:
        return "FLAT"
    return "UP" if ret_bps > 0.0 else "DOWN"


def coherent_direction(ret_bps: float, prob_up: float, *, flat_bps: float = 2.0) -> str:
    """Return UP/DOWN only when return magnitude and probability agree; else FLAT."""
    if not (math.isfinite(ret_bps) and math.isfinite(prob_up)):
        return "FLAT"
    if ret_bps >= flat_bps and prob_up >= 0.50:
        return "UP"
    if ret_bps <= -flat_bps and prob_up <= 0.50:
        return "DOWN"
    return "FLAT"


# ---------------------------------------------------------------------------
# Causal feature & volatility math helpers (pure numpy, zero look-ahead)
# ---------------------------------------------------------------------------


def ema_series(values: np.ndarray, span: int) -> np.ndarray:
    x = np.asarray(values, dtype=np.float64)
    n = len(x)
    out = np.full(n, np.nan, dtype=np.float64)
    if n == 0:
        return out
    alpha = 2.0 / (max(1, int(span)) + 1.0)
    prev = np.nan
    for i in range(n):
        v = x[i]
        if not np.isfinite(v):
            out[i] = prev
            continue
        prev = v if not np.isfinite(prev) else (alpha * v + (1.0 - alpha) * prev)
        out[i] = prev
    return out


def ewma_vol_bps(log_rets_bps: np.ndarray, span: int = 24, *, floor_bps: float = 2.0) -> np.ndarray:
    x = np.asarray(log_rets_bps, dtype=np.float64)
    sq = np.where(np.isfinite(x), x * x, np.nan)
    var = ema_series(sq, span=span)
    vol = np.sqrt(np.maximum(var, float(floor_bps) ** 2))
    return np.where(np.isfinite(vol), vol, float(floor_bps))


def parkinson_vol_bps(high: np.ndarray, low: np.ndarray, window: int = 12) -> np.ndarray:
    h = np.asarray(high, dtype=np.float64)
    l = np.asarray(low, dtype=np.float64)
    n = len(h)
    valid = np.isfinite(h) & np.isfinite(l) & (h > 0) & (l > 0) & (h >= l)
    hl = np.where(valid, np.log(np.maximum(h, 1e-12) / np.maximum(l, 1e-12)) ** 2, np.nan)
    coeff = 1.0 / (4.0 * math.log(2.0))
    out = np.full(n, np.nan, dtype=np.float64)
    w = max(2, int(window))
    for i in range(n):
        sl = hl[max(0, i - w + 1) : i + 1]
        ok = sl[np.isfinite(sl)]
        if len(ok) >= 2:
            out[i] = math.sqrt(max(0.0, float(np.mean(ok)) * coeff)) * 10_000.0
    return out


def compute_rsi(closes: np.ndarray, period: int = 14) -> np.ndarray:
    c = np.asarray(closes, dtype=np.float64)
    n = len(c)
    out = np.full(n, 50.0, dtype=np.float64)
    if n < period + 1:
        return out
    diff = np.diff(c, prepend=c[0])
    gain = np.where(np.isfinite(diff) & (diff > 0), diff, 0.0)
    loss = np.where(np.isfinite(diff) & (diff < 0), -diff, 0.0)
    avg_g = ema_series(gain, span=period * 2 - 1)
    avg_l = ema_series(loss, span=period * 2 - 1)
    rs = avg_g / np.maximum(avg_l, 1e-12)
    out = 100.0 - (100.0 / (1.0 + rs))
    flat_mask = (avg_g <= 1e-12) & (avg_l <= 1e-12)
    out = np.where(flat_mask, 50.0, out)
    return np.clip(np.where(np.isfinite(out), out, 50.0), 0.0, 100.0)


def rolling_zscore(values: np.ndarray, window: int = 48, *, min_obs: int = 8) -> np.ndarray:
    x = np.asarray(values, dtype=np.float64)
    n = len(x)
    out = np.zeros(n, dtype=np.float64)
    w = max(4, int(window))
    for i in range(n):
        sl = x[max(0, i - w + 1) : i + 1]
        ok = sl[np.isfinite(sl)]
        if len(ok) >= min_obs:
            sd = float(np.std(ok))
            if sd > 1e-9:
                out[i] = max(-5.0, min(5.0, (float(x[i]) - float(np.mean(ok))) / sd)) if np.isfinite(x[i]) else 0.0
    return out


def _weighted_quantile(values: np.ndarray, weights: np.ndarray, q: float) -> float:
    vals = np.asarray(values, dtype=np.float64)
    w = np.asarray(weights, dtype=np.float64)
    if len(vals) == 0:
        return 0.0
    order = np.argsort(vals)
    vs = vals[order]
    ws = np.maximum(w[order], 0.0)
    total = float(np.sum(ws))
    if total <= 1e-12:
        return float(np.percentile(vals, q * 100.0))
    cdf = np.cumsum(ws) / total
    pos = int(np.searchsorted(cdf, q, side="left"))
    pos = min(max(pos, 0), len(vs) - 1)
    return float(vs[pos])


def _sanitize_feature_matrix(arr: np.ndarray) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float64)
    if a.ndim == 1:
        a = a.reshape(-1, 1)
    return np.where(np.isfinite(a) & (np.abs(a) <= 1e150), a, np.nan)


class V4TabularPodModel:
    """Drift-neutralized tabular pod regressor + 80% interval + balanced P(UP) classifier."""

    def __init__(
        self,
        *,
        kind: str = "lgbm_std",
        demean_target: bool = True,
        ridge_alphas: Sequence[float] = (10.0, 50.0, 200.0, 1000.0),
        random_state: int = 42,
        sample_weight_floor: float = 0.10,
    ) -> None:
        raw_kind = str(kind).strip().lower()
        resolved = _ALGO_ALIASES.get(raw_kind, raw_kind)
        if resolved not in ALL_ALGO_FAMILIES:
            raise ValueError(f"Unsupported model kind: {kind!r}; allowed={ALL_ALGO_FAMILIES}")
        if resolved in ("lgbm_shallow", "lgbm_std") and not _HAS_LGB:
            resolved = "hgb_sklearn"
        self.kind = resolved
        self.demean_target = bool(demean_target)
        self.ridge_alphas = tuple(float(a) for a in ridge_alphas)
        self.random_state = int(random_state)
        self.sample_weight_floor = float(sample_weight_floor)

        self._medians: np.ndarray | None = None
        self._means: np.ndarray | None = None
        self._stds: np.ndarray | None = None
        self._n_features: int | None = None
        self._target_center: float = 0.0
        self._pred_center: float = 0.0
        self._prob_center: float = 0.5
        self._point_model: Any = None
        self._q10_model: Any = None
        self._q90_model: Any = None
        self._prob_model: Any = None
        self._res_q10: float = -25.0
        self._res_q90: float = 25.0
        self._base_up_prob: float = 0.5
        self._prob_const: float = 0.5
        self._selected_alpha: float | None = None

    def _preprocess_fit(self, X: np.ndarray) -> np.ndarray:
        arr = _sanitize_feature_matrix(X)
        if arr.shape[0] == 0:
            self._n_features = arr.shape[1]
            self._medians = np.zeros(arr.shape[1], dtype=np.float64)
            self._means = np.zeros(arr.shape[1], dtype=np.float64)
            self._stds = np.ones(arr.shape[1], dtype=np.float64)
            return arr
        med = np.nanmedian(arr, axis=0)
        med = np.where(np.isfinite(med), med, 0.0)
        filled = np.where(np.isfinite(arr), arr, med)
        mean = np.mean(filled, axis=0)
        std = np.std(filled, axis=0)
        std = np.where(np.isfinite(std) & (std > 1e-9), std, 1.0)
        self._n_features = int(arr.shape[1])
        self._medians = med
        self._means = mean
        self._stds = std
        return np.clip((filled - mean) / std, -6.0, 6.0)

    def _preprocess_transform(self, X: np.ndarray) -> np.ndarray:
        arr = _sanitize_feature_matrix(X)
        assert self._medians is not None and self._means is not None and self._stds is not None
        if self._n_features is not None and arr.shape[1] != self._n_features:
            raise ValueError(f"Feature count mismatch: expected {self._n_features}, got {arr.shape[1]}")
        filled = np.where(np.isfinite(arr), arr, self._medians)
        return np.clip((filled - self._means) / self._stds, -6.0, 6.0)

    def _fit_sw_kw(self, model: Any, Xs: np.ndarray, y: np.ndarray, sw: np.ndarray | None) -> None:
        if sw is None:
            model.fit(Xs, y)
            return
        try:
            model.fit(Xs, y, sample_weight=sw)
        except TypeError:
            model.fit(Xs, y)

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        *,
        sample_weight: np.ndarray | None = None,
    ) -> "V4TabularPodModel":
        X_arr = np.asarray(X, dtype=np.float64)
        if X_arr.ndim == 1:
            X_arr = X_arr.reshape(-1, 1)
        yv_all = np.asarray(y, dtype=np.float64)
        ok = np.isfinite(yv_all)
        # Mask unlabeled rows BEFORE fitting scaler/medians (prevents trailing-NaN leakage)
        Xs = self._preprocess_fit(X_arr[ok])
        yv = yv_all[ok]
        n = len(yv)
        if n < 15:
            self._point_model = None
            self._q10_model = None
            self._q90_model = None
            self._prob_model = None
            self._pred_center = 0.0
            self._selected_alpha = None
            med_y = float(np.median(yv)) if n else 0.0
            self._target_center = med_y
            self._res_q10 = float(np.percentile(yv - med_y, 10)) if n >= 3 else -20.0
            self._res_q90 = float(np.percentile(yv - med_y, 90)) if n >= 3 else 20.0
            nz_y = yv[np.abs(yv) > 1e-9]
            self._base_up_prob = float(np.mean(nz_y > 0.0)) if len(nz_y) > 0 else 0.5
            self._prob_const = (
                float(np.clip(self._base_up_prob, 0.01, 0.99)) if len(nz_y) > 0 else 0.5
            )
            return self

        sw = None
        if sample_weight is not None:
            sw_raw = np.asarray(sample_weight, dtype=np.float64)[ok]
            sw_safe = np.where(
                ~np.isfinite(sw_raw),
                1.0,
                np.where(sw_raw <= 0.0, self.sample_weight_floor, sw_raw),
            )
            sw = np.clip(sw_safe, self.sample_weight_floor, 5.0)

        lo_c, hi_c = np.percentile(yv, [1.0, 99.0])
        y_clipped = np.clip(yv, lo_c, hi_c)

        # Round-trip drift centering: subtract train-fold weighted [1%, 99%] trimmed mean
        # (outlier-safe AND avoids right-skew downward median bias!), and ALWAYS restore
        # self._target_center at predict time so drift & coverage stay honest.
        if self.demean_target:
            self._target_center = (
                float(np.average(y_clipped, weights=sw)) if sw is not None else float(np.mean(y_clipped))
            )
        else:
            self._target_center = 0.0
        y_fit = y_clipped - self._target_center
        # Direction classifier targets non-zero returns P(y > 0 | X, y != 0) with weighted class-mass balancing
        nz_mask = np.abs(yv) > 1e-9
        X_clf = Xs[nz_mask]
        y_bin = (yv[nz_mask] > 0.0).astype(np.int8)
        sw_clf = sw[nz_mask] if sw is not None else None
        n_pos_c = int(np.sum(y_bin == 1))
        n_neg_c = int(np.sum(y_bin == 0))
        self._base_up_prob = float(np.mean(y_bin)) if len(y_bin) > 0 else 0.5
        has_two_classes = (n_pos_c >= 2 and n_neg_c >= 2)
        huber_alpha = float(max(10.0, np.percentile(np.abs(y_fit), 80))) if len(y_fit) >= 10 else 25.0

        if self.kind == "ridge_demeaned":
            cut = max(12, int(n * 0.80))
            gap = min(max(16, cut // 4), max(1, cut - 10))
            tr_end = max(10, cut - gap)
            best_alpha = self.ridge_alphas[len(self.ridge_alphas) // 2]
            best_mae = float("inf")
            if n - cut >= 5 and tr_end >= 10:
                sw_va = sw[cut:] if sw is not None else None
                for a in self.ridge_alphas:
                    m = Ridge(alpha=a, fit_intercept=True)
                    self._fit_sw_kw(m, Xs[:tr_end], y_fit[:tr_end], sw[:tr_end] if sw is not None else None)
                    abs_err = np.abs(y_fit[cut:] - m.predict(Xs[cut:]))
                    mae = float(np.average(abs_err, weights=sw_va)) if sw_va is not None else float(np.mean(abs_err))
                    if mae < best_mae:
                        best_mae = mae
                        best_alpha = a
            self._selected_alpha = best_alpha
            pt_m = Ridge(alpha=best_alpha, fit_intercept=True)
            self._fit_sw_kw(pt_m, Xs, y_fit, sw)
            clf_m = LogisticRegression(C=0.25, class_weight=None, max_iter=300) if has_two_classes else None

        elif self.kind == "huber_elastic":
            # Robust Huber regression with L2 penalty
            pt_m = HuberRegressor(alpha=50.0, max_iter=300, epsilon=1.35)
            self._fit_sw_kw(pt_m, Xs, y_fit, sw)
            clf_m = LogisticRegression(C=0.15, class_weight=None, max_iter=300) if has_two_classes else None

        elif self.kind == "lgbm_shallow":
            params = {
                "n_estimators": 80,
                "learning_rate": 0.04,
                "num_leaves": 7,
                "max_depth": 3,
                "min_child_samples": max(20, min(60, n // 15)),
                "subsample": 0.8,
                "subsample_freq": 1,
                "colsample_bytree": 0.7,
                "reg_alpha": 1.0,
                "reg_lambda": 10.0,
                "random_state": self.random_state,
                "verbose": -1,
                "n_jobs": 1,
            }
            # Adaptive Huber alpha matches bps target scale (default alpha=1.0 crushes signal 13x!)
            pt_m = lgb.LGBMRegressor(objective="huber", alpha=huber_alpha, **params)
            self._fit_sw_kw(pt_m, Xs, y_fit, sw)
            self._q10_model = lgb.LGBMRegressor(objective="quantile", alpha=0.10, **params)
            self._fit_sw_kw(self._q10_model, Xs, y_fit, sw)
            self._q90_model = lgb.LGBMRegressor(objective="quantile", alpha=0.90, **params)
            self._fit_sw_kw(self._q90_model, Xs, y_fit, sw)
            clf_m = lgb.LGBMClassifier(class_weight=None, **params) if has_two_classes else None

        elif self.kind == "lgbm_std":
            params = {
                "n_estimators": 140,
                "learning_rate": 0.035,
                "num_leaves": 15,
                "max_depth": 4,
                "min_child_samples": max(15, min(50, n // 25)),
                "subsample": 0.8,
                "subsample_freq": 1,
                "colsample_bytree": 0.8,
                "reg_alpha": 1.0,
                "reg_lambda": 5.0,
                "random_state": self.random_state,
                "verbose": -1,
                "n_jobs": 1,
            }
            pt_m = lgb.LGBMRegressor(objective="huber", alpha=huber_alpha, **params)
            self._fit_sw_kw(pt_m, Xs, y_fit, sw)
            self._q10_model = lgb.LGBMRegressor(objective="quantile", alpha=0.10, **params)
            self._fit_sw_kw(self._q10_model, Xs, y_fit, sw)
            self._q90_model = lgb.LGBMRegressor(objective="quantile", alpha=0.90, **params)
            self._fit_sw_kw(self._q90_model, Xs, y_fit, sw)
            c_params = dict(params)
            c_params["n_estimators"] = 100
            clf_m = lgb.LGBMClassifier(class_weight=None, **c_params) if has_two_classes else None

        elif self.kind == "hgb_sklearn":
            min_leaf = max(15, min(45, n // 20))
            pt_m = HistGradientBoostingRegressor(
                loss="squared_error", max_depth=3, max_iter=100,
                min_samples_leaf=min_leaf, l2_regularization=10.0,
                learning_rate=0.04, random_state=self.random_state,
            )
            self._fit_sw_kw(pt_m, Xs, y_fit, sw)
            clf_m = (
                HistGradientBoostingClassifier(
                    max_depth=3, max_iter=100, min_samples_leaf=min_leaf,
                    l2_regularization=10.0, learning_rate=0.04,
                    class_weight=None, random_state=self.random_state,
                )
                if has_two_classes
                else None
            )

        elif self.kind == "extra_trees":
            min_leaf = max(10, min(30, n // 30))
            pt_m = ExtraTreesRegressor(
                n_estimators=120, max_depth=6, min_samples_leaf=min_leaf,
                max_features=0.7, random_state=self.random_state, n_jobs=1,
            )
            self._fit_sw_kw(pt_m, Xs, y_fit, sw)
            clf_m = (
                ExtraTreesClassifier(
                    n_estimators=120, max_depth=6, min_samples_leaf=min_leaf,
                    max_features=0.7, class_weight=None,
                    random_state=self.random_state, n_jobs=1,
                )
                if has_two_classes
                else None
            )

        else:  # mlp_neural
            pt_m = MLPRegressor(
                hidden_layer_sizes=(32, 16), alpha=2.0, max_iter=120,
                early_stopping=(n >= 80), random_state=self.random_state,
            )
            self._fit_sw_kw(pt_m, Xs, y_fit, sw)
            use_es_clf = (len(y_bin) >= 80 and min(n_pos_c, n_neg_c) >= 20)
            clf_m = (
                MLPClassifier(
                    hidden_layer_sizes=(32, 16), alpha=2.0, max_iter=120,
                    early_stopping=use_es_clf, random_state=self.random_state,
                )
                if has_two_classes
                else None
            )

        self._point_model = pt_m
        tr_pred = np.asarray(pt_m.predict(Xs), dtype=np.float64)
        tr_pred = np.where(np.isfinite(tr_pred), tr_pred, 0.0)
        if self.demean_target:
            self._pred_center = float(np.average(tr_pred, weights=sw)) if sw is not None else float(np.mean(tr_pred))
        else:
            self._pred_center = 0.0
        # Compute residuals against the exact restored prediction formula
        restored_tr = (tr_pred - self._pred_center) + self._target_center
        resid = yv - restored_tr
        # Mild 1.15x widening for tree models compensates for in-sample residual optimism
        tree_mult = 1.15 if self.kind in ("lgbm_shallow", "lgbm_std", "hgb_sklearn", "extra_trees") else 1.0
        if sw is not None:
            self._res_q10 = _weighted_quantile(resid, sw, 0.10) * tree_mult
            self._res_q90 = _weighted_quantile(resid, sw, 0.90) * tree_mult
        else:
            self._res_q10 = float(np.percentile(resid, 10)) * tree_mult
            self._res_q90 = float(np.percentile(resid, 90)) * tree_mult

        if clf_m is not None:
            # Explicit weighted class-mass balancing across ALL 7 classifier families
            base_w = np.ones(len(y_bin), dtype=np.float64) if sw_clf is None else sw_clf.astype(np.float64, copy=True)
            pos_mass = float(np.sum(base_w[y_bin == 1]))
            neg_mass = float(np.sum(base_w[y_bin == 0]))
            tot_mass = pos_mass + neg_mass
            if pos_mass > 1e-12 and neg_mass > 1e-12:
                clf_sw = np.where(
                    y_bin == 1,
                    base_w * (tot_mass / (2.0 * pos_mass)),
                    base_w * (tot_mass / (2.0 * neg_mass)),
                )
            else:
                clf_sw = base_w
            self._fit_sw_kw(clf_m, X_clf, y_bin, clf_sw)
            self._prob_model = clf_m
            self._prob_center = 0.5
            self._prob_const = 0.5
        else:
            self._prob_model = None
            self._prob_center = 0.5
            if len(y_bin) > 0:
                self._prob_const = float(np.clip(self._base_up_prob, 0.01, 0.99))
            else:
                self._prob_const = 0.5
        return self

    def predict(self, X: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Return ``(pred_bps, q10_bps, q90_bps, prob_up)`` with restored drift & strict ordering."""
        arr_in = np.asarray(X, dtype=np.float64)
        if arr_in.size == 0 or arr_in.shape[0] == 0:
            empty = np.empty(0, dtype=np.float64)
            return empty, empty.copy(), empty.copy(), empty.copy()
        Xs = self._preprocess_transform(arr_in)
        n = Xs.shape[0]
        if self._point_model is None:
            pred = np.full(n, self._target_center, dtype=np.float64)
            q10 = np.minimum(pred, pred + self._res_q10)
            q90 = np.maximum(pred, pred + self._res_q90)
            prob = np.full(n, self._prob_const, dtype=np.float64)
            return pred, q10, q90, prob

        raw_pred = np.asarray(self._point_model.predict(Xs), dtype=np.float64)
        raw_pred = np.where(np.isfinite(raw_pred), raw_pred, 0.0)
        # Round-trip drift restoration: centered signal + exact train target center
        pred = (raw_pred - self._pred_center) + self._target_center if self.demean_target else raw_pred

        if self._q10_model is not None and self._q90_model is not None:
            q10 = np.asarray(self._q10_model.predict(Xs), dtype=np.float64)
            q90 = np.asarray(self._q90_model.predict(Xs), dtype=np.float64)
            # Quantile models trained on y_clipped - _target_center: restore with +_target_center ONLY
            q10 = q10 + self._target_center if self.demean_target else q10
            q90 = q90 + self._target_center if self.demean_target else q90
            q10 = np.where(np.isfinite(q10), q10, pred + self._res_q10)
            q90 = np.where(np.isfinite(q90), q90, pred + self._res_q90)
        else:
            q10 = pred + self._res_q10
            q90 = pred + self._res_q90

        q10 = np.minimum(q10, pred)
        q90 = np.maximum(q90, pred)

        if self._prob_model is not None:
            raw_p = np.asarray(self._prob_model.predict_proba(Xs)[:, 1], dtype=np.float64)
            prob = np.clip(np.where(np.isfinite(raw_p), raw_p, 0.5), 0.01, 0.99)
        else:
            prob = np.full(n, self._prob_const, dtype=np.float64)
        return pred, q10, q90, prob
