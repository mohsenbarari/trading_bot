"""Phase P2 shadow-only structural challenger (3-factor joint distribution).

Pure Python stdlib module (imports cleanly under system ``/usr/bin/python3``
without ``numpy``/``pandas``/``lightgbm``/``scipy``/``requests``/``httpx``).

The engine is a **strictly non-binding** challenger that runs alongside the V2
pipeline and never mutates a V2 number, bundle, signal or layer-1 snapshot:

* Pathway 1 - ``price_anchor_pod`` direct anchor (point estimate + band).
* Pathway 2 - a 3-factor structural decomposition of the Abshodeh return::

      r_A = r_X (global XAU) + r_H (Herat dollar) + dB (domestic bubble) + micro

  where the joint residual is either resampled from empirical 5m OHLCV triples
  (keeping the negative Herat-Bubble correlation) or drawn from a correlated
  Gaussian (3x3 Cholesky, ``rho_hb = -0.55``).
* A deterministic probabilistic mixture of the two pathways yields one unified
  ``P10/P50/P90`` distribution, from which non-overlapping directional event
  probabilities are computed.
* An explicit abstain gate separates "no directional edge" from a *confident*
  range call (``CALL_RANGE``).

Everything recorded lands in the isolated ``p2_shadow_ledger.sqlite3`` and the
``p2_shadow_latest.json`` dashboard file; nothing here writes to
``scenarios_latest.json``, ``signal_bus.sqlite3``, ``scenario_ledger.sqlite3``
or any ``.pkl`` bundle.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import sqlite3
import statistics
import time
from typing import Any, Mapping, Sequence

from core.market_intelligence.pod_orchestrator.contracts import (
    DEFAULT_OHLCV_DB,
    DEFAULT_POD_OUTPUT_DIR,
    HORIZON_SECONDS,
    POD_HORIZONS,
    crosses_tehran_overnight,
    epoch_to_utc_iso,
    is_global_xau_market_open,
    is_herat_market_open,
    is_signal_expired,
    is_tehran_abshodeh_open,
    normalize_probabilities,
)

P2_SHADOW_SCHEMA_VERSION = "p2_shadow_v1"
DEFAULT_P2_SHADOW_DB = DEFAULT_POD_OUTPUT_DIR / "p2_shadow_ledger.sqlite3"
DEFAULT_P2_SHADOW_LATEST_JSON = DEFAULT_POD_OUTPUT_DIR / "p2_shadow_latest.json"

P2_DEADBAND_BPS: dict[str, float] = {"30m": 10.0, "60m": 15.0, "240m": 25.0}
P2_SAMPLE_COUNT = 500
P2_EMPIRICAL_LOOKBACK_DAYS = 14
P2_MIN_EMPIRICAL_SAMPLES = 24
P2_MICRO_RESIDUAL_CAP_BPS = 12.0
P2_ADAPTIVE_PRIOR_WEIGHT = 0.50
P2_ADAPTIVE_PRIOR_N = 12
P2_ADAPTIVE_WINDOW_N = 80
P2_SETTLE_TOLERANCE_SEC = 600
P2_BAR_SHIFT_5M_SEC = 300
P2_NO_DATA_AFTER_SEC = 3 * 86400

# ``gold-parity-v1``: one 17-carat Mesghal holds ``4.6083 * 0.705`` fine grams and
# one troy ounce is ``31.1034768`` grams, so parity Toman = xauusd * herat * F.
MESGHAL_PER_OUNCE_FACTOR = (4.6083 * 0.705) / 31.1034768

ABSHODEH_SERIES = "ABSHODEH_PAPER_TOMORROW"
HERAT_SERIES = "HERAT_PAPER_TOMORROW"
XAU_SERIES = "XAUUSD"

DECISION_LABELS_FA: dict[str, str] = {
    "CALL_UP": "صعودی",
    "CALL_DOWN": "نزولی",
    "CALL_RANGE": "رنج قطعی",
    "ABSTAIN": "خودداری از اعلام جهت",
}

#: Fallback correlated-Gaussian sigmas (bps) when empirical triples are sparse.
_P2_DEFAULT_SIGMAS_BPS: dict[str, tuple[float, float, float]] = {
    "30m": (16.0, 20.0, 16.0),
    "60m": (24.0, 30.0, 22.0),
    "240m": (48.0, 60.0, 44.0),
}
_P2_RHO_HB = -0.55
_P2_RHO_XB = -0.25
_P2_RHO_XH = 0.10

#: z(p90) for a normal distribution; converts a P10-P90 band into a sigma.
_P2_SIGMA_DIVISOR = 2.563103131
_P2_HERAT_ALIGN_TOL_SEC = 1_800
_P2_XAU_ALIGN_TOL_SEC = 7_200
_P2_OUTLIER_CLIP_BPS = 800.0


def _safe_float(value: Any, default: float = 0.0) -> float:
    """Best-effort finite float coercion."""

    try:
        result = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(result):
        return float(default)
    return result


def _opt_float(value: Any) -> float | None:
    """Finite float or ``None`` (used for nullable database columns)."""

    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result):
        return None
    return result


def _clamp(value: float, low: float, high: float) -> float:
    """Clamp ``value`` into ``[low, high]`` (NaN-safe)."""

    if not math.isfinite(value):
        return float(low)
    return max(float(low), min(float(high), float(value)))


def _utc_iso(epoch: int | float | None) -> str:
    """UTC ISO-8601 second precision (empty string for invalid input)."""

    return epoch_to_utc_iso(epoch)


def _write_json_atomic(path: Path | str, payload: Mapping[str, Any]) -> None:
    """Tiny stdlib-only atomic JSON writer (``tmp`` file + ``os.replace``)."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}-{int(time.time() * 1000)}")
    data = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _open_readonly_sqlite(path: Path | str) -> sqlite3.Connection | None:
    """Open a SQLite file strictly read-only (``mode=ro`` -> ``immutable=1``)."""

    target = Path(path)
    if not target.exists():
        return None
    for suffix in ("mode=ro", "immutable=1"):
        try:
            conn = sqlite3.connect(
                f"file:{target}?{suffix}", uri=True, timeout=10.0
            )
            conn.row_factory = sqlite3.Row
            return conn
        except sqlite3.Error:
            continue
    return None

def _quantile(sorted_values: Sequence[float], q: float) -> float:
    """Exact linear-interpolation quantile on an already sorted sequence."""

    n = len(sorted_values)
    if n <= 0:
        return 0.0
    if n == 1:
        return float(sorted_values[0])
    position = _clamp(q, 0.0, 1.0) * (n - 1)
    lower = int(math.floor(position))
    upper = min(lower + 1, n - 1)
    fraction = position - lower
    return float(sorted_values[lower]) * (1.0 - fraction) + float(
        sorted_values[upper]
    ) * fraction


