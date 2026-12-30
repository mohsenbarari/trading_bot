"""Smooth continuous trajectory basis functions for 15s -> 15m forecasting.

Every prediction emits a smooth 60-point curve (+15s, +30s, ..., +900s)
anchored at zero at tau=0 (current clean Bid/Ask midpoint), plus a smooth
monotone non-negative uncertainty cone (P10 <= P50 <= P90 strictly everywhere).
"""

from __future__ import annotations

import numpy as np

STEP_SEC: int = 15
HORIZON_STEPS: int = 60  # 60 * 15s = 900s = 15 minutes
TAU_GRID_SEC: np.ndarray = np.arange(1, HORIZON_STEPS + 1, dtype=np.float64) * float(STEP_SEC)


def _build_phi_center() -> np.ndarray:
    """6 smooth basis functions spanning fast impact, medium decay, hump, and drift."""
    tau = TAU_GRID_SEC
    s = tau / 900.0
    cols = [
        1.0 - np.exp(-tau / 45.0),        # fast 45s impact saturation
        1.0 - np.exp(-tau / 150.0),       # 2.5m order-flow wave
        1.0 - np.exp(-tau / 450.0),       # 7.5m submarket lead wave
        s,                                # linear drift
        s * np.exp(-tau / 180.0),         # overshoot-then-revert hump (~3m peak)
        s * s,                            # late curvature (10-15m acceleration/decay)
    ]
    return np.column_stack(cols).astype(np.float64)


def _build_psi_band() -> np.ndarray:
    """3 strictly positive, monotone-increasing uncertainty cone basis functions."""
    tau = TAU_GRID_SEC
    s = tau / 900.0
    cols = [
        1.0 - np.exp(-tau / 90.0),        # short-term spread / micro-vol floor
        np.sqrt(s),                       # Brownian diffusion scaling
        s,                                # drift/trend uncertainty expansion
    ]
    return np.column_stack(cols).astype(np.float64)


PHI_CENTER: np.ndarray = _build_phi_center()          # (60, 6)
PSI_BAND: np.ndarray = _build_psi_band()              # (60, 3)
CENTER_BASIS_DIM: int = PHI_CENTER.shape[1]           # 6
WIDTH_BASIS_DIM: int = PSI_BAND.shape[1]              # 3

# Regularized pseudoinverse for projecting raw 60-step paths onto smooth basis coeffs
_LAMBDA_PROJ = 1e-3
PHI_PINV_T: np.ndarray = (
    PHI_CENTER @ np.linalg.inv(PHI_CENTER.T @ PHI_CENTER + _LAMBDA_PROJ * np.eye(CENTER_BASIS_DIM))
).astype(np.float64)                                  # (60, 6), usage: C = Y @ PHI_PINV_T


def softplus_np(x: np.ndarray) -> np.ndarray:
    """Numerically stable softplus."""
    x64 = np.asarray(x, dtype=np.float64)
    return np.where(x64 > 20.0, x64, np.log1p(np.exp(np.clip(x64, -40.0, 20.0))))


def fit_basis_projection(y_paths: np.ndarray) -> np.ndarray:
    """Project raw trajectory matrix ``(N, 60)`` onto ``(N, 6)`` basis coefficients."""
    y = np.asarray(y_paths, dtype=np.float64)
    return (y @ PHI_PINV_T).astype(np.float64)


def reconstruct_path(coeffs: np.ndarray) -> np.ndarray:
    """Decode ``(..., 6)`` center basis coefficients into ``(..., 60)`` bps trajectory."""
    c = np.asarray(coeffs, dtype=np.float64)
    return np.einsum("...k,tk->...t", c, PHI_CENTER)


def reconstruct_band_from_coeffs(
    p50: np.ndarray,
    lo_coeffs: np.ndarray,
    hi_coeffs: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Decode non-negative lower/upper cone widths ensuring ``P10 <= P50 <= P90`` strictly."""
    lo_w = softplus_np(np.asarray(lo_coeffs, dtype=np.float64))
    hi_w = softplus_np(np.asarray(hi_coeffs, dtype=np.float64))
    lower_mag = np.einsum("...k,tk->...t", lo_w, PSI_BAND)
    upper_mag = np.einsum("...k,tk->...t", hi_w, PSI_BAND)
    p50_arr = np.asarray(p50, dtype=np.float64)
    return p50_arr - np.maximum(0.0, lower_mag), p50_arr + np.maximum(0.0, upper_mag)
