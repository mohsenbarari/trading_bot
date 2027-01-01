"""Unbroken chronological offer-by-offer stream engine & 15s trajectory dataset builder.

Critical architectural invariant:
- Offers are ingested ONE BY ONE in exact chronological order ``(occurred_epoch, rowid)``
  across ALL 7 Abshodeh submarkets (``PN_TOM, PN_TOD, PH_TOM, PH_TOD, SWIM, REV, PH_DAT``).
- Sequence state (streaks, dominance windows, bursts, cross-submarket leads, spread changes,
  and Bid/Ask midpoints) is NEVER chopped or reset at 15-second boundaries! It persists
  continuously across arbitrary numbers of 15-second intervals and resets ONLY after
  overnight session closures (``gap > 6 hours``).
- The 15-second clock is strictly a readout heartbeat: it decays the continuous
  exponential-decay pattern accumulators (``tau = 30s, 180s, 900s``) to ``ts_readout``
  and reads out a strictly causal feature snapshot using ONLY offers with ``ts <= ts_readout``.
- Zero Herat, zero XAU, zero imports from ``v4_brain``.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import time
from typing import Any, Final
import urllib.parse

import numpy as np

from .basis import HORIZON_STEPS, STEP_SEC
from .clock import tehran_clock_info

# 7 Abshodeh submarkets
PN_TOM, PN_TOD, PH_TOM, PH_TOD, SWIM, REV, PH_DAT = range(7)
SUBMARKET_COUNT: Final[int] = 7
SUBMARKET_LABELS: Final[tuple[str, ...]] = (
    "PN_TOM", "PN_TOD", "PH_TOM", "PH_TOD", "SWIM", "REV", "PH_DAT",
)
SIDE_UNKNOWN, SIDE_BUY, SIDE_SELL = 0, 1, -1

DEFAULT_OFFERS_ARCHIVE_DB: Final[Path] = Path(
    "/srv/trading-bot/market-data/v4-brain/archive_cache/abshodeh_offers_4m.sqlite3"
)
DEFAULT_CLEAN_OFFERS_ARCHIVE_DB: Final[Path] = Path(
    "/srv/trading-bot/market-data/abshodeh-trajectory/cache/abshodeh_offers_clean_4m.sqlite3"
)
DEFAULT_LIVE_MARKET_STORE_DB: Final[Path] = Path(
    "/srv/trading-bot/market-data/market-store/market-store.sqlite"
)
DEFAULT_DATASET_CACHE_PATH: Final[Path] = Path(
    "/srv/trading-bot/market-data/abshodeh-trajectory/cache/dataset_15s_v2.npz"
)
CALENDAR_FEATURE_NAMES: Final[tuple[str, ...]] = (
    "sin_day", "cos_day", "sin_week", "cos_week",
)
WEEKDAY_CALENDAR_FEATURE_NAMES: Final[tuple[str, ...]] = (
    "sin_week", "cos_week",
)
V2_STRUCTURAL_FEATURE_NAMES: Final[tuple[str, ...]] = (
    "ph_ofi_3m", "ph_ofi_15m",
    "swim_ofi_3m", "swim_ofi_15m",
    "sp_ph_tom_z30m", "sp_swim_z30m", "sp_pn_tod_z30m",
    "phys_share_3m",
)
_POSTGRES_CONTAINER: Final[str] = "market-private-pipeline-primary-market-database-1"
_DEFAULT_POSTGRES_PASSWORD_FILE: Final[str] = "/srv/trading-bot/secure/market-data/postgres-password"
_CLEAN_FILTER_VERSION: Final[str] = "v2_no_conditional_and_pgs_spot_eligible"

# All 36 Abshodeh offer-by-offer patterns across 3 families
PATTERN_NAMES: Final[tuple[str, ...]] = (
    # MICRO (0..12)
    "BUY_ABOVE_SELL",
    "SELL_BELOW_BUY",
    "UNIFIED_NEXT_BUY_UP",
    "UNIFIED_NEXT_SELL_DN",
    "BUY_ADVANCING",
    "SELL_ADVANCING",
    "OFFER_BURST_BUY",
    "OFFER_BURST_SELL",
    "OFFER_BURST_TWOSIDED",
    "SAME_PRICE_BURST_BUY",
    "SAME_PRICE_BURST_SELL",
    "CROSS_TIGHTENING_BUY",
    "CROSS_TIGHTENING_SELL",
    # SEQUENCE & CROSS-SUBMARKET LEADS (13..25)
    "BUY_STREAK_UP",
    "SELL_STREAK_DOWN",
    "BUY_DOMINANCE_SEQ",
    "SELL_DOMINANCE_SEQ",
    "LEAD_SWIM_TO_PN_UP",
    "LEAD_SWIM_TO_PN_DOWN",
    "LEAD_PHYSICAL_TO_PAPER_UP",
    "LEAD_PHYSICAL_TO_PAPER_DOWN",
    "LEAD_TODAY_TO_TOMORROW_UP",
    "LEAD_TODAY_TO_TOMORROW_DOWN",
    "LEAD_REVERSE_TO_PAPER_UP",
    "LEAD_REVERSE_TO_PAPER_DOWN",
    "SIDE_FLIP_CHOP_BURST",
    # SPREADS, DAT & INVERSIONS (26..35)
    "LEAD_DAT_TO_PAPER_UP",
    "LEAD_DAT_TO_PAPER_DOWN",
    "SPREAD_PH_PN_TOM_WIDEN",
    "SPREAD_PH_PN_TOM_COMPRESS",
    "SPREAD_SWIM_PN_WIDEN",
    "SPREAD_SWIM_PN_COMPRESS",
    "SPREAD_REV_PN_WIDEN",
    "SPREAD_REV_PN_COMPRESS",
    "INVERSION_PH_TOM_GE_PN_TOM",
    "INVERSION_PH_DAT_LT_PH_TOM",
)
PATTERN_COUNT: Final[int] = len(PATTERN_NAMES)

PATTERN_NAMES_FA: Final[dict[str, str]] = {
    "BUY_ABOVE_SELL": "خرید بالاتر از فروش موجود",
    "SELL_BELOW_BUY": "فروش پایین‌تر از خرید موجود",
    "UNIFIED_NEXT_BUY_UP": "خرید پشت‌سرهم بالاتر",
    "UNIFIED_NEXT_SELL_DN": "فروش پشت‌سرهم پایین‌تر",
    "BUY_ADVANCING": "پیشروی خریدار به سمت فروشنده",
    "SELL_ADVANCING": "پیشروی فروشنده به سمت خریدار",
    "OFFER_BURST_BUY": "هجوم سفارش‌های خرید",
    "OFFER_BURST_SELL": "هجوم سفارش‌های فروش",
    "OFFER_BURST_TWOSIDED": "هجوم دوطرفه سفارش",
    "SAME_PRICE_BURST_BUY": "هجوم خرید هم‌قیمت",
    "SAME_PRICE_BURST_SELL": "هجوم فروش هم‌قیمت",
    "CROSS_TIGHTENING_BUY": "بسته‌شدن اسپرد با خریدار",
    "CROSS_TIGHTENING_SELL": "بسته‌شدن اسپرد با فروشنده",
    "BUY_STREAK_UP": "رشته خرید صعودی",
    "SELL_STREAK_DOWN": "رشته فروش نزولی",
    "BUY_DOMINANCE_SEQ": "غلبه پیاپی خرید",
    "SELL_DOMINANCE_SEQ": "غلبه پیاپی فروش",
    "LEAD_SWIM_TO_PN_UP": "سبقت صعودی شنا از کاغذ فردا",
    "LEAD_SWIM_TO_PN_DOWN": "سبقت نزولی شنا از کاغذ فردا",
    "LEAD_PHYSICAL_TO_PAPER_UP": "سبقت صعودی نقدی از کاغذ فردا",
    "LEAD_PHYSICAL_TO_PAPER_DOWN": "سبقت نزولی نقدی از کاغذ فردا",
    "LEAD_TODAY_TO_TOMORROW_UP": "سبقت صعودی امروز از فردا",
    "LEAD_TODAY_TO_TOMORROW_DOWN": "سبقت نزولی امروز از فردا",
    "LEAD_REVERSE_TO_PAPER_UP": "سبقت صعودی معکوس از کاغذ فردا",
    "LEAD_REVERSE_TO_PAPER_DOWN": "سبقت نزولی معکوس از کاغذ فردا",
    "SIDE_FLIP_CHOP_BURST": "نوسان پرتلاطم خرید/فروش",
    "LEAD_DAT_TO_PAPER_UP": "سبقت صعودی پس‌فردایی از کاغذ فردا",
    "LEAD_DAT_TO_PAPER_DOWN": "سبقت نزولی پس‌فردایی از کاغذ فردا",
    "SPREAD_PH_PN_TOM_WIDEN": "بازشدن اسپرد نقدی/کاغذ فردا",
    "SPREAD_PH_PN_TOM_COMPRESS": "بسته‌شدن اسپرد نقدی/کاغذ فردا",
    "SPREAD_SWIM_PN_WIDEN": "بازشدن اسپرد شنا/کاغذ فردا",
    "SPREAD_SWIM_PN_COMPRESS": "بسته‌شدن اسپرد شنا/کاغذ فردا",
    "SPREAD_REV_PN_WIDEN": "بازشدن اسپرد معکوس/کاغذ فردا",
    "SPREAD_REV_PN_COMPRESS": "بسته‌شدن اسپرد معکوس/کاغذ فردا",
    "INVERSION_PH_TOM_GE_PN_TOM": "وارونگی نقد فردا >= کاغذ فردا",
    "INVERSION_PH_DAT_LT_PH_TOM": "پس‌فردایی ارزان‌تر از فردایی نقدی",
}

# Direction sign (+1 bullish, -1 bearish, 0 neutral/chop) for family confluence summaries
_BULL_PIDS: Final[tuple[int, ...]] = (0, 2, 4, 6, 9, 11, 13, 15, 17, 19, 21, 23, 26)
_BEAR_PIDS: Final[tuple[int, ...]] = (1, 3, 5, 7, 10, 12, 14, 16, 18, 20, 22, 24, 27)
_BULL_MICRO: Final[tuple[int, ...]] = (0, 2, 4, 6, 9, 11)
_BEAR_MICRO: Final[tuple[int, ...]] = (1, 3, 5, 7, 10, 12)
_BULL_SEQ_LEAD: Final[tuple[int, ...]] = (13, 15, 17, 19, 21, 23, 26)
_BEAR_SEQ_LEAD: Final[tuple[int, ...]] = (14, 16, 18, 20, 22, 24, 27)

# 3 continuous exponential-decay timescales for every one of the 36 patterns
DECAY_TAUS_SEC: Final[tuple[float, float, float]] = (30.0, 180.0, 900.0)
FLOW_TAUS_SEC: Final[tuple[float, float, float]] = (30.0, 120.0, 300.0)

# Price bounds sanity check (Abshodeh mesghal Toman)
_ABS_MIN_PRICE: Final[float] = 30_000_000.0
_ABS_MAX_PRICE: Final[float] = 250_000_000.0
_SESSION_RESET_GAP_SEC: Final[int] = 6 * 3_600

# Build stable ordered feature names list
def _build_feature_names() -> tuple[str, ...]:
    names: list[str] = []
    for tag in ("30s", "180s", "900s"):
        for pn in PATTERN_NAMES:
            names.append(f"pat_{pn}_{tag}")
    for tag in ("30s", "120s", "300s"):
        names.extend([f"imb_{tag}", f"rate_{tag}", f"signed_flow_{tag}"])
    names.extend([
        "ret_15s_bps", "ret_30s_bps", "ret_60s_bps", "ret_180s_bps",
        "ret_300s_bps", "ret_900s_bps", "ret_1800s_bps", "ret_3600s_bps",
        "vol_3m_bps", "vol_15m_bps", "vol_60m_bps", "vol_ratio_3m_60m",
        "mid_spread_bps", "pn_tom_age_norm",
        "sp_swim_bps", "sp_rev_bps", "sp_ph_tom_bps", "sp_pn_tod_bps", "sp_ph_tod_bps", "sp_ph_dat_bps",
        "dsp_swim_120s", "dsp_rev_120s", "dsp_ph_tom_120s",
        "bull_fast_score", "bear_fast_score", "net_fast_score",
        "bull_med_score", "bear_med_score", "net_med_score",
        "bull_slow_score", "bear_slow_score", "net_slow_score",
        "net_micro_30s", "net_seq_lead_180s", "chop_ratio_30s",
        *V2_STRUCTURAL_FEATURE_NAMES,
        *CALENDAR_FEATURE_NAMES,
    ])
    return tuple(names)


FEATURE_NAMES: Final[tuple[str, ...]] = _build_feature_names()
FEATURE_DIM: Final[int] = len(FEATURE_NAMES)  # 108 + 9 + 39 + 8 = 164


class ContinuousOfferStreamState:
    """Stateful, unbroken chronological Abshodeh offer-by-offer stream processor.

    Feed every offer with ``ingest_offer(ts, sub, side, price)``. Call
    ``snapshot_features(ts_readout)`` on any 15-second heartbeat (or live event)
    WITHOUT resetting sequence buffers or decay accumulators.
    """

    __slots__ = (
        "_legacy_v1_mode",
        "_pat_fast", "_pat_med", "_pat_slow", "_last_decay_ts",
        "_buy_flow", "_sell_flow", "_last_flow_ts",
        "_ph_buy_flow", "_ph_sell_flow", "_swim_buy_flow", "_swim_sell_flow",
        "_sub_bid", "_sub_ask", "_sub_bid_ts", "_sub_ask_ts",
        "_sub_last_px", "_sub_last_ts", "_sub_recent", "_sub_rej", "_sub_last_rej_ts",
        "_sub_half_spread",
        "_pn_last_side", "_pn_last_side_px", "_pn_last_side_ts",
        "_pn_prev_spread", "_pn_prev_buy_px", "_pn_prev_sell_px",
        "_pn_buy_streak", "_pn_sell_streak", "_pn_last_buy_streak_px", "_pn_last_sell_streak_px",
        "_pn_win", "_pn_price_hist", "_pn_same_px_buy", "_pn_same_px_sell",
        "_sub_last_move_dir", "_sub_last_move_ts",
        "_prev_spreads", "_prev_spread_ts", "_sub_spread_hist",
        "_sp_ewma_mean", "_sp_ewma_var",
        "_last_global_ts", "_reopen_until_ts",
        "_mid_hist", "_vol_ewma_3m", "_vol_ewma_15m", "_vol_ewma_60m",
        "_last_mid_px", "_last_mid_ts", "_last_pn_ts",
    )

    def __init__(self, *, legacy_v1_mode: bool = False) -> None:
        self._legacy_v1_mode: bool = bool(legacy_v1_mode)
        self._pat_fast = np.zeros(PATTERN_COUNT, dtype=np.float64)
        self._pat_med = np.zeros(PATTERN_COUNT, dtype=np.float64)
        self._pat_slow = np.zeros(PATTERN_COUNT, dtype=np.float64)
        self._last_decay_ts: float = -1.0

        self._buy_flow = np.zeros(3, dtype=np.float64)   # 30s, 120s, 300s
        self._sell_flow = np.zeros(3, dtype=np.float64)
        self._ph_buy_flow = np.zeros(2, dtype=np.float64)    # 180s, 900s
        self._ph_sell_flow = np.zeros(2, dtype=np.float64)
        self._swim_buy_flow = np.zeros(2, dtype=np.float64)  # 180s, 900s
        self._swim_sell_flow = np.zeros(2, dtype=np.float64)
        self._last_flow_ts: float = -1.0

        self._sub_bid = np.zeros(SUBMARKET_COUNT, dtype=np.float64)
        self._sub_ask = np.zeros(SUBMARKET_COUNT, dtype=np.float64)
        self._sub_bid_ts = np.full(SUBMARKET_COUNT, -1.0, dtype=np.float64)
        self._sub_ask_ts = np.full(SUBMARKET_COUNT, -1.0, dtype=np.float64)
        self._sub_last_px = np.zeros(SUBMARKET_COUNT, dtype=np.float64)
        self._sub_last_ts = np.full(SUBMARKET_COUNT, -1.0, dtype=np.float64)
        self._sub_recent: list[deque[float]] = [deque(maxlen=7) for _ in range(SUBMARKET_COUNT)]
        self._sub_rej: list[list[float]] = [[] for _ in range(SUBMARKET_COUNT)]
        self._sub_last_rej_ts = np.full(SUBMARKET_COUNT, -1.0, dtype=np.float64)
        self._sub_half_spread = np.full(SUBMARKET_COUNT, 50_000.0, dtype=np.float64)

        self._pn_last_side: int = SIDE_UNKNOWN
        self._pn_last_side_px: float = 0.0
        self._pn_last_side_ts: float = -1.0
        self._pn_prev_spread: float = math.nan
        self._pn_prev_buy_px: float = 0.0
        self._pn_prev_sell_px: float = 0.0
        self._pn_buy_streak: int = 0
        self._pn_sell_streak: int = 0
        self._pn_last_buy_streak_px: float = 0.0
        self._pn_last_sell_streak_px: float = 0.0
        self._pn_win: deque[tuple[float, int, float]] = deque(maxlen=40)
        self._pn_price_hist: deque[tuple[float, float]] = deque(maxlen=400)
        self._pn_same_px_buy: deque[tuple[float, float]] = deque(maxlen=20)
        self._pn_same_px_sell: deque[tuple[float, float]] = deque(maxlen=20)

        self._sub_last_move_dir = np.zeros(SUBMARKET_COUNT, dtype=np.int8)
        self._sub_last_move_ts = np.full(SUBMARKET_COUNT, -1.0, dtype=np.float64)
        self._prev_spreads: dict[int, float] = {}
        self._prev_spread_ts: dict[int, float] = {}
        self._sub_spread_hist: dict[int, deque[tuple[float, float]]] = {
            SWIM: deque(maxlen=120),
            REV: deque(maxlen=120),
            PH_TOM: deque(maxlen=120),
        }
        self._sp_ewma_mean: dict[int, float] = {}
        self._sp_ewma_var: dict[int, float] = {}

        self._last_global_ts: float = -1.0
        self._reopen_until_ts: float = -1.0

        # Continuous clean midpoint history for exact causal lookback returns
        self._mid_hist: deque[tuple[float, float]] = deque(maxlen=480)  # ~2h of 15s samples
        self._vol_ewma_3m: float = 25.0   # var proxy in bps^2 per 15s step
        self._vol_ewma_15m: float = 25.0
        self._vol_ewma_60m: float = 25.0
        self._last_mid_px: float = math.nan
        self._last_mid_ts: float = -1.0
        self._last_pn_ts: float = -1.0

    def _reset_session(self) -> None:
        self._pat_fast.fill(0.0)
        self._pat_med.fill(0.0)
        self._pat_slow.fill(0.0)
        self._buy_flow.fill(0.0)
        self._sell_flow.fill(0.0)
        self._ph_buy_flow.fill(0.0)
        self._ph_sell_flow.fill(0.0)
        self._swim_buy_flow.fill(0.0)
        self._swim_sell_flow.fill(0.0)
        self._sub_bid.fill(0.0)
        self._sub_ask.fill(0.0)
        self._sub_bid_ts.fill(-1.0)
        self._sub_ask_ts.fill(-1.0)
        self._sub_last_px.fill(0.0)
        self._sub_last_ts.fill(-1.0)
        for q in self._sub_recent:
            q.clear()
        for r in self._sub_rej:
            r.clear()
        self._sub_last_rej_ts.fill(-1.0)
        self._pn_last_side = SIDE_UNKNOWN
        self._pn_last_side_px = 0.0
        self._pn_last_side_ts = -1.0
        self._pn_prev_spread = math.nan
        self._pn_prev_buy_px = 0.0
        self._pn_prev_sell_px = 0.0
        self._pn_buy_streak = 0
        self._pn_sell_streak = 0
        self._pn_last_buy_streak_px = 0.0
        self._pn_last_sell_streak_px = 0.0
        self._pn_win.clear()
        self._pn_price_hist.clear()
        self._pn_same_px_buy.clear()
        self._pn_same_px_sell.clear()
        self._sub_last_move_dir.fill(0)
        self._sub_last_move_ts.fill(-1.0)
        self._prev_spreads.clear()
        self._prev_spread_ts.clear()
        for sq in self._sub_spread_hist.values():
            sq.clear()
        self._sp_ewma_mean.clear()
        self._sp_ewma_var.clear()
        self._reopen_until_ts = -1.0
        self._mid_hist.clear()
        self._last_mid_px = math.nan
        self._last_mid_ts = -1.0
        self._last_pn_ts = -1.0

    def _decay_to(self, ts: float) -> None:
        if self._last_decay_ts >= 0.0:
            dt = ts - self._last_decay_ts
            if dt > 0.0:
                if dt > 5_400.0:
                    self._pat_fast.fill(0.0)
                    self._pat_med.fill(0.0)
                    self._pat_slow.fill(0.0)
                else:
                    self._pat_fast *= math.exp(-dt / DECAY_TAUS_SEC[0])
                    self._pat_med *= math.exp(-dt / DECAY_TAUS_SEC[1])
                    self._pat_slow *= math.exp(-dt / DECAY_TAUS_SEC[2])
        self._last_decay_ts = ts

        if self._last_flow_ts >= 0.0:
            dtf = ts - self._last_flow_ts
            if dtf > 0.0:
                if dtf > 3_600.0:
                    self._buy_flow.fill(0.0)
                    self._sell_flow.fill(0.0)
                    self._ph_buy_flow.fill(0.0)
                    self._ph_sell_flow.fill(0.0)
                    self._swim_buy_flow.fill(0.0)
                    self._swim_sell_flow.fill(0.0)
                else:
                    for k, tau in enumerate(FLOW_TAUS_SEC):
                        d = math.exp(-dtf / tau)
                        self._buy_flow[k] *= d
                        self._sell_flow[k] *= d
                    d_180 = math.exp(-dtf / 180.0)
                    d_900 = math.exp(-dtf / 900.0)
                    self._ph_buy_flow[0] *= d_180
                    self._ph_sell_flow[0] *= d_180
                    self._ph_buy_flow[1] *= d_900
                    self._ph_sell_flow[1] *= d_900
                    self._swim_buy_flow[0] *= d_180
                    self._swim_sell_flow[0] *= d_180
                    self._swim_buy_flow[1] *= d_900
                    self._swim_sell_flow[1] *= d_900
        self._last_flow_ts = ts

    def _emit(self, pid: int, weight: float = 1.0) -> None:
        self._pat_fast[pid] += weight
        self._pat_med[pid] += weight
        self._pat_slow[pid] += weight

    def _scrub_price(self, sub: int, ts: float, px: float) -> bool:
        if not (math.isfinite(px) and _ABS_MIN_PRICE <= px <= _ABS_MAX_PRICE):
            return False
        dq = self._sub_recent[sub]
        if len(dq) >= 3:
            s_vals = sorted(dq)
            med = s_vals[len(s_vals) // 2]
            if med > 0.0 and abs(px - med) / med > 0.05:
                if self._sub_last_rej_ts[sub] >= 0.0 and (ts - self._sub_last_rej_ts[sub]) > 300.0:
                    self._sub_rej[sub].clear()
                self._sub_rej[sub].append(px)
                self._sub_last_rej_ts[sub] = ts
                if len(self._sub_rej[sub]) >= 5:
                    # Causal regime-shift escape hatch
                    dq.clear()
                    dq.extend(self._sub_rej[sub])
                    self._sub_rej[sub].clear()
                    return True
                return False
        self._sub_rej[sub].clear()
        dq.append(px)
        return True

    def _clean_pn_mid(self, ts: float) -> tuple[float, float]:
        """Return ``(mid_price, spread_bps)`` eliminating bid-ask bounce & stale-quote lag."""
        b = self._sub_bid[PN_TOM]
        a = self._sub_ask[PN_TOM]
        bt = self._sub_bid_ts[PN_TOM]
        at = self._sub_ask_ts[PN_TOM]
        age_b = (ts - bt) if bt >= 0.0 else 9_999.0
        age_a = (ts - at) if at >= 0.0 else 9_999.0
        b_ok = b > 0.0 and bt >= 0.0 and age_b <= 180.0
        a_ok = a > 0.0 and at >= 0.0 and age_a <= 180.0

        if self._legacy_v1_mode:
            if b_ok and a_ok:
                if b <= a and (a - b) / a <= 0.015:
                    hs = 0.5 * (a - b)
                    self._sub_half_spread[PN_TOM] = 0.90 * self._sub_half_spread[PN_TOM] + 0.10 * hs
                    mid = 0.5 * (a + b)
                    return mid, (a - b) / mid * 10_000.0
                if abs(bt - at) <= 30.0:
                    return 0.5 * (a + b), 0.0
                if bt > at:
                    return b + self._sub_half_spread[PN_TOM], 2.0 * self._sub_half_spread[PN_TOM] / b * 10_000.0
                return a - self._sub_half_spread[PN_TOM], 2.0 * self._sub_half_spread[PN_TOM] / a * 10_000.0
            if b_ok:
                mid = b + self._sub_half_spread[PN_TOM]
                return mid, 2.0 * self._sub_half_spread[PN_TOM] / mid * 10_000.0
            if a_ok:
                mid = max(1.0, a - self._sub_half_spread[PN_TOM])
                return mid, 2.0 * self._sub_half_spread[PN_TOM] / mid * 10_000.0
            if self._sub_last_px[PN_TOM] > 0.0:
                return self._sub_last_px[PN_TOM], 2.0 * self._sub_half_spread[PN_TOM] / self._sub_last_px[PN_TOM] * 10_000.0
            return math.nan, 0.0

        # V2: continuous exponential quote-age weighting eliminates artificial 30-180s stale-quote lag
        both_fresh = (
            b_ok and a_ok and age_b <= 30.0 and age_a <= 30.0
            and abs(bt - at) <= 30.0 and b <= a and (a - b) / a <= 0.015
        )
        if both_fresh:
            hs = 0.5 * (a - b)
            self._sub_half_spread[PN_TOM] = 0.90 * self._sub_half_spread[PN_TOM] + 0.10 * hs
        hs_cur = self._sub_half_spread[PN_TOM]
        wb = math.exp(-max(0.0, age_b) / 20.0) if b_ok else 0.0
        wa = math.exp(-max(0.0, age_a) / 20.0) if a_ok else 0.0
        w_sum = wb + wa
        if w_sum > 0.0:
            m_b = b + hs_cur if b_ok else 0.0
            m_a = max(1.0, a - hs_cur) if a_ok else 0.0
            mid = (wb * m_b + wa * m_a) / w_sum
            if both_fresh:
                return mid, (a - b) / mid * 10_000.0
            return mid, 2.0 * hs_cur / mid * 10_000.0
        if self._sub_last_px[PN_TOM] > 0.0:
            return self._sub_last_px[PN_TOM], 2.0 * hs_cur / self._sub_last_px[PN_TOM] * 10_000.0
        return math.nan, 0.0

    def ingest_offer(
        self,
        ts: float,
        sub: int,
        side: int,
        price: float,
        *,
        allow_minor_jitter_sec: float = 0.0,
    ) -> None:
        """Ingest one offer chronologically across arbitrary 15s boundaries."""
        if sub < 0 or sub >= SUBMARKET_COUNT:
            return
        if self._last_global_ts >= 0.0 and ts < self._last_global_ts:
            if allow_minor_jitter_sec > 0.0 and (self._last_global_ts - ts) <= allow_minor_jitter_sec:
                ts = self._last_global_ts
            else:
                # Never allow backward timestamps to corrupt sequence buffers
                return
        if self._last_global_ts >= 0.0 and (ts - self._last_global_ts) > _SESSION_RESET_GAP_SEC:
            self._reset_session()
            self._last_decay_ts = -1.0
            self._last_flow_ts = -1.0
        if not self._scrub_price(sub, ts, price):
            return

        # Intraday reopen burst suppression (30s after >120s gap on PN_TOM)
        if sub == PN_TOM and self._last_pn_ts >= 0.0 and (ts - self._last_pn_ts) > 120.0:
            self._reopen_until_ts = ts + 30.0
        self._last_global_ts = ts
        self._decay_to(ts)

        clk = tehran_clock_info(ts)
        suppress_burst = clk.is_morning_warmup or (ts < self._reopen_until_ts)

        # Track submarket move direction for cross-submarket lead detection
        prev_s_px = self._sub_last_px[sub]
        prev_s_ts = self._sub_last_ts[sub]
        if prev_s_px > 0.0 and prev_s_ts >= 0.0 and (ts - prev_s_ts) <= 300.0:
            move_bps = (price - prev_s_px) / prev_s_px * 10_000.0
            if abs(move_bps) >= 3.0:
                self._sub_last_move_dir[sub] = 1 if move_bps > 0.0 else -1
                self._sub_last_move_ts[sub] = ts

        if side == SIDE_BUY:
            self._sub_bid[sub] = price
            self._sub_bid_ts[sub] = ts
        elif side == SIDE_SELL:
            self._sub_ask[sub] = price
            self._sub_ask_ts[sub] = ts
        self._sub_last_px[sub] = price
        self._sub_last_ts[sub] = ts

        # Family 3: cross-submarket spread changes & inversions (can fire on ANY submarket offer!)
        pn_px = self._sub_last_px[PN_TOM]
        pn_ts = self._sub_last_ts[PN_TOM]
        if pn_px > 0.0 and pn_ts >= 0.0 and (ts - pn_ts) <= 180.0:
            if sub == PH_TOM:
                sp = (price - pn_px) / pn_px * 10_000.0
                prev = self._prev_spreads.get(PH_TOM)
                if prev is not None and (ts - self._prev_spread_ts.get(PH_TOM, -1.0)) <= 600.0:
                    if sp - prev >= 4.0:
                        self._emit(28)  # SPREAD_PH_PN_TOM_WIDEN
                    elif prev - sp >= 4.0:
                        self._emit(29)  # SPREAD_PH_PN_TOM_COMPRESS
                self._prev_spreads[PH_TOM] = sp
                self._prev_spread_ts[PH_TOM] = ts
                if price >= pn_px:
                    self._emit(34)      # INVERSION_PH_TOM_GE_PN_TOM
            elif sub == SWIM:
                sp = (price - pn_px) / pn_px * 10_000.0
                prev = self._prev_spreads.get(SWIM)
                if prev is not None and (ts - self._prev_spread_ts.get(SWIM, -1.0)) <= 600.0:
                    if sp - prev >= 4.0:
                        self._emit(30)  # SPREAD_SWIM_PN_WIDEN
                    elif prev - sp >= 4.0:
                        self._emit(31)  # SPREAD_SWIM_PN_COMPRESS
                self._prev_spreads[SWIM] = sp
                self._prev_spread_ts[SWIM] = ts
            elif sub == REV:
                sp = (price - pn_px) / pn_px * 10_000.0
                prev = self._prev_spreads.get(REV)
                if prev is not None and (ts - self._prev_spread_ts.get(REV, -1.0)) <= 600.0:
                    if sp - prev >= 4.0:
                        self._emit(32)  # SPREAD_REV_PN_WIDEN
                    elif prev - sp >= 4.0:
                        self._emit(33)  # SPREAD_REV_PN_COMPRESS
                self._prev_spreads[REV] = sp
                self._prev_spread_ts[REV] = ts
            elif sub == PH_DAT:
                ph_px = self._sub_last_px[PH_TOM]
                ph_ts = self._sub_last_ts[PH_TOM]
                if ph_px > 0.0 and ph_ts >= 0.0 and (ts - ph_ts) <= 300.0 and price < ph_px:
                    self._emit(35)      # INVERSION_PH_DAT_LT_PH_TOM

        # Track PH_TOM and SWIM order-flow imbalance (continuous V2 accumulators)
        if not self._legacy_v1_mode:
            if sub == PH_TOM:
                if side == SIDE_BUY:
                    self._ph_buy_flow += 1.0
                elif side == SIDE_SELL:
                    self._ph_sell_flow += 1.0
            elif sub == SWIM:
                if side == SIDE_BUY:
                    self._swim_buy_flow += 1.0
                elif side == SIDE_SELL:
                    self._swim_sell_flow += 1.0

        # Only PN_TOM drives core flow, micro, sequence & lead-lag triggers
        if sub != PN_TOM:
            # Also allow secondary submarket moves to arm lead state immediately
            return

        self._last_pn_ts = ts
        if side == SIDE_BUY:
            self._buy_flow += 1.0
        elif side == SIDE_SELL:
            self._sell_flow += 1.0

        # Prune unbroken rolling sequence windows (NEVER reset at 15s!)
        win = self._pn_win
        while win and (ts - win[0][0]) > 180.0:
            win.popleft()
        win.append((ts, side, price))

        phist = self._pn_price_hist
        while phist and (ts - phist[0][0]) > 180.0:
            phist.popleft()
        phist.append((ts, price))

        # --- Family 1: MICRO ---
        bid = self._sub_bid[PN_TOM]
        ask = self._sub_ask[PN_TOM]
        bid_ts = self._sub_bid_ts[PN_TOM]
        ask_ts = self._sub_ask_ts[PN_TOM]
        max_book_skew = 120.0 if self._legacy_v1_mode else 30.0
        has_both = (bid > 0.0 and ask > 0.0 and bid_ts >= 0.0 and ask_ts >= 0.0 and abs(bid_ts - ask_ts) <= max_book_skew)
        cur_spread = (ask - bid) if has_both else math.nan

        if side == SIDE_BUY:
            if has_both and price > ask:
                self._emit(0)   # BUY_ABOVE_SELL
            if self._pn_last_side == SIDE_BUY and self._pn_last_side_px > 0.0 and price > self._pn_last_side_px and (ts - self._pn_last_side_ts) <= 90.0:
                self._emit(2)   # UNIFIED_NEXT_BUY_UP
            if self._pn_prev_buy_px > 0.0 and price > self._pn_prev_buy_px and has_both and price < ask:
                self._emit(4)   # BUY_ADVANCING
            if has_both and math.isfinite(self._pn_prev_spread) and cur_spread < self._pn_prev_spread - 5_000.0 and price > self._pn_prev_buy_px:
                self._emit(11)  # CROSS_TIGHTENING_BUY
            self._pn_prev_buy_px = price
            # Same-price burst buy
            sq = self._pn_same_px_buy
            while sq and (ts - sq[0][0]) > 60.0:
                sq.popleft()
            sq.append((ts, price))
            if not suppress_burst and sum(1 for _, p in sq if abs(p - price) <= 10_000.0) >= 3:
                self._emit(9)   # SAME_PRICE_BURST_BUY
            # Buy streak up (crosses 15s boundaries seamlessly)
            if price >= self._pn_last_buy_streak_px and self._pn_buy_streak > 0 and (ts - self._pn_last_side_ts) <= 90.0:
                self._pn_buy_streak += 1
            else:
                self._pn_buy_streak = 1
            self._pn_sell_streak = 0
            self._pn_last_buy_streak_px = price
            if self._pn_buy_streak >= 3:
                self._emit(13)  # BUY_STREAK_UP

        elif side == SIDE_SELL:
            if has_both and price < bid:
                self._emit(1)   # SELL_BELOW_BUY
            if self._pn_last_side == SIDE_SELL and self._pn_last_side_px > 0.0 and price < self._pn_last_side_px and (ts - self._pn_last_side_ts) <= 90.0:
                self._emit(3)   # UNIFIED_NEXT_SELL_DN
            if self._pn_prev_sell_px > 0.0 and price < self._pn_prev_sell_px and has_both and price > bid:
                self._emit(5)   # SELL_ADVANCING
            if has_both and math.isfinite(self._pn_prev_spread) and cur_spread < self._pn_prev_spread - 5_000.0 and price < self._pn_prev_sell_px:
                self._emit(12)  # CROSS_TIGHTENING_SELL
            self._pn_prev_sell_px = price
            # Same-price burst sell
            sq = self._pn_same_px_sell
            while sq and (ts - sq[0][0]) > 60.0:
                sq.popleft()
            sq.append((ts, price))
            if not suppress_burst and sum(1 for _, p in sq if abs(p - price) <= 10_000.0) >= 3:
                self._emit(10)  # SAME_PRICE_BURST_SELL
            # Sell streak down
            if self._pn_sell_streak > 0 and price <= self._pn_last_sell_streak_px and (ts - self._pn_last_side_ts) <= 90.0:
                self._pn_sell_streak += 1
            else:
                self._pn_sell_streak = 1
            self._pn_buy_streak = 0
            self._pn_last_sell_streak_px = price
            if self._pn_sell_streak >= 3:
                self._emit(14)  # SELL_STREAK_DOWN

        if math.isfinite(cur_spread):
            self._pn_prev_spread = cur_spread
        self._pn_last_side = side
        self._pn_last_side_px = price
        self._pn_last_side_ts = ts

        # --- Bursts, Dominance & Chop (cross-15s window!) ---
        if not suppress_burst:
            n_b30 = n_s30 = 0
            n_b60 = n_s60 = 0
            flips = 0
            prev_sd = 0
            for t_i, sd_i, _ in win:
                age = ts - t_i
                if age <= 60.0:
                    if sd_i == SIDE_BUY:
                        n_b60 += 1
                    elif sd_i == SIDE_SELL:
                        n_s60 += 1
                if age <= 30.0:
                    if sd_i == SIDE_BUY:
                        n_b30 += 1
                    elif sd_i == SIDE_SELL:
                        n_s30 += 1
                    if prev_sd != 0 and sd_i != 0 and sd_i != prev_sd:
                        flips += 1
                    if sd_i != 0:
                        prev_sd = sd_i
            tot30 = n_b30 + n_s30
            if tot30 >= 5:
                if n_b30 >= 4 and n_b30 >= 2 * max(1, n_s30):
                    self._emit(6)   # OFFER_BURST_BUY
                elif n_s30 >= 4 and n_s30 >= 2 * max(1, n_b30):
                    self._emit(7)   # OFFER_BURST_SELL
                elif n_b30 >= 2 and n_s30 >= 2:
                    self._emit(8)   # OFFER_BURST_TWOSIDED
            if flips >= 4 and tot30 >= 6:
                self._emit(25)      # SIDE_FLIP_CHOP_BURST
            tot60 = n_b60 + n_s60
            if tot60 >= 6:
                if n_b60 / tot60 >= 0.72:
                    self._emit(15)  # BUY_DOMINANCE_SEQ
                elif n_s60 / tot60 >= 0.72:
                    self._emit(16)  # SELL_DOMINANCE_SEQ

        # --- Cross-Submarket Leads (did SWIM / PH / TOD / REV / DAT move first in last 120s?) ---
        lead_checks = (
            (SWIM, 17, 18),
            (PH_TOM, 19, 20),
            (PN_TOD, 21, 22),
            (REV, 23, 24),
            (PH_DAT, 26, 27),
        )
        for src_sub, up_pid, dn_pid in lead_checks:
            m_ts = self._sub_last_move_ts[src_sub]
            if m_ts >= 0.0 and 0.0 <= (ts - m_ts) <= 120.0:
                m_dir = self._sub_last_move_dir[src_sub]
                if self._legacy_v1_mode:
                    if phist and (ts - phist[0][0]) >= 5.0:
                        p_ref = phist[0][1]
                        pn_bps = (price - p_ref) / p_ref * 10_000.0
                        if m_dir > 0 and pn_bps <= 3.0:
                            self._emit(up_pid)
                        elif m_dir < 0 and pn_bps >= -3.0:
                            self._emit(dn_pid)
                else:
                    # V2: compare against PN_TOM's TRUE recent 15-45s move (not 180s-old phist[0]!)
                    p_ref = 0.0
                    for t_h, p_h in reversed(phist):
                        age_h = ts - t_h
                        if 15.0 <= age_h <= 45.0:
                            p_ref = p_h
                            break
                        if age_h > 45.0:
                            break
                    if p_ref > 0.0:
                        pn_bps = (price - p_ref) / p_ref * 10_000.0
                        if m_dir > 0 and pn_bps <= 3.0:
                            self._emit(up_pid)
                        elif m_dir < 0 and pn_bps >= -3.0:
                            self._emit(dn_pid)

    def _lookup_mid_ret(self, ts: float, lookback_sec: float, cur_mid: float) -> float:
        if not (math.isfinite(cur_mid) and cur_mid > 0.0) or not self._mid_hist:
            return 0.0
        target = ts - lookback_sec
        max_lag = max(30.0, lookback_sec * 0.5)
        best_px = math.nan
        # History is ordered ascending in time
        for t_i, p_i in reversed(self._mid_hist):
            if t_i <= target:
                if (target - t_i) <= max_lag and p_i > 0.0:
                    best_px = p_i
                break
        if not math.isfinite(best_px) or best_px <= 0.0:
            return 0.0
        return max(-300.0, min(300.0, math.log(cur_mid / best_px) * 10_000.0))

    def snapshot_features(
        self,
        ts_readout: float,
    ) -> tuple[np.ndarray, float, float, dict[str, Any]]:
        """Read out strictly causal feature snapshot at ``ts_readout`` (NO state reset)."""
        self._decay_to(ts_readout)
        mid_px, sp_bps = self._clean_pn_mid(ts_readout)
        pn_age = (ts_readout - self._last_pn_ts) if self._last_pn_ts >= 0.0 else 9_999.0

        # Update causal midpoint history & EWMA realized volatilities
        if math.isfinite(mid_px) and mid_px > 0.0:
            if math.isfinite(self._last_mid_px) and self._last_mid_px > 0.0 and self._last_mid_ts >= 0.0:
                dt_m = ts_readout - self._last_mid_ts
                if 5.0 <= dt_m <= 120.0:
                    step_r = math.log(mid_px / self._last_mid_px) * 10_000.0
                    # Normalize variance to 15s equivalent step
                    r2_norm = min(10_000.0, (step_r * step_r) * (15.0 / dt_m))
                    self._vol_ewma_3m = (1.0 - 2.0 / 13.0) * self._vol_ewma_3m + (2.0 / 13.0) * r2_norm
                    self._vol_ewma_15m = (1.0 - 2.0 / 61.0) * self._vol_ewma_15m + (2.0 / 61.0) * r2_norm
                    self._vol_ewma_60m = (1.0 - 2.0 / 241.0) * self._vol_ewma_60m + (2.0 / 241.0) * r2_norm
            if not self._mid_hist or (ts_readout - self._mid_hist[-1][0]) >= 14.0:
                self._mid_hist.append((ts_readout, mid_px))
                self._last_mid_px = mid_px
                self._last_mid_ts = ts_readout

        feat = np.zeros(FEATURE_DIM, dtype=np.float32)
        off = 0
        # 1. Compressed log1p multi-decay pattern intensities (36 * 3 = 108)
        pf = np.log1p(np.maximum(0.0, self._pat_fast))
        pm = np.log1p(np.maximum(0.0, self._pat_med))
        ps = np.log1p(np.maximum(0.0, self._pat_slow))
        feat[off:off + PATTERN_COUNT] = pf
        off += PATTERN_COUNT
        feat[off:off + PATTERN_COUNT] = pm
        off += PATTERN_COUNT
        feat[off:off + PATTERN_COUNT] = ps
        off += PATTERN_COUNT

        # 2. Continuous flow imbalance, arrival rate & signed flow (3 * 3 = 9)
        for k in range(3):
            bf = self._buy_flow[k]
            sf = self._sell_flow[k]
            tot = bf + sf
            imb = (bf - sf) / (tot + 1.0)
            feat[off] = imb
            feat[off + 1] = math.log1p(tot)
            feat[off + 2] = math.copysign(math.log1p(abs(bf - sf)), bf - sf)
            off += 3

        # 3. Clean midpoint returns across 8 lookbacks (8)
        for lb in (15.0, 30.0, 60.0, 180.0, 300.0, 900.0, 1800.0, 3600.0):
            feat[off] = self._lookup_mid_ret(ts_readout, lb, mid_px)
            off += 1

        # 4. Volatility & book state (6)
        v3 = math.sqrt(max(1.0, self._vol_ewma_3m))
        v15 = math.sqrt(max(1.0, self._vol_ewma_15m))
        v60 = math.sqrt(max(1.0, self._vol_ewma_60m))
        feat[off] = v3
        feat[off + 1] = v15
        feat[off + 2] = v60
        feat[off + 3] = min(5.0, v3 / max(1.0, v60))
        feat[off + 4] = min(150.0, max(0.0, sp_bps))
        feat[off + 5] = min(10.0, max(0.0, pn_age) / 60.0)
        off += 6

        # 5. Submarket spreads vs PN_TOM + 2m spread changes (9)
        def _sub_sp(s_idx: int) -> float:
            sx = self._sub_last_px[s_idx]
            st = self._sub_last_ts[s_idx]
            if sx > 0.0 and st >= 0.0 and (ts_readout - st) <= 600.0 and math.isfinite(mid_px) and mid_px > 0.0:
                return max(-400.0, min(400.0, (sx - mid_px) / mid_px * 10_000.0))
            return 0.0

        sp_vals: dict[int, float] = {}
        for s_idx in (SWIM, REV, PH_TOM, PN_TOD, PH_TOD, PH_DAT):
            sv = _sub_sp(s_idx)
            sp_vals[s_idx] = sv
            feat[off] = sv
            off += 1
        for s_idx in (SWIM, REV, PH_TOM):
            sp_now = sp_vals[s_idx]
            if self._legacy_v1_mode:
                sp_old = self._prev_spreads.get(s_idx, sp_now)
                feat[off] = max(-200.0, min(200.0, sp_now - sp_old))
            else:
                sh = self._sub_spread_hist[s_idx]
                sp_old = sp_now
                target_t = ts_readout - 120.0
                for t_s, v_s in reversed(sh):
                    if t_s <= target_t:
                        if (target_t - t_s) <= 60.0:
                            sp_old = v_s
                        break
                feat[off] = max(-200.0, min(200.0, sp_now - sp_old))
                if not sh or (ts_readout - sh[-1][0]) >= 14.0:
                    sh.append((ts_readout, sp_now))
            off += 1

        # 6. Family confluence summaries (12)
        bf_s = float(sum(pf[i] for i in _BULL_PIDS))
        br_s = float(sum(pf[i] for i in _BEAR_PIDS))
        bm_s = float(sum(pm[i] for i in _BULL_PIDS))
        brm_s = float(sum(pm[i] for i in _BEAR_PIDS))
        bs_s = float(sum(ps[i] for i in _BULL_PIDS))
        brs_s = float(sum(ps[i] for i in _BEAR_PIDS))
        nm_30 = float(sum(pf[i] for i in _BULL_MICRO) - sum(pf[i] for i in _BEAR_MICRO))
        ns_180 = float(sum(pm[i] for i in _BULL_SEQ_LEAD) - sum(pm[i] for i in _BEAR_SEQ_LEAD))
        chop_30 = float(pf[25] + pf[8]) / (bf_s + br_s + pf[25] + pf[8] + 1.0)
        feat[off:off + 12] = (
            bf_s, br_s, bf_s - br_s,
            bm_s, brm_s, bm_s - brm_s,
            bs_s, brs_s, bs_s - brs_s,
            nm_30, ns_180, chop_30,
        )
        off += 12

        # 7. V2 stationary structural features (8; zeros in legacy_v1_mode)
        if not self._legacy_v1_mode:
            ph_b3, ph_s3 = self._ph_buy_flow[0], self._ph_sell_flow[0]
            ph_b15, ph_s15 = self._ph_buy_flow[1], self._ph_sell_flow[1]
            sw_b3, sw_s3 = self._swim_buy_flow[0], self._swim_sell_flow[0]
            sw_b15, sw_s15 = self._swim_buy_flow[1], self._swim_sell_flow[1]
            feat[off] = (ph_b3 - ph_s3) / (ph_b3 + ph_s3 + 1.0)
            feat[off + 1] = (ph_b15 - ph_s15) / (ph_b15 + ph_s15 + 1.0)
            feat[off + 2] = (sw_b3 - sw_s3) / (sw_b3 + sw_s3 + 1.0)
            feat[off + 3] = (sw_b15 - sw_s15) / (sw_b15 + sw_s15 + 1.0)
            alpha_30m = 2.0 / 121.0  # 30m EWMA on 15s ticks
            for k_off, s_idx in enumerate((PH_TOM, SWIM, PN_TOD)):
                sv = sp_vals[s_idx]
                st_sub = self._sub_last_ts[s_idx]
                if st_sub >= 0.0 and (ts_readout - st_sub) <= 600.0:
                    mu = self._sp_ewma_mean.get(s_idx, sv)
                    var = self._sp_ewma_var.get(s_idx, 100.0)
                    diff = sv - mu
                    mu_new = mu + alpha_30m * diff
                    var_new = (1.0 - alpha_30m) * (var + alpha_30m * diff * diff)
                    self._sp_ewma_mean[s_idx] = mu_new
                    self._sp_ewma_var[s_idx] = max(4.0, var_new)
                    z_sp = diff / math.sqrt(max(4.0, var))
                    feat[off + 4 + k_off] = max(-5.0, min(5.0, z_sp))
                else:
                    feat[off + 4 + k_off] = 0.0
            pn_tot3 = self._buy_flow[1] + self._sell_flow[1]
            ph_tot3 = ph_b3 + ph_s3
            feat[off + 7] = ph_tot3 / (pn_tot3 + ph_tot3 + 1.0)
        off += 8

        # 8. Tehran cyclical clock features (4)
        clk = tehran_clock_info(ts_readout)
        feat[off] = clk.sin_day
        feat[off + 1] = clk.cos_day
        feat[off + 2] = clk.sin_week
        feat[off + 3] = clk.cos_week
        off += 4

        # Replace any non-finite defensively
        np.nan_to_num(feat, copy=False, nan=0.0, posinf=0.0, neginf=0.0)

        # Lightweight active pattern summary for live UI explainability
        top_idx = np.argsort(self._pat_fast)[::-1][:5]
        active = {
            "top_patterns": [
                {
                    "code": PATTERN_NAMES[int(i)],
                    "label_fa": PATTERN_NAMES_FA[PATTERN_NAMES[int(i)]],
                    "intensity_30s": round(float(self._pat_fast[int(i)]), 2),
                    "intensity_180s": round(float(self._pat_med[int(i)]), 2),
                }
                for i in top_idx
                if self._pat_fast[int(i)] >= 0.25
            ],
            "net_fast_score": round(bf_s - br_s, 3),
            "net_med_score": round(bm_s - brm_s, 3),
            "chop_ratio_30s": round(chop_30, 3),
        }
        return feat, mid_px, pn_age, active


_SUB_MAP: Final[dict[tuple[str, str], int]] = {
    ("TOMORROW", "PAPER_NORMAL"): PN_TOM,
    ("TODAY", "PAPER_NORMAL"): PN_TOD,
    ("CASH", "PAPER_NORMAL"): PN_TOD,
    ("TOMORROW", "PHYSICAL"): PH_TOM,
    ("TODAY", "PHYSICAL"): PH_TOD,
    ("CASH", "PHYSICAL"): PH_TOD,
    ("TOMORROW", "PAPER_SWIM"): SWIM,
    ("TOMORROW", "PAPER_REVERSE"): REV,
    ("DAY_AFTER_TOMORROW", "PHYSICAL"): PH_DAT,
}
_SIDE_MAP: Final[dict[str, int]] = {"BUY": SIDE_BUY, "SELL": SIDE_SELL}


def parse_iso_utc_epoch(iso_str: str) -> int:
    """Parse ISO-8601 UTC timestamp string (with or without fractional seconds) to epoch sec."""
    s = str(iso_str or "").strip()
    if not s:
        raise ValueError("Empty ISO timestamp")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _resolve_postgres_host() -> str:
    env_host = str(os.environ.get("MARKET_POSTGRES_HOST") or "").strip()
    if env_host:
        return env_host
    probe = subprocess.run(
        [
            "docker",
            "inspect",
            "-f",
            "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
            _POSTGRES_CONTAINER,
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    host = probe.stdout.strip()
    if not host:
        raise RuntimeError(f"Could not resolve IP for Postgres container {_POSTGRES_CONTAINER}")
    return host


def sync_clean_abshodeh_archive_from_postgres(
    archive_db: Path | str = DEFAULT_CLEAN_OFFERS_ARCHIVE_DB,
    *,
    password_file: str | None = None,
    log_progress: bool = True,
) -> dict[str, Any]:
    """Incrementally sync clean Abshodeh offers from Postgres (read-only).

    Exact canonical parity with repo-wide ``da7c5c69`` exclusion lock:
    - Excludes ALL ``CONDITIONAL_MARKET_FACT`` rows (physical & non-physical).
    - Excludes ALL ``private_gold_scrubbed_offers.is_ml_spot_eligible = FALSE`` rows.
    """
    import psycopg2  # Lazy import so unit tests/live daemon stay lightweight

    t0 = time.time()
    db_path = Path(archive_db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    pw_path = Path(
        password_file
        or os.environ.get("MARKET_POSTGRES_PASSWORD_FILE")
        or _DEFAULT_POSTGRES_PASSWORD_FILE
    )
    password = pw_path.read_text(encoding="utf-8").strip()
    pg_host = _resolve_postgres_host()

    scon = sqlite3.connect(str(db_path), timeout=60.0)
    pg_con = None
    pg_cur = None
    try:
        scon.execute("PRAGMA journal_mode=WAL;")
        scon.execute("PRAGMA synchronous=NORMAL;")
        scon.execute("PRAGMA busy_timeout=60000;")
        scon.execute(
            """
            CREATE TABLE IF NOT EXISTS abshodeh_offers (
                occurred_epoch INTEGER NOT NULL,
                settlement TEXT NOT NULL,
                trade_form TEXT NOT NULL,
                side TEXT NOT NULL,
                price_toman REAL NOT NULL,
                is_conditional INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        scon.execute(
            "CREATE INDEX IF NOT EXISTS idx_clean_ab_ep ON abshodeh_offers(occurred_epoch)"
        )
        scon.execute(
            "CREATE TABLE IF NOT EXISTS cache_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        flag_row = scon.execute(
            "SELECT value FROM cache_meta WHERE key = 'clean_filter_version'"
        ).fetchone()
        if not flag_row or str(flag_row[0]) != _CLEAN_FILTER_VERSION:
            if log_progress:
                print(f"[sync] Rebuilding clean archive {db_path} ({_CLEAN_FILTER_VERSION}) ...")
            scon.execute("DELETE FROM abshodeh_offers")
            scon.execute("DELETE FROM cache_meta")
            scon.commit()
            since_ep = None
        else:
            mx_row = scon.execute("SELECT MAX(occurred_epoch) FROM abshodeh_offers").fetchone()
            since_ep = int(mx_row[0]) if (mx_row and mx_row[0] is not None) else None

        pg_con = psycopg2.connect(
            host=pg_host,
            port=int(os.environ.get("MARKET_POSTGRES_PORT") or "5432"),
            dbname=str(os.environ.get("MARKET_POSTGRES_DB") or "market_archive"),
            user=str(os.environ.get("MARKET_POSTGRES_USER") or "market_data"),
            password=password,
            options="-c default_transaction_read_only=on",
            connect_timeout=15,
        )
        pg_cur = pg_con.cursor(name="abshodeh_traj_clean_sync")
        pg_cur.itersize = 50_000
        where_parts = [
            "mf.quality_state = 'ELIGIBLE'",
            "pgo.price_unit = 'TOMAN_PER_MESGHAL_750'",
            "pgo.offered_price > 0",
            "NOT ('CONDITIONAL_MARKET_FACT' = ANY(COALESCE(mf.quality_reason_codes, ARRAY[]::text[])))",
            "COALESCE(pgs.is_ml_spot_eligible, TRUE)",
        ]
        params: list[Any] = []
        if since_ep is not None:
            where_parts.append("mf.occurred_at_utc > to_timestamp(%s::double precision)")
            params.append(float(since_ep))
        sql = (
            "SELECT EXTRACT(EPOCH FROM mf.occurred_at_utc)::bigint, "
            "pgo.settlement, pgo.trade_form, pgo.side, pgo.offered_price, 0 "
            "FROM market_data.market_facts AS mf "
            "JOIN market_data.private_gold_offers AS pgo ON pgo.fact_id = mf.fact_id "
            "LEFT JOIN market_data.private_gold_scrubbed_offers AS pgs ON pgs.fact_id = mf.fact_id "
            "WHERE " + " AND ".join(where_parts) + " "
            "ORDER BY mf.occurred_at_utc ASC"
        )
        if log_progress:
            mode_str = f"incremental > {since_ep}" if since_ep is not None else "full backfill"
            print(f"[sync] Streaming clean offers from Postgres ({mode_str}) ...")
        pg_cur.execute(sql, params)

        batch: list[tuple[int, str, str, str, float, int]] = []
        added = 0
        for ep_v, st_v, tf_v, sd_v, px_v, cond_v in pg_cur:
            if px_v is None:
                continue
            try:
                px_f = float(px_v)
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(px_f) and _ABS_MIN_PRICE <= px_f <= _ABS_MAX_PRICE):
                continue
            st_s = str(st_v or "").strip().upper()
            tf_s = str(tf_v or "").strip().upper()
            cond_i = 1 if cond_v else 0
            if tf_s == "PHYSICAL" and cond_i == 1:
                continue
            batch.append((int(ep_v), st_s, tf_s, str(sd_v or "").strip().upper(), px_f, cond_i))
            if len(batch) >= 25_000:
                scon.executemany(
                    "INSERT INTO abshodeh_offers VALUES (?, ?, ?, ?, ?, ?)",
                    batch,
                )
                added += len(batch)
                batch.clear()
                if log_progress and added % 500_000 == 0:
                    print(f"[sync]   synced={added:,} rows ({time.time()-t0:.1f}s)")
        if batch:
            scon.executemany("INSERT INTO abshodeh_offers VALUES (?, ?, ?, ?, ?, ?)", batch)
            added += len(batch)
            batch.clear()

        total_row = scon.execute("SELECT COUNT(*), MAX(occurred_epoch) FROM abshodeh_offers").fetchone()
        total_rows = int(total_row[0] or 0)
        max_ep = int(total_row[1] or 0)
        scon.execute("INSERT OR REPLACE INTO cache_meta VALUES ('clean_filter_version', ?)", (_CLEAN_FILTER_VERSION,))
        scon.execute("INSERT OR REPLACE INTO cache_meta VALUES ('exclude_conditional_physical', '1')")
        scon.execute("INSERT OR REPLACE INTO cache_meta VALUES ('last_sync_epoch', ?)", (str(int(time.time())),))
        scon.execute("INSERT OR REPLACE INTO cache_meta VALUES ('total_rows', ?)", (str(total_rows),))
        scon.commit()
        if log_progress:
            print(
                f"[sync] DONE in {time.time()-t0:.1f}s | added={added:,} total={total_rows:,} max_ep={max_ep}"
            )
        return {"added_rows": added, "total_rows": total_rows, "max_epoch": max_ep}
    finally:
        if pg_cur is not None:
            try:
                pg_cur.close()
            except Exception:
                pass
        if pg_con is not None:
            try:
                pg_con.close()
            except Exception:
                pass
        scon.close()