def _inv_normal(p: float) -> float:
    """Acklam's inverse normal CDF (pure stdlib, ``|error| < 1.15e-9``)."""

    if not math.isfinite(p):
        return 0.0
    if p <= 0.0:
        return -8.0
    if p >= 1.0:
        return 8.0
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (
            ((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]
        ) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    if p > phigh:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(
            ((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]
        ) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    q = p - 0.5
    r = q * q
    return (
        (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q
    ) / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)


def _cholesky3(cov: Sequence[Sequence[float]]) -> list[list[float]]:
    """Lower-triangular Cholesky factor of a 3x3 covariance (fail-open)."""

    c00 = float(cov[0][0])
    c10 = float(cov[1][0])
    c11 = float(cov[1][1])
    c20 = float(cov[2][0])
    c21 = float(cov[2][1])
    c22 = float(cov[2][2])
    if not all(math.isfinite(v) and v > 0.0 for v in (c00, c11, c22)):
        return [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
    l00 = math.sqrt(c00)
    l10 = c10 / l00
    l20 = c20 / l00
    inner11 = c11 - l10 * l10
    if inner11 <= 0.0:
        return [
            [l00, 0.0, 0.0],
            [0.0, math.sqrt(c11), 0.0],
            [0.0, 0.0, math.sqrt(c22)],
        ]
    l11 = math.sqrt(inner11)
    l21 = (c21 - l20 * l10) / l11
    inner22 = c22 - l20 * l20 - l21 * l21
    l22 = math.sqrt(inner22) if inner22 > 0.0 else math.sqrt(c22) * 0.25
    return [[l00, 0.0, 0.0], [l10, l11, 0.0], [l20, l21, l22]]

@dataclass(frozen=True)
class P2MarketSnapshot:
    """Immutable read-only view of the layer-1 origin market state."""

    tick_epoch: int
    origin_abshodeh_toman: float
    origin_parity_toman: float
    parity_valid: bool
    origin_herat_toman: float
    origin_xauusd: float
    start_bubble_bps: float
    market_regime: str
    vol_scale: float
    news_shock_multiplier: float
    tehran_open: bool
    herat_open: bool
    xau_open: bool


def _first_pack(layer1_snapshot: Mapping[str, Any]) -> Mapping[str, Any]:
    """First horizon pack in a layer-1 snapshot (``{}`` when absent)."""

    packs = layer1_snapshot.get("packs")
    if isinstance(packs, Sequence) and not isinstance(packs, (str, bytes)):
        for pack in packs:
            if isinstance(pack, Mapping):
                return pack
    return {}


def build_p2_market_snapshot(
    layer1_snapshot: Mapping[str, Any],
    *,
    fallback_tick_epoch: int | None = None,
) -> P2MarketSnapshot:
    """Extract the immutable P2 origin snapshot (never mutates the input)."""

    payload: Mapping[str, Any] = layer1_snapshot or {}
    market_raw = payload.get("market_snapshot")
    market: Mapping[str, Any] = market_raw if isinstance(market_raw, Mapping) else {}
    pack = _first_pack(payload)

    tick_epoch = int(
        _safe_float(
            payload.get("tick_epoch"),
            _safe_float(
                market.get("tick_epoch"), _safe_float(pack.get("tick_epoch"), 0.0)
            ),
        )
    )
    if tick_epoch <= 0 and fallback_tick_epoch is not None:
        tick_epoch = int(fallback_tick_epoch)
    origin_abshodeh = _safe_float(
        market.get("origin_abshodeh_toman"),
        _safe_float(pack.get("origin_abshodeh_toman"), 0.0),
    )
    origin_herat = _safe_float(
        market.get("origin_herat_toman"),
        _safe_float(pack.get("origin_herat_toman"), 0.0),
    )
    origin_xauusd = _safe_float(
        market.get("origin_xauusd"), _safe_float(pack.get("origin_xauusd"), 0.0)
    )
    origin_parity = _safe_float(
        market.get("origin_parity_toman"),
        _safe_float(pack.get("origin_parity_toman"), 0.0),
    )
    if origin_parity <= 0.0 and origin_xauusd > 0.0 and origin_herat > 0.0:
        origin_parity = origin_xauusd * origin_herat * MESGHAL_PER_OUNCE_FACTOR

    parity_valid = market.get("parity_valid")
    if parity_valid is None:
        parity_valid = bool(origin_parity > 0.0 and origin_abshodeh > 0.0)
    parity_valid = bool(parity_valid) and origin_parity > 0.0

    start_bubble = _safe_float(
        market.get("start_bubble_bps"),
        _safe_float(pack.get("start_bubble_bps"), 0.0),
    )
    if start_bubble == 0.0 and origin_abshodeh > 0.0 and origin_parity > 0.0:
        start_bubble = 10_000.0 * (origin_abshodeh / origin_parity - 1.0)

    market_regime = str(
        market.get("market_regime") or pack.get("market_regime") or "CALM_RANGE"
    )
    vol_scale = _clamp(_safe_float(market.get("vol_scale"), 1.0), 0.65, 2.0)
    news_shock = _clamp(
        _safe_float(market.get("news_shock_multiplier"), 1.0), 1.0, 1.8
    )

    return P2MarketSnapshot(
        tick_epoch=tick_epoch,
        origin_abshodeh_toman=origin_abshodeh,
        origin_parity_toman=origin_parity,
        parity_valid=parity_valid,
        origin_herat_toman=origin_herat,
        origin_xauusd=origin_xauusd,
        start_bubble_bps=start_bubble,
        market_regime=market_regime,
        vol_scale=vol_scale,
        news_shock_multiplier=news_shock,
        tehran_open=bool(is_tehran_abshodeh_open(tick_epoch)),
        herat_open=bool(is_herat_market_open(tick_epoch)),
        xau_open=bool(is_global_xau_market_open(tick_epoch)),
    )

def _load_closed_bars(
    conn: sqlite3.Connection,
    series_code: str,
    *,
    start_epoch: int,
    tick_epoch: int,
) -> tuple[list[int], list[float]]:
    """Closed 5m closes converted to their exact bar-close epoch."""

    try:
        rows = conn.execute(
            """
            SELECT bar_epoch, close
            FROM rollup_bars
            WHERE timeframe = '5m' AND series_code = ?
              AND bar_epoch >= ? AND bar_epoch <= ?
            ORDER BY bar_epoch ASC
            """,
            (
                str(series_code),
                int(start_epoch) - P2_BAR_SHIFT_5M_SEC,
                int(tick_epoch),
            ),
        ).fetchall()
    except sqlite3.Error:
        return [], []
    epochs: list[int] = []
    closes: list[float] = []
    for row in rows:
        bar_epoch = int(_safe_float(row[0], 0.0))
        close = _safe_float(row[1], 0.0)
        close_epoch = bar_epoch + P2_BAR_SHIFT_5M_SEC
        if close_epoch > int(tick_epoch) or close <= 0.0:
            continue
        epochs.append(close_epoch)
        closes.append(close)
    return epochs, closes


def _asof_value(
    epochs: Sequence[int],
    closes: Sequence[float],
    target_epoch: int,
    tolerance_sec: int,
) -> float | None:
    """Latest close whose bar-close epoch is at or before ``target_epoch``."""

    index = bisect_right(epochs, int(target_epoch)) - 1
    if index < 0 or index >= len(closes):
        return None
    if int(target_epoch) - int(epochs[index]) > int(tolerance_sec):
        return None
    return float(closes[index])


def _pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Pearson correlation, ``None`` when < 5 samples or zero variance."""

    n = min(len(xs), len(ys))
    if n < 5:
        return None
    mean_x = sum(xs[:n]) / n
    mean_y = sum(ys[:n]) / n
    var_x = sum((xs[i] - mean_x) ** 2 for i in range(n))
    var_y = sum((ys[i] - mean_y) ** 2 for i in range(n))
    if var_x <= 0.0 or var_y <= 0.0:
        return None
    cov = sum((xs[i] - mean_x) * (ys[i] - mean_y) for i in range(n))
    return float(cov / math.sqrt(var_x * var_y))


def load_empirical_factor_residuals(
    ohlcv_db_path: Path | str,
    *,
    tick_epoch: int,
    horizon: str,
    lookback_days: int = P2_EMPIRICAL_LOOKBACK_DAYS,
) -> tuple[list[tuple[float, float, float]], float | None]:
    """Empirical, mean-centered joint (XAU, Herat, Bubble) residual triples.

    Returns ``(centered_triples, corr_hb)`` where ``corr_hb`` is the Pearson
    correlation between the Herat return and the bubble change. Triples are
    strictly causal: only bars whose ``bar_epoch + 300`` is at or before
    ``tick_epoch`` are used, and an overnight spanning pair is skipped.
    """

    key = str(horizon)
    step_sec = HORIZON_SECONDS.get(key)
    if step_sec is None:
        return [], None
    tick = int(tick_epoch)
    start = tick - max(int(lookback_days), 1) * 86_400
    conn = _open_readonly_sqlite(ohlcv_db_path)
    if conn is None:
        return [], None
    try:
        absh_epochs, absh_closes = _load_closed_bars(
            conn, ABSHODEH_SERIES, start_epoch=start, tick_epoch=tick
        )
        herat_epochs, herat_closes = _load_closed_bars(
            conn, HERAT_SERIES, start_epoch=start, tick_epoch=tick
        )
        xau_epochs, xau_closes = _load_closed_bars(
            conn, XAU_SERIES, start_epoch=start, tick_epoch=tick
        )
    finally:
        conn.close()
    if not absh_epochs:
        return [], None

    aligned: dict[int, tuple[float, float, float]] = {}
    for index, close_epoch in enumerate(absh_epochs):
        herat = _asof_value(
            herat_epochs, herat_closes, close_epoch, _P2_HERAT_ALIGN_TOL_SEC
        )
        xau = _asof_value(xau_epochs, xau_closes, close_epoch, _P2_XAU_ALIGN_TOL_SEC)
        if herat is None or xau is None:
            continue
        aligned[close_epoch] = (absh_closes[index], herat, xau)
    if len(aligned) < 2:
        return [], None

    aligned_epochs = sorted(aligned)
    triples: list[tuple[float, float, float]] = []
    for t0 in aligned_epochs:
        lower = t0 + step_sec
        position = bisect_left(aligned_epochs, lower)
        t1: int | None = None
        while position < len(aligned_epochs):
            candidate = aligned_epochs[position]
            if candidate > lower + 600:
                break
            t1 = candidate
            break
        if t1 is None:
            continue
        if crosses_tehran_overnight(t0, t1):
            continue
        a0, h0, x0 = aligned[t0]
        a1, h1, x1 = aligned[t1]
        factor0 = x0 * h0 * MESGHAL_PER_OUNCE_FACTOR
        factor1 = x1 * h1 * MESGHAL_PER_OUNCE_FACTOR
        if factor0 <= 0.0 or factor1 <= 0.0 or a1 <= 0.0:
            continue
        r_x = 10_000.0 * (x1 / x0 - 1.0) if x0 > 0.0 else 0.0
        r_h = 10_000.0 * (h1 / h0 - 1.0)
        b0 = 10_000.0 * (a0 / factor0 - 1.0)
        b1 = 10_000.0 * (a1 / factor1 - 1.0)
        dbub = b1 - b0
        if (
            abs(r_x) > _P2_OUTLIER_CLIP_BPS
            or abs(r_h) > _P2_OUTLIER_CLIP_BPS
            or abs(dbub) > _P2_OUTLIER_CLIP_BPS
        ):
            continue
        triples.append((r_x, r_h, dbub))
    if not triples:
        return [], None

    mean_x = sum(item[0] for item in triples) / len(triples)
    mean_h = sum(item[1] for item in triples) / len(triples)
    mean_b = sum(item[2] for item in triples) / len(triples)
    centered = [
        (item[0] - mean_x, item[1] - mean_h, item[2] - mean_b) for item in triples
    ]
    corr_hb = _pearson(
        [item[1] for item in centered], [item[2] for item in centered]
    )
    return centered, corr_hb

def _signal_view(entry: Any, tick_epoch: int) -> dict[str, Any] | None:
    """Normalise a ``PodSignal`` or mapping into a small read-only view."""

    if entry is None:
        return None
    if isinstance(entry, Mapping):
        fields: Mapping[str, Any] = entry
        raw_evidence = fields.get("evidence")
        pod_name = str(fields.get("pod_name") or "")
        horizon = str(fields.get("horizon") or "")
        expired = False
    elif hasattr(entry, "pod_name"):
        raw_evidence = getattr(entry, "evidence", None)
        pod_name = str(getattr(entry, "pod_name", "") or "")
        horizon = str(getattr(entry, "horizon", "") or "")
        try:
            expired = bool(is_signal_expired(entry, int(tick_epoch)))
        except (AttributeError, TypeError, ValueError):
            expired = False
        fields = {
            "status": getattr(entry, "status", "OK"),
            "pred_bps": getattr(entry, "pred_bps", 0.0),
            "p10_bps": getattr(entry, "p10_bps", 0.0),
            "p90_bps": getattr(entry, "p90_bps", 0.0),
            "confidence": getattr(entry, "confidence", 0.0),
        }
    else:
        return None
    if not pod_name or not horizon:
        return None
    evidence: Mapping[str, Any] = {}
    if isinstance(raw_evidence, Mapping):
        evidence = raw_evidence
    elif isinstance(raw_evidence, str) and raw_evidence:
        try:
            parsed = json.loads(raw_evidence)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, Mapping):
            evidence = parsed
    if bool(evidence.get("expired")):
        expired = True
    evidence_target = _safe_float(evidence.get("target_epoch"), 0.0)
    if evidence_target > 0.0 and int(tick_epoch) > 0 and evidence_target <= tick_epoch:
        expired = True

    pred_bps = _safe_float(fields.get("pred_bps"), 0.0)
    p10_bps = _safe_float(fields.get("p10_bps"), pred_bps)
    p90_bps = _safe_float(fields.get("p90_bps"), pred_bps)
    return {
        "pod_name": pod_name,
        "horizon": horizon,
        "status": str(fields.get("status") or "OK").upper(),
        "pred_bps": pred_bps,
        "p10_bps": min(p10_bps, p90_bps),
        "p90_bps": max(p10_bps, p90_bps),
        "confidence": _clamp(_safe_float(fields.get("confidence"), 0.0), 0.0, 1.0),
        "expired": bool(expired),
    }


def _signal_index(
    signals: Sequence[Any] | Mapping[Any, Any], tick_epoch: int
) -> dict[tuple[str, str], dict[str, Any]]:
    """``(pod_name, horizon) -> view`` index accepting signals or plain dicts."""

    index: dict[tuple[str, str], dict[str, Any]] = {}
    entries: list[Any] = []
    if isinstance(signals, Mapping):
        for key, value in signals.items():
            if isinstance(key, tuple) and len(key) == 2 and isinstance(value, Mapping):
                merged = dict(value)
                merged.setdefault("pod_name", key[0])
                merged.setdefault("horizon", key[1])
                entries.append(merged)
                continue
            entries.append(value)
    elif signals is not None:
        entries = list(signals)
    for entry in entries:
        view = _signal_view(entry, tick_epoch)
        if view is None:
            continue
        index[(view["pod_name"], view["horizon"])] = view
    return index


def _usable(view: Mapping[str, Any] | None) -> bool:
    """A pod view counts only when it is ``OK`` and not expired."""

    return bool(
        view is not None
        and str(view.get("status")) == "OK"
        and not bool(view.get("expired"))
    )

def _v2_baseline(
    layer1_snapshot: Mapping[str, Any],
    horizon: str,
    origin_abshodeh_toman: float,
) -> dict[str, Any]:
    """Matched V2 ``SCENARIO_A_MAIN`` baseline for one horizon (read-only)."""

    pack: Mapping[str, Any] = {}
    packs = layer1_snapshot.get("packs")
    if isinstance(packs, Sequence) and not isinstance(packs, (str, bytes)):
        for item in packs:
            if isinstance(item, Mapping) and str(item.get("horizon")) == horizon:
                pack = item
                break
    target = 0.0
    p10 = 0.0
    p90 = 0.0
    prob_up = 0.0
    prob_range = 0.0
    prob_down = 0.0
    scenarios = pack.get("scenarios")
    rows = scenarios if isinstance(scenarios, Sequence) else []
    for scenario in rows:
        if not isinstance(scenario, Mapping):
            continue
        probability = max(_safe_float(scenario.get("probability"), 0.0), 0.0)
        direction = str(scenario.get("direction") or "").upper()
        if str(scenario.get("scenario_id")) == "SCENARIO_A_MAIN":
            target = _safe_float(scenario.get("target_price_toman"), 0.0)
            p10 = _safe_float(scenario.get("p10_price_toman"), 0.0)
            p90 = _safe_float(scenario.get("p90_price_toman"), 0.0)
        if direction == "UP":
            prob_up += probability
        elif direction == "DOWN":
            prob_down += probability
        else:
            prob_range += probability
    if target <= 0.0:
        target = _safe_float(pack.get("anchor_price_toman"), 0.0)
    if target <= 0.0:
        target = float(origin_abshodeh_toman)
    if p10 <= 0.0:
        p10 = target
    if p90 <= 0.0:
        p90 = target
    p10 = min(p10, target)
    p90 = max(p90, target)
    probs = normalize_probabilities([prob_up, prob_range, prob_down])
    if len(probs) != 3:
        probs = [1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0]
    return {
        "v2_target_toman": round(target, 2),
        "v2_p10_toman": round(p10, 2),
        "v2_p90_toman": round(p90, 2),
        "v2_prob_up": probs[0],
        "v2_prob_range": probs[1],
        "v2_prob_down": probs[2],
        "v2_consensus_direction": str(pack.get("consensus_direction") or "RANGE"),
    }


def _interval_sigma(view: Mapping[str, Any] | None, default: float) -> float:
    """Blend a default sigma with a pod's P10-P90 width when available."""

    if not _usable(view):
        return float(default)
    width = abs(
        _safe_float(view.get("p90_bps"), 0.0) - _safe_float(view.get("p10_bps"), 0.0)
    ) / _P2_SIGMA_DIVISOR
    if width <= 0.0 or not math.isfinite(width):
        return float(default)
    return 0.5 * float(default) + 0.5 * float(width)


def _confidence_weighted_mean(views: Sequence[Mapping[str, Any]]) -> float:
    """Confidence-weighted mean of the given usable pod views."""

    if not views:
        return 0.0
    weights = [
        _clamp(_safe_float(view.get("confidence"), 0.0), 0.0, 1.0) for view in views
    ]
    if sum(weights) <= 0.0:
        weights = [1.0] * len(views)
    total = sum(weights)
    return sum(
        weights[i] * _safe_float(views[i].get("pred_bps"), 0.0)
        for i in range(len(views))
    ) / total


def _sample_residuals(
    rng: random.Random,
    empirical: Sequence[tuple[float, float, float]],
    sigmas: tuple[float, float, float],
    scale: float,
    *,
    xau_open: bool,
) -> tuple[list[float], list[float], list[float]]:
    """Draw ``P2_SAMPLE_COUNT`` joint (XAU, Herat, Bubble) residuals."""

    eps_x: list[float] = []
    eps_h: list[float] = []
    eps_b: list[float] = []
    if len(empirical) >= P2_MIN_EMPIRICAL_SAMPLES:
        count = len(empirical)
        for _ in range(P2_SAMPLE_COUNT):
            item = empirical[rng.randrange(count)]
            eps_x.append(0.0 if not xau_open else float(item[0]) * scale)
            eps_h.append(float(item[1]) * scale)
            eps_b.append(float(item[2]) * scale)
        return eps_x, eps_h, eps_b

    sx, sh, sb = sigmas
    sx = max(float(sx) * scale, 1e-6)
    sh = max(float(sh) * scale, 1e-6)
    sb = max(float(sb) * scale, 1e-6)
    cov = [
        [sx * sx, _P2_RHO_XH * sx * sh, _P2_RHO_XB * sx * sb],
        [_P2_RHO_XH * sx * sh, sh * sh, _P2_RHO_HB * sh * sb],
        [_P2_RHO_XB * sx * sb, _P2_RHO_HB * sh * sb, sb * sb],
    ]
    chol = _cholesky3(cov)
    for _ in range(P2_SAMPLE_COUNT):
        zx = rng.gauss(0.0, 1.0)
        zh = rng.gauss(0.0, 1.0)
        zb = rng.gauss(0.0, 1.0)
        ex = chol[0][0] * zx
        eh = chol[1][0] * zx + chol[1][1] * zh
        eb = chol[2][0] * zx + chol[2][1] * zh + chol[2][2] * zb
        eps_x.append(0.0 if not xau_open else ex)
        eps_h.append(eh)
        eps_b.append(eb)
    return eps_x, eps_h, eps_b


def _factor_pathway(
    snapshot: P2MarketSnapshot,
    index: Mapping[tuple[str, str], Mapping[str, Any]],
    horizon: str,
    *,
    ohlcv_db_path: Path | str | None,
) -> dict[str, Any]:
    """Pathway 2: the 3-factor structural sampler (``r_A = r_X + r_H + dB``)."""

    tick_epoch = snapshot.tick_epoch
    xau_sig = index.get(("structure_global_pod", horizon))
    herat_sig = index.get(("herat_pod", horizon))
    bubble_sig = index.get(("bubble_pod", horizon))

    if not snapshot.xau_open:
        mu_x = 0.0
    else:
        mu_x = _safe_float(xau_sig.get("pred_bps"), 0.0) if _usable(xau_sig) else 0.0
    mu_h = (
        _safe_float(herat_sig.get("pred_bps"), 0.0)
        if snapshot.herat_open and _usable(herat_sig)
        else 0.0
    )
    mu_b = (
        _safe_float(bubble_sig.get("pred_bps"), 0.0) if _usable(bubble_sig) else 0.0
    )

    micro_views = [
        view
        for view in (
            index.get(("offer_microstructure_pod", horizon)),
            index.get(("cross_asset_leadlag_pod", horizon)),
        )
        if _usable(view)
    ]
    mu_micro = (
        _clamp(
            0.25 * _confidence_weighted_mean(micro_views),
            -P2_MICRO_RESIDUAL_CAP_BPS,
            P2_MICRO_RESIDUAL_CAP_BPS,
        )
        if micro_views
        else 0.0
    )

    empirical: list[tuple[float, float, float]] = []
    corr_hb: float | None = None
    if ohlcv_db_path:
        try:
            empirical, corr_hb = load_empirical_factor_residuals(
                ohlcv_db_path, tick_epoch=tick_epoch, horizon=horizon
            )
        except (sqlite3.Error, OSError, ValueError):
            empirical, corr_hb = [], None

    scale = _clamp(snapshot.vol_scale * snapshot.news_shock_multiplier, 0.65, 2.4)
    sigmas = (
        _interval_sigma(xau_sig, _P2_DEFAULT_SIGMAS_BPS[horizon][0]),
        _interval_sigma(herat_sig, _P2_DEFAULT_SIGMAS_BPS[horizon][1]),
        _interval_sigma(bubble_sig, _P2_DEFAULT_SIGMAS_BPS[horizon][2]),
    )
    seed = int(
        hashlib.sha256(f"{tick_epoch}:{horizon}:p2".encode()).hexdigest()[:16], 16
    )
    rng = random.Random(seed)
    eps_x, eps_h, eps_b = _sample_residuals(
        rng, empirical, sigmas, scale, xau_open=snapshot.xau_open
    )
    s_factor = [
        (mu_x + eps_x[i])
        + (mu_h + eps_h[i])
        + (mu_b + eps_b[i])
        + mu_micro
        for i in range(P2_SAMPLE_COUNT)
    ]
    factor_sorted = sorted(s_factor)
    return {
        "s_factor": s_factor,
        "factor_sorted": factor_sorted,
        "factor_p10_bps": _quantile(factor_sorted, 0.10),
        "factor_p50_bps": _quantile(factor_sorted, 0.50),
        "factor_p90_bps": _quantile(factor_sorted, 0.90),
        "factor_xau_bps": mu_x,
        "factor_herat_bps": mu_h,
        "factor_bubble_bps": mu_b,
        "factor_micro_bps": mu_micro,
        "empirical_sample_count": len(empirical),
        "empirical_corr_hb": corr_hb,
        "xau_closed_zeroed": bool(not snapshot.xau_open),
    }

def _horizon_block(
    snapshot: P2MarketSnapshot,
    layer1_snapshot: Mapping[str, Any],
    index: Mapping[tuple[str, str], Mapping[str, Any]],
    horizon: str,
    *,
    ohlcv_db_path: Path | str | None,
    adaptive_weights_by_horizon: Mapping[str, float] | None,
) -> dict[str, Any]:
    """Unified distribution, event probabilities and decision gate for a horizon."""

    tick_epoch = snapshot.tick_epoch
    step_sec = HORIZON_SECONDS[horizon]
    target_epoch = tick_epoch + step_sec
    origin = snapshot.origin_abshodeh_toman
    deadband = P2_DEADBAND_BPS[horizon]

    anchor = index.get(("price_anchor_pod", horizon))
    direct_expired = bool(anchor is not None and anchor.get("expired"))
    direct_valid = bool(
        anchor is not None
        and _usable(anchor)
        and math.isfinite(_safe_float(anchor.get("pred_bps"), 0.0))
    )
    if direct_valid and anchor is not None:
        direct_mu = _safe_float(anchor.get("pred_bps"), 0.0)
        direct_sigma = max(
            abs(
                _safe_float(anchor.get("p90_bps"), 0.0)
                - _safe_float(anchor.get("p10_bps"), 0.0)
            )
            / _P2_SIGMA_DIVISOR,
            8.0,
        )
    else:
        direct_mu = None
        direct_sigma = None

    factor = _factor_pathway(
        snapshot, index, horizon, ohlcv_db_path=ohlcv_db_path
    )
    factor_sorted = factor["factor_sorted"]
    factor_p50 = float(factor["factor_p50_bps"])

    if not direct_valid:
        w_direct = 0.0
    else:
        prior = P2_ADAPTIVE_PRIOR_WEIGHT
        if adaptive_weights_by_horizon:
            prior = _safe_float(
                adaptive_weights_by_horizon.get(horizon), P2_ADAPTIVE_PRIOR_WEIGHT
            )
        w_direct = _clamp(prior, 0.15, 0.85)
    w_factor = 1.0 - w_direct

    count = P2_SAMPLE_COUNT
    if w_direct <= 0.0 or direct_mu is None or direct_sigma is None:
        s_combined = list(factor["s_factor"])
    else:
        n_direct = max(1, min(count - 1, int(round(w_direct * count))))
        n_factor = count - n_direct
        direct_sigma_eff = max(direct_sigma * snapshot.news_shock_multiplier, 1e-6)
        direct_samples = [
            direct_mu + direct_sigma_eff * _inv_normal((k + 0.5) / n_direct)
            for k in range(n_direct)
        ]
        factor_samples = [
            _quantile(factor_sorted, (k + 0.5) / n_factor) for k in range(n_factor)
        ]
        s_combined = direct_samples + factor_samples
    s_combined.sort()
    p10_bps = _quantile(s_combined, 0.10)
    p50_bps = _quantile(s_combined, 0.50)
    p90_bps = _quantile(s_combined, 0.90)

    def _toman(value_bps: float) -> float:
        return round(origin * (1.0 + value_bps / 10_000.0), 2)

    up_samples = [value for value in s_combined if value > deadband]
    down_samples = [value for value in s_combined if value < -deadband]
    range_samples = [
        value for value in s_combined if -deadband <= value <= deadband
    ]
    prob_up, prob_range, prob_down = normalize_probabilities(
        [
            len(up_samples) / count,
            len(range_samples) / count,
            len(down_samples) / count,
        ]
    )
    target_up = (
        _toman(statistics.median(up_samples))
        if up_samples
        else _toman(max(p90_bps, 1.5 * deadband))
    )
    target_range = (
        _toman(statistics.median(range_samples)) if range_samples else origin
    )
    target_down = (
        _toman(statistics.median(down_samples))
        if down_samples
        else _toman(min(p10_bps, -1.5 * deadband))
    )
    block = {
        "horizon": horizon,
        "target_epoch": target_epoch,
        "crosses_overnight": bool(
            crosses_tehran_overnight(tick_epoch, target_epoch)
        ),
        "origin_abshodeh_toman": origin,
        "deadband_bps": deadband,
        "p10_bps": round(p10_bps, 3),
        "p50_bps": round(p50_bps, 3),
        "p90_bps": round(p90_bps, 3),
        "p10_toman": _toman(p10_bps),
        "p50_toman": _toman(p50_bps),
        "p90_toman": _toman(p90_bps),
        "prob_up": prob_up,
        "prob_range": prob_range,
        "prob_down": prob_down,
        "target_up_toman": round(target_up, 2),
        "target_range_toman": round(target_range, 2),
        "target_down_toman": round(target_down, 2),
        "factor_xau_bps": round(float(factor["factor_xau_bps"]), 4),
        "factor_herat_bps": round(float(factor["factor_herat_bps"]), 4),
        "factor_bubble_bps": round(float(factor["factor_bubble_bps"]), 4),
        "factor_micro_bps": round(float(factor["factor_micro_bps"]), 4),
        "factor_p10_bps": round(float(factor["factor_p10_bps"]), 3),
        "factor_p50_bps": round(factor_p50, 3),
        "factor_p90_bps": round(float(factor["factor_p90_bps"]), 3),
        "factor_p10_toman": _toman(float(factor["factor_p10_bps"])),
        "factor_p50_toman": _toman(factor_p50),
        "factor_p90_toman": _toman(float(factor["factor_p90_bps"])),
        "direct_valid": direct_valid,
        "direct_anchor_bps": None if direct_mu is None else round(direct_mu, 4),
        "direct_anchor_toman": None if direct_mu is None else _toman(direct_mu),
        "direct_anchor_expired": direct_expired,
        "w_direct": round(w_direct, 6),
        "w_factor": round(w_factor, 6),
        "empirical_sample_count": int(factor["empirical_sample_count"]),
        "empirical_corr_hb": (
            None
            if factor["empirical_corr_hb"] is None
            else round(float(factor["empirical_corr_hb"]), 4)
        ),
        "xau_closed_zeroed": bool(factor["xau_closed_zeroed"]),
        "band_half_width_bps": round(max((p90_bps - p10_bps) / 2.0, 1.0), 3),
        "pathway_gap_bps": (
            round(abs(direct_mu - factor_p50), 3) if direct_mu is not None else 0.0
        ),
    }
    return block

def _decide(
    block: Mapping[str, Any],
    snapshot: P2MarketSnapshot,
    index: Mapping[tuple[str, str], Mapping[str, Any]],
    horizon: str,
) -> tuple[str, str]:
    """Explicit ``ABSTAIN`` vs ``CALL_*`` gate (priority ordered)."""

    origin = _safe_float(block.get("origin_abshodeh_toman"), 0.0)
    deadband = _safe_float(block.get("deadband_bps"), P2_DEADBAND_BPS[horizon])
    if origin <= 0.0:
        return "ABSTAIN", "NO_ORIGIN_PRICE"
    if not snapshot.tehran_open:
        return "ABSTAIN", "TEHRAN_MARKET_CLOSED"
    if bool(block.get("crosses_overnight")):
        return "ABSTAIN", "CROSSES_OVERNIGHT"

    factor_pods = (
        ("bubble_pod", "herat_pod")
        if not snapshot.xau_open
        else ("bubble_pod", "herat_pod", "structure_global_pod")
    )
    factor_sources_ok = sum(
        1 for name in factor_pods if _usable(index.get((name, horizon)))
    )
    direct_valid = bool(block.get("direct_valid"))
    if not direct_valid and factor_sources_ok < 1:
        return "ABSTAIN", "INSUFFICIENT_POD_INPUTS"

    gap = _safe_float(block.get("pathway_gap_bps"), 0.0)
    band_half = _safe_float(block.get("band_half_width_bps"), 1.0)
    if direct_valid and gap > 1.5 * band_half and gap > 2.0 * deadband:
        return "ABSTAIN", "PATHWAY_DISAGREEMENT"

    prob_up = _safe_float(block.get("prob_up"), 0.0)
    prob_range = _safe_float(block.get("prob_range"), 0.0)
    prob_down = _safe_float(block.get("prob_down"), 0.0)
    p50 = _safe_float(block.get("p50_bps"), 0.0)
    if prob_up >= 0.45 and (prob_up - prob_down) >= 0.08 and p50 > deadband:
        return "CALL_UP", ""
    if prob_down >= 0.45 and (prob_down - prob_up) >= 0.08 and p50 < -deadband:
        return "CALL_DOWN", ""
    if prob_range >= 0.45 and abs(p50) <= deadband:
        return "CALL_RANGE", ""
    return "ABSTAIN", "NO_DIRECTIONAL_EDGE"


def synthesize_p2_shadow(
    layer1_snapshot: Mapping[str, Any],
    signals: Sequence[Any] | Mapping[Any, Any],
    *,
    ohlcv_db_path: Path | str | None = None,
    adaptive_weights_by_horizon: Mapping[str, float] | None = None,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """3-factor joint distribution + matched V2 baseline for the three horizons.

    ``layer1_snapshot`` and ``signals`` are treated as strictly read-only: the
    function never mutates either argument in place.
    """

    snapshot = build_p2_market_snapshot(
        layer1_snapshot, fallback_tick_epoch=now_epoch
    )
    tick_epoch = snapshot.tick_epoch
    index = _signal_index(signals, tick_epoch)

    horizons: dict[str, dict[str, Any]] = {}
    for horizon in POD_HORIZONS:
        block = _horizon_block(
            snapshot,
            layer1_snapshot,
            index,
            horizon,
            ohlcv_db_path=ohlcv_db_path,
            adaptive_weights_by_horizon=adaptive_weights_by_horizon,
        )
        decision, reason = _decide(block, snapshot, index, horizon)
        block["decision_state"] = decision
        block["abstain_reason"] = reason
        block["decision_label_fa"] = DECISION_LABELS_FA.get(decision, decision)
        factor_pods = (
            ("bubble_pod", "herat_pod")
            if not snapshot.xau_open
            else ("bubble_pod", "herat_pod", "structure_global_pod")
        )
        block["factor_sources_ok"] = sum(
            1 for name in factor_pods if _usable(index.get((name, horizon)))
        )
        block.update(
            _v2_baseline(layer1_snapshot, horizon, snapshot.origin_abshodeh_toman)
        )
        block["tick_epoch"] = tick_epoch
        horizons[horizon] = block

    return {
        "schema_version": P2_SHADOW_SCHEMA_VERSION,
        "generated_utc": _utc_iso(tick_epoch),
        "tick_epoch": tick_epoch,
        "market_regime": snapshot.market_regime,
        "snapshot": {
            "tick_epoch": snapshot.tick_epoch,
            "origin_abshodeh_toman": snapshot.origin_abshodeh_toman,
            "origin_parity_toman": snapshot.origin_parity_toman,
            "parity_valid": snapshot.parity_valid,
            "origin_herat_toman": snapshot.origin_herat_toman,
            "origin_xauusd": snapshot.origin_xauusd,
            "start_bubble_bps": snapshot.start_bubble_bps,
            "market_regime": snapshot.market_regime,
            "vol_scale": snapshot.vol_scale,
            "news_shock_multiplier": snapshot.news_shock_multiplier,
            "tehran_open": snapshot.tehran_open,
            "herat_open": snapshot.herat_open,
            "xau_open": snapshot.xau_open,
        },
        "horizons": horizons,
    }

def winkler_interval_score(
    lower: float, upper: float, actual: float, alpha: float = 0.20
) -> float:
    """Proper interval score for a central ``1 - alpha`` prediction interval."""

    lo = min(float(lower), float(upper))
    hi = max(float(lower), float(upper))
    value = float(actual)
    penalty = 2.0 / alpha
    return (hi - lo) + penalty * max(lo - value, 0.0) + penalty * max(
        value - hi, 0.0
    )


def event_brier_score(
    prob_up: float, prob_range: float, prob_down: float, actual_event: str
) -> float:
    """Multi-class Brier score over the three mutually exclusive events."""

    event = str(actual_event or "").upper()
    y_up = 1.0 if event == "UP" else 0.0
    y_down = 1.0 if event == "DOWN" else 0.0
    y_range = 1.0 if event == "RANGE" else 0.0
    return (
        (float(prob_up) - y_up) ** 2
        + (float(prob_range) - y_range) ** 2
        + (float(prob_down) - y_down) ** 2
    )


def classify_realized_event(actual_ret_bps: float, deadband_bps: float) -> str:
    """Map a realized return onto ``UP`` / ``DOWN`` / ``RANGE``."""

    value = _safe_float(actual_ret_bps, 0.0)
    band = abs(_safe_float(deadband_bps, 0.0))
    if value > band:
        return "UP"
    if value < -band:
        return "DOWN"
    return "RANGE"


_P2_PREDICTION_COLUMNS: tuple[str, ...] = (
    "tick_epoch",
    "horizon",
    "schema_version",
    "recorded_utc",
    "target_epoch",
    "crosses_overnight",
    "origin_abshodeh_toman",
    "origin_parity_toman",
    "origin_herat_toman",
    "origin_xauusd",
    "start_bubble_bps",
    "market_regime",
    "vol_scale",
    "news_shock_multiplier",
    "tehran_open",
    "herat_open",
    "xau_open",
    "p10_bps",
    "p50_bps",
    "p90_bps",
    "p10_toman",
    "p50_toman",
    "p90_toman",
    "prob_up",
    "prob_range",
    "prob_down",
    "target_up_toman",
    "target_range_toman",
    "target_down_toman",
    "decision_state",
    "decision_label_fa",
    "abstain_reason",
    "factor_xau_bps",
    "factor_herat_bps",
    "factor_bubble_bps",
    "factor_micro_bps",
    "factor_p10_bps",
    "factor_p50_bps",
    "factor_p90_bps",
    "factor_p10_toman",
    "factor_p50_toman",
    "factor_p90_toman",
    "direct_valid",
    "direct_anchor_bps",
    "direct_anchor_toman",
    "direct_anchor_expired",
    "w_direct",
    "w_factor",
    "empirical_sample_count",
    "empirical_corr_hb",
    "xau_closed_zeroed",
    "band_half_width_bps",
    "pathway_gap_bps",
    "v2_target_toman",
    "v2_p10_toman",
    "v2_p90_toman",
    "v2_prob_up",
    "v2_prob_range",
    "v2_prob_down",
    "v2_consensus_direction",
)

_P2_OUTCOME_COLUMNS: tuple[str, ...] = (
    "tick_epoch",
    "horizon",
    "target_epoch",
    "status",
    "settled_epoch",
    "matched_bar_epoch",
    "actual_abshodeh_toman",
    "actual_herat_toman",
    "actual_xauusd",
    "actual_ret_bps",
    "actual_event",
    "err_unchanged_toman",
    "err_direct_toman",
    "err_v2_toman",
    "err_p2_factor_toman",
    "err_p2_combined_toman",
    "v2_winkler_80_toman",
    "p2_factor_winkler_80_toman",
    "p2_winkler_80_toman",
    "v2_in_band_80",
    "p2_in_band_80",
    "v2_event_brier",
    "p2_event_brier",
    "p2_abstained",
    "p2_called_hit",
    "beat_v2_mae",
    "beat_v2_winkler",
)

_P2_PREDICTION_DDL = """
CREATE TABLE IF NOT EXISTS p2_shadow_predictions (
    tick_epoch INTEGER NOT NULL,
    horizon TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    recorded_utc TEXT NOT NULL,
    target_epoch INTEGER NOT NULL,
    crosses_overnight INTEGER NOT NULL DEFAULT 0,
    origin_abshodeh_toman REAL,
    origin_parity_toman REAL,
    origin_herat_toman REAL,
    origin_xauusd REAL,
    start_bubble_bps REAL,
    market_regime TEXT,
    vol_scale REAL,
    news_shock_multiplier REAL,
    tehran_open INTEGER,
    herat_open INTEGER,
    xau_open INTEGER,
    p10_bps REAL,
    p50_bps REAL,
    p90_bps REAL,
    p10_toman REAL,
    p50_toman REAL,
    p90_toman REAL,
    prob_up REAL,
    prob_range REAL,
    prob_down REAL,
    target_up_toman REAL,
    target_range_toman REAL,
    target_down_toman REAL,
    decision_state TEXT,
    decision_label_fa TEXT,
    abstain_reason TEXT,
    factor_xau_bps REAL,
    factor_herat_bps REAL,
    factor_bubble_bps REAL,
    factor_micro_bps REAL,
    factor_p10_bps REAL,
    factor_p50_bps REAL,
    factor_p90_bps REAL,
    factor_p10_toman REAL,
    factor_p50_toman REAL,
    factor_p90_toman REAL,
    direct_valid INTEGER,
    direct_anchor_bps REAL,
    direct_anchor_toman REAL,
    direct_anchor_expired INTEGER,
    w_direct REAL,
    w_factor REAL,
    empirical_sample_count INTEGER,
    empirical_corr_hb REAL,
    xau_closed_zeroed INTEGER,
    band_half_width_bps REAL,
    pathway_gap_bps REAL,
    v2_target_toman REAL,
    v2_p10_toman REAL,
    v2_p90_toman REAL,
    v2_prob_up REAL,
    v2_prob_range REAL,
    v2_prob_down REAL,
    v2_consensus_direction TEXT,
    PRIMARY KEY (tick_epoch, horizon)
);

CREATE INDEX IF NOT EXISTS idx_p2_shadow_predictions_tick
    ON p2_shadow_predictions(tick_epoch DESC);
"""

_P2_OUTCOME_DDL = """
CREATE TABLE IF NOT EXISTS p2_shadow_outcomes (
    tick_epoch INTEGER NOT NULL,
    horizon TEXT NOT NULL,
    target_epoch INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    settled_epoch INTEGER,
    matched_bar_epoch INTEGER,
    actual_abshodeh_toman REAL,
    actual_herat_toman REAL,
    actual_xauusd REAL,
    actual_ret_bps REAL,
    actual_event TEXT,
    err_unchanged_toman REAL,
    err_direct_toman REAL,
    err_v2_toman REAL,
    err_p2_factor_toman REAL,
    err_p2_combined_toman REAL,
    v2_winkler_80_toman REAL,
    p2_factor_winkler_80_toman REAL,
    p2_winkler_80_toman REAL,
    v2_in_band_80 INTEGER,
    p2_in_band_80 INTEGER,
    v2_event_brier REAL,
    p2_event_brier REAL,
    p2_abstained INTEGER,
    p2_called_hit INTEGER,
    beat_v2_mae INTEGER,
    beat_v2_winkler INTEGER,
    PRIMARY KEY (tick_epoch, horizon)
);

CREATE INDEX IF NOT EXISTS idx_p2_shadow_outcomes_status
    ON p2_shadow_outcomes(status, target_epoch);
"""

_P2_SCHEMA_DDL = _P2_PREDICTION_DDL + _P2_OUTCOME_DDL

class P2ShadowStore:
    """Isolated SQLite ledger for the non-binding P2 shadow challenger."""

    def __init__(self, db_path: Path | str = DEFAULT_P2_SHADOW_DB) -> None:
        self.db_path = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        """Writable connection (WAL) with the P2 schema guaranteed."""

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_P2_SCHEMA_DDL)
        conn.commit()
        return conn

    def init_schema(self) -> None:
        """Create the isolated P2 tables (idempotent)."""

        conn = self._connect()
        conn.close()

    @staticmethod
    def _prediction_values(
        synthesis: Mapping[str, Any], block: Mapping[str, Any]
    ) -> dict[str, Any]:
        snapshot_raw = synthesis.get("snapshot")
        snapshot: Mapping[str, Any] = (
            snapshot_raw if isinstance(snapshot_raw, Mapping) else {}
        )

        def _flag(value: Any) -> int:
            return 1 if bool(value) else 0

        return {
            "tick_epoch": int(
                _safe_float(
                    block.get("tick_epoch"),
                    _safe_float(synthesis.get("tick_epoch"), 0.0),
                )
            ),
            "horizon": str(block.get("horizon") or ""),
            "schema_version": str(
                synthesis.get("schema_version") or P2_SHADOW_SCHEMA_VERSION
            ),
            "recorded_utc": str(synthesis.get("generated_utc") or ""),
            "target_epoch": int(_safe_float(block.get("target_epoch"), 0.0)),
            "crosses_overnight": _flag(block.get("crosses_overnight")),
            "origin_abshodeh_toman": _opt_float(
                snapshot.get("origin_abshodeh_toman")
            ),
            "origin_parity_toman": _opt_float(snapshot.get("origin_parity_toman")),
            "origin_herat_toman": _opt_float(snapshot.get("origin_herat_toman")),
            "origin_xauusd": _opt_float(snapshot.get("origin_xauusd")),
            "start_bubble_bps": _opt_float(snapshot.get("start_bubble_bps")),
            "market_regime": str(snapshot.get("market_regime") or ""),
            "vol_scale": _opt_float(snapshot.get("vol_scale")),
            "news_shock_multiplier": _opt_float(
                snapshot.get("news_shock_multiplier")
            ),
            "tehran_open": _flag(snapshot.get("tehran_open")),
            "herat_open": _flag(snapshot.get("herat_open")),
            "xau_open": _flag(snapshot.get("xau_open")),
            "p10_bps": _opt_float(block.get("p10_bps")),
            "p50_bps": _opt_float(block.get("p50_bps")),
            "p90_bps": _opt_float(block.get("p90_bps")),
            "p10_toman": _opt_float(block.get("p10_toman")),
            "p50_toman": _opt_float(block.get("p50_toman")),
            "p90_toman": _opt_float(block.get("p90_toman")),
            "prob_up": _opt_float(block.get("prob_up")),
            "prob_range": _opt_float(block.get("prob_range")),
            "prob_down": _opt_float(block.get("prob_down")),
            "target_up_toman": _opt_float(block.get("target_up_toman")),
            "target_range_toman": _opt_float(block.get("target_range_toman")),
            "target_down_toman": _opt_float(block.get("target_down_toman")),
            "decision_state": str(block.get("decision_state") or "ABSTAIN"),
            "decision_label_fa": str(block.get("decision_label_fa") or ""),
            "abstain_reason": str(block.get("abstain_reason") or ""),
            "factor_xau_bps": _opt_float(block.get("factor_xau_bps")),
            "factor_herat_bps": _opt_float(block.get("factor_herat_bps")),
            "factor_bubble_bps": _opt_float(block.get("factor_bubble_bps")),
            "factor_micro_bps": _opt_float(block.get("factor_micro_bps")),
            "factor_p10_bps": _opt_float(block.get("factor_p10_bps")),
            "factor_p50_bps": _opt_float(block.get("factor_p50_bps")),
            "factor_p90_bps": _opt_float(block.get("factor_p90_bps")),
            "factor_p10_toman": _opt_float(block.get("factor_p10_toman")),
            "factor_p50_toman": _opt_float(block.get("factor_p50_toman")),
            "factor_p90_toman": _opt_float(block.get("factor_p90_toman")),
            "direct_valid": _flag(block.get("direct_valid")),
            "direct_anchor_bps": _opt_float(block.get("direct_anchor_bps")),
            "direct_anchor_toman": _opt_float(block.get("direct_anchor_toman")),
            "direct_anchor_expired": _flag(block.get("direct_anchor_expired")),
            "w_direct": _opt_float(block.get("w_direct")),
            "w_factor": _opt_float(block.get("w_factor")),
            "empirical_sample_count": int(
                _safe_float(block.get("empirical_sample_count"), 0.0)
            ),
            "empirical_corr_hb": _opt_float(block.get("empirical_corr_hb")),
            "xau_closed_zeroed": _flag(block.get("xau_closed_zeroed")),
            "band_half_width_bps": _opt_float(block.get("band_half_width_bps")),
            "pathway_gap_bps": _opt_float(block.get("pathway_gap_bps")),
            "v2_target_toman": _opt_float(block.get("v2_target_toman")),
            "v2_p10_toman": _opt_float(block.get("v2_p10_toman")),
            "v2_p90_toman": _opt_float(block.get("v2_p90_toman")),
            "v2_prob_up": _opt_float(block.get("v2_prob_up")),
            "v2_prob_range": _opt_float(block.get("v2_prob_range")),
            "v2_prob_down": _opt_float(block.get("v2_prob_down")),
            "v2_consensus_direction": str(
                block.get("v2_consensus_direction") or "RANGE"
            ),
        }

    def record_prediction_batch(self, synthesis: Mapping[str, Any]) -> int:
        """Insert/replace the three horizon rows and queue PENDING outcomes."""

        horizons = synthesis.get("horizons")
        blocks = horizons.values() if isinstance(horizons, Mapping) else []
        rows = [
            self._prediction_values(synthesis, block)
            for block in blocks
            if isinstance(block, Mapping)
        ]
        if not rows:
            return 0
        conn = self._connect()
        try:
            placeholders = ",".join(["?"] * len(_P2_PREDICTION_COLUMNS))
            columns = ",".join(_P2_PREDICTION_COLUMNS)
            for row in rows:
                conn.execute(
                    f"INSERT OR REPLACE INTO p2_shadow_predictions ({columns}) "
                    f"VALUES ({placeholders})",
                    tuple(row[column] for column in _P2_PREDICTION_COLUMNS),
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO p2_shadow_outcomes
                        (tick_epoch, horizon, target_epoch, status)
                    VALUES (?, ?, ?, 'PENDING')
                    """,
                    (
                        int(row["tick_epoch"]),
                        str(row["horizon"]),
                        int(row["target_epoch"]),
                    ),
                )
            conn.commit()
        finally:
            conn.close()
        return len(rows)

    def compute_adaptive_weights(
        self, window_n: int = P2_ADAPTIVE_WINDOW_N
    ) -> dict[str, float]:
        """Inverse-MAE pathway weights, shrunk toward the 0.50 prior."""

        weights = {horizon: P2_ADAPTIVE_PRIOR_WEIGHT for horizon in POD_HORIZONS}
        conn = _open_readonly_sqlite(self.db_path)
        if conn is None:
            return weights
        try:
            limit = max(int(window_n), 1)
            for horizon in POD_HORIZONS:
                try:
                    rows = conn.execute(
                        """
                        SELECT err_direct_toman, err_p2_factor_toman
                        FROM p2_shadow_outcomes
                        WHERE horizon = ? AND status = 'SETTLED'
                          AND err_direct_toman IS NOT NULL
                          AND err_p2_factor_toman IS NOT NULL
                        ORDER BY target_epoch DESC
                        LIMIT ?
                        """,
                        (horizon, limit),
                    ).fetchall()
                except sqlite3.Error:
                    continue
                if not rows:
                    continue
                errors = [
                    (
                        _safe_float(row[0], 0.0),
                        _safe_float(row[1], 0.0),
                    )
                    for row in rows
                ]
                mae_direct = sum(item[0] for item in errors) / len(errors)
                mae_factor = sum(item[1] for item in errors) / len(errors)
                if mae_direct + mae_factor <= 0.0:
                    continue
                raw_w = mae_factor / (mae_direct + mae_factor)
                n = float(len(errors))
                shrunk = (
                    n * raw_w + P2_ADAPTIVE_PRIOR_N * P2_ADAPTIVE_PRIOR_WEIGHT
                ) / (n + P2_ADAPTIVE_PRIOR_N)
                weights[horizon] = round(_clamp(shrunk, 0.15, 0.85), 6)
        finally:
            conn.close()
        return weights

    def settle_matured_outcomes(
        self,
        ohlcv_db_path: Path | str,
        *,
        now_epoch: int | None = None,
    ) -> int:
        """Causally settle matured outcomes on strictly post-target 5m bars."""

        now_ts = int(now_epoch if now_epoch is not None else time.time())
        if not self.db_path.exists():
            return 0

        conn = self._connect()
        settled = 0
        try:
            try:
                pending = conn.execute(
                    """
                    SELECT o.tick_epoch, o.horizon, o.target_epoch,
                           p.crosses_overnight, p.origin_abshodeh_toman,
                           p.origin_herat_toman, p.origin_xauusd,
                           p.p10_toman, p.p50_toman, p.p90_toman,
                           p.prob_up, p.prob_range, p.prob_down,
                           p.decision_state, p.direct_valid,
                           p.direct_anchor_toman, p.factor_p10_toman,
                           p.factor_p50_toman, p.factor_p90_toman,
                           p.v2_target_toman, p.v2_p10_toman, p.v2_p90_toman,
                           p.v2_prob_up, p.v2_prob_range, p.v2_prob_down
                    FROM p2_shadow_outcomes o
                    JOIN p2_shadow_predictions p
                      ON p.tick_epoch = o.tick_epoch AND p.horizon = o.horizon
                    WHERE o.status = 'PENDING' AND o.target_epoch <= ?
                    ORDER BY o.target_epoch ASC
                    LIMIT 400
                    """,
                    (now_ts - P2_BAR_SHIFT_5M_SEC,),
                ).fetchall()
            except sqlite3.Error:
                return 0
            if not pending:
                return 0

            intraday_pending: list[sqlite3.Row] = []
            for row in pending:
                tick_epoch = int(row["tick_epoch"])
                horizon = str(row["horizon"])
                target_epoch = int(row["target_epoch"])
                if bool(row["crosses_overnight"]) or crosses_tehran_overnight(
                    tick_epoch, target_epoch
                ):
                    conn.execute(
                        "UPDATE p2_shadow_outcomes SET status = 'MARKET_CLOSED', "
                        "settled_epoch = ? WHERE tick_epoch = ? AND horizon = ?",
                        (now_ts, tick_epoch, horizon),
                    )
                    settled += 1
                else:
                    intraday_pending.append(row)

            absh_epochs: list[int] = []
            absh_closes: list[float] = []
            herat_epochs: list[int] = []
            herat_closes: list[float] = []
            xau_epochs: list[int] = []
            xau_closes: list[float] = []
            if intraday_pending and Path(ohlcv_db_path).exists():
                ohlcv = _open_readonly_sqlite(ohlcv_db_path)
                if ohlcv is not None:
                    min_target = min(int(r["target_epoch"]) for r in intraday_pending)
                    max_target = max(int(r["target_epoch"]) for r in intraday_pending)
                    window_lo = min_target - _P2_XAU_ALIGN_TOL_SEC
                    window_hi = min(
                        now_ts, max_target + P2_SETTLE_TOLERANCE_SEC + P2_BAR_SHIFT_5M_SEC
                    )
                    try:
                        absh_epochs, absh_closes = _load_closed_bars(
                            ohlcv,
                            ABSHODEH_SERIES,
                            start_epoch=window_lo,
                            tick_epoch=window_hi,
                        )
                        herat_epochs, herat_closes = _load_closed_bars(
                            ohlcv,
                            HERAT_SERIES,
                            start_epoch=window_lo,
                            tick_epoch=window_hi,
                        )
                        xau_epochs, xau_closes = _load_closed_bars(
                            ohlcv,
                            XAU_SERIES,
                            start_epoch=window_lo,
                            tick_epoch=window_hi,
                        )
                    finally:
                        ohlcv.close()

            for row in intraday_pending:
                tick_epoch = int(row["tick_epoch"])
                horizon = str(row["horizon"])
                target_epoch = int(row["target_epoch"])

                index = bisect_left(absh_epochs, target_epoch)
                if (
                    index >= len(absh_epochs)
                    or absh_epochs[index] > target_epoch + P2_SETTLE_TOLERANCE_SEC
                ):
                    if now_ts - target_epoch > P2_NO_DATA_AFTER_SEC:
                        conn.execute(
                            "UPDATE p2_shadow_outcomes SET status = 'NO_DATA', "
                            "settled_epoch = ? WHERE tick_epoch = ? AND horizon = ?",
                            (now_ts, tick_epoch, horizon),
                        )
                        settled += 1
                    continue

                matched_bar_epoch = int(absh_epochs[index])
                actual_absh = float(absh_closes[index])
                origin_absh = _safe_float(row["origin_abshodeh_toman"], 0.0)
                actual_herat = _asof_value(
                    herat_epochs,
                    herat_closes,
                    matched_bar_epoch,
                    _P2_HERAT_ALIGN_TOL_SEC,
                )
                actual_xau = _asof_value(
                    xau_epochs, xau_closes, matched_bar_epoch, _P2_XAU_ALIGN_TOL_SEC
                )
                if actual_herat is None:
                    actual_herat = _safe_float(row["origin_herat_toman"], 0.0)
                if actual_xau is None:
                    actual_xau = _safe_float(row["origin_xauusd"], 0.0)
                actual_ret = (
                    10_000.0 * (actual_absh / origin_absh - 1.0)
                    if origin_absh > 0.0
                    else 0.0
                )
                deadband = P2_DEADBAND_BPS.get(horizon, 15.0)
                actual_event = classify_realized_event(actual_ret, deadband)

                p10 = _opt_float(row["p10_toman"])
                p50 = _opt_float(row["p50_toman"])
                p90 = _opt_float(row["p90_toman"])
                factor_p10 = _opt_float(row["factor_p10_toman"])
                factor_p50 = _opt_float(row["factor_p50_toman"])
                factor_p90 = _opt_float(row["factor_p90_toman"])
                v2_target = _opt_float(row["v2_target_toman"])
                v2_p10 = _opt_float(row["v2_p10_toman"])
                v2_p90 = _opt_float(row["v2_p90_toman"])
                direct_value = (
                    _opt_float(row["direct_anchor_toman"])
                    if bool(row["direct_valid"])
                    else None
                )
                decision_state = str(row["decision_state"] or "ABSTAIN")

                err_unchanged = abs(actual_absh - origin_absh)
                err_direct = (
                    abs(direct_value - actual_absh)
                    if direct_value is not None
                    else None
                )
                err_v2 = (
                    abs(v2_target - actual_absh)
                    if v2_target is not None and v2_target > 0.0
                    else None
                )
                err_factor = (
                    abs(factor_p50 - actual_absh) if factor_p50 is not None else None
                )
                err_combined = abs(p50 - actual_absh) if p50 is not None else None

                v2_winkler = (
                    winkler_interval_score(v2_p10, v2_p90, actual_absh)
                    if v2_p10 is not None and v2_p90 is not None and v2_p90 > 0.0
                    else None
                )
                p2_factor_winkler = (
                    winkler_interval_score(factor_p10, factor_p90, actual_absh)
                    if factor_p10 is not None
                    and factor_p90 is not None
                    and factor_p90 > 0.0
                    else None
                )
                p2_winkler = (
                    winkler_interval_score(p10, p90, actual_absh)
                    if p10 is not None and p90 is not None and p90 > 0.0
                    else None
                )
                v2_in_band = (
                    1
                    if v2_p10 is not None
                    and v2_p90 is not None
                    and v2_p10 <= actual_absh <= v2_p90
                    else 0
                )
                p2_in_band = (
                    1
                    if p10 is not None
                    and p90 is not None
                    and p10 <= actual_absh <= p90
                    else 0
                )
                v2_brier = event_brier_score(
                    _safe_float(row["v2_prob_up"], 0.0),
                    _safe_float(row["v2_prob_range"], 0.0),
                    _safe_float(row["v2_prob_down"], 0.0),
                    actual_event,
                )
                p2_brier = event_brier_score(
                    _safe_float(row["prob_up"], 0.0),
                    _safe_float(row["prob_range"], 0.0),
                    _safe_float(row["prob_down"], 0.0),
                    actual_event,
                )
                p2_abstained = 1 if decision_state == "ABSTAIN" else 0
                if decision_state == "CALL_UP":
                    p2_called_hit: int | None = 1 if actual_event == "UP" else 0
                elif decision_state == "CALL_DOWN":
                    p2_called_hit = 1 if actual_event == "DOWN" else 0
                elif decision_state == "CALL_RANGE":
                    p2_called_hit = 1 if actual_event == "RANGE" else 0
                else:
                    p2_called_hit = None
                if (
                    err_combined is None
                    or err_v2 is None
                    or math.isclose(err_combined, err_v2, rel_tol=0.0, abs_tol=1e-6)
                ):
                    beat_mae: int | None = None
                else:
                    beat_mae = 1 if err_combined < err_v2 else 0
                if (
                    p2_winkler is None
                    or v2_winkler is None
                    or math.isclose(
                        p2_winkler, v2_winkler, rel_tol=0.0, abs_tol=1e-6
                    )
                ):
                    beat_winkler: int | None = None
                else:
                    beat_winkler = 1 if p2_winkler < v2_winkler else 0

                conn.execute(
                    """
                    UPDATE p2_shadow_outcomes SET
                        status = 'SETTLED', settled_epoch = ?,
                        matched_bar_epoch = ?, actual_abshodeh_toman = ?,
                        actual_herat_toman = ?, actual_xauusd = ?,
                        actual_ret_bps = ?, actual_event = ?,
                        err_unchanged_toman = ?, err_direct_toman = ?,
                        err_v2_toman = ?, err_p2_factor_toman = ?,
                        err_p2_combined_toman = ?, v2_winkler_80_toman = ?,
                        p2_factor_winkler_80_toman = ?,
                        p2_winkler_80_toman = ?, v2_in_band_80 = ?,
                        p2_in_band_80 = ?, v2_event_brier = ?,
                        p2_event_brier = ?, p2_abstained = ?,
                        p2_called_hit = ?, beat_v2_mae = ?,
                        beat_v2_winkler = ?
                    WHERE tick_epoch = ? AND horizon = ?
                    """,
                    (
                        now_ts,
                        matched_bar_epoch,
                        actual_absh,
                        actual_herat,
                        actual_xau,
                        actual_ret,
                        actual_event,
                        err_unchanged,
                        err_direct,
                        err_v2,
                        err_factor,
                        err_combined,
                        v2_winkler,
                        p2_factor_winkler,
                        p2_winkler,
                        v2_in_band,
                        p2_in_band,
                        v2_brier,
                        p2_brier,
                        p2_abstained,
                        p2_called_hit,
                        beat_mae,
                        beat_winkler,
                        tick_epoch,
                        horizon,
                    ),
                )
                settled += 1
            conn.commit()
        finally:
            conn.close()
        return settled


def _latest_prediction_rows(
    conn: sqlite3.Connection, *, as_of_epoch: int
) -> dict[str, dict[str, Any]]:
    """Newest prediction row per horizon at or before ``as_of_epoch``."""

    latest: dict[str, dict[str, Any]] = {horizon: {} for horizon in POD_HORIZONS}
    try:
        rows = conn.execute(
            "SELECT * FROM p2_shadow_predictions WHERE tick_epoch <= ? "
            "ORDER BY tick_epoch DESC, horizon ASC",
            (int(as_of_epoch),),
        ).fetchall()
    except sqlite3.Error:
        return latest
    for row in rows:
        horizon = str(row["horizon"] or "")
        if horizon in latest and not latest[horizon]:
            latest[horizon] = {
                column: row[column]
                for column in row.keys()
            }
    return latest


def _scorecard_block(rows: Sequence[sqlite3.Row] | Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Proper-score scorecard aggregation for a set of settled outcome rows."""

    def _values(key: str) -> list[float]:
        return [
            _safe_float(row[key], 0.0)
            for row in rows
            if row[key] is not None
        ]

    def _mean(values: Sequence[float]) -> float | None:
        return round(sum(values) / len(values), 3) if values else None

    def _pct(hits: Sequence[float]) -> float | None:
        return round(100.0 * sum(hits) / len(hits), 2) if hits else None

    settled = len(rows)
    in_band_v2 = [
        _safe_float(row["v2_in_band_80"], 0.0)
        for row in rows
        if row["v2_in_band_80"] is not None
    ]
    in_band_p2 = [
        _safe_float(row["p2_in_band_80"], 0.0)
        for row in rows
        if row["p2_in_band_80"] is not None
    ]
    return {
        "settled": settled,
        "mae_unchanged_toman": _mean(_values("err_unchanged_toman")),
        "mae_direct_toman": _mean(_values("err_direct_toman")),
        "mae_v2_toman": _mean(_values("err_v2_toman")),
        "mae_p2_factor_toman": _mean(_values("err_p2_factor_toman")),
        "mae_p2_combined_toman": _mean(_values("err_p2_combined_toman")),
        "winkler_v2_toman": _mean(_values("v2_winkler_80_toman")),
        "winkler_p2_factor_toman": _mean(_values("p2_factor_winkler_80_toman")),
        "winkler_p2_toman": _mean(_values("p2_winkler_80_toman")),
        "coverage_v2_pct": _pct(in_band_v2),
        "coverage_p2_pct": _pct(in_band_p2),
        "brier_v2": _mean(_values("v2_event_brier")),
        "brier_p2": _mean(_values("p2_event_brier")),
        "abstain_rate_pct": _pct(_values("p2_abstained")),
        "called_hit_pct": _pct(_values("p2_called_hit")),
        "beat_v2_mae_pct": _pct(_values("beat_v2_mae")),
        "beat_v2_winkler_pct": _pct(_values("beat_v2_winkler")),
    }

def _promotion_gate(
    settled_rows: Sequence[sqlite3.Row],
    overall: Mapping[str, Any],
) -> dict[str, Any]:
    """Evidence-based promotion gate for the non-binding P2 challenger."""

    settled_total = len(settled_rows)
    days = {
        datetime.fromtimestamp(
            float(row["target_epoch"]), tz=timezone.utc
        ).date().isoformat()
        for row in settled_rows
        if row["target_epoch"] is not None
    }
    distinct_days = len(days)
    mae_p2 = overall.get("mae_p2_combined_toman")
    mae_v2 = overall.get("mae_v2_toman")
    winkler_p2 = overall.get("winkler_p2_toman")
    winkler_v2 = overall.get("winkler_v2_toman")
    brier_p2 = overall.get("brier_p2")
    brier_v2 = overall.get("brier_v2")
    coverage = overall.get("coverage_p2_pct")
    checks = {
        "settled_total": {
            "value": settled_total,
            "required": 120,
            "passed": settled_total >= 120,
        },
        "distinct_days": {
            "value": distinct_days,
            "required": 5,
            "passed": distinct_days >= 5,
        },
        "mae_beats_v2": {
            "value": mae_p2,
            "baseline": mae_v2,
            "passed": (
                mae_p2 is not None and mae_v2 is not None and float(mae_p2) < float(mae_v2)
            ),
        },
        "winkler_beats_v2": {
            "value": winkler_p2,
            "baseline": winkler_v2,
            "passed": (
                winkler_p2 is not None
                and winkler_v2 is not None
                and float(winkler_p2) < float(winkler_v2)
            ),
        },
        "brier_not_worse": {
            "value": brier_p2,
            "baseline": brier_v2,
            "passed": (
                brier_p2 is not None
                and brier_v2 is not None
                and float(brier_p2) <= float(brier_v2)
            ),
        },
        "calibration_80": {
            "value": coverage,
            "required": "60-95%",
            "passed": coverage is not None and 60.0 <= coverage <= 95.0,
        },
    }
    if settled_total <= 0:
        status = "NO_DATA"
    elif all(bool(check["passed"]) for check in checks.values()):
        status = "PASS"
    else:
        status = "PENDING"
    return {
        "status": status,
        "settled_total": settled_total,
        "distinct_days": distinct_days,
        "min_settled_required": 120,
        "min_days_required": 5,
        "checks": checks,
        "summary_fa": (
            "دروازهٔ ارتقای موتور P2: "
            f"{settled_total} تسویه از ۱۲۰ نمونه لازم و "
            f"{distinct_days} روز متمایز از ۵ روز."
        ),
    }

def build_p2_shadow_dashboard_summary(
    db_path: Path | str = DEFAULT_P2_SHADOW_DB,
    *,
    as_of_epoch: int | None = None,
) -> dict[str, Any]:
    """Read-only dashboard block for the P2 structural shadow challenger."""

    path = Path(db_path)
    now_ts = int(as_of_epoch if as_of_epoch is not None else time.time())
    empty_overall = _scorecard_block([])
    summary: dict[str, Any] = {
        "available": False,
        "schema_version": P2_SHADOW_SCHEMA_VERSION,
        "db_path": str(path),
        "generated_utc": _utc_iso(now_ts),
        "last_tick_epoch": None,
        "last_run_utc": None,
        "latest_by_horizon": {horizon: {} for horizon in POD_HORIZONS},
        "scorecard": {
            "overall": empty_overall,
            "by_horizon": {
                horizon: _scorecard_block([]) for horizon in POD_HORIZONS
            },
        },
        "promotion_gate": _promotion_gate([], empty_overall),
    }
    if not path.exists():
        return summary
    conn = _open_readonly_sqlite(path)
    if conn is None:
        return summary
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='p2_shadow_predictions'"
        ).fetchone()
        if exists is None:
            return summary
        summary["available"] = True
        try:
            last_row = conn.execute(
                "SELECT MAX(tick_epoch) AS last_tick, MAX(recorded_utc) AS last_utc "
                "FROM p2_shadow_predictions"
            ).fetchone()
        except sqlite3.Error:
            last_row = None
        if last_row is not None:
            last_tick = _opt_float(last_row["last_tick"])
            summary["last_tick_epoch"] = (
                None if last_tick is None else int(last_tick)
            )
            summary["last_run_utc"] = str(last_row["last_utc"] or "") or None
        summary["latest_by_horizon"] = _latest_prediction_rows(
            conn, as_of_epoch=now_ts
        )
        try:
            outcome_rows = conn.execute(
                "SELECT * FROM p2_shadow_outcomes WHERE status = 'SETTLED' "
                "ORDER BY target_epoch ASC"
            ).fetchall()
        except sqlite3.Error:
            outcome_rows = []
        overall = _scorecard_block(outcome_rows)
        by_horizon = {
            horizon: _scorecard_block(
                [row for row in outcome_rows if str(row["horizon"]) == horizon]
            )
            for horizon in POD_HORIZONS
        }
        summary["scorecard"] = {"overall": overall, "by_horizon": by_horizon}
        summary["promotion_gate"] = _promotion_gate(outcome_rows, overall)
    finally:
        conn.close()
    return summary

def run_p2_shadow_cycle(
    layer1_snapshot: Mapping[str, Any],
    signals: Sequence[Any] | Mapping[Any, Any],
    *,
    db_path: Path | str = DEFAULT_P2_SHADOW_DB,
    latest_json_path: Path | str = DEFAULT_P2_SHADOW_LATEST_JSON,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Settle -> adapt -> synthesise -> record -> dashboard (strictly non-binding)."""

    now_ts = int(now_epoch if now_epoch is not None else time.time())
    store = P2ShadowStore(db_path)
    store.init_schema()

    settled = 0
    try:
        settled = store.settle_matured_outcomes(ohlcv_db_path, now_epoch=now_ts)
    except (sqlite3.Error, OSError, ValueError):
        settled = 0

    try:
        adaptive_weights = store.compute_adaptive_weights()
    except (sqlite3.Error, OSError, ValueError):
        adaptive_weights = {
            horizon: P2_ADAPTIVE_PRIOR_WEIGHT for horizon in POD_HORIZONS
        }

    synthesis = synthesize_p2_shadow(
        layer1_snapshot,
        signals,
        ohlcv_db_path=ohlcv_db_path,
        adaptive_weights_by_horizon=adaptive_weights,
        now_epoch=now_ts,
    )
    recorded = store.record_prediction_batch(synthesis)

    summary = build_p2_shadow_dashboard_summary(db_path, as_of_epoch=now_ts)
    summary["last_cycle"] = {
        "status": "OK",
        "settled": int(settled),
        "recorded": int(recorded),
        "tick_epoch": int(_safe_float(synthesis.get("tick_epoch"), now_ts)),
        "non_binding": True,
        "adaptive_weights": {
            str(key): float(value) for key, value in adaptive_weights.items()
        },
    }
    try:
        _write_json_atomic(latest_json_path, summary)
    except OSError:
        pass
    return summary

