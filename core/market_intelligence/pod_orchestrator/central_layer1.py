"""Layer 1 (CPU) central synthesis: forces, conflict detector, scenarios.

Two structural forces are computed per horizon from the five core pods:

* ``bubble_force_bps``   - bubble parity + live orderflow (domestic bubble)
* ``external_force_bps`` - Herat dollar + global XAUUSD/parity structure

The divergence detector compares them and, when they fight each other, the
three issued scenarios explicitly describe the tug-of-war instead of hiding it.
The reserved Phase-4 pod is never read here, so it has exactly zero influence.
"""

from __future__ import annotations

from datetime import datetime
import math
from typing import Any, Mapping, Sequence

from core.market_intelligence.bubble_lab_calendar import TEHRAN_TZ
from core.market_intelligence.pod_orchestrator.contracts import (
    ALIGNED_SUM_BPS,
    CORE_POD_NAMES,
    DIVERGENCE_DEADBAND_BPS,
    HORIZON_MINUTES,
    HORIZON_SECONDS,
    LARGE_GAP_BPS,
    POD_HORIZONS,
    RESERVED_POD_NAMES,
    SCENARIO_IDS,
    SCHEMA_VERSION,
    HorizonScenarioPack,
    PodHealth,
    PodSignal,
    ScenarioItem,
    direction_from_bps,
    normalize_probabilities,
    utc_now_iso,
)

BPS = 10_000.0

BUBBLE_PODS: tuple[str, ...] = ("bubble_pod", "orderflow_rent_pod")
EXTERNAL_PODS: tuple[str, ...] = ("herat_pod", "structure_global_pod")
BUBBLE_WEIGHTS: dict[str, float] = {"bubble_pod": 0.70, "orderflow_rent_pod": 0.30}
EXTERNAL_WEIGHTS: dict[str, float] = {
    "herat_pod": 0.65,
    "structure_global_pod": 0.35,
}
USABLE_STATUSES: tuple[str, ...] = ("OK", "STALE", "DEGRADED")

CONFLICT_LABELS_FA: dict[str, str] = {
    "ALIGNED_BULL": "همسویی صعودی حباب و دلار/اونس",
    "ALIGNED_BEAR": "همسویی نزولی حباب و دلار/اونس",
    "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN": "واگرایی: حباب بالا، دلار/اونس پایین",
    "DIVERGENCE_BUBBLE_DOWN_DOLLAR_UP": "واگرایی: حباب پایین، دلار/اونس بالا",
    "NEUTRAL_RANGE": "رنج خنثی بدون فشار ساختاری",
}


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _clip(value: float, low: float, high: float) -> float:
    return float(min(max(value, low), high))


def _signal_index(
    signals: Sequence[PodSignal],
) -> dict[tuple[str, str], PodSignal]:
    """Only usable core-pod signals; reserved/offline pods are dropped."""

    index: dict[tuple[str, str], PodSignal] = {}
    for signal in signals:
        pod = str(signal.pod_name)
        if pod not in CORE_POD_NAMES or pod in RESERVED_POD_NAMES:
            continue
        if str(signal.status) not in USABLE_STATUSES:
            continue
        index[(pod, str(signal.horizon))] = signal
    return index


def _weighted_force(
    index: Mapping[tuple[str, str], PodSignal],
    horizon: str,
    weights: Mapping[str, float],
) -> tuple[float, list[str]]:
    """Weighted bps force renormalised over the pods that answered."""

    used: list[str] = []
    total_weight = 0.0
    total = 0.0
    for pod, weight in weights.items():
        signal = index.get((pod, horizon))
        if signal is None:
            continue
        total += float(weight) * _safe_float(signal.pred_bps)
        total_weight += float(weight)
        used.append(pod)
    if total_weight <= 0.0:
        return 0.0, used
    return total / total_weight, used


def _crosses_overnight(tick_epoch: int, target_epoch: int) -> bool:
    start = datetime.fromtimestamp(int(tick_epoch), tz=TEHRAN_TZ).date()
    end = datetime.fromtimestamp(int(target_epoch), tz=TEHRAN_TZ).date()
    return bool(start != end)


