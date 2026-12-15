"""Non-binding Shadow Bubble & Herat Predictor (Phase 3B Task 2).

Pure Python stdlib module (imports identically under system ``/usr/bin/python3``
without ``numpy``/``pandas``/``requests``/``httpx``).

Cheap OpenRouter challengers (``anthropic/claude-haiku-5.5``, ``openai/gpt-6-luna``,
and ``deepseek/deepseek-v4.1-flash-1214`` via OpenRouter, plus blind pass-1
counterparts) predict the next 60m / 240m move of the Tehran Abshodeh bubble
(bps), the Herat dollar (Toman) and the resulting Abshodeh price delta, and are
graded against the deterministic Layer-1 ``SCENARIO_A_MAIN`` baseline.

Strict invariants:
- Shadow/challenger mode only: nothing here writes, damps or rewrites a
  Layer-1 number (``probability``, ``target_price_toman``, ``p10``, ``p90``,
  ``conflict_state``, ``conflict_score``) or any ``.pkl`` bundle. The module
  only *reads* the Layer-1 payload for the baseline delta and the origin marks.
- Every challenger answer is verified against the exact parity identity below
  before it is stored as ``VERIFIED``; a rejected answer is kept for the audit
  trail (``REJECTED_PARITY``) but is never enqueued as a graded prediction.
- Every call is fail-open: a missing key, HTTP error or bad JSON degrades one
  challenger for one tick, never the orchestrator tick.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from core.market_intelligence.llm_router import (
    OPENROUTER_CLAUDE_HAIKU_MODEL_ID,
    OPENROUTER_DEEPSEEK_MODEL_ID,
    OPENROUTER_GPT_LUNA_MODEL_ID,
    call_openrouter_json,
    estimate_call_cost_usd,
    load_openrouter_api_key,
)
from core.market_intelligence.news_intel import (
    DEFAULT_NEWS_DB,
    DEFAULT_NEWS_ENV_PATH,
    DEFAULT_OHLCV_DB,
    DEFAULT_POD_OUTPUT_DIR,
    DEFAULT_ROLLUP_BAR_SEC,
    NewsIntelStore,
    _atomic_write_json,
    _lookup_closed_rollup_bar,
)
from core.market_intelligence.pod_orchestrator.contracts import (
    crosses_tehran_overnight,
    direction_from_bps,
    is_tehran_abshodeh_open,
)

DEFAULT_SHADOW_BUBBLE_DB = DEFAULT_POD_OUTPUT_DIR / "shadow_bubble_herat.sqlite3"
DEFAULT_SHADOW_BUBBLE_LATEST_JSON = (
    DEFAULT_POD_OUTPUT_DIR / "shadow_bubble_herat_latest.json"
)

#: One challenger round per 30 minutes while the Tehran bazaar is open.
SHADOW_BUBBLE_INTERVAL_SEC = 1800
#: Hard per-role daily spend guard (3 anchored + 2 blind x 32 calls/day max).
SHADOW_BUBBLE_DAILY_CAP_PER_MODEL = 32
SHADOW_CHALLENGER_MODELS: tuple[tuple[str, str], ...] = (
    ("claude_haiku", OPENROUTER_CLAUDE_HAIKU_MODEL_ID),
    ("gpt_luna", OPENROUTER_GPT_LUNA_MODEL_ID),
    ("deepseek_v41_flash", OPENROUTER_DEEPSEEK_MODEL_ID),
)
#: Blind independent challengers: same router/model, no Layer-1 anchor shown.
BLIND_SHADOW_CHALLENGER_MODELS: tuple[tuple[str, str], ...] = (
    ("claude_haiku_blind", OPENROUTER_CLAUDE_HAIKU_MODEL_ID),
    ("deepseek_v41_flash_blind", OPENROUTER_DEEPSEEK_MODEL_ID),
)
BLIND_SHADOW_CHALLENGER_ROLES: tuple[str, ...] = tuple(
    role for role, _model in BLIND_SHADOW_CHALLENGER_MODELS
)
SHADOW_HORIZONS: tuple[tuple[int, str], ...] = ((3600, "60m"), (14400, "240m"))
SHADOW_CHALLENGER_ROLES: tuple[str, ...] = tuple(
    role for role, _model in SHADOW_CHALLENGER_MODELS
)
#: Closed 5m bar may sit up to this far from the nominal origin/target epoch.
SHADOW_HORIZON_TOL_SEC = 600
#: A challenger answer that disagrees with the parity identity is rejected.
PARITY_MISMATCH_TOL_BPS = 2.5
PARITY_MISMATCH_TOL_TOMAN = 25_000.0
SHADOW_HTTP_TIMEOUT_SEC = 45
SHADOW_MAX_TOKENS = 4096

SHADOW_DIRECTION_STATES: tuple[str, ...] = ("UP", "DOWN", "FLAT")
SHADOW_MAX_BUBBLE_DELTA_BPS = 200.0
SHADOW_MAX_HERAT_DELTA_TOMAN = 15_000.0

#: The 15 keys every verified challenger answer must carry (5 per horizon + 3).
SHADOW_REQUIRED_KEYS: tuple[str, ...] = (
    "bubble_dir_60m",
    "bubble_delta_bps_60m",
    "herat_dir_60m",
    "herat_delta_toman_60m",
    "final_abshodeh_delta_toman_60m",
    "confidence_60m",
    "bubble_dir_240m",
    "bubble_delta_bps_240m",
    "herat_dir_240m",
    "herat_delta_toman_240m",
    "final_abshodeh_delta_toman_240m",
    "confidence_240m",
    "key_drivers_fa",
    "invalidation_fa",
    "analysis_fa",
)
SHADOW_TEXT_KEYS: tuple[str, ...] = ("key_drivers_fa", "invalidation_fa", "analysis_fa")
#: The two confidence keys; exactly one may be backfilled from the other.
SHADOW_CONFIDENCE_KEYS: tuple[str, ...] = ("confidence_60m", "confidence_240m")

# Directional grading dead-bands: a move inside its band is "flat" and never
# graded as a directional hit (same spirit as ``news_intel._compute_ai_hit``).
SHADOW_BUBBLE_DEADBAND_BPS = 2.0
SHADOW_HERAT_DEADBAND_TOMAN = 200.0
SHADOW_ABSHODEH_DEADBAND_TOMAN = 150_000.0
SHADOW_NO_DATA_AFTER_SEC = 3 * 86400

ABSHODEH_SERIES = "ABSHODEH_PAPER_TOMORROW"
HERAT_SERIES = "HERAT_PAPER_TOMORROW"
XAU_SERIES = "XAUUSD"

# ``gold-parity-v1`` (mirrors ``bubble_lab_tape``/``herat_gold_chart_engine``):
# one 17-carat Mesghal holds ``4.6083 * 0.705`` fine grams, one troy ounce
# ``31.1034768`` grams, so parity Toman = xauusd * herat_toman * grams/ounce
# = xauusd * herat_toman / 9.573683746394687.
TROY_OUNCE_GRAMS = 31.1034768
MESGHAL_705_FINE_GRAMS = 4.6083 * 0.705
OUNCE_TO_MESGHAL_705 = TROY_OUNCE_GRAMS / MESGHAL_705_FINE_GRAMS
BPS = 10_000.0



def _utc_iso(epoch: int | float | None) -> str:
    """UTC ISO-8601 second precision (empty string for invalid input)."""

    try:
        value = float(epoch)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(value) or value <= 0:
        return ""
    return datetime.fromtimestamp(value, tz=timezone.utc).replace(
        microsecond=0
    ).isoformat()


def _utc_date(epoch: int | float) -> str:
    """UTC ``YYYY-MM-DD`` date string for one epoch."""

    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).strftime("%Y-%m-%d")


def _safe_float(value: Any, default: float = 0.0) -> float:
    """Best-effort finite float (``default`` for anything unusable)."""

    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _opt_float(value: Any) -> float | None:
    """Finite float or ``None`` (used for nullable metric columns)."""

    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def parity_toman(xauusd: float, herat_toman: float) -> float:
    """Melted-gold parity in Toman for one XAU/USD and one Herat/USD mark."""

    gold = _safe_float(xauusd, 0.0)
    fx = _safe_float(herat_toman, 0.0)
    if gold <= 0.0 or fx <= 0.0:
        return 0.0
    return gold * fx / OUNCE_TO_MESGHAL_705


def bubble_bps_from_prices(abshodeh_toman: float, parity: float) -> float | None:
    """Domestic bubble in bps: ``10000 * ln(abshodeh / parity)``."""

    absh = _safe_float(abshodeh_toman, 0.0)
    par = _safe_float(parity, 0.0)
    if absh <= 0.0 or par <= 0.0:
        return None
    return round(BPS * math.log(absh / par), 3)


def _direction(value: Any) -> str:
    """Normalise a model direction string onto ``UP``/``DOWN``/``FLAT``."""

    direction = str(value or "").strip().upper()
    return direction if direction in SHADOW_DIRECTION_STATES else ""


def _compute_shadow_hit(predicted_dir: str, actual_dir: str) -> int | None:
    """Directional hit: ``1`` same direction, ``0`` wrong, ``None`` if flat.

    A flat/inside-dead-band prediction or outcome is never graded, exactly like
    ``news_intel._compute_ai_hit`` returning ``None`` for ``UNCERTAIN``.
    """

    pred = _direction(predicted_dir)
    actual = _direction(actual_dir)
    if not pred or pred == "FLAT" or not actual or actual == "FLAT":
        return None
    return 1 if pred == actual else 0



def init_shadow_bubble_schema(db_path: Path | str = DEFAULT_SHADOW_BUBBLE_DB) -> None:
    """Create the challenger prediction + causal outcome tables (idempotent)."""

    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=30.0)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS shadow_bubble_predictions (
                pred_id INTEGER PRIMARY KEY AUTOINCREMENT,
                tick_epoch INTEGER NOT NULL,
                ts_epoch INTEGER NOT NULL,
                utc_date TEXT NOT NULL,
                role TEXT NOT NULL,
                model_id TEXT NOT NULL,
                status TEXT NOT NULL,
                abshodeh_origin REAL,
                herat_origin REAL,
                xauusd_origin REAL,
                parity_origin REAL,
                bubble_bps_origin REAL,
                market_regime TEXT,
                layer1_abshodeh_delta_60m REAL,
                layer1_abshodeh_delta_240m REAL,
                bubble_dir_60m TEXT,
                bubble_delta_bps_60m REAL,
                herat_dir_60m TEXT,
                herat_delta_toman_60m REAL,
                final_abshodeh_delta_toman_60m REAL,
                confidence_60m REAL,
                parity_mismatch_bps_60m REAL,
                bubble_dir_240m TEXT,
                bubble_delta_bps_240m REAL,
                herat_dir_240m TEXT,
                herat_delta_toman_240m REAL,
                final_abshodeh_delta_toman_240m REAL,
                confidence_240m REAL,
                parity_mismatch_bps_240m REAL,
                key_drivers_fa TEXT,
                invalidation_fa TEXT,
                analysis_fa TEXT,
                latency_ms INTEGER DEFAULT 0,
                prompt_tokens INTEGER DEFAULT 0,
                completion_tokens INTEGER DEFAULT 0,
                reasoning_tokens INTEGER DEFAULT 0,
                est_cost_usd REAL DEFAULT 0.0,
                error_text TEXT DEFAULT '',
                raw_response_json TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_shadow_bubble_predictions_ts
                ON shadow_bubble_predictions(ts_epoch DESC);

            CREATE INDEX IF NOT EXISTS idx_shadow_bubble_predictions_role
                ON shadow_bubble_predictions(role, ts_epoch DESC);

            CREATE TABLE IF NOT EXISTS shadow_bubble_outcomes (
                outcome_id INTEGER PRIMARY KEY AUTOINCREMENT,
                pred_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                model_id TEXT NOT NULL,
                horizon_sec INTEGER NOT NULL,
                horizon_label TEXT NOT NULL,
                origin_epoch INTEGER NOT NULL,
                target_epoch INTEGER NOT NULL,
                status TEXT NOT NULL,
                origin_abshodeh REAL,
                target_abshodeh REAL,
                origin_herat REAL,
                target_herat REAL,
                origin_xauusd REAL,
                target_xauusd REAL,
                origin_bubble_bps REAL,
                target_bubble_bps REAL,
                actual_bubble_delta_bps REAL,
                actual_herat_delta_toman REAL,
                actual_abshodeh_delta_toman REAL,
                pred_bubble_delta_bps REAL,
                pred_herat_delta_toman REAL,
                pred_abshodeh_delta_toman REAL,
                layer1_abshodeh_delta_toman REAL,
                bubble_dir_hit INTEGER,
                herat_dir_hit INTEGER,
                abshodeh_dir_hit INTEGER,
                bubble_abs_err_bps REAL,
                herat_abs_err_toman REAL,
                abshodeh_abs_err_toman REAL,
                layer1_abshodeh_abs_err_toman REAL,
                beat_layer1_abshodeh INTEGER,
                settled_epoch INTEGER,
                UNIQUE(pred_id, horizon_sec)
            );

            CREATE INDEX IF NOT EXISTS idx_shadow_bubble_outcomes_pending
                ON shadow_bubble_outcomes(status, target_epoch);
            """
        )
        conn.commit()
    finally:
        conn.close()



