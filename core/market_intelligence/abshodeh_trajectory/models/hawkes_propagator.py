"""Hawkes-inspired Propagator Kernel + Causal Online Kalman Trajectory Model (Pure NumPy/SciPy).

Architecture:
1. Feature scaler fitted strictly on train split (robust clip ``[-6, 6]``).
2. Hawkes self-/cross-excitation cascade interaction terms appended deterministically:
   burst×dominance, chop dampener on directional flow, vol×imbalance, and fast-vs-slow divergence.
3. Exponentially time-decayed Ridge basis kernel mapping features -> 6 smooth continuous
   trajectory basis coefficients (``Phi``), decoding directly into a smooth 60-step curve.
4. Causal Online Kalman Innovation Layer stepping 15s-by-15s inside each session:
   updates a damped surprise state from ``actual_15s_ret - prev_pred_15s_ret`` and projects
   a bounded innovation decay curve onto the 60-point future trajectory.
5. Conditional vol-scaled ``Psi`` uncertainty cone calibrated via split-conformal scaling on
   purged validation residuals for accurate 80% (P10-P90) trajectory coverage.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Any

import numpy as np

from ..basis import (
    CENTER_BASIS_DIM,
    HORIZON_STEPS,
    PHI_CENTER,
    PSI_BAND,
    TAU_GRID_SEC,
    fit_basis_projection,
    reconstruct_path,
)
from ..offer_stream import FEATURE_NAMES, PATTERN_NAMES_FA

_EXTRA_LABELS_FA: dict[str, str] = {
    "imb_30s": "عدم تعادل جریان سفارش (۳۰ ثانیه)",
    "rate_30s": "سرعت ورود سفارش (۳۰ ثانیه)",
    "signed_flow_30s": "جریان جهت‌دار سفارش (۳۰ ثانیه)",
    "imb_120s": "عدم تعادل جریان سفارش (۲ دقیقه)",
    "rate_120s": "سرعت ورود سفارش (۲ دقیقه)",
    "signed_flow_120s": "جریان جهت‌دار سفارش (۲ دقیقه)",
    "imb_300s": "عدم تعادل جریان سفارش (۵ دقیقه)",
    "rate_300s": "سرعت ورود سفارش (۵ دقیقه)",
    "signed_flow_300s": "جریان جهت‌دار سفارش (۵ دقیقه)",
    "ret_15s_bps": "بازده ۱۵ ثانیه اخیر",
    "ret_30s_bps": "بازده ۳۰ ثانیه اخیر",
    "ret_60s_bps": "بازده ۱ دقیقه اخیر",
    "ret_180s_bps": "بازده ۳ دقیقه اخیر",
    "ret_300s_bps": "بازده ۵ دقیقه اخیر",
    "ret_900s_bps": "بازده ۱۵ دقیقه اخیر",
    "ret_1800s_bps": "بازده ۳۰ دقیقه اخیر",
    "ret_3600s_bps": "بازده ۱ ساعت اخیر",
    "vol_3m_bps": "نوسان ۳ دقیقه",
    "vol_15m_bps": "نوسان ۱۵ دقیقه",
    "vol_60m_bps": "نوسان ۱ ساعت",
    "vol_ratio_3m_60m": "نسبت نوسان کوتاه به بلند",
    "mid_spread_bps": "اسپرد میانی کاغذ فردا",
    "pn_tom_age_norm": "تازگی آفر کاغذ فردا",
    "sp_swim_bps": "اختلاف قیمت شنا با کاغذ فردا",
    "sp_rev_bps": "اختلاف قیمت معکوس با کاغذ فردا",
    "sp_ph_tom_bps": "اختلاف نقدی فردا با کاغذ فردا",
    "sp_pn_tod_bps": "اختلاف کاغذ امروز با فردا",
    "sp_ph_tod_bps": "اختلاف نقدی امروز با کاغذ فردا",
    "sp_ph_dat_bps": "اختلاف پس‌فردایی با کاغذ فردا",
    "dsp_swim_120s": "تغییر اسپرد شنا (۲ دقیقه)",
    "dsp_rev_120s": "تغییر اسپرد معکوس (۲ دقیقه)",
    "dsp_ph_tom_120s": "تغییر اسپرد نقدی (۲ دقیقه)",
    "bull_fast_score": "جمع الگوهای صعودی سریع",
    "bear_fast_score": "جمع الگوهای نزولی سریع",
    "net_fast_score": "برآیند الگوهای سریع (۳۰ ثانیه)",
    "bull_med_score": "جمع الگوهای صعودی میان‌مدت",
    "bear_med_score": "جمع الگوهای نزولی میان‌مدت",
    "net_med_score": "برآیند الگوهای میان‌مدت (۳ دقیقه)",
    "bull_slow_score": "جمع الگوهای صعودی کند",
    "bear_slow_score": "جمع الگوهای نزولی کند",
    "net_slow_score": "برآیند الگوهای کند (۱۵ دقیقه)",
    "net_micro_30s": "برآیند ریزالگوهای ۳۰ ثانیه",
    "net_seq_lead_180s": "برآیند توالی و سبقت (۳ دقیقه)",
    "chop_ratio_30s": "نسبت تلاطم و رفت‌وبرگشت",
    "sin_day": "موقعیت ساعت روز (سینوسی)",
    "cos_day": "موقعیت ساعت روز (کسینوسی)",
    "sin_week": "موقعیت روز هفته (سینوسی)",
    "cos_week": "موقعیت روز هفته (کسینوسی)",
}


def _feature_label_fa(name: str) -> str:
    if name.startswith("pat_"):
        body = name[4:]
        for tag, tag_fa in (("_30s", "۳۰ث"), ("_180s", "۳د"), ("_900s", "۱۵د")):
            if body.endswith(tag):
                code = body[: -len(tag)]
                base = PATTERN_NAMES_FA.get(code, code)
                return f"{base} ({tag_fa})"
    return _EXTRA_LABELS_FA.get(name, name)


@dataclass
class HawkesOnlineState:
    """Strictly causal online Kalman state carried across 15s ticks inside one session."""

    state: float = 0.0
    prev_pred_1: float = 0.0
    initialized: bool = False

_IDX_RET_15S = FEATURE_NAMES.index("ret_15s_bps")
_IDX_VOL_3M = FEATURE_NAMES.index("vol_3m_bps")
_IDX_VOL_15M = FEATURE_NAMES.index("vol_15m_bps")
_IDX_IMB_30S = FEATURE_NAMES.index("imb_30s")
_IDX_IMB_120S = FEATURE_NAMES.index("imb_120s")
_IDX_CHOP_30S = FEATURE_NAMES.index("chop_ratio_30s")
_IDX_NET_FAST = FEATURE_NAMES.index("net_fast_score")
_IDX_NET_MED = FEATURE_NAMES.index("net_med_score")
_IDX_BURST_BUY = FEATURE_NAMES.index("pat_OFFER_BURST_BUY_30s")
_IDX_BURST_SELL = FEATURE_NAMES.index("pat_OFFER_BURST_SELL_30s")
_IDX_DOM_BUY = FEATURE_NAMES.index("pat_BUY_DOMINANCE_SEQ_30s")
_IDX_DOM_SELL = FEATURE_NAMES.index("pat_SELL_DOMINANCE_SEQ_30s")
_IDX_SP_SWIM = FEATURE_NAMES.index("sp_swim_bps")
_IDX_SP_REV = FEATURE_NAMES.index("sp_rev_bps")
_IDX_SP_PH = FEATURE_NAMES.index("sp_ph_tom_bps")


def _augment_hawkes_features(X: np.ndarray) -> np.ndarray:
    """Append compact causal Hawkes cascade / damping / vol-regime interaction terms."""
    x64 = np.asarray(X, dtype=np.float64)
    chop_damp = 1.0 - np.clip(x64[:, _IDX_CHOP_30S], 0.0, 1.0)
    buy_exc = x64[:, _IDX_BURST_BUY] * x64[:, _IDX_DOM_BUY] * chop_damp
    sell_exc = x64[:, _IDX_BURST_SELL] * x64[:, _IDX_DOM_SELL] * chop_damp
    vol3 = np.clip(x64[:, _IDX_VOL_3M], 0.5, 40.0)
    vol_imb30 = vol3 * x64[:, _IDX_IMB_30S] * chop_damp
    vol_imb120 = vol3 * x64[:, _IDX_IMB_120S] * chop_damp
    fast_damp = x64[:, _IDX_NET_FAST] * chop_damp
    med_damp = x64[:, _IDX_NET_MED] * chop_damp
    flow_div = x64[:, _IDX_NET_FAST] - x64[:, _IDX_NET_MED]
    sp_avg = 0.5 * (x64[:, _IDX_SP_SWIM] + x64[:, _IDX_SP_REV])
    extra = np.column_stack([
        buy_exc,
        sell_exc,
        buy_exc - sell_exc,
        vol_imb30,
        vol_imb120,
        fast_damp,
        med_damp,
        flow_div,
        sp_avg,
        x64[:, _IDX_SP_PH] * chop_damp,
    ])
    return np.hstack([x64, extra])


class HawkesPropagatorKalmanModel:
    """Continuous-time Hawkes Propagator + Online Kalman State-Space Trajectory model."""

    name: str = "HAWKES_PROPAGATOR_KALMAN"

    def __init__(
        self,
        *,
        ridge_alphas: tuple[float, ...] = (2_000.0, 10_000.0, 30_000.0, 80_000.0, 200_000.0),
        half_life_days: float = 45.0,
        kalman_decay_sec: float = 120.0,
    ) -> None:
        self.ridge_alphas = ridge_alphas
        self.half_life_days = float(half_life_days)
        self.kalman_decay_sec = float(kalman_decay_sec)

        self._mean: np.ndarray | None = None
        self._std: np.ndarray | None = None
        self._W: np.ndarray | None = None           # (F_aug, 6)
        self._b: np.ndarray | None = None           # (6,)
        self._kalman_gain: float = 0.0
        self._kalman_alpha: float = 0.25
        self._kalman_curve: np.ndarray = np.exp(-TAU_GRID_SEC / self.kalman_decay_sec)
        self._vol_w: np.ndarray | None = None       # (2, 60) approx -> fit scalar per psi
        self._cone_scale_lo: np.ndarray = np.ones(HORIZON_STEPS, dtype=np.float64) * 5.0
        self._cone_scale_hi: np.ndarray = np.ones(HORIZON_STEPS, dtype=np.float64) * 5.0
        self._vol_ref: float = 3.0
        self.best_alpha: float = 1_500.0

    def _transform(self, X: np.ndarray) -> np.ndarray:
        xa = _augment_hawkes_features(X)
        assert self._mean is not None and self._std is not None
        z = (xa - self._mean) / self._std
        return np.clip(np.nan_to_num(z, nan=0.0, posinf=0.0, neginf=0.0), -6.0, 6.0)

    def _apply_kalman_online(
        self,
        raw_p50: np.ndarray,
        X: np.ndarray,
        sess_ids: np.ndarray,
        *,
        gain: float,
        alpha: float,
    ) -> np.ndarray:
        """Strictly causal online Kalman innovation adjustment (15s-by-15s)."""
        if abs(gain) <= 1e-8:
            return raw_p50
        n = len(raw_p50)
        out = raw_p50.copy()
        ret15 = np.asarray(X[:, _IDX_RET_15S], dtype=np.float64)
        kcurve = self._kalman_curve
        state = 0.0
        prev_pred_1 = 0.0
        prev_sess = -1
        for i in range(n):
            sid = int(sess_ids[i])
            if sid != prev_sess:
                state = 0.0
                prev_pred_1 = 0.0
                prev_sess = sid
            else:
                innov = float(np.clip(ret15[i] - prev_pred_1, -40.0, 40.0))
                state = (1.0 - alpha) * state + alpha * innov
            if state != 0.0:
                out[i] += (gain * state) * kcurve
            prev_pred_1 = float(out[i, 0])
        return out

    def fit(
        self,
        X_train: np.ndarray,
        Y_train: np.ndarray,
        sess_train: np.ndarray,
        valid_train: np.ndarray,
        X_val: np.ndarray,
        Y_val: np.ndarray,
        sess_val: np.ndarray,
        valid_val: np.ndarray,
        *,
        ts_train: np.ndarray | None = None,
    ) -> dict[str, Any]:
        tr_idx = np.flatnonzero(valid_train)
        va_idx = np.flatnonzero(valid_val)

        # Standardize strictly on training split
        Xa_tr = _augment_hawkes_features(X_train[tr_idx])
        self._mean = np.mean(Xa_tr, axis=0)
        self._std = np.maximum(1e-4, np.std(Xa_tr, axis=0))

        Z_tr = np.clip(np.nan_to_num((Xa_tr - self._mean) / self._std, nan=0.0), -6.0, 6.0)
        C_tr = fit_basis_projection(Y_train[tr_idx])  # (N_tr, 6)

        # Mild exponential recency weighting (uses full 4.4 months!)
        if ts_train is not None and len(ts_train) == len(X_train):
            t_tr = ts_train[tr_idx].astype(np.float64)
            t_max = float(np.max(t_tr))
            hl_sec = max(14.0, self.half_life_days) * 86_400.0
            w = np.power(0.5, np.maximum(0.0, t_max - t_tr) / hl_sec)
            w = w / np.mean(w)
        else:
            w = np.ones(len(tr_idx), dtype=np.float64)

        # Robust Huber-like downweighting of extreme shock outliers in training targets
        y_end_abs = np.abs(Y_train[tr_idx, -1].astype(np.float64))
        y_scale = max(10.0, float(np.percentile(y_end_abs, 85)))
        huber_w = np.where(y_end_abs <= y_scale, 1.0, y_scale / np.maximum(y_end_abs, 1e-6))
        sw = w * huber_w

        # Weighted Ridge normal equations
        sw_sum = float(np.sum(sw))
        z_bar = np.sum(Z_tr * sw[:, None], axis=0) / sw_sum
        c_bar = np.sum(C_tr * sw[:, None], axis=0) / sw_sum
        Zc = Z_tr - z_bar
        Cc = C_tr - c_bar
        Zw = Zc * sw[:, None]
        ZtZ = Zw.T @ Zc
        ZtC = Zw.T @ Cc
        eye_f = np.eye(Z_tr.shape[1], dtype=np.float64)

        Z_va = self._transform(X_val)
        Y_va_ok = np.asarray(Y_val[va_idx], dtype=np.float64)

        best_mse = float("inf")
        best_alpha = self.ridge_alphas[0]
        best_W = None
        best_b = None
        for alpha in self.ridge_alphas:
            W = np.linalg.solve(ZtZ + float(alpha) * eye_f, ZtC)
            b = c_bar - z_bar @ W
            pred_c = Z_va[va_idx] @ W + b
            pred_y = reconstruct_path(pred_c)
            mse = float(np.mean((pred_y - Y_va_ok) ** 2))
            if mse < best_mse:
                best_mse = mse
                best_alpha = float(alpha)
                best_W = W
                best_b = b

        self._W = best_W
        self._b = best_b
        self.best_alpha = best_alpha

        # Tune strictly causal Kalman gain/alpha on purged validation split
        raw_va = reconstruct_path(Z_va @ self._W + self._b)
        best_k_mse = best_mse
        best_gain = 0.0
        best_k_alpha = 0.25
        for ka in (0.15, 0.30, 0.45):
            for kg in (-0.65, -0.50, -0.35, -0.20, -0.10, 0.0, 0.10, 0.20, 0.35):
                if kg == 0.0:
                    continue
                adj = self._apply_kalman_online(raw_va, X_val, sess_val, gain=kg, alpha=ka)
                mse = float(np.mean((adj[va_idx] - Y_va_ok) ** 2))
                if mse < best_k_mse:
                    best_k_mse = mse
                    best_gain = kg
                    best_k_alpha = ka
        self._kalman_gain = best_gain
        self._kalman_alpha = best_k_alpha

        # Split-conformal vol-normalized uncertainty cone (80% coverage: q10 / q90)
        p50_va = self._apply_kalman_online(raw_va, X_val, sess_val, gain=self._kalman_gain, alpha=self._kalman_alpha)
        vol_va = np.maximum(1.0, np.asarray(X_val[va_idx, _IDX_VOL_3M], dtype=np.float64))
        self._vol_ref = float(np.median(vol_va))
        v_scale = np.clip(vol_va / max(1.0, self._vol_ref), 0.5, 3.0)
        resid_va = (Y_va_ok - p50_va[va_idx]) / v_scale[:, None]
        raw_lo = np.maximum(0.5, -np.quantile(resid_va, 0.10, axis=0))
        raw_hi = np.maximum(0.5, np.quantile(resid_va, 0.90, axis=0))
        # Smooth cone across Psi basis (strictly positive & smooth)
        psi_pinv = np.linalg.pinv(PSI_BAND)
        self._cone_scale_lo = np.maximum(0.5, PSI_BAND @ np.maximum(0.0, psi_pinv @ raw_lo))
        self._cone_scale_hi = np.maximum(0.5, PSI_BAND @ np.maximum(0.0, psi_pinv @ raw_hi))
        return {
            "best_alpha": self.best_alpha,
            "kalman_gain": self._kalman_gain,
            "kalman_alpha": self._kalman_alpha,
            "val_mse": best_k_mse,
        }

    def predict_trajectory_batch(
        self,
        X: np.ndarray,
        sess_ids: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        Z = self._transform(X)
        assert self._W is not None and self._b is not None
        raw_p50 = reconstruct_path(Z @ self._W + self._b)
        p50 = self._apply_kalman_online(
            raw_p50, X, sess_ids, gain=self._kalman_gain, alpha=self._kalman_alpha
        )
        vol_x = np.maximum(1.0, np.asarray(X[:, _IDX_VOL_3M], dtype=np.float64))
        v_scale = np.clip(vol_x / max(1.0, self._vol_ref), 0.5, 3.0)
        p10 = p50 - v_scale[:, None] * self._cone_scale_lo[None, :]
        p90 = p50 + v_scale[:, None] * self._cone_scale_hi[None, :]
        p50 = np.nan_to_num(p50, nan=0.0, posinf=0.0, neginf=0.0)
        p10 = np.minimum(p50, np.nan_to_num(p10, nan=0.0, posinf=0.0, neginf=0.0))
        p90 = np.maximum(p50, np.nan_to_num(p90, nan=0.0, posinf=0.0, neginf=0.0))
        return p10.astype(np.float32), p50.astype(np.float32), p90.astype(np.float32)

    def step_online(
        self,
        x_step: np.ndarray,
        kalman_state: HawkesOnlineState | None = None,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, HawkesOnlineState]:
        """Single strictly causal 15s online step matching ``predict_trajectory_batch``."""
        assert self._W is not None and self._b is not None
        x_row = np.asarray(x_step, dtype=np.float64).reshape(1, -1)
        z = self._transform(x_row)
        raw_p50 = reconstruct_path((z[0] @ self._W + self._b)[None, :])[0]

        if kalman_state is None or not kalman_state.initialized:
            s = 0.0
        elif abs(self._kalman_gain) <= 1e-8:
            s = 0.0
        else:
            innov = float(np.clip(float(x_row[0, _IDX_RET_15S]) - kalman_state.prev_pred_1, -40.0, 40.0))
            s = (1.0 - self._kalman_alpha) * kalman_state.state + self._kalman_alpha * innov

        if abs(self._kalman_gain) > 1e-8 and s != 0.0:
            p50 = raw_p50 + (self._kalman_gain * s) * self._kalman_curve
        else:
            p50 = raw_p50.copy()

        p50 = np.nan_to_num(p50, nan=0.0, posinf=0.0, neginf=0.0)
        new_state = HawkesOnlineState(
            state=float(s),
            prev_pred_1=float(p50[0]),
            initialized=True,
        )

        vol_x = max(1.0, float(x_row[0, _IDX_VOL_3M]))
        v_scale = float(np.clip(vol_x / max(1.0, self._vol_ref), 0.5, 3.0))
        p10 = np.minimum(p50, np.nan_to_num(p50 - v_scale * self._cone_scale_lo, nan=0.0, posinf=0.0, neginf=0.0))
        p90 = np.maximum(p50, np.nan_to_num(p50 + v_scale * self._cone_scale_hi, nan=0.0, posinf=0.0, neginf=0.0))
        return p10.astype(np.float32), p50.astype(np.float32), p90.astype(np.float32), new_state

    def explain_step_drivers(self, x_step: np.ndarray, top_k: int = 5) -> list[dict[str, Any]]:
        """Return top signed bps contributors driving the 5m..15m portion of the curve."""
        assert self._W is not None
        x_row = np.asarray(x_step, dtype=np.float64).reshape(1, -1)
        z = self._transform(x_row)[0]
        n_base = len(FEATURE_NAMES)
        w_paths = self._W[:n_base] @ PHI_CENTER.T  # (F, 60)
        mean_w = np.mean(w_paths[:, 19:], axis=1)
        contrib = np.nan_to_num(z[:n_base] * mean_w, nan=0.0, posinf=0.0, neginf=0.0)
        order = np.argsort(np.abs(contrib))[::-1][:top_k]
        drivers: list[dict[str, Any]] = []
        for idx in order:
            val = float(contrib[int(idx)])
            if abs(val) < 1e-4:
                continue
            fname = FEATURE_NAMES[int(idx)]
            drivers.append({
                "feature": fname,
                "label_fa": _feature_label_fa(fname),
                "bps_impact": round(val, 2),
                "direction": "UP" if val >= 0.0 else "DOWN",
            })
        return drivers

    def export_state_dict(self) -> dict[str, Any]:
        assert self._mean is not None and self._std is not None
        assert self._W is not None and self._b is not None
        return {
            "ridge_alphas": tuple(float(a) for a in self.ridge_alphas),
            "half_life_days": float(self.half_life_days),
            "kalman_decay_sec": float(self.kalman_decay_sec),
            "best_alpha": float(self.best_alpha),
            "mean": self._mean.astype(np.float64).copy(),
            "std": self._std.astype(np.float64).copy(),
            "W": self._W.astype(np.float64).copy(),
            "b": self._b.astype(np.float64).copy(),
            "kalman_gain": float(self._kalman_gain),
            "kalman_alpha": float(self._kalman_alpha),
            "kalman_curve": self._kalman_curve.astype(np.float64).copy(),
            "cone_scale_lo": self._cone_scale_lo.astype(np.float64).copy(),
            "cone_scale_hi": self._cone_scale_hi.astype(np.float64).copy(),
            "vol_ref": float(self._vol_ref),
        }

    @classmethod
    def from_state_dict(cls, payload: dict[str, Any]) -> HawkesPropagatorKalmanModel:
        model = cls(
            ridge_alphas=tuple(float(a) for a in payload.get("ridge_alphas", (2_000.0,))),
            half_life_days=float(payload["half_life_days"]),
            kalman_decay_sec=float(payload["kalman_decay_sec"]),
        )
        model.best_alpha = float(payload["best_alpha"])
        model._mean = np.asarray(payload["mean"], dtype=np.float64).copy()
        model._std = np.asarray(payload["std"], dtype=np.float64).copy()
        model._W = np.asarray(payload["W"], dtype=np.float64).copy()
        model._b = np.asarray(payload["b"], dtype=np.float64).copy()
        model._kalman_gain = float(payload["kalman_gain"])
        model._kalman_alpha = float(payload["kalman_alpha"])
        model._kalman_curve = np.asarray(payload["kalman_curve"], dtype=np.float64).copy()
        model._cone_scale_lo = np.asarray(payload["cone_scale_lo"], dtype=np.float64).copy()
        model._cone_scale_hi = np.asarray(payload["cone_scale_hi"], dtype=np.float64).copy()
        model._vol_ref = float(payload["vol_ref"])
        return model

    def benchmark_step_latency_ms(self, x_step: np.ndarray, n_iters: int = 200) -> float:
        assert self._W is not None and self._b is not None
        x_row = np.asarray(x_step, dtype=np.float64).reshape(1, -1)
        state = 0.0
        t0 = time.perf_counter()
        for _ in range(n_iters):
            z = self._transform(x_row)
            c = z[0] @ self._W + self._b
            p50 = c @ PHI_CENTER.T + (self._kalman_gain * state) * self._kalman_curve
            _ = p50 - self._cone_scale_lo
            _ = p50 + self._cone_scale_hi
            state = 0.75 * state + 0.25 * (float(x_row[0, _IDX_RET_15S]) - float(p50[0]))
        return (time.perf_counter() - t0) * 1000.0 / max(1, n_iters)

    def top_pattern_weights_summary(self, top_k: int = 10) -> list[tuple[str, float]]:
        assert self._W is not None
        # Impact norm on the 5m..15m slice of the trajectory
        w_paths = self._W[:len(FEATURE_NAMES)] @ PHI_CENTER.T  # (F, 60)
        mags = np.mean(w_paths[:, 19:], axis=1)
        order = np.argsort(np.abs(mags))[::-1][:top_k]
        return [(FEATURE_NAMES[int(i)], round(float(mags[int(i)]), 4)) for i in order]
