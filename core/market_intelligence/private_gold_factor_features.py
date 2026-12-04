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
* the bar target price only uses offers *known* by ``t``, so a delayed
  backfill arrival can never rewrite a historical bar.

All sliding windows are incremental: each offer is inserted once, each
5-minute bucket is summarised once, and each bucket leaves a window by a
monotone pointer, so the whole pass stays ``O(N)`` in the offer and tick
count.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import islice
from operator import itemgetter
import math
from statistics import median
from typing import Any, Mapping, Sequence

FEATURE_VERSION = "private-gold-factor-v1"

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
    "USDT_TOMAN": (40_000.0, 1_000_000.0),
    "GOLD_UNION": (30_000_000.0, 250_000_000.0),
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

FEATURE_FAMILIES: tuple[str, ...] = (
    FAMILY_CALENDAR_JALALI,
    FAMILY_INTRADAY_TIME,
    FAMILY_WEEKDAY_CLOSURE,
    FAMILY_FX_TETHER_DYNAMICS,
    FAMILY_GLOBAL_GOLD_DYNAMICS,
    FAMILY_ORDER_FLOW_MICROSTRUCTURE,
    FAMILY_REGIME_AND_CARRY_PRESSURE,
    FAMILY_CAUSAL_AUTOREGRESSIVE_STATE,
)

STRUCTURAL_FAMILIES: tuple[str, ...] = FEATURE_FAMILIES[:-1]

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
    STRUCTURAL_FEATURE_NAMES + CAUSAL_AUTOREGRESSIVE_STATE_FEATURES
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
    ) -> None:
        step = int(bar_seconds)
        if step <= 0:
            raise ValueError("bar_seconds must be positive")
        self.step = step
        self.require_min_offers = max(1, int(require_min_offers))
        # Inclusive bucket-end windows: ``[t - span, t - step]``.
        self._window_15 = max(1, 1_200 // step)
        self._window_60 = max(1, 3_900 // step)
        self._window_240 = max(1, 14_400 // step)
        self._lag_15 = max(1, 900 // step)
        self._lag_60 = max(1, 3_600 // step)
        self._lag_240 = max(1, 14_400 // step)
        self._lag_1440 = max(1, 86_400 // step)
        self._snapshots: deque[_Snapshot] = deque(
            maxlen=self._lag_1440 + self._window_60 + 4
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

        if self._rows:
            first_bucket = int(self._rows[0][0]) // step + 1
            self._last_index = int(self._rows[-1][0]) // step + 1
            self._start_index = max(0, first_bucket - (self._lag_1440 + self._window_60))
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

    def _collect_target_prices(self, index: int, t: int) -> list[float]:
        """Eligible ``PAPER_NORMAL TOMORROW`` prices already known by ``t``."""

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
            if bucket < index or row[5] is None or not row[8]:
                continue
            if row[2] != TARGET_TRADE_FORM or row[3] != TARGET_SETTLEMENT:
                continue
            if row[1] > t:
                continue
            prices.append(row[5])
        self._target_pointer = pointer
        return prices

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
            prices = self._collect_target_prices(index, t)
            if len(prices) >= self.require_min_offers and snapshot.parity > 0.0:
                price = median(prices)
                basis = BPS * math.log(price / snapshot.parity)
                if abs(basis) <= MAX_PLAUSIBLE_BASIS_BPS:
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
            index += 1

        basis_by_epoch = dict(zip(bar_epochs, basis_values))
        forward: list[float] = []
        for epoch, value in zip(bar_epochs, basis_values):
            target = basis_by_epoch.get(epoch + FORWARD_LABEL_SECONDS)
            forward.append(math.nan if target is None else target - value)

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
) -> CausalBarDataset:
    """Build the complete causal 5-minute bar matrix in a single O(N) pass.

    ``offers`` may arrive in any order: they are sorted once by occurrence for
    the target price stream and once by ``max(occurred, available)`` for the
    feature-activation stream.  ``external_quotes`` are sorted by the same
    effective-knowledge key.
    """

    builder = _CausalBarBuilder(
        offers,
        external_quotes,
        bar_seconds=int(bar_seconds),
        require_min_offers=int(require_min_offers),
    )
    return builder.run()
