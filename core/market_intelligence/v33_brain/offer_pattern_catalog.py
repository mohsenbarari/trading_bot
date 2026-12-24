#!/usr/bin/env python3
"""Unified offer-by-offer pattern attribution catalog & chronological scanner.

Pure computational module (no I/O). Defines all 59 causal patterns across
three families and provides two entry points:

    scan_offer_stream_bins(...)   -> dense per-bin pattern counts + PN_TOM track
    scan_offer_stream_events(...) -> sparse (offer_idx, epoch_s, pattern_idx)

The scanner walks the unified chronological offer stream ONE OFFER AT A TIME in
(occurred_epoch_s, source_sequence) order. No pattern ever looks at a future
offer, so appending mutated future offers leaves all earlier events bit-for-bit
identical.
"""
from __future__ import annotations

from collections import deque
import math

import numpy as np

PATTERN_COUNT = 59

# Submarket ids -------------------------------------------------------------
PN_TOM, PN_TOD, PH_TOM, PH_TOD, SWIM, REV, OTHER = range(7)
SUBMARKET_NAMES = {
    0: "PN_TOM", 1: "PN_TOD", 2: "PH_TOM", 3: "PH_TOD",
    4: "SWIM", 5: "REV", 6: "OTHER",
}
SUBMARKET_NAMES_FA = {
    0: "کاغذی فردا", 1: "کاغذی روز", 2: "نقدی فردا", 3: "نقدی روز",
    4: "شنا فردا", 5: "معکوس فردا", 6: "سایر",
}
# Settlement group: TOMORROW for 0,2,4,5 ; TODAY for 1,3
IS_TOMORROW = (True, False, True, False, True, True, False)

_FAMILY_FA = {
    "MICRO": "ریزساختار و هجوم سفارش",
    "SEQUENCE": "ترتیب و توالی کانال یکپارچه",
    "SPREAD": "اسپردهای جفتی و وارونگی",
}

# 15 unordered cross-submarket pairs (A, B); signed spread S = price_A - price_B
PAIRS = (
    (0, 1, "PN_TOM_PN_TOD", "اختلاف فردایی با روز کاغذی"),
    (2, 3, "PH_TOM_PH_TOD", "اختلاف فردایی با روز نقدی"),
    (0, 2, "PN_TOM_PH_TOM", "اختلاف کاغذ و نقد فردایی"),
    (1, 3, "PN_TOD_PH_TOD", "اختلاف کاغذ و نقد روز"),
    (0, 3, "PN_TOM_PH_TOD", "اختلاف کاغذ فردا و نقد امروز"),
    (1, 2, "PN_TOD_PH_TOM", "اختلاف کاغذ روز با نقد فردا"),
    (4, 0, "SWIM_PN_TOM", "اختلاف شنا با کاغذ فردا"),
    (4, 1, "SWIM_PN_TOD", "اختلاف شنا با کاغذ روز"),
    (4, 2, "SWIM_PH_TOM", "اختلاف شنا با نقد فردا"),
    (4, 3, "SWIM_PH_TOD", "اختلاف شنا با نقد امروز"),
    (4, 5, "SWIM_REV", "اختلاف شنا با معکوس"),
    (5, 0, "REV_PN_TOM", "اختلاف معکوس با کاغذ فردا"),
    (5, 1, "REV_PN_TOD", "اختلاف معکوس با کاغذ روز"),
    (5, 2, "REV_PH_TOM", "اختلاف معکوس با نقد فردا"),
    (5, 3, "REV_PH_TOD", "اختلاف معکوس با نقد امروز"),
)

# Pattern index offsets for spread pairs/inversions
SPREAD_BASE = 26          # pair i -> WIDEN 26+2i, COMPRESS 27+2i
INVERSION_BASE = 56       # 56,57,58

# pair list touching each submarket (each pair index appears exactly twice)
PAIRS_BY_SUB = (
    (0, 2, 4, 6, 11),      # sub 0
    (0, 3, 5, 7, 12),      # sub 1
    (1, 2, 5, 8, 13),      # sub 2
    (1, 3, 4, 9, 14),      # sub 3
    (6, 7, 8, 9, 10),      # sub 4
    (10, 11, 12, 13, 14),  # sub 5
)
PAIR_A = tuple(p[0] for p in PAIRS)
PAIR_B = tuple(p[1] for p in PAIRS)


