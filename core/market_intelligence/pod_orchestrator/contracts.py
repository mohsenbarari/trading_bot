"""Contracts, constants, and dataclasses for the modular pod bus (Phase 1).

Everything here is pure data: no I/O, no model fitting, no database access.
Phase 1 is an isolated CPU math core, therefore every object is serialisable
to JSON atomically and replayable later.
"""

from __future__ import annotations

from dataclasses import MISSING, dataclass, field, fields
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA_VERSION = "pod_bus_v2"

DEFAULT_POD_OUTPUT_DIR = Path(
    "/srv/trading-bot/market-data/research-models/pod-orchestrator"
)
DEFAULT_OHLCV_DB = Path(
    "/srv/trading-bot/production-data/market-pipeline/snapshots/herat-abshodeh-ohlcv.sqlite3"
)
DEFAULT_BUBBLE_SHADOW_LEDGER = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab-shadow/shadow_ledger.sqlite3"
)
DEFAULT_BUBBLE_OFFERS_PARQUET = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab-shadow/tail_cache/offers.parquet"
)
DEFAULT_TA_SHADOW_SNAPSHOT = Path(
    "/srv/trading-bot/market-data/research-models/ta-lab-shadow/ta_shadow_latest_snapshot.json"
)
DEFAULT_TA_SHADOW_LEDGER = Path(
    "/srv/trading-bot/market-data/research-models/ta-lab-shadow/ta_shadow_ledger.sqlite3"
)

DEFAULT_HERAT_BUNDLE = DEFAULT_POD_OUTPUT_DIR / "herat_v2_live_bundle.pkl"
DEFAULT_REGIME_BUNDLE = DEFAULT_POD_OUTPUT_DIR / "market_regime_v2_bundle.pkl"
DEFAULT_OFFER_MICRO_BUNDLE = DEFAULT_POD_OUTPUT_DIR / "offer_microstructure_v2_bundle.pkl"
DEFAULT_REGIME_TIME_BUNDLE = DEFAULT_POD_OUTPUT_DIR / "regime_time_v2_bundle.pkl"
DEFAULT_LEADLAG_BUNDLE = DEFAULT_POD_OUTPUT_DIR / "cross_asset_leadlag_v2_bundle.pkl"
DEFAULT_CENTRAL_META_BUNDLE = DEFAULT_POD_OUTPUT_DIR / "central_meta_v2_bundle.pkl"
DEFAULT_SIGNAL_BUS_DB = DEFAULT_POD_OUTPUT_DIR / "signal_bus.sqlite3"
DEFAULT_SCENARIO_LEDGER_DB = DEFAULT_POD_OUTPUT_DIR / "scenario_ledger.sqlite3"
DEFAULT_NEWS_DB = DEFAULT_POD_OUTPUT_DIR / "news_intel.sqlite3"
DEFAULT_NEWS_LATEST_JSON = DEFAULT_POD_OUTPUT_DIR / "news_intel_latest.json"

POD_HORIZONS: tuple[str, ...] = ("30m", "60m", "240m")
HORIZON_MINUTES: dict[str, int] = {"30m": 30, "60m": 60, "240m": 240}
HORIZON_SECONDS: dict[str, int] = {"30m": 1_800, "60m": 3_600, "240m": 14_400}

CORE_POD_NAMES: tuple[str, ...] = (
    "market_regime_pod",
    "offer_microstructure_pod",
    "regime_time_pod",
    "cross_asset_leadlag_pod",
    "bubble_pod",
    "herat_pod",
    "structure_global_pod",
    "price_anchor_pod",
)
RESERVED_POD_NAMES: tuple[str, ...] = ("xau_cloud_news_pod",)
PHASE4_NEWS_POD_NAMES: tuple[str, ...] = (
    "global_macro_news_pod",
    "iran_news_pod",
)

MARKET_REGIMES: tuple[str, ...] = (
    "TREND_UP_HIGH_VOL",
    "TREND_DOWN_HIGH_VOL",
    "CALM_RANGE",
    "SHOCK_DIVERGENCE",
)
MARKET_REGIME_LABELS_FA: dict[str, str] = {
    "TREND_UP_HIGH_VOL": "روند صعودی پرنوسان",
    "TREND_DOWN_HIGH_VOL": "روند نزولی پرنوسان",
    "CALM_RANGE": "بازار آرام و کم‌نوسان",
    "SHOCK_DIVERGENCE": "شوک نوسانی یا کشیدگی حباب",
}
DEFAULT_MARKET_REGIME = "CALM_RANGE"