def fetch_live_market_store_offers(
    db_path: Path | str = DEFAULT_LIVE_MARKET_STORE_DB,
    *,
    min_iso_utc: str | None = None,
    max_iso_utc: str | None = None,
    min_id: int | None = None,
) -> list[tuple[int, int, int, int, float]]:
    """Read eligible Abshodeh offers read-only from ``market-store.sqlite``.

    Strictly EXCLUDES ALL conditional offers (``COALESCE(is_conditional, 0) = 0``),
    matching repo-wide ``da7c5c69`` canonical parity.
    Returns ``(row_id, event_epoch, submarket_idx, side_int, price_toman)``.
    """
    p = Path(db_path)
    q_path = urllib.parse.quote(str(p.resolve()), safe="/:")
    clauses = [
        "instrument = 'MELTED_GOLD_PRIVATE'",
        "source_code = 'PRIVATE_GOLD_CHANNEL'",
        "event_type = 'OFFER'",
        "quality_state = 'ELIGIBLE'",
        "price_unit = 'TOMAN_PER_MESGHAL_750'",
        "price_num > 0",
        "COALESCE(is_conditional, 0) = 0",
    ]
    params: list[Any] = []
    if min_id is not None:
        clauses.append("id > ?")
        params.append(int(min_id))
    if min_iso_utc is not None:
        clauses.append("event_time_utc > ?")
        params.append(str(min_iso_utc))
    if max_iso_utc is not None:
        clauses.append("event_time_utc <= ?")
        params.append(str(max_iso_utc))

    sql = (
        "SELECT id, event_time_utc, settlement_term, trade_form, side, price_num "
        "FROM market_observations WHERE "
        + " AND ".join(clauses)
        + " ORDER BY event_time_utc ASC, id ASC"
    )
    con = sqlite3.connect(f"file:{q_path}?mode=ro", uri=True, timeout=30.0)
    try:
        rows = con.execute(sql, params).fetchall()
    finally:
        con.close()

    out: list[tuple[int, int, int, int, float]] = []
    for row_id, ev_iso, st_v, tf_v, sd_v, px_v in rows:
        sub = _SUB_MAP.get((str(st_v or "").strip().upper(), str(tf_v or "").strip().upper()), -1)
        if sub < 0:
            continue
        side = _SIDE_MAP.get(str(sd_v or "").strip().upper(), SIDE_UNKNOWN)
        try:
            ep = parse_iso_utc_epoch(str(ev_iso))
        except Exception:
            continue
        out.append((int(row_id), ep, sub, side, float(px_v)))
    return out