# ---------------------------------------------------------------------------
# Pattern catalog (59 descriptors)
# ---------------------------------------------------------------------------
_RAW_A = [
    ("BUY_ABOVE_SELL_BY_BUYER", "خرید بالاتر از فروش موجود (خریدار)", "خرید بالاتر",
     "خریدار سفارش خرید خود را بالاتر از آخرین فروش موجود ثبت کرده؛ نشانه فشار خرید.", 1,
     "BUY_ABOVE_SELL_BY_SELLER"),
    ("BUY_ABOVE_SELL_BY_SELLER", "فروش پایین‌تر از خرید موجود (فروشنده)", "فروش پایین‌تر",
     "فروشنده سفارش فروش خود را پایین‌تر از آخرین خرید موجود ثبت کرده؛ نشانه فشار فروش.", -1,
     "BUY_ABOVE_SELL_BY_BUYER"),
    ("BUY_ABOVE_SELL_UNIFIED_NEXT", "خرید بلافاصله بالاتر از فروش قبلی", "خرید پشت‌سرهم بالاتر",
     "در دو سفارش پشت‌سرهم کانال یکپارچه، سفارش دوم خرید و بالاتر از فروش قبلی است.", 1,
     "SELL_BELOW_BUY_UNIFIED_NEXT"),
    ("SELL_BELOW_BUY_UNIFIED_NEXT", "فروش بلافاصله پایین‌تر از خرید قبلی", "فروش پشت‌سرهم پایین‌تر",
     "در دو سفارش پشت‌سرهم کانال یکپارچه، سفارش دوم فروش و پایین‌تر از خرید قبلی است.", -1,
     "BUY_ABOVE_SELL_UNIFIED_NEXT"),
    ("BUY_EQUALS_SELL_BY_BUYER", "خرید برابر با فروش موجود (خریدار)", "خرید برابر",
     "خریدار سفارش خرید را تقریباً برابر آخرین فروش موجود ثبت کرده؛ تلاقی خرید و فروش.", 0,
     "BUY_EQUALS_SELL_BY_SELLER"),
    ("BUY_EQUALS_SELL_BY_SELLER", "فروش برابر با خرید موجود (فروشنده)", "فروش برابر",
     "فروشنده سفارش فروش را تقریباً برابر آخرین خرید موجود ثبت کرده؛ تلاقی خرید و فروش.", 0,
     "BUY_EQUALS_SELL_BY_BUYER"),
    ("BUYER_ADVANCING_TO_SELLER", "خریدار به سمت فروشنده جلو می‌آید", "خریدار جلو می‌آید",
     "خریدار نسبت به خرید قبلی خود قیمت را بالا برده و به آخرین فروش نزدیک‌تر شده است.", 1,
     "SELLER_ADVANCING_TO_BUYER"),
    ("SELLER_ADVANCING_TO_BUYER", "فروشنده به سمت خریدار جلو می‌آید", "فروشنده جلو می‌آید",
     "فروشنده نسبت به فروش قبلی خود قیمت را پایین آورده و به آخرین خرید نزدیک‌تر شده است.", -1,
     "BUYER_ADVANCING_TO_SELLER"),
    ("OFFER_BURST_BUY", "هجوم سفارش‌های خرید", "هجوم خرید",
     "در ۱۵ ثانیه اخیر دست‌کم ۵ سفارش ثبت شده و دست‌کم ۷۵٪ آن‌ها خرید است.", 1,
     "OFFER_BURST_SELL"),
    ("OFFER_BURST_SELL", "هجوم سفارش‌های فروش", "هجوم فروش",
     "در ۱۵ ثانیه اخیر دست‌کم ۵ سفارش ثبت شده و دست‌کم ۷۵٪ آن‌ها فروش است.", -1,
     "OFFER_BURST_BUY"),
    ("OFFER_BURST_TWOSIDED", "هجوم دوطرفه سفارش", "هجوم دوطرفه",
     "در ۱۵ ثانیه اخیر دست‌کم ۸ سفارش ثبت شده و سهم خرید و فروش هر دو دست‌کم ۳۰٪ است.", 0, None),
    ("OFFER_BURST_SAME_PRICE_BUY", "هجوم خریدهای هم‌قیمت", "خرید هم‌قیمت",
     "چهار سفارش خرید پشت‌سرهم در کمتر از ۶۰ ثانیه و با اختلاف قیمت کمتر از ۲۰ هزار تومان.", 1,
     "OFFER_BURST_SAME_PRICE_SELL"),
    ("OFFER_BURST_SAME_PRICE_SELL", "هجوم فروش‌های هم‌قیمت", "فروش هم‌قیمت",
     "چهار سفارش فروش پشت‌سرهم در کمتر از ۶۰ ثانیه و با اختلاف قیمت کمتر از ۲۰ هزار تومان.", -1,
     "OFFER_BURST_SAME_PRICE_BUY"),
]