def verify_shadow_bubble_prediction(
    decoded: Mapping[str, Any] | Any,
    market: Mapping[str, Any],
) -> tuple[bool, list[str], dict[str, Any]]:
    """Validate one challenger answer against the schema + exact parity identity.

    Checks the 15 required keys, the ``UP``/``DOWN``/``FLAT`` enums, the numeric
    bounds and — for both horizons — the exact arithmetic identity

        ``implied = abshodeh * ((herat_delta_toman / herat) + bubble_delta_bps / 1e4)``

    with ``tol = max(PARITY_MISMATCH_TOL_TOMAN, abshodeh * PARITY_MISMATCH_TOL_BPS / 1e4)``.
    Returns ``(ok, reasons, meta)``; ``meta`` always carries the normalised
    numbers, the text fields, and the recorded ``parity_mismatch_bps_*``.

    One omitted confidence key is recoverable: when exactly one of
    ``confidence_60m`` / ``confidence_240m`` is absent but the sibling is present
    and inside ``[0.0, 1.0]``, the missing one is backfilled (``60m * 0.90`` for
    the ``240m`` horizon) and ``meta["confidence_backfilled"]`` is set. Both
    confidence keys missing (or an invalid survivor) still rejects.
    """

    reasons: list[str] = []
    meta: dict[str, Any] = {}
    if not isinstance(decoded, Mapping):
        return False, ["decoded: not a JSON object"], meta

    missing = [key for key in SHADOW_REQUIRED_KEYS if key not in decoded]
    # A single omitted confidence key is recoverable (see the backfill below):
    # live telemetry showed 3/3 ``claude_haiku`` rejections were only a missing
    # ``confidence_240m`` while every other key and the exact parity math passed.
    missing_confidence = [key for key in SHADOW_CONFIDENCE_KEYS if key in missing]
    missing_other = [key for key in missing if key not in SHADOW_CONFIDENCE_KEYS]
    if missing_other:
        reasons.append("missing_keys: " + ",".join(missing_other))

    for _h_sec, label in SHADOW_HORIZONS:
        for prefix in ("bubble_dir", "herat_dir"):
            key = f"{prefix}_{label}"
            if key not in decoded:
                continue
            value = _direction(decoded.get(key))
            meta[key] = value
            if not value:
                reasons.append(f"{key}: invalid enum {str(decoded.get(key))[:24]!r}")

    bounds: tuple[tuple[str, float, str], ...] = (
        ("bubble_delta_bps", SHADOW_MAX_BUBBLE_DELTA_BPS, "bps"),
        ("herat_delta_toman", SHADOW_MAX_HERAT_DELTA_TOMAN, "toman"),
    )
    for _h_sec, label in SHADOW_HORIZONS:
        for prefix, limit, unit in bounds:
            key = f"{prefix}_{label}"
            if key not in decoded:
                continue
            value = _opt_float(decoded.get(key))
            if value is None:
                reasons.append(f"{key}: not a finite number")
                continue
            meta[key] = round(value, 3)
            if abs(value) > limit:
                reasons.append(f"{key}: |{value:.2f}| exceeds {limit:.0f} {unit}")
        final_key = f"final_abshodeh_delta_toman_{label}"
        if final_key in decoded:
            final_value = _opt_float(decoded.get(final_key))
            if final_value is None:
                reasons.append(f"{final_key}: not a finite number")
            else:
                meta[final_key] = round(final_value, 2)
        conf_key = f"confidence_{label}"
        if conf_key in decoded:
            conf_value = _opt_float(decoded.get(conf_key))
            if conf_value is None:
                reasons.append(f"{conf_key}: not a finite number")
            elif not (0.0 <= conf_value <= 1.0):
                reasons.append(f"{conf_key}: {conf_value:.3f} outside [0, 1]")
            else:
                meta[conf_key] = round(conf_value, 3)

    if len(missing_confidence) == 2:
        reasons.append("missing_keys: " + ",".join(SHADOW_CONFIDENCE_KEYS))
    elif missing_confidence:
        absent = missing_confidence[0]
        survivor = (
            "confidence_60m" if absent == "confidence_240m" else "confidence_240m"
        )
        survivor_value = meta.get(survivor)
        if survivor_value is None:
            # The surviving confidence was absent/invalid: never backfill garbage.
            reasons.append(f"missing_keys: {absent}")
        elif absent == "confidence_240m":
            meta["confidence_240m"] = round(
                max(0.0, min(1.0, float(survivor_value) * 0.90)), 3
            )
            meta["confidence_backfilled"] = True
        else:
            meta["confidence_60m"] = round(float(survivor_value), 3)
            meta["confidence_backfilled"] = True

    for text_key in SHADOW_TEXT_KEYS:
        if text_key not in decoded:
            continue
        text = str(decoded.get(text_key) or "").strip()
        meta[text_key] = text[:400]
        if not text:
            reasons.append(f"{text_key}: empty text")

    abshodeh = _safe_float(market.get("abshodeh_origin"), 0.0)
    herat = _safe_float(market.get("herat_origin"), 0.0)
    if abshodeh <= 0.0 or herat <= 0.0:
        reasons.append("market: missing origin abshodeh/herat for parity check")
    else:
        for _h_sec, label in SHADOW_HORIZONS:
            final_delta = meta.get(f"final_abshodeh_delta_toman_{label}")
            bubble_delta = meta.get(f"bubble_delta_bps_{label}")
            herat_delta = meta.get(f"herat_delta_toman_{label}")
            if final_delta is None or bubble_delta is None or herat_delta is None:
                continue
            implied = abshodeh * ((herat_delta / herat) + (bubble_delta / BPS))
            mismatch_toman = abs(final_delta - implied)
            mismatch_bps = round(mismatch_toman / abshodeh * BPS, 3)
            meta[f"parity_mismatch_bps_{label}"] = mismatch_bps
            tolerance = max(
                PARITY_MISMATCH_TOL_TOMAN,
                abshodeh * PARITY_MISMATCH_TOL_BPS / BPS,
            )
            if mismatch_toman > tolerance:
                reasons.append(
                    f"parity_mismatch_{label}: final={final_delta:.0f} "
                    f"implied={implied:.0f} diff={mismatch_toman:.0f} > "
                    f"tol={tolerance:.0f} ({mismatch_bps:.2f}bps)"
                )
    return (not reasons), reasons, meta