SIGNAL_STATUSES: tuple[str, ...] = (
    "OK",
    "MARKET_CLOSED",
    "STALE",
    "DEGRADED",
    "OFFLINE",
    "RESERVED",
)

# Tehran has had no DST since 2022, so a fixed +03:30 offset is exact and keeps
# this module pure stdlib (no zoneinfo database dependency).
TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))

# Tehran Abshodeh bazaar session hours (matches bubble_lab_calendar constants).
SESSION_OPEN_HOUR = 9
SESSION_CLOSE_HOUR = 22

SCENARIO_IDS: tuple[str, ...] = (
    "SCENARIO_A_MAIN",
    "SCENARIO_B_ALTERNATIVE",
    "SCENARIO_C_RISK",
)

CONFLICT_STATES: tuple[str, ...] = (
    "ALIGNED_BULL",
    "ALIGNED_BEAR",
    "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN",
    "DIVERGENCE_BUBBLE_DOWN_DOLLAR_UP",
    "NEUTRAL_RANGE",
)

POD_METADATA_FA: dict[str, dict[str, str]] = {
    "market_regime_pod": {
        "label_fa": "پاد رژیم بازار",
        "role_fa": "تشخیص روند/رنج/شوک با نوسان و کشیدگی حباب (پاد زمینه‌ای)",
    },
    "bubble_pod": {
        "label_fa": "پاد حباب و پاریتی",
        "role_fa": "اختلاف قیمت ابشوده با پاریتی و قرائت مدل‌های زندهٔ حباب",
    },
    "offer_microstructure_pod": {
        "label_fa": "پاد ریزساختار آفر",
        "role_fa": "الگوهای رابطه‌ای و ترتیبی آفر به آفر (بدون زمان و بدون حباب)",
    },
    "regime_time_pod": {
        "label_fa": "پاد رژیم و زمان تهران",
        "role_fa": "تمایل تاریخی رژیم بازار در سانس و روزهای تقویم تهران",
    },
    "cross_asset_leadlag_pod": {
        "label_fa": "پاد هم‌سویی بین‌بازاری",
        "role_fa": "لید-لگ اونس، تتر و هرات با ابشوده و ساختار سرسره",
    },
    "herat_pod": {
        "label_fa": "پاد دلار هرات (الگو + تکنیکال V2)",
        "role_fa": "الگوهای صعود/نزول هرات، جریان تتر و هم‌سویی چندتایم‌فریمی",
    },
    "structure_global_pod": {
        "label_fa": "پاد ساختار جهانی و اونس",
        "role_fa": "رژیم اونس، حمایت/مقاومت، RSI، PDH/PDL و فاصله از VWAP سانس",
    },
    "price_anchor_pod": {
        "label_fa": "پاد لنگر قیمت (Joint V2 Meta)",
        "role_fa": "لنگر نقطه‌ای قیمت ابشوده و باند عدم‌قطعیت آن",
    },
    "xau_cloud_news_pod": {
        "label_fa": "پاد رزرو اونس و اخبار (فاز ۴)",
        "role_fa": "رزرو برای فاز ۴: اخبار لحظه‌ای جهانی و تحلیل کلاد اونس",
    },
}

_POD_LABELS_FA: dict[str, str] = {
    name: meta["label_fa"] for name, meta in POD_METADATA_FA.items()
}
_POD_ROLES_FA: dict[str, str] = {
    name: meta["role_fa"] for name, meta in POD_METADATA_FA.items()
}
PHASE4_NEWS_METADATA_FA: dict[str, dict[str, str]] = {
    "global_macro_news_pod": {
        "label_fa": "پاد اخبار جهانی و اونس (فاز ۴)",
        "role_fa": "رصد لحظه‌ای فدرال رزرو، داده‌های ماکرو و تنش‌های جهانی با Gemini 4 Hydrogen (بدون وزن روی قیمت مرکزی)",
    },
    "iran_news_pod": {
        "label_fa": "پاد اخبار و بازار طلای ایران (فاز ۴)",
        "role_fa": "رصد کانال‌های تهران/هرات، بانک مرکزی، سیاست ارزی و تعطیلی بازار طلا با Gemini 4 Hydrogen (بدون وزن روی قیمت مرکزی)",
    },
    "pod_v2_no_news_baseline": {
        "label_fa": "متا-روتر V2 بدون اخبار و اونس کلاد (مرجع مقایسه)",
        "role_fa": "پیش‌بینی مرجع متا-روتر در غیاب سیگنال خبری و Gemini 4 Neon برای مقایسه زنده با/بدون اخبار روی نمودار",
    },
    "structure_global_pure_ta": {
        "label_fa": "پاد ساختار اونس — تکنیکال خالص (مرجع مقایسه)",
        "role_fa": "پیش‌بینی خالص تکنیکال اونس بدون هم‌افزایی Gemini 4 Neon برای مقایسه اثر اتصال خبر/کلاد",
    },
}

