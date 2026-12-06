"""Stdlib-only live inference and sidecar publishing for private gold V2.

The production containers (``market-processor``, ``coin-estimator``) and the
host dashboard interpreter do not install ``numpy``/``scipy``/``lightgbm``, so
every runtime path in this module is pure Python.  LightGBM boosters are parsed
from their plain-text dumps and evaluated tree-by-tree; equivalence with
``lightgbm.Booster.predict`` is asserted by the unit tests.

Nothing here writes to the live coin-estimator model tree: the caller supplies
an explicit bundle directory and one companion sidecar path.  The published
document is ``latest-private-gold-intelligence.json`` beside
``latest-estimator-snapshot.json``; ``EstimatorSnapshotV2`` and its wire schema
are never touched.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from itertools import chain
import json
import math
import os
from pathlib import Path
import sqlite3
import statistics
import time
from typing import Any, Iterable, Mapping, Sequence

from .private_gold_bubble_reference import REFERENCE_SERIES, latest_observed_bubble, latest_quotes_at
from .private_gold_factor_features import (
    EXTERNAL_PRICE_BOUNDS,
    EXOGENOUS_STRUCTURAL_FEATURE_NAMES,
    FEATURE_FAMILY_MAP,
    FULL_FEATURE_NAMES,
    SUBMARKET_KEYS,
    SUBMARKET_SELECTORS,
    CausalBarDataset,
    ExternalQuoteTick,
    ScrubbedOfferTick,
    build_causal_bar_dataset,
)
from .private_gold_online_calibration import (
    CALIBRATION_LEDGER_FILENAME,
    PrivateGoldOnlineCalibrator,
)


LIVE_INTELLIGENCE_SCHEMA = "private_gold_live_intelligence/v1"
BUNDLE_SCHEMA = "private_gold_intelligence_bundle/v1"
INGRESS_POLICY_SCHEMA = "private_gold_ingress_submarket_policy/v1"
SIDECAR_FILENAME = "latest-private-gold-intelligence.json"
BUNDLE_DIRECTORY_NAME = "private-gold-intelligence"

DEFAULT_MARKET_STORE_PATH = "/var/lib/market-data/market-store/market-store.sqlite"

# Live cache window: eight days keeps a full weekly cycle in memory while
# staying far below the Store's own hot retention.
CACHE_WINDOW_SECONDS = 8 * 86_400
FULL_RELOAD_INTERVAL_SECONDS = 1_800
BAR_STALENESS_LIMIT_SECONDS = 3_600
QUOTE_DOWNSAMPLE_SECONDS = 30
SUBMARKET_OBSERVED_WINDOW_SECONDS = 3_600
SPREAD_CLAMP_BPS = 500.0
DEFAULT_QUARANTINE_BAND_TOMAN = 850_000
PUBLISH_MIN_INTERVAL_SECONDS = 60.0

# Pre-bar million-offset guard.  A whole-Toman ``+1M`` copycat wave inside one
# submarket must never reach the causal 5m bars, while a genuine market-wide
# re-pricing (confirmed by the physical book) must never be repaired.
DESPIKE_WINDOW_MAXLEN = 25
DESPIKE_WINDOW_SECONDS = 14_400
DESPIKE_MIN_SAMPLES = 5
MILLION_OFFSET_TOMAN = 1_000_000
MILLION_OFFSET_SPIKE_TOMAN = 620_000
MILLION_OFFSET_TOLERANCE_TOMAN = 260_000
MILLION_OFFSET_STEPS: tuple[int, ...] = (-2, -1, 1, 2)
MILLION_OFFSET_ACTIVE_GAP_SECONDS = 3_600
MILLION_OFFSET_REJECT_GAP_SECONDS = 1_800
MILLION_OFFSET_REJECT_TOMAN = 850_000
PHYSICAL_TOMORROW_SUBMARKET: tuple[str, str] = ("PHYSICAL", "TOMORROW")
PHYSICAL_MOVE_WINDOW_SECONDS = 300
PHYSICAL_MOVE_TOMAN = 550_000
CORRECTED_MILLION_OFFSET = "CORRECTED_MILLION_OFFSET"
QUARANTINED_OUTLIER = "QUARANTINED_OUTLIER"


PRIVATE_GOLD_SOURCE_CODE = "PRIVATE_GOLD_CHANNEL"
EXTERNAL_QUOTE_INSTRUMENTS: tuple[str, ...] = (
    "XAUUSD",
    "PAXG_USD_PROXY",
    "USD_HERAT",
    "USDT_IRT",
    "MELTED_GOLD_UNION",
    "COIN_IMAM",
)

HORIZONS: tuple[str, ...] = ("15m", "2h", "1d", "7d")

HORIZON_LABELS_FA: dict[str, str] = {
    "15m": "۱۵ دقیقه",
    "2h": "۲ ساعت",
    "1d": "روزانه (۲۴ ساعت)",
    "7d": "هفتگی (۷ روز)",
}

HORIZON_DIRECTION_THRESHOLDS_BPS: dict[str, float] = {
    "15m": 3.0,
    "2h": 8.0,
    "1d": 20.0,
    "7d": 50.0,
}

HORIZON_CONFIDENCE_TIERS: dict[str, str] = {
    "15m": "HIGH",
    "2h": "HIGH",
    "1d": "MEDIUM",
    "7d": "EXPERIMENTAL_7D",
}

SUBMARKET_LABELS_FA: dict[str, str] = {
    "PAPER_NORMAL_TODAY": "کاغذ روز",
    "PHYSICAL_TODAY": "نقد حاضر",
    "PHYSICAL_TOMORROW": "فیزیکی فردا",
    "PAPER_SWIM_TOMORROW": "کاغذ شنا فردا",
    "PAPER_REVERSE_TOMORROW_BUY": "معکوس فردا · خرید",
    "PAPER_REVERSE_TOMORROW_SELL": "معکوس فردا · فروش",
}

PULSE_FEATURE_NAMES: tuple[str, ...] = (
    "adaptive_pulse_2d_15m_bps",
    "adaptive_pulse_7d_15m_bps",
    "adaptive_pulse_7d_2h_bps",
    "adaptive_regime_churn_2d_vs_21d",
    "unexplained_channel_ignition_15m_bps",
    "lot3_buy_minus_sell_15m",
    "odd_10k_ending_share_15m",
    "contrarian_normal_sell_lot3_15m",
    "swim_sell_lot23_count_15m",
    "whale_physical_today_buy_lot3_60m",
)

PULSE_LABELS_FA: dict[str, str] = {
    "SPOOF_RISK": "هشدار جهش بی‌منشا / احتمال تله قیمتی",
    "ROTATION_ALERT": "چرخش الگوی سیگنال کانال",
    "BULLISH_PULSE": "پالس خرید فعال در کانال",
    "BEARISH_PULSE": "پالس فشار فروش در کانال",
    "CALM": "جریان عادی بازار",
}

# Operator-facing Persian label for every one of the ``117`` V2 model features.
# Harmonic sin/cos pairs deliberately share one label so a driver list never
# shows duplicated trigonometric jargon.  ``tests/test_private_gold_v3_calibration``
# asserts that every ``FULL_FEATURE_NAMES`` entry is covered here.
FEATURE_LABELS_FA: dict[str, str] = {
    # -- Calendar (Jalali) --------------------------------------------------
    "jalali_day_of_month": "موقعیت روز در ماه شمسی",
    "jalali_days_to_month_end": "نزدیکی به پایان ماه شمسی",
    "is_jalali_month_start_5d": "پنج روز اول ماه شمسی",
    "is_jalali_month_end_5d": "پنج روز پایانی ماه شمسی",
    "jalali_dom_sin": "چرخه هارمونیک روز ماه شمسی",
    "jalali_dom_cos": "چرخه هارمونیک روز ماه شمسی",
    "jalali_day_of_year": "موقعیت روز در سال شمسی",
    "jalali_doy_sin": "چرخه فصلی سال شمسی",
    "jalali_doy_cos": "چرخه فصلی سال شمسی",
    "gregorian_day_of_month": "روز ماه میلادی",
    # -- Intraday time ------------------------------------------------------
    "tehran_hour_float": "ساعت معاملاتی تهران",
    "tehran_tod_sin1": "چرخه ساعتی شبانه‌روز تهران",
    "tehran_tod_cos1": "چرخه ساعتی شبانه‌روز تهران",
    "tehran_tod_sin2": "چرخه ساعتی شبانه‌روز تهران",
    "tehran_tod_cos2": "چرخه ساعتی شبانه‌روز تهران",
    "is_tehran_open_session": "سشن بازگشایی صبح تهران",
    "is_tehran_bazaar_peak": "اوج معاملات ظهر بازار",
    "is_banking_settlement_cutoff": "بازه تسویه بانکی عصر",
    "is_ny_london_overlap": "هم‌پوشانی لندن و نیویورک",
    "is_tehran_night_session": "معاملات شبانه",
    # -- Weekday / closure --------------------------------------------------
    "iran_weekday": "روز هفته",
    "is_saturday": "اثر شنبه",
    "is_sunday": "اثر یکشنبه",
    "is_thursday": "پرمیوم آخر هفته پنج‌شنبه",
    "is_friday": "معاملات تعطیلات جمعه",
    "is_xau_weekend_closed": "تعطیلی آخر هفته اونس جهانی",
    "is_herat_off_hours": "خارج از ساعت رسمی هرات",
    # -- FX / Tether dynamics ----------------------------------------------
    "usdt_herat_spread_bps": "شکاف تتر به دلار هرات",
    "usdt_herat_spread_chg_60m_bps": "تغییر ۱ساعته شکاف تتر-هرات",
    "herat_ret_15m_bps": "بازده ۱۵دقیقه‌ای دلار هرات",
    "herat_ret_60m_bps": "بازده ۱ساعته دلار هرات",
    "herat_ret_240m_bps": "بازده ۴ساعته دلار هرات",
    "herat_ret_1440m_bps": "بازده ۲۴ساعته دلار هرات",
    "herat_up_shock_60m_bps": "شوک صعودی ۱ساعته دلار هرات",
    "herat_down_shock_60m_bps": "شوک نزولی ۱ساعته دلار هرات",
    "usdt_ret_15m_bps": "بازده ۱۵دقیقه‌ای تتر",
    "usdt_ret_60m_bps": "بازده ۱ساعته تتر",
    "herat_vol_60m_bps": "نوسان ۱ساعته دلار هرات",
    "herat_tomorrow_today_carry_bps": "اختلاف فردایی و نقدی هرات",
    "herat_staleness_log_sec": "کهنگی داده هرات",
    # -- GLOBAL_GOLD_DYNAMICS ----------------------------------------------
    "xau_ret_15m_bps": "بازده ۱۵دقیقه‌ای اونس جهانی",
    "xau_ret_60m_bps": "بازده ۱ساعته اونس جهانی",
    "xau_ret_240m_bps": "بازده ۴ساعته اونس جهانی",
    "xau_ret_1440m_bps": "بازده ۲۴ساعته اونس جهانی",
    "xau_up_shock_60m_bps": "شوک صعودی ۱ساعته اونس جهانی",
    "xau_down_shock_60m_bps": "شوک نزولی ۱ساعته اونس جهانی",
    "xau_vol_60m_bps": "نوسان ۱ساعته اونس جهانی",
    "paxg_xau_spread_bps": "پرمیوم طلای دیجیتال PAXG",
    "parity_ret_15m_bps": "تغییر ۱۵دقیقه‌ای پایه اونس×هرات",
    "parity_ret_60m_bps": "تغییر ۱ساعته پایه اونس×هرات",
    "parity_ret_1440m_bps": "تغییر ۲۴ساعته پایه اونس×هرات",
    "xau_staleness_log_sec": "کهنگی داده اونس جهانی",
    # -- ORDER_FLOW_MICROSTRUCTURE -----------------------------------------
    "ofi_count_15m": "جریان سفارش ۱۵دقیقه‌ای (تعداد)",
    "ofi_count_60m": "جریان سفارش ۱ساعته (تعداد)",
    "ofi_qty_15m": "جریان سفارش ۱۵دقیقه‌ای (حجم)",
    "ofi_qty_60m": "جریان سفارش ۱ساعته (حجم)",
    "offer_intensity_15m": "شدت آگهی ۱۵دقیقه‌ای",
    "offer_burst_ratio_15m_vs_240m": "رگبار آگهی ۱۵دقیقه به ۴ساعت",
    "mean_lot_qty_60m": "میانگین حجم لات ۱ساعته",
    "large_lot_share_60m": "سهم لات‌های بزرگ ۱ساعته",
    # -- REGIME_AND_CARRY_PRESSURE -----------------------------------------
    "deferred_offer_share_60m": "سهم آگهی‌های تسویه مؤجل",
    "conditional_offer_share_60m": "سهم آگهی‌های مشروط",
    "physical_share_60m": "سهم معاملات فیزیکی",
    "reverse_share_60m": "سهم معاملات معکوس",
    "swim_share_60m": "سهم معاملات شنا",
    "today_settlement_share_60m": "سهم تسویه نقدی امروز",
    "reverse_bid_ask_spread_60m_bps": "اسپرد خرید/فروش معکوس ۱ساعته",
    "coin_imam_bubble_bps": "حباب سکه امامی همکار",
    "union_to_parity_bps": "فاصله نرخ اتحادیه با پایه",
    # -- CAUSAL_AUTOREGRESSIVE_STATE ---------------------------------------
    "basis_lag_5m_bps": "پایه با تأخیر ۵دقیقه",
    "basis_lag_15m_bps": "پایه با تأخیر ۱۵دقیقه",
    "basis_lag_60m_bps": "پایه با تأخیر ۱ساعت",
    "basis_lag_240m_bps": "پایه با تأخیر ۴ساعت",
    "basis_lag_1440m_bps": "پایه با تأخیر ۲۴ساعت",
    "basis_ewma_60m_bps": "میانگین نمایی پایه ۱ساعته",
    "basis_vol_60m_bps": "نوسان پایه ۱ساعته",
    "lagged_today_tmr_carry_bps": "کرایه فردایی-نقدی با تأخیر",
    # -- MICRO_PULSE_AND_IGNITION ------------------------------------------
    "lot2_share_15m": "سهم آفرهای ۲ لاتی",
    "lot3_share_15m": "سهم آفرهای ۳ لاتی",
    "lot3_buy_minus_sell_15m": "عدم‌توازن خرید/فروش لات ۳",
    "odd_10k_ending_share_15m": "سهم ارقام پایانی غیررُند دهگان هزار",
    "rare_5k_ending_count_15m": "ارقام کمیاب ۵هزار تومانی",
    "high_digit_80_90k_sell_count_15m": "کد فروش با پایان ۸۰ و ۹۰ هزار",
    "mid_digit_30_60k_buy_count_15m": "کد خرید با پایان ۳۰ و ۶۰ هزار",
    "whale_physical_today_buy_lot3_60m": "خرید نهنگ نقد حاضر (لات ۳)",
    "reverse_buy_lot23_count_15m": "پالس خرید معکوس لات ۲ و ۳",
    "swim_sell_lot23_count_15m": "پالس فروش شنا لات ۲ و ۳",
    "contrarian_normal_sell_lot3_15m": "فروش ۳ لاتی کاغذ (تله/اسپوف)",
    "rapid_burst_lt2s_share_15m": "رگبار پیام‌های زیر ۲ ثانیه",
    "identical_motif_streak_max_15m": "طولانی‌ترین زنجیره الگوی تکراری",
    "crossed_book_count_15m": "تلاقی تهاجمی مظنه خرید و فروش",
    "unexplained_channel_ignition_15m_bps": "جهش خاموش کانال بدون حرکت اونس/هرات",
    "swim_minus_normal_spread_60m_bps": "اختلاف اسپرد شنا و کاغذ معمولی",
    "physical_tmr_minus_normal_60m_bps": "اختلاف فیزیکی فردا و کاغذ معمولی",
    "normal_tmr_minus_today_60m_bps": "اختلاف کاغذ فردا و نقد امروز",
    "odd_gram_code_count_60m": "کدهای گرمی نامتعارف توضیحات",
    # -- ADAPTIVE_ROTATING_MOTIF_SCORES ------------------------------------
    "adaptive_pulse_2d_15m_bps": "پالس تطبیقی کوتاه‌مدت (۲روزه)",
    "adaptive_pulse_7d_15m_bps": "پالس تطبیقی میان‌مدت (۷روزه)",
    "adaptive_pulse_21d_15m_bps": "پالس تطبیقی بلندمدت (۲۱روزه)",
    "adaptive_pulse_7d_2h_bps": "پالس ۲ساعته کدهای کانال",
    "adaptive_pairgram_pulse_7d_bps": "پالس جفت‌کدهای تکرارشونده ۷روزه",
    "adaptive_top_bull_intensity_15m": "شدت قوی‌ترین کد صعودی",
    "adaptive_top_bear_intensity_15m": "شدت قوی‌ترین کد نزولی",
    "adaptive_regime_churn_2d_vs_21d": "شاخص چرخش کد سیگنال کانال",
    "adaptive_pulse_periodic_7d_bps": "چرخه تکرارشونده ۷روزه کدها",
    "adaptive_matured_motif_count": "تعداد الگوهای بالغ‌شده کانال",
    # -- MULTI_SCALE_HORIZON_STATE -----------------------------------------
    "basis_zscore_7d": "فاصله حباب از میانگین ۷روزه",
    "herat_ret_3d_bps": "بازده ۳روزه دلار هرات",
    "herat_ret_7d_bps": "بازده ۷روزه دلار هرات",
    "xau_ret_3d_bps": "بازده ۳روزه اونس جهانی",
    "xau_ret_7d_bps": "بازده ۷روزه اونس جهانی",
    "usdt_ret_3d_bps": "بازده ۳روزه تتر",
    "usdt_ret_7d_bps": "بازده ۷روزه تتر",
    "usdt_herat_spread_zscore_7d": "انحراف ۷روزه شکاف تتر-هرات",
    "cum_ofi_qty_24h": "تجمع ۲۴ساعته جریان سفارش",
    "cum_lot3_imbalance_24h": "تجمع ۲۴ساعته سفارشات نهنگ",
    "cum_adaptive_pulse_24h": "تجمع ۲۴ساعته پالس‌های کانال",
    # -- MICRO_PULSE_AND_IGNITION ------------------------------------------
}

FEATURE_FAMILY_LABELS_FA: dict[str, str] = {
    "CALENDAR_JALALI": "تقویم شمسی",
    "INTRADAY_TIME": "ساعت معاملاتی",
    "WEEKDAY_CLOSURE": "روز هفته و تعطیلی",
    "FX_TETHER_DYNAMICS": "دلار هرات و تتر",
    "GLOBAL_GOLD_DYNAMICS": "اونس جهانی و طلای دیجیتال",
    "ORDER_FLOW_MICROSTRUCTURE": "ریزساختار جریان سفارش",
    "REGIME_AND_CARRY_PRESSURE": "رژیم بازار و کرایه",
    "CAUSAL_AUTOREGRESSIVE_STATE": "وضعیت خودرگرسیو پایه",
    "MICRO_PULSE_AND_IGNITION": "پالس ریزساختاری و جهش کانال",
    "ADAPTIVE_ROTATING_MOTIF_SCORES": "الگوهای چرخشی تطبیقی",
    "MULTI_SCALE_HORIZON_STATE": "وضعیت چندافقی",
}

# A driver below this absolute contribution (bps) is noise and never shown.
MIN_DRIVER_IMPACT_BPS = 0.05

CALIBRATION_DISABLED_LABEL_FA = "کالیبراسیون آنلاین غیرفعال است"
CALIBRATION_UNAVAILABLE_LABEL_FA = "کالیبراسیون آنلاین موقتاً در دسترس نیست"


class PrivateGoldIntelligenceError(RuntimeError):
    """Payload-free failure while loading a bundle or evaluating the live view."""


def _iso_utc(value: datetime | None = None) -> str:
    moment = (value or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return moment.isoformat().replace("+00:00", "Z")


def _epoch(value: datetime | str | None) -> float | None:
    """Parse one stored UTC stamp into an epoch, or ``None`` when unusable."""

    if value is None:
        return None
    if isinstance(value, datetime):
        return value.timestamp()
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _number(value: object, *, default: float = 0.0) -> float:
    """Finite float or ``default``; NaN/inf never reach the sidecar JSON."""

    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return float(default)
    return parsed if math.isfinite(parsed) else float(default)


def _integer(value: object, *, default: int = 0) -> int:
    try:
        return int(round(float(value)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return int(default)


# ---------------------------------------------------------------------------
# Stdlib LightGBM booster evaluation
# ---------------------------------------------------------------------------

# LightGBM decision-type bit flags (``include/LightGBM/tree.h``).
_DECISION_CATEGORICAL_MASK = 1
_DECISION_DEFAULT_LEFT_MASK = 2
_DECISION_MISSING_TYPE_MASK = 12
_MISSING_TYPE_ZERO = 4
_MISSING_TYPE_NAN = 8


def _split_ints(raw: str) -> tuple[int, ...]:
    return tuple(int(float(token)) for token in str(raw or "").split())


def _split_floats(raw: str) -> tuple[float, ...]:
    return tuple(float(token) for token in str(raw or "").split())


@dataclass(frozen=True, slots=True)
class _LgbmTree:
    """One parsed LightGBM tree in flat ``num_leaves`` array form.

    ``node_expectation[u]`` is the sample-weighted mean of every leaf below
    internal node ``u``.  It is computed bottom-up from the saved ``leaf_count``
    (falling back to ``leaf_weight`` and finally to uniform weights), so the
    telescoping contribution walk is exact to machine precision for any tree
    whose ``leaf_value`` already contains the learning-rate shrinkage.
    """

    num_leaves: int
    split_feature: tuple[int, ...]
    threshold: tuple[float, ...]
    decision_type: tuple[int, ...]
    default_left: tuple[bool, ...]
    left_child: tuple[int, ...]
    right_child: tuple[int, ...]
    leaf_value: tuple[float, ...]
    cat_boundaries: tuple[int, ...]
    cat_threshold: tuple[int, ...]
    leaf_count: tuple[float, ...] = ()
    node_expectation: tuple[float, ...] = ()

    def _leaf_expectation(self, child: int) -> float:
        leaf = -1 - int(child)
        if not 0 <= leaf < len(self.leaf_value):
            raise PrivateGoldIntelligenceError("booster_leaf_index_out_of_range")
        return float(self.leaf_value[leaf])

    def _leaf_weight(self, child: int) -> float:
        leaf = -1 - int(child)
        if 0 <= leaf < len(self.leaf_count):
            return max(float(self.leaf_count[leaf]), 1e-12)
        return 1e-12

    def _goes_left(self, node: int, value: object) -> bool:
        decision = self.decision_type[node]
        categorical = bool(decision & _DECISION_CATEGORICAL_MASK)
        missing_goes_left = self.default_left[node]
        numeric: float | None
        try:
            numeric = None if value is None else float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            numeric = None
        if numeric is None:
            return missing_goes_left
        missing_type = decision & _DECISION_MISSING_TYPE_MASK
        if math.isnan(numeric):
            if missing_type == _MISSING_TYPE_NAN:
                return missing_goes_left
            # LightGBM substitutes zero for NaN whenever the split was trained
            # without a NaN branch, then runs the ordinary comparison.
            numeric = 0.0
        if not categorical:
            if missing_type == _MISSING_TYPE_ZERO and numeric == 0.0:
                return missing_goes_left
            return numeric <= self.threshold[node]
        # Categorical splits store a 32-category bit mask per node index.
        category = int(numeric)
        if category < 0:
            return missing_goes_left
        boundaries = self.cat_boundaries
        if node >= len(boundaries):
            return missing_goes_left
        start = int(boundaries[node])
        end = (
            int(boundaries[node + 1])
            if node + 1 < len(boundaries)
            else len(self.cat_threshold)
        )
        mask_index = start + category // 32
        if mask_index >= end or mask_index >= len(self.cat_threshold):
            return False
        return bool(int(self.cat_threshold[mask_index]) & (1 << (category % 32)))

    def predict(self, features: Sequence[object]) -> float:
        if self.num_leaves <= 1:
            return float(self.leaf_value[0]) if self.leaf_value else 0.0
        node = 0
        steps = 0
        limit = 64 * max(1, self.num_leaves) + 1_024
        while node >= 0:
            steps += 1
            if steps > limit:
                raise PrivateGoldIntelligenceError("booster_tree_traversal_cycle")
            feature_index = int(self.split_feature[node])
            value = features[feature_index] if feature_index < len(features) else None
            node = (
                int(self.left_child[node])
                if self._goes_left(node, value)
                else int(self.right_child[node])
            )
        leaf = -1 - node
        if not 0 <= leaf < len(self.leaf_value):
            raise PrivateGoldIntelligenceError("booster_leaf_index_out_of_range")
        return float(self.leaf_value[leaf])

    def predict_and_contribute(
        self, features: Sequence[object], contribs: list[float]
    ) -> tuple[float, float]:
        """Walk one path, adding each telescoping delta into ``contribs``.

        Returns ``(leaf_value, base)`` where ``base`` is the root expectation.
        Because every step adds ``child_expectation - parent_expectation``, the
        contributions always satisfy ``base + sum(deltas) == leaf_value``.
        """

        if self.num_leaves <= 1:
            leaf_only = float(self.leaf_value[0]) if self.leaf_value else 0.0
            return (leaf_only, leaf_only)
        if not self.node_expectation:
            raise PrivateGoldIntelligenceError("booster_node_expectation_missing")
        node = 0
        base = float(self.node_expectation[0])
        steps = 0
        limit = 64 * max(1, self.num_leaves) + 1_024
        while node >= 0:
            steps += 1
            if steps > limit:
                raise PrivateGoldIntelligenceError("booster_tree_traversal_cycle")
            feature_index = int(self.split_feature[node])
            value = features[feature_index] if feature_index < len(features) else None
            next_node = (
                int(self.left_child[node])
                if self._goes_left(node, value)
                else int(self.right_child[node])
            )
            if next_node >= 0:
                if next_node >= len(self.node_expectation):
                    raise PrivateGoldIntelligenceError("booster_child_index_invalid")
                child_expectation = float(self.node_expectation[next_node])
            else:
                child_expectation = self._leaf_expectation(next_node)
            delta = child_expectation - float(self.node_expectation[node])
            if 0 <= feature_index < len(contribs):
                contribs[feature_index] += delta
            node = next_node
        leaf = -1 - node
        if not 0 <= leaf < len(self.leaf_value):
            raise PrivateGoldIntelligenceError("booster_leaf_index_out_of_range")
        return (float(self.leaf_value[leaf]), base)


def _resolve_leaf_counts(fields: Mapping[str, str], num_leaves: int) -> tuple[float, ...]:
    """Leaf sample counts with the documented ``leaf_weight``/uniform fallback."""

    for key in ("leaf_count", "leaf_weight"):
        raw = fields.get(key, "")
        values = _split_floats(raw)
        if len(values) == num_leaves and any(value > 0.0 for value in values):
            return tuple(float(value) for value in values)
    return (1.0,) * num_leaves


def _compute_node_expectations(
    num_leaves: int,
    leaf_value: tuple[float, ...],
    leaf_count: tuple[float, ...],
    left_child: tuple[int, ...],
    right_child: tuple[int, ...],
) -> tuple[float, ...]:
    """Bottom-up sample-weighted expectation of every internal node."""

    internal = num_leaves - 1
    if internal <= 0:
        return ()
    expectations = [0.0] * internal
    weights = [0.0] * internal
    resolved = [False] * internal

    def leaf_weight(child: int) -> float:
        leaf = -1 - int(child)
        if 0 <= leaf < len(leaf_count):
            return max(float(leaf_count[leaf]), 1e-12)
        return 1e-12

    def leaf_expectation(child: int) -> float:
        leaf = -1 - int(child)
        if not 0 <= leaf < len(leaf_value):
            raise PrivateGoldIntelligenceError("booster_leaf_index_out_of_range")
        return float(leaf_value[leaf])

    def resolve(node: int, depth: int) -> tuple[float, float]:
        if depth > internal:
            raise PrivateGoldIntelligenceError("booster_tree_structure_cycle")
        if not 0 <= node < internal:
            raise PrivateGoldIntelligenceError("booster_child_index_invalid")
        if resolved[node]:
            return expectations[node], weights[node]
        left = int(left_child[node])
        right = int(right_child[node])
        if left >= 0:
            left_expectation, left_weight = resolve(left, depth + 1)
        else:
            left_expectation, left_weight = leaf_expectation(left), leaf_weight(left)
        if right >= 0:
            right_expectation, right_weight = resolve(right, depth + 1)
        else:
            right_expectation, right_weight = leaf_expectation(right), leaf_weight(right)
        total_weight = left_weight + right_weight
        if total_weight > 0.0:
            expectation = (
                left_weight * left_expectation + right_weight * right_expectation
            ) / total_weight
        else:
            expectation = 0.5 * (left_expectation + right_expectation)
        expectations[node] = expectation
        weights[node] = total_weight
        resolved[node] = True
        return expectation, total_weight

    resolve(0, 0)
    return tuple(expectations)


def _build_tree(fields: Mapping[str, str]) -> _LgbmTree:
    num_leaves = int(fields.get("num_leaves", "1") or 1)
    leaf_value = _split_floats(fields.get("leaf_value", ""))
    if num_leaves <= 1:
        return _LgbmTree(
            num_leaves=max(num_leaves, 1),
            split_feature=(),
            threshold=(),
            decision_type=(),
            default_left=(),
            left_child=(),
            right_child=(),
            leaf_value=leaf_value or (0.0,),
            cat_boundaries=(),
            cat_threshold=(),
            leaf_count=(1.0,),
            node_expectation=(),
        )
    internal = num_leaves - 1
    split_feature = _split_ints(fields.get("split_feature", ""))
    threshold = _split_floats(fields.get("threshold", ""))
    decision_type = _split_ints(fields.get("decision_type", ""))
    left_child = _split_ints(fields.get("left_child", ""))
    right_child = _split_ints(fields.get("right_child", ""))
    explicit_default_left = fields.get("default_left")
    if explicit_default_left is not None:
        default_left = tuple(
            int(float(token)) != 0 for token in str(explicit_default_left).split()
        )
    else:
        default_left = tuple(
            bool(value & _DECISION_DEFAULT_LEFT_MASK) for value in decision_type
        )
    for name, values in (
        ("split_feature", split_feature),
        ("threshold", threshold),
        ("decision_type", decision_type),
        ("left_child", left_child),
        ("right_child", right_child),
        ("default_left", default_left),
    ):
        if len(values) != internal:
            raise PrivateGoldIntelligenceError(f"booster_{name}_length_invalid")
    if len(leaf_value) != num_leaves:
        raise PrivateGoldIntelligenceError("booster_leaf_value_length_invalid")
    leaf_count = _resolve_leaf_counts(fields, num_leaves)
    return _LgbmTree(
        num_leaves=num_leaves,
        split_feature=split_feature,
        threshold=threshold,
        decision_type=decision_type,
        default_left=default_left,
        left_child=left_child,
        right_child=right_child,
        leaf_value=leaf_value,
        cat_boundaries=_split_ints(fields.get("cat_boundaries", "")),
        cat_threshold=_split_ints(fields.get("cat_threshold", "")),
        leaf_count=leaf_count,
        node_expectation=_compute_node_expectations(
            num_leaves, leaf_value, leaf_count, left_child, right_child
        ),
    )


class StdlibLightGbmBooster:
    """A pure-Python evaluator for a LightGBM plain-text booster dump.

    LightGBM already bakes the learning rate (``shrinkage``) into every saved
    ``leaf_value``; a prediction is therefore the plain sum of the selected
    leaf value of every tree.
    """

    __slots__ = ("_trees", "_feature_names", "_max_feature_idx")

    def __init__(
        self,
        *,
        trees: Sequence[_LgbmTree],
        feature_names: Sequence[str] = (),
        max_feature_idx: int = 0,
    ) -> None:
        self._trees = tuple(trees)
        self._feature_names = tuple(feature_names)
        self._max_feature_idx = int(max_feature_idx)

    # -- construction -----------------------------------------------------
    @classmethod
    def from_text(cls, text: str) -> "StdlibLightGbmBooster":
        header: dict[str, str] = {}
        trees: list[_LgbmTree] = []
        current: dict[str, str] | None = None
        finished = False
        for raw_line in str(text).splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("Tree="):
                if current is not None:
                    trees.append(_build_tree(current))
                current = {}
                continue
            if line.startswith("end of trees") or ("=" not in line and current is not None):
                # ``end of trees`` / ``feature_importances:`` / ``parameters:``
                # and every other non key/value trailer end the tree section.
                if current is not None:
                    trees.append(_build_tree(current))
                    current = None
                finished = True
                break
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if current is None:
                header[key] = value
            else:
                current[key] = value
        if not finished and current is not None:
            trees.append(_build_tree(current))
        if not trees:
            raise PrivateGoldIntelligenceError("booster_has_no_trees")
        num_class = int(header.get("num_class", "1") or 1)
        num_tree_per_iteration = int(header.get("num_tree_per_iteration", "1") or 1)
        if num_class != 1 or num_tree_per_iteration != 1:
            raise PrivateGoldIntelligenceError("booster_multiclass_unsupported")
        return cls(
            trees=trees,
            feature_names=tuple(str(header.get("feature_names", "")).split()),
            max_feature_idx=int(header.get("max_feature_idx", "0") or 0),
        )

    @classmethod
    def from_file(cls, path: str | Path) -> "StdlibLightGbmBooster":
        try:
            text = Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            raise PrivateGoldIntelligenceError("booster_file_unreadable") from exc
        return cls.from_text(text)

    # -- properties -------------------------------------------------------
    @property
    def tree_count(self) -> int:
        return len(self._trees)

    @property
    def feature_names(self) -> tuple[str, ...]:
        return self._feature_names

    @property
    def max_feature_idx(self) -> int:
        return self._max_feature_idx

    # -- evaluation -------------------------------------------------------
    def predict_row(self, features: Sequence[object]) -> float:
        total = 0.0
        for tree in self._trees:
            total += tree.predict(features)
        return total

    def predict_rows(self, rows: Iterable[Sequence[object]]) -> list[float]:
        return [self.predict_row(row) for row in rows]

    def predict_with_contributions(
        self, features: Sequence[object], num_features: int | None = None
    ) -> tuple[float, float, list[float]]:
        """Exact additive decomposition of one row: ``(prediction, base, contribs)``.

        ``base + sum(contribs) == prediction`` holds for every booster, because
        each tree contributes a telescoping path decomposition whose base is the
        root expectation and whose deltas are attributed to the split feature.
        """

        width = max(int(num_features or 0), len(features), self._max_feature_idx + 1)
        contribs = [0.0] * width
        total_prediction = 0.0
        total_base = 0.0
        for tree in self._trees:
            leaf, base = tree.predict_and_contribute(features, contribs)
            total_prediction += leaf
            total_base += base
        return (total_prediction, total_base, contribs)


# ---------------------------------------------------------------------------
# Promoted bundle
# ---------------------------------------------------------------------------


def _model_filename(name: str) -> str:
    return f"{name}.txt"


class PrivateGoldIntelligenceBundle:
    """A promoted V2 intelligence bundle: manifest plus parsed boosters."""

    __slots__ = (
        "directory",
        "manifest",
        "structural_feature_names",
        "full_feature_names",
        "submarket_feature_names",
        "horizons",
        "submarkets",
        "model_b_uses_ar1_init_score",
        "model_files",
        "_model_b",
        "_forecast_models",
        "_price_return_models",
        "_submarket_models",
        "_submarket_fallbacks",
    )

    def __init__(
        self,
        *,
        directory: Path,
        manifest: Mapping[str, Any],
        model_files: Mapping[str, str],
        model_b: StdlibLightGbmBooster | None,
        forecast_models: Mapping[str, StdlibLightGbmBooster],
        price_return_models: Mapping[str, StdlibLightGbmBooster],
        submarket_models: Mapping[str, StdlibLightGbmBooster],
        submarket_fallbacks: Mapping[str, tuple[float, float]],
    ) -> None:
        self.directory = Path(directory)
        self.manifest = dict(manifest)
        structural = manifest.get("structural_feature_names")
        self.structural_feature_names = tuple(
            structural
            if isinstance(structural, (list, tuple))
            else EXOGENOUS_STRUCTURAL_FEATURE_NAMES
        )
        full = manifest.get("full_feature_names")
        self.full_feature_names = tuple(
            full if isinstance(full, (list, tuple)) else FULL_FEATURE_NAMES
        )
        submarket_features = manifest.get("submarket_feature_names")
        self.submarket_feature_names = tuple(
            submarket_features
            if isinstance(submarket_features, (list, tuple))
            else list(EXOGENOUS_STRUCTURAL_FEATURE_NAMES) + ["lagged_today_tmr_carry_bps"]
        )
        horizons = manifest.get("horizons")
        self.horizons = tuple(
            str(item)
            for item in (horizons if isinstance(horizons, (list, tuple)) else HORIZONS)
        )
        submarkets = manifest.get("submarkets")
        self.submarkets = dict(submarkets) if isinstance(submarkets, Mapping) else {}
        self.model_b_uses_ar1_init_score = bool(
            manifest.get("model_b_uses_ar1_init_score", True)
        )
        self.model_files = dict(model_files)
        self._model_b = model_b
        self._forecast_models = dict(forecast_models)
        self._price_return_models = dict(price_return_models)
        self._submarket_models = dict(submarket_models)
        self._submarket_fallbacks = dict(submarket_fallbacks)

    # -- loading ----------------------------------------------------------
    @classmethod
    def from_directory(cls, directory: str | Path) -> "PrivateGoldIntelligenceBundle":
        root = Path(directory)
        manifest_path = root / "bundle_manifest.json"
        try:
            raw = manifest_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise PrivateGoldIntelligenceError("bundle_manifest_missing") from exc
        try:
            manifest = json.loads(raw)
        except ValueError as exc:
            raise PrivateGoldIntelligenceError("bundle_manifest_invalid") from exc
        if not isinstance(manifest, Mapping):
            raise PrivateGoldIntelligenceError("bundle_manifest_invalid")
        if str(manifest.get("schema_version") or "") != BUNDLE_SCHEMA:
            raise PrivateGoldIntelligenceError("bundle_manifest_schema_unsupported")
        declared = manifest.get("models")
        models: Mapping[str, Any] = declared if isinstance(declared, Mapping) else {}
        files: dict[str, str] = {}

        def load(name: str) -> StdlibLightGbmBooster | None:
            filename = str(models.get(name) or _model_filename(name))
            path = root / filename
            if not path.is_file():
                return None
            files[name] = filename
            return StdlibLightGbmBooster.from_file(path)

        model_b = load("model_b_nowcast")
        forecast: dict[str, StdlibLightGbmBooster] = {}
        price_return: dict[str, StdlibLightGbmBooster] = {}
        submarket_models: dict[str, StdlibLightGbmBooster] = {}
        submarket_fallbacks: dict[str, tuple[float, float]] = {}
        submarkets = manifest.get("submarkets")
        submarket_meta = submarkets if isinstance(submarkets, Mapping) else {}
        for horizon in HORIZONS:
            model = load(f"model_forecast_{horizon}")
            if model is not None:
                forecast[horizon] = model
            model = load(f"model_price_ret_{horizon}")
            if model is not None:
                price_return[horizon] = model
        for key in SUBMARKET_KEYS:
            block = submarket_meta.get(key)
            block = block if isinstance(block, Mapping) else {}
            if str(block.get("model") or "") == "fallback_median_plus_carry_linear":
                submarket_fallbacks[key] = (
                    _number(block.get("carry_intercept"), default=0.0),
                    _number(block.get("carry_slope"), default=0.0),
                )
                continue
            model = load(f"submarket_{key}")
            if model is not None:
                submarket_models[key] = model
        return cls(
            directory=root,
            manifest=manifest,
            model_files=files,
            model_b=model_b,
            forecast_models=forecast,
            price_return_models=price_return,
            submarket_models=submarket_models,
            submarket_fallbacks=submarket_fallbacks,
        )

    # -- metadata ---------------------------------------------------------
    @property
    def feature_version(self) -> str | None:
        value = self.manifest.get("feature_version")
        return None if value is None else str(value)

    @property
    def model_version(self) -> str | None:
        value = self.manifest.get("model_version")
        return None if value is None else str(value)

    @property
    def promoted_at_utc(self) -> str | None:
        value = self.manifest.get("promoted_at_utc")
        return None if value is None else str(value)

    @property
    def has_nowcast(self) -> bool:
        return self._model_b is not None

    def describe(self) -> dict[str, Any]:
        return {
            "schema_version": str(self.manifest.get("schema_version") or BUNDLE_SCHEMA),
            "feature_version": self.feature_version,
            "model_version": self.model_version,
            "promoted_at_utc": self.promoted_at_utc,
            "nowcast_available": self.has_nowcast,
            "horizons": list(self.horizons),
            "submarket_models": sorted(self._submarket_models),
            "submarket_fallbacks": sorted(self._submarket_fallbacks),
            "model_files": dict(self.model_files),
        }

    # -- inference --------------------------------------------------------
    def _vector(self, names: Sequence[str], row: Mapping[str, Any]) -> list[float]:
        return [_number(row.get(name), default=math.nan) for name in names]

    def nowcast_basis_bps(self, row: Mapping[str, Any]) -> float:
        """Nowcast V2 basis; Model B was trained on ``basis_lag_5m_bps``."""
        anchor = _number(row.get("basis_lag_5m_bps"), default=0.0)
        if self._model_b is None:
            return anchor
        innovation = _number(
            self._model_b.predict_row(self._vector(self.full_feature_names, row)),
            default=math.nan,
        )
        if not math.isfinite(innovation):
            return anchor
        return anchor + innovation if self.model_b_uses_ar1_init_score else innovation

    def horizon_basis_change_bps(self, horizon: str, row: Mapping[str, Any]) -> float:
        model = self._forecast_models.get(str(horizon))
        if model is None:
            return 0.0
        return _number(
            model.predict_row(self._vector(self.full_feature_names, row)), default=0.0
        )

    def horizon_price_return_bps(self, horizon: str, row: Mapping[str, Any]) -> float:
        model = self._price_return_models.get(str(horizon))
        if model is None:
            # Older bundles promoted only the basis-change models; the price
            # return forecast then falls back to ``model_forecast_<horizon>``.
            model = self._forecast_models.get(str(horizon))
        if model is None:
            return 0.0
        return _number(
            model.predict_row(self._vector(self.full_feature_names, row)), default=0.0
        )

    # -- attributed inference ---------------------------------------------
    def nowcast_innovation_contributions(
        self, row: Mapping[str, Any]
    ) -> tuple[float, float, list[float]]:
        """Model-B innovation plus its exact per-feature decomposition."""

        width = len(self.full_feature_names)
        if self._model_b is None:
            return (0.0, 0.0, [0.0] * width)
        prediction, base, contribs = self._model_b.predict_with_contributions(
            self._vector(self.full_feature_names, row), width
        )
        if not math.isfinite(prediction):
            return (0.0, 0.0, [0.0] * width)
        return (float(prediction), float(base), contribs)

    def horizon_price_return_contributions(
        self, horizon: str, row: Mapping[str, Any]
    ) -> tuple[str | None, float, list[float]]:
        """Price-return model for one horizon, falling back to the basis model."""

        width = len(self.full_feature_names)
        for name, models in (
            (f"model_price_ret_{horizon}", self._price_return_models),
            (f"model_forecast_{horizon}", self._forecast_models),
        ):
            model = models.get(str(horizon))
            if model is None:
                continue
            prediction, _base, contribs = model.predict_with_contributions(
                self._vector(self.full_feature_names, row), width
            )
            if not math.isfinite(prediction):
                return (name, 0.0, [0.0] * width)
            return (name, float(prediction), contribs)
        return (None, 0.0, [0.0] * width)

    def submarket_spread_bps(self, key: str, row: Mapping[str, Any]) -> float:
        model = self._submarket_models.get(str(key))
        if model is not None:
            return _number(
                model.predict_row(self._vector(self.submarket_feature_names, row)),
                default=0.0,
            )
        fallback = self._submarket_fallbacks.get(str(key))
        if fallback is not None:
            intercept, slope = fallback
            carry = _number(row.get("lagged_today_tmr_carry_bps"), default=0.0)
            return intercept + slope * carry
        block = self.submarkets.get(str(key))
        block = block if isinstance(block, Mapping) else {}
        return _number(block.get("median_spread_bps"), default=0.0)

    def quarantine_band_toman(self, key: str) -> int:
        """Ingress quarantine band published for one submarket."""

        block = self.submarkets.get(str(key))
        block = block if isinstance(block, Mapping) else {}
        ingress = block.get("ingress")
        ingress = ingress if isinstance(ingress, Mapping) else {}
        for candidate in (
            ingress.get("quarantine_floor_toman"),
            block.get("quarantine_floor_toman"),
        ):
            if candidate is not None:
                return _integer(candidate, default=DEFAULT_QUARANTINE_BAND_TOMAN)
        mae_toman = _number(block.get("mae_toman"), default=0.0)
        if mae_toman > 0.0:
            return int(max(520_000, min(850_000, round(4.5 * mae_toman))))
        return DEFAULT_QUARANTINE_BAND_TOMAN


# ---------------------------------------------------------------------------
# Persian driver attribution
# ---------------------------------------------------------------------------


def top_feature_drivers(
    feature_names: Sequence[str],
    contribs: Sequence[float],
    reference_price_toman: float,
    *,
    limit: int = 4,
) -> list[dict[str, Any]]:
    """Rank the strongest signed contributions and localise them in Persian.

    Harmonic sin/cos aliases share one ``label_fa`` and are merged into a single
    row whose ``impact_bps`` is the signed sum of the pair, so an operator never
    sees ``jalali_dom_sin``/``jalali_dom_cos`` counted as two separate drivers.
    """

    grouped: dict[str, dict[str, Any]] = {}
    for name, raw_value in zip(feature_names, contribs):
        key = str(name)
        label = FEATURE_LABELS_FA.get(key, key)
        family = str(FEATURE_FAMILY_MAP.get(key, "") or "")
        entry = grouped.get(label)
        if entry is None:
            entry = {
                "label_fa": label,
                "features": [],
                "family": family,
                "family_label_fa": FEATURE_FAMILY_LABELS_FA.get(family, ""),
                "impact": 0.0,
            }
            grouped[label] = entry
        entry["features"].append(key)
        if family and not entry["family"]:
            entry["family"] = family
            entry["family_label_fa"] = FEATURE_FAMILY_LABELS_FA.get(family, "")
        entry["impact"] += _number(raw_value, default=0.0)
    ranked = [entry for entry in grouped.values() if abs(entry["impact"]) >= MIN_DRIVER_IMPACT_BPS]
    ranked.sort(key=lambda entry: abs(entry["impact"]), reverse=True)
    price = _number(reference_price_toman, default=0.0)
    drivers: list[dict[str, Any]] = []
    for entry in ranked[: max(int(limit), 1)]:
        impact = float(entry["impact"])
        drivers.append(
            {
                "label_fa": entry["label_fa"],
                "features": entry["features"],
                "family": entry["family"],
                "family_label_fa": entry["family_label_fa"],
                "impact_bps": round(impact, 2),
                "impact_toman": int(round(price * impact / 10_000.0)),
                "direction": "UP" if impact > 0 else "DOWN",
            }
        )
    return drivers


# ---------------------------------------------------------------------------
# Live incremental SQLite reader / evaluator
# ---------------------------------------------------------------------------


def _utc_stamp(epoch: float) -> str:
    return (
        datetime.fromtimestamp(float(epoch), timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _attributes(raw: object) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        parsed = json.loads(str(raw or "{}"))
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _offer_tick(row: Sequence[Any]) -> ScrubbedOfferTick | None:
    """Classify one stored private offer into a causal scrub tick."""

    occurred = _epoch(row[1])
    available = _epoch(row[2])
    price = _number(row[6], default=math.nan)
    if occurred is None or available is None:
        return None
    if not math.isfinite(price) or price <= 0.0:
        return None
    attributes = _attributes(row[10])
    quality_state = str(row[9] or "").strip().upper()
    conditional_reason = str(attributes.get("conditional_reason") or "").strip().upper()
    deferred: str | None
    clean_price: int | None
    if quality_state == "REJECTED":
        status = "QUARANTINED_OUTLIER"
        clean_price = None
        eligible = False
        deferred = None
    elif conditional_reason == "DEFERRED_SETTLEMENT_NOTE":
        status = "TAGGED_DEFERRED_SETTLEMENT"
        clean_price = int(round(price))
        eligible = False
        deferred = "SATURDAY"
    elif bool(row[8]):
        status = "TAGGED_CONDITIONAL_OFFER"
        clean_price = int(round(price))
        eligible = False
        deferred = None
    else:
        status = "CLEAN"
        clean_price = int(round(price))
        eligible = True
        deferred = None
    return ScrubbedOfferTick(
        occurred_epoch=occurred,
        available_epoch=max(available, occurred),
        trade_form=str(row[3] or "").strip().upper(),
        settlement=str(row[4] or "").strip().upper(),
        side=str(row[5] or "").strip().upper(),
        clean_price_toman=clean_price,
        quantity=max(_number(row[7], default=0.0), 0.0),
        scrub_status=status,
        is_ml_spot_eligible=eligible,
        deferred_day_tag=deferred,
    )


def _million_offset_candidate(price: float, center: float) -> float | None:
    """The unique whole-Toman ``+-1M`` repair of ``price`` nearest ``center``."""

    candidates: list[float] = []
    for step in MILLION_OFFSET_STEPS:
        candidate = float(price) - step * MILLION_OFFSET_TOMAN
        if abs(candidate - center) <= MILLION_OFFSET_TOLERANCE_TOMAN:
            candidates.append(candidate)
    return candidates[0] if len(candidates) == 1 else None


def _physical_tomorrow_moved(
    window: Sequence[tuple[float, float]], moment: float, direction: int
) -> bool:
    """True when ``PHYSICAL TOMORROW`` moved the same way within five minutes."""

    if direction == 0 or not window:
        return False
    recent = [price for epoch, price in window if epoch >= moment - PHYSICAL_MOVE_WINDOW_SECONDS]
    older = [price for epoch, price in window if epoch < moment - PHYSICAL_MOVE_WINDOW_SECONDS]
    if not recent or not older:
        return False
    jump = float(statistics.median(recent)) - float(statistics.median(older))
    if direction > 0 and jump >= PHYSICAL_MOVE_TOMAN:
        return True
    if direction < 0 and jump <= -PHYSICAL_MOVE_TOMAN:
        return True
    return False


def despike_million_offset_offers(
    offers: Sequence[ScrubbedOfferTick],
    quotes: Sequence[ExternalQuoteTick] | None = None,
) -> list[ScrubbedOfferTick]:
    """Repair or quarantine single-submarket ``+-1M`` bursts before the bars.

    The walk is strictly chronological and O(N): a small per-submarket rolling
    window of accepted clean prices is the only state, so replaying the same
    slice always yields the same bars.
    """

    ordered = sorted(offers, key=lambda tick: (tick.occurred_epoch, tick.available_epoch))
    ordered_quotes = (
        sorted(quotes, key=lambda q: (q.occurred_epoch, q.available_epoch))
        if quotes
        else []
    )
    q_idx = 0
    xau_win: deque[tuple[float, float]] = deque(maxlen=DESPIKE_WINDOW_MAXLEN)
    fx_win: deque[tuple[float, float]] = deque(maxlen=DESPIKE_WINDOW_MAXLEN)
    mesghal_factor = (4.6083 * 0.705) / 31.1034768
    windows: dict[tuple[str, str], deque[tuple[float, float]]] = {}
    physical: deque[tuple[float, float]] = deque(maxlen=DESPIKE_WINDOW_MAXLEN)
    output: list[ScrubbedOfferTick] = []
    for tick in ordered:
        moment = float(tick.occurred_epoch)
        while q_idx < len(ordered_quotes) and ordered_quotes[q_idx].occurred_epoch <= moment:
            qt = ordered_quotes[q_idx]
            q_idx += 1
            if qt.series in {"XAUUSD", "PAXG"}:
                xau_win.append((qt.occurred_epoch, qt.price))
            elif qt.series in {"HERAT_TOMORROW", "USDT_TOMAN"}:
                fx_win.append((qt.occurred_epoch, qt.price))
        key = (str(tick.trade_form), str(tick.settlement))
        window = windows.setdefault(key, deque(maxlen=DESPIKE_WINDOW_MAXLEN))
        price = tick.clean_price_toman
        if not tick.is_ml_spot_eligible or price is None or price <= 0:
            output.append(tick)
            continue
        cutoff = moment - DESPIKE_WINDOW_SECONDS
        while window and window[0][0] < cutoff:
            window.popleft()
        while physical and physical[0][0] < cutoff:
            physical.popleft()
        while xau_win and xau_win[0][0] < cutoff:
            xau_win.popleft()
        while fx_win and fx_win[0][0] < cutoff:
            fx_win.popleft()
        if len(window) >= DESPIKE_MIN_SAMPLES:
            last_epoch = window[-1][0]
            center = float(statistics.median(entry[1] for entry in window))
            offset = float(price) - center
            active_gap = moment - last_epoch
            if len(xau_win) >= 4 and len(fx_win) >= 4:
                xp = [p for _, p in xau_win]
                fp = [p for _, p in fx_win]
                p_jump = (
                    statistics.median(xp[-2:]) * statistics.median(fp[-2:])
                    - statistics.median(xp[:-2]) * statistics.median(fp[:-2])
                ) * mesghal_factor
                companion_moved = (offset > 0 and p_jump >= 500_000.0) or (
                    offset < 0 and p_jump <= -500_000.0
                )
            else:
                companion_moved = _physical_tomorrow_moved(
                    physical, moment, 1 if offset > 0 else -1
                )
            if (
                center > 0.0
                and active_gap <= MILLION_OFFSET_ACTIVE_GAP_SECONDS
                and abs(offset) >= MILLION_OFFSET_SPIKE_TOMAN
                and not companion_moved
            ):
                repaired = _million_offset_candidate(float(price), center)
                if repaired is not None:
                    window.append((moment, repaired))
                    if key == PHYSICAL_TOMORROW_SUBMARKET:
                        physical.append((moment, repaired))
                    output.append(
                        replace(
                            tick,
                            clean_price_toman=int(round(repaired)),
                            scrub_status=CORRECTED_MILLION_OFFSET,
                        )
                    )
                    continue
                if (
                    active_gap <= MILLION_OFFSET_REJECT_GAP_SECONDS
                    and abs(offset) >= MILLION_OFFSET_REJECT_TOMAN
                ):
                    output.append(
                        replace(
                            tick,
                            clean_price_toman=None,
                            scrub_status=QUARANTINED_OUTLIER,
                            is_ml_spot_eligible=False,
                        )
                    )
                    continue
        window.append((moment, float(price)))
        if key == PHYSICAL_TOMORROW_SUBMARKET:
            physical.append((moment, float(price)))
        output.append(tick)
    return output


def _quote_series(
    instrument: str,
    settlement_term: str,
    price_unit: str,
    price: float,
) -> tuple[str | None, float]:
    """Map one stored external quote to the factor-model series vocabulary."""

    instrument = str(instrument or "").strip().upper()
    settlement = str(settlement_term or "").strip().upper()
    unit = str(price_unit or "").strip().upper()
    if instrument == "XAUUSD":
        return "XAUUSD", price
    if instrument == "PAXG_USD_PROXY":
        return "PAXG", price
    if instrument == "USDT_IRT":
        return "USDT_TOMAN", price
    if instrument == "USD_HERAT":
        return ("HERAT_TODAY" if settlement == "TODAY" else "HERAT_TOMORROW"), price
    if instrument == "MELTED_GOLD_UNION":
        return "GOLD_UNION", price
    if instrument == "COIN_IMAM":
        scaled = price * 1_000.0 if unit == "PROJECT_THOUSAND_TOMAN" else price
        return "COIN_IMAM_TOMAN", scaled
    return None, price


def classify_syndicate_pulse(row: Mapping[str, Any]) -> dict[str, Any]:
    """Concise Persian pulse classification from the causal feature row."""

    values = {name: round(_number(row.get(name)), 4) for name in PULSE_FEATURE_NAMES}
    ignition = abs(values["unexplained_channel_ignition_15m_bps"])
    if ignition >= 20.0 and (
        values["contrarian_normal_sell_lot3_15m"] >= 2
        or values["swim_sell_lot23_count_15m"] >= 2
    ):
        alert = "SPOOF_RISK"
    elif values["adaptive_regime_churn_2d_vs_21d"] >= 0.85:
        alert = "ROTATION_ALERT"
    elif (
        values["adaptive_pulse_2d_15m_bps"] >= 1.5
        or values["whale_physical_today_buy_lot3_60m"] >= 2
    ):
        alert = "BULLISH_PULSE"
    elif values["adaptive_pulse_2d_15m_bps"] <= -1.5:
        alert = "BEARISH_PULSE"
    else:
        alert = "CALM"
    return {
        **values,
        "alert_level": alert,
        "label_fa": PULSE_LABELS_FA[alert],
    }


class LivePrivateGoldIntelligenceEngine:
    """Bounded, incremental live evaluator over ``market_observations``.

    The engine keeps a rolling eight-day in-memory cache keyed by
    ``market_observations.id`` so each cycle only reads new rows, rebuilds the
    causal bar matrix, and returns the newest bar's V2 intelligence.  High
    frequency external ticks are collapsed into 30-second buckets before the
    bar build so a busy USDT feed stays affordable.
    """

    def __init__(
        self,
        bundle: PrivateGoldIntelligenceBundle,
        connection: sqlite3.Connection,
        *,
        cache_window_seconds: float = CACHE_WINDOW_SECONDS,
        reload_interval_seconds: float = FULL_RELOAD_INTERVAL_SECONDS,
        clock: Any = time.time,
        calibrator: PrivateGoldOnlineCalibrator | None = None,
    ) -> None:
        self._bundle = bundle
        self._connection = connection
        self._cache_window_seconds = float(cache_window_seconds)
        self._reload_interval_seconds = float(reload_interval_seconds)
        self._clock = clock
        self._calibrator = calibrator
        self._offers: dict[int, ScrubbedOfferTick] = {}
        self._quotes: dict[int, ExternalQuoteTick] = {}
        self._bubble_quote_ids: set[int] = set()
        self._bubble_quote_seeds: list[ExternalQuoteTick] = []
        self._last_rowid = 0
        self._last_reload_epoch = 0.0
        self._downsampled_quote_count = 0

    # -- cache ------------------------------------------------------------
    @property
    def last_rowid(self) -> int:
        return self._last_rowid

    @staticmethod
    def _despike_million_offset_offers(
        offers: Sequence[ScrubbedOfferTick],
        quotes: Sequence[ExternalQuoteTick] | None = None,
    ) -> list[ScrubbedOfferTick]:
        """Repair or quarantine ``+-1M`` bursts before the causal bars."""

        return despike_million_offset_offers(offers, quotes)

    @property
    def cached_offer_count(self) -> int:
        return len(self._offers)

    @property
    def cached_quote_count(self) -> int:
        return len(self._quotes)

    @property
    def downsampled_quote_count(self) -> int:
        return self._downsampled_quote_count

    def _max_observation_id(self) -> int:
        row = self._connection.execute(
            "SELECT COALESCE(MAX(id),0) FROM market_observations"
        ).fetchone()
        return int(row[0] or 0) if row is not None else 0

    def _load_offers(
        self, *, floor_stamp: str, as_of_stamp: str, since_rowid: int
    ) -> None:
        statement = """
        SELECT id,event_time_utc,available_at_utc,trade_form,settlement_term,side,
               price_num,quantity_num,is_conditional,quality_state,attributes_json
        FROM market_observations
        WHERE source_code = ?
          AND instrument = 'MELTED_GOLD_PRIVATE'
          AND event_type = 'OFFER'
          AND event_time_utc >= ?
          AND available_at_utc <= ?
        """
        parameters: list[Any] = [PRIVATE_GOLD_SOURCE_CODE, floor_stamp, as_of_stamp]
        if since_rowid > 0:
            statement += " AND id > ?"
            parameters.append(int(since_rowid))
        statement += " ORDER BY id"
        for row in self._connection.execute(statement, tuple(parameters)).fetchall():
            tick = _offer_tick(row)
            if tick is not None:
                self._offers[int(row[0])] = tick

    def _load_quotes(
        self, *, floor_stamp: str, as_of_stamp: str, since_rowid: int
    ) -> None:
        placeholders = ",".join("?" for _ in EXTERNAL_QUOTE_INSTRUMENTS)
        statement = f"""
        SELECT id,event_time_utc,available_at_utc,instrument,settlement_term,
               price_num,price_unit
        FROM market_observations
        WHERE quality_state = 'ELIGIBLE'
          AND event_type IN ('REFERENCE', 'QUOTE', 'OFFER')
          AND instrument IN ({placeholders})
          AND event_time_utc >= ?
          AND available_at_utc <= ?
        """
        parameters: list[Any] = [
            *EXTERNAL_QUOTE_INSTRUMENTS,
            floor_stamp,
            as_of_stamp,
        ]
        if since_rowid > 0:
            statement += " AND id > ?"
            parameters.append(int(since_rowid))
        statement += " ORDER BY id"
        for row in self._connection.execute(statement, tuple(parameters)).fetchall():
            occurred = _epoch(row[1])
            available = _epoch(row[2])
            price = _number(row[5], default=math.nan)
            if occurred is None or available is None:
                continue
            if not math.isfinite(price) or price <= 0.0:
                continue
            series, scaled = _quote_series(str(row[3]), str(row[4]), str(row[6]), price)
            if series is None or not math.isfinite(scaled) or scaled <= 0.0:
                continue
            quote_id = int(row[0])
            self._quotes[quote_id] = ExternalQuoteTick(
                occurred_epoch=occurred,
                available_epoch=max(available, occurred),
                series=series,
                price=scaled,
            )
            if series == "XAUUSD" or (
                str(row[3]) == "USD_HERAT" and str(row[4]) in {"TODAY", "TOMORROW"}
            ):
                self._bubble_quote_ids.add(quote_id)
            else:
                self._bubble_quote_ids.discard(quote_id)

    def _load_bubble_quote_seeds(self, floor_stamp: str, as_of_stamp: str) -> None:
        """Seed the last exact reference marks before the rolling live cache."""

        self._bubble_quote_seeds = []
        for instrument, term, series in (
            ("XAUUSD", "", "XAUUSD"), ("USD_HERAT", "TODAY", "HERAT_TODAY"),
            ("USD_HERAT", "TOMORROW", "HERAT_TOMORROW"),
        ):
            filter_term = "AND settlement_term = ?" if term else ""
            row = self._connection.execute(
                f"""
                SELECT event_time_utc, available_at_utc, price_num
                FROM market_observations
                WHERE quality_state = 'ELIGIBLE' AND instrument = ?
                  AND event_type IN ('REFERENCE', 'QUOTE', 'OFFER')
                  {filter_term} AND event_time_utc < ? AND available_at_utc <= ?
                  AND price_num BETWEEN ? AND ?
                ORDER BY event_time_utc DESC, available_at_utc DESC, id DESC
                LIMIT 1
                """,
                (instrument, *((term,) if term else ()), floor_stamp, as_of_stamp,
                 *EXTERNAL_PRICE_BOUNDS[series]),
            ).fetchone()
            if row is not None:
                occurred, available = _epoch(row[0]), _epoch(row[1])
                if occurred is not None and available is not None:
                    self._bubble_quote_seeds.append(ExternalQuoteTick(occurred, available, series, float(row[2])))

    def _refresh(self, as_of_epoch: float) -> None:
        max_id = self._max_observation_id()
        full_reload = (
            self._last_rowid <= 0
            or max_id < self._last_rowid
            or (self._clock() - self._last_reload_epoch) >= self._reload_interval_seconds
        )
        if full_reload:
            self._offers.clear()
            self._quotes.clear()
            self._bubble_quote_ids.clear()
            self._last_rowid = 0
        floor_stamp = _utc_stamp(as_of_epoch - self._cache_window_seconds)
        as_of_stamp = _utc_stamp(as_of_epoch)
        since_rowid = 0 if full_reload else self._last_rowid
        self._load_offers(
            floor_stamp=floor_stamp, as_of_stamp=as_of_stamp, since_rowid=since_rowid
        )
        self._load_quotes(
            floor_stamp=floor_stamp, as_of_stamp=as_of_stamp, since_rowid=since_rowid
        )
        if full_reload:
            self._load_bubble_quote_seeds(floor_stamp, as_of_stamp)
        self._last_rowid = max(max_id, self._last_rowid)
        self._last_reload_epoch = self._clock()
        floor_epoch = as_of_epoch - self._cache_window_seconds
        self._offers = {
            key: tick
            for key, tick in self._offers.items()
            if tick.occurred_epoch >= floor_epoch
        }
        expired = [
            self._quotes[key] for key in self._bubble_quote_ids
            if self._quotes[key].occurred_epoch < floor_epoch
        ]
        if expired:
            _, previous_marks = next(latest_quotes_at(
                (as_of_epoch,), chain(self._bubble_quote_seeds, expired), REFERENCE_SERIES,
            ))
            self._bubble_quote_seeds = list(previous_marks.values())
        self._quotes = {
            key: tick
            for key, tick in self._quotes.items()
            if tick.occurred_epoch >= floor_epoch
        }
        self._bubble_quote_ids.intersection_update(self._quotes)

    def _downsampled_quotes(self) -> list[ExternalQuoteTick]:
        """Collapse cached external ticks into 30-second buckets."""

        buckets: dict[tuple[str, int], list[ExternalQuoteTick]] = {}
        for tick in self._quotes.values():
            key = (
                tick.series,
                int(tick.effective_known_epoch // QUOTE_DOWNSAMPLE_SECONDS),
            )
            buckets.setdefault(key, []).append(tick)
        output: list[ExternalQuoteTick] = []
        for ticks in buckets.values():
            if len(ticks) == 1:
                output.append(ticks[0])
                continue
            output.append(
                ExternalQuoteTick(
                    occurred_epoch=max(tick.occurred_epoch for tick in ticks),
                    available_epoch=max(tick.available_epoch for tick in ticks),
                    series=ticks[0].series,
                    price=float(statistics.median(tick.price for tick in ticks)),
                )
            )
        self._downsampled_quote_count = len(output)
        return output

    # -- evaluation -------------------------------------------------------
    def _latest_submarket_price(
        self,
        key: str,
        as_of_epoch: float,
        *,
        offers: Iterable[ScrubbedOfferTick] | None = None,
    ) -> int | None:
        selector = SUBMARKET_SELECTORS.get(str(key))
        if selector is None:
            return None
        trade_form, settlement, side = selector
        floor_epoch = as_of_epoch - SUBMARKET_OBSERVED_WINDOW_SECONDS
        best_epoch = float("-inf")
        best_price: int | None = None
        pool = self._offers.values() if offers is None else offers
        for tick in pool:
            if not tick.is_ml_spot_eligible or tick.clean_price_toman is None:
                continue
            if tick.occurred_epoch < floor_epoch or tick.occurred_epoch > as_of_epoch:
                continue
            if tick.trade_form != trade_form or tick.settlement != settlement:
                continue
            if side is not None and tick.side != side:
                continue
            if tick.occurred_epoch >= best_epoch:
                best_epoch = tick.occurred_epoch
                best_price = int(tick.clean_price_toman)
        return best_price

    def _fair_value(
        self, dataset: CausalBarDataset, index: int, row: Mapping[str, Any]
    ) -> dict[str, Any]:
        channel_price_toman = int(round(_number(dataset.bar_price_toman[index])))
        parity = _number(dataset.parity_price_toman[index])
        parity_price_toman = int(round(parity))
        observed_basis_bps = round(_number(dataset.target_basis_bps[index]), 2)
        observed_basis_toman = int(round(_number(dataset.target_basis_toman[index])))
        innovation, _innovation_base, innovation_contribs = (
            self._bundle.nowcast_innovation_contributions(row)
        )
        anchor_basis_bps = _number(row.get("basis_lag_5m_bps"))
        if self._bundle.has_nowcast and self._bundle.model_b_uses_ar1_init_score:
            nowcast_basis_bps = round(anchor_basis_bps + innovation, 2)
        elif self._bundle.has_nowcast:
            nowcast_basis_bps = round(innovation, 2)
        else:
            nowcast_basis_bps = round(anchor_basis_bps, 2)
        nowcast_fair_price_toman = int(
            round(parity * math.exp(nowcast_basis_bps / 10_000.0))
        )
        return {
            "channel_price_toman": channel_price_toman,
            "parity_price_toman": parity_price_toman,
            "observed_basis_bps": observed_basis_bps,
            "observed_basis_toman": observed_basis_toman,
            "nowcast_basis_bps": nowcast_basis_bps,
            "nowcast_fair_price_toman": nowcast_fair_price_toman,
            "mispricing_vs_nowcast_bps": round(
                observed_basis_bps - nowcast_basis_bps, 2
            ),
            "mispricing_vs_nowcast_toman": int(
                round(channel_price_toman - nowcast_fair_price_toman)
            ),
            "top_drivers": top_feature_drivers(
                self._bundle.full_feature_names,
                innovation_contribs,
                nowcast_fair_price_toman,
            ),
            "xau_eff_usd": round(_number(dataset.xau_eff_usd[index]), 2),
            "fx_eff_toman": round(_number(dataset.fx_eff_toman[index]), 2),
            "usdt_herat_spread_bps": round(
                _number(row.get("usdt_herat_spread_bps")), 2
            ),
            "coin_imam_bubble_bps": round(
                _number(row.get("coin_imam_bubble_bps")), 2
            ),
        }

    def _horizon_block(
        self, row: Mapping[str, Any], channel_price_toman: int
    ) -> dict[str, Any]:
        output: dict[str, Any] = {}
        for horizon in HORIZONS:
            change = round(
                _number(self._bundle.horizon_basis_change_bps(horizon, row)), 2
            )
            source, attributed, contribs = (
                self._bundle.horizon_price_return_contributions(horizon, row)
            )
            price_return = round(_number(attributed), 2)
            threshold = HORIZON_DIRECTION_THRESHOLDS_BPS[horizon]
            if price_return >= threshold:
                direction = "UP"
            elif price_return <= -threshold:
                direction = "DOWN"
            else:
                direction = "NEUTRAL"
            drivers = top_feature_drivers(
                self._bundle.full_feature_names,
                contribs,
                channel_price_toman,
            )
            if not drivers:
                basis_model = self._bundle._forecast_models.get(str(horizon))
                if basis_model is not None:
                    _b_pred, _b_base, b_contribs = (
                        basis_model.predict_with_contributions(
                            self._bundle._vector(
                                self._bundle.full_feature_names, row
                            ),
                            len(self._bundle.full_feature_names),
                        )
                    )
                    drivers = top_feature_drivers(
                        self._bundle.full_feature_names,
                        b_contribs,
                        channel_price_toman,
                    )
            output[horizon] = {
                "label_fa": HORIZON_LABELS_FA[horizon],
                "pred_basis_change_bps": change,
                "pred_price_return_bps": price_return,
                "pred_target_price_toman": int(
                    round(channel_price_toman * math.exp(price_return / 10_000.0))
                ),
                "direction": direction,
                "confidence_tier": HORIZON_CONFIDENCE_TIERS[horizon],
                "attribution_model": source,
                "top_drivers": drivers,
            }
        return output

    def _apply_online_calibration(
        self,
        dataset: CausalBarDataset,
        fair_value: dict[str, Any],
        horizons: dict[str, Any],
        as_of_epoch: float,
    ) -> dict[str, Any]:
        """Apply the EWMA residual bias in place and return the audit block."""

        if self._calibrator is None:
            return {
                "status": "DISABLED",
                "label_fa": CALIBRATION_DISABLED_LABEL_FA,
                "horizons": {},
            }
        try:
            result = self._calibrator.reconcile_and_calibrate(
                dataset,
                nowcast_basis_bps=fair_value["nowcast_basis_bps"],
                price_return_bps={
                    horizon: horizons[horizon]["pred_price_return_bps"]
                    for horizon in HORIZONS
                    if horizon in horizons
                },
                basis_change_bps={
                    horizon: horizons[horizon]["pred_basis_change_bps"]
                    for horizon in HORIZONS
                    if horizon in horizons
                },
                now=as_of_epoch,
            )
        except Exception:  # noqa: BLE001 - calibration is strictly optional
            return {
                "status": "UNAVAILABLE",
                "label_fa": CALIBRATION_UNAVAILABLE_LABEL_FA,
                "horizons": {},
            }
        biases = result.get("applied_bias_bps") or {}
        raw_nowcast = _number(result.get("raw_nowcast_basis_bps"), default=0.0)
        calibrated_nowcast = _number(
            result.get("calibrated_nowcast_basis_bps"), default=raw_nowcast
        )
        parity = _number(fair_value["parity_price_toman"])
        channel_price = int(fair_value["channel_price_toman"])
        fair_value["raw_nowcast_basis_bps"] = round(raw_nowcast, 2)
        fair_value["calibration_bias_bps"] = round(
            _number(biases.get("nowcast"), default=0.0), 2
        )
        fair_value["nowcast_basis_bps"] = round(calibrated_nowcast, 2)
        nowcast_fair_price_toman = int(
            round(parity * math.exp(calibrated_nowcast / 10_000.0))
        )
        fair_value["nowcast_fair_price_toman"] = nowcast_fair_price_toman
        fair_value["mispricing_vs_nowcast_bps"] = round(
            _number(fair_value["observed_basis_bps"]) - calibrated_nowcast, 2
        )
        fair_value["mispricing_vs_nowcast_toman"] = int(
            round(channel_price - nowcast_fair_price_toman)
        )
        calibrated_returns = result.get("calibrated_price_return_bps") or {}
        for horizon, block in horizons.items():
            bias = _number(biases.get(horizon), default=0.0)
            raw_return = _number(block["pred_price_return_bps"])
            calibrated_return = _number(
                calibrated_returns.get(horizon), default=raw_return + bias
            )
            block["raw_pred_price_return_bps"] = round(raw_return, 2)
            block["calibration_bias_bps"] = round(bias, 2)
            block["pred_price_return_bps"] = round(calibrated_return, 2)
            block["pred_target_price_toman"] = int(
                round(channel_price * math.exp(calibrated_return / 10_000.0))
            )
            threshold = HORIZON_DIRECTION_THRESHOLDS_BPS[horizon]
            if calibrated_return >= threshold:
                block["direction"] = "UP"
            elif calibrated_return <= -threshold:
                block["direction"] = "DOWN"
            else:
                block["direction"] = "NEUTRAL"
        calibration = result.get("calibration") or {}
        return dict(calibration) if isinstance(calibration, Mapping) else {}

    def _submarket_block(
        self,
        row: Mapping[str, Any],
        *,
        nowcast_fair_price_toman: int,
        as_of_epoch: float,
        offers: Sequence[ScrubbedOfferTick] | None = None,
    ) -> dict[str, Any]:
        output: dict[str, Any] = {}
        for key in SUBMARKET_KEYS:
            spread = _number(self._bundle.submarket_spread_bps(key, row))
            spread = round(
                max(-SPREAD_CLAMP_BPS, min(SPREAD_CLAMP_BPS, spread)), 2
            )
            fair_price_toman = int(
                round(nowcast_fair_price_toman * math.exp(spread / 10_000.0))
            )
            observed = self._latest_submarket_price(key, as_of_epoch, offers=offers)
            output[key] = {
                "label_fa": SUBMARKET_LABELS_FA[key],
                "predicted_spread_bps": spread,
                "fair_price_toman": fair_price_toman,
                "latest_observed_price_toman": observed,
                "deviation_toman": (
                    None if observed is None else int(observed - fair_price_toman)
                ),
                "ingress_quarantine_band_toman": self._bundle.quarantine_band_toman(
                    key
                ),
            }
        return output

    def evaluate(self, *, as_of_utc: datetime | None = None) -> dict[str, Any]:
        """Return the newest causal bar's live V2 intelligence document."""

        observed_at = (as_of_utc or datetime.now(timezone.utc)).astimezone(
            timezone.utc
        )
        as_of_epoch = observed_at.timestamp()
        generated = _iso_utc(observed_at)
        self._refresh(as_of_epoch)
        quotes = self._downsampled_quotes()
        offers = self._despike_million_offset_offers(
            [self._offers[key] for key in sorted(self._offers)],
            quotes,
        )
        dataset = build_causal_bar_dataset(offers, quotes)
        document: dict[str, Any] = {
            "schema_version": LIVE_INTELLIGENCE_SCHEMA,
            "status": "NO_DATA",
            "generated_at_utc": generated,
            "bar_end_utc": None,
            "bar_age_seconds": None,
            "bundle": self._bundle.describe(),
            "data_window": {
                "cached_offers": len(self._offers),
                "cached_quotes": len(self._quotes),
                "downsampled_quotes": self._downsampled_quote_count,
                "bars": len(dataset),
                "last_rowid": self._last_rowid,
                "cache_window_seconds": int(self._cache_window_seconds),
            },
        }
        observed_bubble = latest_observed_bubble(
            as_of_epoch, offers,
            chain(self._bubble_quote_seeds, (self._quotes[key] for key in sorted(self._bubble_quote_ids))),
        )
        if observed_bubble is not None:
            document["observed_bubble"] = observed_bubble
        if len(dataset) == 0:
            document["reason"] = "no_causal_bar"
            return document
        index = len(dataset) - 1
        bar_end_epoch = float(dataset.bar_end_epoch[index])
        bar_age_seconds = max(0.0, as_of_epoch - bar_end_epoch)
        status = "OK" if bar_age_seconds <= BAR_STALENESS_LIMIT_SECONDS else "STALE"
        row: dict[str, Any] = {
            name: dataset.features[name][index]
            for name in self._bundle.full_feature_names
            if name in dataset.features
        }
        fair_value = self._fair_value(dataset, index, row)
        horizons = self._horizon_block(row, fair_value["channel_price_toman"])
        calibration = self._apply_online_calibration(
            dataset, fair_value, horizons, as_of_epoch
        )
        document.update(
            {
                "status": status,
                "bar_end_utc": _iso_utc(
                    datetime.fromtimestamp(bar_end_epoch, timezone.utc)
                ),
                "bar_age_seconds": int(round(bar_age_seconds)),
                "fair_value": fair_value,
                "syndicate_pulse": classify_syndicate_pulse(row),
                "horizons": horizons,
                "calibration": calibration,
                "submarket_fair_values": self._submarket_block(
                    row,
                    nowcast_fair_price_toman=fair_value["nowcast_fair_price_toman"],
                    as_of_epoch=as_of_epoch,
                    offers=offers,
                ),
            }
        )
        document["data_window"]["eligible_offer_count"] = int(
            _number(dataset.eligible_offer_count[index])
        )
        return document


