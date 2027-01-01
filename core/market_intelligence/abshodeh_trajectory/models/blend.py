"""Zero-leakage OOF convex blend combining Physics/State-Space + Online GRU + Causal TCN."""

from __future__ import annotations

import numpy as np
from scipy.optimize import minimize

from ..basis import HORIZON_STEPS


class OOFPhysicsNeuralBlend:
    """Convex non-negative trajectory blend fitted strictly on purged validation OOF."""

    name: str = "PHYSICS_NEURAL_BLEND"

    def __init__(self, model_names: list[str] | None = None) -> None:
        self.model_names = list(model_names or [])
        self.weights: np.ndarray = np.empty(0, dtype=np.float64)
        self._conf_scale_lo: np.ndarray = np.ones(HORIZON_STEPS, dtype=np.float32)
        self._conf_scale_hi: np.ndarray = np.ones(HORIZON_STEPS, dtype=np.float32)

    def fit_from_val_predictions(
        self,
        val_preds: list[tuple[np.ndarray, np.ndarray, np.ndarray]],
        Y_val: np.ndarray,
        valid_val: np.ndarray,
        *,
        horizon_weights: np.ndarray | None = None,
        horizon_normalize: bool = False,
    ) -> dict[str, float]:
        k = len(val_preds)
        if k == 0:
            raise ValueError("val_preds must be non-empty")
        idx = np.flatnonzero(valid_val)
        y_ok = np.asarray(Y_val[idx], dtype=np.float64)
        p50_stack = np.stack([np.asarray(p[1][idx], dtype=np.float64) for p in val_preds], axis=0)  # (K, N, 60)

        if horizon_weights is not None:
            hw = np.asarray(horizon_weights, dtype=np.float64).reshape(-1)
        elif horizon_normalize:
            y_std_h = np.maximum(1.5, np.std(y_ok, axis=0))
            inv_var = 1.0 / (y_std_h * y_std_h)
            hw = inv_var / max(1e-8, float(np.mean(inv_var)))
        else:
            hw = np.ones(HORIZON_STEPS, dtype=np.float64)

        def loss_fn(w: np.ndarray) -> float:
            pred = np.tensordot(w, p50_stack, axes=(0, 0))
            return float(np.mean(((pred - y_ok) ** 2) * hw[None, :]))

        w0 = np.full(k, 1.0 / k, dtype=np.float64)
        cons = [{"type": "eq", "fun": lambda w: float(np.sum(w) - 1.0)}]
        bounds = [(0.0, 1.0)] * k
        res = minimize(loss_fn, w0, method="SLSQP", bounds=bounds, constraints=cons)
        w = np.clip(res.x if res.success else w0, 0.0, 1.0)
        s = float(np.sum(w))
        self.weights = (w / s) if s > 0.0 else w0

        # Conformal calibration strictly on validation residuals of blended curve
        p10_b, p50_b, p90_b = self.combine(val_preds, calibrate=False)
        raw_lo = np.maximum(0.5, p50_b[idx] - p10_b[idx])
        raw_hi = np.maximum(0.5, p90_b[idx] - p50_b[idx])
        res_lo = np.maximum(0.0, p50_b[idx] - y_ok) / raw_lo
        res_hi = np.maximum(0.0, y_ok - p50_b[idx]) / raw_hi
        self._conf_scale_lo = np.clip(np.quantile(res_lo, 0.90, axis=0), 0.75, 2.5).astype(np.float32)
        self._conf_scale_hi = np.clip(np.quantile(res_hi, 0.90, axis=0), 0.75, 2.5).astype(np.float32)
        names = self.model_names if len(self.model_names) == k else [f"m{i}" for i in range(k)]
        return {n: round(float(wv), 4) for n, wv in zip(names, self.weights)}

    def combine(
        self,
        preds: list[tuple[np.ndarray, np.ndarray, np.ndarray]],
        *,
        calibrate: bool = True,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        w = self.weights
        p10 = np.zeros_like(preds[0][0], dtype=np.float64)
        p50 = np.zeros_like(preds[0][1], dtype=np.float64)
        p90 = np.zeros_like(preds[0][2], dtype=np.float64)
        for wk, (a, b, c) in zip(w, preds):
            p10 += wk * a
            p50 += wk * b
            p90 += wk * c
        if calibrate:
            lo_w = np.maximum(0.0, p50 - p10) * self._conf_scale_lo[None, :]
            hi_w = np.maximum(0.0, p90 - p50) * self._conf_scale_hi[None, :]
            p10 = p50 - lo_w
            p90 = p50 + hi_w
        p10 = np.minimum(p50, np.nan_to_num(p10, nan=0.0))
        p90 = np.maximum(p50, np.nan_to_num(p90, nan=0.0))
        return p10.astype(np.float32), p50.astype(np.float32), p90.astype(np.float32)

    def combine_step(
        self,
        step_preds: list[tuple[np.ndarray, np.ndarray, np.ndarray]],
        *,
        calibrate: bool = True,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Combine single-step 1D ``(60,)`` predictions cleanly without adding a batch axis."""
        w = self.weights
        p10 = np.zeros(HORIZON_STEPS, dtype=np.float64)
        p50 = np.zeros(HORIZON_STEPS, dtype=np.float64)
        p90 = np.zeros(HORIZON_STEPS, dtype=np.float64)
        for wk, (a, b, c) in zip(w, step_preds):
            p10 += wk * np.asarray(a, dtype=np.float64).reshape(-1)
            p50 += wk * np.asarray(b, dtype=np.float64).reshape(-1)
            p90 += wk * np.asarray(c, dtype=np.float64).reshape(-1)
        if calibrate:
            lo_w = np.maximum(0.0, p50 - p10) * self._conf_scale_lo
            hi_w = np.maximum(0.0, p90 - p50) * self._conf_scale_hi
            p10 = p50 - lo_w
            p90 = p50 + hi_w
        p50 = np.nan_to_num(p50, nan=0.0, posinf=0.0, neginf=0.0)
        p10 = np.minimum(p50, np.nan_to_num(p10, nan=0.0, posinf=0.0, neginf=0.0))
        p90 = np.maximum(p50, np.nan_to_num(p90, nan=0.0, posinf=0.0, neginf=0.0))
        return p10.astype(np.float32), p50.astype(np.float32), p90.astype(np.float32)

    def export_state_dict(self) -> dict[str, object]:
        return {
            "model_names": list(self.model_names),
            "weights": self.weights.astype(np.float64).copy(),
            "conf_scale_lo": self._conf_scale_lo.astype(np.float32).copy(),
            "conf_scale_hi": self._conf_scale_hi.astype(np.float32).copy(),
        }

    @classmethod
    def from_state_dict(cls, payload: dict[str, object]) -> OOFPhysicsNeuralBlend:
        blend = cls(model_names=list(payload["model_names"]))  # type: ignore[arg-type]
        blend.weights = np.asarray(payload["weights"], dtype=np.float64).copy()
        blend._conf_scale_lo = np.asarray(payload["conf_scale_lo"], dtype=np.float32).copy()
        blend._conf_scale_hi = np.asarray(payload["conf_scale_hi"], dtype=np.float32).copy()
        return blend