DIVERGENCE_DEADBAND_BPS = 1.8
ALIGNED_SUM_BPS = 3.0
LARGE_GAP_BPS = 14.0
MAX_FUTURE_SKEW_SECONDS = 600


def pod_label_fa(pod_name: str) -> str:
    """Persian label for a pod, with a safe fallback for unknown pods."""

    key = str(pod_name)
    if key in _POD_LABELS_FA:
        return _POD_LABELS_FA[key]
    if key in PHASE4_NEWS_METADATA_FA:
        return PHASE4_NEWS_METADATA_FA[key]["label_fa"]
    return key


def pod_role_fa(pod_name: str) -> str:
    """Persian role description for a pod, with a safe fallback."""

    key = str(pod_name)
    if key in _POD_ROLES_FA:
        return _POD_ROLES_FA[key]
    if key in PHASE4_NEWS_METADATA_FA:
        return PHASE4_NEWS_METADATA_FA[key]["role_fa"]
    return ""


def utc_now_iso() -> str:
    """UTC timestamp in the project's ISO-8601 style."""

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _tehran_datetime(epoch: int | float) -> datetime:
    """Epoch -> Tehran local ``datetime`` (fixed +03:30 offset)."""

    return datetime.fromtimestamp(float(epoch), tz=TEHRAN_TZ)


def is_tehran_abshodeh_open(epoch: int | float) -> bool:
    """True when the Tehran Abshodeh bazaar session is open (``[09:00, 22:00)``).

    The physical bazaar trades on all seven days inside that window; only the
    hour band matters here.
    """

    try:
        dt = _tehran_datetime(epoch)
    except (TypeError, ValueError, OSError, OverflowError):
        return False
    return SESSION_OPEN_HOUR <= dt.hour < SESSION_CLOSE_HOUR


def crosses_tehran_overnight(start_epoch: float, end_epoch: float) -> bool:
    """True when ``[start_epoch, end_epoch]`` spans a Tehran night/closed session.

    A horizon crosses overnight when its two edges fall on different Tehran
    calendar dates, or when either edge sits outside the bazaar session window
    ``[SESSION_OPEN_HOUR, SESSION_CLOSE_HOUR)`` — that second rule catches a
    horizon that starts before the open or ends after the close on the same date.
    Invalid or non-finite timestamps are treated as *not* crossing so a bad input
    can never inflate overnight shrinkage.
    """

    try:
        start_value = float(start_epoch)
        end_value = float(end_epoch)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(start_value) and math.isfinite(end_value)):
        return False
    try:
        start_dt = _tehran_datetime(start_value)
        end_dt = _tehran_datetime(end_value)
    except (TypeError, ValueError, OSError, OverflowError):
        return False
    if start_dt.date() != end_dt.date():
        return True
    if not (SESSION_OPEN_HOUR <= start_dt.hour < SESSION_CLOSE_HOUR):
        return True
    if not (SESSION_OPEN_HOUR <= end_dt.hour < SESSION_CLOSE_HOUR):
        return True
    return False


def is_herat_market_open(epoch: int | float) -> bool:
    """True when the Herat (Afghan) gold/FX market is open, in Tehran time.

    Closed before 08:30 and from 21:00; closed Thursday from 17:30 and Friday
    from 13:00 onward.
    """

    try:
        dt = _tehran_datetime(epoch)
    except (TypeError, ValueError, OSError, OverflowError):
        return False
    if dt.hour < 8 or (dt.hour == 8 and dt.minute < 30) or dt.hour >= 21:
        return False
    if dt.weekday() == 3 and (dt.hour > 17 or (dt.hour == 17 and dt.minute >= 30)):
        return False
    if dt.weekday() == 4 and dt.hour >= 13:
        return False
    return True