_RAW_B = [
    ("BUY_STREAK_UP", "رشته خریدهای پیاپی صعودی", "رشته خرید صعودی",
     "دست‌کم سه سفارش خرید پیاپی که قیمت‌ها در هر قدم بالاتر یا مساوی و در مجموع صعودی است.", 1,
     "SELL_STREAK_DOWN"),
    ("SELL_STREAK_DOWN", "رشته فروش‌های پیاپی نزولی", "رشته فروش نزولی",
     "دست‌کم سه سفارش فروش پیاپی که قیمت‌ها در هر قدم پایین‌تر یا مساوی و در مجموع نزولی است.", -1,
     "BUY_STREAK_UP"),
    ("BUY_DOMINANCE_SEQ", "غلبه پیاپی خرید", "غلبه خرید",
     "پنج سفارش خرید پیاپی بدون وقفه (فاصله هر گام حداکثر ۶۰ ثانیه).", 1,
     "SELL_DOMINANCE_SEQ"),
    ("SELL_DOMINANCE_SEQ", "غلبه پیاپی فروش", "غلبه فروش",
     "پنج سفارش فروش پیاپی بدون وقفه (فاصله هر گام حداکثر ۶۰ ثانیه).", -1,
     "BUY_DOMINANCE_SEQ"),
    ("LEAD_SWIM_TO_PN_UP", "سبقت صعودی شنا از کاغذ فردا", "سبقت صعودی شنا",
     "قیمت شنا جهش صعودی بزرگ زده و در ۶۰ ثانیه بعد سفارشی روی کاغذ فردا ثبت شده است.", 1,
     "LEAD_SWIM_TO_PN_DOWN"),
    ("LEAD_SWIM_TO_PN_DOWN", "سبقت نزولی شنا از کاغذ فردا", "سبقت نزولی شنا",
     "قیمت شنا جهش نزولی بزرگ زده و در ۶۰ ثانیه بعد سفارشی روی کاغذ فردا ثبت شده است.", -1,
     "LEAD_SWIM_TO_PN_UP"),
    ("LEAD_PHYSICAL_TO_PAPER_UP", "سبقت صعودی نقدی از کاغذ فردا", "سبقت صعودی نقدی",
     "قیمت بازار نقدی جهش صعودی بزرگ زده و در ۶۰ ثانیه بعد سفارشی روی کاغذ فردا ثبت شده است.", 1,
     "LEAD_PHYSICAL_TO_PAPER_DOWN"),
    ("LEAD_PHYSICAL_TO_PAPER_DOWN", "سبقت نزولی نقدی از کاغذ فردا", "سبقت نزولی نقدی",
     "قیمت بازار نقدی جهش نزولی بزرگ زده و در ۶۰ ثانیه بعد سفارشی روی کاغذ فردا ثبت شده است.", -1,
     "LEAD_PHYSICAL_TO_PAPER_UP"),
    ("LEAD_TODAY_TO_TOMORROW_UP", "سبقت صعودی روز از فردا", "سبقت صعودی امروز",
     "قیمت بازار امروز جهش صعودی بزرگ زده و در ۶۰ ثانیه بعد سفارشی روی کاغذ فردا ثبت شده است.", 1,
     "LEAD_TODAY_TO_TOMORROW_DOWN"),
    ("LEAD_TODAY_TO_TOMORROW_DOWN", "سبقت نزولی روز از فردا", "سبقت نزولی امروز",
     "قیمت بازار امروز جهش نزولی بزرگ زده و در ۶۰ ثانیه بعد سفارشی روی کاغذ فردا ثبت شده است.", -1,
     "LEAD_TODAY_TO_TOMORROW_UP"),
    ("LEAD_REVERSE_TO_PAPER_UP", "سبقت صعودی معکوس از کاغذ فردا", "سبقت صعودی معکوس",
     "قیمت معکوس (هم‌جنس) جهش صعودی بزرگ زده و در ۶۰ ثانیه بعد سفارشی روی کاغذ فردا ثبت شده است.", 1,
     "LEAD_REVERSE_TO_PAPER_DOWN"),
    ("LEAD_REVERSE_TO_PAPER_DOWN", "سبقت نزولی معکوس از کاغذ فردا", "سبقت نزولی معکوس",
     "قیمت معکوس (هم‌جنس) جهش نزولی بزرگ زده و در ۶۰ ثانیه بعد سفارشی روی کاغذ فردا ثبت شده است.", -1,
     "LEAD_REVERSE_TO_PAPER_UP"),
    ("SIDE_FLIP_CHOP_BURST", "هجوم نوسان خرید و فروش", "نوسان پرتلاطم",
     "در ۶۰ ثانیه اخیر دست‌کم ۷ سفارش با دست‌کم ۶ بار جابه‌جایی پیاپی بین خرید و فروش.", 0, None),
]

def _mk(pid, idx, family, title_fa, short_fa, desc_fa, expected_sign, partner):
    return {
        "id": pid,
        "index": idx,
        "family": family,
        "family_fa": _FAMILY_FA[family],
        "title_fa": title_fa,
        "short_fa": short_fa,
        "desc_fa": desc_fa,
        "expected_sign": int(expected_sign),
        "symmetric_partner": partner,
    }


PATTERNS = []