def _iter_pack_like(
    scenarios_payload: Mapping[str, Any],
) -> Sequence[Mapping[str, Any]]:
    """Every pack-shaped mapping inside a Layer-1 payload (``packs``/``horizons``)."""

    found: list[Mapping[str, Any]] = []
    packs = scenarios_payload.get("packs")
    if isinstance(packs, Sequence) and not isinstance(packs, (str, bytes)):
        found.extend(item for item in packs if isinstance(item, Mapping))
    horizons = scenarios_payload.get("horizons")
    if isinstance(horizons, Mapping):
        found.extend(item for item in horizons.values() if isinstance(item, Mapping))
    return found


def extract_layer1_abshodeh_deltas(
    scenarios_payload: Mapping[str, Any],
) -> dict[str, float | None]:
    """Layer-1 baseline Abshodeh Toman delta for ``60m``/``240m`` (fail-open)."""

    deltas: dict[str, float | None] = {label: None for _sec, label in SHADOW_HORIZONS}
    if not isinstance(scenarios_payload, Mapping):
        return deltas
    for pack in _iter_pack_like(scenarios_payload):
        horizon = str(pack.get("horizon") or "").strip()
        if horizon not in deltas:
            continue
        origin = _safe_float(pack.get("origin_abshodeh_toman"), 0.0)
        if origin <= 0.0:
            continue
        main: Mapping[str, Any] | None = None
        first: Mapping[str, Any] | None = None
        scenarios = pack.get("scenarios")
        if isinstance(scenarios, Sequence) and not isinstance(scenarios, (str, bytes)):
            for item in scenarios:
                if not isinstance(item, Mapping):
                    continue
                if first is None:
                    first = item
                if str(item.get("scenario_id") or "").strip().upper() == "SCENARIO_A_MAIN":
                    main = item
                    break
        if main is None:
            main = first
        target = _safe_float((main or {}).get("target_price_toman"), 0.0)
        if target > 0.0:
            deltas[horizon] = round(target - origin, 2)
    return deltas


def build_market_context(
    scenarios_payload: Mapping[str, Any],
    *,
    as_of_epoch: int,
) -> dict[str, Any]:
    """Read-only origin marks + Layer-1 baseline for one challenger round."""

    context: dict[str, Any] = {
        "tick_epoch": int(as_of_epoch),
        "abshodeh_origin": 0.0,
        "herat_origin": 0.0,
        "xauusd_origin": 0.0,
        "parity_origin": 0.0,
        "bubble_bps_origin": None,
        "market_regime": "",
        "conflict_state": "",
        "layer1_abshodeh_delta_60m": None,
        "layer1_abshodeh_delta_240m": None,
        "horizon_targets": {},
    }
    if not isinstance(scenarios_payload, Mapping):
        return context

    payload_tick = _safe_float(scenarios_payload.get("tick_epoch"), 0.0)
    if payload_tick > 0.0:
        context["tick_epoch"] = int(payload_tick)

    packs = list(_iter_pack_like(scenarios_payload))
    pricing_pack: Mapping[str, Any] = {}
    for pack in packs:
        if str(pack.get("horizon") or "") == "60m":
            pricing_pack = pack
            break
    if not pricing_pack and packs:
        pricing_pack = packs[0]
    snapshot = scenarios_payload.get("market_snapshot")
    snapshot = snapshot if isinstance(snapshot, Mapping) else {}

    def _first_positive(*values: Any) -> float:
        for value in values:
            number = _safe_float(value, 0.0)
            if number > 0.0:
                return number
        return 0.0

    context["abshodeh_origin"] = _first_positive(
        pricing_pack.get("origin_abshodeh_toman"),
        snapshot.get("origin_abshodeh_toman"),
    )
    context["herat_origin"] = _first_positive(
        pricing_pack.get("origin_herat_toman"),
        snapshot.get("origin_herat_toman"),
    )
    context["xauusd_origin"] = _first_positive(
        pricing_pack.get("origin_xauusd"),
        snapshot.get("origin_xauusd"),
    )
    context["parity_origin"] = _first_positive(
        pricing_pack.get("origin_parity_toman"),
        snapshot.get("origin_parity_toman"),
    )
    if context["parity_origin"] <= 0.0:
        context["parity_origin"] = parity_toman(
            context["xauusd_origin"], context["herat_origin"]
        )
    bubble_start = _opt_float(pricing_pack.get("start_bubble_bps"))
    if bubble_start is None:
        bubble_start = _opt_float(snapshot.get("start_bubble_bps"))
    if bubble_start is None:
        bubble_start = bubble_bps_from_prices(
            context["abshodeh_origin"], context["parity_origin"]
        )
    context["bubble_bps_origin"] = (
        round(bubble_start, 3) if bubble_start is not None else None
    )
    context["market_regime"] = str(
        pricing_pack.get("market_regime")
        or snapshot.get("market_regime")
        or scenarios_payload.get("market_regime")
        or ""
    )[:40]
    context["conflict_state"] = str(pricing_pack.get("conflict_state") or "")[:48]

    for pack in packs:
        horizon = str(pack.get("horizon") or "").strip()
        if horizon in ("60m", "240m"):
            origin = _safe_float(pack.get("origin_abshodeh_toman"), 0.0)
            target_epoch = _safe_float(pack.get("target_epoch"), 0.0)
            context["horizon_targets"][horizon] = {
                "origin_abshodeh_toman": round(origin, 2) if origin > 0.0 else None,
                "target_epoch": int(target_epoch) if target_epoch > 0.0 else None,
            }

    layer1 = extract_layer1_abshodeh_deltas(scenarios_payload)
    context["layer1_abshodeh_delta_60m"] = layer1.get("60m")
    context["layer1_abshodeh_delta_240m"] = layer1.get("240m")
    prompt_payload = scenarios_payload.get("ai_prompt_payload")
    if isinstance(prompt_payload, Mapping):
        micro = prompt_payload.get("active_micro_patterns")
        if isinstance(micro, Sequence) and not isinstance(micro, (str, bytes)):
            context["active_micro_patterns"] = list(micro)[:8]
        if isinstance(prompt_payload.get("pod_votes"), Mapping):
            context["pod_votes"] = {
                k: prompt_payload["pod_votes"][k]
                for k in (
                    "bubble_pod",
                    "herat_pod",
                    "offer_microstructure_pod",
                    "cross_asset_leadlag_pod",
                    "xau_cloud_news_pod",
                )
                if k in prompt_payload["pod_votes"]
            }
        if isinstance(prompt_payload.get("news_context"), Mapping):
            context["news_context"] = dict(prompt_payload["news_context"])
    return context