def is_global_xau_market_open(epoch: int | float) -> bool:
    """False while global OTC/COMEX spot gold is closed (Fri 22:00 -> Sun 22:00 UTC)."""

    dt = datetime.fromtimestamp(float(epoch), tz=timezone.utc)
    weekday = dt.weekday()  # Mon=0 .. Sun=6
    if weekday == 4 and dt.hour >= 22:
        return False
    if weekday == 5:
        return False
    if weekday == 6 and dt.hour < 22:
        return False
    return True


def classify_freshness_status(
    freshness_sec: int | float,
    *,
    tick_epoch: int,
    market: str,
    stale_after_sec: int = 1_800,
    source_bar_epoch: int | None = None,
    warmup_grace_sec: int = 0,
) -> str:
    """Classify a stale signal as ``MARKET_CLOSED`` when its venue is shut.

    ``MARKET_CLOSED`` means the feed is quiet because the market itself is
    closed, not because the upstream poller broke — the UI must not alarm on it.

    ``source_bar_epoch``/``warmup_grace_sec`` add a *morning warm-up grace*: a
    240m/60m bar from the prior night (opened before the overnight gap) is not
    stale during the first ``warmup_grace_sec`` after the Tehran ``09:00`` open,
    even though the market is already trading and no morning candle has closed.
    """

    try:
        fresh = float(freshness_sec)
        stale_after = float(stale_after_sec)
    except (TypeError, ValueError):
        return "STALE"
    if not math.isfinite(fresh):
        return "STALE"
    if int(fresh) <= int(stale_after):
        return "OK"
    code = str(market or "").upper()
    if code == "TEHRAN" and not is_tehran_abshodeh_open(tick_epoch):
        return "MARKET_CLOSED"
    if code == "TEHRAN" and source_bar_epoch is not None:
        try:
            grace_sec = float(warmup_grace_sec)
        except (TypeError, ValueError):
            grace_sec = 0.0
        if math.isfinite(grace_sec) and grace_sec > 0.0:
            if crosses_tehran_overnight(source_bar_epoch, tick_epoch):
                try:
                    dt = _tehran_datetime(tick_epoch)
                except (TypeError, ValueError, OSError, OverflowError):
                    dt = None
                if dt is not None:
                    open_dt = dt.replace(
                        hour=SESSION_OPEN_HOUR, minute=0, second=0, microsecond=0
                    )
                    if 0 <= (dt - open_dt).total_seconds() < grace_sec:
                        return "MARKET_CLOSED"
    if code == "HERAT" and not is_herat_market_open(tick_epoch):
        return "MARKET_CLOSED"
    if code == "GLOBAL_XAU" and not is_global_xau_market_open(tick_epoch):
        return "MARKET_CLOSED"
    return "STALE"


def epoch_to_utc_iso(epoch: int | float | None) -> str:
    """Convert a unix epoch to ISO-8601 UTC (empty string when invalid)."""

    try:
        value = float(epoch)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(value) or value <= 0:
        return ""
    return datetime.fromtimestamp(value, tz=timezone.utc).replace(
        microsecond=0
    ).isoformat()


def direction_from_bps(bps: float, deadband_bps: float = 1.5) -> str:
    """Map a bps move onto ``UP`` / ``DOWN`` / ``FLAT`` with a dead-band."""

    try:
        value = float(bps)
    except (TypeError, ValueError):
        return "FLAT"
    if not math.isfinite(value):
        return "FLAT"
    band = abs(float(deadband_bps))
    if value > band:
        return "UP"
    if value < -band:
        return "DOWN"
    return "FLAT"


def normalize_probabilities(probs: Sequence[float]) -> list[float]:
    """Normalise probabilities so they always sum to exactly ``1.0``."""

    values = [max(float(p), 0.0) for p in probs if p is not None]
    if not values:
        return []
    total = float(sum(values))
    if not math.isfinite(total) or total <= 0.0:
        values = [1.0 / len(values)] * len(values)
    else:
        values = [value / total for value in values]
    values = [round(value, 4) for value in values]
    index = max(range(len(values)), key=lambda i: values[i])
    residual = round(1.0 - (sum(values) - values[index]), 4)
    values[index] = max(residual, 0.0)
    return values