def _build_patterns():
    idx = 0
    for (pid, title, short, desc, sign, partner) in _RAW_A:
        PATTERNS.append(_mk(pid, idx, "MICRO", title, short, desc, sign, partner))
        idx += 1
    for (pid, title, short, desc, sign, partner) in _RAW_B:
        PATTERNS.append(_mk(pid, idx, "SEQUENCE", title, short, desc, sign, partner))
        idx += 1
    # 15 pairwise spreads -> WIDEN / COMPRESS
    for (a, b, name, fa) in PAIRS:
        wid = 26 + 2 * PAIRS.index((a, b, name, fa))
        cmp_ = wid + 1
        PATTERNS.append(_mk(
            f"SPREAD_{name}_WIDEN", wid, "SPREAD",
            f"بازشدن اسپرد {fa}", "بازشدن اسپرد",
            f"اختلاف قیمت {SUBMARKET_NAMES_FA[a]} و {SUBMARKET_NAMES_FA[b]} "
            f"به‌طور غیرعادی بزرگ‌تر از میانگین اخیر شد.", 1,
            f"SPREAD_{name}_COMPRESS"))
        PATTERNS.append(_mk(
            f"SPREAD_{name}_COMPRESS", cmp_, "SPREAD",
            f"بسته‌شدن اسپرد {fa}", "بسته‌شدن اسپرد",
            f"اختلاف قیمت {SUBMARKET_NAMES_FA[a]} و {SUBMARKET_NAMES_FA[b]} "
            f"به‌طور غیرعادی کوچک‌تر از میانگین اخیر شد.", -1,
            f"SPREAD_{name}_WIDEN"))
    # 3 named level inversions
    inv = [
        ("INVERSION_PH_TOM_GE_PN_TOM", "نقد فردا گران‌تر یا مساوی کاغذ فردا", "وارونگی نقد فردا",
         "قیمت نقدی فردا مساوی یا گران‌تر از کاغذی فردا شده؛ ساختار بازار به‌هم‌ریخته است.", 1, None),
        ("INVERSION_PN_TOD_GE_PN_TOM", "کاغذ روز گران‌تر یا مساوی کاغذ فردا", "وارونگی کاغذ روز",
         "قیمت کاغذی روز مساوی یا گران‌تر از کاغذی فردا شده؛ ساختار زمانی به‌هم‌ریخته است.", -1, None),
        ("INVERSION_SWIM_LE_PN_TOM", "شنا ارزان‌تر یا مساوی کاغذ فردا", "وارونگی شنا",
         "قیمت شنا مساوی یا ارزان‌تر از کاغذی فردا شده؛ موقعیت شنا نسبت به فردا غیرعادی است.", 1, None),
    ]
    for k, (pid, title, short, desc, sign, partner) in enumerate(inv):
        PATTERNS.append(_mk(pid, 56 + k, "SPREAD", title, short, desc, sign, partner))


_build_patterns()
assert len(PATTERNS) == PATTERN_COUNT, f"expected 59 patterns, got {len(PATTERNS)}"
PATTERN_BY_ID = {p["id"]: p for p in PATTERNS}
PATTERN_INDEX = {p["id"]: p["index"] for p in PATTERNS}
PATTERN_NAMES: tuple[str, ...] = tuple(p["id"] for p in PATTERNS)

# ---------------------------------------------------------------------------
# Hot scanner core (pure Python locals, no per-offer allocations)
# ---------------------------------------------------------------------------
_NEG = -10**12


