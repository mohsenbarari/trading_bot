"""Causal 5-minute bar and factor-feature construction for private gold.

The module is deliberately stdlib-only.  The offline research CLI, the tests,
and any host without ``numpy``/``jdatetime`` all import it, so every calendar
primitive is an exact arithmetic conversion instead of a third-party call.

Causality contract
------------------
A bar ends at ``t`` (a multiple of ``bar_seconds``) and covers the half-open
interval ``(t - bar_seconds, t]``.  For that bar:

* external macro quotes (``XAUUSD``, ``PAXG``, Herat, USDT, Union, Emami coin)
  contribute only when ``max(occurred_epoch, available_epoch) <= t``;
* every private-channel microstructure, regime, and autoregressive feature
  contributes only when ``max(occurred_epoch, available_epoch) <= t -
  bar_seconds``, i.e. strictly before the target bar opens, so no
  contemporaneous information from inside ``(t - bar_seconds, t]`` can leak;
* the adaptive motif ledger (Family 10) additionally requires a bucket's own
  forward outcome window to close first: a bucket ending at ``u`` enters the
  ledger only when ``u + horizon <= t - bar_seconds``;
* the bar target price only uses offers *known* by ``t``, so a delayed
  backfill arrival can never rewrite a historical bar.

All sliding windows are incremental: each offer is inserted once, each
5-minute bucket is summarised once, and each bucket leaves a window by a
monotone pointer, so the whole pass stays ``O(N)`` in the offer and tick
count.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import islice
from operator import itemgetter
import math
from statistics import median
from typing import Any, Mapping, Sequence

FEATURE_VERSION = "private-gold-factor-v2"

# ``gold-parity-v1`` physical constants.  One Mesghal of 17-carat (705) gold
# contains ``4.6083 * 0.705`` grams of fine gold; one troy ounce holds
# ``31.1034768`` grams, so ``31.1034768 / 3.2488515`` Mesghals make an ounce.
TROY_OUNCE_GRAMS = 31.1034768
MESGHAL_705_FINE_GRAMS = 4.6083 * 0.705
OUNCE_TO_MESGHAL_705 = TROY_OUNCE_GRAMS / MESGHAL_705_FINE_GRAMS
# Bahar Azadi "Emami" coin: 8.133 g at 900/1000 purity, expressed in ounces.
EMAMI_COIN_GROSS_GRAMS = 8.133
EMAMI_COIN_PURITY = 0.900
EMAMI_COIN_OUNCES = (EMAMI_COIN_GROSS_GRAMS * EMAMI_COIN_PURITY) / TROY_OUNCE_GRAMS

BPS = 10_000.0
DEFAULT_BAR_SECONDS = 300
LARGE_LOT_QUANTITY = 10.0

# Freshness envelopes from the plan: an external quote older than the window
# is bridged from its correlated series before it is dropped.
XAU_FRESH_SECONDS = 900
PAXG_FRESH_SECONDS = 1_800
HERAT_FRESH_SECONDS = 1_800
USDT_FRESH_SECONDS = 1_800
EXTERNAL_MAX_STALENESS_SECONDS = 259_200.0  # 72h weekend / holiday carry
MAX_PLAUSIBLE_BASIS_BPS = 1_500.0  # +-15% sanity envelope vs corrupt FX/XAU ticks

EXTERNAL_PRICE_BOUNDS: dict[str, tuple[float, float]] = {
    "XAUUSD": (1_500.0, 10_000.0),
    "PAXG": (1_500.0, 10_000.0),
    "HERAT_TOMORROW": (40_000.0, 1_000_000.0),
    "HERAT_TODAY": (40_000.0, 1_000_000.0),
    "HERAT_UNSPECIFIED": (40_000.0, 1_000_000.0),
    "USDT_TOMAN": (40_000.0, 1_000_000.0),
    "GOLD_UNION": (30_000_000.0, 250_000_000.0),
    "GOLD_AGGREGATE": (30_000_000.0, 250_000_000.0),
    "COIN_IMAM_TOMAN": (50_000_000.0, 600_000_000.0),
}

# ``log1p`` staleness for a series that never produced a quote at all.
NO_DATA_STALENESS_SECONDS = 7 * 86_400.0

EMA_HALF_LIFE_BARS = 3

# ---------------------------------------------------------------------------
# Feature families
# ---------------------------------------------------------------------------

FAMILY_CALENDAR_JALALI = "CALENDAR_JALALI"
FAMILY_INTRADAY_TIME = "INTRADAY_TIME"
FAMILY_WEEKDAY_CLOSURE = "WEEKDAY_CLOSURE"
FAMILY_FX_TETHER_DYNAMICS = "FX_TETHER_DYNAMICS"
FAMILY_GLOBAL_GOLD_DYNAMICS = "GLOBAL_GOLD_DYNAMICS"
FAMILY_ORDER_FLOW_MICROSTRUCTURE = "ORDER_FLOW_MICROSTRUCTURE"
FAMILY_REGIME_AND_CARRY_PRESSURE = "REGIME_AND_CARRY_PRESSURE"
FAMILY_CAUSAL_AUTOREGRESSIVE_STATE = "CAUSAL_AUTOREGRESSIVE_STATE"
FAMILY_MICRO_PULSE_AND_IGNITION = "MICRO_PULSE_AND_IGNITION"
FAMILY_ADAPTIVE_ROTATING_MOTIF_SCORES = "ADAPTIVE_ROTATING_MOTIF_SCORES"
FAMILY_MULTI_SCALE_HORIZON_STATE = "MULTI_SCALE_HORIZON_STATE"

FEATURE_FAMILIES: tuple[str, ...] = (
    FAMILY_CALENDAR_JALALI,
    FAMILY_INTRADAY_TIME,
    FAMILY_WEEKDAY_CLOSURE,
    FAMILY_FX_TETHER_DYNAMICS,
    FAMILY_GLOBAL_GOLD_DYNAMICS,
    FAMILY_ORDER_FLOW_MICROSTRUCTURE,
    FAMILY_REGIME_AND_CARRY_PRESSURE,
    FAMILY_CAUSAL_AUTOREGRESSIVE_STATE,
    FAMILY_MICRO_PULSE_AND_IGNITION,
    FAMILY_ADAPTIVE_ROTATING_MOTIF_SCORES,
    FAMILY_MULTI_SCALE_HORIZON_STATE,
)

# Families 8-11 are lagged *channel state*: legal only because every input is
# known at or before ``t - bar_seconds``.  Families 1-7 stay the pure structural
# set used by Model A, so ``STRUCTURAL_FEATURE_NAMES`` is byte-identical to v1.
AUTOREGRESSIVE_FAMILIES: tuple[str, ...] = (
    FAMILY_CAUSAL_AUTOREGRESSIVE_STATE,
    FAMILY_MICRO_PULSE_AND_IGNITION,
    FAMILY_ADAPTIVE_ROTATING_MOTIF_SCORES,
    FAMILY_MULTI_SCALE_HORIZON_STATE,
)

STRUCTURAL_FAMILIES: tuple[str, ...] = tuple(
    family for family in FEATURE_FAMILIES if family not in AUTOREGRESSIVE_FAMILIES
)

CALENDAR_JALALI_FEATURES: tuple[str, ...] = (
    "jalali_day_of_month",
    "jalali_days_to_month_end",
    "is_jalali_month_start_5d",
    "is_jalali_month_end_5d",
    "jalali_dom_sin",
    "jalali_dom_cos",
    "jalali_day_of_year",
    "jalali_doy_sin",
    "jalali_doy_cos",
    "gregorian_day_of_month",
)

# Monotonic calendar-timestamp features.  They are only meaningful once the
# archive spans at least one full solar year; on shorter coverage a tree can
# memorise the timestamp instead of learning a repeatable factor.  Research
# drivers drop these names when coverage is short, in fit *and* serve alike.
DAY_OF_YEAR_FEATURES: tuple[str, ...] = (
    "jalali_day_of_year",
    "jalali_doy_sin",
    "jalali_doy_cos",
)

INTRADAY_TIME_FEATURES: tuple[str, ...] = (
    "tehran_hour_float",
    "tehran_tod_sin1",
    "tehran_tod_cos1",
    "tehran_tod_sin2",
    "tehran_tod_cos2",
    "is_tehran_open_session",
    "is_tehran_bazaar_peak",
    "is_banking_settlement_cutoff",
    "is_ny_london_overlap",
    "is_tehran_night_session",
)

WEEKDAY_CLOSURE_FEATURES: tuple[str, ...] = (
    "iran_weekday",
    "is_saturday",
    "is_sunday",
    "is_thursday",
    "is_friday",
    "is_xau_weekend_closed",
    "is_herat_off_hours",
)

FX_TETHER_DYNAMICS_FEATURES: tuple[str, ...] = (
    "usdt_herat_spread_bps",
    "usdt_herat_spread_chg_60m_bps",
    "herat_ret_15m_bps",
    "herat_ret_60m_bps",
    "herat_ret_240m_bps",
    "herat_ret_1440m_bps",
    "herat_up_shock_60m_bps",
    "herat_down_shock_60m_bps",
    "usdt_ret_15m_bps",
    "usdt_ret_60m_bps",
    "herat_vol_60m_bps",
    "herat_tomorrow_today_carry_bps",
    "herat_staleness_log_sec",
)

GLOBAL_GOLD_DYNAMICS_FEATURES: tuple[str, ...] = (
    "xau_ret_15m_bps",
    "xau_ret_60m_bps",
    "xau_ret_240m_bps",
    "xau_ret_1440m_bps",
    "xau_up_shock_60m_bps",
    "xau_down_shock_60m_bps",
    "xau_vol_60m_bps",
    "paxg_xau_spread_bps",
    "parity_ret_15m_bps",
    "parity_ret_60m_bps",
    "parity_ret_1440m_bps",
    "xau_staleness_log_sec",
)

ORDER_FLOW_MICROSTRUCTURE_FEATURES: tuple[str, ...] = (
    "ofi_count_15m",
    "ofi_count_60m",
    "ofi_qty_15m",
    "ofi_qty_60m",
    "offer_intensity_15m",
    "offer_burst_ratio_15m_vs_240m",
    "mean_lot_qty_60m",
    "large_lot_share_60m",
)

REGIME_AND_CARRY_PRESSURE_FEATURES: tuple[str, ...] = (
    "deferred_offer_share_60m",
    "conditional_offer_share_60m",
    "physical_share_60m",
    "reverse_share_60m",
    "swim_share_60m",
    "today_settlement_share_60m",
    "reverse_bid_ask_spread_60m_bps",
    "coin_imam_bubble_bps",
    "union_to_parity_bps",
)

CAUSAL_AUTOREGRESSIVE_STATE_FEATURES: tuple[str, ...] = (
    "basis_lag_5m_bps",
    "basis_lag_15m_bps",
    "basis_lag_60m_bps",
    "basis_lag_240m_bps",
    "basis_lag_1440m_bps",
    "basis_ewma_60m_bps",
    "basis_vol_60m_bps",
    "lagged_today_tmr_carry_bps",
)

# Family 9: covert micro-pulse / silent-ignition microstructure.  Every input
# offer satisfies ``effective_known_epoch <= t - bar_seconds``.
MICRO_PULSE_AND_IGNITION_FEATURES: tuple[str, ...] = (
    "lot2_share_15m",
    "lot3_share_15m",
    "lot3_buy_minus_sell_15m",
    "odd_10k_ending_share_15m",
    "rare_5k_ending_count_15m",
    "high_digit_80_90k_sell_count_15m",
    "mid_digit_30_60k_buy_count_15m",
    "whale_physical_today_buy_lot3_60m",
    "reverse_buy_lot23_count_15m",
    "swim_sell_lot23_count_15m",
    "contrarian_normal_sell_lot3_15m",
    "rapid_burst_lt2s_share_15m",
    "identical_motif_streak_max_15m",
    "crossed_book_count_15m",
    "unexplained_channel_ignition_15m_bps",
    "swim_minus_normal_spread_60m_bps",
    "physical_tmr_minus_normal_60m_bps",
    "normal_tmr_minus_today_60m_bps",
    "odd_gram_code_count_60m",
)

# Family 10: strictly causal rolling Empirical-Bayes motif ledger.  A bucket
# outcome only enters the ledger once ``u + horizon <= t - bar_seconds``.
ADAPTIVE_ROTATING_MOTIF_SCORES_FEATURES: tuple[str, ...] = (
    "adaptive_pulse_2d_15m_bps",
    "adaptive_pulse_7d_15m_bps",
    "adaptive_pulse_21d_15m_bps",
    "adaptive_pulse_7d_2h_bps",
    "adaptive_pairgram_pulse_7d_bps",
    "adaptive_top_bull_intensity_15m",
    "adaptive_top_bear_intensity_15m",
    "adaptive_regime_churn_2d_vs_21d",
    "adaptive_pulse_periodic_7d_bps",
    "adaptive_matured_motif_count",
)

# Family 11: multi-scale (2h / 1d / 7d) causal horizon state.
MULTI_SCALE_HORIZON_STATE_FEATURES: tuple[str, ...] = (
    "basis_zscore_7d",
    "herat_ret_3d_bps",
    "herat_ret_7d_bps",
    "xau_ret_3d_bps",
    "xau_ret_7d_bps",
    "usdt_ret_3d_bps",
    "usdt_ret_7d_bps",
    "usdt_herat_spread_zscore_7d",
    "cum_ofi_qty_24h",
    "cum_lot3_imbalance_24h",
    "cum_adaptive_pulse_24h",
)

AUTOREGRESSIVE_FEATURE_NAMES: tuple[str, ...] = (
    CAUSAL_AUTOREGRESSIVE_STATE_FEATURES
    + MICRO_PULSE_AND_IGNITION_FEATURES
    + ADAPTIVE_ROTATING_MOTIF_SCORES_FEATURES
    + MULTI_SCALE_HORIZON_STATE_FEATURES
)

# Pure exogenous structural features for Model A (excludes ``union_to_parity_bps``
# because Gold Union quotes melted gold itself, and excludes monotonic
# ``jalali_day_of_year`` / ``jalali_doy_*`` when history < 1 full solar year so
# trees cannot memorize calendar timestamps instead of repeatable factors).
EXOGENOUS_CALENDAR_FEATURES: tuple[str, ...] = (
    "jalali_day_of_month",
    "jalali_days_to_month_end",
    "is_jalali_month_start_5d",
    "is_jalali_month_end_5d",
    "jalali_dom_sin",
    "jalali_dom_cos",
    "gregorian_day_of_month",
)

EXOGENOUS_REGIME_FEATURES: tuple[str, ...] = tuple(
    name for name in REGIME_AND_CARRY_PRESSURE_FEATURES if name != "union_to_parity_bps"
)

EXOGENOUS_STRUCTURAL_FEATURE_NAMES: tuple[str, ...] = (
    EXOGENOUS_CALENDAR_FEATURES
    + INTRADAY_TIME_FEATURES
    + WEEKDAY_CLOSURE_FEATURES
    + FX_TETHER_DYNAMICS_FEATURES
    + GLOBAL_GOLD_DYNAMICS_FEATURES
    + ORDER_FLOW_MICROSTRUCTURE_FEATURES
    + EXOGENOUS_REGIME_FEATURES
)

STRUCTURAL_FEATURE_NAMES: tuple[str, ...] = (
    CALENDAR_JALALI_FEATURES
    + INTRADAY_TIME_FEATURES
    + WEEKDAY_CLOSURE_FEATURES
    + FX_TETHER_DYNAMICS_FEATURES
    + GLOBAL_GOLD_DYNAMICS_FEATURES
    + ORDER_FLOW_MICROSTRUCTURE_FEATURES
    + REGIME_AND_CARRY_PRESSURE_FEATURES
)

FULL_FEATURE_NAMES: tuple[str, ...] = (
    STRUCTURAL_FEATURE_NAMES + AUTOREGRESSIVE_FEATURE_NAMES
)

FEATURE_FAMILY_MAP: dict[str, str] = {
    **{name: FAMILY_CALENDAR_JALALI for name in CALENDAR_JALALI_FEATURES},
    **{name: FAMILY_INTRADAY_TIME for name in INTRADAY_TIME_FEATURES},
    **{name: FAMILY_WEEKDAY_CLOSURE for name in WEEKDAY_CLOSURE_FEATURES},
    **{name: FAMILY_FX_TETHER_DYNAMICS for name in FX_TETHER_DYNAMICS_FEATURES},
    **{name: FAMILY_GLOBAL_GOLD_DYNAMICS for name in GLOBAL_GOLD_DYNAMICS_FEATURES},
    **{
        name: FAMILY_ORDER_FLOW_MICROSTRUCTURE
        for name in ORDER_FLOW_MICROSTRUCTURE_FEATURES
    },
    **{
        name: FAMILY_REGIME_AND_CARRY_PRESSURE
        for name in REGIME_AND_CARRY_PRESSURE_FEATURES
    },
    **{
        name: FAMILY_CAUSAL_AUTOREGRESSIVE_STATE
        for name in CAUSAL_AUTOREGRESSIVE_STATE_FEATURES
    },
    **{
        name: FAMILY_MICRO_PULSE_AND_IGNITION
        for name in MICRO_PULSE_AND_IGNITION_FEATURES
    },
    **{
        name: FAMILY_ADAPTIVE_ROTATING_MOTIF_SCORES
        for name in ADAPTIVE_ROTATING_MOTIF_SCORES_FEATURES
    },
    **{
        name: FAMILY_MULTI_SCALE_HORIZON_STATE
        for name in MULTI_SCALE_HORIZON_STATE_FEATURES
    },
}

FAMILY_FEATURE_NAMES: dict[str, tuple[str, ...]] = {
    FAMILY_CALENDAR_JALALI: CALENDAR_JALALI_FEATURES,
    FAMILY_INTRADAY_TIME: INTRADAY_TIME_FEATURES,
    FAMILY_WEEKDAY_CLOSURE: WEEKDAY_CLOSURE_FEATURES,
    FAMILY_FX_TETHER_DYNAMICS: FX_TETHER_DYNAMICS_FEATURES,
    FAMILY_GLOBAL_GOLD_DYNAMICS: GLOBAL_GOLD_DYNAMICS_FEATURES,
    FAMILY_ORDER_FLOW_MICROSTRUCTURE: ORDER_FLOW_MICROSTRUCTURE_FEATURES,
    FAMILY_REGIME_AND_CARRY_PRESSURE: REGIME_AND_CARRY_PRESSURE_FEATURES,
    FAMILY_CAUSAL_AUTOREGRESSIVE_STATE: CAUSAL_AUTOREGRESSIVE_STATE_FEATURES,
    FAMILY_MICRO_PULSE_AND_IGNITION: MICRO_PULSE_AND_IGNITION_FEATURES,
    FAMILY_ADAPTIVE_ROTATING_MOTIF_SCORES: ADAPTIVE_ROTATING_MOTIF_SCORES_FEATURES,
    FAMILY_MULTI_SCALE_HORIZON_STATE: MULTI_SCALE_HORIZON_STATE_FEATURES,
}

IRANIAN_WEEKDAY_LABELS: tuple[str, ...] = (
    "شنبه",
    "یکشنبه",
    "دوشنبه",
    "سه‌شنبه",
    "چهارشنبه",
    "پنجشنبه",
    "جمعه",
)

JALALI_MONTH_LABELS: tuple[str, ...] = (
    "فروردین",
    "اردیبهشت",
    "خرداد",
    "تیر",
    "مرداد",
    "شهریور",
    "مهر",
    "آبان",
    "آذر",
    "دی",
    "بهمن",
    "اسفند",
)

JALALI_MONTH_POSITION_BUCKETS: tuple[tuple[str, int, int], ...] = (
    ("days 1-5", 1, 5),
    ("days 6-10", 6, 10),
    ("days 11-15", 11, 15),
    ("days 16-20", 16, 20),
    ("days 21-25", 21, 25),
    ("days 26-31", 26, 31),
)

EXTERNAL_SERIES: tuple[str, ...] = (
    "XAUUSD",
    "PAXG",
    "HERAT_TOMORROW",
    "HERAT_TODAY",
    "USDT_TOMAN",
    "GOLD_UNION",
    "COIN_IMAM_TOMAN",
)

TARGET_TRADE_FORM = "PAPER_NORMAL"
TARGET_SETTLEMENT = "TOMORROW"

# ---------------------------------------------------------------------------
# V2 multi-horizon / submarket contracts
# ---------------------------------------------------------------------------

# ``(name, horizon_seconds, tolerance_seconds)``.  The forward bar is the
# nearest *active* bar to ``t + horizon`` inside the tolerance band; it is only
# ever read after the fact and never feeds a feature.
FORWARD_HORIZONS: tuple[tuple[str, int, int], ...] = (
    ("15m", 900, 300),
    ("2h", 7_200, 900),
    ("1d", 86_400, 14_400),
    ("7d", 604_800, 43_200),
)

SUBMARKET_KEYS: tuple[str, ...] = (
    "PAPER_NORMAL_TODAY",
    "PHYSICAL_TODAY",
    "PHYSICAL_TOMORROW",
    "PAPER_SWIM_TOMORROW",
    "PAPER_REVERSE_TOMORROW_BUY",
    "PAPER_REVERSE_TOMORROW_SELL",
)

# ``(trade_form, settlement, side or None)`` selector per submarket.
SUBMARKET_SELECTORS: dict[str, tuple[str, str, str | None]] = {
    "PAPER_NORMAL_TODAY": ("PAPER_NORMAL", "TODAY", None),
    "PHYSICAL_TODAY": ("PHYSICAL", "TODAY", None),
    "PHYSICAL_TOMORROW": ("PHYSICAL", "TOMORROW", None),
    "PAPER_SWIM_TOMORROW": ("PAPER_SWIM", "TOMORROW", None),
    "PAPER_REVERSE_TOMORROW_BUY": ("PAPER_REVERSE", "TOMORROW", "BUY"),
    "PAPER_REVERSE_TOMORROW_SELL": ("PAPER_REVERSE", "TOMORROW", "SELL"),
}

SUBMARKET_LOOKUP: dict[tuple[str, str, str | None], str] = {
    selector: key for key, selector in SUBMARKET_SELECTORS.items()
}

# Family 10 motif-ledger constants.
# ``0..9`` for ``(price % 100_000) // 10_000`` (00k..90k Toman), ``10`` for rare
# 5,000-Toman / odd endings (``price % 10_000 != 0``), ``11`` when price <= 0.
MOTIF_ENDING_BUCKETS = 12
MOTIF_PAIRGRAM_MAX_GAP_SECONDS = 15.0
MOTIF_SHRINKAGE = 25.0
MOTIF_HALF_LIVES_SECONDS: tuple[float, ...] = (
    2 * 86_400.0,
    7 * 86_400.0,
    21 * 86_400.0,
)
MOTIF_LEDGER_15M_SECONDS = 900
MOTIF_LEDGER_2H_SECONDS = 7_200
MOTIF_PERIODIC_DAYS: tuple[int, ...] = (6, 7, 8)

# Deferred settlement tags emitted by ``private_gold_scrubber`` for
# "یکشنبه" / "پس‌فردا" / "شنبه" style deferred offers.
DEFERRED_SETTLEMENT_TAGS = frozenset(
    {
        "PASFARDA",
        "SATURDAY",
        "SUNDAY",
        "MONDAY",
        "TUESDAY",
        "WEDNESDAY",
        "THURSDAY",
        "FRIDAY",
        "NEXT_WEEK",
    }
)

try:  # pragma: no cover - both branches are supported, neither is asserted.
    from zoneinfo import ZoneInfo

    TEHRAN_TIMEZONE = ZoneInfo("Asia/Tehran")
except Exception:  # noqa: BLE001 - missing tzdata falls back to a fixed offset.
    TEHRAN_TIMEZONE = timezone(timedelta(hours=3, minutes=30))


# ---------------------------------------------------------------------------
# Exact Gregorian <-> Jalali arithmetic (no ``jdatetime`` dependency)
# ---------------------------------------------------------------------------

# Break years of the 33-year Jalali leap cycle (Khayyam arithmetical
# calendar; valid for Jalali years -61 .. 2247, which covers every archived
# observation by centuries).
_JALALI_BREAKS: tuple[int, ...] = (
    -61,
    9,
    38,
    199,
    426,
    686,
    756,
    818,
    1111,
    1181,
    1210,
    1635,
    1701,
    1796,
    1831,
    1866,
    1901,
    1936,
    1971,
    2006,
    2097,
    2196,
    2247,
)

_GREGORIAN_DAYS_BEFORE_MONTH: tuple[int, ...] = (
    0,
    31,
    59,
    90,
    120,
    151,
    181,
    212,
    243,
    273,
    304,
    334,
)


def _tdiv(a: int, b: int) -> int:
    """Integer division truncated toward zero (C semantics)."""

    quotient = abs(a) // abs(b)
    return quotient if (a >= 0) == (b >= 0) else -quotient


def _tmod(a: int, b: int) -> int:
    return a - _tdiv(a, b) * b


def _jalali_cycle(jy: int) -> tuple[int, int]:
    """Return ``(leap_offset, days_from_gregorian_epoch_of_farvardin_1)``."""

    if jy < _JALALI_BREAKS[0] or jy >= _JALALI_BREAKS[-1]:
        raise ValueError(f"jalali year out of supported range: {jy}")
    leap_j = -14
    previous = _JALALI_BREAKS[0]
    jump = 0
    for index in range(1, len(_JALALI_BREAKS)):
        current = _JALALI_BREAKS[index]
        jump = current - previous
        if jy < current:
            break
        leap_j += (jump // 33) * 8 + (jump % 33) // 4
        previous = current
    n = jy - previous
    leap_j += (n // 33) * 8 + ((n % 33) + 3) // 4
    if (jump % 33) == 4 and (jump - n) == 4:
        leap_j += 1
    if (jump - n) < 6:
        n = n - jump + (((jump + 4) // 33) * 33)
    leap = (((n + 1) % 33) - 1) % 4
    if leap == -1:
        leap = 4
    return leap, leap_j

def _gregorian_is_leap(gy: int) -> bool:
    return (gy % 4 == 0 and gy % 100 != 0) or gy % 400 == 0


def gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    """Convert a Gregorian calendar date to its Jalali date."""

    if not 1 <= gm <= 12:
        raise ValueError(f"gregorian month out of range: {gm}")
    if not 1 <= gd <= 31:
        raise ValueError(f"gregorian day out of range: {gd}")
    gy2 = gy - 1600
    gd2 = gd - 1
    g_day_no = (
        365 * gy2
        + (gy2 + 3) // 4
        - (gy2 + 99) // 100
        + (gy2 + 399) // 400
        + _GREGORIAN_DAYS_BEFORE_MONTH[gm - 1]
        + gd2
    )
    if gm > 2 and _gregorian_is_leap(gy):
        g_day_no += 1
    j_day_no = g_day_no - 79
    j_np = j_day_no // 12053
    j_day_no %= 12053
    jy = 979 + 33 * j_np + 4 * (j_day_no // 1461)
    j_day_no %= 1461
    if j_day_no >= 366:
        jy += (j_day_no - 1) // 365
        j_day_no = (j_day_no - 1) % 365
    if j_day_no < 186:
        jm = 1 + j_day_no // 31
        jd = 1 + j_day_no % 31
    else:
        jm = 7 + (j_day_no - 186) // 30
        jd = 1 + (j_day_no - 186) % 30
    return jy, jm, jd


def _gregorian_day_number(gy: int, gm: int, gd: int) -> int:
    """Absolute day number used by the Jalali forward conversion."""

    day = (
        _tdiv((gy + _tdiv(gm - 8, 6) + 100_100) * 1461, 4)
        + _tdiv(153 * _tmod(gm + 9, 12) + 2, 5)
        + gd
        - 34_840_408
    )
    return day - _tdiv(_tdiv(gy + 100_100 + _tdiv(gm - 8, 6), 100) * 3, 4) + 752


def _day_number_to_gregorian(day_number: int) -> tuple[int, int, int]:
    j = 4 * day_number + 1_393_616_31
    j += _tdiv(_tdiv(4 * day_number + 183_187_720, 146_097) * 3, 4) * 4 - 3_908
    i = _tdiv(_tmod(j, 1461), 4) * 5 + 308
    gd = _tdiv(_tmod(i, 153), 5) + 1
    gm = _tmod(_tdiv(i, 153), 12) + 1
    gy = _tdiv(j, 1461) - 100_100 + _tdiv(8 - gm, 6)
    return gy, gm, gd


def jalali_to_gregorian(jy: int, jm: int, jd: int) -> tuple[int, int, int]:
    """Convert a Jalali calendar date to its Gregorian date."""

    if not 1 <= jm <= 12:
        raise ValueError(f"jalali month out of range: {jm}")
    if not 1 <= jd <= jalali_month_length(jy, jm):
        raise ValueError(f"jalali day out of range: {jd}")
    gy = jy + 621
    _, leap_j = _jalali_cycle(jy)
    leap_g = (gy // 4) - ((gy // 100 + 1) * 3) // 4 - 150
    march = 20 + leap_j - leap_g
    day_number = (
        _gregorian_day_number(gy, 3, march)
        + (jm - 1) * 31
        - (jm // 7) * (jm - 7)
        + jd
        - 1
    )
    return _day_number_to_gregorian(day_number)


def jalali_month_length(jy: int, jm: int) -> int:
    """Length of a Jalali month in days (Esfand 29 or 30)."""

    if not 1 <= jm <= 12:
        raise ValueError(f"jalali month out of range: {jm}")
    if jm <= 6:
        return 31
    if jm <= 11:
        return 30
    return 30 if jalali_is_leap(jy) else 29


def jalali_day_of_year(jy: int, jm: int, jd: int) -> int:
    """1-based position of a Jalali date inside its Jalali year."""

    if not 1 <= jd <= jalali_month_length(jy, jm):
        raise ValueError(f"jalali day out of range: {jd}")
    day = jd
    for month in range(1, jm):
        day += jalali_month_length(jy, month)
    return day


def iran_weekday_index(tehran_dt: datetime) -> int:
    """Iranian weekday index: ``شنبه`` = 0 ... ``جمعه`` = 6."""

    return (tehran_dt.weekday() + 2) % 7


def tehran_datetime(epoch: float) -> datetime:
    """Tehran-local timestamp for an epoch second."""

    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).astimezone(
        TEHRAN_TIMEZONE
    )


def utc_datetime(epoch: float) -> datetime:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc)


def effective_known_epoch(occurred_epoch: float, available_epoch: float) -> float:
    """Earliest instant at which a quote may legally influence a feature."""

    return max(float(occurred_epoch), float(available_epoch))


def returns_bps(numerator: float, denominator: float) -> float:
    """Log return in basis points, ``0.0`` when a side is unusable."""

    if not (numerator > 0.0 and denominator > 0.0):
        return 0.0
    return BPS * math.log(numerator / denominator)


def parity_price_toman(xau_eff_usd: float, fx_eff_toman: float) -> float:
    """Toman price of one 17-carat Mesghal implied by global gold and FX."""

    if not (xau_eff_usd > 0.0 and fx_eff_toman > 0.0):
        return 0.0
    return (xau_eff_usd * fx_eff_toman) / OUNCE_TO_MESGHAL_705


def bar_end_epoch(epoch: float, bar_seconds: int = DEFAULT_BAR_SECONDS) -> int:
    """Right edge of the bar that covers ``epoch`` (``(t - step, t]``)."""

    step = int(bar_seconds)
    return (int(float(epoch)) // step + 1) * step



def jalali_leap_offset(jy: int) -> int:
    """Leap-cycle offset of a Jalali year (``0`` means the year is leap)."""

    return _jalali_cycle(jy)[0]


def jalali_is_leap(jy: int) -> bool:
    return _jalali_cycle(jy)[0] == 0



# ---------------------------------------------------------------------------
# Compact input / output structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ScrubbedOfferTick:
    """One scrubbed private-channel offer, in compact causal form.

    ``fact_id`` and every raw text field are intentionally absent: the model
    only ever needs the point-in-time price and the privacy-minimized
    classification produced by ``private_gold_scrubber``.
    """

    occurred_epoch: float
    available_epoch: float
    trade_form: str
    settlement: str
    side: str
    clean_price_toman: int | None
    quantity: float = 0.0
    scrub_status: str = "CLEAN"
    is_ml_spot_eligible: bool = False
    deferred_day_tag: str | None = None
    # Optional gram weight parsed from the (already scrubbed) description tail.
    # ``odd_gram`` means ``gram_weight_note % 100 != 0``; the default keeps every
    # v1 construction site byte-identical.
    gram_weight_note: int | None = None

    @property
    def effective_known_epoch(self) -> float:
        return effective_known_epoch(self.occurred_epoch, self.available_epoch)


@dataclass(frozen=True, slots=True)
class ExternalQuoteTick:
    """One external macro quote (``XAUUSD``, ``PAXG``, Herat, USDT, ...)."""

    occurred_epoch: float
    available_epoch: float
    series: str
    price: float

    @property
    def effective_known_epoch(self) -> float:
        return effective_known_epoch(self.occurred_epoch, self.available_epoch)


TARGET_COLUMN_NAMES: tuple[str, ...] = (
    "bar_end_epoch",
    "bar_price_toman",
    "parity_price_toman",
    "xau_eff_usd",
    "fx_eff_toman",
    "target_basis_bps",
    "target_basis_toman",
    "target_fwd_basis_change_15m_bps",
    "eligible_offer_count",
)


@dataclass(frozen=True, slots=True)
class CausalBarDataset:
    """Emitted 5-minute bars with targets and the complete feature matrix."""

    bar_seconds: int
    bar_end_epoch: tuple[int, ...]
    bar_price_toman: tuple[float, ...]
    parity_price_toman: tuple[float, ...]
    xau_eff_usd: tuple[float, ...]
    fx_eff_toman: tuple[float, ...]
    target_basis_bps: tuple[float, ...]
    target_basis_toman: tuple[float, ...]
    target_fwd_basis_change_15m_bps: tuple[float, ...]
    eligible_offer_count: tuple[int, ...]
    features: Mapping[str, tuple[float, ...]]
    # V2 forward targets keyed by ``("15m", "2h", "1d", "7d")``.  Defaulted so
    # every v1 caller keeps working untouched.
    forward_basis_change_bps: Mapping[str, tuple[float, ...]] = field(
        default_factory=dict
    )
    forward_price_return_bps: Mapping[str, tuple[float, ...]] = field(
        default_factory=dict
    )
    submarket_spread_bps: Mapping[str, tuple[float, ...]] = field(
        default_factory=dict
    )

    def __len__(self) -> int:
        return len(self.bar_end_epoch)

    @property
    def bar_count(self) -> int:
        return len(self.bar_end_epoch)

    def feature(self, name: str) -> tuple[float, ...]:
        try:
            return self.features[name]
        except KeyError as exc:  # pragma: no cover - defensive
            raise KeyError(f"unknown feature: {name}") from exc

    def feature_matrix(self, names: Sequence[str]) -> list[list[float]]:
        """Row-major matrix ``[bars][names]`` without requiring numpy."""

        columns = [self.feature(name) for name in names]
        return [list(row) for row in zip(*columns)]

    def target(self, name: str) -> tuple[Any, ...]:
        if name not in TARGET_COLUMN_NAMES:
            raise KeyError(f"unknown target column: {name}")
        return tuple(getattr(self, name))

    def forward_basis_change(self, horizon: str) -> tuple[float, ...]:
        """Forward basis-change labels for one V2 horizon (or empty)."""

        return tuple(self.forward_basis_change_bps.get(horizon, ()))

    def forward_price_return(self, horizon: str) -> tuple[float, ...]:
        """Forward log price-return labels (bps) for one V2 horizon."""

        return tuple(self.forward_price_return_bps.get(horizon, ()))

    def submarket_spread(self, key: str) -> tuple[float, ...]:
        """Concurrent submarket spread labels (bps) for one submarket key."""

        return tuple(self.submarket_spread_bps.get(key, ()))

    def finite_forward_labels(self) -> tuple[float, ...]:
        return tuple(
            value if math.isfinite(value) else float("nan")
            for value in self.target_fwd_basis_change_15m_bps
        )


def empty_bar_dataset(bar_seconds: int = DEFAULT_BAR_SECONDS) -> CausalBarDataset:
    """A zero-row dataset, used when the archive slice has no eligible bar."""

    return CausalBarDataset(
        bar_seconds=int(bar_seconds),
        bar_end_epoch=(),
        bar_price_toman=(),
        parity_price_toman=(),
        xau_eff_usd=(),
        fx_eff_toman=(),
        target_basis_bps=(),
        target_basis_toman=(),
        target_fwd_basis_change_15m_bps=(),
        eligible_offer_count=(),
        features={name: () for name in FULL_FEATURE_NAMES},
        forward_basis_change_bps={name: () for name, _, _ in FORWARD_HORIZONS},
        forward_price_return_bps={name: () for name, _, _ in FORWARD_HORIZONS},
        submarket_spread_bps={key: () for key in SUBMARKET_KEYS},
    )



# ---------------------------------------------------------------------------
# Incremental window aggregation
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _FlowAgg:
    """Order-flow totals for one bucket or one sliding window."""

    count: float = 0.0
    buy_count: float = 0.0
    sell_count: float = 0.0
    qty_sum: float = 0.0
    buy_qty: float = 0.0
    sell_qty: float = 0.0

    def add_offer(self, *, is_buy: bool, is_sell: bool, quantity: float) -> None:
        self.count += 1.0
        self.qty_sum += quantity
        if is_buy:
            self.buy_count += 1.0
            self.buy_qty += quantity
        elif is_sell:
            self.sell_count += 1.0
            self.sell_qty += quantity

    def add_other(self, other: "_FlowAgg") -> None:
        self.count += other.count
        self.buy_count += other.buy_count
        self.sell_count += other.sell_count
        self.qty_sum += other.qty_sum
        self.buy_qty += other.buy_qty
        self.sell_qty += other.sell_qty

    def subtract_other(self, other: "_FlowAgg") -> None:
        self.count -= other.count
        self.buy_count -= other.buy_count
        self.sell_count -= other.sell_count
        self.qty_sum -= other.qty_sum
        self.buy_qty -= other.buy_qty
        self.sell_qty -= other.sell_qty


@dataclass(slots=True)
class _RegimeAgg(_FlowAgg):
    """Order flow plus the carry/regime classification counters."""

    large_lot_count: float = 0.0
    deferred_count: float = 0.0
    conditional_count: float = 0.0
    physical_count: float = 0.0
    reverse_count: float = 0.0
    swim_count: float = 0.0
    today_count: float = 0.0
    reverse_buy_price_sum: float = 0.0
    reverse_buy_n: float = 0.0
    reverse_sell_price_sum: float = 0.0
    reverse_sell_n: float = 0.0

    def add_regime(
        self,
        *,
        is_large_lot: bool,
        is_deferred: bool,
        is_conditional: bool,
        is_physical: bool,
        is_reverse: bool,
        is_swim: bool,
        is_today: bool,
        reverse_price: float,
        is_buy: bool,
        is_sell: bool,
    ) -> None:
        self.large_lot_count += 1.0 if is_large_lot else 0.0
        self.deferred_count += 1.0 if is_deferred else 0.0
        self.conditional_count += 1.0 if is_conditional else 0.0
        self.physical_count += 1.0 if is_physical else 0.0
        self.reverse_count += 1.0 if is_reverse else 0.0
        self.swim_count += 1.0 if is_swim else 0.0
        self.today_count += 1.0 if is_today else 0.0
        if is_reverse and reverse_price > 0.0:
            if is_buy:
                self.reverse_buy_price_sum += reverse_price
                self.reverse_buy_n += 1.0
            elif is_sell:
                self.reverse_sell_price_sum += reverse_price
                self.reverse_sell_n += 1.0

    def add_other_regime(self, other: "_RegimeAgg") -> None:
        self.large_lot_count += other.large_lot_count
        self.deferred_count += other.deferred_count
        self.conditional_count += other.conditional_count
        self.physical_count += other.physical_count
        self.reverse_count += other.reverse_count
        self.swim_count += other.swim_count
        self.today_count += other.today_count
        self.reverse_buy_price_sum += other.reverse_buy_price_sum
        self.reverse_buy_n += other.reverse_buy_n
        self.reverse_sell_price_sum += other.reverse_sell_price_sum
        self.reverse_sell_n += other.reverse_sell_n
    def subtract_other_regime(self, other: "_RegimeAgg") -> None:
        self.large_lot_count -= other.large_lot_count
        self.deferred_count -= other.deferred_count
        self.conditional_count -= other.conditional_count
        self.physical_count -= other.physical_count
        self.reverse_count -= other.reverse_count
        self.swim_count -= other.swim_count
        self.today_count -= other.today_count
        self.reverse_buy_price_sum -= other.reverse_buy_price_sum
        self.reverse_buy_n -= other.reverse_buy_n
        self.reverse_sell_price_sum -= other.reverse_sell_price_sum
        self.reverse_sell_n -= other.reverse_sell_n




# ---------------------------------------------------------------------------
# Family 9/10/11 support: micro counters, rolling stats, motif ledger
# ---------------------------------------------------------------------------

_MICRO_FIELD_NAMES: tuple[str, ...] = (
    "lot2",
    "lot3",
    "lot3_buy",
    "lot3_sell",
    "odd_50k",
    "rare_5k",
    "high_digit_sell",
    "mid_digit_buy",
    "physical_today_buy_lot3",
    "reverse_buy_lot23",
    "swim_sell_lot23",
    "normal_sell_lot3",
    "odd_gram",
    "normal_tmr_sum",
    "normal_tmr_n",
    "normal_today_sum",
    "normal_today_n",
    "physical_tmr_sum",
    "physical_tmr_n",
    "physical_today_sum",
    "physical_today_n",
    "swim_tmr_sum",
    "swim_tmr_n",
    "reverse_tmr_buy_sum",
    "reverse_tmr_buy_n",
    "reverse_tmr_sell_sum",
    "reverse_tmr_sell_n",
)


@dataclass(slots=True)
class _MicroAgg:
    """Lot / price-ending / submarket counters for one bucket or window."""

    lot2: float = 0.0
    lot3: float = 0.0
    lot3_buy: float = 0.0
    lot3_sell: float = 0.0
    odd_50k: float = 0.0
    rare_5k: float = 0.0
    high_digit_sell: float = 0.0
    mid_digit_buy: float = 0.0
    physical_today_buy_lot3: float = 0.0
    reverse_buy_lot23: float = 0.0
    swim_sell_lot23: float = 0.0
    normal_sell_lot3: float = 0.0
    odd_gram: float = 0.0
    normal_tmr_sum: float = 0.0
    normal_tmr_n: float = 0.0
    normal_today_sum: float = 0.0
    normal_today_n: float = 0.0
    physical_tmr_sum: float = 0.0
    physical_tmr_n: float = 0.0
    physical_today_sum: float = 0.0
    physical_today_n: float = 0.0
    swim_tmr_sum: float = 0.0
    swim_tmr_n: float = 0.0
    reverse_tmr_buy_sum: float = 0.0
    reverse_tmr_buy_n: float = 0.0
    reverse_tmr_sell_sum: float = 0.0
    reverse_tmr_sell_n: float = 0.0

    def add_offer(
        self,
        *,
        price: float,
        quantity: float,
        side: str,
        trade_form: str,
        settlement: str,
        gram_weight_note: int | None,
        is_spot_clean: bool = True,
    ) -> None:
        if price > 0.0:
            price_int = int(round(price))
            rem100k = price_int % 100_000
            rem10k = price_int % 10_000
            ending10k = rem100k // 10_000
            if rem100k not in (0, 50_000):
                self.odd_50k += 1.0
            if rem10k == 5_000:
                self.rare_5k += 1.0
            if side == "SELL" and rem10k == 0 and ending10k in (8, 9):
                self.high_digit_sell += 1.0
            if side == "BUY" and rem10k == 0 and ending10k in (3, 6):
                self.mid_digit_buy += 1.0
            if is_spot_clean:
                if trade_form == "PAPER_NORMAL" and settlement == "TOMORROW":
                    self.normal_tmr_sum += price
                    self.normal_tmr_n += 1.0
                elif trade_form == "PAPER_NORMAL" and settlement == "TODAY":
                    self.normal_today_sum += price
                    self.normal_today_n += 1.0
                elif trade_form == "PHYSICAL" and settlement == "TOMORROW":
                    self.physical_tmr_sum += price
                    self.physical_tmr_n += 1.0
                elif trade_form == "PHYSICAL" and settlement == "TODAY":
                    self.physical_today_sum += price
                    self.physical_today_n += 1.0
                elif trade_form == "PAPER_SWIM" and settlement == "TOMORROW":
                    self.swim_tmr_sum += price
                    self.swim_tmr_n += 1.0
                elif trade_form == "PAPER_REVERSE" and settlement == "TOMORROW":
                    if side == "BUY":
                        self.reverse_tmr_buy_sum += price
                        self.reverse_tmr_buy_n += 1.0
                    elif side == "SELL":
                        self.reverse_tmr_sell_sum += price
                        self.reverse_tmr_sell_n += 1.0
        if quantity > 0.0:
            lot = int(quantity + 0.5)
            if lot == 2:
                self.lot2 += 1.0
            elif lot == 3:
                self.lot3 += 1.0
                if side == "BUY":
                    self.lot3_buy += 1.0
                elif side == "SELL":
                    self.lot3_sell += 1.0
            if lot in (2, 3):
                if trade_form == "PAPER_REVERSE" and side == "BUY":
                    self.reverse_buy_lot23 += 1.0
                elif trade_form == "PAPER_SWIM" and side == "SELL":
                    self.swim_sell_lot23 += 1.0
            if lot == 3:
                if trade_form == "PHYSICAL" and settlement == "TODAY" and side == "BUY":
                    self.physical_today_buy_lot3 += 1.0
                elif trade_form == "PAPER_NORMAL" and side == "SELL":
                    self.normal_sell_lot3 += 1.0
        if gram_weight_note is not None and int(gram_weight_note) % 100 != 0:
            self.odd_gram += 1.0

    def add_other(self, other: "_MicroAgg") -> None:
        for name in _MICRO_FIELD_NAMES:
            setattr(self, name, getattr(self, name) + getattr(other, name))

    def subtract_other(self, other: "_MicroAgg") -> None:
        for name in _MICRO_FIELD_NAMES:
            setattr(self, name, getattr(self, name) - getattr(other, name))


def _mean_price(total: float, count: float) -> float:
    return total / count if count > 0.0 else 0.0


def _clamped_lot(quantity: float) -> int:
    """Discrete lot in ``0..3``: the private channel only ever posts 1/2/3."""

    if quantity <= 0.0:
        return 0
    lot = int(quantity + 0.5)
    if lot < 1:
        return 1
    return lot if lot <= 3 else 3


def price_ending_bucket(price: float) -> int:
    """Toman 10k ending bucket ``0..9`` (00k..90k), ``10`` for odd 5k, ``11`` unknown."""

    if price <= 0.0:
        return MOTIF_ENDING_BUCKETS - 1
    price_int = int(round(price))
    if (price_int % 10_000) != 0:
        return 10
    return (price_int % 100_000) // 10_000


_ending_bucket = price_ending_bucket


def _motif_key(
    trade_form: str, settlement: str, side: str, quantity: float, price: float
) -> tuple:
    """Discrete, privacy-minimized motif identity ``(form, settlement, side, lot, ending)``."""

    return (
        trade_form,
        settlement,
        side,
        _clamped_lot(quantity),
        _ending_bucket(price),
    )


@dataclass(slots=True)
class _RollingWindow:
    """Fixed-length causal rolling mean/stdev with O(1) updates."""

    limit: int
    values: deque = field(default_factory=deque)
    total: float = 0.0
    squared: float = 0.0

    def append(self, value: float) -> None:
        self.values.append(value)
        self.total += value
        self.squared += value * value
        while len(self.values) > self.limit:
            old = self.values.popleft()
            self.total -= old
            self.squared -= old * old

    def mean(self) -> float:
        count = len(self.values)
        return self.total / count if count else 0.0

    def stdev(self) -> float:
        count = len(self.values)
        if count < 2:
            return 0.0
        mean = self.total / count
        variance = self.squared / count - mean * mean
        return math.sqrt(variance) if variance > 0.0 else 0.0

    def zscore(self) -> float:
        if not self.values:
            return 0.0
        stdev = self.stdev()
        if stdev <= 1e-9:
            return 0.0
        return (self.values[-1] - self.mean()) / stdev


@dataclass(slots=True)
class _DecayedSum:
    """Lazily decayed exponential sum for one (motif, half-life) cell."""

    last_epoch: float = 0.0
    weight: float = 0.0
    weighted_return: float = 0.0


class _MotifLedger:
    """Strictly causal rolling Empirical-Bayes motif ledger.

    A bucket ``b`` ending at ``u`` contributes its ``15m`` (``2h``) outcome only
    when ``u + horizon <= t - bar_seconds``, i.e. strictly before the current
    bar ``(t - bar_seconds, t]`` opens.  Nothing here is written after that
    point, so the emitted scores are bit-for-bit independent of any offer,
    price, or quote at or after ``t - bar_seconds``.
    """

    __slots__ = ("_fifteen", "_two_hour", "_daily")

    def __init__(self) -> None:
        self._fifteen: dict[tuple[Any, int], _DecayedSum] = {}
        self._two_hour: dict[tuple[Any, int], _DecayedSum] = {}
        self._daily: dict[Any, dict[int, list[float]]] = {}

    @staticmethod
    def _accumulate(
        table: dict[tuple[Any, int], _DecayedSum],
        motif_counts: Mapping[Any, int],
        outcome_bps: float,
        epoch: float,
    ) -> None:
        if not motif_counts:
            return
        ln2 = math.log(2.0)
        factors: dict[tuple[float, int], float] = {}
        for motif, count in motif_counts.items():
            weight = float(count)
            contribution = weight * outcome_bps
            for index, half_life in enumerate(MOTIF_HALF_LIVES_SECONDS):
                key = (motif, index)
                cell = table.get(key)
                if cell is None:
                    table[key] = _DecayedSum(epoch, weight, contribution)
                    continue
                delta = epoch - cell.last_epoch
                if delta <= 0.0:
                    factor = 1.0
                else:
                    cache_key = (delta, index)
                    factor = factors.get(cache_key)
                    if factor is None:
                        factor = math.exp(-ln2 * delta / half_life)
                        factors[cache_key] = factor
                cell.weight = cell.weight * factor + weight
                cell.weighted_return = cell.weighted_return * factor + contribution
                if epoch > cell.last_epoch:
                    cell.last_epoch = epoch

    def update_15m(
        self, motif_counts: Mapping[Any, int], outcome_bps: float, epoch: float
    ) -> None:
        self._accumulate(self._fifteen, motif_counts, outcome_bps, epoch)

    def update_2h(
        self, motif_counts: Mapping[Any, int], outcome_bps: float, epoch: float
    ) -> None:
        self._accumulate(self._two_hour, motif_counts, outcome_bps, epoch)

    def update_daily(
        self, motif_counts: Mapping[Any, int], raw_return_bps: float, epoch: float
    ) -> None:
        day = int(epoch) // 86_400
        for motif, count in motif_counts.items():
            days = self._daily.get(motif)
            if days is None:
                days = {}
                self._daily[motif] = days
            cell = days.get(day)
            if cell is None:
                days[day] = [float(count), float(count) * raw_return_bps]
            else:
                cell[0] += float(count)
                cell[1] += float(count) * raw_return_bps
        if len(self._daily) > 4_096:  # pragma: no cover - defensive bound
            self._prune_daily(day)

    def _prune_daily(self, day: int) -> None:
        horizon = day - max(MOTIF_PERIODIC_DAYS) - 1
        for motif in list(self._daily):
            days = self._daily[motif]
            for stale in [key for key in days if key < horizon]:
                del days[stale]
            if not days:
                del self._daily[motif]

    def alpha(self, motif: Any, horizon: str, half_life_index: int) -> float:
        table = self._fifteen if horizon == "15m" else self._two_hour
        cell = table.get((motif, half_life_index))
        if cell is None or cell.weight <= 0.0:
            return 0.0
        return cell.weighted_return / (cell.weight + MOTIF_SHRINKAGE)

    def periodic_alpha(self, motif: Any, day: int) -> float:
        days = self._daily.get(motif)
        if not days:
            return 0.0
        weight = 0.0
        weighted_return = 0.0
        for offset in MOTIF_PERIODIC_DAYS:
            cell = days.get(day - offset)
            if cell is not None:
                weight += cell[0]
                weighted_return += cell[1]
        if weight <= 0.0:
            return 0.0
        return weighted_return / (weight + MOTIF_SHRINKAGE)

    def matured_motifs(self) -> int:
        return len({motif for motif, _ in self._fifteen})


# ---------------------------------------------------------------------------
# Causal external quote state with PAXG / USDT bridging
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Snapshot:
    """Causal external state captured at one 5-minute bucket boundary."""

    index: int
    xau_eff: float
    xau_ts: float
    fx_eff: float
    fx_ts: float
    herat: float
    herat_ts: float
    usdt: float
    usdt_ts: float
    paxg: float
    paxg_ts: float
    union_price: float
    coin_imam_price: float
    parity: float
    carry_bps: float
    spread_bps: float
    basis_bps: float | None = None


class _ExternalCausalState:
    """Latest causal external quotes plus their freshness bridges.

    While global ``XAUUSD`` is closed at the weekend, the PAXG/USD proxy keeps
    ticking; the ratio at the last moment both were fresh is the exact,
    scale-preserving bridge.  The same construction carries the Herat dollar
    through its off-hours via ``USDT_TOMAN``.
    """

    __slots__ = (
        "_values",
        "carry_bps",
        "last_fresh_herat",
        "last_fresh_xau",
        "last_paxg_at_fresh_xau",
        "last_usdt_at_fresh_herat",
    )

    def __init__(self) -> None:
        self._values: dict[str, tuple[float, float]] = {}
        self.last_fresh_xau = 0.0
        self.last_paxg_at_fresh_xau = 0.0
        self.last_fresh_herat = 0.0
        self.last_usdt_at_fresh_herat = 0.0
        self.carry_bps = 0.0

    def ingest(self, epoch: float, series: str, price: float) -> None:
        if not math.isfinite(price) or price <= 0.0:
            return
        bounds = EXTERNAL_PRICE_BOUNDS.get(series)
        if bounds is not None and not (bounds[0] <= price <= bounds[1]):
            return
        prev = self._values.get(series)
        if prev is not None and epoch < prev[1]:
            return
        self._values[series] = (price, epoch)
        self._refresh_bridges(epoch)

    def _refresh_bridges(self, now: float) -> None:
        xau = self._values.get("XAUUSD")
        paxg = self._values.get("PAXG")
        if (
            xau is not None
            and paxg is not None
            and now - xau[1] <= XAU_FRESH_SECONDS
            and now - paxg[1] <= PAXG_FRESH_SECONDS
        ):
            self.last_fresh_xau = xau[0]
            self.last_paxg_at_fresh_xau = paxg[0]
        herat, herat_ts = self.herat_primary(now)
        usdt = self._values.get("USDT_TOMAN")
        if (
            herat > 0.0
            and usdt is not None
            and now - herat_ts <= HERAT_FRESH_SECONDS
            and now - usdt[1] <= USDT_FRESH_SECONDS
        ):
            self.last_fresh_herat = herat
            self.last_usdt_at_fresh_herat = usdt[0]

    def latest(self, series: str, cutoff: float) -> tuple[float, float]:
        item = self._values.get(series)
        if item is None or cutoff - item[1] > EXTERNAL_MAX_STALENESS_SECONDS:
            return 0.0, 0.0
        return item[0], item[1]

    def latest_fresh(
        self, series: str, cutoff: float, freshness: float
    ) -> tuple[float, float]:
        item = self._values.get(series)
        if item is None or cutoff - item[1] > freshness:
            return 0.0, 0.0
        return item[0], item[1]

    def herat_primary(self, cutoff: float) -> tuple[float, float]:
        tomorrow = self._values.get("HERAT_TOMORROW")
        if tomorrow is not None and cutoff - tomorrow[1] <= HERAT_FRESH_SECONDS:
            return tomorrow[0], tomorrow[1]
        today = self._values.get("HERAT_TODAY")
        if today is not None and cutoff - today[1] <= HERAT_FRESH_SECONDS:
            return today[0], today[1]
        best_value = 0.0
        best_ts = 0.0
        for series in ("HERAT_TOMORROW", "HERAT_TODAY"):
            item = self._values.get(series)
            if item is None or cutoff - item[1] > EXTERNAL_MAX_STALENESS_SECONDS:
                continue
            if item[1] > best_ts:
                best_value, best_ts = item[0], item[1]
        return best_value, best_ts

    def xau_effective(self, cutoff: float) -> tuple[float, float]:
        xau = self._values.get("XAUUSD")
        if xau is not None and cutoff - xau[1] <= XAU_FRESH_SECONDS:
            return xau[0], xau[1]
        paxg = self._values.get("PAXG")
        if (
            paxg is not None
            and cutoff - paxg[1] <= PAXG_FRESH_SECONDS
            and self.last_fresh_xau > 0.0
            and self.last_paxg_at_fresh_xau > 0.0
        ):
            return (
                self.last_fresh_xau * (paxg[0] / self.last_paxg_at_fresh_xau),
                paxg[1],
            )
        if xau is not None and cutoff - xau[1] <= EXTERNAL_MAX_STALENESS_SECONDS:
            return xau[0], xau[1]
        return 0.0, xau[1] if xau is not None else 0.0

    def fx_effective(self, cutoff: float) -> tuple[float, float]:
        tomorrow = self._values.get("HERAT_TOMORROW")
        if tomorrow is not None and cutoff - tomorrow[1] <= HERAT_FRESH_SECONDS:
            return tomorrow[0], tomorrow[1]
        today = self._values.get("HERAT_TODAY")
        if today is not None and cutoff - today[1] <= HERAT_FRESH_SECONDS:
            carry_factor = math.exp(self.carry_bps / BPS)
            return today[0] * carry_factor, today[1]
        usdt = self._values.get("USDT_TOMAN")
        if (
            usdt is not None
            and cutoff - usdt[1] <= USDT_FRESH_SECONDS
            and self.last_fresh_herat > 0.0
            and self.last_usdt_at_fresh_herat > 0.0
        ):
            return (
                self.last_fresh_herat * (usdt[0] / self.last_usdt_at_fresh_herat),
                usdt[1],
            )
        return self.herat_primary(cutoff)

# ---------------------------------------------------------------------------
# Causal bar builder
# ---------------------------------------------------------------------------

FORWARD_LABEL_SECONDS = 900


class _CausalBarBuilder:
    """Single monotone pass that turns raw ticks into causal 5m bars."""

    def __init__(
        self,
        offers: Sequence[ScrubbedOfferTick],
        external_quotes: Sequence[ExternalQuoteTick],
        bar_seconds: int,
        require_min_offers: int,
        observed_bubble_marks: Mapping[int, tuple[ExternalQuoteTick | None, ExternalQuoteTick | None]] | None = None,
    ) -> None:
        step = int(bar_seconds)
        if step <= 0:
            raise ValueError("bar_seconds must be positive")
        self.step = step
        self.require_min_offers = max(1, int(require_min_offers))
        self._observed_bubble_marks = observed_bubble_marks
        # Inclusive bucket-end windows: ``[t - span, t - step]``.
        self._window_15 = max(1, 1_200 // step)
        self._window_60 = max(1, 3_900 // step)
        self._window_240 = max(1, 14_400 // step)
        self._lag_15 = max(1, 900 // step)
        self._lag_60 = max(1, 3_600 // step)
        self._lag_240 = max(1, 14_400 // step)
        self._lag_1440 = max(1, 86_400 // step)
        self._lag_4320 = max(1, 3 * 86_400 // step)
        self._lag_10080 = max(1, 7 * 86_400 // step)
        self._snapshots: deque[_Snapshot] = deque(
            maxlen=max(
                self._lag_10080 + 4,
                self._lag_1440 + self._window_60 + 4,
            )
        )

        self._rows = [
            (
                float(offer.occurred_epoch),
                float(offer.available_epoch),
                str(offer.trade_form),
                str(offer.settlement),
                str(offer.side),
                None
                if offer.clean_price_toman is None
                else float(offer.clean_price_toman),
                float(offer.quantity or 0.0),
                str(offer.scrub_status),
                bool(offer.is_ml_spot_eligible),
                offer.deferred_day_tag,
                None
                if offer.gram_weight_note is None
                else int(offer.gram_weight_note),
            )
            for offer in offers
        ]
        self._rows.sort(key=itemgetter(0))
        row_count = len(self._rows)
        # Activation order is by ``max(occurred, available)`` so a delayed
        # backfill enters the windows only once it was legally knowable.
        activation_keys = [
            row[0] if row[0] >= row[1] else row[1] for row in self._rows
        ]
        self._activation_order = sorted(
            range(row_count), key=activation_keys.__getitem__
        )
        self._ticks = [
            (
                float(tick.occurred_epoch)
                if float(tick.occurred_epoch) >= float(tick.available_epoch)
                else float(tick.available_epoch),
                str(tick.series),
                float(tick.price),
            )
            for tick in external_quotes
        ]
        self._ticks.sort(key=itemgetter(0))

        self._external = _ExternalCausalState()
        self._flow15 = _FlowAgg()
        self._flow60 = _RegimeAgg()
        self._count240 = 0.0
        self._buckets: dict[int, _RegimeAgg] = {}
        self._added = 0
        self._lo15 = 0
        self._lo60 = 0
        self._lo240 = 0
        self._tick_pointer = 0
        self._activation_pointer = 0
        self._target_pointer = 0
        self._offset_cache: dict[int, int] = {}
        self._local_day_cache: dict[int, tuple[int, int, int, int, int, int, int]] = {}
        self._utc_day_cache: dict[int, int] = {}
        self._recent_key: tuple[int, int] | None = None
        self._recent_cache: list[_Snapshot] = []

        # -- V2 family state (Families 9-11) --------------------------------
        self._micro15 = _MicroAgg()
        self._micro60 = _MicroAgg()
        self._micro_buckets: dict[int, _MicroAgg] = {}
        # Per-bucket, per-offer ``(occurred, price, motif)`` tuples: the raw
        # material for burst/streak/crossed-book and window motif scores.
        self._offer_log: dict[int, list[tuple[float, float, tuple]]] = {}
        self._pending_motifs: dict[int, tuple[dict[tuple, int], dict[tuple, int]]] = {}
        # Causal reference price timeline: bucket index -> mean
        # ``PAPER_NORMAL TOMORROW`` price, appended only when that bucket is
        # complete for every offer known by its own right edge.
        self._price_buckets: list[int] = []
        self._price_values: list[float] = []
        self._ledger = _MotifLedger()
        self._ret15_history: deque[tuple[int, float]] = deque(
            maxlen=max(2, 86_400 // step + 2)
        )
        self._ret120_history: deque[tuple[int, float]] = deque(
            maxlen=max(2, 86_400 // step + 2)
        )
        self._ret15_sum = 0.0
        self._ret120_sum = 0.0
        self._matured_bucket_15 = -1
        self._matured_bucket_120 = -1
        self._finalized_bucket = -1
        self._micro_lo15 = 0
        self._micro_lo60 = 0
        self._micro_lo240 = 0
        self._last_motif_offer: tuple[float, tuple] | None = None
        self._window_offer_key: int | None = None
        self._window_offer_cache: list[tuple[float, float, tuple]] = []
        self._scan_key: int | None = None
        self._scan_cache: tuple = (0.0, 0.0, 0.0, {}, {}, 0)
        self._basis_window = _RollingWindow(self._lag_10080)
        self._spread_window = _RollingWindow(self._lag_10080)
        self._bucket_flow_24h: deque[tuple[int, float, float, float]] = deque(
            maxlen=max(1, 86_400 // step + 2)
        )
        self._flow_24h_sums: list[float] = [0.0, 0.0, 0.0]

        if self._rows:
            first_bucket = int(self._rows[0][0]) // step + 1
            self._last_index = int(self._rows[-1][0]) // step + 1
            self._start_index = max(0, first_bucket - (self._lag_1440 + self._window_60))
            self._micro_lo15 = self._start_index
            self._micro_lo60 = self._start_index
            self._micro_lo240 = self._start_index
            self._matured_bucket_15 = self._start_index - 1
            self._matured_bucket_120 = self._start_index - 1
            self._finalized_bucket = self._start_index - 1
        else:
            self._last_index = -1
            self._start_index = 0

    # -- pointer driven ingestion ------------------------------------------

    def _ingest_external(self, cutoff: float) -> None:
        ticks = self._ticks
        pointer = self._tick_pointer
        count = len(ticks)
        ingest = self._external.ingest
        while pointer < count and ticks[pointer][0] <= cutoff:
            _, series, price = ticks[pointer]
            ingest(ticks[pointer][0], series, price)
            pointer += 1
        self._tick_pointer = pointer

    def _slide(self, index: int) -> None:
        """Add newly completed buckets and retire expired ones."""

        while self._added < index - 1:
            self._added += 1
            agg = self._buckets.get(self._added)
            if agg is not None:
                self._flow15.add_other(agg)
                self._flow60.add_other(agg)
                self._flow60.add_other_regime(agg)
                self._count240 += agg.count
        while self._lo15 < index - self._window_15:
            agg = self._buckets.get(self._lo15)
            if agg is not None:
                self._flow15.subtract_other(agg)
            self._lo15 += 1
        while self._lo60 < index - self._window_60:
            agg = self._buckets.get(self._lo60)
            if agg is not None:
                self._flow60.subtract_other(agg)
                self._flow60.subtract_other_regime(agg)
            self._lo60 += 1
        while self._lo240 < index - self._window_240:
            agg = self._buckets.pop(self._lo240, None)
            if agg is not None:
                self._count240 -= agg.count
            self._lo240 += 1

    def _activate(self, cutoff: float, index: int) -> None:
        """Insert every offer that became legally knowable by ``cutoff``."""

        rows = self._rows
        order = self._activation_order
        buckets = self._buckets
        step = self.step
        pointer = self._activation_pointer
        count = len(order)
        floor_bucket = index - self._window_240
        flow15 = self._flow15
        flow60 = self._flow60
        while pointer < count:
            row_index = order[pointer]
            row = rows[row_index]
            occurred = row[0]
            effective = occurred if occurred >= row[1] else row[1]
            if effective > cutoff:
                break
            pointer += 1
            bucket = int(occurred) // step + 1
            if bucket > index - 1 or bucket < floor_bucket:
                continue
            agg = buckets.get(bucket)
            if agg is None:
                agg = _RegimeAgg()
                buckets[bucket] = agg
            side = row[4]
            is_buy = side == "BUY"
            is_sell = side == "SELL"
            quantity = row[6] if row[6] > 0.0 else 0.0
            price = row[5] if row[5] is not None else 0.0
            trade_form = row[2]
            is_large_lot = quantity >= LARGE_LOT_QUANTITY
            is_deferred = row[9] is not None
            is_conditional = row[7] == "TAGGED_CONDITIONAL_OFFER"
            is_physical = trade_form == "PHYSICAL"
            is_reverse = trade_form == "PAPER_REVERSE"
            is_swim = trade_form == "PAPER_SWIM"
            is_today = row[3] == "TODAY"
            agg.add_offer(is_buy=is_buy, is_sell=is_sell, quantity=quantity)
            agg.add_regime(
                is_large_lot=is_large_lot,
                is_deferred=is_deferred,
                is_conditional=is_conditional,
                is_physical=is_physical,
                is_reverse=is_reverse,
                is_swim=is_swim,
                is_today=is_today,
                reverse_price=price,
                is_buy=is_buy,
                is_sell=is_sell,
            )
            if bucket > index - self._window_15 - 1:
                flow15.add_offer(is_buy=is_buy, is_sell=is_sell, quantity=quantity)
            if bucket > index - self._window_60 - 1:
                flow60.add_offer(is_buy=is_buy, is_sell=is_sell, quantity=quantity)
                flow60.add_regime(
                    is_large_lot=is_large_lot,
                    is_deferred=is_deferred,
                    is_conditional=is_conditional,
                    is_physical=is_physical,
                    is_reverse=is_reverse,
                    is_swim=is_swim,
                    is_today=is_today,
                    reverse_price=price,
                    is_buy=is_buy,
                    is_sell=is_sell,
                )
            if bucket > index - self._window_240 - 1:
                self._count240 += 1.0
            if bucket > self._finalized_bucket:
                # Family 9/10 bookkeeping is only accumulated for buckets that
                # are not yet finalised, so a late backfill can never rewrite a
                # bucket whose motif ledger entry already matured.
                micro = self._micro_buckets.get(bucket)
                if micro is None:
                    micro = _MicroAgg()
                    self._micro_buckets[bucket] = micro
                is_spot_clean = (
                    not is_deferred
                    and not is_conditional
                    and row[7] != "QUARANTINED_OUTLIER"
                )
                micro.add_offer(
                    price=price,
                    quantity=quantity,
                    side=side,
                    trade_form=trade_form,
                    settlement=row[3],
                    gram_weight_note=row[10],
                    is_spot_clean=is_spot_clean,
                )
                offer_log = self._offer_log.get(bucket)
                if offer_log is None:
                    offer_log = []
                    self._offer_log[bucket] = offer_log
                offer_log.append(
                    (
                        occurred,
                        price,
                        _motif_key(trade_form, row[3], side, quantity, price),
                    )
                )
        self._activation_pointer = pointer



    # -- external snapshot --------------------------------------------------

    def _snapshot(self, index: int, t: int) -> _Snapshot:
        external = self._external
        tomorrow, _ = external.latest_fresh("HERAT_TOMORROW", t, HERAT_FRESH_SECONDS)
        today, _ = external.latest_fresh("HERAT_TODAY", t, HERAT_FRESH_SECONDS)
        if tomorrow > 0.0 and today > 0.0:
            external.carry_bps = returns_bps(tomorrow, today)
        xau_eff, xau_ts = external.xau_effective(t)
        fx_eff, fx_ts = external.fx_effective(t)
        if self._observed_bubble_marks is not None:
            gold, dollar = self._observed_bubble_marks.get(t, (None, None))
            xau_eff, xau_ts = (gold.price, gold.occurred_epoch) if gold else (0.0, 0.0)
            fx_eff, fx_ts = (dollar.price, dollar.occurred_epoch) if dollar else (0.0, 0.0)
        herat, herat_ts = external.herat_primary(t)
        usdt, usdt_ts = external.latest("USDT_TOMAN", t)
        paxg, paxg_ts = external.latest("PAXG", t)
        union_price, _ = external.latest("GOLD_UNION", t)
        coin_imam, _ = external.latest("COIN_IMAM_TOMAN", t)
        spread = returns_bps(usdt, herat) if usdt > 0.0 and herat > 0.0 else 0.0
        snapshot = _Snapshot(
            index=index,
            xau_eff=xau_eff,
            xau_ts=xau_ts,
            fx_eff=fx_eff,
            fx_ts=fx_ts,
            herat=herat,
            herat_ts=herat_ts,
            usdt=usdt,
            usdt_ts=usdt_ts,
            paxg=paxg,
            paxg_ts=paxg_ts,
            union_price=union_price,
            coin_imam_price=coin_imam,
            parity=parity_price_toman(xau_eff, fx_eff),
            carry_bps=external.carry_bps,
            spread_bps=spread,
        )
        self._snapshots.append(snapshot)
        return snapshot

    def _collect_target_prices(
        self,
        index: int,
        t: int,
        submarket_prices: dict[str, list[float]] | None = None,
    ) -> list[float]:
        """Eligible ``PAPER_NORMAL TOMORROW`` prices already known by ``t``.

        When ``submarket_prices`` is supplied it is filled with the same bucket's
        per-submarket prices so the concurrent spread targets come from one
        single scan.
        """

        rows = self._rows
        pointer = self._target_pointer
        count = len(rows)
        step = self.step
        prices: list[float] = []
        while pointer < count:
            row = rows[pointer]
            bucket = int(row[0]) // step + 1
            if bucket > index:
                break
            pointer += 1
            if bucket < index:
                continue
            price = row[5]
            if price is None or row[1] > t:
                continue
            trade_form = row[2]
            settlement = row[3]
            is_spot_clean = (
                row[9] is None
                and row[7]
                not in (
                    "QUARANTINED_OUTLIER",
                    "TAGGED_DEFERRED_SETTLEMENT",
                    "TAGGED_CONDITIONAL_OFFER",
                )
            )
            if submarket_prices is not None and is_spot_clean:
                key = SUBMARKET_LOOKUP.get((trade_form, settlement, row[4]))
                if key is None:
                    key = SUBMARKET_LOOKUP.get((trade_form, settlement, None))
                if key is not None:
                    submarket_prices[key].append(price)
            if not row[8]:
                continue
            if trade_form != TARGET_TRADE_FORM or settlement != TARGET_SETTLEMENT:
                continue
            prices.append(price)
        self._target_pointer = pointer
        return prices

    # -- V2 bucket finalisation, maturation, and causal price timeline ------

    def _finalize_bucket(self, bucket: int) -> None:
        """Freeze bucket ``bucket`` once every offer known by ``bucket * step``
        has been activated, then publish it to the Family 9/10 state."""

        if bucket <= self._finalized_bucket:
            return
        self._finalized_bucket = bucket
        micro = self._micro_buckets.get(bucket)
        offer_log = self._offer_log.get(bucket)
        motif_counts: dict[tuple, int] = {}
        pairgram_counts: dict[tuple, int] = {}
        if offer_log:
            offer_log.sort(key=itemgetter(0))
            previous = self._last_motif_offer
            for occurred, _price, motif in offer_log:
                motif_counts[motif] = motif_counts.get(motif, 0) + 1
                if (
                    previous is not None
                    and 0.0 <= occurred - previous[0] <= MOTIF_PAIRGRAM_MAX_GAP_SECONDS
                ):
                    pair = (previous[1], motif)
                    pairgram_counts[pair] = pairgram_counts.get(pair, 0) + 1
                previous = (occurred, motif)
            self._last_motif_offer = previous
        self._pending_motifs[bucket] = (motif_counts, pairgram_counts)
        # Every bucket enters the 15m / 60m micro windows exactly once, at the
        # bar where it becomes complete; it leaves only by the monotone pointer.
        if micro is not None:
            self._micro15.add_other(micro)
            self._micro60.add_other(micro)
        price = 0.0
        if micro is not None and micro.normal_tmr_n > 0.0:
            price = micro.normal_tmr_sum / micro.normal_tmr_n
        if price > 0.0:
            self._price_buckets.append(bucket)
            self._price_values.append(price)
        # 24h cumulative state: only values known at ``bucket * step``.
        ofi_qty = 0.0
        lot3_imbalance = 0.0
        pulse = 0.0
        flow = self._buckets.get(bucket)
        if flow is not None:
            ofi_qty = flow.buy_qty - flow.sell_qty
        if micro is not None:
            lot3_imbalance = micro.lot3_buy - micro.lot3_sell
        if micro is not None and motif_counts:
            total = float(sum(motif_counts.values()))
            if total > 0.0:
                pulse = sum(
                    count * self._ledger.alpha(motif, "15m", 1)
                    for motif, count in motif_counts.items()
                ) / total
        self._bucket_flow_24h.append((bucket, ofi_qty, lot3_imbalance, pulse))
        sums = self._flow_24h_sums
        sums[0] += ofi_qty
        sums[1] += lot3_imbalance
        sums[2] += pulse

    def _retire_micro(self, index: int) -> None:
        """Drop buckets that left the 15m / 60m / 240m windows."""

        micro_buckets = self._micro_buckets
        while self._micro_lo15 <= index - self._window_15 - 1:
            agg = micro_buckets.get(self._micro_lo15)
            if agg is not None:
                self._micro15.subtract_other(agg)
            self._micro_lo15 += 1
        while self._micro_lo60 <= index - self._window_60 - 1:
            agg = micro_buckets.get(self._micro_lo60)
            if agg is not None:
                self._micro60.subtract_other(agg)
            self._micro_lo60 += 1
        while self._micro_lo240 <= index - self._window_240 - 1:
            micro_buckets.pop(self._micro_lo240, None)
            self._offer_log.pop(self._micro_lo240, None)
            self._micro_lo240 += 1
        cutoff = index - self._lag_1440 - 1
        while self._bucket_flow_24h and self._bucket_flow_24h[0][0] <= cutoff:
            _, ofi_qty, lot3_imbalance, pulse = self._bucket_flow_24h.popleft()
            self._flow_24h_sums[0] -= ofi_qty
            self._flow_24h_sums[1] -= lot3_imbalance
            self._flow_24h_sums[2] -= pulse

    def _price_at(self, epoch: float) -> float:
        """Latest reference channel price whose bucket right edge is ``<= epoch``."""

        if not self._price_buckets:
            return 0.0
        limit = int(epoch) // self.step
        position = bisect_right(self._price_buckets, limit) - 1
        if position < 0:
            return 0.0
        return self._price_values[position]

    @staticmethod
    def _trailing_mean(history: deque, total: float, epoch: int) -> tuple[float, float]:
        """Trailing 24h mean of already-matured bucket returns with O(1) amortised cost."""

        count = len(history)
        if count == 0:
            return 0.0, 0.0
        while history and history[0][0] < epoch - 86_400:
            total -= history.popleft()[1]
            count -= 1
        return (total / count if count else 0.0), total

    def _mature_motifs(self, index: int) -> None:
        """Admit only buckets whose outcome window closed before ``t - step``.

        For bucket ``b`` with right edge ``u = b * step`` the 15m outcome needs
        ``u + 900 <= t - step`` and the 2h outcome ``u + 7200 <= t - step``.
        Both conditions are evaluated against the *finalised* buckets only, so
        an unmatured window can never be read.
        """

        step = self.step
        ledger = self._ledger
        lag_15 = max(1, MOTIF_LEDGER_15M_SECONDS // step)
        lag_2h = max(1, MOTIF_LEDGER_2H_SECONDS // step)
        limit_15 = index - 1 - lag_15
        limit_2h = index - 1 - lag_2h
        while self._matured_bucket_15 < limit_15:
            self._matured_bucket_15 += 1
            bucket = self._matured_bucket_15
            entry = self._pending_motifs.get(bucket)
            if not entry or not entry[0]:
                continue
            start = bucket * step
            price_start = self._price_at(start)
            price_end = self._price_at(start + MOTIF_LEDGER_15M_SECONDS)
            if price_start <= 0.0 or price_end <= 0.0:
                continue
            raw = BPS * math.log(price_end / price_start)
            baseline, self._ret15_sum = self._trailing_mean(
                self._ret15_history, self._ret15_sum, start
            )
            ledger.update_15m(entry[0], raw - baseline, float(start))
            ledger.update_daily(entry[0], raw, float(start))
            self._ret15_history.append((start, raw))
            self._ret15_sum += raw
        while self._matured_bucket_120 < limit_2h:
            self._matured_bucket_120 += 1
            bucket = self._matured_bucket_120
            entry = self._pending_motifs.get(bucket)
            if not entry or not entry[0]:
                continue
            start = bucket * step
            price_start = self._price_at(start)
            price_end = self._price_at(start + MOTIF_LEDGER_2H_SECONDS)
            if price_start <= 0.0 or price_end <= 0.0:
                continue
            raw = BPS * math.log(price_end / price_start)
            baseline, self._ret120_sum = self._trailing_mean(
                self._ret120_history, self._ret120_sum, start
            )
            ledger.update_2h(entry[0], raw - baseline, float(start))
            self._ret120_history.append((start, raw))
            self._ret120_sum += raw
        stale_before = self._matured_bucket_120 - self._window_240
        if stale_before > self._micro_lo240:
            for stale in [
                key for key in self._pending_motifs if key < stale_before
            ]:
                del self._pending_motifs[stale]

    def _window_offers(self, index: int) -> list[tuple[float, float, tuple]]:
        """Offers of ``[t - 1200, t - 300]`` in occurrence order (cached)."""

        if self._window_offer_key == index:
            return self._window_offer_cache
        collected: list[tuple[float, float, tuple]] = []
        offer_log = self._offer_log
        for bucket in range(index - self._window_15, index):
            entries = offer_log.get(bucket)
            if entries:
                collected.extend(entries)
        collected.sort(key=itemgetter(0))
        self._window_offer_key = index
        self._window_offer_cache = collected
        return collected

    def _window_scan(self, index: int) -> tuple:
        """One fused pass over the lookback window for Families 9 and 10.

        Returns ``(burst_share, max_run, crossed, motif_counts, pair_counts,
        total)``.  The window is ``[t - 1200, t - 300]``: every offer in it was
        legally knowable at ``t - bar_seconds``.
        """

        if self._scan_key == index:
            return self._scan_cache
        offers = self._window_offers(index)
        motif_counts: dict[tuple, int] = {}
        pair_counts: dict[tuple, int] = {}
        total = 0
        bursts = 0
        max_run = 0
        run = 0
        previous_occurred: float | None = None
        previous_key: tuple | None = None
        previous_motif: tuple | None = None
        last_sell_by_book: dict[tuple[str, str], float] = {}
        crossed = 0
        for occurred, price, motif in offers:
            total += 1
            if previous_occurred is not None:
                gap = occurred - previous_occurred
                if gap < 2.0:
                    bursts += 1
                if 0.0 <= gap <= MOTIF_PAIRGRAM_MAX_GAP_SECONDS:
                    pair = (previous_motif, motif)
                    pair_counts[pair] = pair_counts.get(pair, 0) + 1
            motif_counts[motif] = motif_counts.get(motif, 0) + 1
            key = (motif[0], motif[2], motif[3])
            if key == previous_key:
                run += 1
            else:
                run = 1
                previous_key = key
            if run > max_run:
                max_run = run
            if price > 0.0:
                book = (motif[0], motif[1])
                if motif[2] == "SELL":
                    last_sell_by_book[book] = price
                elif motif[2] == "BUY":
                    last_sell_price = last_sell_by_book.get(book, 0.0)
                    if last_sell_price > 0.0 and price >= last_sell_price:
                        crossed += 1
            previous_occurred = occurred
            previous_motif = motif
        result = (
            (bursts / total) if total else 0.0,
            float(max_run),
            float(crossed),
            motif_counts,
            pair_counts,
            total,
        )
        self._scan_key = index
        self._scan_cache = result
        return result

    # -- window readers -----------------------------------------------------

    def _lagged(self, bars: int) -> "_Snapshot | None":
        if len(self._snapshots) > bars:
            return self._snapshots[-1 - bars]
        return None

    def _last_basis(self, max_bars: int) -> float:
        snapshots = self._snapshots
        available = len(snapshots)
        for offset in range(max_bars, available):
            value = snapshots[-1 - offset].basis_bps
            if value is not None:
                return value
        return 0.0

    def _recent(self, bars: int) -> list[_Snapshot]:
        """Most recent ``bars`` snapshots, rebuilt at most once per bar."""

        if not self._snapshots:
            return []
        key = (bars, self._snapshots[-1].index)
        if self._recent_key == key:
            return self._recent_cache
        window = list(islice(reversed(self._snapshots), 0, bars))
        window.reverse()
        self._recent_key = key
        self._recent_cache = window
        return window

    def _calendar(self, t: int) -> tuple[float, int, int, int, int, int, int, int, bool]:
        """Cached calendar context for one bar end.

        Returns ``(tehran_hour_float, gregorian_day, jy, jm, jd, month_length,
        day_of_year, iran_weekday, xau_weekend_closed)``.  The Tehran UTC
        offset is memoised per hour and the Jalali conversion per local day, so
        the hot loop performs two dict lookups instead of two timezone-aware
        datetime conversions.
        """

        hour_key = t // 3_600
        offset = self._offset_cache.get(hour_key)
        if offset is None:
            offset = int(
                tehran_datetime(t).utcoffset().total_seconds()  # type: ignore[union-attr]
            )
            if len(self._offset_cache) > 8_192:
                self._offset_cache.clear()
            self._offset_cache[hour_key] = offset
        local = t + offset
        local_day = local // 86_400
        cached = self._local_day_cache.get(local_day)
        if cached is None:
            wall = datetime.fromtimestamp(local_day * 86_400, tz=timezone.utc)
            jy, jm, jd = gregorian_to_jalali(wall.year, wall.month, wall.day)
            cached = (
                wall.day,
                jy,
                jm,
                jd,
                jalali_month_length(jy, jm),
                jalali_day_of_year(jy, jm, jd),
                (wall.weekday() + 2) % 7,
            )
            if len(self._local_day_cache) > 4_096:
                self._local_day_cache.clear()
            self._local_day_cache[local_day] = cached
        utc_day = t // 86_400
        utc_weekday = self._utc_day_cache.get(utc_day)
        if utc_weekday is None:
            utc_weekday = datetime.fromtimestamp(utc_day * 86_400, tz=timezone.utc).weekday()
            if len(self._utc_day_cache) > 4_096:
                self._utc_day_cache.clear()
            self._utc_day_cache[utc_day] = utc_weekday
        utc_hour = (t % 86_400) / 3_600.0
        xau_closed = _xau_weekend_closed(utc_weekday, utc_hour)
        hour_float = (local % 86_400) / 3_600.0
        return (
            hour_float,
            cached[0],
            cached[1],
            cached[2],
            cached[3],
            cached[4],
            cached[5],
            cached[6],
            xau_closed,
        )


    # -- feature row --------------------------------------------------------

    def _feature_row(self, t: int, snapshot: _Snapshot) -> dict[str, float]:
        (
            hour_float,
            gregorian_day,
            jy,
            jm,
            jd,
            month_length,
            day_of_year,
            weekday,
            xau_weekend_closed,
        ) = self._calendar(t)
        tau = math.tau

        values: dict[str, float] = {
            "jalali_day_of_month": float(jd),
            "jalali_days_to_month_end": float(month_length - jd),
            "is_jalali_month_start_5d": 1.0 if jd <= 5 else 0.0,
            "is_jalali_month_end_5d": 1.0 if jd >= month_length - 4 else 0.0,
            "jalali_dom_sin": math.sin(tau * jd / 31.0),
            "jalali_dom_cos": math.cos(tau * jd / 31.0),
            "jalali_day_of_year": float(day_of_year),
            "jalali_doy_sin": math.sin(tau * day_of_year / 366.0),
            "jalali_doy_cos": math.cos(tau * day_of_year / 366.0),
            "gregorian_day_of_month": float(gregorian_day),
            "tehran_hour_float": hour_float,
            "tehran_tod_sin1": math.sin(tau * hour_float / 24.0),
            "tehran_tod_cos1": math.cos(tau * hour_float / 24.0),
            "tehran_tod_sin2": math.sin(2.0 * tau * hour_float / 24.0),
            "tehran_tod_cos2": math.cos(2.0 * tau * hour_float / 24.0),
            "is_tehran_open_session": 1.0 if 10.5 <= hour_float < 12.0 else 0.0,
            "is_tehran_bazaar_peak": 1.0 if 12.0 <= hour_float < 15.5 else 0.0,
            "is_banking_settlement_cutoff": (
                1.0 if 15.5 <= hour_float < 17.5 else 0.0
            ),
            "is_ny_london_overlap": 1.0 if 16.0 <= hour_float < 20.0 else 0.0,
            "is_tehran_night_session": 1.0 if 20.0 <= hour_float < 24.0 else 0.0,
            "iran_weekday": float(weekday),
            "is_saturday": 1.0 if weekday == 0 else 0.0,
            "is_sunday": 1.0 if weekday == 1 else 0.0,
            "is_thursday": 1.0 if weekday == 5 else 0.0,
            "is_friday": 1.0 if weekday == 6 else 0.0,
            "is_xau_weekend_closed": 1.0 if xau_weekend_closed else 0.0,
            "is_herat_off_hours": (
                1.0 if (hour_float < 9.0 or hour_float >= 21.0) else 0.0
            ),
        }

        values.update(self._fx_and_gold_features(t, snapshot))
        values.update(self._flow_features())
        values.update(self._regime_features(snapshot))
        values.update(self._autoregressive_features(snapshot))
        values.update(self._micro_pulse_features(t, snapshot))
        values.update(self._adaptive_motif_features(t // self.step))
        values.update(self._multi_scale_features(snapshot))
        return values

    def _fx_and_gold_features(self, t: int, snapshot: _Snapshot) -> dict[str, float]:
        previous_15m = self._lagged(self._lag_15)
        previous_60m = self._lagged(self._lag_60)
        previous_240m = self._lagged(self._lag_240)
        previous_1440m = self._lagged(self._lag_1440)
        recent_60m = self._recent(self._window_60)

        herat = snapshot.herat
        usdt = snapshot.usdt
        xau = snapshot.xau_eff
        parity = snapshot.parity

        herat_60 = returns_bps(herat, previous_60m.herat) if previous_60m else 0.0
        xau_60 = returns_bps(xau, previous_60m.xau_eff) if previous_60m else 0.0
        paxg_spread = 0.0
        if (
            snapshot.paxg > 0.0
            and snapshot.xau_eff > 0.0
            and t - snapshot.paxg_ts <= PAXG_FRESH_SECONDS
        ):
            paxg_spread = returns_bps(snapshot.paxg, snapshot.xau_eff)
        herat_staleness = (
            math.log1p(max(0.0, t - snapshot.herat_ts))
            if snapshot.herat_ts > 0.0
            else math.log1p(NO_DATA_STALENESS_SECONDS)
        )
        xau_staleness = (
            math.log1p(max(0.0, t - snapshot.xau_ts))
            if snapshot.xau_ts > 0.0
            else math.log1p(NO_DATA_STALENESS_SECONDS)
        )

        return {
            "usdt_herat_spread_bps": snapshot.spread_bps,
            "usdt_herat_spread_chg_60m_bps": (
                snapshot.spread_bps - previous_60m.spread_bps
                if previous_60m
                else 0.0
            ),
            "herat_ret_15m_bps": (
                returns_bps(herat, previous_15m.herat) if previous_15m else 0.0
            ),
            "herat_ret_60m_bps": herat_60,
            "herat_ret_240m_bps": (
                returns_bps(herat, previous_240m.herat) if previous_240m else 0.0
            ),
            "herat_ret_1440m_bps": (
                returns_bps(herat, previous_1440m.herat) if previous_1440m else 0.0
            ),
            "herat_up_shock_60m_bps": herat_60 if herat_60 > 0.0 else 0.0,
            "herat_down_shock_60m_bps": -herat_60 if herat_60 < 0.0 else 0.0,
            "usdt_ret_15m_bps": (
                returns_bps(usdt, previous_15m.usdt) if previous_15m else 0.0
            ),
            "usdt_ret_60m_bps": (
                returns_bps(usdt, previous_60m.usdt) if previous_60m else 0.0
            ),
            "herat_vol_60m_bps": _volatility_bps([snap.herat for snap in recent_60m]),
            "herat_tomorrow_today_carry_bps": snapshot.carry_bps,
            "herat_staleness_log_sec": herat_staleness,
            "xau_ret_15m_bps": (
                returns_bps(xau, previous_15m.xau_eff) if previous_15m else 0.0
            ),
            "xau_ret_60m_bps": xau_60,
            "xau_ret_240m_bps": (
                returns_bps(xau, previous_240m.xau_eff) if previous_240m else 0.0
            ),
            "xau_ret_1440m_bps": (
                returns_bps(xau, previous_1440m.xau_eff) if previous_1440m else 0.0
            ),
            "xau_up_shock_60m_bps": xau_60 if xau_60 > 0.0 else 0.0,
            "xau_down_shock_60m_bps": -xau_60 if xau_60 < 0.0 else 0.0,
            "xau_vol_60m_bps": _volatility_bps([snap.xau_eff for snap in recent_60m]),
            "paxg_xau_spread_bps": paxg_spread,
            "parity_ret_15m_bps": (
                returns_bps(parity, previous_15m.parity) if previous_15m else 0.0
            ),
            "parity_ret_60m_bps": (
                returns_bps(parity, previous_60m.parity) if previous_60m else 0.0
            ),
            "parity_ret_1440m_bps": (
                returns_bps(parity, previous_1440m.parity)
                if previous_1440m
                else 0.0
            ),
            "xau_staleness_log_sec": xau_staleness,
        }


    def _flow_features(self) -> dict[str, float]:
        flow15 = self._flow15
        flow60 = self._flow60
        count_240 = self._count240
        intensity_15 = flow15.count / 15.0
        intensity_240 = count_240 / 240.0
        burst = intensity_15 / intensity_240 if intensity_240 > 1e-9 else 1.0
        return {
            "ofi_count_15m": (
                (flow15.buy_count - flow15.sell_count) / max(1.0, flow15.count)
            ),
            "ofi_count_60m": (
                (flow60.buy_count - flow60.sell_count) / max(1.0, flow60.count)
            ),
            "ofi_qty_15m": (
                (flow15.buy_qty - flow15.sell_qty) / max(1.0, flow15.qty_sum)
            ),
            "ofi_qty_60m": (
                (flow60.buy_qty - flow60.sell_qty) / max(1.0, flow60.qty_sum)
            ),
            "offer_intensity_15m": intensity_15,
            "offer_burst_ratio_15m_vs_240m": burst,
            "mean_lot_qty_60m": flow60.qty_sum / max(1.0, flow60.count),
            "large_lot_share_60m": flow60.large_lot_count / max(1.0, flow60.count),
        }

    def _regime_features(self, snapshot: _Snapshot) -> dict[str, float]:
        flow60 = self._flow60
        total = max(1.0, flow60.count)
        reverse_spread = 0.0
        if (
            flow60.reverse_buy_n > 0.0
            and flow60.reverse_sell_n > 0.0
            and flow60.reverse_buy_price_sum > 0.0
        ):
            reverse_spread = abs(
                returns_bps(
                    flow60.reverse_sell_price_sum / flow60.reverse_sell_n,
                    flow60.reverse_buy_price_sum / flow60.reverse_buy_n,
                )
            )
        coin_bubble = 0.0
        emami_parity = EMAMI_COIN_OUNCES * snapshot.xau_eff * snapshot.fx_eff
        if snapshot.coin_imam_price > 0.0 and emami_parity > 0.0:
            coin_bubble = returns_bps(snapshot.coin_imam_price, emami_parity)
        union_basis = 0.0
        if snapshot.union_price > 0.0 and snapshot.parity > 0.0:
            union_basis = returns_bps(snapshot.union_price, snapshot.parity)
        return {
            "deferred_offer_share_60m": flow60.deferred_count / total,
            "conditional_offer_share_60m": flow60.conditional_count / total,
            "physical_share_60m": flow60.physical_count / total,
            "reverse_share_60m": flow60.reverse_count / total,
            "swim_share_60m": flow60.swim_count / total,
            "today_settlement_share_60m": flow60.today_count / total,
            "reverse_bid_ask_spread_60m_bps": reverse_spread,
            "coin_imam_bubble_bps": coin_bubble,
            "union_to_parity_bps": union_basis,
        }

    def _autoregressive_features(self, snapshot: _Snapshot) -> dict[str, float]:
        recent_60m = self._recent(self._window_60)
        basis_series = [
            snap.basis_bps for snap in recent_60m if snap.basis_bps is not None
        ]
        ewma = 0.0
        if basis_series:
            decay = 0.5 ** (1.0 / EMA_HALF_LIFE_BARS)
            weight = 1.0
            total_weight = 0.0
            for value in reversed(basis_series):
                ewma += weight * value
                total_weight += weight
                weight *= decay
            ewma /= total_weight
        lagged_carry = self._lagged(self._lag_60)
        return {
            "basis_lag_5m_bps": self._last_basis(1),
            "basis_lag_15m_bps": self._last_basis(self._lag_15),
            "basis_lag_60m_bps": self._last_basis(self._lag_60),
            "basis_lag_240m_bps": self._last_basis(self._lag_240),
            "basis_lag_1440m_bps": self._last_basis(self._lag_1440),
            "basis_ewma_60m_bps": ewma,
            "basis_vol_60m_bps": (
                population_stdev(basis_series) if len(basis_series) >= 2 else 0.0
            ),
            "lagged_today_tmr_carry_bps": (
                lagged_carry.carry_bps if lagged_carry else 0.0
            ),
        }


    def _micro_pulse_features(self, t: int, snapshot: _Snapshot) -> dict[str, float]:
        """Family 9: covert micro-pulse and silent-ignition microstructure."""

        micro15 = self._micro15
        micro60 = self._micro60
        count15 = max(1.0, self._flow15.count)
        burst_share, max_run, crossed = self._window_scan(t // self.step)[:3]

        channel_return = 0.0
        parity_return = 0.0
        price_now = self._price_at(t - self.step)
        price_past = self._price_at(t - self._window_15 * self.step)
        if price_now > 0.0 and price_past > 0.0:
            channel_return = returns_bps(price_now, price_past)
        lagged_1 = self._lagged(1)
        lagged_window = self._lagged(self._window_15)
        if lagged_1 is not None and lagged_window is not None:
            parity_return = returns_bps(lagged_1.parity, lagged_window.parity)
        ignition = 0.0
        if abs(parity_return) <= 10.0:
            ignition = channel_return - parity_return

        normal_60m = _mean_price(micro60.normal_tmr_sum, micro60.normal_tmr_n)
        normal_today_60m = _mean_price(
            micro60.normal_today_sum, micro60.normal_today_n
        )
        physical_tmr_60m = _mean_price(
            micro60.physical_tmr_sum, micro60.physical_tmr_n
        )
        swim_60m = _mean_price(micro60.swim_tmr_sum, micro60.swim_tmr_n)

        return {
            "lot2_share_15m": micro15.lot2 / count15,
            "lot3_share_15m": micro15.lot3 / count15,
            "lot3_buy_minus_sell_15m": (micro15.lot3_buy - micro15.lot3_sell) / count15,
            "odd_10k_ending_share_15m": micro15.odd_50k / count15,
            "rare_5k_ending_count_15m": micro15.rare_5k,
            "high_digit_80_90k_sell_count_15m": micro15.high_digit_sell,
            "mid_digit_30_60k_buy_count_15m": micro15.mid_digit_buy,
            "whale_physical_today_buy_lot3_60m": micro60.physical_today_buy_lot3,
            "reverse_buy_lot23_count_15m": micro15.reverse_buy_lot23,
            "swim_sell_lot23_count_15m": micro15.swim_sell_lot23,
            "contrarian_normal_sell_lot3_15m": micro15.normal_sell_lot3,
            "rapid_burst_lt2s_share_15m": burst_share,
            "identical_motif_streak_max_15m": max_run,
            "crossed_book_count_15m": crossed,
            "unexplained_channel_ignition_15m_bps": ignition,
            "swim_minus_normal_spread_60m_bps": (
                returns_bps(swim_60m, normal_60m)
                if swim_60m > 0.0 and normal_60m > 0.0
                else 0.0
            ),
            "physical_tmr_minus_normal_60m_bps": (
                returns_bps(physical_tmr_60m, normal_60m)
                if physical_tmr_60m > 0.0 and normal_60m > 0.0
                else 0.0
            ),
            "normal_tmr_minus_today_60m_bps": (
                returns_bps(normal_60m, normal_today_60m)
                if normal_60m > 0.0 and normal_today_60m > 0.0
                else 0.0
            ),
            "odd_gram_code_count_60m": micro60.odd_gram,
        }

    def _adaptive_motif_features(self, index: int) -> dict[str, float]:
        """Family 10: strictly causal adaptive rotating-motif pulse scores."""

        _burst, _run, _crossed, motif_counts, pair_counts, total = self._window_scan(
            index
        )
        ledger = self._ledger
        fifteen = ledger._fifteen
        two_hour = ledger._two_hour
        shrinkage = MOTIF_SHRINKAGE
        score_2d = score_7d_15m = score_21d = score_7d_2h = 0.0
        bull = bear = 0.0
        norm_2d = norm_21d = dot = 0.0
        periodic = 0.0
        day = (index * self.step) // 86_400
        if total:
            inverse = 1.0 / total
            for motif, count in motif_counts.items():
                cell_2d = fifteen.get((motif, 0))
                cell_7d = fifteen.get((motif, 1))
                cell_21d = fifteen.get((motif, 2))
                cell_7d_2h = two_hour.get((motif, 1))
                alpha_2d = (
                    cell_2d.weighted_return / (cell_2d.weight + shrinkage)
                    if cell_2d is not None and cell_2d.weight > 0.0
                    else 0.0
                )
                alpha_7d = (
                    cell_7d.weighted_return / (cell_7d.weight + shrinkage)
                    if cell_7d is not None and cell_7d.weight > 0.0
                    else 0.0
                )
                alpha_21d = (
                    cell_21d.weighted_return / (cell_21d.weight + shrinkage)
                    if cell_21d is not None and cell_21d.weight > 0.0
                    else 0.0
                )
                score_2d += count * alpha_2d
                score_7d_15m += count * alpha_7d
                score_21d += count * alpha_21d
                if cell_7d_2h is not None and cell_7d_2h.weight > 0.0:
                    score_7d_2h += count * (
                        cell_7d_2h.weighted_return / (cell_7d_2h.weight + shrinkage)
                    )
                if alpha_2d > bull:
                    bull = alpha_2d
                if alpha_2d < bear:
                    bear = alpha_2d
                dot += alpha_2d * alpha_21d
                norm_2d += alpha_2d * alpha_2d
                norm_21d += alpha_21d * alpha_21d
                periodic += count * ledger.periodic_alpha(motif, day)
            score_2d *= inverse
            score_7d_15m *= inverse
            score_21d *= inverse
            score_7d_2h *= inverse
            periodic *= inverse

        pair_total = 0.0
        pair_score = 0.0
        if pair_counts:
            accumulated = 0.0
            for pair, count in pair_counts.items():
                pair_total += count
                cell = fifteen.get((pair, 1))
                if cell is not None and cell.weight > 0.0:
                    accumulated += count * (
                        cell.weighted_return / (cell.weight + shrinkage)
                    )
            if pair_total > 0.0:
                pair_score = accumulated / pair_total

        churn = 0.0
        if norm_2d > 1e-12 and norm_21d > 1e-12:
            cosine = dot / (math.sqrt(norm_2d) * math.sqrt(norm_21d))
            churn = 1.0 - max(-1.0, min(1.0, cosine))

        return {
            "adaptive_pulse_2d_15m_bps": score_2d,
            "adaptive_pulse_7d_15m_bps": score_7d_15m,
            "adaptive_pulse_21d_15m_bps": score_21d,
            "adaptive_pulse_7d_2h_bps": score_7d_2h,
            "adaptive_pairgram_pulse_7d_bps": pair_score,
            "adaptive_top_bull_intensity_15m": bull,
            "adaptive_top_bear_intensity_15m": bear,
            "adaptive_regime_churn_2d_vs_21d": churn,
            "adaptive_pulse_periodic_7d_bps": periodic,
            "adaptive_matured_motif_count": float(ledger.matured_motifs()),
        }

    def _multi_scale_features(self, snapshot: _Snapshot) -> dict[str, float]:
        """Family 11: strictly causal 2h / 1d / 7d horizon state."""

        previous_3d = self._lagged(self._lag_4320)
        previous_7d = self._lagged(self._lag_10080)
        sums = self._flow_24h_sums
        return {
            "basis_zscore_7d": self._basis_window.zscore(),
            "herat_ret_3d_bps": (
                returns_bps(snapshot.herat, previous_3d.herat) if previous_3d else 0.0
            ),
            "herat_ret_7d_bps": (
                returns_bps(snapshot.herat, previous_7d.herat) if previous_7d else 0.0
            ),
            "xau_ret_3d_bps": (
                returns_bps(snapshot.xau_eff, previous_3d.xau_eff)
                if previous_3d
                else 0.0
            ),
            "xau_ret_7d_bps": (
                returns_bps(snapshot.xau_eff, previous_7d.xau_eff)
                if previous_7d
                else 0.0
            ),
            "usdt_ret_3d_bps": (
                returns_bps(snapshot.usdt, previous_3d.usdt) if previous_3d else 0.0
            ),
            "usdt_ret_7d_bps": (
                returns_bps(snapshot.usdt, previous_7d.usdt) if previous_7d else 0.0
            ),
            "usdt_herat_spread_zscore_7d": self._spread_window.zscore(),
            "cum_ofi_qty_24h": sums[0],
            "cum_lot3_imbalance_24h": sums[1],
            "cum_adaptive_pulse_24h": sums[2],
        }

    # -- main pass ----------------------------------------------------------

    def run(self) -> CausalBarDataset:
        if not self._rows:
            return empty_bar_dataset(self.step)
        feature_columns: dict[str, list[float]] = {
            name: [] for name in FULL_FEATURE_NAMES
        }
        bar_epochs: list[int] = []
        bar_prices: list[float] = []
        parities: list[float] = []
        xau_values: list[float] = []
        fx_values: list[float] = []
        basis_values: list[float] = []
        basis_toman_values: list[float] = []
        counts: list[int] = []
        submarket_columns: dict[str, list[float]] = {key: [] for key in SUBMARKET_KEYS}

        step = self.step
        index = self._start_index
        self._added = index - 1
        self._lo15 = index - self._window_240
        self._lo60 = self._lo15
        self._lo240 = self._lo15
        while index <= self._last_index:
            t = index * step
            self._ingest_external(t)
            snapshot = self._snapshot(index, t)
            self._slide(index)
            self._activate(t - step, index)
            self._finalize_bucket(index - 1)
            self._retire_micro(index)
            self._mature_motifs(index)
            submarket_prices: dict[str, list[float]] = {
                key: [] for key in SUBMARKET_KEYS
            }
            prices = self._collect_target_prices(index, t, submarket_prices)
            if len(prices) >= self.require_min_offers and snapshot.parity > 0.0:
                price = median(prices)
                basis = BPS * math.log(price / snapshot.parity)
                # The observed reference intentionally holds its last mark through outages.
                if self._observed_bubble_marks is not None or abs(basis) <= MAX_PLAUSIBLE_BASIS_BPS:
                    values = self._feature_row(t, snapshot)
                    for name in FULL_FEATURE_NAMES:
                        feature_columns[name].append(values[name])
                    snapshot.basis_bps = basis
                    bar_epochs.append(t)
                    bar_prices.append(price)
                    parities.append(snapshot.parity)
                    xau_values.append(snapshot.xau_eff)
                    fx_values.append(snapshot.fx_eff)
                    basis_values.append(basis)
                    basis_toman_values.append(price - snapshot.parity)
                    counts.append(len(prices))
                    basis_reference = price
                    for key in SUBMARKET_KEYS:
                        bucket_prices = submarket_prices[key]
                        if bucket_prices:
                            submarket_columns[key].append(
                                returns_bps(median(bucket_prices), basis_reference)
                            )
                        else:
                            submarket_columns[key].append(float("nan"))
            # Strictly lagged multi-scale state: appended only after the row above
            # consumed the previous bars, so ``zscore`` never sees bar ``t``.
            if snapshot.basis_bps is not None:
                self._basis_window.append(snapshot.basis_bps)
            self._spread_window.append(snapshot.spread_bps)
            index += 1

        basis_by_epoch = dict(zip(bar_epochs, basis_values))
        forward: list[float] = []
        for epoch, value in zip(bar_epochs, basis_values):
            target = basis_by_epoch.get(epoch + FORWARD_LABEL_SECONDS)
            forward.append(math.nan if target is None else target - value)

        price_by_epoch = dict(zip(bar_epochs, bar_prices))
        forward_basis: dict[str, tuple[float, ...]] = {}
        forward_price: dict[str, tuple[float, ...]] = {}
        for horizon_name, horizon_seconds, tolerance in FORWARD_HORIZONS:
            positions = forward_target_positions(
                bar_epochs, horizon_seconds, tolerance
            )
            basis_changes: list[float] = []
            price_returns: list[float] = []
            for position, best in enumerate(positions):
                price = bar_prices[position]
                if best < 0 or price <= 0.0:
                    basis_changes.append(float("nan"))
                    price_returns.append(float("nan"))
                    continue
                basis_changes.append(basis_values[best] - basis_values[position])
                price_returns.append(
                    returns_bps(price_by_epoch[bar_epochs[best]], price)
                )
            forward_basis[horizon_name] = tuple(basis_changes)
            forward_price[horizon_name] = tuple(price_returns)

        return CausalBarDataset(
            bar_seconds=step,
            bar_end_epoch=tuple(bar_epochs),
            bar_price_toman=tuple(bar_prices),
            parity_price_toman=tuple(parities),
            xau_eff_usd=tuple(xau_values),
            fx_eff_toman=tuple(fx_values),
            target_basis_bps=tuple(basis_values),
            target_basis_toman=tuple(basis_toman_values),
            target_fwd_basis_change_15m_bps=tuple(forward),
            eligible_offer_count=tuple(counts),
            features={name: tuple(column) for name, column in feature_columns.items()},
            forward_basis_change_bps=forward_basis,
            forward_price_return_bps=forward_price,
            submarket_spread_bps={
                key: tuple(column) for key, column in submarket_columns.items()
            },
        )


def _xau_weekend_closed(utc_weekday: int, utc_hour: float) -> bool:
    """Global spot gold closure: Friday 21:00 UTC through Sunday 22:00 UTC."""

    if utc_weekday == 4:
        return utc_hour >= 21.0
    if utc_weekday == 5:
        return True
    if utc_weekday == 6:
        return utc_hour < 22.0
    return False


def forward_target_positions(
    bar_epochs: Sequence[int],
    horizon_seconds: int,
    tolerance_seconds: int,
) -> tuple[int, ...]:
    """Position of the nearest *active* bar to ``origin + horizon``, per origin.

    ``-1`` means no bar fell inside the ``+-tolerance_seconds`` window.  The
    returned position is the bar that actually supplies the label. The
    caller can certify that selection once ``origin + horizon + tolerance``
    is closed. On a tie the earlier bar wins.
    """

    epochs = [int(value) for value in bar_epochs]
    total = len(epochs)
    horizon = int(horizon_seconds)
    tolerance = int(tolerance_seconds)
    positions: list[int] = []
    right = 0
    left = -1
    for origin in epochs:
        target = origin + horizon
        while right < total and epochs[right] < target:
            if right == 0 or epochs[right] != epochs[right - 1]:
                left = right
            right += 1
        best = -1
        if right < total and epochs[right] - target <= tolerance:
            best = right
        if left >= 0 and target - epochs[left] <= tolerance:
            if best < 0 or target - epochs[left] <= epochs[right] - target:
                best = left
        positions.append(best)
    return tuple(positions)


def nearest_forward_index(
    bar_epochs: Sequence[int], target: float, tolerance_seconds: int
) -> int | None:
    """Nearest active bar to ``target`` inside ``+-tolerance_seconds`` (or None)."""

    if not bar_epochs:
        return None
    low = bisect_left(bar_epochs, int(target - tolerance_seconds))
    high = bisect_right(bar_epochs, int(target + tolerance_seconds))
    best: int | None = None
    best_delta = 0.0
    for position in range(low, high):
        delta = abs(float(bar_epochs[position]) - float(target))
        if best is None or delta < best_delta:
            best = position
            best_delta = delta
    return best


def population_stdev(values: Sequence[float]) -> float:
    """Population standard deviation in plain floats.

    ``statistics.pstdev`` is exact and therefore orders of magnitude slower:
    it sums ``Fraction`` objects, which dominates a 2.25M-offer pass.  The
    float form is what a feature matrix needs and keeps the pass O(N).
    """

    count = len(values)
    if count < 2:
        return 0.0
    total = 0.0
    for value in values:
        total += value
    mean = total / count
    squared = 0.0
    for value in values:
        delta = value - mean
        squared += delta * delta
    return math.sqrt(squared / count)


def _volatility_bps(values: Sequence[float]) -> float:
    """Population standard deviation of consecutive log returns, in bps."""

    usable = [value for value in values if value > 0.0]
    if len(usable) < 3:
        return 0.0
    returns = [
        math.log(usable[index + 1] / usable[index])
        for index in range(len(usable) - 1)
    ]
    return BPS * population_stdev(returns)


def build_causal_bar_dataset(
    offers: Sequence[ScrubbedOfferTick],
    external_quotes: Sequence[ExternalQuoteTick],
    *,
    bar_seconds: int = DEFAULT_BAR_SECONDS,
    require_min_offers: int = 2,
    observed_bubble_marks: Mapping[int, tuple[ExternalQuoteTick | None, ExternalQuoteTick | None]] | None = None,
) -> CausalBarDataset:
    """Build the complete causal 5-minute bar matrix in a single O(N) pass.

    ``offers`` may arrive in any order: they are sorted once by occurrence for
    the target price stream and once by ``max(occurred, available)`` for the
    feature-activation stream.  ``external_quotes`` are sorted by the same
    effective-knowledge key.

    Alongside the feature matrix the dataset carries the multi-horizon forward
    targets (``15m``/``2h``/``1d``/``7d`` basis change and price return) and the
    six concurrent submarket spreads.  Those labels are computed strictly after
    the pass and never feed a feature.
    """

    builder = _CausalBarBuilder(
        offers,
        external_quotes,
        bar_seconds=int(bar_seconds),
        require_min_offers=int(require_min_offers),
        observed_bubble_marks=observed_bubble_marks,
    )
    return builder.run()