def _coerce_value(default: Any, value: Any) -> Any:
    """Best-effort type coercion for ``from_dict`` payloads."""

    if value is None:
        return None
    if isinstance(default, bool):
        return bool(value)
    if isinstance(default, int):
        try:
            return int(value)
        except (TypeError, ValueError):
            return int(default)
    if isinstance(default, float):
        try:
            return float(value)
        except (TypeError, ValueError):
            return float(default)
    if isinstance(default, str):
        return str(value)
    if isinstance(default, dict):
        if isinstance(value, str):
            return dict(json.loads(value))
        return dict(value)
    if isinstance(default, list):
        if isinstance(value, str):
            return list(json.loads(value))
        return list(value)
    return value


def _from_mapping(cls: type, payload: Any) -> Any:
    """Build a dataclass from a mapping, tolerating missing/extra keys."""

    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8")
    if isinstance(payload, str):
        payload = json.loads(payload)
    data: Mapping[str, Any] = payload or {}
    kwargs: dict[str, Any] = {}
    for item in fields(cls):
        if item.name not in data:
            continue
        if item.default is not MISSING:
            default = item.default
        elif item.default_factory is not MISSING:  # type: ignore[comparison-overlap]
            default = item.default_factory()  # type: ignore[misc]
        else:
            default = None
        kwargs[item.name] = _coerce_value(default, data[item.name])
    return cls(**kwargs)


@dataclass
class PodSignal:
    """One pod opinion for one horizon at one tick."""

    tick_epoch: int
    pod_name: str
    horizon: str
    schema_version: str = SCHEMA_VERSION
    status: str = "OK"
    direction: str = "FLAT"
    strength: float = 0.0
    confidence: float = 0.0
    pred_bps: float = 0.0
    pred_toman: float = 0.0
    p10_bps: float = 0.0
    p50_bps: float = 0.0
    p90_bps: float = 0.0
    regime: str = "UNKNOWN"
    source_bar_epoch: int = 0
    freshness_sec: int = 0
    latency_ms: float = 0.0
    evidence: dict[str, Any] = field(default_factory=dict)

    def key(self) -> tuple[int, str, str]:
        return (int(self.tick_epoch), str(self.pod_name), str(self.horizon))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": str(self.schema_version),
            "tick_epoch": int(self.tick_epoch),
            "pod_name": str(self.pod_name),
            "horizon": str(self.horizon),
            "status": str(self.status),
            "direction": str(self.direction),
            "strength": float(self.strength),
            "confidence": float(self.confidence),
            "pred_bps": float(self.pred_bps),
            "pred_toman": float(self.pred_toman),
            "p10_bps": float(self.p10_bps),
            "p50_bps": float(self.p50_bps),
            "p90_bps": float(self.p90_bps),
            "regime": str(self.regime),
            "source_bar_epoch": int(self.source_bar_epoch),
            "freshness_sec": int(self.freshness_sec),
            "latency_ms": float(self.latency_ms),
            "evidence": dict(self.evidence),
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "PodSignal":
        return _from_mapping(cls, payload)


@dataclass
class PodHealth:
    """Liveness/quality record for a single pod at one tick."""

    pod_name: str
    label_fa: str = ""
    role_fa: str = ""
    status: str = "OK"
    optional: bool = False
    last_tick_epoch: int = 0
    last_ok_epoch: int | None = None
    freshness_sec: int = 0
    latency_ms: float = 0.0
    error_msg: str = ""
    version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "pod_name": str(self.pod_name),
            "label_fa": str(self.label_fa),
            "role_fa": str(self.role_fa),
            "status": str(self.status),
            "optional": bool(self.optional),
            "last_tick_epoch": int(self.last_tick_epoch),
            "last_ok_epoch": (
                None if self.last_ok_epoch is None else int(self.last_ok_epoch)
            ),
            "freshness_sec": int(self.freshness_sec),
            "latency_ms": float(self.latency_ms),
            "error_msg": str(self.error_msg),
            "version": str(self.version),
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "PodHealth":
        return _from_mapping(cls, payload)


@dataclass
class ScenarioItem:
    """One of the three issued scenarios for a horizon."""

    scenario_id: str
    title_fa: str = ""
    probability: float = 0.0
    direction: str = "RANGE"
    target_price_toman: float = 0.0
    expected_move_toman: float = 0.0
    expected_move_bps: float = 0.0
    p10_price_toman: float = 0.0
    p90_price_toman: float = 0.0
    expected_bubble_delta_bps: float = 0.0
    trigger_fa: str = ""
    invalidation_fa: str = ""
    rationale_fa: str = ""
    support_pods: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": str(self.scenario_id),
            "title_fa": str(self.title_fa),
            "probability": float(self.probability),
            "direction": str(self.direction),
            "target_price_toman": float(self.target_price_toman),
            "expected_move_toman": float(self.expected_move_toman),
            "expected_move_bps": float(self.expected_move_bps),
            "p10_price_toman": float(self.p10_price_toman),
            "p90_price_toman": float(self.p90_price_toman),
            "expected_bubble_delta_bps": float(self.expected_bubble_delta_bps),
            "trigger_fa": str(self.trigger_fa),
            "invalidation_fa": str(self.invalidation_fa),
            "rationale_fa": str(self.rationale_fa),
            "support_pods": [str(p) for p in self.support_pods],
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "ScenarioItem":
        return _from_mapping(cls, payload)