def _bar_close(
    ohlcv_conn: sqlite3.Connection,
    *,
    series_code: str,
    as_of_epoch: int,
    min_bar_epoch: int,
) -> tuple[int, float] | None:
    """Closed 5m bar close for ``series_code`` (strictly causal lookup)."""

    try:
        return _lookup_closed_rollup_bar(
            ohlcv_conn,
            series_code=series_code,
            as_of_epoch=int(as_of_epoch),
            min_bar_epoch=int(min_bar_epoch),
            bar_sec=DEFAULT_ROLLUP_BAR_SEC,
        )
    except sqlite3.Error:
        return None


def _mark_triplet(
    ohlcv_conn: sqlite3.Connection,
    *,
    nominal_epoch: int,
    now_ts: int,
) -> dict[str, float | None]:
    """One causal ``abshodeh/herat/xauusd`` closed-bar mark set around a mark."""

    as_of = min(int(now_ts), int(nominal_epoch) + SHADOW_HORIZON_TOL_SEC)
    min_bar = int(nominal_epoch) - SHADOW_HORIZON_TOL_SEC
    marks: dict[str, float | None] = {}
    for name, series in (
        ("abshodeh", ABSHODEH_SERIES),
        ("herat", HERAT_SERIES),
        ("xauusd", XAU_SERIES),
    ):
        found = _bar_close(
            ohlcv_conn,
            series_code=series,
            as_of_epoch=as_of,
            min_bar_epoch=min_bar,
        )
        marks[name] = None if found is None else float(found[1])
    return marks