# ---------------------------------------------------------------------------
# Sidecar publisher
# ---------------------------------------------------------------------------


def write_sidecar_atomic(path: str | Path, document: Mapping[str, Any]) -> Path:
    """Write the sidecar atomically with world-readable permissions."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(
                document,
                handle,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=False,
            )
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        # The dashboard service runs as its own uid; publish before the rename
        # so a reader can never observe a restricted temporary file.
        os.chmod(temp, 0o644)
        os.replace(temp, target)
    finally:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass
    return target


class LivePrivateGoldIntelligencePublisher:
    """Owns the promoted bundle, the read-only Store cursor, and the sidecar.

    ``refresh`` never raises and never blocks the caller for longer than one
    evaluation cycle: every failure becomes a status code that the estimator
    service records in ``health.json``.
    """

    def __init__(
        self,
        *,
        bundle_dir: str | Path,
        output_path: str | Path,
        market_store_path: str | Path | None = None,
        min_interval_seconds: float = PUBLISH_MIN_INTERVAL_SECONDS,
        clock: Any = time.time,
        calibration_ledger_path: str | Path | None = None,
    ) -> None:
        self._bundle_dir = Path(bundle_dir)
        self._output_path = Path(output_path)
        self._market_store = Path(market_store_path or DEFAULT_MARKET_STORE_PATH)
        self._min_interval_seconds = float(min_interval_seconds)
        self._clock = clock
        self._calibration_ledger_path = (
            Path(calibration_ledger_path) if calibration_ledger_path else None
        )
        self._bundle: PrivateGoldIntelligenceBundle | None = None
        self._bundle_mtime: int | None = None
        self._engine: LivePrivateGoldIntelligenceEngine | None = None
        self._connection: sqlite3.Connection | None = None
        self._calibrator: PrivateGoldOnlineCalibrator | None = None
        self._last_attempt_epoch: float | None = None
        self._last_status: dict[str, Any] = {
            "enabled": False,
            "status": "IDLE",
            "reason": None,
        }

    @classmethod
    def from_environment(
        cls,
        *,
        state_directory: str | Path,
        snapshot_output_path: str | Path,
    ) -> "LivePrivateGoldIntelligencePublisher":
        state = Path(state_directory)
        snapshot = Path(snapshot_output_path)
        bundle_dir = os.environ.get("PRIVATE_GOLD_INTELLIGENCE_BUNDLE_DIR", "").strip()
        output_path = os.environ.get(
            "PRIVATE_GOLD_INTELLIGENCE_OUTPUT_PATH", ""
        ).strip()
        market_store = os.environ.get(
            "MARKET_PIPELINE_PRIVATE_MARKET_STORE_PATH", DEFAULT_MARKET_STORE_PATH
        ).strip()
        ledger_path = os.environ.get(
            "PRIVATE_GOLD_CALIBRATION_LEDGER_PATH", ""
        ).strip()
        return cls(
            bundle_dir=Path(bundle_dir) if bundle_dir else state / BUNDLE_DIRECTORY_NAME,
            output_path=(
                Path(output_path)
                if output_path
                else snapshot.parent / SIDECAR_FILENAME
            ),
            market_store_path=Path(market_store or DEFAULT_MARKET_STORE_PATH),
            calibration_ledger_path=(
                Path(ledger_path)
                if ledger_path
                else state / CALIBRATION_LEDGER_FILENAME
            ),
        )

    # -- internals --------------------------------------------------------
    @property
    def bundle_dir(self) -> Path:
        return self._bundle_dir

    @property
    def output_path(self) -> Path:
        return self._output_path

    @property
    def status(self) -> dict[str, Any]:
        return dict(self._last_status)

    def _ensure_bundle(self) -> PrivateGoldIntelligenceBundle | None:
        manifest = self._bundle_dir / "bundle_manifest.json"
        try:
            mtime = manifest.stat().st_mtime_ns
        except OSError:
            self._bundle = None
            self._bundle_mtime = None
            return None
        if self._bundle is not None and self._bundle_mtime == mtime:
            return self._bundle
        bundle = PrivateGoldIntelligenceBundle.from_directory(self._bundle_dir)
        self._bundle = bundle
        self._bundle_mtime = mtime
        # A new bundle invalidates every cached model vector.
        self._close_connection()
        return bundle

    def _ensure_engine(self) -> LivePrivateGoldIntelligenceEngine:
        if self._engine is None or self._bundle is None:
            self._connection = self._connect()
            self._engine = LivePrivateGoldIntelligenceEngine(
                self._bundle,  # type: ignore[arg-type]
                self._connection,
                clock=self._clock,
                calibrator=self._ensure_calibrator(),
            )
        return self._engine

    def _ensure_calibrator(self) -> PrivateGoldOnlineCalibrator | None:
        """Open the ledger lazily; a read-only caller simply runs uncalibrated."""

        if self._calibration_ledger_path is None:
            return None
        if self._calibrator is None:
            try:
                self._calibrator = PrivateGoldOnlineCalibrator(
                    self._calibration_ledger_path, clock=self._clock
                )
            except (OSError, sqlite3.Error):
                self._calibrator = None
        return self._calibrator

    def _connect(self) -> sqlite3.Connection:
        uri = f"file:{self._market_store.as_posix()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
        connection.execute("PRAGMA query_only=ON")
        return connection

    def _close_connection(self) -> None:
        if self._connection is not None:
            try:
                self._connection.close()
            except sqlite3.Error:
                pass
        self._connection = None
        self._engine = None

    def close(self) -> None:
        self._close_connection()
        if self._calibrator is not None:
            try:
                self._calibrator.close()
            except sqlite3.Error:
                pass
        self._calibrator = None

    # -- publishing -------------------------------------------------------
    def refresh(
        self,
        *,
        as_of_utc: datetime | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Refresh the sidecar at most once per interval; never raises."""

        now = self._clock()
        if (
            not force
            and self._last_attempt_epoch is not None
            and (now - self._last_attempt_epoch) < self._min_interval_seconds
        ):
            return dict(self._last_status)
        self._last_attempt_epoch = now
        try:
            status = self._refresh(as_of_utc=as_of_utc)
        except Exception as exc:  # noqa: BLE001 - a sidecar must never break the caller
            self._close_connection()
            status = {
                "enabled": self._bundle is not None,
                "status": "ERROR",
                "reason": type(exc).__name__,
                "updated_at_utc": _iso_utc(),
            }
        self._last_status = status
        return dict(status)

    def _refresh(self, *, as_of_utc: datetime | None) -> dict[str, Any]:
        bundle = self._ensure_bundle()
        if bundle is None:
            return {
                "enabled": False,
                "status": "BUNDLE_MISSING",
                "reason": None,
                "updated_at_utc": _iso_utc(),
                "output_path": str(self._output_path),
            }
        if not self._market_store.is_file():
            return {
                "enabled": True,
                "status": "MARKET_STORE_MISSING",
                "reason": None,
                "updated_at_utc": _iso_utc(),
                "output_path": str(self._output_path),
            }
        engine = self._ensure_engine()
        document = engine.evaluate(as_of_utc=as_of_utc)
        write_sidecar_atomic(self._output_path, document)
        return {
            "enabled": True,
            "status": str(document.get("status") or "UNKNOWN"),
            "reason": document.get("reason"),
            "generated_at_utc": document.get("generated_at_utc"),
            "bar_age_seconds": document.get("bar_age_seconds"),
            "updated_at_utc": _iso_utc(),
            "output_path": str(self._output_path),
        }


__all__ = [
    "BUNDLE_SCHEMA",
    "CALIBRATION_DISABLED_LABEL_FA",
    "CALIBRATION_LEDGER_FILENAME",
    "CALIBRATION_UNAVAILABLE_LABEL_FA",
    "DEFAULT_QUARANTINE_BAND_TOMAN",
    "FEATURE_FAMILY_LABELS_FA",
    "FEATURE_LABELS_FA",
    "HORIZONS",
    "HORIZON_LABELS_FA",
    "INGRESS_POLICY_SCHEMA",
    "LIVE_INTELLIGENCE_SCHEMA",
    "LivePrivateGoldIntelligenceEngine",
    "LivePrivateGoldIntelligencePublisher",
    "MIN_DRIVER_IMPACT_BPS",
    "PULSE_FEATURE_NAMES",
    "PrivateGoldIntelligenceBundle",
    "PrivateGoldIntelligenceError",
    "SIDECAR_FILENAME",
    "StdlibLightGbmBooster",
    "SUBMARKET_LABELS_FA",
    "classify_syndicate_pulse",
    "top_feature_drivers",
    "write_sidecar_atomic",
]