def _scan_core(epoch_s, submarket_id, side, price_toman,
               want_bins, want_events, bin_seconds,
               available_epoch_s=None, seq=None):
    ep_arr = np.asarray(epoch_s, dtype=np.int64)
    s_arr = np.asarray(submarket_id, dtype=np.int64)
    sd_arr = np.asarray(side, dtype=np.int64)
    p_arr = np.asarray(price_toman, dtype=np.float64)
    n_in = len(ep_arr)
    if n_in > 0:
        if available_epoch_s is not None:
            av_arr = np.asarray(available_epoch_s, dtype=np.int64)
            if len(av_arr) == n_in:
                eff_ep = np.maximum(ep_arr, av_arr)
                lag_arr = eff_ep - ep_arr
            else:
                eff_ep = ep_arr
                lag_arr = np.zeros(n_in, dtype=np.int64)
        else:
            eff_ep = ep_arr
            lag_arr = np.zeros(n_in, dtype=np.int64)
        if seq is not None:
            sq_arr = np.asarray(seq, dtype=np.int64)
            order = np.lexsort((sq_arr, eff_ep)) if len(sq_arr) == n_in else np.argsort(eff_ep, kind="stable")
        else:
            order = np.argsort(eff_ep, kind="stable")
        t_list = eff_ep[order].tolist()
        lag_list = lag_arr[order].tolist()
        s_list = s_arr[order].tolist()
        sd_list = sd_arr[order].tolist()
        p_list = p_arr[order].tolist()
        orig_idx_list = order.tolist()
    else:
        t_list = []
        lag_list = []
        s_list = []
        sd_list = []
        p_list = []
        orig_idx_list = []
    n = len(t_list)

    # ---- bins setup ------------------------------------------------------
    counts = None
    bin_epochs = None
    pn_price = pn_ep = pn_cnt = None
    cur_bi = -1
    cc = [0] * PATTERN_COUNT
    cur_pn = 0
    run_pn_px = float("nan")
    run_pn_ep = -1
    bs = 300
    bin_offset = 0
    if want_bins:
        bs = int(bin_seconds)
        if n:
            min_bin = int(min(t_list)) // bs
            bin_offset = min_bin
            max_bin = int(max(t_list)) // bs
            n_bins = max_bin - min_bin + 1
            bin_epochs = (np.arange(min_bin, max_bin + 1, dtype=np.int64) * bs)
            counts = np.zeros((n_bins, PATTERN_COUNT), dtype=np.int32)
            pn_price = np.full(n_bins, np.nan, dtype=np.float64)
            pn_ep = np.full(n_bins, -1, dtype=np.int64)
            pn_cnt = np.zeros(n_bins, dtype=np.int32)
        else:
            bin_epochs = np.empty(0, dtype=np.int64)
            counts = np.zeros((0, PATTERN_COUNT), dtype=np.int32)
            pn_price = np.empty(0, dtype=np.float64)
            pn_ep = np.empty(0, dtype=np.int64)
            pn_cnt = np.empty(0, dtype=np.int32)

    ev_i = []
    ev_t = []
    ev_p = []

    def emit(pat, i, t):
        cc[pat] += 1
        if want_events:
            ev_i.append(i)
            ev_t.append(t)
            ev_p.append(pat)

    # ---- family A state (per submarket 0..6 x side) ----------------------
    last_ep = [_NEG] * 14
    last_px = [0.0] * 14
    prev_ep = [_NEG] * 14
    prev_px = [0.0] * 14

    # latest per-side quote per submarket 0..5 (mid when both fresh)
    sub_b_ep = [_NEG] * 6
    sub_b_px = [0.0] * 6
    sub_s_ep = [_NEG] * 6
    sub_s_px = [0.0] * 6
    sub_ep = [_NEG] * 6
    sub_px = [0.0] * 6
    # REV separate per-side
    rev_b_ep = _NEG
    rev_b_px = 0.0
    rev_s_ep = _NEG
    rev_s_px = 0.0

    # lead pending step timestamps
    pend_swim_up = pend_swim_dn = _NEG
    pend_ph_up = pend_ph_dn = _NEG
    pend_td_up = pend_td_dn = _NEG
    pend_rev_up = pend_rev_dn = _NEG

    # cooldowns (global for inversions/lead-lag; per-submarket for bursts/streaks/chop)
    lf = [_NEG] * PATTERN_COUNT
    lf_sub = [[_NEG] * PATTERN_COUNT for _ in range(7)]

    # rolling windows (isolated per submarket 0..6)
    w15_t = [deque() for _ in range(7)]
    w15_s = [deque() for _ in range(7)]
    w15_buy = [0] * 7
    w15_sell = [0] * 7
    w60_t = [deque() for _ in range(7)]
    w60_s = [deque() for _ in range(7)]
    w60_flips = [0] * 7
    # same-price consecutive run (per submarket 0..6)
    rp_side = [0] * 7
    rp_t = [deque() for _ in range(7)]
    rp_p = [deque() for _ in range(7)]
    # streak / dominance run (per submarket 0..6)
    st_side = [0] * 7
    st_len = [0] * 7
    st_last_t = [_NEG] * 7
    st_t = [deque() for _ in range(7)]
    st_p = [deque() for _ in range(7)]

    # spread pair state (bps, time-decayed EWMA, soft carryover across Tehran midnight)
    sp_n = [0] * 15
    sp_mean = [0.0] * 15
    sp_dev = [10.0] * 15
    sp_last_t = [_NEG] * 15
    sp_cool = [_NEG] * 15
    cur_tehran_day = -1

    prev_valid = False
    prev_t = _NEG
    prev_s = 0
    prev_sd = 0
    prev_p = 0.0

    is_tom = IS_TOMORROW
    pairs_by_sub = PAIRS_BY_SUB
    pair_a = PAIR_A
    pair_b = PAIR_B

    for i in range(n):
        t = t_list[i]
        is_backfill = lag_list[i] > 120
        s = s_list[i]
        sd = sd_list[i]
        p = p_list[i]
        orig_i = orig_idx_list[i]
        if s < 0 or s >= 7 or sd == 0 or not (math.isfinite(p) and p > 0.0):
            continue
        if is_backfill:
            continue
        t_day = (t + 12600) // 86400
        if t_day != cur_tehran_day:
            cur_tehran_day = t_day
            for pi_r in range(15):
                sp_cool[pi_r] = _NEG
        bidx = 1 if sd == 1 else 0

        # ---- bin transition (before processing this offer) --------------
        if want_bins:
            bi = t // bs - bin_offset
            if bi != cur_bi:
                if cur_bi >= 0:
                    counts[cur_bi] = cc
                    pn_cnt[cur_bi] = cur_pn
                    pn_price[cur_bi] = run_pn_px
                    pn_ep[cur_bi] = run_pn_ep
                    fill0 = cur_bi + 1
                else:
                    fill0 = 0
                for l in range(fill0, bi):
                    pn_cnt[l] = 0
                    pn_price[l] = run_pn_px
                    pn_ep[l] = run_pn_ep
                cur_bi = bi
                cc = [0] * PATTERN_COUNT
                cur_pn = 0

        # ---- price-proportional thresholds (bps anchored on current p) -
        eq_tol = max(1000.0, p * 0.0001)          # ~1 bp
        step_thr = max(5000.0, p * 0.0005)        # ~5 bps
        same_px_tol = max(2000.0, p * 0.0002)     # ~2 bps
        spread_min_thr = max(10000.0, p * 0.0012) # ~12 bps
        dev_floor = max(8000.0, p * 0.0008)       # ~8 bps
        ud_clip = max(200000.0, p * 0.02)         # ~200 bps

        # ---- Family A : microstructure (submarkets 0..4, mutually exclusive)
        if s <= 4:
            own_idx = s * 2 + bidx
            opp_idx = s * 2 + (1 - bidx)
            own_ep = last_ep[own_idx]
            own_px = last_px[own_idx]
            opp_ep = last_ep[opp_idx]
            opp_px = last_px[opp_idx]
            if t - opp_ep <= 300:
                if sd == 1:  # incoming BUY
                    if p > opp_px + eq_tol:
                        emit(0, orig_i, t)
                    elif -eq_tol <= p - opp_px <= eq_tol:
                        emit(4, orig_i, t)
                    elif t - own_ep <= 300 and own_px < p < opp_px:
                        emit(6, orig_i, t)
                else:  # incoming SELL
                    if opp_px > p + eq_tol:
                        emit(1, orig_i, t)
                    elif -eq_tol <= opp_px - p <= eq_tol:
                        emit(5, orig_i, t)
                    elif t - own_ep <= 300 and opp_px < p < own_px:
                        emit(7, orig_i, t)

        # ---- unified back-to-back (2,3) within same submarket ----------
        if (prev_valid and prev_s <= 4 and s <= 4 and prev_s == s
                and t - prev_t <= 60):
            if prev_sd == -1 and sd == 1 and p > prev_p:
                emit(2, orig_i, t)
            elif prev_sd == 1 and sd == -1 and p < prev_p:
                emit(3, orig_i, t)

        # ---- lead-lag step detection (same-side quote to avoid bid-ask bounce)
        if s == 4:  # SWIM same-side <=300
            ref_ep = sub_b_ep[4] if sd == 1 else sub_s_ep[4]
            ref_px = sub_b_px[4] if sd == 1 else sub_s_px[4]
            if t - ref_ep <= 300:
                d = p - ref_px
                if d >= step_thr:
                    pend_swim_up = t
                    pend_swim_dn = _NEG
                elif d <= -step_thr:
                    pend_swim_dn = t
                    pend_swim_up = _NEG
        elif s == 2 or s == 3:  # PHYSICAL same-side <=300
            ref_ep = sub_b_ep[s] if sd == 1 else sub_s_ep[s]
            ref_px = sub_b_px[s] if sd == 1 else sub_s_px[s]
            if t - ref_ep <= 300:
                d = p - ref_px
                if d >= step_thr:
                    pend_ph_up = t
                    pend_ph_dn = _NEG
                elif d <= -step_thr:
                    pend_ph_dn = t
                    pend_ph_up = _NEG
        if s == 1 or s == 3:  # TODAY same-side <=300
            ref_ep = sub_b_ep[s] if sd == 1 else sub_s_ep[s]
            ref_px = sub_b_px[s] if sd == 1 else sub_s_px[s]
            if t - ref_ep <= 300:
                d = p - ref_px
                if d >= step_thr:
                    pend_td_up = t
                    pend_td_dn = _NEG
                elif d <= -step_thr:
                    pend_td_dn = t
                    pend_td_up = _NEG
        if s == 5:  # REV same-side <=600
            if sd == 1:
                rep = rev_b_ep
                rpx = rev_b_px
            else:
                rep = rev_s_ep
                rpx = rev_s_px
            if t - rep <= 600:
                d = p - rpx
                if d >= step_thr:
                    pend_rev_up = t
                    pend_rev_dn = _NEG
                elif d <= -step_thr:
                    pend_rev_dn = t
                    pend_rev_up = _NEG

        # ---- lead-lag trigger on PN_TOM arrival (s == 0) ---------------
        if s == 0:
            if t - pend_swim_up <= 60:
                emit(17, orig_i, t)
                pend_swim_up = _NEG
            if t - pend_swim_dn <= 60:
                emit(18, orig_i, t)
                pend_swim_dn = _NEG
            if t - pend_ph_up <= 60:
                emit(19, orig_i, t)
                pend_ph_up = _NEG
            if t - pend_ph_dn <= 60:
                emit(20, orig_i, t)
                pend_ph_dn = _NEG
            if t - pend_td_up <= 60:
                emit(21, orig_i, t)
                pend_td_up = _NEG
            if t - pend_td_dn <= 60:
                emit(22, orig_i, t)
                pend_td_dn = _NEG
            if t - pend_rev_up <= 60:
                emit(23, orig_i, t)
                pend_rev_up = _NEG
            if t - pend_rev_dn <= 60:
                emit(24, orig_i, t)
                pend_rev_dn = _NEG


        # ---- state updates: family A last/prev -------------------------
        uidx = s * 2 + bidx
        prev_ep[uidx] = last_ep[uidx]
        prev_px[uidx] = last_px[uidx]
        last_ep[uidx] = t
        last_px[uidx] = p

        # ---- latest quotes per submarket / REV sides -------------------
        if s <= 5:
            if sd == 1:
                sub_b_ep[s] = t
                sub_b_px[s] = p
            else:
                sub_s_ep[s] = t
                sub_s_px[s] = p
            if s <= 4:
                if t - sub_b_ep[s] <= 600 and t - sub_s_ep[s] <= 600 and sub_b_px[s] > 0.0 and sub_s_px[s] > 0.0:
                    sub_px[s] = 0.5 * (sub_b_px[s] + sub_s_px[s])
                    sub_ep[s] = t
                else:
                    sub_ep[s] = t
                    sub_px[s] = p
            else:
                if sd == 1:
                    rev_b_ep = t
                    rev_b_px = p
                else:
                    rev_s_ep = t
                    rev_s_px = p
                if t - rev_b_ep <= 600 and t - rev_s_ep <= 600 and rev_b_px > 0.0 and rev_s_px > 0.0:
                    sub_px[5] = 0.5 * (rev_b_px + rev_s_px)
                    sub_ep[5] = t
                else:
                    sub_ep[5] = t
                    sub_px[5] = p

        # ---- Family B : streaks & dominance (13..16, per submarket 0..5, skip synthetic backfills)
        if s <= 5 and not is_backfill:
            if sd == st_side[s] and t - st_last_t[s] <= 60:
                st_len[s] += 1
            else:
                st_side[s] = sd
                st_len[s] = 1
                st_t[s].clear()
                st_p[s].clear()
            st_last_t[s] = t
            st_t[s].append(t)
            st_p[s].append(p)
            if len(st_t[s]) > 5:
                st_t[s].popleft()
                st_p[s].popleft()
            if sd == 1:
                if st_len[s] >= 3 and len(st_p[s]) >= 3:
                    a3 = st_p[s][-3]
                    b3 = st_p[s][-2]
                    c3 = st_p[s][-1]
                    if b3 >= a3 and c3 >= b3 and c3 > a3:
                        if t - lf_sub[s][13] >= 15:
                            lf_sub[s][13] = t
                            emit(13, orig_i, t)
                if st_len[s] >= 5 and t - lf_sub[s][15] >= 15:
                    lf_sub[s][15] = t
                    emit(15, orig_i, t)
            else:
                if st_len[s] >= 3 and len(st_p[s]) >= 3:
                    a3 = st_p[s][-3]
                    b3 = st_p[s][-2]
                    c3 = st_p[s][-1]
                    if b3 <= a3 and c3 <= b3 and c3 < a3:
                        if t - lf_sub[s][14] >= 15:
                            lf_sub[s][14] = t
                            emit(14, orig_i, t)
                if st_len[s] >= 5 and t - lf_sub[s][16] >= 15:
                    lf_sub[s][16] = t
                    emit(16, orig_i, t)

        # ---- Family B : side-flip chop burst (25, isolated per submarket)
        if s <= 5 and not is_backfill:
            if w60_s[s] and w60_s[s][-1] != sd:
                w60_flips[s] += 1
            w60_t[s].append(t)
            w60_s[s].append(sd)
            while w60_t[s] and t - w60_t[s][0] > 60:
                w60_t[s].popleft()
                old_s = w60_s[s].popleft()
                if w60_s[s] and w60_s[s][0] != old_s:
                    w60_flips[s] -= 1
            if len(w60_t[s]) >= 7 and w60_flips[s] >= 6 and t - lf_sub[s][25] >= 60:
                lf_sub[s][25] = t
                emit(25, orig_i, t)

        # ---- Family A : 15s rolling bursts (8,9,10, per submarket 0..5)
        if s <= 5 and not is_backfill:
            w15_t[s].append(t)
            w15_s[s].append(sd)
            if sd == 1:
                w15_buy[s] += 1
            else:
                w15_sell[s] += 1
            while w15_t[s] and t - w15_t[s][0] > 15:
                w15_t[s].popleft()
                old_s = w15_s[s].popleft()
                if old_s == 1:
                    w15_buy[s] -= 1
                else:
                    w15_sell[s] -= 1
            wlen = len(w15_t[s])
            if wlen >= 5:
                if w15_buy[s] * 4 >= wlen * 3 and t - lf_sub[s][8] >= 15:
                    lf_sub[s][8] = t
                    emit(8, orig_i, t)
                if w15_sell[s] * 4 >= wlen * 3 and t - lf_sub[s][9] >= 15:
                    lf_sub[s][9] = t
                    emit(9, orig_i, t)
                if (wlen >= 8 and w15_buy[s] * 10 >= wlen * 3
                        and w15_sell[s] * 10 >= wlen * 3 and t - lf_sub[s][10] >= 15):
                    lf_sub[s][10] = t
                    emit(10, orig_i, t)

            # ---- Family A : same-price consecutive bursts (11,12, per submarket)
            if sd == rp_side[s]:
                rp_t[s].append(t)
                rp_p[s].append(p)
                if len(rp_t[s]) > 4:
                    rp_t[s].popleft()
                    rp_p[s].popleft()
            else:
                rp_side[s] = sd
                rp_t[s].clear()
                rp_p[s].clear()
                rp_t[s].append(t)
                rp_p[s].append(p)
            if len(rp_t[s]) == 4 and t - rp_t[s][0] <= 60:
                mx = max(rp_p[s])
                mn = min(rp_p[s])
                if mx - mn <= same_px_tol:
                    if sd == 1:
                        if t - lf_sub[s][11] >= 30:
                            lf_sub[s][11] = t
                            emit(11, orig_i, t)
                    else:
                        if t - lf_sub[s][12] >= 30:
                            lf_sub[s][12] = t
                            emit(12, orig_i, t)


        # ---- Family C : 15 pairwise spreads in bps (26..55) -----------
        if s <= 5:
            for pi in pairs_by_sub[s]:
                A = pair_a[pi]
                B = pair_b[pi]
                if A < 5:
                    if t - sub_ep[A] > 600:
                        continue
                    pa = sub_px[A]
                else:
                    if t - rev_b_ep > 600 or t - rev_s_ep > 600:
                        continue
                    pa = 0.5 * (rev_b_px + rev_s_px)
                if B < 5:
                    if t - sub_ep[B] > 600:
                        continue
                    pb = sub_px[B]
                else:
                    if t - rev_b_ep > 600 or t - rev_s_ep > 600:
                        continue
                    pb = 0.5 * (rev_b_px + rev_s_px)
                if not (pa > 0.0 and pb > 0.0):
                    continue
                S = 10000.0 * math.log(pa / pb)
                n_i = sp_n[pi]
                if n_i >= 30:
                    dev = sp_dev[pi]
                    mean = sp_mean[pi]
                    thr = 12.0
                    d2 = 1.75 * (dev if dev > 8.0 else 8.0)
                    if d2 > thr:
                        thr = d2
                    diff = S - mean
                    if diff >= thr:
                        if t - sp_cool[pi] >= 60:
                            sp_cool[pi] = t
                            emit(26 + 2 * pi, orig_i, t)
                    elif diff <= -thr:
                        if t - sp_cool[pi] >= 60:
                            sp_cool[pi] = t
                            emit(27 + 2 * pi, orig_i, t)
                if n_i == 0:
                    sp_mean[pi] = S
                    sp_dev[pi] = 10.0
                    sp_n[pi] = 1
                elif n_i < 30:
                    if sp_last_t[pi] <= _NEG // 2 or t > sp_last_t[pi]:
                        new_n = n_i + 1
                        old_mean = sp_mean[pi]
                        ud = S - old_mean
                        if ud > 200.0:
                            ud = 200.0
                        elif ud < -200.0:
                            ud = -200.0
                        sp_mean[pi] = old_mean + ud / new_n
                        sp_dev[pi] = sp_dev[pi] + (abs(ud) - sp_dev[pi]) / new_n
                        sp_n[pi] = new_n
                else:
                    old_mean = sp_mean[pi]
                    ud = S - old_mean
                    if ud > 200.0:
                        ud = 200.0
                    elif ud < -200.0:
                        ud = -200.0
                    dt_sp = max(0.0, float(t - sp_last_t[pi])) if sp_last_t[pi] > _NEG // 2 else 60.0
                    if dt_sp > 0.0:
                        alpha_sp = min(0.25, 1.0 - math.exp(-dt_sp / 1800.0))
                        sp_mean[pi] = old_mean + alpha_sp * ud
                        sp_dev[pi] = sp_dev[pi] + alpha_sp * (abs(ud) - sp_dev[pi])
                    sp_n[pi] = n_i + 1
                sp_last_t[pi] = t

        # ---- Family C : 3 level inversions (56,57,58) -----------------
        if s == 0 or s == 2:
            if (t - sub_ep[2] <= 600 and t - sub_ep[0] <= 600
                    and sub_px[2] >= sub_px[0] and t - lf[56] >= 60):
                lf[56] = t
                emit(56, orig_i, t)
        if s == 0 or s == 1:
            if (t - sub_ep[1] <= 600 and t - sub_ep[0] <= 600
                    and sub_px[1] >= sub_px[0] and t - lf[57] >= 60):
                lf[57] = t
                emit(57, orig_i, t)
        if s == 0 or s == 4:
            if (t - sub_ep[4] <= 600 and t - sub_ep[0] <= 600
                    and sub_px[4] <= sub_px[0] and t - lf[58] >= 60):
                lf[58] = t
                emit(58, orig_i, t)

        # ---- previous offer tracking -----------------------------------
        prev_valid = True
        prev_t = t
        prev_s = s
        prev_sd = sd
        prev_p = p

        # ---- PN_TOM tracking for bins ----------------------------------
        if want_bins and s == 0:
            run_pn_px = p
            run_pn_ep = t
            cur_pn += 1

    # ---- finalize last bin ---------------------------------------------
    if want_bins and cur_bi >= 0:
        counts[cur_bi] = cc
        pn_cnt[cur_bi] = cur_pn
        pn_price[cur_bi] = run_pn_px
        pn_ep[cur_bi] = run_pn_ep

    events = None
    if want_events:
        if ev_i:
            events = np.empty((len(ev_i), 3), dtype=np.int64)
            events[:, 0] = ev_i
            events[:, 1] = ev_t
            events[:, 2] = ev_p
        else:
            events = np.empty((0, 3), dtype=np.int64)

    return bin_epochs, counts, pn_price, pn_ep, pn_cnt, events


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def scan_offer_stream_bins(epoch_s, seq, submarket_id, side, price_toman,
                           bin_seconds=300, available_epoch_s=None):
    """Single-pass causal scan -> per-bin pattern counts + PN_TOM track.

    Returns
    -------
    (bin_epochs, pattern_counts_matrix, pn_tom_last_price,
     pn_tom_last_epoch, pn_tom_count)
    """
    be, cnt, pnp, pne, pnc, _ = _scan_core(
        epoch_s, submarket_id, side, price_toman,
        want_bins=True, want_events=False, bin_seconds=bin_seconds,
        available_epoch_s=available_epoch_s, seq=seq)
    return be, cnt, pnp, pne, pnc


def scan_offer_stream_events(epoch_s, seq, submarket_id, side, price_toman,
                             available_epoch_s=None):
    """Single-pass causal scan -> sparse events array (m, 3).

    Columns: (offer_idx, epoch_s, pattern_idx).
    """
    _, _, _, _, _, ev = _scan_core(
        epoch_s, submarket_id, side, price_toman,
        want_bins=False, want_events=True, bin_seconds=300,
        available_epoch_s=available_epoch_s, seq=seq)
    return ev