def settle_shadow_bubble_outcomes(
    db_path: Path | str = DEFAULT_SHADOW_BUBBLE_DB,
    *,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    now_epoch: int | None = None,
) -> int:
    """Causally settle pending challenger outcomes against closed 5m OHLCV bars.

    A horizon that spans a Tehran night is marked ``MARKET_CLOSED`` (never
    graded against a gapped bar), and a horizon whose bars never appear is
    marked ``NO_DATA`` after ``SHADOW_NO_DATA_AFTER_SEC``.
    """

    now_ts = int(now_epoch if now_epoch is not None else time.time())
    db_file = Path(db_path)
    ohlcv_file = Path(ohlcv_db_path)
    if not db_file.exists() or not ohlcv_file.exists():
        return 0
    try:
        ohlcv_conn = sqlite3.connect(f"file:{ohlcv_file}?mode=ro", uri=True)
    except sqlite3.Error:
        return 0

    settled = 0
    try:
        conn = sqlite3.connect(str(db_file), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            pending = conn.execute(
                """
                SELECT outcome_id, pred_id, role, model_id, horizon_sec, horizon_label,
                       origin_epoch, target_epoch, origin_abshodeh, origin_herat,
                       origin_xauusd, origin_bubble_bps,
                       pred_bubble_delta_bps, pred_herat_delta_toman,
                       pred_abshodeh_delta_toman, layer1_abshodeh_delta_toman
                FROM shadow_bubble_outcomes
                WHERE status = 'PENDING' AND target_epoch <= ?
                ORDER BY target_epoch ASC
                LIMIT 400
                """,
                (now_ts - DEFAULT_ROLLUP_BAR_SEC,),
            ).fetchall()
        except sqlite3.Error:
            conn.close()
            return 0

        try:
            for row in pending:
                outcome_id = int(row["outcome_id"])
                origin_epoch = int(row["origin_epoch"])
                target_epoch = int(row["target_epoch"])

                if crosses_tehran_overnight(origin_epoch, target_epoch):
                    conn.execute(
                        """
                        UPDATE shadow_bubble_outcomes
                        SET status = 'MARKET_CLOSED', settled_epoch = ?
                        WHERE outcome_id = ?
                        """,
                        (now_ts, outcome_id),
                    )
                    settled += 1
                    continue


                origin_marks: dict[str, float | None] = {
                    "abshodeh": _opt_float(row["origin_abshodeh"]),
                    "herat": _opt_float(row["origin_herat"]),
                    "xauusd": _opt_float(row["origin_xauusd"]),
                }
                if any(value is None for value in origin_marks.values()):
                    origin_marks = _mark_triplet(
                        ohlcv_conn, nominal_epoch=origin_epoch, now_ts=now_ts
                    )
                    if any(value is None for value in origin_marks.values()):
                        if now_ts - target_epoch > SHADOW_NO_DATA_AFTER_SEC:
                            conn.execute(
                                "UPDATE shadow_bubble_outcomes "
                                "SET status = 'NO_DATA', settled_epoch = ? "
                                "WHERE outcome_id = ?",
                                (now_ts, outcome_id),
                            )
                            settled += 1
                        continue
                    conn.execute(
                        """
                        UPDATE shadow_bubble_outcomes
                        SET origin_abshodeh = ?, origin_herat = ?, origin_xauusd = ?
                        WHERE outcome_id = ?
                        """,
                        (
                            origin_marks["abshodeh"],
                            origin_marks["herat"],
                            origin_marks["xauusd"],
                            outcome_id,
                        ),
                    )

                target_marks = _mark_triplet(
                    ohlcv_conn, nominal_epoch=target_epoch, now_ts=now_ts
                )
                if any(value is None for value in target_marks.values()):
                    if now_ts - target_epoch > SHADOW_NO_DATA_AFTER_SEC:
                        conn.execute(
                            "UPDATE shadow_bubble_outcomes "
                            "SET status = 'NO_DATA', settled_epoch = ? "
                            "WHERE outcome_id = ?",
                            (now_ts, outcome_id),
                        )
                        settled += 1
                    continue

                origin_parity = parity_toman(
                    float(origin_marks["xauusd"]), float(origin_marks["herat"])
                )
                target_parity = parity_toman(
                    float(target_marks["xauusd"]), float(target_marks["herat"])
                )
                origin_bubble = bubble_bps_from_prices(
                    float(origin_marks["abshodeh"]), origin_parity
                )
                target_bubble = bubble_bps_from_prices(
                    float(target_marks["abshodeh"]), target_parity
                )
                if origin_bubble is None or target_bubble is None:
                    if now_ts - target_epoch > SHADOW_NO_DATA_AFTER_SEC:
                        conn.execute(
                            "UPDATE shadow_bubble_outcomes "
                            "SET status = 'NO_DATA', settled_epoch = ? "
                            "WHERE outcome_id = ?",
                            (now_ts, outcome_id),
                        )
                        settled += 1
                    continue

                actual_bubble_delta = round(target_bubble - origin_bubble, 3)
                actual_herat_delta = round(
                    float(target_marks["herat"]) - float(origin_marks["herat"]), 2
                )
                actual_abshodeh_delta = round(
                    float(target_marks["abshodeh"]) - float(origin_marks["abshodeh"]),
                    2,
                )


                bubble_hit = _compute_shadow_hit(
                    direction_from_bps(
                        _safe_float(row["pred_bubble_delta_bps"], 0.0),
                        SHADOW_BUBBLE_DEADBAND_BPS,
                    ),
                    direction_from_bps(actual_bubble_delta, SHADOW_BUBBLE_DEADBAND_BPS),
                )
                herat_hit = _compute_shadow_hit(
                    direction_from_bps(
                        _safe_float(row["pred_herat_delta_toman"], 0.0),
                        SHADOW_HERAT_DEADBAND_TOMAN,
                    ),
                    direction_from_bps(actual_herat_delta, SHADOW_HERAT_DEADBAND_TOMAN),
                )
                abshodeh_hit = _compute_shadow_hit(
                    direction_from_bps(
                        _safe_float(row["pred_abshodeh_delta_toman"], 0.0),
                        SHADOW_ABSHODEH_DEADBAND_TOMAN,
                    ),
                    direction_from_bps(
                        actual_abshodeh_delta, SHADOW_ABSHODEH_DEADBAND_TOMAN
                    ),
                )

                pred_bubble = _opt_float(row["pred_bubble_delta_bps"])
                pred_herat = _opt_float(row["pred_herat_delta_toman"])
                pred_abshodeh = _opt_float(row["pred_abshodeh_delta_toman"])
                layer1_delta = _opt_float(row["layer1_abshodeh_delta_toman"])
                bubble_err = (
                    round(abs(actual_bubble_delta - pred_bubble), 3)
                    if pred_bubble is not None
                    else None
                )
                herat_err = (
                    round(abs(actual_herat_delta - pred_herat), 2)
                    if pred_herat is not None
                    else None
                )
                abshodeh_err = (
                    round(abs(actual_abshodeh_delta - pred_abshodeh), 2)
                    if pred_abshodeh is not None
                    else None
                )
                layer1_err = (
                    round(abs(actual_abshodeh_delta - layer1_delta), 2)
                    if layer1_delta is not None
                    else None
                )
                beat_layer1: int | None = None
                if abshodeh_err is not None and layer1_err is not None:
                    beat_layer1 = 1 if abshodeh_err < layer1_err else 0

                conn.execute(
                    """
                    UPDATE shadow_bubble_outcomes
                    SET status = 'SETTLED',
                        origin_abshodeh = ?, target_abshodeh = ?,
                        origin_herat = ?, target_herat = ?,
                        origin_xauusd = ?, target_xauusd = ?,
                        origin_bubble_bps = ?, target_bubble_bps = ?,
                        actual_bubble_delta_bps = ?, actual_herat_delta_toman = ?,
                        actual_abshodeh_delta_toman = ?,
                        bubble_dir_hit = ?, herat_dir_hit = ?, abshodeh_dir_hit = ?,
                        bubble_abs_err_bps = ?, herat_abs_err_toman = ?,
                        abshodeh_abs_err_toman = ?, layer1_abshodeh_abs_err_toman = ?,
                        beat_layer1_abshodeh = ?, settled_epoch = ?
                    WHERE outcome_id = ?
                    """,
                    (
                        origin_marks["abshodeh"],
                        target_marks["abshodeh"],
                        origin_marks["herat"],
                        target_marks["herat"],
                        origin_marks["xauusd"],
                        target_marks["xauusd"],
                        origin_bubble,
                        target_bubble,
                        actual_bubble_delta,
                        actual_herat_delta,
                        actual_abshodeh_delta,
                        bubble_hit,
                        herat_hit,
                        abshodeh_hit,
                        bubble_err,
                        herat_err,
                        abshodeh_err,
                        layer1_err,
                        beat_layer1,
                        now_ts,
                        outcome_id,
                    ),
                )
                settled += 1
            conn.commit()
        finally:
            conn.close()
    finally:
        ohlcv_conn.close()
    return settled



def _pct(hits: int, graded: int) -> float | None:
    """Percentage rounded to one decimal (``None`` when nothing was graded)."""

    return round(100.0 * int(hits) / int(graded), 1) if int(graded) > 0 else None


def _prediction_dict(row: sqlite3.Row) -> dict[str, Any]:
    """JSON-safe projection of one stored challenger prediction row."""

    return {
        "pred_id": int(row["pred_id"]),
        "tick_epoch": int(row["tick_epoch"]),
        "ts_epoch": int(row["ts_epoch"]),
        "ts_utc": _utc_iso(int(row["ts_epoch"])),
        "utc_date": str(row["utc_date"]),
        "role": str(row["role"]),
        "model_id": str(row["model_id"]),
        "status": str(row["status"]),
        "market_regime": str(row["market_regime"] or ""),
        "abshodeh_origin": _opt_float(row["abshodeh_origin"]),
        "herat_origin": _opt_float(row["herat_origin"]),
        "xauusd_origin": _opt_float(row["xauusd_origin"]),
        "parity_origin": _opt_float(row["parity_origin"]),
        "bubble_bps_origin": _opt_float(row["bubble_bps_origin"]),
        "layer1_abshodeh_delta_60m": _opt_float(row["layer1_abshodeh_delta_60m"]),
        "layer1_abshodeh_delta_240m": _opt_float(row["layer1_abshodeh_delta_240m"]),
        "bubble_dir_60m": str(row["bubble_dir_60m"] or ""),
        "bubble_delta_bps_60m": _opt_float(row["bubble_delta_bps_60m"]),
        "herat_dir_60m": str(row["herat_dir_60m"] or ""),
        "herat_delta_toman_60m": _opt_float(row["herat_delta_toman_60m"]),
        "final_abshodeh_delta_toman_60m": _opt_float(
            row["final_abshodeh_delta_toman_60m"]
        ),
        "confidence_60m": _opt_float(row["confidence_60m"]),
        "parity_mismatch_bps_60m": _opt_float(row["parity_mismatch_bps_60m"]),
        "bubble_dir_240m": str(row["bubble_dir_240m"] or ""),
        "bubble_delta_bps_240m": _opt_float(row["bubble_delta_bps_240m"]),
        "herat_dir_240m": str(row["herat_dir_240m"] or ""),
        "herat_delta_toman_240m": _opt_float(row["herat_delta_toman_240m"]),
        "final_abshodeh_delta_toman_240m": _opt_float(
            row["final_abshodeh_delta_toman_240m"]
        ),
        "confidence_240m": _opt_float(row["confidence_240m"]),
        "parity_mismatch_bps_240m": _opt_float(row["parity_mismatch_bps_240m"]),
        "key_drivers_fa": str(row["key_drivers_fa"] or ""),
        "invalidation_fa": str(row["invalidation_fa"] or ""),
        "analysis_fa": str(row["analysis_fa"] or ""),
        "latency_ms": int(row["latency_ms"] or 0),
        "prompt_tokens": int(row["prompt_tokens"] or 0),
        "completion_tokens": int(row["completion_tokens"] or 0),
        "reasoning_tokens": int(row["reasoning_tokens"] or 0),
        "est_cost_usd": round(_safe_float(row["est_cost_usd"], 0.0), 6),
        "error_text": str(row["error_text"] or ""),
    }



def build_shadow_bubble_dashboard_summary(
    db_path: Path | str = DEFAULT_SHADOW_BUBBLE_DB,
    *,
    as_of_epoch: int | None = None,
) -> dict[str, Any]:
    """Read-only dashboard block: latest per role, recent history & scorecard."""

    path = Path(db_path)
    now_ts = int(as_of_epoch if as_of_epoch is not None else time.time())
    summary: dict[str, Any] = {
        "available": False,
        "db_path": str(path),
        "generated_utc": _utc_iso(now_ts),
        "last_run_utc": None,
        "latest_by_role": {role: None for role in SHADOW_CHALLENGER_ROLES},
        "recent_history": [],
        "scorecard": [],
        "challengers": [
            {"role": role, "model_id": model_id}
            for role, model_id in SHADOW_CHALLENGER_MODELS
        ],
        "horizons": [label for _sec, label in SHADOW_HORIZONS],
        "daily_cap_per_model": SHADOW_BUBBLE_DAILY_CAP_PER_MODEL,
    }
    if not path.exists():
        return summary
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return summary

    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='shadow_bubble_predictions'"
        ).fetchone()
        if exists is None:
            return summary
        summary["available"] = True

        last_row = conn.execute(
            "SELECT MAX(ts_epoch) AS last_ts FROM shadow_bubble_predictions"
        ).fetchone()
        last_ts = _opt_float(last_row["last_ts"]) if last_row is not None else None
        summary["last_run_utc"] = _utc_iso(last_ts) if last_ts else None

        for role, _model_id in SHADOW_CHALLENGER_MODELS:
            row = conn.execute(
                """
                SELECT * FROM shadow_bubble_predictions
                WHERE role = ? AND status = 'VERIFIED' AND ts_epoch <= ?
                ORDER BY ts_epoch DESC, pred_id DESC
                LIMIT 1
                """,
                (role, now_ts),
            ).fetchone()
            summary["latest_by_role"][role] = (
                None if row is None else _prediction_dict(row)
            )

        for role, model_id in BLIND_SHADOW_CHALLENGER_MODELS:
            try:
                exists_row = conn.execute(
                    "SELECT 1 FROM shadow_bubble_predictions WHERE role = ? LIMIT 1",
                    (role,),
                ).fetchone()
                if exists_row is None:
                    continue
                latest_row = conn.execute(
                    """
                    SELECT * FROM shadow_bubble_predictions
                    WHERE role = ? AND status = 'VERIFIED' AND ts_epoch <= ?
                    ORDER BY ts_epoch DESC, pred_id DESC
                    LIMIT 1
                    """,
                    (role, now_ts),
                ).fetchone()
            except sqlite3.Error:
                continue
            summary["latest_by_role"][role] = (
                None if latest_row is None else _prediction_dict(latest_row)
            )
            summary["challengers"].append({"role": role, "model_id": model_id})

        recent_rows = conn.execute(
            """
            SELECT * FROM shadow_bubble_predictions
            WHERE ts_epoch <= ?
            ORDER BY ts_epoch DESC, pred_id DESC
            LIMIT 10
            """,
            (now_ts,),
        ).fetchall()
        summary["recent_history"] = [_prediction_dict(row) for row in recent_rows]

        try:
            score_rows = conn.execute(
                """
                SELECT role, model_id, horizon_label,
                       COUNT(*) AS total,
                       SUM(CASE WHEN status = 'SETTLED' THEN 1 ELSE 0 END) AS settled,
                       SUM(CASE WHEN status = 'MARKET_CLOSED' THEN 1 ELSE 0 END) AS closed_skipped,
                       SUM(CASE WHEN bubble_dir_hit = 1 THEN 1 ELSE 0 END) AS bubble_hits,
                       SUM(CASE WHEN bubble_dir_hit IN (0, 1) THEN 1 ELSE 0 END) AS bubble_graded,
                       SUM(CASE WHEN herat_dir_hit = 1 THEN 1 ELSE 0 END) AS herat_hits,
                       SUM(CASE WHEN herat_dir_hit IN (0, 1) THEN 1 ELSE 0 END) AS herat_graded,
                       SUM(CASE WHEN abshodeh_dir_hit = 1 THEN 1 ELSE 0 END) AS abshodeh_hits,
                       SUM(CASE WHEN abshodeh_dir_hit IN (0, 1) THEN 1 ELSE 0 END) AS abshodeh_graded,
                       AVG(CASE WHEN status = 'SETTLED' THEN bubble_abs_err_bps END) AS mean_bubble_err_bps,
                       AVG(CASE WHEN status = 'SETTLED' THEN herat_abs_err_toman END) AS mean_herat_err_toman,
                       AVG(CASE WHEN status = 'SETTLED' THEN abshodeh_abs_err_toman END) AS mean_abshodeh_err_toman,
                       AVG(CASE WHEN status = 'SETTLED' THEN layer1_abshodeh_abs_err_toman END) AS mean_layer1_err_toman,
                       SUM(CASE WHEN beat_layer1_abshodeh = 1 THEN 1 ELSE 0 END) AS beat_layer1,
                       SUM(CASE WHEN beat_layer1_abshodeh IN (0, 1) THEN 1 ELSE 0 END) AS beat_layer1_graded
                FROM shadow_bubble_outcomes
                GROUP BY role, model_id, horizon_label
                ORDER BY role ASC, horizon_label ASC
                """
            ).fetchall()
        except sqlite3.Error:
            score_rows = []


        scorecard: list[dict[str, Any]] = []
        for row in score_rows:
            scorecard.append(
                {
                    "role": str(row["role"]),
                    "model_id": str(row["model_id"]),
                    "horizon_label": str(row["horizon_label"]),
                    "total": int(row["total"] or 0),
                    "settled": int(row["settled"] or 0),
                    "closed_skipped": int(row["closed_skipped"] or 0),
                    "bubble_dir_hit_pct": _pct(
                        int(row["bubble_hits"] or 0), int(row["bubble_graded"] or 0)
                    ),
                    "herat_dir_hit_pct": _pct(
                        int(row["herat_hits"] or 0), int(row["herat_graded"] or 0)
                    ),
                    "abshodeh_dir_hit_pct": _pct(
                        int(row["abshodeh_hits"] or 0),
                        int(row["abshodeh_graded"] or 0),
                    ),
                    "mean_bubble_err_bps": (
                        round(float(row["mean_bubble_err_bps"]), 3)
                        if row["mean_bubble_err_bps"] is not None
                        else None
                    ),
                    "mean_herat_err_toman": (
                        round(float(row["mean_herat_err_toman"]), 1)
                        if row["mean_herat_err_toman"] is not None
                        else None
                    ),
                    "mean_abshodeh_err_toman": (
                        round(float(row["mean_abshodeh_err_toman"]), 1)
                        if row["mean_abshodeh_err_toman"] is not None
                        else None
                    ),
                    "mean_layer1_err_toman": (
                        round(float(row["mean_layer1_err_toman"]), 1)
                        if row["mean_layer1_err_toman"] is not None
                        else None
                    ),
                    "beat_layer1_pct": _pct(
                        int(row["beat_layer1"] or 0),
                        int(row["beat_layer1_graded"] or 0),
                    ),
                }
            )
        summary["scorecard"] = scorecard
    except sqlite3.Error:
        return summary
    finally:
        conn.close()
    return summary



