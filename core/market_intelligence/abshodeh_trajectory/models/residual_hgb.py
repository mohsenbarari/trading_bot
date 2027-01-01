"""Regularized Nonlinear Residual HistGradientBoosting Trajectory Model (CPU).

Fits 6 shallow, heavily regularized ``HistGradientBoostingRegressor`` estimators
strictly on **purged OOF residuals** ``Y - base_p50_oof`` projected onto the
6 smooth ``PHI_CENTER`` basis functions.

- Strictly excludes ``CALENDAR_FEATURE_NAMES`` (zero weekday/hour memorization).
- Zero in-sample stacking leakage: requires ``base_p50_train_oof`` computed out-of-fold.
- Learns a single scalar shrinkage factor ``resid_scale in [0.0, 1.0]`` on purged
  validation horizon-normalized MSE so uninformative residuals safely shrink to 0.
- Zero imports from ``v4_brain``.
"""

from __future__ import annotations

import math
import time
from typing import Any

import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor

from ..basis import (
    CENTER_BASIS_DIM,
    HORIZON_STEPS,
    PHI_CENTER,
    fit_basis_projection,
    reconstruct_path,
)
from ..offer_stream import CALENDAR_FEATURE_NAMES, FEATURE_NAMES


def _build_keep_mask(exclude_features: tuple[str, ...] | None) -> np.ndarray:
    excl = set(exclude_features or ())
    return np.asarray([n not in excl for n in FEATURE_NAMES], dtype=bool)


