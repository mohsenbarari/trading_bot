"""Production V3.3 Central Master Brain Engine.

Zero dependencies on deleted legacy modules and zero inclusion of the rejected
K1..K5 A/B candidates.  All upstream SQLite access is read-only via
``db_store.open_ro``.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import math
import sqlite3
import time
from pathlib import Path
from typing import Any

import numpy as np

from . import contracts, db_store, desk_common

# ---------------------------------------------------------------------------
# Model / math constants
# ---------------------------------------------------------------------------
MODEL_M2 = "M2_Causal_Cov_Identity"
MODEL_C4_C8 = "MASTER_C4_C8_SELECTIVE"
MODEL_COMBO_B = "Master_Combo_B_2Way"

DESKS: tuple[str, ...] = ("HERAT", "XAU", "ABSHODEH")
DESK_SLUGS = {"HERAT": "herat", "XAU": "xau", "ABSHODEH": "abshodeh"}
WEEKEND_REGIMES: tuple[str, ...] = (
    "WEEKDAY_ALL_OPEN",
    "FRI_PHYS_CLOSED",
    "SAT_SUN_XAU_CLOSED",
)
SESSION_PHASES: tuple[str, ...] = (
    "S1_OPEN_09_1130",
    "S2_FULL_6TAB_1130_1530",
    "S3_US_OVERLAP_1530_1830",
    "S4_EVE_TOM_USDT_1830_2200",
    "OFF_HOURS",
)
SESSION_BOUNDS = {
    "S1_OPEN_09_1130": (540, 690),
    "S2_FULL_6TAB_1130_1530": (690, 930),
    "S3_US_OVERLAP_1530_1830": (930, 1110),
    "S4_EVE_TOM_USDT_1830_2200": (1110, 1320),
}

PSD_MIN_EIG = 1e-6
SIGMA_FLOOR_BPS = 6.0
SHRINKAGE_LAMBDA = 0.10
ABSORPTION_RIDGE = 25.0
MIN_COV_ROWS = 20
WEEKEND_GAP_BOOST = 1.15
WEEKEND_GAP_STD_RATIO = 0.35
CONFORMAL_ALPHA = 0.80
CONFORMAL_MULT_CLIP = (0.5, 3.0)
NORM_80_Z = 1.2815515655446004
SCORECARD_TAU_SEC = 14.0 * 86400.0
SCORECARD_PRIOR_WEIGHT = 20.0
SCORECARD_REF_EPOCH = float(contracts.BLIND_CUTOFF_EPOCH)

DEFAULT_LLM_DAILY_BUDGET_USD = 2.0
LLM_MAX_TOKENS = 1200
LLM_TIMEOUT_SEC = 30

LOOKBACKS: list[tuple[int, str]] = [
    (1800, "30m"),
    (3600, "60m"),
    (7200, "2h"),
    (14400, "4h"),
    (86400, "24h"),
]
BUBBLE_Z_WINDOWS: list[tuple[int, str]] = [
    (86400, "24h"),
    (259200, "72h"),
    (604800, "168h"),
]
RV_WINDOWS: list[tuple[int, str]] = [
    (21600, "6h"),
    (86400, "24h"),
]
ASSETS: tuple[str, ...] = ("abshodeh", "herat", "xau")
POD_KEYS: tuple[str, ...] = ("pod1", "pod2", "pod3", "pod4")
POD_TABLES: dict[str, str] = {
    "pod1": "pod1_tech_signals",
    "pod2": "pod2_pattern_signals",
    "pod3": "pod3_news_signals",
    "pod4": "pod4_time_signals",
}
POD3_NO_NEWS_MODEL = "POD3_NO_NEWS_ARCHIVE"
VOTE_THRESHOLD_BPS = 2.0
BUBBLE_Z_MIN_STD = 10.0

# ---------------------------------------------------------------------------
# Small numeric helpers
# ---------------------------------------------------------------------------
def safe_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return float(default)
    try:
        fv = float(value)
    except (TypeError, ValueError):
        return float(default)
    return fv if math.isfinite(fv) else float(default)


def safe_int(value: Any, default: int = 0) -> int:
    if value is None:
        return int(default)
    try:
        if isinstance(value, bool):
            return int(value)
        return int(float(value))
    except (TypeError, ValueError):
        return int(default)


def clip(value: float, lo: float, hi: float) -> float:
    v = safe_float(value, lo)
    return float(min(max(v, float(lo)), float(hi)))


def simple_to_log_bps(r_simple_bps: float) -> float:
    r = safe_float(r_simple_bps, 0.0)
    x = r / 1e4
    if 1.0 + x <= 1e-6:
        x = 1e-6 - 1.0
    return float(1e4 * math.log1p(x))


def log_to_simple_bps(r_log_bps: float) -> float:
    r = safe_float(r_log_bps, 0.0)
    return float(1e4 * math.expm1(r / 1e4))


def log_to_price_toman(spot_toman: float, r_log_bps: float) -> float:
    s = safe_float(spot_toman, 0.0)
    r = safe_float(r_log_bps, 0.0)
    return float(s * math.exp(r / 1e4))


def _sigmoid(x: float) -> float:
    v = float(x)
    if v >= 0:
        z = math.exp(-min(v, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(v, -60.0))
    return z / (1.0 + z)


def _phi(x: float) -> float:
    return 0.5 * (1.0 + math.erf(float(x) / math.sqrt(2.0)))


def _psd_project(mat: np.ndarray, min_eig: float = PSD_MIN_EIG) -> tuple[np.ndarray, float]:
    a = 0.5 * (mat + mat.T)
    eigvals, eigvecs = np.linalg.eigh(a)
    min_before = float(eigvals.min()) if eigvals.size else 0.0
    eigvals = np.maximum(eigvals, float(min_eig))
    out = (eigvecs * eigvals) @ eigvecs.T
    out = 0.5 * (out + out.T)
    return out, min_before


def _is_xau_closed(T: int) -> int:
    return 1 if desk_common.is_xau_weekend_closed(int(T)) else 0


def _session_phase_for_epoch(T: int) -> str:
    tp = desk_common.tehran_parts(int(T))
    minute = int(tp["minute_of_day"])
    for sess, (lo, hi) in SESSION_BOUNDS.items():
        if lo <= minute < hi:
            return sess
    return "OFF_HOURS"


def _weekend_regime_for_epoch(T: int, xau_closed: int | None = None) -> str:
    if xau_closed is None:
        xau_closed = _is_xau_closed(T)
    if int(xau_closed) == 1:
        return "SAT_SUN_XAU_CLOSED"
    tp = desk_common.tehran_parts(int(T))
    if int(tp["jalali_weekday"]) == 6:
        return "FRI_PHYS_CLOSED"
    return "WEEKDAY_ALL_OPEN"


def _directional_probs(pred: float, sigma: float, deadband: float) -> tuple[float, float, float]:
    """Return strictly normalized ``(p_up, p_range, p_down)``."""

    s = max(safe_float(sigma, 1.0), 1e-6)
    p = safe_float(pred, 0.0)
    db = max(0.0, safe_float(deadband, 0.0))
    p_up = 1.0 - _phi((db - p) / s)
    p_down = _phi((-db - p) / s)
    p_range = max(0.0, 1.0 - p_up - p_down)
    tot = p_up + p_range + p_down
    if not math.isfinite(tot) or tot <= 0.0:
        return 1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0
    return float(p_up / tot), float(p_range / tot), float(p_down / tot)


def _direction_label(pred: float, deadband: float) -> str:
    p = safe_float(pred, 0.0)
    db = max(0.0, safe_float(deadband, 15.0))
    if p >= db:
        return "UP"
    if p <= -db:
        return "DOWN"
    return "FLAT"


def _signal_confidence(pred: float, sigma: float) -> float:
    p = abs(safe_float(pred, 0.0))
    s = max(SIGMA_FLOOR_BPS, safe_float(sigma, SIGMA_FLOOR_BPS))
    return float(clip(1.0 - math.exp(-p / s), 0.0, 1.0))


def _direction_fa(direction: str) -> str:
    return {
        "UP": "صعودی",
        "DOWN": "نزولی",
        "ABSTAIN": "احتیاط / عدم قطعیت",
        "FLAT": "خنثی",
        "WEEKEND_CLOSED": "بازار تعطیل",
        "UNAVAILABLE": "ناموجود",
    }.get(str(direction), str(direction))


def _sanitize_json_obj(obj: Any) -> Any:
    return desk_common.sanitize_json(obj)


# ---------------------------------------------------------------------------
# Vol-stratified conformal calibrator
# ---------------------------------------------------------------------------
class VolStratifiedConformal:
    """Single-layer vol-stratified strictly-causal conformal interval engine."""

    def __init__(self, alpha: float = CONFORMAL_ALPHA) -> None:
        self.alpha = float(alpha)
        self.vol_q: list[float] = []
        self.q40_q60: float = NORM_80_Z
        self.q25: float = NORM_80_Z * 0.85
        self.q75: float = NORM_80_Z
        self.mults: list[float] = [1.0]
        self.n_cal: int = 0
        self.mode: str = "empirical_tercile_v34"

    def fit(
        self,
        residual_abs: Any,
        vol_scores: Any,
        alpha: float = CONFORMAL_ALPHA,
    ) -> "VolStratifiedConformal":
        res = np.asarray(residual_abs, dtype=np.float64).reshape(-1)
        vol = np.asarray(vol_scores, dtype=np.float64).reshape(-1)
        n = min(res.size, vol.size)
        res, vol = res[:n], vol[:n]
        ok = np.isfinite(res) & np.isfinite(vol) & (vol > 1e-9)
        res, vol = res[ok], vol[ok]
        self.alpha = float(alpha)
        self.n_cal = int(res.size)
        self.mode = "empirical_tercile_v34"
        if res.size < 5:
            self.vol_q = []
            self.q40_q60 = NORM_80_Z
            self.q25 = NORM_80_Z * 0.85
            self.q75 = NORM_80_Z
            self.mults = [1.0]
            return self
        norm = res / np.maximum(vol, 1e-9)
        q_level = min(max(float(alpha), 0.05), 0.99)
        q80 = float(np.quantile(norm, q_level))
        q80_safe = float(clip(q80, 0.1, 5.0))
        q_lo, q_hi = [float(x) for x in np.quantile(vol, [0.33, 0.66])]
        self.vol_q = [q_lo, q_hi]
        self.q40_q60 = q80_safe
        self.q25 = float(clip(q80_safe * 0.85, 0.05, 5.0))
        self.q75 = float(clip(max(q80_safe * 1.1, self.q40_q60), 0.05, 6.0))
        # Empirical per-tercile conformal ratios (no hardcoded upward inflation)
        masks = [vol < q_lo, (vol >= q_lo) & (vol <= q_hi), vol > q_hi]
        emp_mults: list[float] = []
        for m in masks:
            if int(np.sum(m)) >= 12:
                qm = float(np.quantile(norm[m], q_level))
                emp_mults.append(float(clip(qm / max(q80_safe, 1e-6), 0.55, 1.50)))
            else:
                emp_mults.append(1.0)
        self.mults = emp_mults
        return self

    def mult_for(self, vol: float) -> float:
        if len(self.vol_q) < 2 or not math.isfinite(safe_float(vol, float("nan"))):
            return 1.0
        v = safe_float(vol, 0.0)
        if len(self.mults) >= 3:
            if v < self.vol_q[0]:
                m = self.mults[0]
            elif v > self.vol_q[1]:
                m = self.mults[2]
            else:
                m = self.mults[1]
        else:
            m = self.mults[0] if self.mults else 1.0
        return float(min(max(m, CONFORMAL_MULT_CLIP[0]), CONFORMAL_MULT_CLIP[1]))

    def interval(self, pred: float, vol: float) -> tuple[float, float, float, float]:
        p = safe_float(pred, 0.0)
        v = max(safe_float(vol, SIGMA_FLOOR_BPS), 1e-6)
        mult = self.mult_for(v)
        # Gentle narrow floor at 0.50 * sigma_cov when empirical conformal is tighter
        raw_hw = self.q40_q60 * v * mult
        hw = max(raw_hw, 0.50 * v * NORM_80_Z, SIGMA_FLOOR_BPS * 0.5)
        if self.mode != "empirical_tercile_v34":
            hw = max(raw_hw, SIGMA_FLOOR_BPS * 0.5)
        return float(p - hw), float(p), float(p + hw), float(hw)

    def to_state(self) -> dict[str, Any]:
        return {
            "mode": str(self.mode),
            "alpha": float(self.alpha),
            "vol_q": [float(x) for x in self.vol_q],
            "q40_q60": float(self.q40_q60),
            "q25": float(self.q25),
            "q75": float(self.q75),
            "mults": [float(x) for x in self.mults],
            "n_cal": int(self.n_cal),
        }

    @classmethod
    def from_state(cls, state: Mapping[str, Any] | None) -> "VolStratifiedConformal":
        obj = cls(float((state or {}).get("alpha", CONFORMAL_ALPHA)))
        if not isinstance(state, Mapping):
            return obj
        obj.mode = str(state.get("mode") or "legacy_v33")
        obj.vol_q = [float(x) for x in state.get("vol_q", [])]
        obj.q40_q60 = safe_float(state.get("q40_q60"), NORM_80_Z)
        obj.q25 = safe_float(state.get("q25"), obj.q40_q60 * 0.85)
        obj.q75 = safe_float(state.get("q75"), obj.q40_q60)
        obj.mults = [float(x) for x in state.get("mults", [1.0])] or [1.0]
        obj.n_cal = int(state.get("n_cal", 0) or 0)
        return obj


# ---------------------------------------------------------------------------
# Causal cross-desk PSD covariance & absorption engine (M2)
# ---------------------------------------------------------------------------
class CausalCovarianceEngine:
    """Regime-specific PSD covariance and absorption pass-through engine."""

    def __init__(self) -> None:
        self.regime_cov: dict[str, np.ndarray] = {}
        self.regime_cov_raw: dict[str, np.ndarray] = {}
        self.regime_min_eig: dict[str, tuple[float, float]] = {}
        self.beta_herat_to_db: dict[str, float] = {}
        self.beta_xau_to_db: dict[str, float] = {}
        self.beta_intercept: dict[str, float] = {}
        self.regime_cov_h: dict[str, np.ndarray] = {}
        self.beta_herat_to_db_h: dict[str, float] = {}
        self.beta_xau_to_db_h: dict[str, float] = {}
        self.beta_intercept_h: dict[str, float] = {}
        self.n_rows: dict[str, dict[str, int]] = {}
        self.audit: dict[str, Any] = {}
        self.mode: str = "residual_v34"
        for reg in WEEKEND_REGIMES:
            axes = 2 if reg == "SAT_SUN_XAU_CLOSED" else 3
            self._fallback_regime(reg, axes)
        self._build_audit()

    @staticmethod
    def _fit_cov_block(
        reg: str, rh: list[float], rx: list[float], rb: list[float],
        *,
        res_h: list[float] | None = None,
        res_x: list[float] | None = None,
        res_b: list[float] | None = None,
    ) -> tuple[np.ndarray, np.ndarray, tuple[float, float], float, float, float] | None:
        if len(rh) < MIN_COV_ROWS:
            return None
        H = np.asarray(rh, dtype=np.float64)
        B = np.asarray(rb, dtype=np.float64)
        use_res = (
            res_h is not None and res_b is not None
            and len(res_h) >= MIN_COV_ROWS and len(res_b) >= MIN_COV_ROWS
            and (reg == "SAT_SUN_XAU_CLOSED" or (res_x is not None and len(res_x) >= MIN_COV_ROWS))
        )
        if reg == "SAT_SUN_XAU_CLOSED":
            arr = (
                np.column_stack([np.asarray(res_h, dtype=np.float64), np.asarray(res_b, dtype=np.float64)])
                if use_res else np.column_stack([H, B])
            )
            raw = np.cov(arr.T, ddof=1)
            if raw.ndim == 0:
                raw = np.array([[float(raw), 0.0], [0.0, float(raw)]], dtype=np.float64)
            raw = np.asarray(raw, dtype=np.float64)
            mean_var = float(max(np.mean(np.diag(raw)), PSD_MIN_EIG))
            diag = np.diag(np.diag(raw))
            shrunk = (1.0 - SHRINKAGE_LAMBDA) * raw + SHRINKAGE_LAMBDA * diag + 0.05 * mean_var * np.eye(2)
            # Multiplicative weekend variance boost to account for illiquid gap risk
            shrunk = shrunk * float(WEEKEND_GAP_BOOST)
            proj, min_before = _psd_project(shrunk)
            w_gap = math.sqrt(max(float(proj[0, 0]), 0.0))
            gap_floor = max(WEEKEND_GAP_STD_RATIO * w_gap, 1e-3)
            if float(proj[1, 1]) < gap_floor ** 2:
                proj = proj.copy()
                proj[1, 1] = gap_floor ** 2
                proj, _ = _psd_project(proj)
            mu_h, mu_b = float(np.mean(H)), float(np.mean(B))
            bh = CausalCovarianceEngine._ridge_scalar(H - mu_h, B - mu_b)
            b0 = mu_b - bh * mu_h
            return raw, proj, (float(min_before), float(np.linalg.eigvalsh(proj).min())), bh, 0.0, float(b0)
        X_raw = np.asarray(rx, dtype=np.float64)
        arr = (
            np.column_stack([
                np.asarray(res_h, dtype=np.float64),
                np.asarray(res_x, dtype=np.float64),
                np.asarray(res_b, dtype=np.float64),
            ]) if use_res else np.column_stack([H, X_raw, B])
        )
        raw = np.asarray(np.cov(arr.T, ddof=1), dtype=np.float64)
        mean_var = float(max(np.mean(np.diag(raw)), PSD_MIN_EIG))
        diag = np.diag(np.diag(raw))
        shrunk = (1.0 - SHRINKAGE_LAMBDA) * raw + SHRINKAGE_LAMBDA * diag + 0.05 * mean_var * np.eye(3)
        proj, min_before = _psd_project(shrunk)
        mu_h, mu_x, mu_b = float(np.mean(H)), float(np.mean(X_raw)), float(np.mean(B))
        Xc = np.column_stack([H - mu_h, X_raw - mu_x])
        bh, bx = CausalCovarianceEngine._ridge_two(Xc, B - mu_b)
        b0 = mu_b - bh * mu_h - bx * mu_x
        return raw, proj, (float(min_before), float(np.linalg.eigvalsh(proj).min())), bh, bx, float(b0)

    def fit(
        self,
        outcomes: Sequence[Mapping[str, Any]],
        grid_by_origin: Mapping[int, Mapping[str, Any]],
        relay_pred_lookup: Mapping[tuple[int, int, str], float] | None = None,
    ) -> "CausalCovarianceEngine":
        self.mode = "residual_v34"
        self.regime_cov_h = {}
        self.beta_herat_to_db_h = {}
        self.beta_xau_to_db_h = {}
        self.beta_intercept = {}
        self.beta_intercept_h = {}
        plook = relay_pred_lookup or {}
        for reg in WEEKEND_REGIMES:
            rh: list[float] = []
            rx: list[float] = []
            rb: list[float] = []
            res_h: list[float] = []
            res_x: list[float] = []
            res_b: list[float] = []
            by_h: dict[int, tuple[list[float], list[float], list[float], list[float], list[float], list[float]]] = {
                int(hh): ([], [], [], [], [], []) for hh in contracts.HORIZONS_MINUTES
            }
            for o in outcomes:
                if safe_int(o.get("is_bubble_valid"), 0) != 1:
                    continue
                orig_i = safe_int(o.get("origin_epoch"), -1)
                g = grid_by_origin.get(orig_i)
                if g is None:
                    continue
                g_reg = str(g.get("weekend_regime") or "")
                if g_reg != reg:
                    if not (reg == "SAT_SUN_XAU_CLOSED"
                            and safe_int(g.get("xau_is_weekend_closed"), 0) == 1):
                        continue
                ah = o.get("actual_herat_log_bps")
                ax = o.get("actual_xau_log_bps")
                ab = o.get("actual_bubble_delta_bps")
                if ah is None or ab is None:
                    continue
                if not (math.isfinite(safe_float(ah, float("nan")))
                        and math.isfinite(safe_float(ab, float("nan")))):
                    continue
                if reg != "SAT_SUN_XAU_CLOSED":
                    if ax is None or not math.isfinite(safe_float(ax, float("nan"))):
                        continue
                fh_v = safe_float(ah)
                fx_v = safe_float(ax) if (ax is not None and reg != "SAT_SUN_XAU_CLOSED") else 0.0
                fb_v = safe_float(ab)
                rh.append(fh_v)
                rx.append(fx_v)
                rb.append(fb_v)
                h_i = safe_int(o.get("horizon_min"), -1)
                ph_p = plook.get((orig_i, h_i, "HERAT"))
                px_p = plook.get((orig_i, h_i, "XAU"))
                pb_p = plook.get((orig_i, h_i, "ABSHODEH"))
                has_res = (
                    ph_p is not None and pb_p is not None
                    and math.isfinite(float(ph_p)) and math.isfinite(float(pb_p))
                    and (reg == "SAT_SUN_XAU_CLOSED" or (px_p is not None and math.isfinite(float(px_p))))
                )
                if has_res:
                    res_h.append(fh_v - float(ph_p))
                    res_x.append((fx_v - float(px_p)) if reg != "SAT_SUN_XAU_CLOSED" else 0.0)
                    res_b.append(fb_v - float(pb_p))
                if h_i in by_h:
                    by_h[h_i][0].append(fh_v)
                    by_h[h_i][1].append(fx_v)
                    by_h[h_i][2].append(fb_v)
                    if has_res:
                        by_h[h_i][3].append(fh_v - float(ph_p))
                        by_h[h_i][4].append((fx_v - float(px_p)) if reg != "SAT_SUN_XAU_CLOSED" else 0.0)
                        by_h[h_i][5].append(fb_v - float(pb_p))

            axes = 2 if reg == "SAT_SUN_XAU_CLOSED" else 3
            fitted = self._fit_cov_block(reg, rh, rx, rb, res_h=res_h, res_x=res_x, res_b=res_b)
            if fitted is not None:
                raw, proj, eig_pair, bh, bx, b0 = fitted
                self.regime_cov_raw[reg] = raw
                self.regime_cov[reg] = proj
                self.regime_min_eig[reg] = eig_pair
                self.beta_herat_to_db[reg] = bh
                self.beta_xau_to_db[reg] = bx
                self.beta_intercept[reg] = b0
                self.n_rows[reg] = {
                    "n": len(rh),
                    "n_res": len(res_h),
                    "active_axes": axes,
                }
            else:
                self._fallback_regime(reg, axes)

            for h_i, (rhh, rxh, rbh, reh, rex, reb) in by_h.items():
                hkey = f"{reg}|h{int(h_i)}"
                hfitted = self._fit_cov_block(reg, rhh, rxh, rbh, res_h=reh, res_x=rex, res_b=reb)
                if hfitted is not None:
                    _raw_h, proj_h, _eig_h, bh_h, bx_h, b0_h = hfitted
                    self.regime_cov_h[hkey] = proj_h
                    self.beta_herat_to_db_h[hkey] = bh_h
                    self.beta_xau_to_db_h[hkey] = bx_h
                    self.beta_intercept_h[hkey] = b0_h

        self._build_audit()
        return self


    @staticmethod
    def _ridge_scalar(x: np.ndarray, y: np.ndarray, lam: float = ABSORPTION_RIDGE) -> float:
        if x.size < 2:
            return 0.0
        xx = float(np.dot(x, x))
        lam_eff = max(float(lam), 0.05 * xx)
        denom = xx + lam_eff
        if denom <= 0.0:
            return 0.0
        return float(np.dot(x, y)) / denom

    @staticmethod
    def _ridge_two(X: np.ndarray, y: np.ndarray, lam: float = ABSORPTION_RIDGE) -> tuple[float, float]:
        if X.shape[0] < 2:
            return 0.0, 0.0
        gram = X.T @ X
        lam_eff = max(float(lam), 0.05 * float(np.trace(gram)) / max(1, X.shape[1]))
        xtx = gram + lam_eff * np.eye(X.shape[1])
        try:
            beta = np.linalg.solve(xtx, X.T @ y)
        except np.linalg.LinAlgError:
            beta = np.linalg.lstsq(xtx, X.T @ y, rcond=None)[0]
        return float(beta[0]), float(beta[1])

    def _fallback_regime(self, reg: str, axes: int) -> None:
        if int(axes) == 2:
            cov = np.array([[25.0, 0.0], [0.0, 16.0]], dtype=np.float64)
            self.beta_herat_to_db[reg] = -0.05
            self.beta_xau_to_db[reg] = 0.0
        else:
            cov = np.diag([25.0, 25.0, 16.0]).astype(np.float64)
            self.beta_herat_to_db[reg] = -0.10
            self.beta_xau_to_db[reg] = -0.10
        self.beta_intercept[reg] = 0.0
        self.regime_cov[reg] = cov
        self.regime_cov_raw[reg] = cov.copy()
        self.regime_min_eig[reg] = (PSD_MIN_EIG, PSD_MIN_EIG)
        self.n_rows[reg] = {"n": 0, "n_res": 0, "active_axes": int(axes)}

    def _build_audit(self) -> None:
        audit: dict[str, Any] = {}
        for reg in WEEKEND_REGIMES:
            cov = self.regime_cov[reg]
            raw = self.regime_cov_raw[reg]
            min_before, min_after = self.regime_min_eig[reg]
            eig_after = np.linalg.eigvalsh(cov)
            corr = None
            if cov.shape[0] >= 2:
                denom = np.sqrt(np.outer(np.diag(cov), np.diag(cov)))
                if np.all(denom > 0):
                    corr = (cov / denom).tolist()
            audit[reg] = {
                "dim": int(cov.shape[0]),
                "n_rows": int(self.n_rows[reg]["n"]),
                "min_eig_raw": float(min_before),
                "min_eig_projected": float(min_after),
                "eigvalues_projected": [float(x) for x in eig_after],
                "psd_ok": bool(min_after >= PSD_MIN_EIG - 1e-12),
                "cov_projected": cov.tolist(),
                "cov_raw": raw.tolist(),
                "corr_projected": corr,
                "beta_herat_to_db": float(self.beta_herat_to_db.get(reg, 0.0)),
                "beta_xau_to_db": float(self.beta_xau_to_db.get(reg, 0.0)),
                "beta_intercept": float(self.beta_intercept.get(reg, 0.0)),
            }
        self.audit = audit

    @staticmethod
    def _blend_cov_with_desk_sigmas(
        cov: np.ndarray, desk_sigmas: Sequence[float]
    ) -> np.ndarray:
        dim = int(cov.shape[0])
        diag = np.maximum(np.diag(cov), PSD_MIN_EIG)
        s_emp = np.sqrt(diag)
        inv_s = np.where(s_emp > 1e-9, 1.0 / s_emp, 0.0)
        corr = cov * np.outer(inv_s, inv_s)
        np.fill_diagonal(corr, 1.0)
        s_blend = np.empty(dim, dtype=np.float64)
        for j in range(dim):
            sd = safe_float(desk_sigmas[j] if j < len(desk_sigmas) else 0.0, 0.0)
            if sd > 0.0:
                s_blend[j] = 0.25 * s_emp[j] + 0.75 * sd
            else:
                s_blend[j] = s_emp[j]
        return np.diag(s_blend) @ corr @ np.diag(s_blend)

    def compose(
        self,
        h: int,
        regime: str,
        xau_closed: int,
        ph: float,
        px: float,
        pa: float,
        fh: int,
        fx: int,
        fa: int,
        sh: float,
        sx: float,
        sa: float,
        bubble_level_bps: float,
        use_herat: float = 1.0,
        use_xau: float = 1.0,
        use_bubble: float = 1.0,
    ) -> dict[str, Any]:
        xau_active = bool(safe_int(xau_closed, 0) == 0 and safe_int(fx, 0) == 1)
        fa_on = bool(safe_int(fa, 0) == 1 and float(use_bubble) > 0.0)
        h_rem = (safe_float(ph) if safe_int(fh, 0) == 1 else 0.0) * float(use_herat)
        x_rem = (safe_float(px) if xau_active else 0.0) * float(use_xau)
        b_rem = (safe_float(pa) if safe_int(fa, 0) == 1 else 0.0) * float(use_bubble)

        is_wknd = str(regime) == "SAT_SUN_XAU_CLOSED" or safe_int(xau_closed, 0) == 1
        eff_reg = "SAT_SUN_XAU_CLOSED" if is_wknd else str(regime)
        hkey = f"{eff_reg}|h{int(h)}" if int(h) > 0 else ""

        if is_wknd:
            cov = self.regime_cov_h.get(hkey) if hkey else None
            if cov is None or cov.shape != (2, 2):
                cov = self.regime_cov.get("SAT_SUN_XAU_CLOSED")
            if cov is None or cov.shape != (2, 2):
                cov = np.array([[25.0, 0.0], [0.0, 16.0]], dtype=np.float64)
            sigma_eff = self._blend_cov_with_desk_sigmas(
                cov, [sh if safe_int(fh, 0) == 1 else 0.0, sa if fa_on else 0.0]
            )
            extra_var = 0.0
            fh_on = safe_int(fh, 0) == 1
            if fa_on:
                w = np.array([1.0 if fh_on else 0.0, 1.0], dtype=np.float64)
                herat_c = h_rem
                bubble_c = b_rem
            else:
                bh = float(self.beta_herat_to_db_h.get(
                    hkey, self.beta_herat_to_db.get("SAT_SUN_XAU_CLOSED", 0.0)
                )) if (use_bubble > 0 and fh_on) else 0.0
                bh = max(min(bh, 0.5), -0.8)
                b0 = float(self.beta_intercept_h.get(
                    hkey, self.beta_intercept.get("SAT_SUN_XAU_CLOSED", 0.0)
                )) if (use_bubble > 0 and fh_on) else 0.0
                w = np.array([1.0 + bh if fh_on else 0.0, 0.0], dtype=np.float64)
                herat_c = (h_rem + bh * h_rem + b0) if fh_on else 0.0
                bubble_c = 0.0
                # Retain missing bubble desk variance instead of zeroing uncertainty
                extra_var += float(max(sigma_eff[1, 1], 0.0))
            if not fh_on:
                extra_var += float(max(sigma_eff[0, 0], 0.0))
            var = max(float(w @ sigma_eff @ w) + extra_var, PSD_MIN_EIG)
            sigma_cov = max(math.sqrt(var), SIGMA_FLOOR_BPS)
            xau_c = 0.0
        else:
            cov = self.regime_cov_h.get(hkey) if hkey else None
            if cov is None or cov.shape != (3, 3):
                cov = self.regime_cov.get(eff_reg)
            if cov is None or cov.shape != (3, 3):
                cov = np.diag([25.0, 25.0, 16.0]).astype(np.float64)
            sigma_eff = self._blend_cov_with_desk_sigmas(
                cov,
                [
                    sh if safe_int(fh, 0) == 1 else 0.0,
                    sx if xau_active else 0.0,
                    sa if fa_on else 0.0,
                ],
            )
            extra_var = 0.0
            fh_on = safe_int(fh, 0) == 1
            if fa_on:
                w = np.array([1.0 if fh_on else 0.0, 1.0 if xau_active else 0.0, 1.0], dtype=np.float64)
                herat_c = h_rem
                xau_c = x_rem
                bubble_c = b_rem
            else:
                bh = float(self.beta_herat_to_db_h.get(
                    hkey, self.beta_herat_to_db.get(eff_reg, 0.0)
                )) if (use_bubble > 0 and fh_on) else 0.0
                bx = float(self.beta_xau_to_db_h.get(
                    hkey, self.beta_xau_to_db.get(eff_reg, 0.0)
                )) if (use_bubble > 0 and xau_active) else 0.0
                b0 = float(self.beta_intercept_h.get(
                    hkey, self.beta_intercept.get(eff_reg, 0.0)
                )) if (use_bubble > 0 and (fh_on or xau_active)) else 0.0
                bh = max(min(bh, 0.5), -0.8)
                bx = max(min(bx, 0.5), -0.8)
                w = np.array([
                    (1.0 + bh) if fh_on else 0.0,
                    (1.0 + bx) if xau_active else 0.0,
                    0.0,
                ], dtype=np.float64)
                herat_c = (h_rem + bh * h_rem) if fh_on else 0.0
                xau_c = (x_rem + bx * x_rem) if xau_active else 0.0
                if b0 != 0.0:
                    if fh_on:
                        herat_c += b0
                    elif xau_active:
                        xau_c += b0
                bubble_c = 0.0
                # Retain missing bubble desk variance
                extra_var += float(max(sigma_eff[2, 2], 0.0))
            if not fh_on:
                extra_var += float(max(sigma_eff[0, 0], 0.0))
            if not xau_active:
                extra_var += float(max(sigma_eff[1, 1], 0.0))
            var = max(float(w @ sigma_eff @ w) + extra_var, PSD_MIN_EIG)
            sigma_cov = max(math.sqrt(var), SIGMA_FLOOR_BPS)
        reconcile_c = 0.0
        total = herat_c + xau_c + bubble_c + reconcile_c
        return {
            "pred_log_bps": float(total),
            "sigma_cov_bps": float(sigma_cov),
            "herat_contrib_bps": float(herat_c),
            "xau_contrib_bps": float(xau_c),
            "bubble_contrib_bps": float(bubble_c),
            "reconcile_contrib_bps": float(reconcile_c),
        }


    def to_state(self) -> dict[str, Any]:
        return {
            "mode": str(self.mode),
            "regime_cov": {k: v.tolist() for k, v in self.regime_cov.items()},
            "regime_cov_raw": {k: v.tolist() for k, v in self.regime_cov_raw.items()},
            "regime_min_eig": {
                k: [float(v[0]), float(v[1])] for k, v in self.regime_min_eig.items()
            },
            "beta_herat_to_db": {k: float(v) for k, v in self.beta_herat_to_db.items()},
            "beta_xau_to_db": {k: float(v) for k, v in self.beta_xau_to_db.items()},
            "beta_intercept": {k: float(v) for k, v in self.beta_intercept.items()},
            "regime_cov_h": {k: v.tolist() for k, v in self.regime_cov_h.items()},
            "beta_herat_to_db_h": {k: float(v) for k, v in self.beta_herat_to_db_h.items()},
            "beta_xau_to_db_h": {k: float(v) for k, v in self.beta_xau_to_db_h.items()},
            "beta_intercept_h": {k: float(v) for k, v in self.beta_intercept_h.items()},
            "n_rows": {k: dict(v) for k, v in self.n_rows.items()},
            "audit": _sanitize_json_obj(self.audit),
        }

    @classmethod
    def from_state(cls, state: Mapping[str, Any] | None) -> "CausalCovarianceEngine":
        obj = cls()
        if not isinstance(state, Mapping):
            return obj
        obj.mode = str(state.get("mode") or "legacy_v33")
        obj.regime_cov = {
            str(k): np.asarray(v, dtype=np.float64)
            for k, v in (state.get("regime_cov") or {}).items()
        }
        obj.regime_cov_raw = {
            str(k): np.asarray(v, dtype=np.float64)
            for k, v in (state.get("regime_cov_raw") or {}).items()
        }
        obj.regime_min_eig = {
            str(k): (float(v[0]), float(v[1]))
            for k, v in (state.get("regime_min_eig") or {}).items()
        }
        obj.beta_herat_to_db = {
            str(k): float(v) for k, v in (state.get("beta_herat_to_db") or {}).items()
        }
        obj.beta_xau_to_db = {
            str(k): float(v) for k, v in (state.get("beta_xau_to_db") or {}).items()
        }
        obj.beta_intercept = {
            str(k): float(v) for k, v in (state.get("beta_intercept") or {}).items()
        }
        obj.regime_cov_h = {
            str(k): np.asarray(v, dtype=np.float64)
            for k, v in (state.get("regime_cov_h") or {}).items()
        }
        obj.beta_herat_to_db_h = {
            str(k): float(v) for k, v in (state.get("beta_herat_to_db_h") or {}).items()
        }
        obj.beta_xau_to_db_h = {
            str(k): float(v) for k, v in (state.get("beta_xau_to_db_h") or {}).items()
        }
        obj.beta_intercept_h = {
            str(k): float(v) for k, v in (state.get("beta_intercept_h") or {}).items()
        }
        obj.n_rows = {
            str(k): {kk: int(vv) for kk, vv in dict(v).items()}
            for k, v in (state.get("n_rows") or {}).items()
        }
        obj.audit = dict(state.get("audit") or {})
        return obj


# ---------------------------------------------------------------------------
# Dynamic exponential-decay causal Desk Scorecard
# ---------------------------------------------------------------------------
class MasterDeskScorecard:
    """Trailing causal desk scorecard from ``master_settled_outcomes``.

    Strictly uses only settled outcome rows whose ``target_epoch < T`` with
    trailing exponential-decay weights ``exp(-(T - t) / 14d)``.
    """

    def __init__(self, records: Mapping[str, Sequence[tuple[Any, ...]]] | None = None) -> None:
        self._arrs: dict[str, dict[str, np.ndarray]] = {}
        recs_in = records or {}
        for desk in DESKS:
            recs = sorted(list(recs_in.get(desk, [])), key=lambda r: int(r[0]))
            self._arrs[desk] = self._compile_arrays(recs)

    @staticmethod
    def _compile_arrays(recs: Sequence[tuple[Any, ...]]) -> dict[str, np.ndarray]:
        ts_all = np.array([int(r[0]) for r in recs], dtype=np.int64)
        pred_recs = [r for r in recs if r[4] is not None]
        if not pred_recs:
            z = np.zeros(0, dtype=np.float64)
            return {
                "ts_all": ts_all,
                "ts_p": np.zeros(0, dtype=np.int64),
                "abs_err": z,
                "abs_act": z,
                "err": z,
                "hit": z,
                "nz_mask": z,
                "covhit": z,
            }
        ts_p = np.array([int(r[0]) for r in pred_recs], dtype=np.int64)
        act_p = np.array([safe_float(r[3]) for r in pred_recs], dtype=np.float64)
        pred_p = np.array([safe_float(r[4]) for r in pred_recs], dtype=np.float64)
        err = pred_p - act_p
        abs_err = np.abs(err)
        abs_act = np.abs(act_p)
        nz_mask = (np.abs(act_p) > 1e-9).astype(np.float64)
        hit = ((np.sign(pred_p) == np.sign(act_p)) & (np.abs(act_p) > 1e-9)).astype(np.float64)
        covhit = (abs_err <= np.maximum(abs_act, 10.0)).astype(np.float64)
        return {
            "ts_all": ts_all,
            "ts_p": ts_p,
            "abs_err": abs_err,
            "abs_act": abs_act,
            "err": err,
            "hit": hit,
            "nz_mask": nz_mask,
            "covhit": covhit,
        }

    @staticmethod
    def _outcome_act(desk: str, o: Mapping[str, Any]) -> float | None:
        if desk == "HERAT":
            v = o.get("actual_herat_log_bps")
        elif desk == "XAU":
            v = o.get("actual_xau_log_bps")
        else:
            v = o.get("actual_bubble_delta_bps")
        if v is None:
            return None
        fv = safe_float(v, float("nan"))
        return fv if math.isfinite(fv) else None

    @classmethod
    def from_rows(
        cls,
        outcome_rows: Sequence[Mapping[str, Any]],
        relay_lookup: Mapping[tuple[int, int, str], float] | None = None,
    ) -> "MasterDeskScorecard":
        lookup = relay_lookup or {}
        records: dict[str, list[tuple[Any, ...]]] = {d: [] for d in DESKS}
        for o in outcome_rows:
            if "is_bubble_valid" in o and safe_int(o.get("is_bubble_valid"), 0) != 1:
                continue
            tgt = o.get("target_epoch")
            if tgt is None:
                continue
            tgt_i = safe_int(tgt, -1)
            if tgt_i < 0:
                continue
            origin = safe_int(o.get("origin_epoch"), -1)
            if origin < 0:
                continue
            h = safe_int(o.get("horizon_min"), -1)
            if h not in contracts.HORIZONS_MINUTES:
                continue
            for desk in DESKS:
                act = cls._outcome_act(desk, o)
                if act is None:
                    continue
                pred = lookup.get((origin, h, desk))
                if desk == "XAU" and _is_xau_closed(origin) == 1:
                    continue
                pred_v = safe_float(pred, float("nan")) if pred is not None else None
                if pred_v is not None and not math.isfinite(pred_v):
                    pred_v = None
                records[desk].append((tgt_i, origin, h, float(act), pred_v))
        return cls(records)


    @classmethod
    def from_conn(
        cls,
        conn: sqlite3.Connection | None,
        T: int | None = None,
        relay_lookup: Mapping[tuple[int, int, str], float] | None = None,
    ) -> "MasterDeskScorecard":
        if conn is None:
            return cls()
        cols = (
            "origin_epoch", "horizon_min", "target_epoch", "actual_herat_log_bps",
            "actual_xau_log_bps", "actual_bubble_delta_bps", "is_bubble_valid", "is_price_valid",
        )
        cutoff_60d = int(T) - 60 * 86400 if T is not None else None
        if T is not None:
            rows = []
            try:
                rows = conn.execute(
                    "SELECT origin_epoch, horizon_min, target_epoch, actual_herat_log_bps, "
                    "actual_xau_log_bps, actual_bubble_delta_bps, is_bubble_valid, is_price_valid "
                    "FROM master_settled_outcomes WHERE is_bubble_valid = 1 "
                    "AND target_epoch IS NOT NULL AND target_epoch >= ? AND target_epoch < ? "
                    "ORDER BY target_epoch ASC",
                    (cutoff_60d, int(T)),
                ).fetchall()
            except sqlite3.Error:
                rows = []
            if len(rows) < 20:
                try:
                    rows = conn.execute(
                        "SELECT origin_epoch, horizon_min, target_epoch, actual_herat_log_bps, "
                        "actual_xau_log_bps, actual_bubble_delta_bps, is_bubble_valid, is_price_valid "
                        "FROM master_settled_outcomes WHERE is_bubble_valid = 1 "
                        "AND target_epoch IS NOT NULL AND target_epoch < ? "
                        "ORDER BY target_epoch ASC",
                        (int(T),),
                    ).fetchall()
                    cutoff_60d = None
                except sqlite3.Error:
                    return cls()
        else:
            try:
                rows = conn.execute(
                    "SELECT origin_epoch, horizon_min, target_epoch, actual_herat_log_bps, "
                    "actual_xau_log_bps, actual_bubble_delta_bps, is_bubble_valid, is_price_valid "
                    "FROM master_settled_outcomes WHERE is_bubble_valid = 1 "
                    "ORDER BY target_epoch ASC"
                ).fetchall()
            except sqlite3.Error:
                return cls()
        outcome_rows: list[dict[str, Any]] = []
        for r in rows:
            if isinstance(r, sqlite3.Row):
                outcome_rows.append({k: r[k] for k in r.keys()})
            else:
                outcome_rows.append(dict(zip(cols, r)))
        if relay_lookup is None:
            relay_lookup = {}
            tier_prio: dict[tuple[int, int, str], int] = {}
            try:
                if T is not None and cutoff_60d is not None:
                    rrows = conn.execute(
                        "SELECT master_origin_epoch, horizon_min, desk_key, tier, pred_log_bps, is_weekend_closed "
                        "FROM desk_relay_signals WHERE tier IN ('B0_NUMERIC', 'DESK_HEAD_LIVE') "
                        "AND is_fresh = 1 AND master_origin_epoch >= ? AND master_origin_epoch <= ?",
                        (int(cutoff_60d) - 86400, int(T)),
                    ).fetchall()
                elif T is not None:
                    rrows = conn.execute(
                        "SELECT master_origin_epoch, horizon_min, desk_key, tier, pred_log_bps, is_weekend_closed "
                        "FROM desk_relay_signals WHERE tier IN ('B0_NUMERIC', 'DESK_HEAD_LIVE') "
                        "AND is_fresh = 1 AND master_origin_epoch <= ?",
                        (int(T),),
                    ).fetchall()
                else:
                    rrows = conn.execute(
                        "SELECT master_origin_epoch, horizon_min, desk_key, tier, pred_log_bps, is_weekend_closed "
                        "FROM desk_relay_signals WHERE tier IN ('B0_NUMERIC', 'DESK_HEAD_LIVE') "
                        "AND is_fresh = 1"
                    ).fetchall()
            except sqlite3.Error:
                rrows = []
            for rr in rrows:
                try:
                    if isinstance(rr, sqlite3.Row):
                        o_ = int(rr["master_origin_epoch"])
                        h_ = int(rr["horizon_min"])
                        d_ = str(rr["desk_key"]).upper()
                        t_ = str(rr["tier"] or "B0_NUMERIC")
                        p_ = float(rr["pred_log_bps"])
                        wc_ = safe_int(rr["is_weekend_closed"], 0)
                    else:
                        o_, h_, d_, t_, p_ = int(rr[0]), int(rr[1]), str(rr[2]).upper(), str(rr[3] or "B0_NUMERIC"), float(rr[4])
                        wc_ = safe_int(rr[5], 0) if len(rr) > 5 else 0
                    if d_ == "XAU" and wc_ == 1:
                        continue
                    # Anchor strictly on B0_NUMERIC over DESK_HEAD_LIVE
                    prio = 1 if t_ == "B0_NUMERIC" else 0
                    key = (o_, h_, d_)
                    if prio >= tier_prio.get(key, -1):
                        tier_prio[key] = prio
                        relay_lookup[key] = p_
                except (TypeError, ValueError):
                    continue
        return cls.from_rows(outcome_rows, relay_lookup)

    @staticmethod
    def empty_score(T: int = 0) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for desk in DESKS:
            out[desk] = {
                "n": 0,
                "n_pred": 0,
                "mae_bps": 0.0,
                "dir_hit": 0.5,
                "cov_hit": 0.0,
                "bias_bps": 0.0,
                "weight": 1.0 / 3.0,
            }
        out["_meta"] = {"T": int(T)}
        return out

    def score_at(self, T: int) -> dict[str, Any]:
        T_i = int(T)
        out: dict[str, Any] = {}
        for desk in DESKS:
            arr = self._arrs.get(desk) or {}
            ts_all = arr.get("ts_all", np.zeros(0, dtype=np.int64))
            ts_p = arr.get("ts_p", np.zeros(0, dtype=np.int64))
            n_all = int(np.searchsorted(ts_all, T_i, side="left")) if ts_all.size else 0
            k_p = int(np.searchsorted(ts_p, T_i, side="left")) if ts_p.size else 0
            mae = 25.0
            mean_abs_act = 25.0
            bias = 0.0
            dir_hit = 0.5
            cov_hit = 0.0
            if k_p > 0:
                ts_p_hi = ts_p[:k_p]
                lo_p = int(np.searchsorted(ts_p_hi, T_i - int(60 * 86400), side="left"))
                if k_p - lo_p > 0:
                    dts = (float(T_i) - ts_p_hi[lo_p:k_p].astype(np.float64)) / SCORECARD_TAU_SEC
                    w_vec = np.exp(-np.clip(dts, 0.0, 50.0))
                    wsum = float(np.sum(w_vec))
                    if math.isfinite(wsum) and wsum > 1e-12:
                        mae = float(np.sum(w_vec * arr["abs_err"][lo_p:k_p]) / wsum)
                        mean_abs_act = float(np.sum(w_vec * arr["abs_act"][lo_p:k_p]) / wsum)
                        bias = float(np.sum(w_vec * arr["err"][lo_p:k_p]) / wsum)
                        nz_w = float(np.sum(w_vec * arr["nz_mask"][lo_p:k_p]))
                        hit_w = float(np.sum(w_vec * arr["hit"][lo_p:k_p]))
                        dir_hit = float(
                            (hit_w + SCORECARD_PRIOR_WEIGHT * 0.5)
                            / (nz_w + SCORECARD_PRIOR_WEIGHT)
                        )
                        cov_hit = float(np.sum(w_vec * arr["covhit"][lo_p:k_p]) / wsum)
            # Vol-normalized MAE ratio so lower-vol XAU doesn't dominate higher-vol desks
            mae_ratio = mae / max(mean_abs_act, 10.0)
            raw_w = 1.0 / (1.0 + mae_ratio) * max(dir_hit, 0.01)
            n_win = max(0, k_p - lo_p) if k_p > 0 else 0
            out[desk] = {
                "n": n_all,
                "n_pred": k_p,
                "n_pred_window": n_win,
                "mae_bps": float(mae),
                "dir_hit": float(dir_hit),
                "cov_hit": float(cov_hit),
                "bias_bps": float(bias),
                "weight": float(raw_w),
            }
        tot_w = sum(out[d]["weight"] for d in DESKS) or 1.0
        for desk in DESKS:
            out[desk]["weight"] = float(out[desk]["weight"] / tot_w)
        out["_meta"] = {"T": T_i}
        return out


# ---------------------------------------------------------------------------
# Platt scaling (pure numpy, deterministic)
# ---------------------------------------------------------------------------
class PlattCalibrator:
    """1-D logistic Platt scaling fitted on chronological calibration rows."""

    def __init__(self) -> None:
        self.a = 1.0
        self.b = 0.0
        self.const: float | None = None
        self.n_fit = 0

    def fit(
        self,
        x: Any,
        y: Any,
        sample_weight: Any | None = None,
    ) -> "PlattCalibrator":
        xa = np.asarray(x, dtype=np.float64).reshape(-1)
        ya = np.asarray(y, dtype=np.float64).reshape(-1)
        n = min(xa.size, ya.size)
        xa, ya = xa[:n], ya[:n]
        if sample_weight is None:
            sw = np.ones_like(xa)
        else:
            sw = np.asarray(sample_weight, dtype=np.float64).reshape(-1)
            if sw.size < n:
                sw = np.ones_like(xa)
            else:
                sw = sw[:n]
        ok = np.isfinite(xa) & np.isfinite(ya) & np.isfinite(sw)
        xa, ya, sw = xa[ok], ya[ok], sw[ok]
        self.n_fit = int(xa.size)
        if xa.size == 0:
            self.const = 0.5
            return self
        if np.all(ya == ya[0]):
            self.const = float(clip(float(ya[0]), 1e-4, 1.0 - 1e-4))
            return self
        sd = float(np.std(xa))
        if not math.isfinite(sd) or sd < 1e-12:
            self.const = float(clip(float(np.mean(ya)), 1e-4, 1.0 - 1e-4))
            return self
        mu = float(np.mean(xa))
        xs = (xa - mu) / sd
        # Target smoothing prevents logit blow-up on small/separable calibration slices.
        n_f = float(xa.size)
        yb = (np.clip(ya, 0.0, 1.0) * n_f + 0.5) / (n_f + 1.0)
        wb = np.where(np.isfinite(sw) & (sw > 0.0), sw, 0.0)
        wsum = float(np.sum(wb))
        if not math.isfinite(wsum) or wsum <= 0.0:
            wb = np.ones_like(yb)
            wsum = float(np.sum(wb))
        wb = wb / wsum
        l2_pen = 0.05
        # Penalize in original logit space: (c0/sd - 1)^2 + (c1 - c0*mu/sd)^2 so shrinkage targets identity (a=1, b=0).
        inv_sd = 1.0 / sd
        inv_sd2 = inv_sd * inv_sd
        r_mu = mu * inv_sd
        def _obj(c0_: float, c1_: float) -> float:
            z_ = np.clip(c0_ * xs + c1_, -50.0, 50.0)
            a_err = c0_ * inv_sd - 1.0
            b_orig = c1_ - c0_ * r_mu
            nll = float(np.sum(wb * (np.logaddexp(0.0, z_) - yb * z_)))
            return nll + 0.5 * l2_pen * (a_err * a_err + b_orig * b_orig)
        c0_lo = max(1e-3, 0.05 * sd)
        c0_hi = max(c0_lo + 0.1, 5.0 * sd)
        c0 = float(clip(sd, c0_lo, c0_hi))
        c1 = float(c0 * r_mu)
        cur_loss = _obj(c0, c1)
        for _ in range(30):
            z = np.clip(c0 * xs + c1, -50.0, 50.0)
            p = 1.0 / (1.0 + np.exp(-z))
            a_err = c0 * inv_sd - 1.0
            b_orig = c1 - c0 * r_mu
            g0 = float(np.sum(wb * (p - yb) * xs)) + l2_pen * (inv_sd * a_err - r_mu * b_orig)
            g1 = float(np.sum(wb * (p - yb))) + l2_pen * b_orig
            w_h = wb * p * (1.0 - p)
            h00 = float(np.sum(w_h * xs * xs)) + l2_pen * (inv_sd2 + r_mu * r_mu) + 1e-5
            h11 = float(np.sum(w_h)) + l2_pen + 1e-5
            h01 = float(np.sum(w_h * xs)) - l2_pen * r_mu
            det = h00 * h11 - h01 * h01
            if not math.isfinite(det) or abs(det) < 1e-12:
                break
            d0 = (h11 * g0 - h01 * g1) / det
            d1 = (-h01 * g0 + h00 * g1) / det
            step = 1.0
            max_step = max(abs(d0), abs(d1), 1e-12)
            if max_step > 2.0:
                step = 2.0 / max_step
            accepted = False
            n0, n1 = c0, c1
            for _ls in range(8):
                cand0 = float(clip(c0 - step * d0, c0_lo, c0_hi))
                b_cand = float(clip((c1 - step * d1) - cand0 * r_mu, -3.0, 3.0))
                cand1 = float(cand0 * r_mu + b_cand)
                cand_loss = _obj(cand0, cand1)
                if math.isfinite(cand_loss) and cand_loss <= cur_loss + 1e-12:
                    n0, n1, cur_loss = cand0, cand1, cand_loss
                    accepted = True
                    break
                step *= 0.5
            if not accepted or abs(n0 - c0) + abs(n1 - c1) < 1e-9:
                c0, c1 = n0, n1
                break
            c0, c1 = n0, n1
        self.a = float(c0 / sd)
        self.b = float(c1 - c0 * mu / sd)
        self.const = None
        return self

    def predict(self, x: Any) -> np.ndarray:
        xa = np.asarray(x, dtype=np.float64)
        if self.const is not None:
            return np.full(xa.shape, float(self.const), dtype=np.float64)
        z = np.clip(self.a * xa + self.b, -50.0, 50.0)
        return 1.0 / (1.0 + np.exp(-z))

    def to_state(self) -> dict[str, Any]:
        return {
            "a": float(self.a),
            "b": float(self.b),
            "const": None if self.const is None else float(self.const),
            "n_fit": int(self.n_fit),
        }

    @classmethod
    def from_state(cls, state: Mapping[str, Any] | None) -> "PlattCalibrator":
        obj = cls()
        if not isinstance(state, Mapping):
            return obj
        obj.a = safe_float(state.get("a"), 1.0)
        obj.b = safe_float(state.get("b"), 0.0)
        c = state.get("const")
        obj.const = None if c is None else safe_float(c, 0.5)
        obj.n_fit = safe_int(state.get("n_fit"), 0)
        return obj


# ---------------------------------------------------------------------------
# Lazy PyTorch C4 ResMLP (CPU deterministic; state serialized as lists)
# ---------------------------------------------------------------------------
_TORCH_CLASSES: dict[str, Any] = {}


def _get_torch() -> tuple[Any, Any, Any]:
    try:
        import torch  # type: ignore
        import torch.nn as nn  # type: ignore
        import torch.nn.functional as F  # type: ignore
        return torch, nn, F
    except Exception:
        return None, None, None


def _ensure_resmlp_classes() -> tuple[Any, Any, Any, Any]:
    if "ResMLPNet" in _TORCH_CLASSES:
        c = _TORCH_CLASSES
        return c["torch"], c["F"], c["ResMLPNet"], c["_ResBlock"]
    torch, nn, F = _get_torch()
    if torch is None:
        return None, None, None, None

    class _ResBlock(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.l1 = nn.Linear(64, 64)
            self.ln = nn.LayerNorm(64)
            self.d1 = nn.Dropout(0.30)
            self.l2 = nn.Linear(64, 64)
            self.d2 = nn.Dropout(0.30)

        def forward(self, x: Any) -> Any:
            h = self.ln(self.l1(x))
            h = F.silu(h)
            h = self.d1(h)
            h = self.l2(h)
            h = self.d2(h)
            return x + h

    class ResMLPNet(nn.Module):
        def __init__(self, d_in: int) -> None:
            super().__init__()
            self.inp = nn.Linear(int(d_in), 64)
            self.ln0 = nn.LayerNorm(64)
            self.blocks = nn.ModuleList([_ResBlock(), _ResBlock()])
            self.head = nn.Linear(64, 1)

        def forward(self, x: Any) -> Any:
            h = F.silu(self.ln0(self.inp(x)))
            for blk in self.blocks:
                h = blk(h)
            return self.head(h).squeeze(-1)

    _TORCH_CLASSES.update(
        {"torch": torch, "nn": nn, "F": F, "ResMLPNet": ResMLPNet, "_ResBlock": _ResBlock}
    )
    return torch, F, ResMLPNet, _ResBlock


def _model_state_to_lists(model: Any) -> dict[str, Any]:
    state: dict[str, Any] = {}
    for k, v in model.state_dict().items():
        if hasattr(v, "detach"):
            arr = v.detach().cpu().numpy()
            state[str(k)] = {
                "shape": [int(x) for x in arr.shape],
                "data": arr.astype(np.float64).reshape(-1).tolist(),
            }
    return state


def _model_from_state_lists(state_dict: Mapping[str, Any], d_in: int) -> Any:
    torch, _F, ResMLPNet, _B = _ensure_resmlp_classes()
    if torch is None or ResMLPNet is None:
        return None
    model = ResMLPNet(int(d_in))
    sd: dict[str, Any] = {}
    for k, item in state_dict.items():
        if isinstance(item, Mapping) and "data" in item:
            arr = np.asarray(item["data"], dtype=np.float64)
            shape = item.get("shape") or list(arr.shape)
            sd[str(k)] = torch.tensor(
                arr.reshape([int(x) for x in shape]), dtype=torch.float32
            )
        elif hasattr(item, "detach"):
            sd[str(k)] = item.detach().cpu().to(torch.float32)
        else:
            sd[str(k)] = torch.tensor(item, dtype=torch.float32)
    model.load_state_dict(sd, strict=True)
    model.eval()
    return model


def _balanced_weights(y: np.ndarray, w: np.ndarray) -> np.ndarray:
    yy = np.asarray(y, dtype=np.float64).reshape(-1)
    ww = np.asarray(w, dtype=np.float64).reshape(-1)
    n = min(yy.size, ww.size)
    yy, ww = yy[:n], ww[:n]
    if n == 0:
        return ww
    ww = np.where(np.isfinite(ww) & (ww > 0), ww, 1.0)
    pos = yy >= 0.5
    n_pos = int(np.sum(pos))
    n_neg = n - n_pos
    if n_pos == 0 or n_neg == 0:
        out = ww.copy()
    else:
        cw = np.where(pos, float(n) / (2.0 * n_pos), float(n) / (2.0 * n_neg))
        out = ww * cw
    mean = float(np.mean(out)) if out.size else 1.0
    if mean > 0:
        out = out / mean
    return out.astype(np.float64)


def _train_c4_resmlp(
    Xtr: np.ndarray,
    ytr: np.ndarray,
    wtr: np.ndarray,
    Xval: np.ndarray | None,
    yval: np.ndarray | None,
    wval: np.ndarray | None,
    *,
    epochs: int = 14,
    seed: int = 42,
    batch_size: int = 512,
    patience: int = 4,
) -> tuple[Any | None, dict[str, Any]]:
    torch, F, ResMLPNet, _B = _ensure_resmlp_classes()
    if torch is None or ResMLPNet is None:
        return None, {"trained": False, "reason": "torch_unavailable"}
    Xt = np.ascontiguousarray(Xtr, dtype=np.float32)
    yt = np.asarray(ytr, dtype=np.float32).reshape(-1)
    wt = np.asarray(wtr, dtype=np.float32).reshape(-1)
    n = int(yt.size)
    if n < 8 or int(np.unique(yt).size) < 2:
        return None, {"trained": False, "reason": "insufficient_rows_or_classes", "n": n}
    torch.manual_seed(int(seed))
    rng = np.random.default_rng(int(seed))
    model = ResMLPNet(int(Xt.shape[1]))
    opt = torch.optim.AdamW(model.parameters(), lr=1e-3, weight_decay=1e-2)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(1, int(epochs)))
    eff_bs = min(256, max(32, n // 8), int(batch_size))
    Xtr_t = torch.from_numpy(Xt)
    ytr_t = torch.from_numpy(yt)
    wtr_t = torch.from_numpy(wt)
    has_val = bool(
        Xval is not None and yval is not None and len(yval) > 0
        and np.isfinite(yval).all()
    )
    if has_val:
        Xval_t = torch.from_numpy(np.ascontiguousarray(Xval, dtype=np.float32))
        yval_t = torch.from_numpy(np.asarray(yval, dtype=np.float32).reshape(-1))
        wval_t = torch.from_numpy(np.asarray(wval, dtype=np.float32).reshape(-1))
    best_state: dict[str, Any] | None = None
    best_val = float("inf")
    best_epoch = 0
    bad = 0
    ep = 0
    min_ep = min(4, int(epochs))
    for ep in range(1, int(epochs) + 1):
        model.train()
        perm = rng.permutation(n)
        for start in range(0, n, eff_bs):
            idx = torch.from_numpy(perm[start:start + eff_bs].astype(np.int64))
            opt.zero_grad()
            z = model(Xtr_t[idx])
            bce = F.binary_cross_entropy_with_logits(z, ytr_t[idx], reduction="none")
            pt = torch.exp(-bce)
            loss = (((1.0 - pt) ** 1.5) * bce * wtr_t[idx]).mean()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
        scheduler.step()
        if has_val:
            model.eval()
            with torch.no_grad():
                zv = model(Xval_t)
                vloss = float(
                    (F.binary_cross_entropy_with_logits(
                        zv, yval_t, reduction="none") * wval_t).mean().item()
                )
            if ep >= 2:
                if vloss < best_val - 1e-6:
                    best_val = vloss
                    best_epoch = ep
                    bad = 0
                    best_state = {
                        k: v.detach().clone() for k, v in model.state_dict().items()
                    }
                else:
                    bad += 1
                    if ep >= min_ep and bad >= int(patience):
                        break
        else:
            best_epoch = ep
    if has_val and best_state is not None:
        model.load_state_dict(best_state)
    model.eval()
    info = {
        "trained": True,
        "best_epoch": int(best_epoch or ep),
        "epochs_run": int(ep),
        "n_train": int(n),
        "val_loss": float(best_val) if math.isfinite(best_val) else None,
    }
    return model, info


def _predict_c4_logits(model: Any, X: np.ndarray) -> np.ndarray:
    torch, _F, _M, _B = _ensure_resmlp_classes()
    if torch is None or model is None:
        return np.zeros(len(X), dtype=np.float64)
    Xa = np.asarray(X, dtype=np.float32)
    model.eval()
    with torch.no_grad():
        z = model(torch.from_numpy(np.ascontiguousarray(Xa)))
        return z.detach().cpu().numpy().astype(np.float64).reshape(-1)


# ---------------------------------------------------------------------------
# Causal cross-desk directional feature layout
# ---------------------------------------------------------------------------
def _build_directional_layout() -> tuple[list[str], dict[str, int], list[int]]:
    names: list[str] = []

    def add(name: str) -> None:
        names.append(name)

    for desk in DESKS:
        slug = DESK_SLUGS[desk]
        for suffix in ("is_fresh", "pred_log", "sigma", "snr", "confidence"):
            add(f"b0_{slug}_{suffix}")
    for nm in (
        "parity_b0_sum", "total_b0_sum", "b0_avail", "m2_pred", "m2_sigma",
        "m2_snr", "b0_dispersion", "b0_consensus",
    ):
        add(nm)
    for desk in DESKS:
        slug = DESK_SLUGS[desk]
        for suffix in ("pod_mean_pred", "pod_mean_sigma", "pod_fresh_frac", "pod3_news_active"):
            add(f"{slug}_{suffix}")
    for desk in DESKS:
        slug = DESK_SLUGS[desk]
        for suffix in ("mh_mean_pred", "mh_slope", "mh_agreement"):
            add(f"{slug}_{suffix}")
    for nm in (
        "herat_absh_agree", "parity_vs_bubble_agree", "three_desk_unanimous",
        "news_any_active",
    ):
        add(nm)
    for asset in ASSETS:
        for _delta, lab in LOOKBACKS:
            add(f"ret_{asset}_{lab}")
    for _delta, lab in LOOKBACKS:
        add(f"dbubble_{lab}")
    for nm in ("bubble_level_bps", "bubble_z_24h", "bubble_z_72h", "bubble_z_168h", "parity_valid"):
        add(nm)
    for asset in ASSETS:
        for _win, lab in RV_WINDOWS:
            add(f"rv_{asset}_{lab}")
    for nm in ("time_sin", "time_cos", "weekday_sin", "weekday_cos", "xau_is_weekend_closed"):
        add(nm)
    for sess in SESSION_PHASES:
        add(f"session_{sess}")
    for reg in WEEKEND_REGIMES:
        add(f"regime_{reg}")
    for desk in DESKS:
        slug = DESK_SLUGS[desk]
        for suffix in ("hit", "mae", "weight"):
            add(f"sc_{slug}_{suffix}")
    for h in contracts.HORIZONS_MINUTES:
        add(f"h_{int(h)}")
    add("log_h")
    index = {name: i for i, name in enumerate(names)}
    _xau_exempt = {"xau_is_weekend_closed", "regime_SAT_SUN_XAU_CLOSED"}
    xau_idx = [
        i for i, name in enumerate(names)
        if "xau" in name.lower() and name not in _xau_exempt
    ]
    return names, index, xau_idx


FEATURE_NAMES, FEATURE_INDEX, XAU_FEATURE_INDICES = _build_directional_layout()
N_DIRECTIONAL_FEATURES = len(FEATURE_NAMES)


def _log_ratio_bps(p_now: Any, p_then: Any) -> float:
    a = safe_float(p_now, 0.0)
    b = safe_float(p_then, 0.0)
    if a <= 0.0 or b <= 0.0:
        return 0.0
    r = 10000.0 * math.log(a / b)
    return float(r) if math.isfinite(r) else 0.0


class _MarketHistory:
    """Causal market-state feature engine over sorted master grid rows."""

    def __init__(self, rows: Sequence[Mapping[str, Any]]) -> None:
        seen: dict[int, dict[str, Any]] = {}
        for raw in rows:
            if not isinstance(raw, Mapping):
                continue
            try:
                T = int(raw.get("origin_epoch"))
            except (TypeError, ValueError):
                continue
            if T <= 0:
                continue
            d = dict(raw)
            d["origin_epoch"] = T
            seen[T] = d
        clean = [seen[k] for k in sorted(seen)]
        self.rows = clean
        self.origins = np.asarray([int(r["origin_epoch"]) for r in clean], dtype=np.int64)
        self.origin_to_idx = {int(t): i for i, t in enumerate(self.origins)}
        n = len(clean)
        self.spot_absh = np.asarray(
            [safe_float(r.get("spot_abshodeh_toman", r.get("spot_price_toman")), 0.0) for r in clean],
            dtype=np.float64,
        )
        self.spot_herat = np.asarray(
            [safe_float(r.get("spot_herat_toman", r.get("herat_toman")), 0.0) for r in clean],
            dtype=np.float64,
        )
        self.spot_xau = np.asarray(
            [safe_float(r.get("spot_xau_usd", r.get("xau_usd")), 0.0) for r in clean],
            dtype=np.float64,
        )
        self.parity = np.asarray(
            [safe_float(r.get("parity_toman"), 0.0) for r in clean], dtype=np.float64
        )
        self.bubble = np.asarray(
            [safe_float(r.get("bubble_level_bps"), 0.0) for r in clean], dtype=np.float64
        )
        self.parity_valid = np.asarray(
            [safe_int(r.get("parity_valid"), 0) for r in clean], dtype=np.int64
        )
        self.xau_closed = np.asarray(
            [safe_int(r.get("xau_is_weekend_closed"), 0) for r in clean], dtype=np.int64
        )
        self.hour = np.asarray([safe_int(r.get("tehran_hour"), 0) for r in clean], dtype=np.int64)
        self.minute = np.asarray([safe_int(r.get("tehran_minute"), 0) for r in clean], dtype=np.int64)
        self.weekday = np.asarray(
            [safe_int(r.get("jalali_weekday"), 0) for r in clean], dtype=np.int64
        )
        self.sessions = [str(r.get("session_phase") or "OFF_HOURS") for r in clean]
        self.regimes = [str(r.get("weekend_regime") or "WEEKDAY_ALL_OPEN") for r in clean]
        bub = np.where(np.isfinite(self.bubble), self.bubble, 0.0)
        self.pref_bub = np.concatenate([[0.0], np.cumsum(bub)])
        self.pref_bub_sq = np.concatenate([[0.0], np.cumsum(bub * bub)])
        prices = {"abshodeh": self.spot_absh, "herat": self.spot_herat, "xau": self.spot_xau}
        self.pref_r2: dict[str, np.ndarray] = {}
        for asset, arr in prices.items():
            pref = np.zeros(n + 1, dtype=np.float64)
            for i in range(n):
                r2 = 0.0
                if i > 0:
                    ok = arr[i] > 0.0 and arr[i - 1] > 0.0
                    if asset == "xau" and (
                        self.xau_closed[i] == 1 or self.xau_closed[i - 1] == 1
                    ):
                        ok = False
                    if ok:
                        r = 10000.0 * math.log(float(arr[i]) / float(arr[i - 1]))
                        if math.isfinite(r):
                            r2 = r * r
                pref[i + 1] = pref[i] + r2
            self.pref_r2[asset] = pref

    @classmethod
    def for_prediction(
        cls, history_rows: Sequence[Mapping[str, Any]], current_row: Mapping[str, Any]
    ) -> "_MarketHistory":
        T = safe_int(current_row.get("origin_epoch"), 0)
        kept: list[dict[str, Any]] = []
        for r in history_rows:
            if not isinstance(r, Mapping):
                continue
            try:
                o = int(r.get("origin_epoch"))
            except (TypeError, ValueError):
                continue
            if o <= T and o != T:
                kept.append(dict(r))
        kept.append(dict(current_row))
        kept.sort(key=lambda r: int(r["origin_epoch"]))
        return cls(kept)


    def features_at(self, i: int) -> dict[str, float]:
        n = len(self.origins)
        if i < 0 or i >= n:
            return {}
        T = int(self.origins[i])
        xc_i = int(self.xau_closed[i])
        out: dict[str, float] = {}
        for delta, lab in LOOKBACKS:
            j = int(np.searchsorted(self.origins, T - delta, side="right")) - 1
            valid = j >= 0 and int(self.origins[j]) >= T - 2 * delta
            r_ab = r_he = r_xa = r_pa = db = 0.0
            if valid:
                r_ab = _log_ratio_bps(self.spot_absh[i], self.spot_absh[j])
                r_he = _log_ratio_bps(self.spot_herat[i], self.spot_herat[j])
                if xc_i == 0 and int(self.xau_closed[j]) == 0:
                    r_xa = _log_ratio_bps(self.spot_xau[i], self.spot_xau[j])
                if int(self.parity_valid[i]) == 1 and int(self.parity_valid[j]) == 1:
                    r_pa = _log_ratio_bps(self.parity[i], self.parity[j])
                db = safe_float(self.bubble[i]) - safe_float(self.bubble[j])
            out[f"ret_abshodeh_{lab}"] = r_ab
            out[f"ret_herat_{lab}"] = r_he
            out[f"ret_xau_{lab}"] = r_xa
            out[f"ret_parity_{lab}"] = r_pa
            out[f"dbubble_{lab}"] = db
        bub_i = safe_float(self.bubble[i], 0.0)
        out["bubble_level_bps"] = bub_i
        hi = i + 1
        for win, lab in BUBBLE_Z_WINDOWS:
            lo = int(np.searchsorted(self.origins, T - win, side="left"))
            cnt = hi - lo
            z = 0.0
            if cnt >= 2:
                s = float(self.pref_bub[hi] - self.pref_bub[lo])
                s2 = float(self.pref_bub_sq[hi] - self.pref_bub_sq[lo])
                mean = s / float(cnt)
                var = max(0.0, s2 / float(cnt) - mean * mean)
                std = math.sqrt(var)
                if std < BUBBLE_Z_MIN_STD:
                    std = BUBBLE_Z_MIN_STD
                z = (bub_i - mean) / std
            out[f"bubble_z_{lab}"] = z
        out["parity_valid"] = float(int(self.parity_valid[i]))
        for win, lab in RV_WINDOWS:
            lo = int(np.searchsorted(self.origins, T - win, side="left"))
            lo_r2 = min(hi, lo + 1)
            for asset in ASSETS:
                ss = float(self.pref_r2[asset][hi] - self.pref_r2[asset][lo_r2])
                rv = math.sqrt(max(0.0, ss))
                if asset == "xau" and xc_i == 1:
                    rv = 0.0
                out[f"rv_{asset}_{lab}"] = rv
        sec_of_day = int(self.hour[i]) * 3600 + int(self.minute[i]) * 60
        ang_t = 2.0 * math.pi * float(sec_of_day) / 86400.0
        out["time_sin"] = math.sin(ang_t)
        out["time_cos"] = math.cos(ang_t)
        wd = int(self.weekday[i])
        ang_wd = 2.0 * math.pi * float(wd) / 7.0
        out["weekday_sin"] = math.sin(ang_wd)
        out["weekday_cos"] = math.cos(ang_wd)
        cur_sess = self.sessions[i]
        for sess in SESSION_PHASES:
            out[f"session_{sess}"] = 1.0 if cur_sess == sess else 0.0
        cur_reg = self.regimes[i]
        for reg in WEEKEND_REGIMES:
            out[f"regime_{reg}"] = 1.0 if cur_reg == reg else 0.0
        out["xau_is_weekend_closed"] = float(xc_i)
        return out


# ---------------------------------------------------------------------------
# Relay / pod / scorecard feature helpers
# ---------------------------------------------------------------------------
def _score_scale(
    sc_at: Mapping[str, Any], desk: str, *, active_desks: Sequence[str] | None = None
) -> float:
    rec = (sc_at or {}).get(desk) or {}
    n_check = safe_int(rec.get("n_pred_window"), safe_int(rec.get("n_pred"), safe_int(rec.get("n"), 0)))
    if n_check < 20:
        return 1.0
    if active_desks is not None and len(active_desks) > 0:
        tot = sum(safe_float(((sc_at or {}).get(d) or {}).get("weight"), 0.0) for d in active_desks)
        if tot > 1e-9:
            w_eff = safe_float(rec.get("weight"), 1.0 / len(active_desks)) / tot
            return float(clip(float(len(active_desks)) * w_eff, 0.80, 1.00))
    w = safe_float(rec.get("weight"), 1.0 / 3.0)
    return float(clip(3.0 * w, 0.80, 1.00))


def _normalize_relay_info(row: Mapping[str, Any], xau_closed: int = 0) -> dict[str, Any]:
    desk = str(row.get("desk_key") or "").strip().upper()
    fresh = 1 if safe_int(row.get("is_fresh"), 0) == 1 else 0
    pred = safe_float(row.get("pred_log_bps"), 0.0)
    sigma = max(0.0, safe_float(row.get("sigma_bps"), 0.0))
    conf = clip(safe_float(row.get("confidence"), 0.0), 0.0, 1.0)
    direction = str(row.get("direction") or "")
    is_wknd = safe_int(row.get("is_weekend_closed"), 0)
    if desk == "XAU" and int(xau_closed) == 1:
        fresh, pred, sigma, conf, direction = 0, 0.0, 0.0, 0.0, "WEEKEND_CLOSED"
        is_wknd = 1
    return {
        "desk_key": desk,
        "fresh": fresh,
        "pred_log_bps": pred,
        "sigma_bps": sigma,
        "confidence": conf,
        "direction": direction,
        "news_active": safe_int(row.get("news_active"), 0),
        "macro_active": safe_int(row.get("macro_active"), 0),
        "is_weekend_closed": is_wknd,
        "model_name": str(row.get("desk_model_name") or row.get("model_name") or ""),
    }


def _relays_map_from_rows(
    relay_rows: Sequence[Mapping[str, Any]],
    xau_closed_by_origin: Mapping[int, int] | None = None,
) -> dict[tuple[int, int], dict[str, dict[str, Any]]]:
    out: dict[tuple[int, int], dict[str, dict[str, Any]]] = {}
    xc_map = xau_closed_by_origin or {}
    tier_by_origin_h_desk: dict[tuple[int, int, str], int] = {}
    for raw in relay_rows:
        if isinstance(raw, sqlite3.Row):
            row = {k: raw[k] for k in raw.keys()}
        elif isinstance(raw, Mapping):
            row = dict(raw)
        else:
            continue
        tier = str(row.get("tier") or "B0_NUMERIC")
        if tier not in ("B0_NUMERIC", "DESK_HEAD_LIVE"):
            continue
        desk = str(row.get("desk_key") or "").strip().upper()
        if desk not in DESKS:
            continue
        origin = safe_int(row.get("master_origin_epoch"), -1)
        h = safe_int(row.get("horizon_min"), -1)
        if origin < 0 or h not in contracts.HORIZONS_MINUTES:
            continue
        # Anchor M2 & C4/C8 strictly on B0_NUMERIC over DESK_HEAD_LIVE
        prio = 1 if tier == "B0_NUMERIC" else 0
        tkey = (origin, h, desk)
        if prio < tier_by_origin_h_desk.get(tkey, -1):
            continue
        tier_by_origin_h_desk[tkey] = prio
        xc = int(xc_map.get(origin, safe_int(row.get("is_weekend_closed"), 0)))
        info = _normalize_relay_info(row, xau_closed=xc if desk == "XAU" else 0)
        out.setdefault((origin, h), {})[desk] = info
    return out


def _m2_from_relays(
    cov_engine: CausalCovarianceEngine,
    sc_at: Mapping[str, Any],
    relays_h: Mapping[str, Mapping[str, Any]],
    regime: str,
    xau_closed: int,
    bubble_level_bps: float,
    h: int = 0,
) -> dict[str, Any]:
    info_h = relays_h.get("HERAT") or {}
    info_x = relays_h.get("XAU") or {}
    info_a = relays_h.get("ABSHODEH") or {}
    fh = 1 if safe_int(info_h.get("fresh"), 0) == 1 else 0
    fx = 1 if (safe_int(info_x.get("fresh"), 0) == 1 and int(xau_closed) == 0) else 0
    fa = 1 if safe_int(info_a.get("fresh"), 0) == 1 else 0
    active_d = [d for d, ok in (("HERAT", fh), ("XAU", fx), ("ABSHODEH", fa)) if ok]
    ph = safe_float(info_h.get("pred_log_bps"), 0.0) * _score_scale(sc_at, "HERAT", active_desks=active_d)
    px = safe_float(info_x.get("pred_log_bps"), 0.0) * _score_scale(sc_at, "XAU", active_desks=active_d)
    pa = safe_float(info_a.get("pred_log_bps"), 0.0) * _score_scale(sc_at, "ABSHODEH", active_desks=active_d)
    if int(xau_closed) == 1:
        fx = 0
        px = 0.0
    sh = max(0.0, safe_float(info_h.get("sigma_bps"), 0.0))
    sx = max(0.0, safe_float(info_x.get("sigma_bps"), 0.0))
    sa = max(0.0, safe_float(info_a.get("sigma_bps"), 0.0))
    eff_regime = (
        "SAT_SUN_XAU_CLOSED" if int(xau_closed) == 1
        else str(regime or "WEEKDAY_ALL_OPEN")
    )
    return cov_engine.compose(
        int(h), eff_regime, int(xau_closed), ph, px, pa, fh, fx, fa, sh, sx, sa,
        safe_float(bubble_level_bps, 0.0),
    )


def _sign(x: float) -> int:
    v = safe_float(x, 0.0)
    if v > 0.0:
        return 1
    if v < 0.0:
        return -1
    return 0


def _mean(vals: Sequence[float]) -> float:
    return float(sum(vals) / len(vals)) if vals else 0.0



def _assemble_directional_features(
    market_feats: Mapping[str, float],
    relays_by_h: Mapping[int, Mapping[str, Mapping[str, Any]]],
    h: int,
    pods_by_h: Mapping[int, Mapping[str, Mapping[str, tuple[Any, ...]]]],
    sc_at: Mapping[str, Any],
    m2: Mapping[str, Any],
    grid_meta: Mapping[str, Any],
    *,
    zero_xau_indices: Sequence[int] | None = None,
) -> np.ndarray:
    xau_closed = safe_int(grid_meta.get("xau_is_weekend_closed"), 0)
    feats: dict[str, float] = {}
    feats.update({str(k): safe_float(v, 0.0) for k, v in (market_feats or {}).items()})

    cur_relays = relays_by_h.get(int(h)) or {}
    for desk in DESKS:
        slug = DESK_SLUGS[desk]
        info = cur_relays.get(desk) or {}
        fresh = 1 if safe_int(info.get("fresh"), 0) == 1 else 0
        pred = safe_float(info.get("pred_log_bps"), 0.0)
        sigma = max(0.0, safe_float(info.get("sigma_bps"), 0.0))
        conf = clip(safe_float(info.get("confidence"), 0.0), 0.0, 1.0)
        if desk == "XAU" and xau_closed == 1:
            fresh, pred, sigma, conf = 0, 0.0, 0.0, 0.0
        feats[f"b0_{slug}_is_fresh"] = float(fresh)
        feats[f"b0_{slug}_pred_log"] = pred if fresh else 0.0
        feats[f"b0_{slug}_sigma"] = sigma if fresh else 0.0
        feats[f"b0_{slug}_snr"] = (pred / max(sigma, 5.0)) if fresh else 0.0
        feats[f"b0_{slug}_confidence"] = conf if fresh else 0.0

        per_h: dict[int, float | None] = {}
        for hh in contracts.HORIZONS_MINUTES:
            inf_hh = (relays_by_h.get(int(hh)) or {}).get(desk) or {}
            fr = 1 if safe_int(inf_hh.get("fresh"), 0) == 1 else 0
            if desk == "XAU" and xau_closed == 1:
                fr = 0
            per_h[int(hh)] = safe_float(inf_hh.get("pred_log_bps"), 0.0) if fr else None
        avail_vals = [v for v in per_h.values() if v is not None]
        mean_across = _mean(avail_vals)
        p30, p240 = per_h.get(30), per_h.get(240)
        slope = float(p240 - p30) if (p30 is not None and p240 is not None) else 0.0
        cur = per_h.get(int(h))
        agreement = 0.0
        if cur is not None and cur != 0.0 and avail_vals:
            cs = _sign(cur)
            matches = sum(1 for v in avail_vals if v != 0.0 and _sign(v) == cs)
            agreement = float(matches) / float(len(avail_vals))
        feats[f"{slug}_mh_mean_pred"] = mean_across
        feats[f"{slug}_mh_slope"] = slope
        feats[f"{slug}_mh_agreement"] = agreement

    info_h = cur_relays.get("HERAT") or {}
    info_x = cur_relays.get("XAU") or {}
    info_a = cur_relays.get("ABSHODEH") or {}
    fh = 1 if safe_int(info_h.get("fresh"), 0) == 1 else 0
    fx = 1 if (safe_int(info_x.get("fresh"), 0) == 1 and xau_closed == 0) else 0
    fa = 1 if safe_int(info_a.get("fresh"), 0) == 1 else 0
    ph = safe_float(info_h.get("pred_log_bps"), 0.0) if fh else 0.0
    px = safe_float(info_x.get("pred_log_bps"), 0.0) if fx else 0.0
    pa = safe_float(info_a.get("pred_log_bps"), 0.0) if fa else 0.0
    fresh_preds = [v for v, ok in ((ph, fh), (px, fx), (pa, fa)) if ok]
    feats["parity_b0_sum"] = (ph if fh else 0.0) + (px if fx else 0.0)
    feats["total_b0_sum"] = sum(fresh_preds)
    feats["b0_avail"] = float(len(fresh_preds))
    m2_pred = safe_float((m2 or {}).get("pred_log_bps"), 0.0)
    m2_sigma = max(SIGMA_FLOOR_BPS, safe_float((m2 or {}).get("sigma_cov_bps"), SIGMA_FLOOR_BPS))
    feats["m2_pred"] = m2_pred
    feats["m2_sigma"] = m2_sigma
    feats["m2_snr"] = m2_pred / m2_sigma
    if len(fresh_preds) >= 2:
        mp = _mean(fresh_preds)
        disp = math.sqrt(max(0.0, sum((v - mp) ** 2 for v in fresh_preds) / len(fresh_preds)))
    else:
        disp = 0.0
    feats["b0_dispersion"] = disp
    n_up = sum(1 for v in fresh_preds if v >= VOTE_THRESHOLD_BPS)
    n_down = sum(1 for v in fresh_preds if v <= -VOTE_THRESHOLD_BPS)
    feats["b0_consensus"] = float(n_up - n_down) / float(max(1, len(fresh_preds)))

    cur_pods = pods_by_h.get(int(h)) or {}
    pod_mean_by_desk: dict[str, float] = {}
    pod_news_any = 0.0
    for desk in DESKS:
        slug = DESK_SLUGS[desk]
        pod_map = cur_pods.get(desk) or {}
        preds: list[float] = []
        sigmas: list[float] = []
        fresh_count = 0
        pod3_news = 0.0
        for pk in POD_KEYS:
            tup = pod_map.get(pk)
            if tup is None:
                continue
            pred_pk, sig_pk, _conf_pk, fresh_pk, news_pk = tup
            if desk == "XAU" and xau_closed == 1:
                fresh_pk = False
            if fresh_pk:
                fresh_count += 1
                preds.append(safe_float(pred_pk, 0.0))
                sigmas.append(max(0.0, safe_float(sig_pk, 0.0)))
                if pk == "pod3" and news_pk:
                    pod3_news = 1.0
        feats[f"{slug}_pod_mean_pred"] = _mean(preds)
        feats[f"{slug}_pod_mean_sigma"] = _mean(sigmas)
        feats[f"{slug}_pod_fresh_frac"] = float(fresh_count) / float(len(POD_KEYS))
        feats[f"{slug}_pod3_news_active"] = pod3_news
        pod_mean_by_desk[desk] = _mean(preds)
        if pod3_news > 0.5:
            pod_news_any = 1.0


    hv = []
    av = []
    for pk in ("pod1", "pod2"):
        th = cur_pods.get("HERAT", {}).get(pk)
        ta = cur_pods.get("ABSHODEH", {}).get(pk)
        if th is not None and th[3]:
            hv.append(safe_float(th[0], 0.0))
        if ta is not None and ta[3]:
            av.append(safe_float(ta[0], 0.0))
    h_mean = _mean(hv)
    a_mean = _mean(av)
    feats["herat_absh_agree"] = float(_sign(h_mean) * _sign(a_mean))
    parity_sum = (ph if fh else 0.0) + (px if fx else 0.0)
    absh_mean = pod_mean_by_desk.get("ABSHODEH", 0.0)
    if absh_mean == 0.0 and fa:
        absh_mean = pa
    feats["parity_vs_bubble_agree"] = float(_sign(parity_sum) * _sign(absh_mean))
    open_desks = ["HERAT", "ABSHODEH"] + ([] if xau_closed == 1 else ["XAU"])
    signs: list[int] = []
    all_ok = True
    for desk in open_desks:
        info = cur_relays.get(desk) or {}
        fr = 1 if safe_int(info.get("fresh"), 0) == 1 else 0
        if fr == 0:
            all_ok = False
            break
        s = _sign(safe_float(info.get("pred_log_bps"), 0.0))
        if s == 0:
            all_ok = False
            break
        signs.append(s)
    feats["three_desk_unanimous"] = (
        1.0 if (all_ok and signs and len(set(signs)) == 1) else 0.0
    )
    for info in (info_h, info_x, info_a):
        if safe_int(info.get("news_active"), 0) > 0:
            pod_news_any = 1.0
    feats["news_any_active"] = pod_news_any

    for desk in DESKS:
        slug = DESK_SLUGS[desk]
        rec = (sc_at or {}).get(desk) or {}
        feats[f"sc_{slug}_hit"] = safe_float(rec.get("dir_hit"), 0.5)
        feats[f"sc_{slug}_mae"] = safe_float(rec.get("mae_bps"), 0.0)
        feats[f"sc_{slug}_weight"] = safe_float(rec.get("weight"), 1.0 / 3.0)

    for hh in contracts.HORIZONS_MINUTES:
        feats[f"h_{int(hh)}"] = 1.0 if int(hh) == int(h) else 0.0
    feats["log_h"] = math.log(max(1.0, float(h)))

    arr = np.asarray(
        [safe_float(feats.get(name, 0.0), 0.0) for name in FEATURE_NAMES],
        dtype=np.float64,
    )
    arr = np.where(np.isfinite(arr), arr, 0.0)
    arr = np.clip(arr, -1.0e7, 1.0e7)
    mask_idx = XAU_FEATURE_INDICES if zero_xau_indices is None else list(zero_xau_indices)
    if xau_closed == 1 and mask_idx:
        arr[mask_idx] = 0.0
    return arr



# ---------------------------------------------------------------------------
# Historical pod table loading & lookups
# ---------------------------------------------------------------------------
def _read_pod_tables(
    herat_db: Path | str | None,
    xau_db: Path | str | None,
    abshodeh_db: Path | str | None,
) -> dict[str, dict[str, dict[int, dict[str, Any]]]]:
    db_by_desk = {"HERAT": herat_db, "XAU": xau_db, "ABSHODEH": abshodeh_db}
    out: dict[str, dict[str, dict[int, dict[str, Any]]]] = {}
    for desk in DESKS:
        out[desk] = {pk: {} for pk in POD_KEYS}
        path = db_by_desk.get(desk)
        if path is None:
            continue
        p = Path(path)
        if not p.exists():
            continue
        try:
            conn = db_store.open_ro(p)
        except Exception:
            continue
        try:
            for pk in POD_KEYS:
                table = POD_TABLES[pk]
                for h in contracts.HORIZONS_MINUTES:
                    try:
                        rows = conn.execute(
                            f"SELECT origin_epoch, ttl_sec, expires_epoch, model_name, "
                            f"pred_return_bps, sigma_bps, confidence, regime_tag FROM {table} "
                            f"WHERE horizon_min = ? ORDER BY origin_epoch",
                            (int(h),),
                        ).fetchall()
                    except sqlite3.Error:
                        rows = []
                    n = len(rows)
                    origins = np.fromiter((safe_int(r[0]) for r in rows), dtype=np.int64, count=n)
                    ttl = np.fromiter((safe_int(r[1]) for r in rows), dtype=np.int64, count=n)
                    expires = np.fromiter((safe_int(r[2], -1) for r in rows), dtype=np.int64, count=n)
                    if desk in ("HERAT", "XAU"):
                        pred_log = np.asarray(
                            [simple_to_log_bps(safe_float(r[4])) for r in rows],
                            dtype=np.float64,
                        )
                    else:
                        pred_log = np.asarray(
                            [safe_float(r[4]) for r in rows], dtype=np.float64
                        )
                    sigma = np.asarray([safe_float(r[5]) for r in rows], dtype=np.float64)
                    conf = np.asarray([safe_float(r[6]) for r in rows], dtype=np.float64)
                    if pk == "pod3":
                        news = np.asarray(
                            [
                                1 if (
                                    str(r[3] or "") != POD3_NO_NEWS_MODEL
                                    and "NO_NEWS" not in str(r[7] or "").upper()
                                    and abs(safe_float(r[4], 0.0)) > 1e-6
                                ) else 0
                                for r in rows
                            ],
                            dtype=np.int8,
                        )
                    else:
                        news = np.zeros(n, dtype=np.int8)
                    out[desk][pk][int(h)] = {
                        "origins": origins,
                        "ttl": ttl,
                        "expires": expires,
                        "pred_log_bps": pred_log,
                        "sigma_bps": sigma,
                        "confidence": conf,
                        "is_news": news,
                    }
        finally:
            conn.close()
    return out


def _lookup_pod_tuple(
    entry: Mapping[str, Any] | None, T: int
) -> tuple[float, float, float, bool, bool]:
    if not entry:
        return 0.0, 0.0, 0.0, False, False
    origins = entry.get("origins")
    if origins is None or len(origins) == 0:
        return 0.0, 0.0, 0.0, False, False
    idx = int(np.searchsorted(origins, int(T), side="right")) - 1
    if idx < 0:
        return 0.0, 0.0, 0.0, False, False
    expires = entry["expires"][idx]
    ttl = entry["ttl"][idx]
    fresh = bool(int(expires) > int(T) and int(ttl) > 0)
    pred = safe_float(entry["pred_log_bps"][idx])
    sigma = safe_float(entry["sigma_bps"][idx])
    conf = safe_float(entry["confidence"][idx])
    news = bool(entry["is_news"][idx] == 1) if "is_news" in entry else False
    return pred, sigma, conf, fresh, news



def _pods_from_tables_at(
    pod_tables: Mapping[str, Mapping[str, Mapping[int, Mapping[str, Any]]]],
    T: int,
    xau_closed: int,
) -> dict[int, dict[str, dict[str, tuple[float, float, float, bool, bool]]]]:
    out: dict[int, dict[str, dict[str, tuple[float, float, float, bool, bool]]]] = {}
    for h in contracts.HORIZONS_MINUTES:
        per_desk: dict[str, dict[str, tuple[float, float, float, bool, bool]]] = {}
        for desk in DESKS:
            pod_map: dict[str, tuple[float, float, float, bool, bool]] = {}
            for pk in POD_KEYS:
                entry = ((pod_tables.get(desk) or {}).get(pk) or {}).get(int(h))
                tup = _lookup_pod_tuple(entry, int(T))
                if desk == "XAU" and int(xau_closed) == 1:
                    tup = (0.0, 0.0, 0.0, False, False)
                pod_map[pk] = tup
            per_desk[desk] = pod_map
        out[int(h)] = per_desk
    return out


def _pods_from_live_results_at(
    desk_results: Mapping[str, Any],
    T: int,
    xau_closed: int,
) -> dict[int, dict[str, dict[str, tuple[float, float, float, bool, bool]]]]:
    out: dict[int, dict[str, dict[str, tuple[float, float, float, bool, bool]]]] = {}
    for h in contracts.HORIZONS_MINUTES:
        per_desk: dict[str, dict[str, tuple[float, float, float, bool, bool]]] = {}
        for desk in DESKS:
            res = desk_results.get(desk) or {}
            pod_signals = res.get("pod_signals") or {}
            pod_map: dict[str, tuple[float, float, float, bool, bool]] = {}
            for pk in POD_KEYS:
                rows = pod_signals.get(pk) or []
                if not rows and isinstance(res.get("tables"), Mapping):
                    rows = res["tables"].get(POD_TABLES[pk]) or []
                selected = None
                for r in rows:
                    if not isinstance(r, Mapping):
                        if isinstance(r, sqlite3.Row):
                            r = {k: r[k] for k in r.keys()}
                        else:
                            continue
                    if safe_int(r.get("horizon_min"), -1) == int(h):
                        selected = r
                        break
                if selected is None:
                    pod_map[pk] = (0.0, 0.0, 0.0, False, False)
                    continue
                raw_pred = safe_float(selected.get("pred_return_bps"), 0.0)
                pred = simple_to_log_bps(raw_pred) if desk in ("HERAT", "XAU") else raw_pred
                sigma = max(0.0, safe_float(selected.get("sigma_bps"), 0.0))
                conf = clip(safe_float(selected.get("confidence"), 0.0), 0.0, 1.0)
                origin = safe_int(selected.get("origin_epoch"), int(T))
                expires = selected.get("expires_epoch")
                ttl = selected.get("ttl_sec")
                if expires is None and ttl is not None:
                    expires = origin + safe_int(ttl)
                fresh = True
                if expires is not None:
                    fresh = safe_int(expires, -1) > int(T)
                if ttl is not None and safe_int(ttl, -1) <= 0:
                    fresh = False
                if origin > int(T):
                    fresh = False
                model_name = str(selected.get("model_name") or "")
                regime_tag = str(selected.get("regime_tag") or "")
                news = bool(
                    pk == "pod3"
                    and fresh
                    and model_name != POD3_NO_NEWS_MODEL
                    and "NO_NEWS" not in regime_tag.upper()
                    and abs(raw_pred) > 1e-6
                )
                if desk == "XAU" and int(xau_closed) == 1:
                    pred, sigma, conf, fresh, news = 0.0, 0.0, 0.0, False, False
                pod_map[pk] = (pred, sigma, conf, fresh, news)
            per_desk[desk] = pod_map
        out[int(h)] = per_desk
    return out



# ---------------------------------------------------------------------------
# Live grid / relay / scorecard helpers
# ---------------------------------------------------------------------------
def _scorecard_scores_from_conn(conn: sqlite3.Connection | None, T: int) -> dict[str, Any]:
    if conn is None:
        return MasterDeskScorecard.empty_score(int(T))
    try:
        return MasterDeskScorecard.from_conn(conn, int(T)).score_at(int(T))
    except Exception:
        return MasterDeskScorecard.empty_score(int(T))


def _result_spot(res: Mapping[str, Any] | None) -> float:
    if not isinstance(res, Mapping):
        return 0.0
    for key in ("spot_price", "spot_price_toman", "spot_price_usd", "spot"):
        val = safe_float(res.get(key), 0.0)
        if val > 0.0:
            return float(val)
    return 0.0


_MASTER_GRID_SELECT_COLS = [
    "origin_epoch", "spot_abshodeh_toman", "spot_herat_toman", "spot_xau_usd",
    "parity_toman", "bubble_toman", "bubble_level_bps", "parity_valid",
    "xau_is_weekend_closed", "session_phase", "weekend_regime",
    "tehran_hour", "tehran_minute", "jalali_weekday",
]


def _last_master_grid_row(conn: sqlite3.Connection | None, T: int) -> dict[str, Any]:
    if conn is None:
        return {}
    try:
        row = conn.execute(
            "SELECT origin_epoch, spot_abshodeh_toman, spot_herat_toman, spot_xau_usd, "
            "parity_toman, bubble_toman, bubble_level_bps, parity_valid, xau_is_weekend_closed, "
            "session_phase, weekend_regime, tehran_hour, tehran_minute, jalali_weekday "
            "FROM master_decision_grid WHERE origin_epoch <= ? ORDER BY origin_epoch DESC LIMIT 1",
            (int(T),),
        ).fetchone()
    except sqlite3.Error:
        return {}
    if row is None:
        return {}
    if isinstance(row, sqlite3.Row):
        return {k: row[k] for k in row.keys()}
    return dict(zip(_MASTER_GRID_SELECT_COLS, row))



def _build_master_grid_row(
    T: int,
    desk_results: Mapping[str, Any],
    master_conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    T_i = int(T)
    tp = desk_common.tehran_parts(T_i)
    xau_closed = _is_xau_closed(T_i)
    weekend_regime = _weekend_regime_for_epoch(T_i, xau_closed)
    session_phase = _session_phase_for_epoch(T_i)
    absh_spot = _result_spot(desk_results.get("ABSHODEH"))
    herat_spot = _result_spot(desk_results.get("HERAT"))
    xau_spot = _result_spot(desk_results.get("XAU"))
    last = _last_master_grid_row(master_conn, T_i)
    if absh_spot <= 0.0:
        absh_spot = safe_float(last.get("spot_abshodeh_toman"), 100_000_000.0)
    if absh_spot <= 0.0:
        absh_spot = 100_000_000.0
    if herat_spot <= 0.0:
        herat_spot = safe_float(last.get("spot_herat_toman"), 0.0)
    if xau_spot <= 0.0:
        xau_spot = safe_float(last.get("spot_xau_usd"), 0.0)
    parity: float | None = None
    bubble_toman: float | None = None
    bubble_bps: float | None = None
    parity_valid = 0
    if herat_spot > 0.0 and xau_spot > 0.0 and absh_spot > 0.0:
        parity = float(xau_spot * herat_spot * contracts.PARITY_FACTOR)
        if math.isfinite(parity) and parity > 0.0:
            parity_valid = 1
            bubble_toman = float(absh_spot - parity)
            bubble_bps = float(10000.0 * math.log(absh_spot / parity))
            if not math.isfinite(bubble_bps):
                bubble_bps = 0.0
    return {
        "origin_epoch": T_i,
        "tehran_dt": tp["dt"].strftime("%Y-%m-%d %H:%M:%S"),
        "tehran_date": str(tp["date"]),
        "tehran_hour": int(tp["hour"]),
        "tehran_minute": int(tp["minute"]),
        "jalali_weekday": int(tp["jalali_weekday"]),
        "session_phase": session_phase,
        "weekend_regime": weekend_regime,
        "xau_is_weekend_closed": int(xau_closed),
        "spot_abshodeh_toman": float(absh_spot),
        "spot_herat_toman": float(herat_spot) if herat_spot > 0 else None,
        "spot_xau_usd": float(xau_spot) if xau_spot > 0 else None,
        "parity_toman": parity,
        "bubble_toman": bubble_toman,
        "bubble_level_bps": bubble_bps,
        "parity_valid": int(parity_valid),
        "split_tag": desk_common.split_tag_for_epoch(T_i),
        "wf_fold": 0,
    }


def _obj_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _extract_desk_prediction(desk_res: Mapping[str, Any] | None, h: int) -> dict[str, Any] | None:
    if not isinstance(desk_res, Mapping):
        return None
    raw = None
    # 1. Pure B0 fields first (V3.5 strict decoupling from Combo B)
    bpobjs = desk_res.get("b0_prediction_objects")
    if isinstance(bpobjs, Mapping):
        cand = bpobjs.get(int(h), bpobjs.get(str(h)))
        if cand is not None and "COMBO" not in str(_obj_field(cand, "model_name", "") or "").upper():
            raw = cand
    if raw is None:
        bpreds = desk_res.get("b0_predictions")
        if isinstance(bpreds, Mapping):
            cand = bpreds.get(str(h), bpreds.get(int(h)))
            if cand is not None and "COMBO" not in str(_obj_field(cand, "model_name", "") or "").upper():
                raw = cand
    # 2. desk_brain_signals skipping any COMBO row
    if raw is None:
        for src in (
            desk_res.get("desk_brain_signals"),
            ((desk_res.get("tables") or {}).get("desk_brain_signals")
             if isinstance(desk_res.get("tables"), Mapping) else None),
        ):
            if not isinstance(src, Sequence) or isinstance(src, (str, bytes)):
                continue
            for r in src:
                if isinstance(r, sqlite3.Row):
                    r = {k: r[k] for k in r.keys()}
                if not isinstance(r, Mapping):
                    continue
                if safe_int(r.get("horizon_min"), -1) != int(h):
                    continue
                mname = str(r.get("model_name") or "")
                if "COMBO" in mname.upper():
                    continue
                raw = r
                break
            if raw is not None:
                break
    # 3. Last fallback: prediction_objects / predictions ONLY if not COMBO
    if raw is None:
        pobjs = desk_res.get("prediction_objects")
        if isinstance(pobjs, Mapping):
            cand = pobjs.get(int(h), pobjs.get(str(h)))
            if cand is not None and "COMBO" not in str(_obj_field(cand, "model_name", "") or "").upper():
                raw = cand
    if raw is None:
        preds = desk_res.get("predictions")
        if isinstance(preds, Mapping):
            cand = preds.get(str(h), preds.get(int(h)))
            if cand is not None and "COMBO" not in str(_obj_field(cand, "model_name", "") or "").upper():
                raw = cand
    if raw is None:
        return None
    pred_simple = safe_float(_obj_field(raw, "pred_return_bps", 0.0), 0.0)
    q10 = safe_float(_obj_field(raw, "q10_bps", pred_simple), pred_simple)
    q50 = safe_float(_obj_field(raw, "q50_bps", pred_simple), pred_simple)
    q90 = safe_float(_obj_field(raw, "q90_bps", pred_simple), pred_simple)
    sigma = max(0.0, safe_float(_obj_field(raw, "sigma_bps", 0.0), 0.0))
    conf = clip(safe_float(_obj_field(raw, "confidence", 0.0), 0.0), 0.0, 1.0)
    direction = str(_obj_field(raw, "direction", "") or "")
    model_name = str(_obj_field(raw, "model_name", "") or "")
    origin = safe_int(_obj_field(raw, "origin_epoch", -1), -1)
    ttl = safe_int(_obj_field(raw, "ttl_sec", -1), -1)
    expires = safe_int(_obj_field(raw, "expires_epoch", -1), -1)
    if expires < 0:
        if ttl < 0:
            ttl = int(contracts.TTL_BY_HORIZON_SEC.get(int(h), 900))
        if origin < 0:
            origin = 0
        expires = int(origin + ttl)
    return {
        "pred_simple_bps": pred_simple,
        "q10_bps": q10,
        "q50_bps": q50,
        "q90_bps": q90,
        "sigma_bps": sigma,
        "confidence": conf,
        "direction": direction,
        "model_name": model_name,
        "regime_tag": str(_obj_field(raw, "regime_tag", "") or ""),
        "origin_epoch": origin,
        "ttl_sec": max(0, ttl),
        "expires_epoch": expires,
        "is_weekend_closed": safe_int(_obj_field(raw, "is_weekend_closed", 0), 0),
    }



def _empty_relay_row(
    base: Mapping[str, Any], desk: str, h: int, *,
    weekend: bool = False,
) -> dict[str, Any]:
    status = "XAU_WEEKEND_CLOSED" if weekend else "UNAVAILABLE"
    direction = "WEEKEND_CLOSED" if weekend else "UNAVAILABLE"
    return {
        **base,
        "desk_model_name": direction,
        "desk_origin_epoch": None,
        "desk_expires_epoch": None,
        "ttl_sec": 0,
        "age_sec": 0 if weekend else -1,
        "remaining_frac": 0.0,
        "is_fresh": 0,
        "is_weekend_closed": 1 if weekend else 0,
        "pred_simple_bps": 0.0,
        "pred_log_bps": 0.0,
        "q10_log_bps": 0.0,
        "q50_log_bps": 0.0,
        "q90_log_bps": 0.0,
        "sigma_bps": 0.0,
        "confidence": 0.0,
        "direction": direction,
        "payload_json": desk_common.canonical_json_safe({
            "status": status, "desk_key": desk, "horizon_min": int(h),
        }),
    }


def _build_relay_rows_from_desk_results(
    desk_results: Mapping[str, Any],
    T: int,
    xau_closed: int,
) -> list[dict[str, Any]]:
    T_i = int(T)
    split = desk_common.split_tag_for_epoch(T_i)
    rows: list[dict[str, Any]] = []

    def _emit_tier_row(
        res: Mapping[str, Any], desk: str, h_i: int, tier: str,
        pred: Mapping[str, Any] | None, news_active: int, macro_active: int,
        *, weekend: bool = False,
    ) -> dict[str, Any]:
        base = {
            "master_origin_epoch": T_i,
            "split_tag": split,
            "horizon_min": h_i,
            "desk_key": desk,
            "tier": tier,
            "news_active": news_active,
            "macro_active": macro_active,
        }
        if weekend:
            return _empty_relay_row(base, desk, h_i, weekend=True)
        if pred is None:
            return _empty_relay_row(base, desk, h_i)
        desk_origin = safe_int(pred.get("origin_epoch"), T_i)
        if desk_origin <= 0:
            desk_origin = T_i
        desk_expires = safe_int(pred.get("expires_epoch"), -1)
        ttl = safe_int(pred.get("ttl_sec"), 0)
        if desk_expires < 0:
            if ttl <= 0:
                ttl = int(contracts.TTL_BY_HORIZON_SEC.get(h_i, 900))
            desk_expires = desk_origin + ttl
        age = max(0, T_i - desk_origin)
        sigma_val = max(0.0, safe_float(pred.get("sigma_bps"), 0.0))
        regime_tag_p = str(_obj_field(pred, "regime_tag", "") or "")
        is_xau_maint = (
            desk == "XAU"
            and (
                "MAINT" in regime_tag_p.upper()
                or "MAINT" in str(pred.get("direction") or "").upper()
                or desk_common.is_xau_daily_maintenance(T_i)
            )
        )
        is_fresh = 1 if (desk_origin <= T_i <= desk_expires and ttl > 0 and sigma_val > 0.0 and not is_xau_maint) else 0
        if not is_fresh:
            return _empty_relay_row(base, desk, h_i, weekend=bool(is_xau_maint))
        src_pred = safe_float(pred.get("pred_simple_bps"), 0.0)
        src_q10 = safe_float(pred.get("q10_bps"), 0.0)
        src_q50 = safe_float(pred.get("q50_bps"), src_pred)
        src_q90 = safe_float(pred.get("q90_bps"), src_pred)
        if desk == "ABSHODEH":
            pred_log = src_pred
            pred_simple = log_to_simple_bps(pred_log)
            q10_log, q50_log, q90_log = src_q10, src_q50, src_q90
        else:
            pred_simple = src_pred
            pred_log = simple_to_log_bps(src_pred)
            q10_log = simple_to_log_bps(src_q10)
            q50_log = simple_to_log_bps(src_q50)
            q90_log = simple_to_log_bps(src_q90)
        remaining = clip(1.0 - age / float(max(1, h_i * 60)), 0.0, 1.0)
        mname = str(pred.get("model_name") or "B0_Pure_Numeric") or "B0_Pure_Numeric"
        return {
            **base,
            "desk_model_name": mname,
            "desk_origin_epoch": desk_origin,
            "desk_expires_epoch": desk_expires,
            "ttl_sec": int(ttl),
            "age_sec": int(age),
            "remaining_frac": float(remaining),
            "is_fresh": 1,
            "is_weekend_closed": safe_int(pred.get("is_weekend_closed"), 0),
            "pred_simple_bps": float(pred_simple),
            "pred_log_bps": float(pred_log),
            "q10_log_bps": float(q10_log),
            "q50_log_bps": float(q50_log),
            "q90_log_bps": float(q90_log),
            "sigma_bps": float(max(0.0, safe_float(pred.get("sigma_bps"), 0.0))),
            "confidence": clip(safe_float(pred.get("confidence"), 0.0), 0.0, 1.0),
            "direction": str(pred.get("direction") or ""),
            "payload_json": desk_common.canonical_json_safe({
                "status": "OK", "desk_key": desk, "horizon_min": h_i,
                "model_name": mname, "tier": tier,
            }),
        }

    def _extract_combo_b(desk_res: Mapping[str, Any], h_i: int) -> dict[str, Any] | None:
        srcs = (
            desk_res.get("desk_brain_signals"),
            ((desk_res.get("tables") or {}).get("desk_brain_signals")
             if isinstance(desk_res.get("tables"), Mapping) else None),
        )
        for src in srcs:
            if not isinstance(src, Sequence) or isinstance(src, (str, bytes)):
                continue
            for r in src:
                if isinstance(r, sqlite3.Row):
                    r = {k: r[k] for k in r.keys()}
                if not isinstance(r, Mapping):
                    continue
                if safe_int(r.get("horizon_min"), -1) != h_i:
                    continue
                mname = str(r.get("model_name") or "")
                if "COMBO" not in mname.upper():
                    continue
                pred_simple = safe_float(_obj_field(r, "pred_return_bps", 0.0), 0.0)
                origin = safe_int(_obj_field(r, "origin_epoch", T_i), T_i)
                ttl = safe_int(_obj_field(r, "ttl_sec", contracts.TTL_BY_HORIZON_SEC.get(h_i, 900)), 900)
                expires = safe_int(_obj_field(r, "expires_epoch", origin + ttl), origin + ttl)
                return {
                    "pred_simple_bps": pred_simple,
                    "q10_bps": safe_float(_obj_field(r, "q10_bps", pred_simple), pred_simple),
                    "q50_bps": safe_float(_obj_field(r, "q50_bps", pred_simple), pred_simple),
                    "q90_bps": safe_float(_obj_field(r, "q90_bps", pred_simple), pred_simple),
                    "sigma_bps": max(0.0, safe_float(_obj_field(r, "sigma_bps", 0.0), 0.0)),
                    "confidence": clip(safe_float(_obj_field(r, "confidence", 0.0), 0.0), 0.0, 1.0),
                    "direction": str(_obj_field(r, "direction", "") or ""),
                    "model_name": mname,
                    "regime_tag": str(_obj_field(r, "regime_tag", "") or ""),
                    "origin_epoch": origin,
                    "ttl_sec": max(0, ttl),
                    "expires_epoch": expires,
                    "is_weekend_closed": safe_int(_obj_field(r, "is_weekend_closed", 0), 0),
                }
        return None

    for desk in DESKS:
        res = desk_results.get(desk) or {}
        meta = res.get("meta") if isinstance(res.get("meta"), Mapping) else {}
        llm_meta = meta.get("llm") if isinstance(meta.get("llm"), Mapping) else {}
        news_active = safe_int(meta.get("news_active"), 0)
        macro_active = safe_int(meta.get("macro_active"), 0)
        for h in contracts.HORIZONS_MINUTES:
            h_i = int(h)
            if desk == "XAU" and int(xau_closed) == 1:
                rows.append(_emit_tier_row(res, desk, h_i, "B0_NUMERIC", None, news_active, macro_active, weekend=True))
                continue
            b0_pred = _extract_desk_prediction(res, h_i)
            rows.append(_emit_tier_row(res, desk, h_i, "B0_NUMERIC", b0_pred, news_active, macro_active))
            # Persist Desk Combo B separately as DESK_HEAD_LIVE advisory relay
            if bool(llm_meta.get("used")):
                cb_pred = _extract_combo_b(res, h_i)
                if cb_pred is not None:
                    rows.append(_emit_tier_row(res, desk, h_i, "DESK_HEAD_LIVE", cb_pred, news_active, macro_active))
    return rows



def _assemble_master_signal_row(
    model_name: str,
    grid_row: Mapping[str, Any],
    h: int,
    pred_log_bps: float,
    q10_log_bps: float,
    q50_log_bps: float,
    q90_log_bps: float,
    sigma_bps: float,
    confidence: float,
    contribs: Sequence[float],
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    T_i = safe_int(grid_row.get("origin_epoch"), 0)
    h_i = int(h)
    spot = max(0.0, safe_float(grid_row.get("spot_abshodeh_toman"), 0.0))
    pred = safe_float(pred_log_bps, 0.0)
    q10 = safe_float(q10_log_bps, pred)
    q50 = safe_float(q50_log_bps, pred)
    q90 = safe_float(q90_log_bps, pred)
    if not (q10 <= q50 <= q90):
        q10, q50, q90 = sorted([q10, q50, q90])
    sigma = max(SIGMA_FLOOR_BPS, safe_float(sigma_bps, SIGMA_FLOOR_BPS))
    deadband = float(contracts.DEADBANDS_BPS.get(h_i, 15.0))
    p_up, p_range, p_down = _directional_probs(pred, sigma, deadband)
    pred_price = log_to_price_toman(spot, pred)
    p10 = log_to_price_toman(spot, q10)
    p50 = log_to_price_toman(spot, q50)
    p90 = log_to_price_toman(spot, q90)
    if not (p10 <= p50 <= p90):
        p10, p50, p90 = sorted([p10, p50, p90])
    ttl_sec = int(h_i * 60)
    c = list(contribs) + [0.0, 0.0, 0.0, 0.0]
    payload_safe = dict(payload or {})
    payload_safe.setdefault("model_family", model_name)
    payload_safe.setdefault("horizon_min", h_i)
    return {
        "origin_epoch": T_i,
        "split_tag": str(grid_row.get("split_tag") or desk_common.split_tag_for_epoch(T_i)),
        "spot_abshodeh_toman": float(spot),
        "horizon_min": h_i,
        "ttl_sec": ttl_sec,
        "expires_epoch": T_i + ttl_sec,
        "model_name": str(model_name),
        "direction": _direction_label(pred, deadband),
        "pred_return_log_bps": float(pred),
        "pred_price_toman": float(pred_price),
        "pred_delta_toman": float(pred_price - spot),
        "q10_log_bps": float(q10),
        "q50_log_bps": float(q50),
        "q90_log_bps": float(q90),
        "p10_toman": float(p10),
        "p50_toman": float(p50),
        "p90_toman": float(p90),
        "sigma_bps": float(sigma),
        "prob_up": float(p_up),
        "prob_range": float(p_range),
        "prob_down": float(p_down),
        "confidence": float(clip(confidence, 0.0, 1.0)),
        "weekend_regime": str(grid_row.get("weekend_regime") or ""),
        "xau_is_weekend_closed": int(grid_row.get("xau_is_weekend_closed", 0) or 0),
        "herat_contrib_bps": float(c[0]),
        "xau_contrib_bps": float(c[1]),
        "bubble_contrib_bps": float(c[2]),
        "reconcile_contrib_bps": float(c[3]),
        "payload_json": desk_common.canonical_json_safe(payload_safe),
    }


def _assemble_directional_row(
    grid_row: Mapping[str, Any],
    h: int,
    m2_row: Mapping[str, Any],
    direction: str,
    p_up: float,
    p_down: float,
    p_flat: float,
    confidence: float,
    margin: float,
    abstain_reason: str | None,
    payload_extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    T_i = safe_int(grid_row.get("origin_epoch"), 0)
    h_i = int(h)
    spot = safe_float(grid_row.get("spot_abshodeh_toman"), 0.0)
    pred = safe_float(m2_row.get("pred_return_log_bps"), 0.0)
    q10 = safe_float(m2_row.get("q10_log_bps"), pred)
    q50 = safe_float(m2_row.get("q50_log_bps"), pred)
    q90 = safe_float(m2_row.get("q90_log_bps"), pred)
    ttl_sec = int(h_i * 60)
    payload = {
        "model_family": MODEL_C4_C8,
        "horizon_min": h_i,
        "abstain_reason": abstain_reason,
        "margin": float(margin),
        "p_up": float(p_up),
        "p_down": float(p_down),
        "p_flat": float(p_flat),
        "m2_pred_log_bps": float(pred),
        "m2_sigma_bps": float(safe_float(m2_row.get("sigma_bps"), SIGMA_FLOOR_BPS)),
    }
    if payload_extra:
        payload.update(dict(payload_extra))
    return {
        "origin_epoch": T_i,
        "split_tag": str(grid_row.get("split_tag") or desk_common.split_tag_for_epoch(T_i)),
        "spot_abshodeh_toman": float(spot),
        "horizon_min": h_i,
        "ttl_sec": ttl_sec,
        "expires_epoch": T_i + ttl_sec,
        "model_name": MODEL_C4_C8,
        "direction": str(direction),
        "pred_return_log_bps": float(pred),
        "pred_price_toman": float(log_to_price_toman(spot, pred)),
        "pred_delta_toman": float(log_to_price_toman(spot, pred) - spot),
        "prob_up": float(p_up),
        "prob_range": float(p_flat),
        "prob_down": float(p_down),
        "q10_log_bps": float(q10),
        "q50_log_bps": float(q50),
        "q90_log_bps": float(q90),
        "sigma_bps": float(max(SIGMA_FLOOR_BPS, safe_float(m2_row.get("sigma_bps"), SIGMA_FLOOR_BPS))),
        "confidence": float(clip(confidence, 0.0, 1.0)),
        "weekend_regime": str(grid_row.get("weekend_regime") or ""),
        "xau_is_weekend_closed": int(grid_row.get("xau_is_weekend_closed", 0) or 0),
        "payload_json": desk_common.canonical_json_safe(payload),
    }



def compute_master_scorecard(
    master_conn: sqlite3.Connection | None = None,
    master_db: Any | None = None,
    as_of_epoch: int | None = None,
) -> dict[str, Any]:
    """Real settled count + recent M2 directional hit rate & MAE from DB."""

    own = False
    conn = master_conn
    if conn is None and master_db is not None:
        try:
            p = Path(str(master_db))
            if p.exists():
                conn = db_store.open_ro(p)
                own = True
        except Exception:
            conn = None
    empty_by_h = {
        str(int(h)): {
            "n_settled": 0, "n_dir_eval": 0, "dir_hit_rate": 0.0, "mae_bps": 0.0,
        }
        for h in contracts.HORIZONS_MINUTES
    }
    out: dict[str, Any] = {
        "n_settled": 0,
        "settled_count": 0,
        "n_price_valid": 0,
        "n_bubble_valid": 0,
        "n_origins_settled": 0,
        "latest_target_epoch": None,
        "n_dir_eval": 0,
        "dir_hit_rate_recent": 0.0,
        "mae_bps_recent": 0.0,
        "recent_window": 200,
        "by_horizon": empty_by_h,
        "as_of_epoch": None if as_of_epoch is None else int(as_of_epoch),
    }
    if conn is None:
        return out
    try:
        cnt_where = " WHERE target_epoch < ?" if as_of_epoch is not None else ""
        cnt_params: tuple[Any, ...] = (int(as_of_epoch),) if as_of_epoch is not None else ()
        try:
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(is_price_valid),0), "
                "COALESCE(SUM(is_bubble_valid),0), COUNT(DISTINCT origin_epoch), "
                "MAX(target_epoch) FROM master_settled_outcomes" + cnt_where,
                cnt_params,
            ).fetchone()
        except sqlite3.Error:
            return out
        if row is not None:
            out["n_settled"] = safe_int(row[0], 0)
            out["settled_count"] = out["n_settled"]
            out["n_price_valid"] = safe_int(row[1], 0)
            out["n_bubble_valid"] = safe_int(row[2], 0)
            out["n_origins_settled"] = safe_int(row[3], 0)
            out["latest_target_epoch"] = (
                None if row[4] is None else safe_int(row[4], 0)
            )
        where_asof = " AND o.target_epoch < ?" if as_of_epoch is not None else ""
        params: list[Any] = [MODEL_M2]
        if as_of_epoch is not None:
            params.append(int(as_of_epoch))
        try:
            jrows = conn.execute(
                "SELECT o.origin_epoch, o.target_epoch, o.horizon_min, o.actual_price_log_bps, "
                "s.pred_return_log_bps FROM master_settled_outcomes o "
                "JOIN master_brain_signals s ON s.origin_epoch = o.origin_epoch "
                "AND s.horizon_min = o.horizon_min AND s.model_name = ? "
                "WHERE o.is_price_valid = 1 AND o.actual_price_log_bps IS NOT NULL "
                + where_asof + " ORDER BY o.target_epoch ASC, o.origin_epoch ASC",
                params,
            ).fetchall()
        except sqlite3.Error:
            jrows = []
        joined = []
        for jr in jrows:
            try:
                orig_e, tgt, h_, actual, pred = (
                    int(jr[0]), int(jr[1]), int(jr[2]), float(jr[3]), float(jr[4])
                )
                if math.isfinite(actual) and math.isfinite(pred):
                    joined.append((tgt, h_, actual, pred, orig_e))
            except (TypeError, ValueError):
                continue
        settled_by_h: dict[int, int] = {}
        try:
            for rr in conn.execute(
                "SELECT horizon_min, COUNT(*) FROM master_settled_outcomes"
                + cnt_where + " GROUP BY horizon_min",
                cnt_params,
            ).fetchall():
                settled_by_h[safe_int(rr[0], -1)] = safe_int(rr[1], 0)
        except sqlite3.Error:
            settled_by_h = {}
        by_h: dict[str, dict[str, Any]] = {}
        for h in contracts.HORIZONS_MINUTES:
            rows_h = [x for x in joined if x[1] == int(h)]
            nz_h = [x for x in rows_h if abs(x[3]) > 1e-9 and abs(x[2]) > 1e-9]
            if rows_h:
                hits = [1.0 if ((p > 0) == (a > 0)) else 0.0 for _t, _hh, a, p, _o in nz_h]
                maes = [abs(p - a) for _t, _hh, a, p, _o in rows_h]
                by_h[str(int(h))] = {
                    "n_settled": int(settled_by_h.get(int(h), 0)),
                    "n_dir_eval": len(nz_h),
                    "dir_hit_rate": float(sum(hits) / len(hits)) if hits else 0.0,
                    "mae_bps": float(sum(maes) / len(maes)),
                }
            else:
                by_h[str(int(h))] = {
                    "n_settled": int(settled_by_h.get(int(h), 0)),
                    "n_dir_eval": 0,
                    "dir_hit_rate": 0.0, "mae_bps": 0.0,
                }
        out["by_horizon"] = by_h
        recent = joined[-int(out["recent_window"]):] if joined else []
        if recent:
            nz_r = [x for x in recent if abs(x[3]) > 1e-9 and abs(x[2]) > 1e-9]
            hits = [1.0 if ((p > 0) == (a > 0)) else 0.0 for _t, _h, a, p, _o in nz_r]
            maes = [abs(p - a) for _t, _h, a, p, _o in recent]
            out["n_dir_eval"] = len(nz_r)
            out["dir_hit_rate_recent"] = float(sum(hits) / len(hits)) if hits else 0.0
            out["mae_bps_recent"] = float(sum(maes) / len(maes))
        live_rows = [x for x in joined if x[4] >= 1797501600]
        live_nz = [x for x in live_rows if abs(x[3]) > 1e-9 and abs(x[2]) > 1e-9]
        out["live_recent"] = {
            "since_epoch": 1797501600,
            "n_eval": len(live_rows),
            "n_dir_eval": len(live_nz),
            "dir_hit_rate": (
                float(sum(1.0 for _t, _h, a, p, _o in live_nz if (p > 0) == (a > 0)) / len(live_nz))
                if live_nz else 0.0
            ),
            "mae_bps": (
                float(sum(abs(p - a) for _t, _h, a, p, _o in live_rows) / len(live_rows))
                if live_rows else 0.0
            ),
        }
    finally:
        if own and conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    return out



# ---------------------------------------------------------------------------
# C8 selective abstention threshold selection
# ---------------------------------------------------------------------------
def _select_side_threshold(
    side_conf: np.ndarray,
    side_hit5: np.ndarray,
    side_m5: np.ndarray,
    *,
    target_precision: float,
) -> tuple[float, bool, float]:
    ns = int(side_conf.size)
    if ns == 0:
        return 0.55, False, 0.0
    min_n = max(8, int(0.03 * ns)) if ns >= 40 else max(5, int(0.03 * ns))
    order = np.argsort(-side_conf, kind="stable")
    ss = side_conf[order]
    hh = side_hit5[order]
    mm = side_m5[order]
    cum_n5 = np.cumsum(mm.astype(np.int64))
    cum_hit5 = np.cumsum(hh.astype(np.int64))
    ends = np.nonzero(np.r_[ss[1:] != ss[:-1], True])[0]
    best_thr: float | None = None
    best_prec = 0.0
    best_prec_thr: float | None = None
    achieved = False
    for end in ends:
        cov = float(end + 1) / float(ns)
        n5 = int(cum_n5[end])
        if n5 < min_n or cov < 0.05 or cov > 0.55:
            continue
        prec = float(cum_hit5[end]) / float(n5)
        if prec > best_prec:
            best_prec = prec
            best_prec_thr = float(ss[end])
        if prec >= float(target_precision):
            best_thr = float(ss[end])
            achieved = True
    fallback_floor = max(0.58, float(target_precision) - 0.04)
    if best_thr is not None:
        return float(clip(best_thr, 0.53, 0.90)), True, float(best_prec)
    if best_prec >= fallback_floor and best_prec_thr is not None:
        return float(clip(best_prec_thr, 0.55, 0.90)), False, float(best_prec)
    fb = max(float(np.quantile(side_conf, 0.85)), fallback_floor)
    return float(clip(fb, fallback_floor, 0.90)), False, float(best_prec)


def _select_c8_thresholds(
    p_cal: np.ndarray,
    y: np.ndarray,
    actual: np.ndarray,
    *,
    target_precision: float = 0.68,
) -> dict[str, Any]:
    p = np.clip(np.asarray(p_cal, dtype=np.float64).reshape(-1), 1e-4, 1.0 - 1e-4)
    yy = np.asarray(y, dtype=np.float64).reshape(-1)
    a = np.asarray(actual, dtype=np.float64).reshape(-1)
    n = min(p.size, yy.size, a.size)
    p, yy, a = p[:n], yy[:n], a[:n]
    ok = np.isfinite(p) & np.isfinite(yy) & np.isfinite(a)
    p, yy, a = p[ok], yy[ok], a[ok]
    n = int(p.size)
    info: dict[str, Any] = {
        "target_precision": float(target_precision),
        "n_cal": n,
        "achieved": False,
        "confidence_thr": 0.54,
        "margin_thr": 0.08,
        "thr_up": 0.55,
        "thr_down": 0.55,
        "cal_hit_rate": 0.0,
        "cal_coverage": 0.0,
    }
    if n == 0:
        return info
    pred_up = p >= 0.5
    dirs = np.where(pred_up, 1.0, -1.0)
    m_nz = np.abs(a) > 1e-9
    hit_all = ((dirs * a) > 0.0) & m_nz

    up_mask = pred_up
    dn_mask = ~pred_up
    thr_up, ach_up, _prec_up = _select_side_threshold(
        p[up_mask], hit_all[up_mask], m_nz[up_mask], target_precision=target_precision
    )
    thr_dn, ach_dn, _prec_dn = _select_side_threshold(
        (1.0 - p)[dn_mask], hit_all[dn_mask], m_nz[dn_mask], target_precision=target_precision
    )
    fallback_floor = max(0.58, float(target_precision) - 0.04)
    info["thr_up"] = float(thr_up)
    info["thr_down"] = float(thr_dn)
    info["achieved_up"] = bool(ach_up)
    info["achieved_down"] = bool(ach_dn)
    info["cal_prec_up"] = float(_prec_up)
    info["cal_prec_down"] = float(_prec_dn)
    info["achieved"] = bool(ach_up or ach_dn)
    info["gate_ok_up"] = bool(ach_up or _prec_up >= fallback_floor)
    info["gate_ok_down"] = bool(ach_dn or _prec_dn >= fallback_floor)
    conf_thr = 0.5 * (thr_up + thr_dn)
    lo_conf = 0.53 if n >= 40 else 0.50
    lo_margin = 0.06 if n >= 40 else 0.0
    info["confidence_thr"] = float(clip(conf_thr, lo_conf, 0.90))
    info["margin_thr"] = float(clip(2.0 * info["confidence_thr"] - 1.0, lo_margin, 0.80))
    sel = np.where(pred_up, p >= thr_up, (1.0 - p) >= thr_dn)
    info["cal_coverage"] = float(np.mean(sel)) if n else 0.0
    if np.any(sel):
        m_sel = m_nz[sel]
        if np.any(m_sel):
            info["cal_hit_rate"] = float(np.mean(hit_all[sel][m_sel]))
    return info


def _default_relay_info(desk: str) -> dict[str, Any]:
    return {
        "desk_key": desk,
        "fresh": 0,
        "pred_log_bps": 0.0,
        "sigma_bps": 0.0,
        "confidence": 0.0,
        "direction": "UNAVAILABLE",
        "news_active": 0,
        "macro_active": 0,
        "is_weekend_closed": 0,
        "model_name": "",
    }


def _find_nonfinite_path(obj: Any, path: str = "$") -> str | None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            bad = _find_nonfinite_path(v, f"{path}.{k}")
            if bad:
                return bad
        return None
    if isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            bad = _find_nonfinite_path(v, f"{path}[{i}]")
            if bad:
                return bad
        return None
    if isinstance(obj, (float, np.floating)):
        fv = float(obj)
        if not math.isfinite(fv):
            return path
        return None
    if isinstance(obj, np.ndarray):
        if not bool(np.isfinite(obj).all()):
            return path
        return None
    return None



def _sqlite_rows(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
    cur = conn.execute(sql, tuple(params))
    cols = [d[0] for d in cur.description] if cur.description else []
    out: list[dict[str, Any]] = []
    for raw in cur.fetchall():
        if isinstance(raw, sqlite3.Row):
            out.append({k: raw[k] for k in raw.keys()})
        else:
            out.append(dict(zip(cols, raw)))
    return out


class MasterBrainEngine:
    """Production Central Master Brain engine (M2 + C4/C8 + Combo B)."""

    def __init__(self, bundle_state: Mapping[str, Any] | None = None) -> None:
        self.bundle_state: dict[str, Any] | None = (
            dict(bundle_state) if bundle_state is not None else None
        )

    @classmethod
    def from_state(cls, bundle_state: Mapping[str, Any]) -> "MasterBrainEngine":
        return cls(bundle_state)

    @staticmethod
    def empty_state() -> dict[str, Any]:
        cov = CausalCovarianceEngine()
        return {
            "schema_version": "v33_master_state_v1",
            "horizons": list(contracts.HORIZONS_MINUTES),
            "cov_engine": cov.to_state(),
            "conformal": {
                str(int(h)): VolStratifiedConformal().to_state()
                for h in contracts.HORIZONS_MINUTES
            },
            "directional": {
                "model_name": MODEL_C4_C8,
                "feature_names": list(FEATURE_NAMES),
                "xau_feature_indices": list(XAU_FEATURE_INDICES),
                "d_in": N_DIRECTIONAL_FEATURES,
                "mean": [0.0] * N_DIRECTIONAL_FEATURES,
                "std": [1.0] * N_DIRECTIONAL_FEATURES,
                "models": {},
                "platt": {},
                "temperature": {},
                "thresholds": {
                    str(int(h)): {
                        "confidence_thr": 0.55, "margin_thr": 0.10,
                        "achieved": False, "n_cal": 0,
                    }
                    for h in contracts.HORIZONS_MINUTES
                },
                "trained": {},
                "metrics": {},
            },
            "scorecard_meta": {},
            "meta": {},
        }

    def _require_state(self, bundle_state: Mapping[str, Any] | None = None) -> dict[str, Any]:
        state = bundle_state if bundle_state is not None else self.bundle_state
        if state is None:
            raise ValueError("MasterBrainEngine has no fitted bundle_state")
        return dict(state)



    def fit(
        self,
        *,
        master_db: Any | None = None,
        herat_db: Any | None = None,
        xau_db: Any | None = None,
        abshodeh_db: Any | None = None,
        grid_rows: Sequence[Mapping[str, Any]] | None = None,
        outcome_rows: Sequence[Mapping[str, Any]] | None = None,
        relay_rows: Sequence[Mapping[str, Any]] | None = None,
        pod_tables: Mapping[str, Any] | None = None,
        cutoff_epoch: int | None = None,
        max_origins: int | None = None,
        smoke: bool = False,
        epochs: int | None = None,
        verbose: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        t_start = time.perf_counter()
        cutoff = (
            int(cutoff_epoch) if cutoff_epoch is not None
            else int(time.time()) - int(contracts.PURGE_SEC)
        )
        conn: sqlite3.Connection | None = None
        try:
            if any(x is None for x in (grid_rows, outcome_rows, relay_rows)) and master_db is not None:
                try:
                    p = Path(str(master_db))
                    if p.exists():
                        conn = db_store.open_ro(p)
                except Exception:
                    conn = None
            if grid_rows is None:
                grid_rows = (
                    _sqlite_rows(conn, "SELECT * FROM master_decision_grid ORDER BY origin_epoch ASC")
                    if conn is not None else []
                )
            if outcome_rows is None:
                outcome_rows = (
                    _sqlite_rows(
                        conn,
                        "SELECT * FROM master_settled_outcomes "
                        "ORDER BY origin_epoch ASC, horizon_min ASC",
                    ) if conn is not None else []
                )
            if relay_rows is None:
                relay_rows = (
                    _sqlite_rows(
                        conn,
                        "SELECT * FROM desk_relay_signals WHERE tier IN ('B0_NUMERIC', 'DESK_HEAD_LIVE') "
                        "ORDER BY master_origin_epoch ASC, horizon_min ASC, desk_key ASC",
                    ) if conn is not None else []
                )
            if pod_tables is None:
                pod_tables = _read_pod_tables(herat_db, xau_db, abshodeh_db)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

        grid_rows = [dict(r) for r in (grid_rows or []) if isinstance(r, Mapping)]
        outcome_rows = [dict(r) for r in (outcome_rows or []) if isinstance(r, Mapping)]
        relay_rows = [dict(r) for r in (relay_rows or []) if isinstance(r, Mapping)]
        grid_by_origin = {safe_int(r.get("origin_epoch"), -1): r for r in grid_rows}
        grid_by_origin.pop(-1, None)

        outcomes_train = [
            o for o in outcome_rows
            if o.get("target_epoch") is not None
            and safe_int(o.get("target_epoch"), 10**18) < cutoff
        ]
        cov_outcomes = [
            o for o in outcomes_train
            if safe_int(o.get("is_bubble_valid"), 0) == 1
        ]

        xc_by_origin = {
            int(T): safe_int(g.get("xau_is_weekend_closed"), _is_xau_closed(int(T)))
            for T, g in grid_by_origin.items()
        }
        relays_map = _relays_map_from_rows(relay_rows, xc_by_origin)
        relay_pred_lookup: dict[tuple[int, int, str], float] = {}
        for (origin, h), per_desk in relays_map.items():
            for desk, info in per_desk.items():
                if safe_int(info.get("fresh"), 0) == 1:
                    relay_pred_lookup[(int(origin), int(h), desk)] = safe_float(
                        info.get("pred_log_bps"), 0.0
                    )
        # Anchor OOF-safe covariance engine <= C4's 60% val split; refit final cov_engine on full purged train.
        cal_cov_outcomes = cov_outcomes
        cov_cal_split_used = False
        cal_start_ep: int | None = None
        if len(cov_outcomes) >= 120:
            all_origs = sorted({
                safe_int(o.get("origin_epoch"), -1)
                for o in outcomes_train
                if safe_int(o.get("origin_epoch"), -1) > 0 and safe_int(o.get("is_price_valid"), 0) == 1
            })
            if len(all_origs) >= 40:
                cal_start_ep = all_origs[int(0.60 * (len(all_origs) - 1))]
                sub_cov = [o for o in cov_outcomes if safe_int(o.get("target_epoch"), 10**18) < cal_start_ep]
                if len(sub_cov) >= MIN_COV_ROWS:
                    cal_cov_outcomes = sub_cov
                    cov_cal_split_used = True
        cov_engine_cal = CausalCovarianceEngine().fit(
            cal_cov_outcomes, grid_by_origin, relay_pred_lookup=relay_pred_lookup
        )
        cov_engine = CausalCovarianceEngine().fit(
            cov_outcomes, grid_by_origin, relay_pred_lookup=relay_pred_lookup
        )
        scorecard_train = MasterDeskScorecard.from_rows(outcomes_train, relay_pred_lookup)

        valid_map: dict[tuple[int, int], dict[str, Any]] = {}
        for o in outcomes_train:
            if safe_int(o.get("is_price_valid"), 0) != 1:
                continue
            actual = o.get("actual_price_log_bps")
            if actual is None or not math.isfinite(safe_float(actual, float("nan"))):
                continue
            origin = safe_int(o.get("origin_epoch"), -1)
            h = safe_int(o.get("horizon_min"), -1)
            if origin not in grid_by_origin or h not in contracts.HORIZONS_MINUTES:
                continue
            valid_map[(origin, h)] = o

        origins_candidates = sorted({int(k[0]) for k in valid_map.keys()})
        fresh_relay_origins = {
            int(o)
            for (o, _h), per in relays_map.items()
            if any(safe_int(inf.get("fresh"), 0) == 1 for inf in per.values())
        }
        if len(fresh_relay_origins) >= 80:
            origins_candidates = [
                o for o in origins_candidates if o in fresh_relay_origins
            ]
        if smoke and max_origins is None:
            max_origins = 240
        if (max_origins is not None and int(max_origins) > 0
                and len(origins_candidates) > int(max_origins)):
            sel = np.linspace(
                0, len(origins_candidates) - 1, int(max_origins)
            ).astype(np.int64)
            sel = np.unique(sel)
            origins_candidates = [origins_candidates[int(i)] for i in sel]

        market_hist = _MarketHistory(grid_rows)
        horizons = list(contracts.HORIZONS_MINUTES)
        X_rows: list[np.ndarray] = []
        y_rows: list[int] = []
        w_rows: list[float] = []
        actual_rows: list[float] = []
        target_rows: list[float] = []
        origin_rows: list[int] = []
        horizon_rows: list[int] = []
        conf_res: dict[int, list[float]] = {int(h): [] for h in horizons}
        conf_vol: dict[int, list[float]] = {int(h): [] for h in horizons}
        conf_res_all: dict[int, list[float]] = {int(h): [] for h in horizons}
        conf_vol_all: dict[int, list[float]] = {int(h): [] for h in horizons}



        for T in origins_candidates:
            T_i = int(T)
            g = grid_by_origin.get(T_i) or {}
            gi = market_hist.origin_to_idx.get(T_i)
            if gi is None:
                continue
            xc = int(xc_by_origin.get(T_i, _is_xau_closed(T_i)))
            regime = str(g.get("weekend_regime") or _weekend_regime_for_epoch(T_i, xc))
            market_feats = market_hist.features_at(gi)
            sc_at = scorecard_train.score_at(T_i)
            relays_by_h: dict[int, dict[str, dict[str, Any]]] = {}
            for h in horizons:
                per = relays_map.get((T_i, int(h))) or {}
                relays_by_h[int(h)] = {
                    desk: per.get(desk) or _default_relay_info(desk) for desk in DESKS
                }
            pods_by_h = _pods_from_tables_at(pod_tables, T_i, xc)
            bubble_level = safe_float(
                g.get("bubble_level_bps"), market_feats.get("bubble_level_bps", 0.0)
            )
            for h in horizons:
                h_i = int(h)
                outcome = valid_map.get((T_i, h_i))
                if outcome is None:
                    continue
                actual = safe_float(outcome.get("actual_price_log_bps"), 0.0)
                target_ep = safe_float(outcome.get("target_epoch"), 0.0)
                relays_h = relays_by_h.get(h_i) or {}
                m2 = _m2_from_relays(
                    cov_engine_cal, sc_at, relays_h, regime, xc, bubble_level, h=h_i
                )
                pred_m2 = safe_float(m2.get("pred_log_bps"), 0.0)
                sig_m2 = max(SIGMA_FLOOR_BPS, safe_float(m2.get("sigma_cov_bps"), SIGMA_FLOOR_BPS))
                resid_abs = abs(actual - pred_m2)
                is_oos_cov = (not cov_cal_split_used) or (cal_start_ep is None) or (T_i >= cal_start_ep)
                if is_oos_cov:
                    conf_res_all[h_i].append(resid_abs)
                    conf_vol_all[h_i].append(sig_m2)
                has_rel = any(
                    safe_int((relays_h.get(d) or {}).get("fresh"), 0) == 1
                    for d in DESKS if not (d == "XAU" and xc == 1)
                )
                if has_rel and is_oos_cov:
                    conf_res[h_i].append(resid_abs)
                    conf_vol[h_i].append(sig_m2)
                # Exclude exact-zero returns from binary directional classifier only (kept in conformal above).
                if actual == 0.0:
                    continue
                feat = _assemble_directional_features(
                    market_feats, relays_by_h, h_i, pods_by_h, sc_at, m2,
                    {"xau_is_weekend_closed": xc},
                )
                X_rows.append(feat)
                y_rows.append(1 if actual > 0.0 else 0)
                w_rows.append(float(clip(math.log1p(abs(actual) / 10.0), 0.25, 3.0)))
                actual_rows.append(float(actual))
                target_rows.append(float(target_ep))
                origin_rows.append(T_i)
                horizon_rows.append(h_i)
        if verbose:
            print(f"[master_brain.fit] rows={len(X_rows)} origins={len(origins_candidates)} "
                  f"cutoff={cutoff} t={time.perf_counter() - t_start:.2f}s", flush=True)



        n_dir = len(X_rows)
        if n_dir > 0:
            X_raw = np.vstack(X_rows).astype(np.float64)
            X_raw = np.where(np.isfinite(X_raw), X_raw, 0.0)
            mean = X_raw.mean(axis=0)
            std = X_raw.std(axis=0)
            std = np.where(np.isfinite(std) & (std > 1e-6), std, 1.0)
            Xs = np.clip((X_raw - mean) / std, -10.0, 10.0)
        else:
            X_raw = np.zeros((0, N_DIRECTIONAL_FEATURES), dtype=np.float64)
            Xs = np.zeros((0, N_DIRECTIONAL_FEATURES), dtype=np.float64)
            mean = np.zeros(N_DIRECTIONAL_FEATURES, dtype=np.float64)
            std = np.ones(N_DIRECTIONAL_FEATURES, dtype=np.float64)

        y_arr = np.asarray(y_rows, dtype=np.int64)
        w_arr = np.asarray(w_rows, dtype=np.float64)
        actual_arr = np.asarray(actual_rows, dtype=np.float64)
        target_arr = np.asarray(target_rows, dtype=np.float64)
        origin_arr = np.asarray(origin_rows, dtype=np.int64)
        horizon_arr = np.asarray(horizon_rows, dtype=np.int64)
        epoch_count = int(epochs) if epochs is not None else (6 if smoke else 12)
        c8_targets = {30: 0.62, 60: 0.64, 120: 0.64, 240: 0.66}

        directional: dict[str, Any] = {
            "model_name": MODEL_C4_C8,
            "feature_names": list(FEATURE_NAMES),
            "xau_feature_indices": list(XAU_FEATURE_INDICES),
            "d_in": int(N_DIRECTIONAL_FEATURES),
            "mean": [float(x) for x in mean],
            "std": [float(x) for x in std],
            "per_h_mean": {},
            "per_h_std": {},
            "models": {},
            "platt": {},
            "platt_input": "logit",
            "temperature": {},
            "thresholds": {},
            "enforce_achieved_gate": True,
            "trained": {},
            "metrics": {},
        }

        for h in horizons:
            h_i = int(h)
            tgt_prec = float(c8_targets.get(h_i, 0.64))
            idx = np.nonzero(horizon_arr == h_i)[0]
            thresholds = {
                "confidence_thr": 0.55, "margin_thr": 0.10,
                "achieved": False, "gate_ok_up": False, "gate_ok_down": False,
                "n_cal": 0, "cal_hit_rate": 0.0,
                "cal_coverage": 0.0, "target_precision": tgt_prec,
            }
            if idx.size < 8 or int(np.unique(y_arr[idx]).size) < 2:
                directional["trained"][str(h_i)] = False
                directional["thresholds"][str(h_i)] = thresholds
                directional["metrics"][str(h_i)] = {
                    "n_total": int(idx.size), "reason": "insufficient_rows_or_classes",
                }
                continue
            order = np.argsort(origin_arr[idx], kind="stable")
            idx = idx[order]
            unique_orig = np.unique(origin_arr[idx])
            # Purged 4-way split: 60% train / 14% early-stop val / 13% platt / 13% thresh
            use_4way = False
            use_holdout = False
            fit_mask = np.ones(idx.size, dtype=bool)
            val_mask = np.ones(idx.size, dtype=bool)
            platt_mask = np.ones(idx.size, dtype=bool)
            thr_mask = np.ones(idx.size, dtype=bool)
            if unique_orig.size >= 40 and idx.size >= 80:
                val_start = int(unique_orig[int(0.60 * (unique_orig.size - 1))])
                platt_start = int(unique_orig[int(0.74 * (unique_orig.size - 1))])
                thr_start = int(unique_orig[int(0.87 * (unique_orig.size - 1))])
                tm = (origin_arr[idx] < val_start) & (
                    np.isfinite(target_arr[idx]) & (target_arr[idx] < float(val_start))
                )
                vm = (origin_arr[idx] >= val_start) & (origin_arr[idx] < platt_start) & (
                    np.isfinite(target_arr[idx]) & (target_arr[idx] < float(platt_start))
                )
                pm = (origin_arr[idx] >= platt_start) & (origin_arr[idx] < thr_start) & (
                    np.isfinite(target_arr[idx]) & (target_arr[idx] < float(thr_start))
                )
                thm = origin_arr[idx] >= thr_start
                if (int(tm.sum()) >= 20 and int(vm.sum()) >= 8
                        and int(pm.sum()) >= 8 and int(thm.sum()) >= 8
                        and int(np.unique(y_arr[idx][tm]).size) >= 2
                        and int(np.unique(y_arr[idx][pm]).size) >= 2):
                    fit_mask, val_mask, platt_mask, thr_mask = tm, vm, pm, thm
                    use_4way = True
                    use_holdout = True
            if not use_4way and unique_orig.size >= 10 and idx.size >= 40:
                val_start = int(unique_orig[int(0.80 * (unique_orig.size - 1))])
                tm = (origin_arr[idx] < val_start) & (
                    np.isfinite(target_arr[idx]) & (target_arr[idx] < float(val_start))
                )
                vm = origin_arr[idx] >= val_start
                if (int(tm.sum()) >= 20 and int(vm.sum()) >= 10
                        and int(np.unique(y_arr[idx][tm]).size) >= 2):
                    fit_mask = tm
                    val_mask = platt_mask = thr_mask = vm
                    use_holdout = True
            # Per-horizon train-only standardization (zero val/cal leakage)
            X_fit_raw = X_raw[idx[fit_mask]]
            h_mean = X_fit_raw.mean(axis=0)
            h_std = X_fit_raw.std(axis=0)
            h_std = np.where(np.isfinite(h_std) & (h_std > 1e-6), h_std, 1.0)
            Xh_s = np.clip((X_raw[idx] - h_mean) / h_std, -10.0, 10.0)
            directional["per_h_mean"][str(h_i)] = [float(x) for x in h_mean]
            directional["per_h_std"][str(h_i)] = [float(x) for x in h_std]

            X_fit = Xh_s[fit_mask]
            y_fit = y_arr[idx[fit_mask]]
            w_fit = _balanced_weights(y_fit, w_arr[idx[fit_mask]])
            if use_holdout:
                X_val = Xh_s[val_mask]
                y_val = y_arr[idx[val_mask]]
                w_val = _balanced_weights(y_val, w_arr[idx[val_mask]])
            else:
                X_val = y_val = w_val = None
            model, train_info = _train_c4_resmlp(
                X_fit, y_fit, w_fit, X_val, y_val, w_val,
                epochs=epoch_count, seed=42 + h_i, batch_size=512, patience=4,
            )
            if model is None:
                directional["trained"][str(h_i)] = False
                directional["thresholds"][str(h_i)] = thresholds
                directional["metrics"][str(h_i)] = {
                    "n_total": int(idx.size), "train": train_info,
                }
                continue
            # Unweighted logit Platt fit on dedicated purged platt slice so probabilities reflect true precision
            z_platt = _predict_c4_logits(model, Xh_s[platt_mask])
            y_pl = y_arr[idx[platt_mask]]
            platt = PlattCalibrator().fit(z_platt, y_pl)
            # Threshold selection on dedicated purged threshold slice
            z_thr = _predict_c4_logits(model, Xh_s[thr_mask])
            p_cal = np.clip(platt.predict(z_thr), 1e-4, 1.0 - 1e-4)
            thr_idx = idx[thr_mask]
            thresholds = _select_c8_thresholds(
                p_cal, y_arr[thr_idx], actual_arr[thr_idx], target_precision=tgt_prec
            )
            p_up_dir = p_cal >= 0.5
            y_bin = y_arr[thr_idx] >= 0.5
            acc = float(np.mean(p_up_dir == y_bin)) if p_cal.size else 0.0
            m5 = np.abs(actual_arr[thr_idx]) >= 5.0
            hit_raw = ((np.where(p_up_dir, 1.0, -1.0) * actual_arr[thr_idx]) > 0.0) & m5
            hr5 = float(np.mean(hit_raw[m5])) if np.any(m5) else 0.0
            directional["models"][str(h_i)] = _model_state_to_lists(model)
            directional["platt"][str(h_i)] = platt.to_state()
            directional["temperature"][str(h_i)] = 1.0
            directional["thresholds"][str(h_i)] = thresholds
            directional["trained"][str(h_i)] = True
            directional["metrics"][str(h_i)] = {
                "n_total": int(idx.size),
                "n_fit": int(fit_mask.sum()),
                "n_val": int(val_mask.sum()),
                "n_platt": int(platt_mask.sum()),
                "n_cal": int(thr_mask.sum()),
                "use_4way": bool(use_4way),
                "use_holdout": bool(use_holdout),
                "train": train_info,
                "cal_accuracy": acc,
                "cal_hit_rate_5bps": hr5,
                "thresholds": thresholds,
            }
            if verbose:
                print(f"[master_brain.fit] h={h_i} trained n={idx.size} 4way={use_4way} "
                      f"acc={acc:.3f} thr={thresholds.get('confidence_thr')} "
                      f"ach={thresholds.get('achieved')}", flush=True)



        conformal_state: dict[str, Any] = {}
        for h in horizons:
            h_i = int(h)
            use_rel = len(conf_res.get(h_i, [])) >= 5
            res_arr = conf_res[h_i] if use_rel else conf_res_all.get(h_i, [])
            vol_arr = conf_vol[h_i] if use_rel else conf_vol_all.get(h_i, [])
            conf = VolStratifiedConformal().fit(res_arr, vol_arr)
            conformal_state[str(h_i)] = conf.to_state()

        state = {
            "schema_version": "v33_master_state_v1",
            "horizons": [int(h) for h in horizons],
            "cov_engine": cov_engine.to_state(),
            "conformal": conformal_state,
            "directional": directional,
            "scorecard_meta": {
                "n_outcomes_train": int(len(outcomes_train)),
                "n_outcomes_valid": int(len(valid_map)),
                "n_relay_rows": int(len(relay_rows)),
            },
            "meta": {
                "trained_at_utc": contracts.utc_now_iso(),
                "cutoff_epoch": int(cutoff),
                "max_origins": None if max_origins is None else int(max_origins),
                "smoke": bool(smoke),
                "epochs": int(epoch_count),
                "n_grid_rows": int(len(grid_rows)),
                "n_outcomes_train": int(len(outcomes_train)),
                "n_directional_rows": int(n_dir),
                "n_origins_selected": int(len(origins_candidates)),
                "cov_cal_split_used": bool(cov_cal_split_used),
                "cov_audit": cov_engine.audit,
                "fit_runtime_sec": float(time.perf_counter() - t_start),
            },
        }
        self.bundle_state = state
        return state



    def predict_origin(
        self,
        T: int,
        desk_results: Mapping[str, Any],
        live_data: Mapping[str, Any] | None = None,
        master_conn: sqlite3.Connection | None = None,
        master_db_path: Any | None = None,
        *,
        use_llm: bool = False,
        api_key: str | None = None,
        env_path: Any | None = None,
        model_id: str | None = None,
        daily_budget_usd: float = DEFAULT_LLM_DAILY_BUDGET_USD,
        runtime_conn: sqlite3.Connection | None = None,
        runtime_db_path: Any | None = None,
        budget_conn: sqlite3.Connection | None = None,
        budget_db_path: Any | None = None,
        http_call: Any | None = None,
        utc_date: str | None = None,
        scorecard_snapshot: Mapping[str, Any] | None = None,
        master_db: Any | None = None,
        bundle_state: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        state = self._require_state(bundle_state)
        T_i = int(T)
        resolved_model = desk_common.validate_llm_model_id(
            model_id if model_id is not None else contracts.V33_MASTER_LLM_MODEL_ID
        )
        if master_db_path is None:
            master_db_path = master_db
        norm_results: dict[str, Any] = {}
        for k, v in (desk_results or {}).items():
            if isinstance(v, Mapping):
                norm_results[str(k).strip().upper()] = v
        xau_closed = _is_xau_closed(T_i)
        oral_conn: sqlite3.Connection | None = None
        read_conn = master_conn
        if read_conn is None and master_db_path is not None:
            try:
                p = Path(str(master_db_path))
                if p.exists():
                    oral_conn = db_store.open_ro(p)
                    read_conn = oral_conn
            except Exception:
                read_conn = None
        try:
            grid_row = _build_master_grid_row(T_i, norm_results, read_conn)
            history_rows: list[dict[str, Any]] = []
            if read_conn is not None:
                try:
                    history_rows = _sqlite_rows(
                        read_conn,
                        "SELECT * FROM master_decision_grid "
                        "WHERE origin_epoch >= ? AND origin_epoch <= ? "
                        "ORDER BY origin_epoch ASC",
                        (T_i - 10 * 86400, T_i),
                    )
                except sqlite3.Error:
                    history_rows = []
            if not history_rows:
                history_rows = [dict(grid_row)]
            market_hist = _MarketHistory.for_prediction(history_rows, grid_row)
            market_feats = (
                market_hist.features_at(len(market_hist.origins) - 1)
                if len(market_hist.origins) else {}
            )
            sc_at = _scorecard_scores_from_conn(read_conn, T_i)
            relay_rows = _build_relay_rows_from_desk_results(norm_results, T_i, xau_closed)
            relays_map = _relays_map_from_rows(relay_rows, {T_i: xau_closed})
            relays_by_h: dict[int, dict[str, dict[str, Any]]] = {}
            for h in contracts.HORIZONS_MINUTES:
                per = relays_map.get((T_i, int(h))) or {}
                relays_by_h[int(h)] = {
                    desk: per.get(desk) or _default_relay_info(desk) for desk in DESKS
                }
            pods_by_h = _pods_from_live_results_at(norm_results, T_i, xau_closed)
            cov_engine = CausalCovarianceEngine.from_state(state.get("cov_engine"))
            directional = state.get("directional") or {}
            mean = np.asarray(
                directional.get("mean") or [0.0] * N_DIRECTIONAL_FEATURES, dtype=np.float64
            )
            std = np.asarray(
                directional.get("std") or [1.0] * N_DIRECTIONAL_FEATURES, dtype=np.float64
            )
            if mean.size != N_DIRECTIONAL_FEATURES or std.size != N_DIRECTIONAL_FEATURES:
                mean = np.zeros(N_DIRECTIONAL_FEATURES, dtype=np.float64)
                std = np.ones(N_DIRECTIONAL_FEATURES, dtype=np.float64)
            std = np.where(np.isfinite(std) & (std > 1e-6), std, 1.0)
            bubble_level = safe_float(grid_row.get("bubble_level_bps"), 0.0)
            regime = str(
                grid_row.get("weekend_regime") or _weekend_regime_for_epoch(T_i, xau_closed)
            )
            conformal_state = state.get("conformal") or {}
            m2_rows: list[dict[str, Any]] = []
            dir_rows: list[dict[str, Any]] = []
            m2_by_h: dict[int, dict[str, Any]] = {}
            c4_by_h: dict[int, dict[str, Any]] = {}
            m2_contribs_by_h: dict[int, tuple[float, float, float, float]] = {}


            for h in contracts.HORIZONS_MINUTES:
                h_i = int(h)
                relays_h = relays_by_h.get(h_i) or {}
                m2_core = _m2_from_relays(
                    cov_engine, sc_at, relays_h, regime, xau_closed, bubble_level, h=h_i
                )
                pred = safe_float(m2_core.get("pred_log_bps"), 0.0)
                sigma_cov = max(
                    SIGMA_FLOOR_BPS, safe_float(m2_core.get("sigma_cov_bps"), SIGMA_FLOOR_BPS)
                )
                conf_obj = VolStratifiedConformal.from_state(conformal_state.get(str(h_i)))
                q10, q50, q90, hw = conf_obj.interval(pred, sigma_cov)
                if not (q10 <= q50 <= q90):
                    q10, q50, q90 = sorted([q10, q50, q90])
                if conf_obj.mode == "empirical_tercile_v34":
                    sigma_bps = max(SIGMA_FLOOR_BPS, 0.50 * sigma_cov, hw / NORM_80_Z)
                else:
                    sigma_bps = max(SIGMA_FLOOR_BPS, sigma_cov, hw / NORM_80_Z)
                deadband = float(contracts.DEADBANDS_BPS.get(h_i, 15.0))
                p_up_m2, p_range_m2, p_down_m2 = _directional_probs(pred, sigma_bps, deadband)
                conf_m2 = _signal_confidence(pred, sigma_bps)
                contribs = (
                    safe_float(m2_core.get("herat_contrib_bps"), 0.0),
                    safe_float(m2_core.get("xau_contrib_bps"), 0.0),
                    safe_float(m2_core.get("bubble_contrib_bps"), 0.0),
                    safe_float(m2_core.get("reconcile_contrib_bps"), 0.0),
                )
                m2_contribs_by_h[h_i] = contribs
                sc_payload = {k: v for k, v in sc_at.items() if k != "_meta"}
                payload_m2 = {
                    "model_family": MODEL_M2,
                    "scorecard": sc_payload,
                    "conformal_hw_bps": float(hw),
                    "conformal_n_cal": int(conf_obj.n_cal),
                    "xau_weekend_zeroed": bool(xau_closed),
                    "relay_fresh": {
                        d: safe_int((relays_h.get(d) or {}).get("fresh"), 0) for d in DESKS
                    },
                }
                m2_row = _assemble_master_signal_row(
                    MODEL_M2, grid_row, h_i, pred, q10, q50, q90,
                    sigma_bps, conf_m2, contribs, payload_m2,
                )
                m2_rows.append(m2_row)
                m2_by_h[h_i] = m2_row


                saved_xau_idx = directional.get("xau_feature_indices")
                feat = _assemble_directional_features(
                    market_feats, relays_by_h, h_i, pods_by_h, sc_at, m2_core,
                    {"xau_is_weekend_closed": xau_closed},
                    zero_xau_indices=saved_xau_idx if isinstance(saved_xau_idx, Sequence) else None,
                )
                ph_m = (directional.get("per_h_mean") or {}).get(str(h_i))
                ph_s = (directional.get("per_h_std") or {}).get(str(h_i))
                if ph_m is not None and ph_s is not None and len(ph_m) == N_DIRECTIONAL_FEATURES:
                    hm = np.asarray(ph_m, dtype=np.float64)
                    hs = np.asarray(ph_s, dtype=np.float64)
                    hs = np.where(np.isfinite(hs) & (hs > 1e-6), hs, 1.0)
                    xs = np.clip((feat - hm) / hs, -10.0, 10.0)
                else:
                    xs = np.clip((feat - mean) / std, -10.0, 10.0)
                trained = bool(directional.get("trained", {}).get(str(h_i), False))
                p_raw = 0.5
                p_cal = 0.5
                if trained and str(h_i) in (directional.get("models") or {}):
                    model = _model_from_state_lists(
                        directional["models"][str(h_i)],
                        safe_int(directional.get("d_in"), N_DIRECTIONAL_FEATURES),
                    )
                    if model is not None:
                        z = _predict_c4_logits(model, xs.reshape(1, -1))
                        temp = safe_float(
                            (directional.get("temperature") or {}).get(str(h_i)), 1.0
                        )
                        temp = temp if temp > 1e-6 else 1.0
                        z_scaled = float(z[0]) / temp if z.size else 0.0
                        p_raw = float(_sigmoid(z_scaled))
                        platt = PlattCalibrator.from_state(
                            (directional.get("platt") or {}).get(str(h_i))
                        )
                        platt_in = z_scaled if directional.get("platt_input") == "logit" else p_raw
                        p_cal = float(
                            np.clip(platt.predict(np.asarray([platt_in]))[0], 1e-4, 1 - 1e-4)
                        )
                    else:
                        trained = False
                if not trained:
                    denom_dir = p_up_m2 + p_down_m2
                    p_cal = float(
                        np.clip(p_up_m2 / denom_dir if denom_dir > 1e-9 else 0.5, 1e-4, 1 - 1e-4)
                    )
                    p_raw = p_cal
                thresholds = (directional.get("thresholds") or {}).get(str(h_i)) or {}
                conf_thr = safe_float(thresholds.get("confidence_thr"), 0.55)
                margin_thr = safe_float(thresholds.get("margin_thr"), 0.10)
                side_is_up = p_cal >= 0.5
                conf_dir = max(p_cal, 1.0 - p_cal)
                margin = abs(2.0 * p_cal - 1.0)
                enforce_gate = bool(directional.get("enforce_achieved_gate", False))
                side_gate_key = "gate_ok_up" if side_is_up else "gate_ok_down"
                side_gate_ok = bool(thresholds.get(side_gate_key, thresholds.get("achieved", True)))
                if enforce_gate and not side_gate_ok:
                    direction = "ABSTAIN"
                    abstain_reason = "GATE_NOT_ACHIEVED"
                elif "thr_up" in thresholds or "thr_down" in thresholds:
                    side_thr = safe_float(
                        thresholds.get("thr_up") if side_is_up else thresholds.get("thr_down"),
                        conf_thr,
                    )
                    if conf_dir < side_thr - 1e-12:
                        direction = "ABSTAIN"
                        abstain_reason = "LOW_CONFIDENCE"
                    else:
                        direction = "UP" if side_is_up else "DOWN"
                        abstain_reason = None
                elif conf_dir < conf_thr - 1e-12:
                    direction = "ABSTAIN"
                    abstain_reason = "LOW_CONFIDENCE"
                elif margin < margin_thr - 1e-12:
                    direction = "ABSTAIN"
                    abstain_reason = "LOW_MARGIN"
                else:
                    direction = "UP" if side_is_up else "DOWN"
                    abstain_reason = None
                p_flat = float(clip(p_range_m2, 0.0, 1.0))
                if direction in ("UP", "DOWN") and conf_dir > 0.501:
                    # Keep 3-way probabilities non-contradictory with emitted UP/DOWN direction
                    max_flat = max(0.0, (conf_dir / (1.0 + conf_dir)) - 0.005)
                    p_flat = min(p_flat, max_flat)
                p_up_final = (1.0 - p_flat) * p_cal
                p_down_final = (1.0 - p_flat) * (1.0 - p_cal)
                tot_p = p_up_final + p_down_final + p_flat
                if tot_p > 0.0 and math.isfinite(tot_p):
                    p_up_final /= tot_p
                    p_down_final /= tot_p
                    p_flat = max(0.0, 1.0 - p_up_final - p_down_final)
                dir_row = _assemble_directional_row(
                    grid_row, h_i, m2_row, direction, p_up_final, p_down_final, p_flat,
                    conf_dir, margin, abstain_reason,
                    payload_extra={
                        "trained": bool(trained),
                        "raw_model_prob": float(p_raw),
                        "thresholds": thresholds,
                    },
                )
                dir_rows.append(dir_row)
                c4_by_h[h_i] = {
                    "model_name": MODEL_C4_C8,
                    "direction": direction,
                    "direction_fa": _direction_fa(direction),
                    "p_up": float(p_up_final),
                    "p_down": float(p_down_final),
                    "p_flat": float(p_flat),
                    "confidence": float(conf_dir),
                    "margin": float(margin),
                    "abstain_reason": abstain_reason,
                }


            combo_b_rows: list[dict[str, Any]] = []
            combo_b_snapshot: dict[str, dict[str, Any]] = {}
            llm_calls = 0
            llm_error: str | None = None
            llm_spend_today = 0.0
            effective_model = resolved_model
            if use_llm:
                b0_map = {}
                for h in contracts.HORIZONS_MINUTES:
                    row = m2_by_h.get(int(h)) or {}
                    sig = max(SIGMA_FLOOR_BPS, safe_float(row.get("sigma_bps"), SIGMA_FLOOR_BPS))
                    b0_map[str(int(h))] = {
                        "pred_bps": safe_float(row.get("pred_return_log_bps"), 0.0),
                        "q10_bps": safe_float(row.get("q10_log_bps"), 0.0),
                        "q50_bps": safe_float(row.get("q50_log_bps"), 0.0),
                        "q90_bps": safe_float(row.get("q90_log_bps"), 0.0),
                        "sigma_bps": sig,
                        "max_abs_bps": float(2.0 * sig),
                    }
                desk_dossier: dict[str, Any] = {}
                desk_news_alerts: list[dict[str, Any]] = []
                for dk in DESKS:
                    dres = norm_results.get(dk) or {}
                    dmeta = dres.get("meta") if isinstance(dres.get("meta"), Mapping) else {}
                    dllm = dmeta.get("llm") if isinstance(dmeta.get("llm"), Mapping) else {}
                    d_per_h: dict[str, Any] = {}
                    d_combo_h: dict[str, Any] = {}
                    dtables = dres.get("tables") if isinstance(dres.get("tables"), Mapping) else {}
                    brain_rows = dres.get("desk_brain_signals") or dtables.get("desk_brain_signals") or []
                    for hh in contracts.HORIZONS_MINUTES:
                        inf = (relays_by_h.get(int(hh)) or {}).get(dk) or {}
                        d_per_h[str(int(hh))] = {
                            "pred_bps": round(safe_float(inf.get("pred_log_bps"), 0.0), 3),
                            "sigma_bps": round(safe_float(inf.get("sigma_bps"), 0.0), 3),
                            "dir": str(inf.get("direction") or ""),
                        }
                        if bool(dllm.get("used")) and isinstance(brain_rows, Sequence):
                            for br in brain_rows:
                                if isinstance(br, Mapping) and safe_int(br.get("horizon_min"), -1) == int(hh):
                                    if "COMBO" in str(br.get("model_name") or "").upper():
                                        d_combo_h[str(int(hh))] = {
                                            "pred_bps": round(safe_float(br.get("pred_return_bps"), 0.0), 3),
                                            "dir": str(br.get("direction") or ""),
                                        }
                                        break
                    desk_dossier[dk] = {
                        "tier": str(dllm.get("tier") or "B0_NUMERIC"),
                        "reason_fa": str(dllm.get("reason_fa") or "")[:240],
                        "news_active": safe_int(dmeta.get("news_active"), 0),
                        "macro_active": safe_int(dmeta.get("macro_active"), 0),
                        "horizons": d_per_h,
                        "combo_b_advisory": d_combo_h,
                    }
                    # Extract active AI news from desk pod3 payload if available
                    p3_rows = dtables.get("pod3_news_signals") or []
                    if p3_rows and isinstance(p3_rows[0], Mapping):
                        try:
                            p3_pl = json.loads(str(p3_rows[0].get("payload_json") or "{}"))
                            top_n = p3_pl.get("top_active_news") or []
                            if isinstance(top_n, list) and top_n:
                                desk_news_alerts.append({"desk": dk, "top": top_n[:3]})
                        except Exception:
                            pass
                m2_contribs_dossier = {
                    str(int(hh)): {
                        "herat": round(m2_contribs_by_h.get(int(hh), (0, 0, 0, 0))[0], 3),
                        "xau": round(m2_contribs_by_h.get(int(hh), (0, 0, 0, 0))[1], 3),
                        "bubble": round(m2_contribs_by_h.get(int(hh), (0, 0, 0, 0))[2], 3),
                    }
                    for hh in contracts.HORIZONS_MINUTES
                }
                dossier = {
                    "desk": "MASTER",
                    "clock": {
                        "session_phase": grid_row.get("session_phase"),
                        "weekend_regime": grid_row.get("weekend_regime"),
                        "xau_is_weekend_closed": int(xau_closed),
                    },
                    "spot_abshodeh_toman": grid_row.get("spot_abshodeh_toman"),
                    "bubble_level_bps": bubble_level,
                    "desks_summary": desk_dossier,
                    "m2_leg_contribs_bps": m2_contribs_dossier,
                    "active_news_alerts": desk_news_alerts,
                    "scorecard": {k: v for k, v in sc_at.items() if k != "_meta"},
                    "c4_c8": c4_by_h,
                }
                try:
                    llm_out = desk_common.call_desk_head_llm(
                        "MASTER", T_i, b0_map, dossier,
                        use_llm=True, api_key=api_key, env_path=env_path,
                        model_id=resolved_model, daily_budget_usd=daily_budget_usd,
                        runtime_conn=runtime_conn if runtime_conn is not None else master_conn,
                        runtime_db_path=(
                            runtime_db_path if runtime_db_path is not None else master_db_path
                        ),
                        budget_conn=budget_conn,
                        budget_db_path=budget_db_path,
                        http_call=http_call, max_tokens=LLM_MAX_TOKENS,
                        timeout_sec=LLM_TIMEOUT_SEC, utc_date=utc_date,
                    )
                except Exception as exc:
                    llm_out = {
                        "used": False, "tier": "B0_NUMERIC",
                        "error": f"llm_call_exception: {type(exc).__name__}",
                        "llm_calls": 0, "spend_usd_today": 0.0,
                    }
                llm_calls = safe_int(llm_out.get("llm_calls"), 0)
                llm_error = llm_out.get("error")
                llm_spend_today = safe_float(llm_out.get("spend_usd_today"), 0.0)
                effective_model = str(llm_out.get("model_id") or resolved_model)


                if llm_out.get("used"):
                    llm_preds = llm_out.get("predictions") or {}
                    for h in contracts.HORIZONS_MINUTES:
                        h_i = int(h)
                        lp = llm_preds.get(str(h_i)) or {}
                        m2_row = m2_by_h.get(h_i) or {}
                        pred = safe_float(
                            lp.get("pred_bps"),
                            safe_float(m2_row.get("pred_return_log_bps"), 0.0),
                        )
                        q10 = safe_float(
                            lp.get("q10_bps"), safe_float(m2_row.get("q10_log_bps"), pred)
                        )
                        q50 = safe_float(lp.get("q50_bps"), pred)
                        q90 = safe_float(
                            lp.get("q90_bps"), safe_float(m2_row.get("q90_log_bps"), pred)
                        )
                        sigma = max(
                            SIGMA_FLOOR_BPS,
                            safe_float(
                                lp.get("sigma_bps"),
                                safe_float(m2_row.get("sigma_bps"), SIGMA_FLOOR_BPS),
                            ),
                        )
                        m2_pred_v = safe_float(m2_row.get("pred_return_log_bps"), 0.0)
                        vetoed = bool(lp.get("veto_neutral", False))
                        sign_flipped = (abs(m2_pred_v) > 1e-6 and abs(pred) > 1e-6 and (pred > 0) != (m2_pred_v > 0))
                        if vetoed or sign_flipped:
                            conf = float(_signal_confidence(pred, sigma))
                        else:
                            conf = clip(
                                safe_float(
                                    lp.get("confidence"),
                                    safe_float(m2_row.get("confidence"), 0.2)
                                    * safe_float(llm_out.get("confidence_mult"), 1.0),
                                ),
                                0.0, 1.0,
                            )
                        payload_b = {
                            "model_family": MODEL_COMBO_B,
                            "llm_model_id": effective_model,
                            "llm_used": True,
                            "reason_fa": str(llm_out.get("reason_fa") or ""),
                            "confidence_mult": safe_float(llm_out.get("confidence_mult"), 1.0),
                            "clamp_activated": bool(llm_out.get("clamp_activated")),
                            "anchor_m2_pred_log_bps": safe_float(
                                m2_row.get("pred_return_log_bps"), 0.0
                            ),
                            "c4_c8_direction": (c4_by_h.get(h_i) or {}).get("direction"),
                        }
                        brow = _assemble_master_signal_row(
                            MODEL_COMBO_B, grid_row, h_i, pred, q10, q50, q90,
                            sigma, conf, m2_contribs_by_h.get(h_i, (0, 0, 0, 0)), payload_b,
                        )
                        combo_b_rows.append(brow)
                        combo_b_snapshot[str(h_i)] = {
                            "active": True,
                            "model_name": MODEL_COMBO_B,
                            "model_id": effective_model,
                            "pred_log_bps": float(pred),
                            "pred_price_toman": float(brow.get("pred_price_toman")),
                            "pred_delta_toman": float(brow.get("pred_delta_toman")),
                            "direction": str(brow.get("direction")),
                            "confidence": float(conf),
                            "q10_log_bps": float(brow.get("q10_log_bps")),
                            "q50_log_bps": float(brow.get("q50_log_bps")),
                            "q90_log_bps": float(brow.get("q90_log_bps")),
                            "reason_fa": str(llm_out.get("reason_fa") or ""),
                            "error": None,
                        }
                else:
                    for h in contracts.HORIZONS_MINUTES:
                        combo_b_snapshot[str(int(h))] = {
                            "active": False,
                            "model_name": MODEL_COMBO_B,
                            "model_id": resolved_model,
                            "fallback_to": MODEL_M2,
                            "error": llm_error,
                        }
            else:
                opened_b = False
                b_conn = None
                b_dk = "GLOBAL"
                try:
                    if budget_conn is not None:
                        b_conn = budget_conn
                    elif budget_db_path is not None:
                        b_conn, opened_b = desk_common._open_runtime_conn(None, budget_db_path)
                    elif runtime_conn is not None:
                        b_conn = runtime_conn
                        b_dk = "MASTER"
                    elif runtime_db_path is not None:
                        b_conn, opened_b = desk_common._open_runtime_conn(None, runtime_db_path)
                        b_dk = "MASTER"
                    else:
                        b_conn = read_conn
                    llm_spend_today = safe_float(
                        desk_common._get_llm_spend(
                            b_conn,
                            utc_date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                            desk_key=b_dk,
                        ),
                        0.0,
                    )
                except Exception:
                    llm_spend_today = 0.0
                finally:
                    if opened_b and b_conn is not None:
                        try:
                            b_conn.close()
                        except sqlite3.Error:
                            pass
                for h in contracts.HORIZONS_MINUTES:
                    combo_b_snapshot[str(int(h))] = {
                        "active": False,
                        "model_name": MODEL_COMBO_B,
                        "model_id": resolved_model,
                        "fallback_to": MODEL_M2,
                        "status": "disabled",
                        "error": None,
                    }


            if scorecard_snapshot is not None:
                scorecard_snap = dict(scorecard_snapshot)
            else:
                scorecard_snap = compute_master_scorecard(read_conn, as_of_epoch=T_i)
            master_horizons: dict[str, Any] = {}
            for h in contracts.HORIZONS_MINUTES:
                h_i = int(h)
                m2_row = m2_by_h.get(h_i) or {}
                c4 = c4_by_h.get(h_i) or {}
                cb = combo_b_snapshot.get(str(h_i)) or {
                    "active": False, "model_name": MODEL_COMBO_B, "error": None,
                }
                direction = str(c4.get("direction") or "ABSTAIN")
                summary_fa = (
                    f"افق {h_i} دقیقه: پیش‌بینی عددی "
                    f"{safe_float(m2_row.get('pred_return_log_bps'), 0.0):.2f} بیت‌پوینت "
                    f"({safe_float(m2_row.get('pred_price_toman'), 0.0):,.0f} تومان)، "
                    f"جهت انتخابی {_direction_fa(direction)}"
                )
                master_horizons[f"{h_i}m"] = {
                    "horizon_min": h_i,
                    "label_fa": f"افق {h_i} دقیقه",
                    "summary_fa": summary_fa,
                    "pred_log_bps": safe_float(m2_row.get("pred_return_log_bps"), 0.0),
                    "pred_return_log_bps": safe_float(
                        m2_row.get("pred_return_log_bps"), 0.0
                    ),
                    "pred_price_toman": safe_float(m2_row.get("pred_price_toman"), 0.0),
                    "pred_delta_toman": safe_float(m2_row.get("pred_delta_toman"), 0.0),
                    "q10_log_bps": safe_float(m2_row.get("q10_log_bps"), 0.0),
                    "q50_log_bps": safe_float(m2_row.get("q50_log_bps"), 0.0),
                    "q90_log_bps": safe_float(m2_row.get("q90_log_bps"), 0.0),
                    "p10_toman": safe_float(m2_row.get("p10_toman"), 0.0),
                    "p50_toman": safe_float(m2_row.get("p50_toman"), 0.0),
                    "p90_toman": safe_float(m2_row.get("p90_toman"), 0.0),
                    "sigma_bps": safe_float(m2_row.get("sigma_bps"), SIGMA_FLOOR_BPS),
                    "confidence": safe_float(c4.get("confidence"), 0.0),
                    "m2_confidence": safe_float(m2_row.get("confidence"), 0.0),
                    "m2_direction": str(m2_row.get("direction") or "FLAT"),
                    "direction": direction,
                    "direction_fa": _direction_fa(direction),
                    "abstain_reason": c4.get("abstain_reason"),
                    "m2": {
                        "model_name": MODEL_M2,
                        "direction": str(m2_row.get("direction") or "FLAT"),
                        "pred_log_bps": safe_float(m2_row.get("pred_return_log_bps"), 0.0),
                        "pred_price_toman": safe_float(m2_row.get("pred_price_toman"), 0.0),
                        "pred_delta_toman": safe_float(m2_row.get("pred_delta_toman"), 0.0),
                        "q10_log_bps": safe_float(m2_row.get("q10_log_bps"), 0.0),
                        "q50_log_bps": safe_float(m2_row.get("q50_log_bps"), 0.0),
                        "q90_log_bps": safe_float(m2_row.get("q90_log_bps"), 0.0),
                        "p10_toman": safe_float(m2_row.get("p10_toman"), 0.0),
                        "p50_toman": safe_float(m2_row.get("p50_toman"), 0.0),
                        "p90_toman": safe_float(m2_row.get("p90_toman"), 0.0),
                        "sigma_bps": safe_float(m2_row.get("sigma_bps"), SIGMA_FLOOR_BPS),
                        "prob_up": safe_float(m2_row.get("prob_up"), 0.0),
                        "prob_range": safe_float(m2_row.get("prob_range"), 0.0),
                        "prob_down": safe_float(m2_row.get("prob_down"), 0.0),
                        "confidence": safe_float(m2_row.get("confidence"), 0.0),
                        "herat_contrib_bps": safe_float(m2_row.get("herat_contrib_bps"), 0.0),
                        "xau_contrib_bps": safe_float(m2_row.get("xau_contrib_bps"), 0.0),
                        "bubble_contrib_bps": safe_float(m2_row.get("bubble_contrib_bps"), 0.0),
                    },
                    "c4_c8": dict(c4),
                    "combo_b": dict(cb),
                }


            tp = desk_common.tehran_parts(T_i)
            snapshot = {
                "schema_version": "v33_master_latest/v1",
                "generated_at_utc": contracts.utc_now_iso(),
                "origin_epoch": T_i,
                "origin_tehran": grid_row.get("tehran_dt"),
                "origin_tehran_iso": tp["dt"].isoformat(),
                "origin_utc_iso": contracts.epoch_to_utc_iso(T_i),
                "abshodeh_spot_toman": safe_float(
                    grid_row.get("spot_abshodeh_toman"), 0.0
                ),
                "herat_spot_toman": safe_float(grid_row.get("spot_herat_toman"), 0.0),
                "xau_spot_usd": safe_float(grid_row.get("spot_xau_usd"), 0.0),
                "xau_is_weekend_closed": bool(xau_closed),
                "current_bubble_toman": safe_float(grid_row.get("bubble_toman"), 0.0),
                "current_bubble_bps": safe_float(grid_row.get("bubble_level_bps"), 0.0),
                "parity_toman": safe_float(grid_row.get("parity_toman"), 0.0),
                "session_phase": grid_row.get("session_phase"),
                "weekend_regime": grid_row.get("weekend_regime"),
                "master_horizons": master_horizons,
                "desks": _build_desks_snapshot(norm_results),
                "scorecard": scorecard_snap,
                "llm_usage": {
                    "model_id": effective_model,
                    "calls_this_cycle": int(llm_calls),
                    "spend_usd_today": round(float(llm_spend_today), 6),
                    "daily_budget_usd": float(daily_budget_usd),
                    "combo_b_active": bool(combo_b_rows),
                    "secrets_logged": False,
                },
                "labels_fa": {
                    "UP": "صعودی",
                    "DOWN": "نزولی",
                    "ABSTAIN": "احتیاط / عدم قطعیت",
                    "FLAT": "خنثی",
                    "weekend_closed": "بازار جهانی طلا تعطیل است",
                    "fallback": "بازگشت ایمن به موتور عددی M2 و سیگنال جهت‌دار C4/C8",
                },
                "headline_fa": (
                    f"مستر برین V3.3 در {grid_row.get('tehran_dt')}: "
                    f"اسپات آبشده {safe_float(grid_row.get('spot_abshodeh_toman'), 0.0):,.0f} تومان، "
                    f"حباب {safe_float(grid_row.get('bubble_level_bps'), 0.0):.1f} بیت‌پوینت"
                ),
            }
            return {
                "grid_row": grid_row,
                "relay_rows": relay_rows,
                "signal_rows": m2_rows + combo_b_rows,
                "directional_rows": dir_rows,
                "snapshot": snapshot,
                "models": {
                    "m2": MODEL_M2, "directional": MODEL_C4_C8, "combo_b": MODEL_COMBO_B,
                },
                "llm": {
                    "used": bool(combo_b_rows),
                    "calls": int(llm_calls),
                    "spend_usd_today": float(llm_spend_today),
                    "error": llm_error,
                },
            }
        finally:
            if oral_conn is not None:
                try:
                    oral_conn.close()
                except sqlite3.Error:
                    pass



# ---------------------------------------------------------------------------
# Desk snapshot summarizer (shared with live_runner)
# ---------------------------------------------------------------------------
def _desk_row_compact(r: Mapping[str, Any] | Any) -> dict[str, Any]:
    if isinstance(r, sqlite3.Row):
        r = {k: r[k] for k in r.keys()}
    if not isinstance(r, Mapping):
        return {}
    return {
        "origin_epoch": safe_int(r.get("origin_epoch"), 0),
        "horizon_min": safe_int(r.get("horizon_min"), 0),
        "model_name": str(r.get("model_name") or ""),
        "direction": str(r.get("direction") or ""),
        "pred_bps": safe_float(r.get("pred_return_bps"), 0.0),
        "pred_return_bps": safe_float(r.get("pred_return_bps"), 0.0),
        "pred_delta": safe_float(
            r.get("pred_delta_toman", r.get("pred_delta_usd", 0.0)), 0.0
        ),
        "q10_bps": safe_float(r.get("q10_bps"), 0.0),
        "q50_bps": safe_float(r.get("q50_bps"), 0.0),
        "q90_bps": safe_float(r.get("q90_bps"), 0.0),
        "sigma_bps": safe_float(r.get("sigma_bps"), 0.0),
        "confidence": safe_float(r.get("confidence"), 0.0),
        "regime_tag": str(r.get("regime_tag") or ""),
        "expires_epoch": safe_int(r.get("expires_epoch"), 0),
        "ttl_sec": safe_int(r.get("ttl_sec"), 0),
    }


def _build_desks_snapshot(desk_results: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for desk in DESKS:
        res = desk_results.get(desk) or {}
        meta = res.get("meta") if isinstance(res.get("meta"), Mapping) else {}
        llm = meta.get("llm") if isinstance(meta.get("llm"), Mapping) else {}
        tables = res.get("tables") if isinstance(res.get("tables"), Mapping) else {}
        brain_rows = tables.get("desk_brain_signals") or res.get("desk_brain_signals") or []
        if not isinstance(brain_rows, Sequence) or isinstance(brain_rows, (str, bytes)):
            brain_rows = []
        verdict: dict[str, Any] = {}
        combo_b: dict[str, Any] = {}
        for h in contracts.HORIZONS_MINUTES:
            h_i = int(h)
            b0_row = None
            cb_row = None
            for raw in brain_rows:
                if isinstance(raw, sqlite3.Row):
                    raw = {k: raw[k] for k in raw.keys()}
                if not isinstance(raw, Mapping):
                    continue
                if safe_int(raw.get("horizon_min"), -1) != h_i:
                    continue
                mname = str(raw.get("model_name") or "")
                if "COMBO" in mname.upper():
                    cb_row = raw
                elif b0_row is None:
                    b0_row = raw
            if cb_row is not None and bool(llm.get("used")):
                verdict[str(h_i)] = _desk_row_compact(cb_row)
            elif b0_row is not None:
                verdict[str(h_i)] = _desk_row_compact(b0_row)
            elif isinstance(res.get("predictions"), Mapping):
                p = res["predictions"].get(str(h_i)) or res["predictions"].get(h_i)
                if isinstance(p, Mapping):
                    verdict[str(h_i)] = {
                        "horizon_min": h_i,
                        "model_name": str(p.get("model_name") or ""),
                        "direction": str(p.get("direction") or ""),
                        "pred_bps": safe_float(p.get("pred_return_bps"), 0.0),
                        "q10_bps": safe_float(p.get("q10_bps"), 0.0),
                        "q50_bps": safe_float(p.get("q50_bps"), 0.0),
                        "q90_bps": safe_float(p.get("q90_bps"), 0.0),
                        "sigma_bps": safe_float(p.get("sigma_bps"), 0.0),
                        "confidence": safe_float(p.get("confidence"), 0.0),
                    }
            if cb_row is not None:
                combo_b[str(h_i)] = _desk_row_compact(cb_row)


        pods_out: dict[str, Any] = {}
        pod_health: dict[str, str] = {}
        pod_signals = res.get("pod_signals") if isinstance(res.get("pod_signals"), Mapping) else {}
        is_weekend_closed = bool(safe_int(res.get("is_weekend_closed"), 0))
        for pk in POD_KEYS:
            rows = pod_signals.get(pk) or tables.get(POD_TABLES[pk]) or []
            if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
                rows = []
            hmap: dict[str, Any] = {}
            for h in contracts.HORIZONS_MINUTES:
                h_i = int(h)
                picked = None
                for raw in rows:
                    if isinstance(raw, sqlite3.Row):
                        raw = {k: raw[k] for k in raw.keys()}
                    if not isinstance(raw, Mapping):
                        continue
                    if safe_int(raw.get("horizon_min"), -1) == h_i:
                        picked = raw
                        break
                if picked is not None:
                    hmap[str(h_i)] = _desk_row_compact(picked)
            health = "WEEKEND_CLOSED" if (is_weekend_closed and desk == "XAU") else (
                "OK" if hmap else "NO_SIGNAL"
            )
            pod_health[pk] = health
            pods_out[pk] = {"health": health, "horizons": hmap}
        desk_head = {
            "used_llm": bool(llm.get("used")),
            "tier": str(llm.get("tier") or "B0_NUMERIC"),
            "llm_calls": safe_int(llm.get("llm_calls"), 0),
            "llm_error": llm.get("error"),
            "spend_usd_today": safe_float(llm.get("spend_usd_today"), 0.0),
            "reason_fa": str(llm.get("reason_fa") or ""),
            "verdict": verdict,
            "combo_b": combo_b,
            "health": (
                "WEEKEND_CLOSED" if (is_weekend_closed and desk == "XAU")
                else ("OK" if verdict else "NO_SIGNAL")
            ),
        }
        out[desk] = {
            "desk_key": desk,
            "spot_price": safe_float(res.get("spot_price"), 0.0),
            "is_weekend_closed": is_weekend_closed,
            "split_tag": str(res.get("split_tag") or ""),
            "desk_head": desk_head,
            "pods": pods_out,
            "pod_health": pod_health,
            "meta": {
                "news_active": safe_int(meta.get("news_active"), 0),
                "macro_active": safe_int(meta.get("macro_active"), 0),
                "clock": _sanitize_json_obj(meta.get("clock") or {}),
            },
        }
    return _sanitize_json_obj(out)


def fit(**kwargs: Any) -> dict[str, Any]:
    return MasterBrainEngine().fit(**kwargs)


def predict_origin(
    T: int,
    bundle_state: Mapping[str, Any],
    desk_results: Mapping[str, Any],
    live_data: Mapping[str, Any] | None = None,
    master_conn: sqlite3.Connection | None = None,
    master_db_path: Any | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return MasterBrainEngine(bundle_state).predict_origin(
        T, desk_results, live_data, master_conn, master_db_path, **kwargs
    )