def detect_conflict(
    bubble_force_bps: float, external_force_bps: float
) -> tuple[str, float]:
    """Classify the bubble-vs-dollar structural conflict and score it."""

    bubble = _safe_float(bubble_force_bps)
    external = _safe_float(external_force_bps)
    deadband = DIVERGENCE_DEADBAND_BPS
    large_gap = abs(bubble - external)

    if (bubble > deadband and external < -deadband) or (
        large_gap >= LARGE_GAP_BPS and bubble > deadband and external <= 0.0
    ):
        state = "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN"
    elif (bubble < -deadband and external > deadband) or (
        large_gap >= LARGE_GAP_BPS and bubble < -deadband and external >= 0.0
    ):
        state = "DIVERGENCE_BUBBLE_DOWN_DOLLAR_UP"
    elif bubble > 0.0 and external > 0.0 and (bubble + external) > ALIGNED_SUM_BPS:
        state = "ALIGNED_BULL"
    elif bubble < 0.0 and external < 0.0 and (bubble + external) < -ALIGNED_SUM_BPS:
        state = "ALIGNED_BEAR"
    else:
        state = "NEUTRAL_RANGE"

    if state.startswith("DIVERGENCE"):
        score = _clip(0.55 + 0.45 * min(1.0, large_gap / 25.0), 0.0, 1.0)
    elif state.startswith("ALIGNED"):
        score = _clip(0.20 * min(1.0, large_gap / 20.0), 0.0, 0.5)
    else:
        score = _clip(0.30 * min(1.0, large_gap / 20.0), 0.0, 0.5)
    return state, round(float(score), 4)