def _challenger_prompt(
    market: Mapping[str, Any], *, blind: bool = False
) -> tuple[str, str]:
    """Deterministic (system, user) prompt pair for one challenger call.

    ``blind=True`` hides the Layer-1 baseline anchor and horizon targets so the
    challenger has to reason purely from the raw market state and pod signals.
    """

    blind_note = (
        "BLIND INDEPENDENT MODE: No Layer-1 baseline anchor or target is provided; "
        "estimate bubble and Herat moves purely from the raw market state and "
        "specialist pod signals.\n"
        if blind
        else ""
    )
    system_prompt = (
        "You are an independent, NON-BINDING shadow challenger for the Tehran\n"
        "melted-gold (Abshodeh) market. You never override the deterministic\n"
        "Layer-1 numbers; you only publish your own 60m and 240m expectation for\n"
        "the domestic bubble, the Herat dollar and the Abshodeh price.\n"
        "Evidence rules:\n"
        "- Use only numbers present in the JSON payload; never invent prices or levels.\n"
        "- bubble_delta_bps_<h> = your expected CHANGE of the domestic bubble in bps.\n"
        "- herat_delta_toman_<h> = your expected CHANGE of the Herat dollar in Toman.\n"
        "- final_abshodeh_delta_toman_<h> = your expected CHANGE of the Abshodeh price.\n"
        "- The three must satisfy EXACTLY this identity or the answer is rejected:\n"
        "  final_abshodeh_delta_toman = abshodeh_toman *\n"
        "    ((herat_delta_toman / herat_toman) + (bubble_delta_bps / 10000))\n"
        "- Direction enums are UP|DOWN|FLAT and must match the sign of their delta.\n"
        "- |bubble_delta_bps_<h>| <= 200, |herat_delta_toman_<h>| <= 15000,\n"
        "  0 <= confidence_<h> <= 1.\n"
        "- key_drivers_fa, invalidation_fa, analysis_fa: concise Persian sentences.\n"
        "- ALL 15 keys below are MANDATORY: emit BOTH confidence_60m AND\n"
        "  confidence_240m (even when the two horizons look identical); a single\n"
        "  missing confidence key is only backfilled as a last resort.\n"

        + blind_note
        + "Return exactly one JSON object with these 15 keys and nothing else:\n"
        '{"bubble_dir_60m":"UP|DOWN|FLAT","bubble_delta_bps_60m":0.0,'
        '"herat_dir_60m":"UP|DOWN|FLAT","herat_delta_toman_60m":0.0,'
        '"final_abshodeh_delta_toman_60m":0.0,"confidence_60m":0.0,'
        '"bubble_dir_240m":"UP|DOWN|FLAT","bubble_delta_bps_240m":0.0,'
        '"herat_dir_240m":"UP|DOWN|FLAT","herat_delta_toman_240m":0.0,'
        '"final_abshodeh_delta_toman_240m":0.0,"confidence_240m":0.0,'
        '"key_drivers_fa":"","invalidation_fa":"","analysis_fa":""}\n'
        "No markdown, no commentary outside the JSON."
    )
    user_payload = {
        "as_of_utc": _utc_iso(market.get("tick_epoch")),
        "market": {
            "abshodeh_toman": market.get("abshodeh_origin"),
            "parity_toman": market.get("parity_origin"),
            "herat_toman": market.get("herat_origin"),
            "xauusd": market.get("xauusd_origin"),
            "bubble_bps": market.get("bubble_bps_origin"),
            "market_regime": market.get("market_regime"),
            "conflict_state": market.get("conflict_state"),
        },
        "horizons_sec": {label: horizon_sec for horizon_sec, label in SHADOW_HORIZONS},
    }
    if not blind:
        user_payload["horizon_targets"] = market.get("horizon_targets") or {}
        user_payload["layer1_baseline_abshodeh_delta_toman"] = {
            "60m": market.get("layer1_abshodeh_delta_60m"),
            "240m": market.get("layer1_abshodeh_delta_240m"),
        }
    if market.get("active_micro_patterns"):
        user_payload["active_micro_patterns"] = market["active_micro_patterns"]
    if market.get("pod_votes"):
        user_payload["pod_votes"] = market["pod_votes"]
    if market.get("news_context"):
        user_payload["news_context"] = market["news_context"]
    return system_prompt, json.dumps(user_payload, ensure_ascii=False)