@dataclass
class HorizonScenarioPack:
    """Full Layer 1 scenario pack for one horizon."""

    horizon: str
    minutes: int = 60
    tick_epoch: int = 0
    target_epoch: int = 0
    crosses_overnight: bool = False
    origin_abshodeh_toman: float = 0.0
    origin_parity_toman: float = 0.0
    origin_herat_toman: float = 0.0
    origin_xauusd: float = 0.0
    start_bubble_bps: float = 0.0
    anchor_price_toman: float = 0.0
    bubble_only_price_toman: float = 0.0
    dollar_implied_price_toman: float = 0.0
    divergence_gap_toman: float = 0.0
    conflict_state: str = "NEUTRAL_RANGE"
    conflict_label_fa: str = ""
    conflict_score: float = 0.0
    consensus_direction: str = "RANGE"
    scenarios: list[ScenarioItem] = field(default_factory=list)
    trader_note_fa: str = ""
    market_regime: str = DEFAULT_MARKET_REGIME
    market_regime_fa: str = ""
    meta_model_version: str = "layer1_v1"
    learned_pod_weights: dict[str, float] = field(default_factory=dict)

    def scenario(self, scenario_id: str) -> ScenarioItem | None:
        for item in self.scenarios:
            if item.scenario_id == scenario_id:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "horizon": str(self.horizon),
            "minutes": int(self.minutes),
            "tick_epoch": int(self.tick_epoch),
            "target_epoch": int(self.target_epoch),
            "crosses_overnight": bool(self.crosses_overnight),
            "origin_abshodeh_toman": float(self.origin_abshodeh_toman),
            "origin_parity_toman": float(self.origin_parity_toman),
            "origin_herat_toman": float(self.origin_herat_toman),
            "origin_xauusd": float(self.origin_xauusd),
            "start_bubble_bps": float(self.start_bubble_bps),
            "anchor_price_toman": float(self.anchor_price_toman),
            "bubble_only_price_toman": float(self.bubble_only_price_toman),
            "dollar_implied_price_toman": float(self.dollar_implied_price_toman),
            "divergence_gap_toman": float(self.divergence_gap_toman),
            "conflict_state": str(self.conflict_state),
            "conflict_label_fa": str(self.conflict_label_fa),
            "conflict_score": float(self.conflict_score),
            "consensus_direction": str(self.consensus_direction),
            "scenarios": [item.to_dict() for item in self.scenarios],
            "trader_note_fa": str(self.trader_note_fa),
            "market_regime": str(self.market_regime),
            "market_regime_fa": str(self.market_regime_fa),
            "meta_model_version": str(self.meta_model_version),
            "learned_pod_weights": {
                str(key): float(value)
                for key, value in dict(self.learned_pod_weights).items()
            },
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "HorizonScenarioPack":
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode("utf-8")
        if isinstance(payload, str):
            payload = json.loads(payload)
        data = dict(payload or {})
        scenarios = [
            item if isinstance(item, ScenarioItem) else ScenarioItem.from_dict(item)
            for item in (data.pop("scenarios", []) or [])
        ]
        pack = _from_mapping(cls, data)
        pack.scenarios = scenarios
        return pack


def is_signal_expired(
    signal: PodSignal, tick_epoch: int | None = None
) -> bool:
    """Return True when a signal's forecast ``target_epoch`` is already at or before ``tick_epoch``."""

    ev = signal.evidence or {}
    if bool(ev.get("expired")):
        return True
    try:
        target_ep = int(float(ev.get("target_epoch") or 0))
    except (TypeError, ValueError):
        return False
    if target_ep <= 0:
        return False
    ref_tick = int(signal.tick_epoch) if tick_epoch is None else int(tick_epoch)
    return ref_tick > 0 and target_ep <= ref_tick