class ResidualHGBTrajectoryModel:
    """Nonlinear residual corrector stacked on purged OOF Hawkes basis trajectories."""

    name: str = "RESIDUAL_HGB"

    def __init__(
        self,
        *,
        exclude_features: tuple[str, ...] = CALENDAR_FEATURE_NAMES,
        half_life_days: float = 45.0,
        train_stride: int = 4,
        max_iter: int = 90,
        learning_rate: float = 0.04,
        max_depth: int = 3,
        max_leaf_nodes: int = 10,
        min_samples_leaf: int = 500,
        l2_regularization: float = 25.0,
        seed: int = 42,
    ) -> None:
        self.exclude_features = tuple(exclude_features)
        self.half_life_days = float(half_life_days)
        self.train_stride = max(1, int(train_stride))
        self.max_iter = int(max_iter)
        self.learning_rate = float(learning_rate)
        self.max_depth = int(max_depth)
        self.max_leaf_nodes = int(max_leaf_nodes)
        self.min_samples_leaf = int(min_samples_leaf)
        self.l2_regularization = float(l2_regularization)
        self.seed = int(seed)

        self._keep_mask: np.ndarray = _build_keep_mask(self.exclude_features)
        self._trees: list[HistGradientBoostingRegressor] = []
        self._resid_scale: float = 0.0
        self._resid_bias: np.ndarray = np.zeros(CENTER_BASIS_DIM, dtype=np.float64)

    def _slice_x(self, X: np.ndarray) -> np.ndarray:
        x_arr = np.asarray(X, dtype=np.float32)
        if x_arr.ndim == 1:
            return np.nan_to_num(x_arr[self._keep_mask], nan=0.0, posinf=0.0, neginf=0.0).reshape(1, -1)
        return np.nan_to_num(x_arr[:, self._keep_mask], nan=0.0, posinf=0.0, neginf=0.0)

    def fit(
        self,
        X_train: np.ndarray,
        Y_train: np.ndarray,
        base_p50_train_oof: np.ndarray,
        valid_train: np.ndarray,
        X_val: np.ndarray,
        Y_val: np.ndarray,
        base_p50_val: np.ndarray,
        valid_val: np.ndarray,
        *,
        ts_train: np.ndarray | None = None,
    ) -> dict[str, Any]:
        tr_idx = np.flatnonzero(valid_train)
        if self.train_stride > 1 and len(tr_idx) > self.train_stride * 4:
            tr_idx = tr_idx[:: self.train_stride]
        va_idx = np.flatnonzero(valid_val)

        if len(tr_idx) < 50 or len(va_idx) < 20:
            raise ValueError(f"Insufficient rows for ResidualHGB: train={len(tr_idx)}, val={len(va_idx)}")

        x_tr = self._slice_x(X_train[tr_idx])
        x_va = self._slice_x(X_val[va_idx])
        y_res_tr = np.asarray(Y_train[tr_idx], dtype=np.float64) - np.asarray(base_p50_train_oof[tr_idx], dtype=np.float64)
        y_res_va = np.asarray(Y_val[va_idx], dtype=np.float64) - np.asarray(base_p50_val[va_idx], dtype=np.float64)

        # Zero-mean residual basis targets (never learn unconditional bull/bear drift!)
        c_res_tr = fit_basis_projection(y_res_tr)
        self._resid_bias = np.mean(c_res_tr, axis=0)
        c_res_tr = c_res_tr - self._resid_bias[None, :]

        # Recency + Huber-like tail downweighting
        if ts_train is not None and len(ts_train) == len(X_train):
            t_tr = ts_train[tr_idx].astype(np.float64)
            t_max = float(np.max(t_tr))
            hl_sec = max(14.0, self.half_life_days) * 86_400.0
            w_rec = np.power(0.5, np.maximum(0.0, t_max - t_tr) / hl_sec)
            w_rec = w_rec / max(1e-8, float(np.mean(w_rec)))
        else:
            w_rec = np.ones(len(tr_idx), dtype=np.float64)
        y_abs_end = np.abs(y_res_tr[:, -1])
        y_p85 = max(10.0, float(np.percentile(y_abs_end, 85)))
        w_hub = np.where(y_abs_end <= y_p85, 1.0, y_p85 / np.maximum(y_abs_end, 1e-6))
        sw = (w_rec * w_hub).astype(np.float64)

        min_leaf = min(self.min_samples_leaf, max(5, len(tr_idx) // 25))
        trees: list[HistGradientBoostingRegressor] = []
        raw_c_va = np.zeros((len(va_idx), CENTER_BASIS_DIM), dtype=np.float64)
        for k in range(CENTER_BASIS_DIM):
            reg = HistGradientBoostingRegressor(
                loss="squared_error",
                max_iter=self.max_iter,
                learning_rate=self.learning_rate,
                max_depth=self.max_depth,
                max_leaf_nodes=self.max_leaf_nodes,
                min_samples_leaf=min_leaf,
                l2_regularization=self.l2_regularization,
                early_stopping=True,
                validation_fraction=0.1,
                n_iter_no_change=10,
                random_state=self.seed + k,
            )
            reg.fit(x_tr, c_res_tr[:, k], sample_weight=sw)
            trees.append(reg)
            raw_c_va[:, k] = reg.predict(x_va)
        self._trees = trees

        # Tune scalar shrinkage on purged validation horizon-normalized MSE
        raw_res_va = reconstruct_path(raw_c_va)
        y_scale = np.maximum(1.5, np.std(Y_train[tr_idx].astype(np.float64), axis=0))
        norm_base = float(np.mean((y_res_va / y_scale[None, :]) ** 2))
        best_mse = norm_base
        best_s = 0.0
        for s in (0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.65, 0.8, 1.0):
            if s == 0.0:
                continue
            mse = float(np.mean(((y_res_va - s * raw_res_va) / y_scale[None, :]) ** 2))
            if mse < best_mse:
                best_mse = mse
                best_s = float(s)
        self._resid_scale = best_s
        return {
            "resid_scale": self._resid_scale,
            "val_norm_mse_base": round(norm_base, 6),
            "val_norm_mse_res": round(best_mse, 6),
            "train_rows": int(len(tr_idx)),
            "n_features": int(np.sum(self._keep_mask)),
        }

    def predict_residual_batch(self, X: np.ndarray) -> np.ndarray:
        if not self._trees or self._resid_scale <= 0.0 or len(X) == 0:
            return np.zeros((len(X), HORIZON_STEPS), dtype=np.float32)
        xs = self._slice_x(X)
        c = np.column_stack([t.predict(xs) for t in self._trees])
        out = self._resid_scale * (c @ PHI_CENTER.T)
        return np.nan_to_num(out, nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32)

    def step_online_residual(self, x_step: np.ndarray) -> np.ndarray:
        if not self._trees or self._resid_scale <= 0.0:
            return np.zeros(HORIZON_STEPS, dtype=np.float32)
        xs = self._slice_x(x_step)
        c = np.asarray([float(t.predict(xs)[0]) for t in self._trees], dtype=np.float64)
        out = self._resid_scale * (c @ PHI_CENTER.T)
        return np.nan_to_num(out, nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32)

    def benchmark_step_latency_ms(self, x_step: np.ndarray, n_iters: int = 100) -> float:
        t0 = time.perf_counter()
        for _ in range(n_iters):
            _ = self.step_online_residual(x_step)
        return (time.perf_counter() - t0) * 1000.0 / max(1, n_iters)

    def export_state_dict(self) -> dict[str, Any]:
        return {
            "exclude_features": list(self.exclude_features),
            "half_life_days": self.half_life_days,
            "train_stride": self.train_stride,
            "max_iter": self.max_iter,
            "learning_rate": self.learning_rate,
            "max_depth": self.max_depth,
            "max_leaf_nodes": self.max_leaf_nodes,
            "min_samples_leaf": self.min_samples_leaf,
            "l2_regularization": self.l2_regularization,
            "seed": self.seed,
            "keep_mask": self._keep_mask.copy(),
            "resid_scale": float(self._resid_scale),
            "resid_bias": self._resid_bias.astype(np.float64).copy(),
            "trees": list(self._trees),
        }

    @classmethod
    def from_state_dict(cls, payload: dict[str, Any]) -> ResidualHGBTrajectoryModel:
        model = cls(
            exclude_features=tuple(payload.get("exclude_features", CALENDAR_FEATURE_NAMES)),
            half_life_days=float(payload.get("half_life_days", 45.0)),
            train_stride=int(payload.get("train_stride", 4)),
            max_iter=int(payload.get("max_iter", 90)),
            learning_rate=float(payload.get("learning_rate", 0.04)),
            max_depth=int(payload.get("max_depth", 3)),
            max_leaf_nodes=int(payload.get("max_leaf_nodes", 10)),
            min_samples_leaf=int(payload.get("min_samples_leaf", 500)),
            l2_regularization=float(payload.get("l2_regularization", 25.0)),
            seed=int(payload.get("seed", 42)),
        )
        model._keep_mask = np.asarray(payload["keep_mask"], dtype=bool).copy()
        model._resid_scale = float(payload["resid_scale"])
        model._resid_bias = np.asarray(payload["resid_bias"], dtype=np.float64).copy()
        model._trees = list(payload["trees"])
        return model