def build_15s_dataset(
    *,
    archive_db: Path | str = DEFAULT_OFFERS_ARCHIVE_DB,
    live_store_db: Path | str | None = None,
    cache_path: Path | str | None = DEFAULT_DATASET_CACHE_PATH,
    force_rebuild: bool = False,
    legacy_v1_mode: bool = False,
    since_epoch: int | None = None,
    until_epoch: int | None = None,
    log_progress: bool = True,
) -> dict[str, Any]:
    """Stream the full multi-month Abshodeh archive into unbroken 15s trajectory arrays."""
    cpath = Path(cache_path) if cache_path is not None else None
    if cpath is not None and cpath.exists() and not force_rebuild and since_epoch is None and until_epoch is None:
        if log_progress:
            print(f"[dataset] Loading cached 15s dataset from {cpath}")
        z = np.load(cpath, allow_pickle=False)
        return {
            "timestamps": z["timestamps"],
            "session_ids": z["session_ids"],
            "mid_px": z["mid_px"],
            "pn_age_sec": z["pn_age_sec"],
            "X": z["X"],
            "Y": z["Y"],
            "target_valid": z["target_valid"],
            "feature_names": tuple(str(s) for s in z["feature_names"].tolist()),
            "offer_count": int(z["offer_count"][0]),
            "dropped_extreme_targets": int(z["dropped_extreme_targets"][0]),
        }

    t0 = time.time()
    db_path = Path(archive_db)
    q_path = urllib.parse.quote(str(db_path.resolve()), safe="/:")
    con = sqlite3.connect(f"file:{q_path}?mode=ro", uri=True, timeout=60.0)
    try:
        con.execute("BEGIN")
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info(abshodeh_offers)").fetchall()}
        clauses = ["price_toman > 0"]
        if "is_conditional" in cols:
            clauses.append("COALESCE(is_conditional, 0) = 0")
        params: list[Any] = []
        if since_epoch is not None:
            clauses.append("occurred_epoch >= ?")
            params.append(int(since_epoch))
        if until_epoch is not None:
            clauses.append("occurred_epoch <= ?")
            params.append(int(until_epoch))
        where_sql = " AND ".join(clauses)
        n_rows_est = int(con.execute(f"SELECT COUNT(*) FROM abshodeh_offers WHERE {where_sql}", params).fetchone()[0])
        if log_progress:
            print(f"[dataset] Streaming {n_rows_est:,} offers chronologically from {db_path} ...")

        cur = con.execute(
            f"""
            SELECT occurred_epoch, settlement, trade_form, side, price_toman
            FROM abshodeh_offers
            WHERE {where_sql}
            ORDER BY occurred_epoch ASC, rowid ASC
            """,
            params,
        )

        state = ContinuousOfferStreamState(legacy_v1_mode=legacy_v1_mode)
        ts_list: list[int] = []
        sess_list: list[int] = []
        mid_list: list[float] = []
        age_list: list[float] = []
        x_list: list[np.ndarray] = []

        next_tick: int = -1
        session_id: int = 0
        last_open_tick: int = -1
        ingested: int = 0
        max_archive_ep: int = -1
        report_every: int = 500_000

        def _emit_tick(tick_ep: int) -> None:
            nonlocal session_id, last_open_tick
            if not tehran_clock_info(tick_ep).is_open:
                return
            feat, mid_px, pn_age, _ = state.snapshot_features(float(tick_ep))
            if not (math.isfinite(mid_px) and mid_px > 0.0) or pn_age > 300.0:
                return
            if last_open_tick >= 0 and (tick_ep - last_open_tick) > 1_800:
                session_id += 1
            last_open_tick = tick_ep
            ts_list.append(tick_ep)
            sess_list.append(session_id)
            mid_list.append(mid_px)
            age_list.append(pn_age)
            x_list.append(feat)

        rows = cur.fetchmany(50_000)
        while rows:
            for ep_v, st_v, tf_v, sd_v, px_v in rows:
                ep_i = int(ep_v)
                if ep_i > max_archive_ep:
                    max_archive_ep = ep_i
                if next_tick < 0:
                    next_tick = ((ep_i // STEP_SEC) + 1) * STEP_SEC
                # Advance 15s readout heartbeats STRICTLY BEFORE ingesting future offer (ep_i > next_tick)
                while ep_i > next_tick:
                    _emit_tick(next_tick)
                    next_tick += STEP_SEC
                sub = _SUB_MAP.get((str(st_v or "").strip().upper(), str(tf_v or "").strip().upper()), -1)
                if sub >= 0:
                    side = _SIDE_MAP.get(str(sd_v or "").strip().upper(), SIDE_UNKNOWN)
                    state.ingest_offer(float(ep_i), sub, side, float(px_v))
                    ingested += 1
                    if log_progress and ingested % report_every == 0:
                        print(f"[dataset]   ingested={ingested:,}/{n_rows_est:,} ticks={len(ts_list):,} ({time.time()-t0:.1f}s)")
            rows = cur.fetchmany(50_000)
        # Splice live tail from market-store.sqlite chronologically through the same unbroken stream
        if live_store_db is not None and Path(live_store_db).exists() and until_epoch is None:
            min_iso = None
            if max_archive_ep > 0:
                min_iso = datetime.fromtimestamp(max_archive_ep, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            live_rows = fetch_live_market_store_offers(live_store_db, min_iso_utc=min_iso)
            live_rows.sort(key=lambda r: (r[1], r[0]))
            live_added = 0
            for _, ep_i, sub, side, px_f in live_rows:
                if max_archive_ep > 0 and ep_i <= max_archive_ep:
                    continue
                if since_epoch is not None and ep_i < int(since_epoch):
                    continue
                if next_tick < 0:
                    next_tick = ((ep_i // STEP_SEC) + 1) * STEP_SEC
                while ep_i > next_tick:
                    _emit_tick(next_tick)
                    next_tick += STEP_SEC
                state.ingest_offer(float(ep_i), sub, side, px_f, allow_minor_jitter_sec=5.0)
                ingested += 1
                live_added += 1
            if log_progress and live_added > 0:
                print(f"[dataset] Spliced {live_added:,} live tail offers from {live_store_db}")
        if next_tick >= 0:
            _emit_tick(next_tick)
    finally:
        con.close()

    timestamps = np.asarray(ts_list, dtype=np.int64)
    session_ids = np.asarray(sess_list, dtype=np.int32)
    mid_px = np.asarray(mid_list, dtype=np.float64)
    pn_age_sec = np.asarray(age_list, dtype=np.float32)
    X = np.vstack(x_list).astype(np.float32) if x_list else np.empty((0, FEATURE_DIM), dtype=np.float32)
    n = len(timestamps)

    # Exact 60-step future clean midpoint log-return trajectory (bps)
    Y = np.zeros((n, HORIZON_STEPS), dtype=np.float32)
    target_valid = np.zeros(n, dtype=bool)
    dropped_extreme = 0
    if n > HORIZON_STEPS:
        log_mid = np.log(np.maximum(1.0, mid_px)) * 10_000.0
        max_i = n - HORIZON_STEPS
        same_sess = session_ids[:max_i] == session_ids[HORIZON_STEPS:]
        exact_span = (timestamps[HORIZON_STEPS:] - timestamps[:max_i]) == (HORIZON_STEPS * STEP_SEC)
        fresh_start = pn_age_sec[:max_i] <= 120.0
        fresh_end = pn_age_sec[HORIZON_STEPS:] <= 120.0
        base_ok = same_sess & exact_span & fresh_start & fresh_end
        ok_idx = np.flatnonzero(base_ok)
        for i in ok_idx:
            path = log_mid[i + 1:i + 1 + HORIZON_STEPS] - log_mid[i]
            if not np.all(np.isfinite(path)) or np.max(np.abs(path)) > 400.0:
                dropped_extreme += 1
                continue
            Y[i] = path.astype(np.float32)
            target_valid[i] = True

    if log_progress:
        print(
            f"[dataset] DONE in {time.time()-t0:.1f}s | offers={ingested:,} "
            f"ticks={n:,} sessions={session_id+1} valid_targets={int(target_valid.sum()):,} "
            f"dropped_extreme={dropped_extreme}"
        )

    if cpath is not None and since_epoch is None and until_epoch is None:
        cpath.parent.mkdir(parents=True, exist_ok=True)
        tmp = cpath.with_name(f".{cpath.name}.tmp.npz")
        np.savez(
            tmp,
            timestamps=timestamps,
            session_ids=session_ids,
            mid_px=mid_px,
            pn_age_sec=pn_age_sec,
            X=X,
            Y=Y,
            target_valid=target_valid,
            feature_names=np.asarray(FEATURE_NAMES, dtype=str),
            offer_count=np.asarray([ingested], dtype=np.int64),
            dropped_extreme_targets=np.asarray([dropped_extreme], dtype=np.int64),
        )
        tmp.replace(cpath)
        if log_progress:
            print(f"[dataset] Saved cache to {cpath} ({cpath.stat().st_size / 1e6:.1f} MB)")

    return {
        "timestamps": timestamps,
        "session_ids": session_ids,
        "mid_px": mid_px,
        "pn_age_sec": pn_age_sec,
        "X": X,
        "Y": Y,
        "target_valid": target_valid,
        "feature_names": FEATURE_NAMES,
        "offer_count": ingested,
        "dropped_extreme_targets": dropped_extreme,
    }
