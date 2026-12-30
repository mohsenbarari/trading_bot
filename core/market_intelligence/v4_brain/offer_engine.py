"""Shared chronological offer-by-offer engine & 6D dynamic pattern scorer for V4.0.

Key guarantees:
1. Single chronological scan over Abshodeh ``abshodeh_offers_4m.sqlite3`` (all 7 submarkets:
   ``PN_TOM, PN_TOD, PH_TOM, PH_TOD, SWIM, REV, PH_DAT``) shared by Desk 3 (Bubble) and Desk 4
   (Abshodeh Price) with independent target heads.
2. Strict zero-lookahead causality: mutating any offer after timestamp ``T`` leaves all pattern
   events and dense features at ``<= T`` bit-for-bit identical.
3. Warmup & intraday reopen burst suppression: respects ``abshodeh_market_state`` so
   ``09:00-09:02`` Tehran and ``30s`` after any ``>120s`` pause suppress false ``OFFER_BURST_*``.
4. ``DynamicPatternScorer6D``: Empirical-Bayes shrunk conditional lifts across the 6 context
   dimensions (regime, long_ctx, med_ctx, short_ctx, jalali_weekday, tehran_session) plus top
   pairwise pattern interaction lifts — fitted strictly inside each walk-forward training fold.
5. ``scan_herat_stream_to_grid``: separates quote ``OFFER`` flow from executed ``TRADE`` flow
   with an explicit ``use_trade_quantity_weights`` toggle for clean A/B testing.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import time
import math
from pathlib import Path
import sqlite3
from typing import Any, Final, Mapping, Sequence
import urllib.parse

import numpy as np

from .clock_calendar import tehran_clock_fields, to_tehran_dt
from .contracts import HERAT_TYPO_HI, HERAT_TYPO_LO, V4_ARCHIVE_CACHE_DIR

# 7 Abshodeh submarkets (added PH_DAT = DAY_AFTER_TOMORROW / PHYSICAL!)
PN_TOM, PN_TOD, PH_TOM, PH_TOD, SWIM, REV, PH_DAT = range(7)
SUBMARKET_COUNT: Final[int] = 7
SUBMARKET_LABELS: Final[tuple[str, ...]] = (
    "PN_TOM", "PN_TOD", "PH_TOM", "PH_TOD", "SWIM", "REV", "PH_DAT",
)

SIDE_UNKNOWN, SIDE_BUY, SIDE_SELL = 0, 1, -1

# Crisp, non-redundant V4 offer-by-offer pattern catalog (36 patterns across 3 families)
V4_PATTERN_NAMES: Final[tuple[str, ...]] = (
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
PATTERN_COUNT: Final[int] = len(V4_PATTERN_NAMES)
PATTERN_INDEX: Final[dict[str, int]] = {name: i for i, name in enumerate(V4_PATTERN_NAMES)}

V4_PATTERN_NAMES_FA: Final[dict[str, str]] = {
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


def map_abshodeh_submarket(settlement: str, trade_form: str) -> int:
    """Map ``(settlement, trade_form)`` to integer submarket id ``0..6`` or ``-1``."""
    st = str(settlement or "").strip().upper()
    tf = str(trade_form or "").strip().upper()
    if tf == "PAPER_NORMAL" and st == "TOMORROW":
        return PN_TOM
    if tf == "PAPER_NORMAL" and st in {"TODAY", "CASH"}:
        return PN_TOD
    if tf == "PHYSICAL" and st == "TOMORROW":
        return PH_TOM
    if tf == "PHYSICAL" and st in {"TODAY", "CASH"}:
        return PH_TOD
    if tf == "PAPER_SWIM" and st == "TOMORROW":
        return SWIM
    if tf == "PAPER_REVERSE" and st == "TOMORROW":
        return REV
    if tf == "PHYSICAL" and st == "DAY_AFTER_TOMORROW":
        return PH_DAT
    return -1


def load_abshodeh_offers_arrays(
    *,
    cache_db: Path | str | None = None,
    since_epoch: int | None = None,
    until_epoch: int | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Load Abshodeh offer archive into compact NumPy arrays (read-only, chronological)."""
    path = Path(cache_db) if cache_db is not None else (V4_ARCHIVE_CACHE_DIR / "abshodeh_offers_4m.sqlite3")
    q_path = urllib.parse.quote(str(path.resolve()), safe="/:")
    con = sqlite3.connect(f"file:{q_path}?mode=ro", uri=True, timeout=30.0)
    try:
        con.execute("BEGIN")
        clauses = ["price_toman > 0"]
        params: list[Any] = []
        if since_epoch is not None:
            clauses.append("occurred_epoch >= ?")
            params.append(int(since_epoch))
        if until_epoch is not None:
            clauses.append("occurred_epoch <= ?")
            params.append(int(until_epoch))
        where_sql = " AND ".join(clauses)
        n_est = int(con.execute(f"SELECT COUNT(*) FROM abshodeh_offers WHERE {where_sql}", params).fetchone()[0])

        epochs = np.empty(n_est, dtype=np.int64)
        subs = np.empty(n_est, dtype=np.int8)
        sides = np.empty(n_est, dtype=np.int8)
        prices = np.empty(n_est, dtype=np.float64)

        cur = con.execute(
            f"""
            SELECT occurred_epoch, settlement, trade_form, side, price_toman
            FROM abshodeh_offers
            WHERE {where_sql}
            ORDER BY occurred_epoch ASC, rowid ASC
            """,
            params,
        )
        i = 0
        sub_map = {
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
        side_map = {"BUY": SIDE_BUY, "SELL": SIDE_SELL}
        rows = cur.fetchmany(50_000)
        while rows:
            for ep, st, tf, sd, px in rows:
                sid = sub_map.get((str(st or "").strip().upper(), str(tf or "").strip().upper()), -1)
                if sid < 0 or i >= n_est:
                    continue
                epochs[i] = ep
                subs[i] = sid
                sides[i] = side_map.get(str(sd or "").strip().upper(), SIDE_UNKNOWN)
                prices[i] = px
                i += 1
            rows = cur.fetchmany(50_000)
        return epochs[:i], subs[:i], sides[:i], prices[:i]
    finally:
        con.close()


class HeratTypoScrubber:
    """Single source of truth for causal Herat FX rolling-median typo scrubbing."""

    def __init__(
        self,
        *,
        lo: float = HERAT_TYPO_LO,
        hi: float = HERAT_TYPO_HI,
        max_window: int = 50,
        min_window: int = 5,
        gap_reset_sec: int = 6 * 3_600,
        escape_count: int = 5,
    ) -> None:
        self.lo = float(lo)
        self.hi = float(hi)
        self.max_window = max(10, int(max_window))
        self.min_window = max(3, int(min_window))
        self.gap_reset_sec = int(gap_reset_sec)
        self.escape_count = max(3, int(escape_count))
        self.recent_px: list[float] = []
        self.last_valid_ep: int = -1
        self.last_session_med: float | None = None
        self.consec_rej: list[float] = []
        self.last_rej_ep: int = -1

    def seed_from_session(
        self,
        desc_rows: Sequence[tuple[int, float]],
        *,
        fallback_anchor_px: float | None = None,
    ) -> None:
        """Seed strictly from the LATEST contiguous session (stops at first ``> 6h`` gap)."""
        session_rev: list[tuple[int, float]] = []
        prev_ep: int | None = None
        for ep_v, px_v in desc_rows:
            try:
                ep_i = int(ep_v)
                px_f = float(px_v)
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(px_f) and px_f > 0.0):
                continue
            if prev_ep is not None and (prev_ep - ep_i) > self.gap_reset_sec:
                break
            session_rev.append((ep_i, px_f))
            prev_ep = ep_i
        clean = list(reversed(session_rev))
        self.recent_px = [p for _, p in clean][-self.max_window:]
        self.last_valid_ep = clean[-1][0] if clean else -1
        if len(self.recent_px) >= self.min_window:
            s_init = sorted(self.recent_px)
            self.last_session_med = float(s_init[len(s_init) // 2])
        elif fallback_anchor_px is not None and math.isfinite(float(fallback_anchor_px)) and float(fallback_anchor_px) > 0.0:
            self.last_session_med = float(fallback_anchor_px)
        else:
            self.last_session_med = None
        self.consec_rej.clear()
        self.last_rej_ep = -1

    def accept(self, ep: int, price: float) -> bool:
        """Return True if ``price`` at ``ep`` is accepted as non-typo (updates internal state)."""
        if not (math.isfinite(price) and price > 0.0):
            return False
        ep_i = int(ep)
        if self.last_valid_ep >= 0 and (ep_i - self.last_valid_ep) > self.gap_reset_sec and self.recent_px:
            if len(self.recent_px) >= self.min_window:
                s_prev = sorted(self.recent_px)
                self.last_session_med = float(s_prev[len(s_prev) // 2])
            self.recent_px.clear()
        if self.last_rej_ep >= 0 and (ep_i - self.last_rej_ep) > self.gap_reset_sec:
            self.consec_rej.clear()

        rejected = False
        if len(self.recent_px) >= self.min_window:
            s_med = sorted(self.recent_px)
            med_p = float(s_med[len(s_med) // 2])
            self.last_session_med = med_p
            if med_p > 0.0 and (price < med_p * self.lo or price > med_p * self.hi):
                rejected = True
        elif self.last_session_med is not None and self.last_session_med > 0.0:
            if price < self.last_session_med * self.lo or price > self.last_session_med * self.hi:
                rejected = True

        if rejected:
            self.consec_rej.append(price)
            self.last_rej_ep = ep_i
            if len(self.consec_rej) >= self.escape_count:
                r_med = sorted(self.consec_rej)[len(self.consec_rej) // 2]
                if r_med > 0.0 and all(0.85 * r_med <= p_r <= 1.15 * r_med for p_r in self.consec_rej):
                    self.recent_px = list(self.consec_rej[-(self.escape_count - 1):])
                    self.last_session_med = float(r_med)
                    self.consec_rej.clear()
                    self.last_rej_ep = -1
                else:
                    self.consec_rej = self.consec_rej[-(self.escape_count - 1):]
                    return False
            else:
                return False
        else:
            self.consec_rej.clear()
            self.last_rej_ep = -1

        self.recent_px.append(price)
        if len(self.recent_px) > self.max_window:
            self.recent_px.pop(0)
        self.last_valid_ep = ep_i
        return True


def _is_burst_suppressed_tehran(ep: int, prev_ep: int, reopen_until: int) -> tuple[bool, int]:
    """Fast inline warmup/reopen/off-hours burst-suppression guard matching ``abshodeh_market_state``."""
    sec_of_day = (ep + 12_600) % 86_400
    # Off-hours (< 09:00 or >= 22:00 Tehran) are strictly suppressed
    if sec_of_day < 32_400 or sec_of_day >= 79_200:
        return True, reopen_until
    # 09:00:00..09:02:00 hard warmup
    if 32_400 <= sec_of_day < 32_520:
        return True, reopen_until
    # Intraday reopen pause > 120s during 09:04..22:00 -> 30s damping (aligns with clock_calendar.py)
    if sec_of_day >= 32_640 and prev_ep > 0 and (ep - prev_ep) > 120:
        reopen_until = ep + 30
    if ep < reopen_until:
        return True, reopen_until
    return False, reopen_until


def scan_abshodeh_offers_chronological(
    epochs: np.ndarray,
    subs: np.ndarray,
    sides: np.ndarray,
    prices: np.ndarray,
    *,
    jump_threshold_bps: float = 12.0,
    spread_ema_alpha: float = 0.08,
    spread_trigger_bps: float = 4.0,
) -> tuple[np.ndarray, np.ndarray]:
    """Strictly causal, submarket-isolated, bps-scaled offer-by-offer scanner over Abshodeh stream."""
    n = len(epochs)
    if n > 0 and np.issubdtype(np.asarray(epochs).dtype, np.floating):
        ep_ok = np.isfinite(epochs)
        if not bool(np.all(ep_ok)):
            epochs = epochs[ep_ok]
            subs = subs[ep_ok]
            sides = sides[ep_ok]
            prices = prices[ep_ok]
            n = len(epochs)
    if n > 1 and not bool(np.all(epochs[:-1] <= epochs[1:])):
        ord_e = np.argsort(epochs, kind="mergesort")
        epochs = epochs[ord_e]
        subs = subs[ord_e]
        sides = sides[ord_e]
        prices = prices[ord_e]
    ev_epochs: list[int] = []
    ev_pids: list[int] = []
    recent_ab: deque[float] = deque(maxlen=50)
    last_ab_med: float = 0.0
    last_ab_clean_ep = -1
    consec_ab_rej: list[float] = []
    last_ab_rej_ep = -1

    # Per-submarket isolated state (zero cross-submarket price mixing!)
    last_buy = [-1.0] * SUBMARKET_COUNT
    last_sell = [-1.0] * SUBMARKET_COUNT
    last_buy_ep = [-1] * SUBMARKET_COUNT
    last_sell_ep = [-1] * SUBMARKET_COUNT
    prev_sub_side = [0] * SUBMARKET_COUNT
    prev_sub_px = [-1.0] * SUBMARKET_COUNT
    prev_sub_ep = [-1] * SUBMARKET_COUNT
    streak_side = [0] * SUBMARKET_COUNT
    streak_len = [0] * SUBMARKET_COUNT
    streak_last_px = [-1.0] * SUBMARKET_COUNT
    streak_last_ep = [-1] * SUBMARKET_COUNT
    same_px_bufs: list[deque[tuple[int, int, float]]] = [deque() for _ in range(SUBMARKET_COUNT)]

    jump_ep = [(-1, 0)] * SUBMARKET_COUNT
    # Per-(submarket, side) EMA of |spread_bps| prevents discount-inversion & bid-ask bounce noise
    sp_ema: dict[tuple[int, int], float] = {}
    last_pn_dir = (0, -1)  # (dir, epoch) for confirming LEAD_*_TO_PN_* moves

    win15: deque[tuple[int, int]] = deque()
    win60_side: deque[tuple[int, int]] = deque()
    dom_side = 0
    dom_len = 0
    dom_last_ep = -1
    prev_global_ep = -1
    reopen_until = -1

    P_BAS = PATTERN_INDEX["BUY_ABOVE_SELL"]
    P_SBB = PATTERN_INDEX["SELL_BELOW_BUY"]
    P_UNBU = PATTERN_INDEX["UNIFIED_NEXT_BUY_UP"]
    P_UNSD = PATTERN_INDEX["UNIFIED_NEXT_SELL_DN"]
    P_BADV = PATTERN_INDEX["BUY_ADVANCING"]
    P_SADV = PATTERN_INDEX["SELL_ADVANCING"]
    P_OBB = PATTERN_INDEX["OFFER_BURST_BUY"]
    P_OBS = PATTERN_INDEX["OFFER_BURST_SELL"]
    P_OB2 = PATTERN_INDEX["OFFER_BURST_TWOSIDED"]
    P_SPB = PATTERN_INDEX["SAME_PRICE_BURST_BUY"]
    P_SPS = PATTERN_INDEX["SAME_PRICE_BURST_SELL"]
    P_CTB = PATTERN_INDEX["CROSS_TIGHTENING_BUY"]
    P_CTS = PATTERN_INDEX["CROSS_TIGHTENING_SELL"]
    P_BSTK = PATTERN_INDEX["BUY_STREAK_UP"]
    P_SSTK = PATTERN_INDEX["SELL_STREAK_DOWN"]
    P_BDOM = PATTERN_INDEX["BUY_DOMINANCE_SEQ"]
    P_SDOM = PATTERN_INDEX["SELL_DOMINANCE_SEQ"]
    P_LSWU = PATTERN_INDEX["LEAD_SWIM_TO_PN_UP"]
    P_LSWD = PATTERN_INDEX["LEAD_SWIM_TO_PN_DOWN"]
    P_LPHU = PATTERN_INDEX["LEAD_PHYSICAL_TO_PAPER_UP"]
    P_LPHD = PATTERN_INDEX["LEAD_PHYSICAL_TO_PAPER_DOWN"]
    P_LTDU = PATTERN_INDEX["LEAD_TODAY_TO_TOMORROW_UP"]
    P_LTDD = PATTERN_INDEX["LEAD_TODAY_TO_TOMORROW_DOWN"]
    P_LRVU = PATTERN_INDEX["LEAD_REVERSE_TO_PAPER_UP"]
    P_LRVD = PATTERN_INDEX["LEAD_REVERSE_TO_PAPER_DOWN"]
    P_CHOP = PATTERN_INDEX["SIDE_FLIP_CHOP_BURST"]
    P_LDTU = PATTERN_INDEX["LEAD_DAT_TO_PAPER_UP"]
    P_LDTD = PATTERN_INDEX["LEAD_DAT_TO_PAPER_DOWN"]
    P_SPW_PH = PATTERN_INDEX["SPREAD_PH_PN_TOM_WIDEN"]
    P_SPC_PH = PATTERN_INDEX["SPREAD_PH_PN_TOM_COMPRESS"]
    P_SPW_SW = PATTERN_INDEX["SPREAD_SWIM_PN_WIDEN"]
    P_SPC_SW = PATTERN_INDEX["SPREAD_SWIM_PN_COMPRESS"]
    P_SPW_RV = PATTERN_INDEX["SPREAD_REV_PN_WIDEN"]
    P_SPC_RV = PATTERN_INDEX["SPREAD_REV_PN_COMPRESS"]
    P_INV_PH = PATTERN_INDEX["INVERSION_PH_TOM_GE_PN_TOM"]
    P_INV_DAT = PATTERN_INDEX["INVERSION_PH_DAT_LT_PH_TOM"]

    j_thr = float(jump_threshold_bps) / 10_000.0
    sp_thr_bps = float(spread_trigger_bps)
    emit_ep = ev_epochs.append
    emit_pid = ev_pids.append

    for idx in range(n):
        ep = int(epochs[idx])
        sub = int(subs[idx])
        side = int(sides[idx])
        px = float(prices[idx])
        if sub < 0 or sub >= SUBMARKET_COUNT or not math.isfinite(px) or px <= 0.0:
            continue

        # Fast-path O(1) causal Abshodeh typo scrubber (only sorts median on >20% jump!)
        if last_ab_clean_ep >= 0 and (ep - last_ab_clean_ep) > 6 * 3_600 and recent_ab:
            if len(recent_ab) >= 5:
                s_ab = sorted(recent_ab)
                last_ab_med = float(s_ab[len(s_ab) // 2])
            recent_ab.clear()
        if last_ab_rej_ep >= 0 and (ep - last_ab_rej_ep) > 6 * 3_600:
            consec_ab_rej.clear()
        if last_ab_med > 0.0 and (px < last_ab_med * 0.75 or px > last_ab_med * 1.30):
            if len(recent_ab) >= 5:
                s_ab = sorted(recent_ab)
                last_ab_med = float(s_ab[len(s_ab) // 2])
            if px < last_ab_med * 0.75 or px > last_ab_med * 1.30:
                consec_ab_rej.append(px)
                last_ab_rej_ep = ep
                if len(consec_ab_rej) >= 5:
                    rm = sorted(consec_ab_rej)[len(consec_ab_rej) // 2]
                    if rm > 0.0 and all(0.85 * rm <= pr_i <= 1.15 * rm for pr_i in consec_ab_rej):
                        recent_ab.clear()
                        recent_ab.extend(consec_ab_rej[:-1])
                        last_ab_med = float(rm)
                        consec_ab_rej.clear()
                        last_ab_rej_ep = -1
                    else:
                        consec_ab_rej = consec_ab_rej[-4:]
                        continue
                else:
                    continue
        if consec_ab_rej:
            consec_ab_rej.clear()
            last_ab_rej_ep = -1
        recent_ab.append(px)
        last_ab_clean_ep = ep
        if last_ab_med <= 0.0 and len(recent_ab) >= 5:
            s_ab = sorted(recent_ab)
            last_ab_med = float(s_ab[len(s_ab) // 2])
        elif last_ab_med > 0.0 and (idx & 63) == 0 and len(recent_ab) >= 5:
            s_ab = sorted(recent_ab)
            last_ab_med = float(s_ab[len(s_ab) // 2])

        suppressed, reopen_until = _is_burst_suppressed_tehran(ep, prev_global_ep, reopen_until)
        prev_global_ep = ep

        if suppressed:
            # Suppress ONLY burst/chop emission; keep quote references fresh across reopen!
            win15.clear()
            win60_side.clear()
            for bq in same_px_bufs:
                bq.clear()
            if side == SIDE_BUY:
                last_buy[sub] = px
                last_buy_ep[sub] = ep
            elif side == SIDE_SELL:
                last_sell[sub] = px
                last_sell_ep[sub] = ep
            if side != SIDE_UNKNOWN:
                prev_sub_side[sub] = side
                prev_sub_px[sub] = px
                prev_sub_ep[sub] = ep
            continue

        tight_tol = px * 0.0002  # 2.0 bps (scale-invariant across 85M..120M+ Toman)

        # 1. MICRO: strictly per-submarket crossing, advancing & consecutive same-side moves
        prev_same_side_px = -1.0
        prev_same_side_ep = -1
        if side == SIDE_BUY:
            prev_same_side_px = last_buy[sub]
            prev_same_side_ep = last_buy_ep[sub]
            sell_fresh = last_sell[sub] > 0.0 and (ep - last_sell_ep[sub]) <= 120
            if sell_fresh:
                if px > last_sell[sub]:
                    emit_ep(ep); emit_pid(P_BAS)
                elif px >= last_sell[sub] - tight_tol:
                    emit_ep(ep); emit_pid(P_CTB)
            if last_buy[sub] > 0.0 and (ep - last_buy_ep[sub]) <= 120 and px > last_buy[sub]:
                if sell_fresh and px < last_sell[sub]:
                    emit_ep(ep); emit_pid(P_BADV)
            if prev_sub_side[sub] == SIDE_BUY and prev_sub_px[sub] > 0.0 and (ep - prev_sub_ep[sub]) <= 120 and px > prev_sub_px[sub]:
                emit_ep(ep); emit_pid(P_UNBU)
            last_buy[sub] = px
            last_buy_ep[sub] = ep
        elif side == SIDE_SELL:
            prev_same_side_px = last_sell[sub]
            prev_same_side_ep = last_sell_ep[sub]
            buy_fresh = last_buy[sub] > 0.0 and (ep - last_buy_ep[sub]) <= 120
            if buy_fresh:
                if px < last_buy[sub]:
                    emit_ep(ep); emit_pid(P_SBB)
                elif px <= last_buy[sub] + tight_tol:
                    emit_ep(ep); emit_pid(P_CTS)
            if last_sell[sub] > 0.0 and (ep - last_sell_ep[sub]) <= 120 and px < last_sell[sub]:
                if buy_fresh and px > last_buy[sub]:
                    emit_ep(ep); emit_pid(P_SADV)
            if prev_sub_side[sub] == SIDE_SELL and prev_sub_px[sub] > 0.0 and (ep - prev_sub_ep[sub]) <= 120 and px < prev_sub_px[sub]:
                emit_ep(ep); emit_pid(P_UNSD)
            last_sell[sub] = px
            last_sell_ep[sub] = ep

        if side != SIDE_UNKNOWN:
            prev_sub_side[sub] = side
            prev_sub_px[sub] = px
            prev_sub_ep[sub] = ep

        # 2. Bursts (window cleared on suppression; bps tolerance)
        win15.append((ep, side))
        cutoff15 = ep - 15
        while win15 and win15[0][0] < cutoff15:
            win15.popleft()
        if len(win15) >= 5:
            nb = sum(1 for _t, s_i in win15 if s_i == SIDE_BUY)
            ns = sum(1 for _t, s_i in win15 if s_i == SIDE_SELL)
            tot = nb + ns
            if tot >= 5:
                if nb / tot >= 0.75:
                    emit_ep(ep); emit_pid(P_OBB)
                elif ns / tot >= 0.75:
                    emit_ep(ep); emit_pid(P_OBS)
                elif tot >= 8 and nb / tot >= 0.30 and ns / tot >= 0.30:
                    emit_ep(ep); emit_pid(P_OB2)

        if side != SIDE_UNKNOWN:
            spb = same_px_bufs[sub]
            spb.append((ep, side, px))
            cutoff60 = ep - 60
            while spb and spb[0][0] < cutoff60:
                spb.popleft()
            if len(spb) >= 4:
                cnt_sp = sum(1 for _t, s_i, p_i in spb if s_i == side and abs(p_i - px) < tight_tol)
                if cnt_sp >= 4:
                    emit_ep(ep); emit_pid(P_SPB if side == SIDE_BUY else P_SPS)

            # 3. Streaks strictly per-submarket with 120s gap guard
            if (
                side == streak_side[sub]
                and (ep - streak_last_ep[sub]) <= 120
                and ((side == SIDE_BUY and px >= streak_last_px[sub]) or (side == SIDE_SELL and px <= streak_last_px[sub]))
            ):
                streak_len[sub] += 1
            else:
                streak_side[sub] = side
                streak_len[sub] = 1
            streak_last_px[sub] = px
            streak_last_ep[sub] = ep
            if streak_len[sub] == 3:
                emit_ep(ep); emit_pid(P_BSTK if side == SIDE_BUY else P_SSTK)

            if side == dom_side and (ep - dom_last_ep) <= 60:
                dom_len += 1
            else:
                dom_side = side
                dom_len = 1
            dom_last_ep = ep
            if dom_len == 5:
                emit_ep(ep); emit_pid(P_BDOM if side == SIDE_BUY else P_SDOM)

            win60_side.append((ep, side))
            while win60_side and win60_side[0][0] < cutoff60:
                win60_side.popleft()
            if len(win60_side) >= 7:
                flips = 0
                last_s = 0
                for _t, s_i in win60_side:
                    if last_s != 0 and s_i != last_s:
                        flips += 1
                    last_s = s_i
                if flips >= 6:
                    emit_ep(ep); emit_pid(P_CHOP)

        # 4. Track same-side jumps with 120s gap guard; confirm PN_TOM moves in same direction!
        if prev_same_side_px > 0.0 and (ep - prev_same_side_ep) <= 120:
            rel = (px - prev_same_side_px) / prev_same_side_px
            if sub != PN_TOM:
                if rel >= j_thr:
                    jump_ep[sub] = (ep, 1)
                elif rel <= -j_thr:
                    jump_ep[sub] = (ep, -1)
            else:
                if rel > 0.0:
                    last_pn_dir = (1, ep)
                elif rel < 0.0:
                    last_pn_dir = (-1, ep)
        if sub == PN_TOM:
            pn_dir, pn_dep = last_pn_dir
            for src_sub, pid_up, pid_dn in (
                (SWIM, P_LSWU, P_LSWD),
                (PH_TOM, P_LPHU, P_LPHD),
                (PH_TOD, P_LPHU, P_LPHD),
                (PN_TOD, P_LTDU, P_LTDD),
                (REV, P_LRVU, P_LRVD),
                (PH_DAT, P_LDTU, P_LDTD),
            ):
                jep, jdir = jump_ep[src_sub]
                if jep > 0 and 0 <= (ep - jep) <= 60 and pn_dep >= jep and pn_dir == jdir:
                    emit_ep(ep); emit_pid(pid_up if jdir > 0 else pid_dn)
                    jump_ep[src_sub] = (-1, 0)

        # 5. Pairwise spreads: per-(sub, side) EMA of |spread_bps| eliminates discount-inversion & bid-ask bounce
        pn_ref = last_buy[PN_TOM] if (side == SIDE_BUY and (ep - last_buy_ep[PN_TOM]) <= 300) else (
            last_sell[PN_TOM] if (side == SIDE_SELL and (ep - last_sell_ep[PN_TOM]) <= 300) else -1.0
        )
        if pn_ref > 0.0:
            if sub in (PH_TOM, SWIM, REV) and side in (SIDE_BUY, SIDE_SELL):
                sp_abs_bps = abs((px / pn_ref - 1.0) * 10_000.0)
                ekey = (sub, side)
                if ekey not in sp_ema:
                    sp_ema[ekey] = sp_abs_bps
                else:
                    diff_bps = sp_abs_bps - sp_ema[ekey]
                    sp_ema[ekey] = spread_ema_alpha * sp_abs_bps + (1.0 - spread_ema_alpha) * sp_ema[ekey]
                    if diff_bps > sp_thr_bps:
                        emit_ep(ep)
                        emit_pid(P_SPW_PH if sub == PH_TOM else P_SPW_SW if sub == SWIM else P_SPW_RV)
                    elif diff_bps < -sp_thr_bps:
                        emit_ep(ep)
                        emit_pid(P_SPC_PH if sub == PH_TOM else P_SPC_SW if sub == SWIM else P_SPC_RV)
            if sub == PH_TOM and px >= pn_ref:
                emit_ep(ep); emit_pid(P_INV_PH)

        if sub == PH_DAT and side in (SIDE_BUY, SIDE_SELL):
            if side == SIDE_BUY:
                ph_ref = last_buy[PH_TOM] if (ep - last_buy_ep[PH_TOM]) <= 600 else -1.0
            else:
                if (ep - last_sell_ep[PH_TOM]) <= 600:
                    ph_ref = last_sell[PH_TOM]
                elif (ep - last_buy_ep[PH_TOM]) <= 600:
                    # ask_DAT < bid_TOM is a valid cross-side arbitrage inversion
                    ph_ref = last_buy[PH_TOM]
                else:
                    ph_ref = -1.0
            if ph_ref > 0.0 and px < ph_ref:
                emit_ep(ep); emit_pid(P_INV_DAT)

    return np.asarray(ev_epochs, dtype=np.int64), np.asarray(ev_pids, dtype=np.int8)


def aggregate_events_to_grid(
    event_epochs: np.ndarray,
    event_pids: np.ndarray,
    grid_epochs: np.ndarray,
    *,
    window_sec: int = 900,
    n_patterns: int = PATTERN_COUNT,
) -> np.ndarray:
    """Strictly causal aggregation of sparse events into ``(len(grid_epochs), n_patterns)`` counts.

    Includes events satisfying ``grid_ep - window_sec < ev_ep <= grid_ep``.
    """
    m = len(grid_epochs)
    mat = np.zeros((m, n_patterns), dtype=np.float32)
    if m == 0 or len(event_epochs) == 0:
        return mat
    hi = np.searchsorted(event_epochs, grid_epochs, side="right")
    lo = np.searchsorted(event_epochs, grid_epochs - int(window_sec), side="right")
    for i in range(m):
        a = int(lo[i])
        b = int(hi[i])
        if b > a:
            mat[i] = np.bincount(event_pids[a:b], minlength=n_patterns)[:n_patterns]
    return mat


# ---------------------------------------------------------------------------
# 6-Dimensional Dynamic Pattern Scoring Engine (Empirical-Bayes shrunk)
# ---------------------------------------------------------------------------


def build_6d_context_keys(
    grid_epochs: np.ndarray,
    *,
    ret_60m_bps: np.ndarray,
    ret_240m_bps: np.ndarray,
    ret_3d_bps: np.ndarray,
    vol_60m_bps: np.ndarray,
) -> dict[str, np.ndarray]:
    """Compute the 6 causal context dimension labels at every grid timestamp."""
    n = len(grid_epochs)
    regime = np.empty(n, dtype=object)
    long_ctx = np.empty(n, dtype=object)
    med_ctx = np.empty(n, dtype=object)
    short_ctx = np.empty(n, dtype=object)
    weekday = np.empty(n, dtype=np.int8)
    session = np.empty(n, dtype=object)

    # Strictly CAUSAL rolling/expanding median volatility (ZERO future lookahead!)
    vol_arr = np.asarray(vol_60m_bps, dtype=np.float64)
    past_med = np.full(n, 15.0, dtype=np.float64)
    win_buf: list[float] = []
    for i in range(n):
        vi = float(vol_arr[i])
        if math.isfinite(vi) and vi > 0.0:
            win_buf.append(vi)
            if len(win_buf) > 288:
                win_buf.pop(0)
        if len(win_buf) >= 10:
            past_med[i] = float(np.median(win_buf))

    for i in range(n):
        clk = tehran_clock_fields(int(grid_epochs[i]))
        h = int(clk["tehran_hour"])
        wd = int(clk["jalali_weekday"])
        weekday[i] = wd
        if wd == 6 and h < 13:
            session[i] = "S0_FRI_AM"
        elif h < 13:
            session[i] = "S1_MORNING"
        elif h < 16:
            session[i] = "S2_MIDDAY"
        else:
            session[i] = "S3_EVENING"

        r60 = float(ret_60m_bps[i]) if np.isfinite(ret_60m_bps[i]) else 0.0
        r240 = float(ret_240m_bps[i]) if np.isfinite(ret_240m_bps[i]) else 0.0
        r3d = float(ret_3d_bps[i]) if np.isfinite(ret_3d_bps[i]) else 0.0
        vol_med_i = float(past_med[i])
        vv = float(vol_arr[i]) if np.isfinite(vol_arr[i]) else vol_med_i

        if vv < vol_med_i * 0.75:
            regime[i] = "COMPRESSION"
        elif r240 > 18.0:
            regime[i] = "TREND_UP"
        elif r240 < -18.0:
            regime[i] = "TREND_DOWN"
        else:
            regime[i] = "EXPANSION"

        long_ctx[i] = "L_UP" if r3d > 50.0 else ("L_DN" if r3d < -50.0 else "L_FLAT")
        med_ctx[i] = "M_UP" if r240 > 15.0 else ("M_DN" if r240 < -15.0 else "M_FLAT")
        short_ctx[i] = "S_UP" if r60 > 8.0 else ("S_DN" if r60 < -8.0 else "S_FLAT")

    return {
        "regime": regime,
        "long_ctx": long_ctx,
        "med_ctx": med_ctx,
        "short_ctx": short_ctx,
        "jalali_weekday": weekday,
        "tehran_session": session,
    }


class DynamicPatternScorer6D:
    """Empirical-Bayes shrunk conditional pattern scorer across 6 context dimensions.

    Always fitted STRICTLY on the training fold — never sees future target values.
    """

    def __init__(
        self,
        *,
        prior_k: float = 40.0,
        top_pairs: int = 12,
        min_pair_support: int = 25,
    ) -> None:
        self.prior_k = max(5.0, float(prior_k))
        self.top_pairs = max(0, int(top_pairs))
        self.min_pair_support = max(5, int(min_pair_support))

        self.global_mean: float = 0.0
        self.pattern_lift: np.ndarray = np.zeros(PATTERN_COUNT, dtype=np.float64)
        self.pattern_thresholds: np.ndarray | None = None
        self.dim_lifts: dict[str, dict[tuple[int, Any], float]] = {}
        self.selected_pairs: list[tuple[int, int, float]] = []

    def fit(
        self,
        X_counts: np.ndarray,
        y_bps: np.ndarray,
        ctx: Mapping[str, np.ndarray],
    ) -> "DynamicPatternScorer6D":
        xc = np.asarray(X_counts, dtype=np.float64)
        xc = np.where(np.isfinite(xc), np.maximum(0.0, xc), 0.0)
        yv = np.asarray(y_bps, dtype=np.float64)
        ok = np.isfinite(yv)
        xc = xc[ok]
        yv = yv[ok]
        n_pat = xc.shape[1]
        if len(yv) == 0:
            self.global_mean = 0.0
            self.pattern_lift = np.zeros(n_pat, dtype=np.float64)
            self.pattern_thresholds = np.zeros(n_pat, dtype=np.float64)
            self.dim_lifts = {}
            self.selected_pairs = []
            return self

        # Winsorize target extremes before cell averaging so rare spikes never blow up lifts
        lo_w, hi_w = np.percentile(yv, [1.0, 99.0]) if len(yv) >= 20 else (float(np.min(yv)), float(np.max(yv)))
        yv = np.clip(yv, lo_w, hi_w)
        self.global_mean = float(np.mean(yv))

        # Adaptive per-pattern activation thresholds (avoids annihilating bounded patterns where p75 == max!)
        thresh = np.zeros(n_pat, dtype=np.float64)
        for p in range(n_pat):
            col_p = xc[:, p]
            if float(np.mean(col_p > 0.0)) > 0.50:
                p75 = float(np.percentile(col_p, 75.0))
                if p75 >= float(np.max(col_p)):
                    pos_vals = col_p[col_p > 0.0]
                    p50 = float(np.percentile(pos_vals, 50.0)) if len(pos_vals) else 0.0
                    thresh[p] = p50 if p50 < float(np.max(col_p)) else 0.0
                else:
                    thresh[p] = p75
        self.pattern_thresholds = thresh
        active = xc > thresh[None, :]

        self.pattern_lift = np.zeros(n_pat, dtype=np.float64)
        for p in range(n_pat):
            m = active[:, p]
            cnt = int(np.sum(m))
            if cnt > 0:
                raw_diff = float(np.mean(yv[m])) - self.global_mean
                self.pattern_lift[p] = raw_diff * (cnt / (cnt + self.prior_k))

        # 6D conditional lifts relative to each context bin's OWN mean (eliminates context-drift leakage!)
        self.dim_lifts = {}
        for dim_name in ("regime", "long_ctx", "med_ctx", "short_ctx", "jalali_weekday", "tehran_session"):
            if dim_name not in ctx:
                continue
            vals = np.asarray(ctx[dim_name])[ok]
            table: dict[tuple[int, Any], float] = {}
            uniq = list(dict.fromkeys(vals.tolist()))
            ctx_means: dict[Any, float] = {}
            for u in uniq:
                um = (vals == u)
                if int(np.sum(um)) >= 5:
                    ctx_means[u] = float(np.mean(yv[um]))
            for p in range(n_pat):
                ap = active[:, p]
                prior = float(self.pattern_lift[p])
                for u in uniq:
                    mu = ap & (vals == u)
                    cnt = int(np.sum(mu))
                    if cnt >= 5:
                        base_m = ctx_means.get(u, self.global_mean)
                        raw_diff = float(np.mean(yv[mu])) - base_m
                        shrunk = (cnt * raw_diff + self.prior_k * prior) / (cnt + self.prior_k)
                        table[(p, u)] = float(shrunk)
            self.dim_lifts[dim_name] = table

        # Top pairwise pattern interactions ranked by support-weighted lift (NEVER top-16 raw frequency!)
        self.selected_pairs = []
        if self.top_pairs > 0 and n_pat >= 2:
            freqs = np.sum(active, axis=0)
            max_freq = 0.85 * float(len(yv))
            eligible_p = [
                int(p) for p in range(n_pat)
                if self.min_pair_support <= int(freqs[p]) <= max_freq
            ]
            eligible_p.sort(key=lambda p: -(abs(float(self.pattern_lift[p])) * math.sqrt(float(freqs[p]))))
            cand_pats = eligible_p[:16]
            pair_scores: list[tuple[float, int, int, float]] = []
            for a_i in range(len(cand_pats)):
                pa = cand_pats[a_i]
                for b_i in range(a_i + 1, len(cand_pats)):
                    pb = cand_pats[b_i]
                    both = active[:, pa] & active[:, pb]
                    cnt = int(np.sum(both))
                    if cnt < self.min_pair_support:
                        continue
                    pair_mean = float(np.mean(yv[both])) - self.global_mean
                    add_expect = self.pattern_lift[pa] + self.pattern_lift[pb]
                    interaction = (pair_mean - add_expect) * (cnt / (cnt + self.prior_k))
                    pair_scores.append((abs(interaction), pa, pb, float(interaction)))
            pair_scores.sort(key=lambda x: -x[0])
            self.selected_pairs = [(pa, pb, val) for _abs, pa, pb, val in pair_scores[: self.top_pairs]]
        return self

    def transform_scores(
        self,
        X_counts: np.ndarray,
        ctx: Mapping[str, np.ndarray],
    ) -> np.ndarray:
        """Return compact 8-feature dynamic score matrix per grid row:
        ``[global_net_score, regime_score, long_score, med_score, short_score, wd_score, sess_score, pair_score]``
        """
        xc = np.asarray(X_counts, dtype=np.float64)
        xc = np.where(np.isfinite(xc), np.maximum(0.0, xc), 0.0)
        n, n_pat = xc.shape
        out = np.zeros((n, 8), dtype=np.float64)
        dims = ("regime", "long_ctx", "med_ctx", "short_ctx", "jalali_weekday", "tehran_session")

        thresh = (
            self.pattern_thresholds[:n_pat]
            if (self.pattern_thresholds is not None and len(self.pattern_thresholds) >= n_pat)
            else np.zeros(n_pat, dtype=np.float64)
        )
        active_m = xc > thresh[None, :]
        # Active-only excess-count weights prevent always-on dense patterns diluting selective lifts!
        w = np.where(active_m, np.log1p(np.maximum(0.0, xc - thresh[None, :])), 0.0)
        w_denom = np.maximum(1.0, np.sum(w, axis=1))
        out[:, 0] = (w @ self.pattern_lift[:n_pat]) / w_denom

        for d_idx, dim_name in enumerate(dims, start=1):
            table = self.dim_lifts.get(dim_name)
            vals = ctx.get(dim_name)
            if vals is None:
                continue
            for i in range(n):
                u = vals[i]
                nz = np.flatnonzero(active_m[i])
                if len(nz) == 0:
                    continue
                acc = 0.0
                w_sum = 0.0
                for p in nz:
                    pi = int(p)
                    wp = float(w[i, pi])
                    lift = table.get((pi, u), float(self.pattern_lift[pi])) if table else float(self.pattern_lift[pi])
                    acc += wp * lift
                    w_sum += wp
                out[i, d_idx] = acc / max(1.0, w_sum)

        for pa, pb, inter in self.selected_pairs:
            if pa < n_pat and pb < n_pat:
                both = active_m[:, pa] & active_m[:, pb]
                out[both, 7] += inter
        out[:, 7] = np.clip(out[:, 7], -15.0, 15.0)

        return np.where(np.isfinite(out), out, 0.0)

    def fit_transform_oof(
        self,
        X_counts: np.ndarray,
        y_bps: np.ndarray,
        ctx: Mapping[str, np.ndarray],
        epochs: np.ndarray,
        *,
        n_inner_folds: int = 4,
        embargo_sec: int = 14_400,
        return_mask: bool = False,
    ) -> np.ndarray | tuple[np.ndarray, np.ndarray]:
        """Strictly leak-free nested purged-causal target encoding for training rows.

        Returns ``oof_scores`` (or ``(oof_scores, valid_oof_mask)`` when ``return_mask=True``)
        so downstream models never train on fake-zero warm-start rows.
        """
        xc = np.asarray(X_counts, dtype=np.float64)
        xc = np.where(np.isfinite(xc), np.maximum(0.0, xc), 0.0)
        yv = np.asarray(y_bps, dtype=np.float64)
        ep = np.asarray(epochs, dtype=np.int64)
        n = len(yv)
        oof_scores = np.zeros((n, 8), dtype=np.float64)
        valid_mask = np.zeros(n, dtype=bool)
        if n >= 60:
            order = np.argsort(ep, kind="mergesort")
            ep_s = ep[order]
            edges = np.linspace(max(25, int(n * 0.25)), n, max(2, int(n_inner_folds)) + 1, dtype=int)
            for k in range(len(edges) - 1):
                i0, i1 = int(edges[k]), int(edges[k + 1])
                if i1 <= i0:
                    continue
                t_start = int(ep_s[i0])
                tr_m = ep_s <= (t_start - int(embargo_sec) - 600)
                tr_idx = order[tr_m]
                te_idx = order[i0:i1]
                if int(np.sum(np.isfinite(yv[tr_idx]))) < 25:
                    continue
                inner_sc = DynamicPatternScorer6D(
                    prior_k=self.prior_k,
                    top_pairs=self.top_pairs,
                    min_pair_support=self.min_pair_support,
                )
                tr_ctx = {dk: np.asarray(dv)[tr_idx] for dk, dv in ctx.items()}
                te_ctx = {dk: np.asarray(dv)[te_idx] for dk, dv in ctx.items()}
                inner_sc.fit(xc[tr_idx], yv[tr_idx], tr_ctx)
                oof_scores[te_idx] = inner_sc.transform_scores(xc[te_idx], te_ctx)
                valid_mask[te_idx] = True
        self.fit(xc, yv, ctx)
        if return_mask:
            return oof_scores, valid_mask
        return oof_scores


# ---------------------------------------------------------------------------
# Herat Offer & Executed Trade Stream Scanner (uniform vs qty-weighted toggle)
# ---------------------------------------------------------------------------


def scan_herat_stream_to_grid(
    grid_epochs: np.ndarray,
    *,
    herat_cache_db: Path | str | None = None,
    window_sec: int = 900,
    use_trade_quantity_weights: bool = False,
    quote_fresh_sec: int = 180,
) -> tuple[np.ndarray, list[str]]:
    """Aggregate Herat quote ``OFFER`` flow + executed ``TRADE`` flow causally to grid.

    Uses causal **Lee-Ready Quote-Rule + Tick-Rule fallback** to infer executed trade
    aggressor direction when ``side == 'UNKNOWN'`` (100% of raw Herat trades lack side!).
    Supports ``use_trade_quantity_weights`` A/B toggle cleanly.
    """
    path = Path(herat_cache_db) if herat_cache_db is not None else (V4_ARCHIVE_CACHE_DIR / "herat_offers_4m.sqlite3")
    feature_names = [
        "hr_offer_count_15m",
        "hr_offer_imbalance_15m",
        "hr_offer_tom_count_15m",
        "hr_offer_tod_count_15m",
        "hr_offer_cash_count_15m",
        "hr_spread_tom_tod_bps",
        "hr_spread_tom_cash_bps",
        "hr_trade_count_15m",
        "hr_tom_bid_ask_bps",
        "hr_trade_qty_sum_15m",
        "hr_offer_pressure_chg_bps",
        "hr_trade_inferred_imbalance_15m",
        "hr_trade_signed_qty_15m",
    ]
    m = len(grid_epochs)
    out = np.zeros((m, len(feature_names)), dtype=np.float64)
    if m == 0 or not path.exists():
        return out, feature_names

    # Sort unsorted grid_epochs internally and restore original order before return
    raw_grid = np.asarray(grid_epochs, dtype=np.int64)
    is_sorted = bool(m <= 1 or np.all(raw_grid[:-1] <= raw_grid[1:]))
    if is_sorted:
        g_order = None
        g_sorted = raw_grid
    else:
        g_order = np.argsort(raw_grid, kind="mergesort")
        g_sorted = raw_grid[g_order]

    q_path = urllib.parse.quote(str(path.resolve()), safe="/:")
    con = sqlite3.connect(f"file:{q_path}?mode=ro", uri=True, timeout=30.0)
    try:
        clauses = ["price_toman > 0"]
        params: list[Any] = []
        min_ep = int(g_sorted[0]) - max(int(window_sec) * 2, 3_600)
        max_ep = int(g_sorted[-1])
        clauses.append("occurred_epoch >= ?")
        clauses.append("occurred_epoch <= ?")
        params.extend([min_ep, max_ep])
        seed_rows = con.execute(
            """
            SELECT occurred_epoch, price_toman
            FROM herat_offers
            WHERE price_toman > 0 AND occurred_epoch < ?
            ORDER BY occurred_epoch DESC, rowid DESC
            LIMIT 50
            """,
            (min_ep,),
        ).fetchall()
        rows = con.execute(
            f"""
            SELECT occurred_epoch, event_type, settlement, trade_form, side, price_toman, quantity
            FROM herat_offers
            WHERE {" AND ".join(clauses)}
            ORDER BY occurred_epoch ASC, rowid ASC
            """,
            params,
        ).fetchall()
    finally:
        con.close()

    if not rows:
        return out, feature_names

    # Scrub typo prints causally via shared HeratTypoScrubber (SSOT)
    scrubber = HeratTypoScrubber(lo=HERAT_TYPO_LO, hi=HERAT_TYPO_HI)
    scrubber.seed_from_session(seed_rows)
    clean_rows: list[tuple[Any, ...]] = []
    for r in rows:
        ep_r = int(r[0])
        try:
            px_f = float(r[5])
        except (TypeError, ValueError):
            continue
        if not scrubber.accept(ep_r, px_f):
            continue
        clean_rows.append((
            ep_r,
            str(r[1] or "").strip().upper(),
            str(r[2] or "").strip().upper(),
            str(r[3] or "").strip().upper(),
            str(r[4] or "").strip().upper(),
            px_f,
            r[6],
        ))
    rows = clean_rows
    if not rows:
        return out, feature_names

    # Strict causal Lee-Ready Quote-Rule + zero-tick carry-forward + same-second trade buffering
    q_fresh = max(1, int(quote_fresh_sec))
    inferred_sides = np.zeros(len(rows), dtype=np.int8)
    last_bid: dict[str, tuple[int, float]] = {}
    last_ask: dict[str, tuple[int, float]] = {}
    last_trade_px: dict[str, tuple[int, float]] = {}
    last_tick_dir: dict[str, tuple[int, int]] = {}
    pending_quotes: list[tuple[str, str, int, float]] = []
    pending_trades: list[tuple[int, str, int, str, float]] = []
    cur_sec = -1

    def _flush_sec() -> None:
        for idx_t, bkey, ep_t, sd, px_f in pending_trades:
            if sd == "BUY":
                inferred_sides[idx_t] = 1
                last_tick_dir[bkey] = (ep_t, 1)
            elif sd == "SELL":
                inferred_sides[idx_t] = -1
                last_tick_dir[bkey] = (ep_t, -1)
            else:
                b = last_bid.get(bkey)
                a = last_ask.get(bkey)
                b_ok = b is not None and (ep_t - b[0]) <= q_fresh
                a_ok = a is not None and (ep_t - a[0]) <= q_fresh
                side_inf = 0
                if b_ok and a_ok:
                    if a[1] >= b[1]:  # type: ignore[index]
                        mid = 0.5 * (b[1] + a[1])  # type: ignore[index]
                        if px_f > mid:
                            side_inf = 1
                        elif px_f < mid:
                            side_inf = -1
                    else:
                        # Crossed quote (ask < bid): strictly outside [ask, bid] or neutral -> Tick-Rule
                        if px_f > b[1]:  # type: ignore[index]
                            side_inf = 1
                        elif px_f < a[1]:  # type: ignore[index]
                            side_inf = -1
                        else:
                            side_inf = 0
                elif a_ok and px_f >= a[1]:  # type: ignore[index]
                    side_inf = 1
                elif b_ok and px_f <= b[1]:  # type: ignore[index]
                    side_inf = -1
                if side_inf == 0 and bkey in last_trade_px:
                    prev_tep, prev_tp = last_trade_px[bkey]
                    if (ep_t - prev_tep) <= 1_800:
                        if px_f > prev_tp:
                            side_inf = 1
                        elif px_f < prev_tp:
                            side_inf = -1
                        elif bkey in last_tick_dir and (ep_t - last_tick_dir[bkey][0]) <= 1_800:
                            side_inf = last_tick_dir[bkey][1]  # zero-tick carry-forward
                inferred_sides[idx_t] = side_inf
                if side_inf != 0:
                    last_tick_dir[bkey] = (ep_t, side_inf)
        for _idx_t, bkey, ep_t, _sd, px_f in pending_trades:
            last_trade_px[bkey] = (ep_t, px_f)
        pending_trades.clear()
        for pbk, psd, pep, ppx in pending_quotes:
            if psd == "BUY":
                last_bid[pbk] = (pep, ppx)
            elif psd == "SELL":
                last_ask[pbk] = (pep, ppx)
        pending_quotes.clear()

    for idx_r, (ep, et, st, tf, sd, px, _qty) in enumerate(rows):
        ep_i = int(ep)
        if ep_i != cur_sec:
            _flush_sec()
            cur_sec = ep_i
        bkey = (
            "CASH"
            if (tf == "PHYSICAL" or st == "CASH")
            else ("TODAY" if st == "TODAY" else ("TOMORROW" if st == "TOMORROW" else "UNKNOWN"))
        )
        if bkey == "UNKNOWN":
            continue
        if et == "OFFER" and sd in ("BUY", "SELL"):
            pending_quotes.append((bkey, str(sd), ep_i, float(px)))
        elif et == "TRADE":
            pending_trades.append((idx_r, bkey, ep_i, str(sd), float(px)))
    _flush_sec()

    ep_arr = np.fromiter((int(r[0]) for r in rows), dtype=np.int64, count=len(rows))
    hi = np.searchsorted(ep_arr, g_sorted, side="right")
    lo = np.searchsorted(ep_arr, g_sorted - int(window_sec), side="right")
    lo_prev = np.searchsorted(ep_arr, g_sorted - int(window_sec) * 2, side="right")

    last_tom = (0, 0.0)
    last_tod = (0, 0.0)
    last_cash = (0, 0.0)
    ptr = 0
    for i in range(m):
        g_ep = int(g_sorted[i])
        a = int(lo[i])
        b = int(hi[i])
        a_prev = int(lo_prev[i])
        while ptr < b:
            pep, et, st, tf, _sd, px, _qty = rows[ptr]
            if et == "OFFER" and px > 0:
                if tf == "PHYSICAL" or st == "CASH":
                    last_cash = (int(pep), float(px))
                elif st == "TODAY":
                    last_tod = (int(pep), float(px))
                elif st == "TOMORROW":
                    last_tom = (int(pep), float(px))
            ptr += 1

        # Always evaluate fresh cross-tab spreads (1800s) even when current window has no events
        if last_tom[1] > 0 and last_tod[1] > 0 and (g_ep - last_tom[0]) <= 1_800 and (g_ep - last_tod[0]) <= 1_800:
            out[i, 5] = max(-300.0, min(300.0, (last_tom[1] / last_tod[1] - 1.0) * 10_000.0))
        if last_tom[1] > 0 and last_cash[1] > 0 and (g_ep - last_tom[0]) <= 1_800 and (g_ep - last_cash[0]) <= 1_800:
            out[i, 6] = max(-300.0, min(300.0, (last_tom[1] / last_cash[1] - 1.0) * 10_000.0))

        # Compute previous-window offer imbalance directly from [g_ep - 2*window_sec, g_ep - window_sec]
        prev_o_buy = prev_o_sell = 0.0
        for j_prev in range(a_prev, a):
            _ep_p, et_p, _st_p, _tf_p, sd_p, _px_p, _qty_p = rows[j_prev]
            if et_p == "OFFER":
                if sd_p == "BUY":
                    prev_o_buy += 1.0
                elif sd_p == "SELL":
                    prev_o_sell += 1.0
        prev_o_tot = prev_o_buy + prev_o_sell
        prev_imb = (prev_o_buy - prev_o_sell) / prev_o_tot if prev_o_tot > 0 else 0.0

        o_buy = o_sell = o_tom = o_tod = o_cash = 0.0
        t_cnt = t_qty_true = 0.0
        t_inf_buy = t_inf_sell = t_signed_qty = 0.0
        tom_buy_prices: list[float] = []
        tom_sell_prices: list[float] = []

        for j in range(a, b):
            _ep, et, st, tf, sd, px, qty = rows[j]
            is_tom = (st == "TOMORROW" and tf != "PHYSICAL")
            if et == "OFFER":
                if sd == "BUY":
                    o_buy += 1.0
                    if is_tom:
                        tom_buy_prices.append(float(px))
                elif sd == "SELL":
                    o_sell += 1.0
                    if is_tom:
                        tom_sell_prices.append(float(px))
                if tf == "PHYSICAL" or st == "CASH":
                    o_cash += 1.0
                elif st == "TODAY":
                    o_tod += 1.0
                elif st == "TOMORROW":
                    o_tom += 1.0
            elif et == "TRADE":
                try:
                    _qf = float(qty) if qty is not None else float("nan")
                except (TypeError, ValueError):
                    _qf = float("nan")
                raw_q = _qf if (math.isfinite(_qf) and _qf > 0.0) else 1.0
                q_w = raw_q if use_trade_quantity_weights else 1.0
                w = math.log1p(q_w) if use_trade_quantity_weights else 1.0
                t_cnt += 1.0
                t_qty_true += raw_q
                inf_s = int(inferred_sides[j])
                if inf_s > 0:
                    t_inf_buy += w
                    t_signed_qty += q_w
                elif inf_s < 0:
                    t_inf_sell += w
                    t_signed_qty -= q_w

        o_tot = o_buy + o_sell
        ti_tot = t_inf_buy + t_inf_sell
        cur_imb = (o_buy - o_sell) / o_tot if o_tot > 0 else 0.0
        out[i, 0] = o_tot
        out[i, 1] = cur_imb
        out[i, 2] = o_tom
        out[i, 3] = o_tod
        out[i, 4] = o_cash
        out[i, 7] = t_cnt
        # Slot 8: clipped TOMORROW quote spread bps
        if tom_buy_prices and tom_sell_prices:
            bp = float(np.median(tom_buy_prices))
            sp = float(np.median(tom_sell_prices))
            mid = 0.5 * (bp + sp)
            if mid > 0:
                out[i, 8] = max(-300.0, min(300.0, (sp - bp) / mid * 10_000.0))
        out[i, 9] = math.log1p(t_qty_true)
        # Slot 10: TRUE change in offer imbalance vs preceding window
        out[i, 10] = cur_imb - prev_imb
        out[i, 11] = (t_inf_buy - t_inf_sell) / ti_tot if ti_tot > 0 else 0.0
        out[i, 12] = math.copysign(math.log1p(abs(t_signed_qty)), t_signed_qty) if t_signed_qty != 0 else 0.0

    cleaned = np.where(np.isfinite(out), out, 0.0)
    if g_order is not None:
        restored = np.empty_like(cleaned)
        restored[g_order] = cleaned
        return restored, feature_names
    return cleaned, feature_names