def _call_challenger(
    market: Mapping[str, Any],
    *,
    api_key: str,
    model_id: str,
    call_fn: Callable[..., Any] | None = None,
    timeout_sec: int = SHADOW_HTTP_TIMEOUT_SEC,
    blind: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any], str | None, int]:
    """One fail-open challenger call returning ``(decoded, tokens, error, latency_ms)``."""

    system_prompt, user_content = _challenger_prompt(market, blind=blind)
    runner: Callable[..., Any] = call_fn or call_openrouter_json
    started = time.monotonic()
    try:
        decoded, tokens, err = runner(
            system_prompt=system_prompt,
            user_content=user_content,
            api_key=str(api_key or ""),
            model_id=str(model_id),
            temperature=0.12,
            max_tokens=SHADOW_MAX_TOKENS,
            timeout_sec=max(int(timeout_sec or SHADOW_HTTP_TIMEOUT_SEC), 20),
            reasoning_effort="low",
        )
    except Exception as exc:  # noqa: BLE001 - a challenger must never break a tick
        latency_ms = int((time.monotonic() - started) * 1000)
        return None, {}, f"{type(exc).__name__}: {str(exc)[:160]}", latency_ms
    latency_ms = int((time.monotonic() - started) * 1000)
    token_map = dict(tokens) if isinstance(tokens, Mapping) else {}
    return decoded, token_map, err, latency_ms



def _record_shadow_usage(
    news_db_path: Path | str,
    *,
    now_ts: int,
    tokens: Mapping[str, Any],
    latency_ms: int,
    status: str,
    error_text: str,
    model_id: str,
) -> bool:
    """Fail-open ``news_api_usage`` bookkeeping for one challenger call."""

    try:
        NewsIntelStore(news_db_path).record_api_usage(
            now_epoch=int(now_ts),
            cluster_count=1,
            prompt_tokens=int(_safe_float(tokens.get("prompt_tokens"), 0.0)),
            candidates_tokens=int(_safe_float(tokens.get("candidates_tokens"), 0.0)),
            thoughts_tokens=int(_safe_float(tokens.get("thoughts_tokens"), 0.0)),
            latency_ms=int(latency_ms),
            status=str(status),
            error_text=str(error_text or "")[:200],
            model_id=str(model_id),
        )
        return True
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return False


def _last_prediction_epoch(db_path: Path | str) -> int | None:
    """Epoch of the newest stored challenger prediction (``None`` when empty)."""

    path = Path(db_path)
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            "SELECT MAX(ts_epoch) AS last_ts FROM shadow_bubble_predictions"
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    last_ts = _opt_float(row[0] if row else None)
    return int(last_ts) if last_ts else None