def _market_context(
    index: Mapping[tuple[str, str], PodSignal],
    market_ctx: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Origin prices and S/R levels, with pod evidence as the fallback."""

    ctx = dict(market_ctx or {})
    bubble_60 = index.get(("bubble_pod", "60m")) or index.get(("bubble_pod", "30m"))
    anchor_60 = index.get(("price_anchor_pod", "60m")) or index.get(
        ("price_anchor_pod", "30m")
    )
    structure_60 = index.get(("structure_global_pod", "60m"))
    herat_60 = index.get(("herat_pod", "60m"))

    bubble_evidence = dict(bubble_60.evidence) if bubble_60 else {}
    anchor_evidence = dict(anchor_60.evidence) if anchor_60 else {}
    structure_evidence = dict(structure_60.evidence) if structure_60 else {}
    herat_evidence = dict(herat_60.evidence) if herat_60 else {}

    anchor_price = _safe_float(ctx.get("anchor_price_toman")) or _safe_float(
        anchor_60.pred_toman if anchor_60 else 0.0
    )
    anchor_bps = _safe_float(anchor_60.pred_bps if anchor_60 else 0.0)
    origin_abshodeh = _safe_float(ctx.get("origin_abshodeh_toman")) or _safe_float(
        anchor_evidence.get("origin_abshodeh_toman")
    )
    if origin_abshodeh <= 0.0 and anchor_price > 0.0:
        origin_abshodeh = anchor_price * math.exp(-anchor_bps / BPS)
    if origin_abshodeh <= 0.0:
        origin_abshodeh = _safe_float(structure_evidence.get("abshodeh_close_toman"))
    if bubble_evidence and _safe_float(bubble_evidence.get("parity_price_toman")) > 0.0:
        origin_parity = _safe_float(ctx.get("origin_parity_toman")) or _safe_float(
            bubble_evidence.get("parity_price_toman")
        )
        start_bubble = _safe_float(ctx.get("start_bubble_bps")) or _safe_float(
            bubble_evidence.get("start_bubble_bps")
        )
    else:
        origin_parity = _safe_float(ctx.get("origin_parity_toman")) or _safe_float(
            anchor_evidence.get("origin_parity_toman")
        )
        start_bubble = _safe_float(ctx.get("start_bubble_bps")) or _safe_float(
            anchor_evidence.get("start_bubble_bps")
        )
    if origin_parity <= 0.0:
        origin_parity = origin_abshodeh
    origin_herat = _safe_float(ctx.get("origin_herat_toman")) or _safe_float(
        herat_evidence.get("herat_price_toman")
    )
    origin_xauusd = _safe_float(ctx.get("origin_xauusd")) or _safe_float(
        structure_evidence.get("xauusd_close")
    )
    if anchor_price <= 0.0:
        anchor_price = origin_abshodeh

    support = _safe_float(ctx.get("support_price_toman"))
    resistance = _safe_float(ctx.get("resistance_price_toman"))
    if support <= 0.0:
        for zone in structure_evidence.get("abshodeh_support") or []:
            level = _safe_float((zone or {}).get("level"))
            if 0.0 < level < anchor_price:
                support = level
                break
    if resistance <= 0.0:
        for zone in structure_evidence.get("abshodeh_resistance") or []:
            level = _safe_float((zone or {}).get("level"))
            if level > anchor_price:
                resistance = level
                break
    if anchor_price > 0.0:
        support = support if 0.0 < support < anchor_price else anchor_price * 0.992
        resistance = (
            resistance
            if resistance > anchor_price
            else anchor_price * 1.008
        )
        # Keep scenario geometry inside a sane ±3% envelope around the anchor.
        support = max(support, anchor_price * 0.97)
        resistance = min(resistance, anchor_price * 1.03)

    return {
        "origin_abshodeh_toman": origin_abshodeh,
        "origin_parity_toman": origin_parity,
        "origin_herat_toman": origin_herat,
        "origin_xauusd": origin_xauusd,
        "start_bubble_bps": start_bubble,
        "anchor_price_toman": anchor_price,
        "support_price_toman": support,
        "resistance_price_toman": resistance,
        "session_fa": str(structure_evidence.get("session_fa") or ""),
        "active_patterns": list(herat_evidence.get("active_patterns") or []),
        "ta_v1_rule_bps": _safe_float(herat_evidence.get("ta_v1_rule_bps")),
    }


HORIZON_UNCERTAINTY_FLOOR_BPS: dict[str, float] = {
    "30m": 26.0,
    "60m": 40.0,
    "240m": 88.0,
}


def _horizon_uncertainty(
    index: Mapping[tuple[str, str], PodSignal], horizon: str
) -> float:
    """Median pod band width for the horizon, halved (bps), with empirical floor."""

    spreads = sorted(
        abs(_safe_float(signal.p90_bps) - _safe_float(signal.p10_bps))
        for (pod, item_horizon), signal in index.items()
        if item_horizon == horizon and pod in CORE_POD_NAMES
    )
    floor = HORIZON_UNCERTAINTY_FLOOR_BPS.get(horizon, 32.0)
    if not spreads:
        return floor
    median = spreads[len(spreads) // 2]
    return _clip(max(0.5 * median, floor), 12.0, 160.0)


def _supporting_pods(
    index: Mapping[tuple[str, str], PodSignal], horizon: str, direction: str
) -> list[str]:
    if direction == "UP":
        return [
            pod
            for (pod, item_horizon), signal in index.items()
            if item_horizon == horizon and _safe_float(signal.pred_bps) > 1.5
        ]
    if direction == "DOWN":
        return [
            pod
            for (pod, item_horizon), signal in index.items()
            if item_horizon == horizon and _safe_float(signal.pred_bps) < -1.5
        ]
    return [
        pod
        for (pod, item_horizon), signal in index.items()
        if item_horizon == horizon and abs(_safe_float(signal.pred_bps)) <= 4.0
    ]


def _make_item(
    scenario_id: str,
    *,
    title_fa: str,
    probability: float,
    direction: str,
    target_price_toman: float,
    uncertainty_bps: float,
    origin_toman: float,
    expected_bubble_delta_bps: float,
    trigger_fa: str,
    invalidation_fa: str,
    rationale_fa: str,
    support_pods: Sequence[str],
) -> ScenarioItem:
    target = max(_safe_float(target_price_toman), 1.0)
    unc = max(_safe_float(uncertainty_bps, 12.0), 2.0)
    p10 = min(target * math.exp(-unc / BPS), target)
    p90 = max(target * math.exp(unc / BPS), target)
    origin = _safe_float(origin_toman)
    move_toman = target - origin if origin > 0.0 else 0.0
    move_bps = BPS * math.log(target / origin) if origin > 0.0 and target > 0.0 else 0.0
    return ScenarioItem(
        scenario_id=scenario_id,
        title_fa=title_fa,
        probability=float(probability),
        direction=direction,
        target_price_toman=round(target, 2),
        expected_move_toman=round(move_toman, 2),
        expected_move_bps=round(move_bps, 2),
        p10_price_toman=round(p10, 2),
        p90_price_toman=round(p90, 2),
        expected_bubble_delta_bps=round(_safe_float(expected_bubble_delta_bps), 2),
        trigger_fa=trigger_fa,
        invalidation_fa=invalidation_fa,
        rationale_fa=rationale_fa,
        support_pods=[str(pod) for pod in support_pods],
    )


def _scenario_set(
    *,
    state: str,
    anchor: float,
    origin: float,
    support: float,
    resistance: float,
    bubble_only: float,
    dollar_implied: float,
    bubble_force_bps: float,
    external_force_bps: float,
    uncertainty_bps: float,
    index: Mapping[tuple[str, str], PodSignal],
    horizon: str,
) -> list[ScenarioItem]:
    """Three calibrated scenarios with probabilities that sum to exactly 1.0."""

    anchor_price = max(_safe_float(anchor), 1.0)
    origin_price = _safe_float(origin) or anchor_price
    support_price = min(_safe_float(support) or anchor_price * 0.992, anchor_price)
    resistance_price = max(
        _safe_float(resistance) or anchor_price * 1.008, anchor_price
    )
    support_txt = f"{support_price:,.0f}"
    resistance_txt = f"{resistance_price:,.0f}"

    if state in ("ALIGNED_BULL", "ALIGNED_BEAR"):
        bullish = state == "ALIGNED_BULL"
        aligned_bps = 0.5 * (bubble_force_bps + external_force_bps)
        aligned_target = origin_price * math.exp(aligned_bps / BPS)
        main_target = 0.65 * aligned_target + 0.35 * anchor_price
        alt_target = 0.5 * (origin_price + anchor_price)
        risk_target = support_price * 0.996 if bullish else resistance_price * 1.004
        probabilities = normalize_probabilities([0.56, 0.28, 0.16])
        items = [
            _make_item(
                SCENARIO_IDS[0],
                title_fa=(
                    "ادامه صعود هم‌سو (سناریوی اصلی)"
                    if bullish
                    else "ادامه نزول هم‌سو (سناریوی اصلی)"
                ),
                probability=probabilities[0],
                direction="UP" if bullish else "DOWN",
                target_price_toman=main_target,
                uncertainty_bps=uncertainty_bps,
                origin_toman=origin_price,
                expected_bubble_delta_bps=bubble_force_bps,
                trigger_fa=(
                    f"تثبیت قیمت بالای {resistance_txt} تومان"
                    if bullish
                    else f"تثبیت قیمت زیر {support_txt} تومان"
                ),
                invalidation_fa=(
                    f"بازگشت زیر {support_txt} تومان"
                    if bullish
                    else f"بازگشت بالای {resistance_txt} تومان"
                ),
                rationale_fa=(
                    "حباب داخلی و دلار/اونس هم‌جهت‌اند؛ انتظار ادامه حرکت "
                    "در جهت فشار غالب وجود دارد."
                ),
                support_pods=_supporting_pods(
                    index, horizon, "UP" if bullish else "DOWN"
                ),
            ),
            _make_item(
                SCENARIO_IDS[1],
                title_fa="رنج یا اصلاح جزئی",
                probability=probabilities[1],
                direction="RANGE",
                target_price_toman=alt_target,
                uncertainty_bps=uncertainty_bps * 0.8,
                origin_toman=origin_price,
                expected_bubble_delta_bps=0.5 * bubble_force_bps,
                trigger_fa="کاهش حجم خرید و فروش در محدوده",
                invalidation_fa=(
                    f"شکست {resistance_txt} تومان"
                    if bullish
                    else f"شکست {support_txt} تومان"
                ),
                rationale_fa="بخشی از حرکت اولیه خنثی می‌شود و قیمت به میانه باز می‌گردد.",
                support_pods=_supporting_pods(index, horizon, "RANGE"),
            ),
            _make_item(
                SCENARIO_IDS[2],
                title_fa=(
                    "برگشت شارپ زیر حمایت" if bullish else "جهش شارپ بالای مقاومت"
                ),
                probability=probabilities[2],
                direction="DOWN" if bullish else "UP",
                target_price_toman=risk_target,
                uncertainty_bps=uncertainty_bps * 1.25,
                origin_toman=origin_price,
                expected_bubble_delta_bps=-0.8 * bubble_force_bps,
                trigger_fa=(
                    f"شکست {support_txt} تومان با حجم بالا"
                    if bullish
                    else f"عبور از {resistance_txt} تومان با حجم بالا"
                ),
                invalidation_fa=(
                    "بازگشت سریع به ناحیه میانی"
                ),
                rationale_fa="خبر یا جریان ناگهانی می‌تواند حرکت اصلی را باطل کند.",
                support_pods=[],
            ),
        ]
        return items

    if state.startswith("DIVERGENCE"):
        probabilities = normalize_probabilities([0.39, 0.34, 0.27])
        dollar_up = dollar_implied >= origin_price
        bubble_up = bubble_only >= origin_price
        items = [
            _make_item(
                SCENARIO_IDS[0],
                title_fa="کش‌وقوس کنترل‌شده (سناریوی اصلی)",
                probability=probabilities[0],
                direction="RANGE",
                target_price_toman=anchor_price,
                uncertainty_bps=uncertainty_bps,
                origin_toman=origin_price,
                expected_bubble_delta_bps=bubble_force_bps,
                trigger_fa="حرکت خنثی و پرتلاطم در محدوده لنگر قیمت",
                invalidation_fa="غلبه یکی از دو نیرو و خروج از محدوده",
                rationale_fa=(
                    "حباب و دلار خلاف جهت هم هستند؛ تا حل نشدن واگرایی، "
                    "قیمت حول لنگر نوسان می‌کند."
                ),
                support_pods=_supporting_pods(index, horizon, "RANGE"),
            ),
            _make_item(
                SCENARIO_IDS[1],
                title_fa="دلار و اونس پیشرو (شکست ارزی)",
                probability=probabilities[1],
                direction="UP" if dollar_up else "DOWN",
                target_price_toman=dollar_implied,
                uncertainty_bps=uncertainty_bps * 1.1,
                origin_toman=origin_price,
                expected_bubble_delta_bps=0.2 * bubble_force_bps,
                trigger_fa=(
                    "جهش تتر یا اونس و شکست مقاومت"
                    if dollar_up
                    else "افت تتر یا اونس و شکست حمایت"
                ),
                invalidation_fa="تثبیت دوباره قیمت نزدیک لنگر",
                rationale_fa="سمت ارزی/جهانی واگرایی را حل می‌کند و قیمت را می‌کشد.",
                support_pods=list(EXTERNAL_PODS),
            ),
            _make_item(
                SCENARIO_IDS[2],
                title_fa="غلبه حباب داخلی",
                probability=probabilities[2],
                direction="UP" if bubble_up else "DOWN",
                target_price_toman=bubble_only,
                uncertainty_bps=uncertainty_bps * 1.2,
                origin_toman=origin_price,
                expected_bubble_delta_bps=bubble_force_bps,
                trigger_fa=(
                    "ادامه فشار خرید داخلی و رشد حباب"
                    if bubble_up
                    else "تخلیه حباب داخلی و فشار فروش"
                ),
                invalidation_fa="هم‌جهت شدن دلار با حباب",
                rationale_fa="در این حالت حباب داخلی بر دلار/اونس غلبه می‌کند.",
                support_pods=list(BUBBLE_PODS),
            ),
        ]
        return items

    probabilities = normalize_probabilities([0.46, 0.28, 0.26])
    return [
        _make_item(
            SCENARIO_IDS[0],
            title_fa="نوسان در محدوده فعلی",
            probability=probabilities[0],
            direction="RANGE",
            target_price_toman=0.5 * (origin_price + anchor_price),
            uncertainty_bps=uncertainty_bps,
            origin_toman=origin_price,
            expected_bubble_delta_bps=bubble_force_bps,
            trigger_fa=f"ماندن قیمت بین {support_txt} و {resistance_txt} تومان",
            invalidation_fa="شکست یکی از دو سطح",
            rationale_fa="هیچ نیروی ساختاری غالب نیست و قیمت در محدوده می‌ماند.",
            support_pods=_supporting_pods(index, horizon, "RANGE"),
        ),
        _make_item(
            SCENARIO_IDS[1],
            title_fa="شکست صعودی بالای مقاومت",
            probability=probabilities[1],
            direction="UP",
            target_price_toman=resistance_price * 1.004,
            uncertainty_bps=uncertainty_bps * 1.1,
            origin_toman=origin_price,
            expected_bubble_delta_bps=0.7 * bubble_force_bps,
            trigger_fa=f"عبور و تثبیت بالای {resistance_txt} تومان",
            invalidation_fa="بازگشت زیر مقاومت",
            rationale_fa="شکست مقاومت نزدیک، فضای حرکت صعودی باز می‌کند.",
            support_pods=_supporting_pods(index, horizon, "UP"),
        ),
        _make_item(
            SCENARIO_IDS[2],
            title_fa="شکست نزولی زیر حمایت",
            probability=probabilities[2],
            direction="DOWN",
            target_price_toman=support_price * 0.996,
            uncertainty_bps=uncertainty_bps * 1.2,
            origin_toman=origin_price,
            expected_bubble_delta_bps=0.8 * bubble_force_bps,
            trigger_fa=f"شکست و تثبیت زیر {support_txt} تومان",
            invalidation_fa="بازگشت بالای حمایت",
            rationale_fa="شکست حمایت نزدیک، ریسک ادامه نزول را بالا می‌برد.",
            support_pods=_supporting_pods(index, horizon, "DOWN"),
        ),
    ]


def _trader_note_fa(
    state: str,
    bubble_force_bps: float,
    external_force_bps: float,
    bubble_only: float,
    dollar_implied: float,
) -> str:
    gap = bubble_only - dollar_implied
    if state.startswith("DIVERGENCE"):
        return (
            "حباب داخلی و دلار/اونس خلاف جهت هم هستند؛ سناریوی اصلی نوسان حول "
            f"لنگر قیمت است و فاصله دو مسیر حدود {gap:,.0f} تومان می‌شود."
        )
    if state == "ALIGNED_BULL":
        return (
            f"حباب ({bubble_force_bps:+.1f} bps) و دلار/اونس "
            f"({external_force_bps:+.1f} bps) هم‌سوی صعودی‌اند؛ سناریوی اصلی "
            "ادامه صعود است."
        )
    if state == "ALIGNED_BEAR":
        return (
            f"حباب ({bubble_force_bps:+.1f} bps) و دلار/اونس "
            f"({external_force_bps:+.1f} bps) هم‌سوی نزولی‌اند؛ سناریوی اصلی "
            "ادامه نزول است."
        )
    return (
        "هیچ نیروی ساختاری غالبی وجود ندارد؛ سناریوی اصلی نوسان در محدوده "
        "حمایت و مقاومت نزدیک است."
    )


def _consensus_direction(bubble_force_bps: float, external_force_bps: float) -> str:
    blended = 0.6 * _safe_float(bubble_force_bps) + 0.4 * _safe_float(external_force_bps)
    word = direction_from_bps(blended, 2.0)
    return "RANGE" if word == "FLAT" else word


def synthesize_central_layer1(
    tick_epoch: int,
    signals: Sequence[PodSignal],
    health: Sequence[PodHealth],
    *,
    market_ctx: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Synthesise the three horizons of Layer-1 scenarios (pure CPU)."""

    tick = int(tick_epoch)
    index = _signal_index(signals)
    ctx = _market_context(index, market_ctx)
    origin = _safe_float(ctx["origin_abshodeh_toman"])
    parity = _safe_float(ctx["origin_parity_toman"])
    start_bubble = _safe_float(ctx["start_bubble_bps"])
    anchor = _safe_float(ctx["anchor_price_toman"])
    support = _safe_float(ctx["support_price_toman"])
    resistance = _safe_float(ctx["resistance_price_toman"])

    packs: list[HorizonScenarioPack] = []
    for horizon in POD_HORIZONS:
        bubble_force, bubble_pods = _weighted_force(index, horizon, BUBBLE_WEIGHTS)
        external_force, external_pods = _weighted_force(index, horizon, EXTERNAL_WEIGHTS)
        anchor_signal = index.get(("price_anchor_pod", horizon))
        horizon_anchor = _safe_float(anchor_signal.pred_toman if anchor_signal else 0.0)
        if horizon_anchor <= 0.0:
            horizon_anchor = anchor
        if horizon_anchor > 0.0 and anchor > 0.0:
            horizon_anchor = _clip(
                horizon_anchor, anchor * 0.97, anchor * 1.03
            )
        base_for_bubble = origin if origin > 0.0 else parity * math.exp(start_bubble / BPS)
        bubble_only = base_for_bubble * math.exp(bubble_force / BPS)
        dollar_implied = origin * math.exp(external_force / BPS)
        state, score = detect_conflict(bubble_force, external_force)
        uncertainty = _horizon_uncertainty(index, horizon)
        scenarios = _scenario_set(
            state=state,
            anchor=horizon_anchor,
            origin=origin,
            support=support,
            resistance=resistance,
            bubble_only=bubble_only,
            dollar_implied=dollar_implied,
            bubble_force_bps=bubble_force,
            external_force_bps=external_force,
            uncertainty_bps=uncertainty,
            index=index,
            horizon=horizon,
        )
        target_epoch = tick + HORIZON_SECONDS[horizon]
        packs.append(
            HorizonScenarioPack(
                horizon=horizon,
                minutes=HORIZON_MINUTES[horizon],
                tick_epoch=tick,
                target_epoch=target_epoch,
                crosses_overnight=_crosses_overnight(tick, target_epoch),
                origin_abshodeh_toman=round(origin, 2),
                origin_parity_toman=round(parity, 2),
                origin_herat_toman=round(_safe_float(ctx["origin_herat_toman"]), 2),
                origin_xauusd=round(_safe_float(ctx["origin_xauusd"]), 3),
                start_bubble_bps=round(start_bubble, 3),
                anchor_price_toman=round(horizon_anchor, 2),
                bubble_only_price_toman=round(bubble_only, 2),
                dollar_implied_price_toman=round(dollar_implied, 2),
                divergence_gap_toman=round(bubble_only - dollar_implied, 2),
                conflict_state=state,
                conflict_label_fa=CONFLICT_LABELS_FA.get(state, ""),
                conflict_score=score,
                consensus_direction=_consensus_direction(bubble_force, external_force),
                scenarios=scenarios,
                trader_note_fa=_trader_note_fa(
                    state, bubble_force, external_force, bubble_only, dollar_implied
                ),
            )
        )

    market_snapshot = {
        "origin_abshodeh_toman": round(origin, 2),
        "origin_parity_toman": round(parity, 2),
        "origin_herat_toman": round(_safe_float(ctx["origin_herat_toman"]), 2),
        "origin_xauusd": round(_safe_float(ctx["origin_xauusd"]), 3),
        "start_bubble_bps": round(start_bubble, 3),
        "anchor_price_toman": round(anchor, 2),
        "support_price_toman": round(support, 2),
        "resistance_price_toman": round(resistance, 2),
        "ta_v1_rule_bps": round(_safe_float(ctx["ta_v1_rule_bps"]), 3),
        "active_patterns": [
            str(item.get("title_fa") or item.get("code") or "")
            for item in (ctx.get("active_patterns") or [])[:6]
        ],
        "session_fa": str(ctx.get("session_fa") or ""),
    }
    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "tick_epoch": tick,
        "generated_at_utc": utc_now_iso(),
        "market_snapshot": market_snapshot,
        "pods_status": {item.pod_name: item.status for item in health},
        "packs": packs,
        "horizons": {pack.horizon: pack.to_dict() for pack in packs},
    }
    result["ai_prompt_payload"] = build_ai_prompt_payload(result, signals, health)
    return result