def _calls_today(
    conn: sqlite3.Connection,
    *,
    model_id: str,
    utc_date: str,
    role: str | None = None,
) -> int:
    """Billed challenger attempts for one model (or role) on one UTC date."""

    try:
        if role is not None:
            row = conn.execute(
                """
                SELECT COUNT(*) AS calls FROM shadow_bubble_predictions
                WHERE utc_date = ? AND role = ?
                  AND status IN ('VERIFIED', 'REJECTED_PARITY', 'ERROR')
                """,
                (str(utc_date), str(role)),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT COUNT(*) AS calls FROM shadow_bubble_predictions
                WHERE utc_date = ? AND model_id = ?
                  AND status IN ('VERIFIED', 'REJECTED_PARITY', 'ERROR')
                """,
                (str(utc_date), str(model_id)),
            ).fetchone()
    except sqlite3.Error:
        return 0
    return int(row["calls"] or 0) if row is not None else 0



def _insert_prediction(
    db_path: Path | str,
    *,
    market: Mapping[str, Any],
    now_ts: int,
    origin_epoch: int,
    role: str,
    model_id: str,
    status: str,
    meta: Mapping[str, Any],
    tokens: Mapping[str, Any],
    latency_ms: int,
    est_cost_usd: float,
    error_text: str,
    raw_json: str,
) -> int:
    """Persist one challenger answer and (when verified) its two outcome rows."""

    layer1_60m = market.get("layer1_abshodeh_delta_60m")
    layer1_240m = market.get("layer1_abshodeh_delta_240m")
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        cur = conn.execute(
            """
            INSERT INTO shadow_bubble_predictions (
                tick_epoch, ts_epoch, utc_date, role, model_id, status,
                abshodeh_origin, herat_origin, xauusd_origin, parity_origin,
                bubble_bps_origin, market_regime,
                layer1_abshodeh_delta_60m, layer1_abshodeh_delta_240m,
                bubble_dir_60m, bubble_delta_bps_60m, herat_dir_60m,
                herat_delta_toman_60m, final_abshodeh_delta_toman_60m,
                confidence_60m, parity_mismatch_bps_60m,
                bubble_dir_240m, bubble_delta_bps_240m, herat_dir_240m,
                herat_delta_toman_240m, final_abshodeh_delta_toman_240m,
                confidence_240m, parity_mismatch_bps_240m,
                key_drivers_fa, invalidation_fa, analysis_fa,
                latency_ms, prompt_tokens, completion_tokens, reasoning_tokens,
                est_cost_usd, error_text, raw_response_json
            ) VALUES (
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?,
                ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?
            )
            """,
            (
                int(market.get("tick_epoch") or now_ts),
                int(now_ts),
                _utc_date(now_ts),
                str(role),
                str(model_id),
                str(status),
                _opt_float(market.get("abshodeh_origin")),
                _opt_float(market.get("herat_origin")),
                _opt_float(market.get("xauusd_origin")),
                _opt_float(market.get("parity_origin")),
                _opt_float(market.get("bubble_bps_origin")),
                str(market.get("market_regime") or ""),
                _opt_float(layer1_60m),
                _opt_float(layer1_240m),
                meta.get("bubble_dir_60m"),
                meta.get("bubble_delta_bps_60m"),
                meta.get("herat_dir_60m"),
                meta.get("herat_delta_toman_60m"),
                meta.get("final_abshodeh_delta_toman_60m"),
                meta.get("confidence_60m"),
                meta.get("parity_mismatch_bps_60m"),
                meta.get("bubble_dir_240m"),
                meta.get("bubble_delta_bps_240m"),
                meta.get("herat_dir_240m"),
                meta.get("herat_delta_toman_240m"),
                meta.get("final_abshodeh_delta_toman_240m"),
                meta.get("confidence_240m"),
                meta.get("parity_mismatch_bps_240m"),
                str(meta.get("key_drivers_fa") or ""),
                str(meta.get("invalidation_fa") or ""),
                str(meta.get("analysis_fa") or ""),
                int(latency_ms),
                int(_safe_float(tokens.get("prompt_tokens"), 0.0)),
                int(_safe_float(tokens.get("candidates_tokens"), 0.0)),
                int(_safe_float(tokens.get("thoughts_tokens"), 0.0)),
                round(float(est_cost_usd), 6),
                str(error_text or "")[:400],
                str(raw_json or "")[:20000],
            ),
        )
        pred_id = int(cur.lastrowid)
        if status == "VERIFIED":
            layer1_by_horizon = {"60m": layer1_60m, "240m": layer1_240m}
            for horizon_sec, label in SHADOW_HORIZONS:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO shadow_bubble_outcomes (
                        pred_id, role, model_id, horizon_sec, horizon_label,
                        origin_epoch, target_epoch, status,
                        origin_abshodeh, origin_herat, origin_xauusd,
                        origin_bubble_bps,
                        pred_bubble_delta_bps, pred_herat_delta_toman,
                        pred_abshodeh_delta_toman, layer1_abshodeh_delta_toman
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pred_id,
                        str(role),
                        str(model_id),
                        int(horizon_sec),
                        str(label),
                        int(origin_epoch),
                        int(origin_epoch) + int(horizon_sec),
                        _opt_float(market.get("abshodeh_origin")),
                        _opt_float(market.get("herat_origin")),
                        _opt_float(market.get("xauusd_origin")),
                        _opt_float(market.get("bubble_bps_origin")),
                        meta.get(f"bubble_delta_bps_{label}"),
                        meta.get(f"herat_delta_toman_{label}"),
                        meta.get(f"final_abshodeh_delta_toman_{label}"),
                        _opt_float(layer1_by_horizon.get(label)),
                    ),
                )
        conn.commit()
        return pred_id
    finally:
        conn.close()



def run_shadow_bubble_herat_cycle(
    scenarios_payload: Mapping[str, Any],
    *,
    db_path: Path | str = DEFAULT_SHADOW_BUBBLE_DB,
    latest_json_path: Path | str = DEFAULT_SHADOW_BUBBLE_LATEST_JSON,
    news_db_path: Path | str = DEFAULT_NEWS_DB,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    env_path: Path | str = DEFAULT_NEWS_ENV_PATH,
    now_epoch: int | None = None,
    force: bool = False,
    include_blind: bool = False,
    call_fn: Callable[..., Any] | None = None,
    daily_cap: int = SHADOW_BUBBLE_DAILY_CAP_PER_MODEL,
) -> dict[str, Any]:
    """Settle, maybe run both challengers, then refresh the dashboard JSON.

    Challengers run only when ``force`` is set, or while the Tehran bazaar is
    open and at least ``SHADOW_BUBBLE_INTERVAL_SEC`` has passed since the last
    stored prediction, and only under the per-model daily cap. Settlement always
    runs first so a cycle never needs a network call to stay honest.

    ``include_blind=True`` adds the blind independent challenger (same cheap
    model, but its prompt never sees the Layer-1 anchor or horizon targets).
    """

    active_models: tuple[tuple[str, str], ...] = SHADOW_CHALLENGER_MODELS + (
        BLIND_SHADOW_CHALLENGER_MODELS if include_blind else ()
    )

    now_ts = int(now_epoch if now_epoch is not None else time.time())
    init_shadow_bubble_schema(db_path)

    settled = 0
    try:
        settled = settle_shadow_bubble_outcomes(
            db_path, ohlcv_db_path=ohlcv_db_path, now_epoch=now_ts
        )
    except sqlite3.Error:
        settled = 0

    market = build_market_context(scenarios_payload, as_of_epoch=now_ts)
    market_ready = (
        market["abshodeh_origin"] > 0.0
        and market["herat_origin"] > 0.0
        and market["xauusd_origin"] > 0.0
    )

    last_ts = _last_prediction_epoch(db_path)
    elapsed = None if last_ts is None else max(0, now_ts - last_ts)
    tehran_open = is_tehran_abshodeh_open(now_ts)
    if force:
        due, trigger_reason = True, "FORCED"
    elif not market_ready:
        due, trigger_reason = False, "SKIPPED_NO_MARKET"
    elif not tehran_open:
        due, trigger_reason = False, "TEHRAN_CLOSED"
    elif elapsed is not None and elapsed < SHADOW_BUBBLE_INTERVAL_SEC:
        due, trigger_reason = False, f"COOLDOWN:{elapsed}"
    else:
        due, trigger_reason = True, "SCHEDULED"

    tick_epoch = int(_safe_float(market.get("tick_epoch"), float(now_ts)))
    origin_epoch = tick_epoch if abs(now_ts - tick_epoch) <= 6 * 3600 else now_ts

    results: dict[str, dict[str, Any]] = {
        role: {
            "role": role,
            "model_id": model_id,
            "status": "SKIPPED_NOT_DUE" if not due else "SKIPPED",
            "pred_id": None,
            "est_cost_usd": 0.0,
            "latency_ms": 0,
            "parity_mismatch_bps_60m": None,
            "parity_mismatch_bps_240m": None,
            "reasons": [],
        }
        for role, model_id in active_models
    }

    if due and market_ready:
        api_key = ""
        try:
            api_key = str(load_openrouter_api_key(env_path) or "")
        except Exception:  # noqa: BLE001 - a missing key only skips this cycle
            api_key = ""
        cap = max(int(daily_cap), 0)
        utc_day = _utc_date(now_ts)


        for role, model_id in active_models:
            entry = results[role]
            calls_today = 0
            try:
                conn = sqlite3.connect(f"file:{Path(db_path)}?mode=ro", uri=True)
                conn.row_factory = sqlite3.Row
                try:
                    calls_today = _calls_today(
                        conn, model_id=model_id, utc_date=utc_day, role=role
                    )
                finally:
                    conn.close()
            except sqlite3.Error:
                calls_today = 0
            if cap > 0 and calls_today >= cap:
                entry["status"] = "SKIPPED_DAILY_CAP"
                entry["reasons"] = [f"calls_today={calls_today}>=cap={cap}"]
                continue
            if not api_key:
                entry["status"] = "SKIPPED_NO_API_KEY"
                continue

            decoded, tokens, err, latency_ms = _call_challenger(
                market,
                api_key=api_key,
                model_id=model_id,
                call_fn=call_fn,
                blind=role in BLIND_SHADOW_CHALLENGER_ROLES,
            )
            prompt_tokens = int(_safe_float(tokens.get("prompt_tokens"), 0.0))
            completion_tokens = int(_safe_float(tokens.get("candidates_tokens"), 0.0))
            reasoning_tokens = int(_safe_float(tokens.get("thoughts_tokens"), 0.0))
            billed = _opt_float(tokens.get("billed_cost_usd"))
            est_cost = (
                billed
                if billed is not None
                else estimate_call_cost_usd(
                    model_id,
                    prompt_tokens=prompt_tokens,
                    candidates_tokens=completion_tokens,
                    thoughts_tokens=reasoning_tokens,
                )
            )

            reasons: list[str] = []
            meta: dict[str, Any] = {}
            ok = False
            if err is None and isinstance(decoded, Mapping):
                ok, reasons, meta = verify_shadow_bubble_prediction(decoded, market)
            elif err is None:
                err = "invalid_json_payload"

            status = (
                "VERIFIED"
                if ok
                else ("ERROR" if err is not None else "REJECTED_PARITY")
            )
            error_text = (
                "" if ok else (str(err) if err is not None else "; ".join(reasons))
            )
            raw_json = (
                json.dumps(decoded, ensure_ascii=False)
                if isinstance(decoded, Mapping)
                else ""
            )
            pred_id: int | None = None
            try:
                pred_id = _insert_prediction(
                    db_path,
                    market=market,
                    now_ts=now_ts,
                    origin_epoch=origin_epoch,
                    role=role,
                    model_id=model_id,
                    status=status,
                    meta=meta,
                    tokens=tokens,
                    latency_ms=latency_ms,
                    est_cost_usd=est_cost,
                    error_text=error_text,
                    raw_json=raw_json,
                )
            except (sqlite3.Error, ValueError, TypeError) as exc:
                status = "ERROR"
                error_text = f"persist: {type(exc).__name__}"
                reasons = reasons or [error_text]

            _record_shadow_usage(
                news_db_path,
                now_ts=now_ts,
                tokens=tokens,
                latency_ms=latency_ms,
                status="OK" if ok else "ERROR",
                error_text=error_text,
                model_id=model_id,
            )
            entry.update(
                {
                    "status": status,
                    "pred_id": pred_id,
                    "est_cost_usd": round(float(est_cost), 6),
                    "latency_ms": int(latency_ms),
                    "parity_mismatch_bps_60m": meta.get("parity_mismatch_bps_60m"),
                    "parity_mismatch_bps_240m": meta.get("parity_mismatch_bps_240m"),
                    "reasons": reasons[:4],
                }
            )

    dashboard = build_shadow_bubble_dashboard_summary(db_path, as_of_epoch=now_ts)
    dashboard["last_cycle"] = {
        "due": due,
        "trigger_reason": trigger_reason,
        "tehran_open": tehran_open,
        "market_ready": market_ready,
        "settled": settled,
        "origin_epoch": origin_epoch,
        "utc_date": _utc_date(now_ts),
        "non_binding": True,
        "challengers": results,
        "market": {
            "abshodeh_toman": market["abshodeh_origin"],
            "herat_toman": market["herat_origin"],
            "xauusd": market["xauusd_origin"],
            "parity_toman": market["parity_origin"],
            "bubble_bps": market["bubble_bps_origin"],
            "market_regime": market["market_regime"],
            "layer1_abshodeh_delta_60m": market["layer1_abshodeh_delta_60m"],
            "layer1_abshodeh_delta_240m": market["layer1_abshodeh_delta_240m"],
        },
    }
    try:
        _atomic_write_json(latest_json_path, dashboard)
    except OSError:
        pass
    return dashboard