def build_ai_prompt_payload(
    result: Mapping[str, Any],
    signals: Sequence[PodSignal],
    health: Sequence[PodHealth],
) -> dict[str, Any]:
    """Tiny Layer-2 prompt payload (< 1,200 tokens) for the optional GPU step."""

    market = dict(result.get("market_snapshot") or {})
    compact_signals = [
        {
            "p": signal.pod_name,
            "h": signal.horizon,
            "d": signal.direction,
            "bps": round(_safe_float(signal.pred_bps), 2),
            "s": signal.status,
        }
        for signal in signals
        if str(signal.status) not in ("RESERVED", "OFFLINE")
    ]
    layer1: dict[str, Any] = {}
    for pack in result.get("packs") or []:
        main = pack.scenario(SCENARIO_IDS[0])
        alt = pack.scenario(SCENARIO_IDS[1])
        risk = pack.scenario(SCENARIO_IDS[2])
        layer1[str(pack.horizon)] = {
            "c": pack.conflict_state,
            "g": round(pack.divergence_gap_toman, 0),
            "dir": pack.consensus_direction,
            "m": [
                main.direction if main else "RANGE",
                round(main.target_price_toman if main else 0.0, 0),
                round(main.probability if main else 0.0, 2),
            ],
            "a": [
                alt.direction if alt else "RANGE",
                round(alt.target_price_toman if alt else 0.0, 0),
                round(alt.probability if alt else 0.0, 2),
            ],
            "r": [
                risk.direction if risk else "RANGE",
                round(risk.target_price_toman if risk else 0.0, 0),
                round(risk.probability if risk else 0.0, 2),
            ],
        }
    return {
        "tick": int(result.get("tick_epoch") or 0),
        "market": {
            "abshodeh": market.get("origin_abshodeh_toman"),
            "parity": market.get("origin_parity_toman"),
            "herat": market.get("origin_herat_toman"),
            "xauusd": market.get("origin_xauusd"),
            "bubble_bps": market.get("start_bubble_bps"),
            "anchor": market.get("anchor_price_toman"),
            "sup": market.get("support_price_toman"),
            "res": market.get("resistance_price_toman"),
            "patterns": market.get("active_patterns"),
            "session": market.get("session_fa"),
        },
        "pods": compact_signals,
        "layer1": layer1,
        "health": {item.pod_name: item.status for item in health},
    }


def result_to_json(result: Mapping[str, Any]) -> dict[str, Any]:
    """JSON-safe projection of a synthesis result (packs become dicts)."""

    payload = {key: value for key, value in result.items() if key != "packs"}
    payload["packs"] = [
        pack.to_dict() if isinstance(pack, HorizonScenarioPack) else dict(pack)
        for pack in (result.get("packs") or [])
    ]
    return payload
