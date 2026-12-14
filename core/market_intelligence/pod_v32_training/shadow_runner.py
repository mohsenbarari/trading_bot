"""Isolated Live Paper/Shadow Soak Runner for Pod V3.2 (Stage B).

The runner logs one causal live cycle per 15m anchor into its *own* shadow
ledger, settles matured outcomes with a strict signed-lag law and exports a
``stage5_release.LiveEvidenceBundle``-compatible JSON bundle.  Every live
archive (OHLCV, news, macro, V3.1 ledger) is opened strictly read-only with
``sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)``; nothing in
``pod_v32/`` or ``pod_orchestrator/`` is imported for writing and no file under
the production / orchestrator / staging roots is ever touched.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from core.market_intelligence.pod_v32.clock_calendar import classify_venue_instant
from core.market_intelligence.pod_v32.contracts import (
    compute_official_parity_toman,
    resolve_capability_grant,
)
from core.market_intelligence.pod_v32.sim_4a import (
    ConditionalBubbleCurve,
    VenueStepMasks,
)
from core.market_intelligence.pod_v32.stage5_release import (
    BUNDLE_KIND_LIVE_SOAK,
    BUNDLE_ORIGIN_SHADOW_LEDGER,
    LATENCY_SCOPE_INCREMENTAL_BUS,
    REQUIRED_COMPARATOR_NAMES,
    HoldoutAnchorRecord,
    HoldoutAuditMetadata,
    LiveEvidenceBundle,
    OperationalMetricsSnapshot,
    canonical_ledger_digest,
    compute_brier_3class,
    compute_percentile,
    compute_winkler_80_bps,
)
from core.market_intelligence.pod_v32.wave2_memory_cal import (
    CanonicalMemoryEngine,
    PairedSettledOutcome,
)

from .brain_4a_and_eval import (
    _normal_samples_from_quantiles,
    _quantiles_from_center,
    _v31_quantiles_and_samples,
    calibrate_quantiles,
    desk_curves_to_step_drifts,
    effective_time_variant_for_combiner,
    energy_score_bps,
    historical_innovation_pool,
    quantiles_to_props,
    realized_class,
    run_anchor_4a,
)
from .desk_models import DESK_SIGNALS, combiner_predict_p50
from .bundle_io import LoadedStagingBundle, load_staging_bundle
from .dataset_builder import (
    DEFAULT_MACRO_DB,
    DEFAULT_NEWS_DB,
    DEFAULT_OHLCV_DB,
    XAU_MAX_CARRY_SECONDS,
    OhlcvGrid,
    OhlcvSeries,
    build_live_anchor_rows,
    load_macro_archive,
    load_news_archive,
    load_ohlcv_grid,
)
from .desk_models import predict_desk_centers
from .offer_features_fast import (
    DEFAULT_OFFERS_TAIL,
    ENGINE_A_DIM,
    ENGINE_B_SEQUENCE_LENGTH,
    MASK_NAMES,
    SKIPPED_BURST_FIELDS,
    OfferFeatureTensors,
    extract_single_anchor_offer_features,
)

DEFAULT_BUNDLE_DIR = (
    "/srv/trading-bot/market-data/research-models/pod-v32-staging/active_shadow_bundle"
)
DEFAULT_SHADOW_DIR = "/srv/trading-bot/market-data/research-models/pod-v32-shadow"
DEFAULT_V31_LEDGER_DB = (
    "/srv/trading-bot/market-data/research-models/pod-orchestrator/v3_eval_ledger.sqlite3"
)

ALLOWED_SHADOW_ROOTS: tuple[Path, ...] = (
    Path(DEFAULT_SHADOW_DIR),
    Path(tempfile.gettempdir()),
    Path.cwd() / "tmp",
)

FORBIDDEN_SHADOW_PARTS = frozenset(
    {
        "pod-orchestrator",
        "production-data",
        "bubble-pattern-lab",
        "bubble-pattern-lab-shadow",
        "bubble-pattern-lab-v2-final",
        "bubble-pattern-lab-10d-replay-phase2c",
        "pod-v32-staging",
    }
)

INCUMBENT_FILENAMES = frozenset(
    {
        "combined_offers.parquet",
        "offers.parquet",
        "pattern_registry.sqlite3",
        "news_intel.sqlite3",
        "macro_calendar.sqlite3",
        "herat-abshodeh-ohlcv.sqlite3",
    }
)

STAGING_ROOT = Path("/srv/trading-bot/market-data/research-models/pod-v32-staging")

ALLOWED_OUTPUT_ROOTS: tuple[Path, ...] = (
    STAGING_ROOT,
    Path(DEFAULT_SHADOW_DIR),
    Path(tempfile.gettempdir()),
    Path.cwd() / "tmp",
)

TARGET_SOAK_SESSIONS = 40
SEED = 7919
BAR_SECONDS = 300
LATE_TOLERANCE_SECONDS = 600
ANCHOR_SECONDS = 900
HORIZONS: tuple[int, ...] = (30, 60, 240)
LATENCY_TARGET_P99_MS = 250.0
MODEL_V32 = "V3.2"
MODEL_UNCHANGED = "Unchanged"
RUN_MODE_PROSPECTIVE = "PROSPECTIVE"
RUN_MODE_REPLAY = "REPLAY"
RUN_MODES: tuple[str, ...] = (RUN_MODE_PROSPECTIVE, RUN_MODE_REPLAY)
PROSPECTIVE_MAX_SECONDS = 30 * 60
COMPARATOR_MODEL_NAMES: tuple[str, ...] = (
    "B0_zero",
    "B0_mr",
    "H0",
    "X0",
    "V3.1",
)
ALL_MODEL_NAMES: tuple[str, ...] = (MODEL_V32, *COMPARATOR_MODEL_NAMES, MODEL_UNCHANGED)



# ---------------------------------------------------------------------------
# Fail-closed path guards
# ---------------------------------------------------------------------------
def validate_shadow_dir(path: str | Path) -> Path:
    """Fail-closed shadow-dir guard: no forbidden part, incumbent file or root."""

    resolved = Path(path).expanduser().resolve()
    if resolved.name in INCUMBENT_FILENAMES:
        raise ValueError(f"shadow dir may not be an incumbent filename: {resolved}")
    for part in resolved.parts:
        if part in FORBIDDEN_SHADOW_PARTS:
            raise ValueError(f"shadow dir may not live under {part!r}: {resolved}")
    for root in ALLOWED_SHADOW_ROOTS:
        try:
            root_resolved = root.resolve()
        except OSError:  # pragma: no cover - unreadable roots stay refused
            continue
        if resolved == root_resolved or root_resolved in resolved.parents:
            return resolved
    raise ValueError(
        "shadow dir must live under one of "
        f"{[str(root) for root in ALLOWED_SHADOW_ROOTS]}: {resolved}"
    )


def validate_output_file(path: str | Path) -> Path:
    """Fail-closed exported-evidence guard: staging/shadow/tmp roots only."""

    resolved = Path(path).expanduser().resolve()
    if resolved.name in INCUMBENT_FILENAMES:
        raise ValueError(f"evidence output may not be an incumbent filename: {resolved}")
    for part in resolved.parts:
        if part in FORBIDDEN_SHADOW_PARTS:
            raise ValueError(f"evidence output may not live under {part!r}: {resolved}")
    for root in ALLOWED_OUTPUT_ROOTS:
        try:
            root_resolved = root.resolve()
        except OSError:  # pragma: no cover - unreadable roots stay refused
            continue
        if resolved == root_resolved or root_resolved in resolved.parents:
            return resolved
    raise ValueError(
        "evidence output must live under one of "
        f"{[str(root) for root in ALLOWED_OUTPUT_ROOTS]}: {resolved}"
    )


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _truncate_grid(grid: OhlcvGrid, max_close_epoch: int) -> OhlcvGrid:
    """Slice every series so no bar strictly after ``max_close_epoch`` is visible."""

    cutoff = int(max_close_epoch)
    truncated: dict[str, OhlcvSeries] = {}
    for code, series in grid.series.items():
        stop = int(np.searchsorted(series.close_epochs, cutoff, side="right"))
        truncated[code] = OhlcvSeries(
            code=series.code,
            close_epochs=series.close_epochs[:stop],
            close=series.close[:stop],
            high=series.high[:stop],
            low=series.low[:stop],
            buy_count=series.buy_count[:stop],
            sell_count=series.sell_count[:stop],
        )
    return OhlcvGrid(series=truncated, source_path=grid.source_path)


def _measure_rss_mb() -> float:
    """Peak RSS in MB from ``/proc/self/status`` or ``resource.getrusage``."""

    status_path = Path("/proc/self/status")
    rss = 0.0
    try:
        for line in status_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("VmHWM:"):
                return float(line.split()[1]) / 1024.0
            if line.startswith("VmRSS:"):
                rss = float(line.split()[1]) / 1024.0
    except OSError:  # pragma: no cover - /proc is linux-only
        rss = 0.0
    if rss > 0.0:
        return rss
    try:
        import resource

        return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0
    except Exception:  # pragma: no cover - defensive
        return 0.0


def _write_json_atomic(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=str), encoding="utf-8"
    )
    os.replace(temporary, path)
    return path


def _read_only_connection(path: str | Path) -> sqlite3.Connection:
    target = Path(path)
    if not target.exists():
        raise FileNotFoundError(f"read-only sqlite archive not found: {target}")
    return sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=5.0)


def _repo_git_commit_sha() -> str:
    try:
        return (
            subprocess.check_output(
                ["git", "rev-parse", "HEAD"],
                cwd=str(Path(__file__).resolve().parents[3]),
                stderr=subprocess.DEVNULL,
            )
            .decode("utf-8")
            .strip()
        )
    except Exception:  # pragma: no cover - non-git environments
        return ""


def _empty_offer_tensors(anchor_epoch: int) -> OfferFeatureTensors:
    return OfferFeatureTensors(
        anchor_epochs=np.array([int(anchor_epoch)], dtype=np.int64),
        engine_a=np.zeros((1, ENGINE_A_DIM), dtype=np.float64),
        engine_b=np.zeros((1, ENGINE_B_SEQUENCE_LENGTH, 26), dtype=np.float32),
        masks=np.zeros((1, ENGINE_B_SEQUENCE_LENGTH, len(MASK_NAMES)), dtype=np.float32),
        skipped=np.zeros((1, len(SKIPPED_BURST_FIELDS)), dtype=np.float64),
    )


# ---------------------------------------------------------------------------
# Read-only V3.1 live comparator lookup
# ---------------------------------------------------------------------------
_V31_HORIZON_LABELS: Mapping[str, int] = {"30m": 30, "60m": 60, "240m": 240}
V31_MATCH_TOLERANCE_SECONDS = 600


def _coerce_optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _strict_v31_horizon_match(row: Sequence[Any]) -> dict[str, Any] | None:
    """Validate one ``(tick, horizon, p10, p50, p90, probs, state)`` row."""

    horizon = _V31_HORIZON_LABELS.get(str(row[1]))
    if horizon is None:
        return None
    p10 = _coerce_optional_float(row[2])
    p50 = _coerce_optional_float(row[3])
    p90 = _coerce_optional_float(row[4])
    if p10 is None or p50 is None or p90 is None:
        return None
    if not p10 <= p50 <= p90:
        return None
    decision_state = str(row[8] or "").strip()
    if not decision_state:
        return None
    abstain_reason = str(row[9] or "").strip()
    if decision_state.upper().startswith("ABSTAIN") and not abstain_reason:
        return None
    probs = {
        "prob_up": _coerce_optional_float(row[5]),
        "prob_range": _coerce_optional_float(row[6]),
        "prob_down": _coerce_optional_float(row[7]),
    }
    if any(value is None for value in probs.values()):
        probs = {"prob_up": None, "prob_range": None, "prob_down": None}
    return {
        "horizon": horizon,
        "p10_bps": p10,
        "p50_bps": p50,
        "p90_bps": p90,
        "prob_up": probs["prob_up"],
        "prob_range": probs["prob_range"],
        "prob_down": probs["prob_down"],
        "decision_state": decision_state,
        "abstain_reason": abstain_reason,
    }


def _load_v31_live_match(
    v31_db: str | Path,
    origin_close_epoch: int,
    *,
    origin_abshodeh_toman: float | None = None,
    max_wall_epoch: int | None = None,
) -> dict[int, dict[str, Any]]:
    """Read-only strictly paired V3.1 ``quant_core_4a`` predictions, or ``{}``.

    ``P0-08``: the join is on real ``eval_ticks`` + ``eval_branch_predictions``
    rows only.  When ``origin_bar_epoch`` / ``target_epoch`` /
    ``origin_abshodeh_toman`` / ``available`` exist in the schema, every horizon
    match must agree on exact ``origin_bar_epoch``, ``p.horizon = t.horizon``,
    ``p.available = 1``, ``target_epoch == origin + horizon * 60``, non-empty
    ``decision_state``, ``tick_epoch <= max_wall_epoch`` (and
    ``recorded_wall_epoch <= max_wall_epoch`` if recorded), and
    ``origin_abshodeh_toman`` (1 bps tolerance).
    """

    origin = int(origin_close_epoch)
    try:
        connection = _read_only_connection(v31_db)
    except (FileNotFoundError, sqlite3.Error, OSError):
        return {}
    try:
        tick_cols = {
            str(col[1])
            for col in connection.execute("PRAGMA table_info(eval_ticks)").fetchall()
        }
        pred_cols = {
            str(col[1])
            for col in connection.execute(
                "PRAGMA table_info(eval_branch_predictions)"
            ).fetchall()
        }
        has_origin_bar = "origin_bar_epoch" in tick_cols
        has_tick_horizon = "horizon" in tick_cols
        has_target_epoch = "target_epoch" in tick_cols
        has_origin_px = "origin_abshodeh_toman" in tick_cols
        has_versions_json = "model_bundle_versions_json" in tick_cols
        has_available = "available" in pred_cols
        horizon_join = "AND p.horizon = t.horizon " if has_tick_horizon else ""
        avail_where = "AND p.available = 1 " if has_available else ""
        if has_origin_bar:
            time_where = (
                "AND t.origin_bar_epoch = ? "
                "AND t.tick_epoch >= ? AND t.tick_epoch <= ? "
            )
            params: tuple[Any, ...] = (
                origin,
                origin - V31_MATCH_TOLERANCE_SECONDS,
                origin + 900,
                origin,
            )
        else:
            time_where = "AND t.tick_epoch > ? AND t.tick_epoch <= ? "
            params = (
                origin - V31_MATCH_TOLERANCE_SECONDS,
                origin,
                origin,
            )
        query = (
            "SELECT t.tick_epoch, p.horizon, p.p10_bps, p.p50_bps, p.p90_bps, "
            "p.prob_up, p.prob_range, p.prob_down, p.decision_state, "
            "p.abstain_reason, "
            f"{'t.target_epoch' if has_target_epoch else 'NULL'}, "
            f"{'t.origin_abshodeh_toman' if has_origin_px else 'NULL'}, "
            f"{'t.model_bundle_versions_json' if has_versions_json else 'NULL'} "
            "FROM eval_ticks AS t "
            "JOIN eval_branch_predictions AS p "
            f"ON p.tick_epoch = t.tick_epoch {horizon_join}"
            "WHERE p.branch_id = 'quant_core_4a' "
            "AND p.horizon IN ('30m', '60m', '240m') "
            + avail_where
            + time_where
            + "ORDER BY abs(t.tick_epoch - ?) ASC, t.tick_epoch DESC, p.horizon ASC"
        )
        rows = connection.execute(query, params).fetchall()
    except (sqlite3.Error, OSError):
        return {}
    finally:
        connection.close()
    px_tol = (
        max(1.0, 0.0001 * abs(float(origin_abshodeh_toman)))
        if origin_abshodeh_toman is not None
        else None
    )
    matches: dict[int, dict[str, Any]] = {}
    for row in rows:
        if max_wall_epoch is not None and int(row[0]) > int(max_wall_epoch):
            continue
        if max_wall_epoch is not None and row[12]:
            try:
                versions = json.loads(str(row[12]))
            except (ValueError, TypeError):
                versions = None
            if isinstance(versions, Mapping) and versions.get("recorded_wall_epoch") is not None:
                try:
                    if int(versions["recorded_wall_epoch"]) > int(max_wall_epoch):
                        continue
                except (TypeError, ValueError):
                    continue
        match = _strict_v31_horizon_match(row)
        if match is None:
            continue
        horizon = int(match["horizon"])
        if has_target_epoch and row[10] is not None:
            if int(row[10]) != origin + horizon * 60:
                continue
        if px_tol is not None and origin_abshodeh_toman is not None and row[11] is not None:
            tick_px = _coerce_optional_float(row[11])
            if tick_px is None or abs(tick_px - float(origin_abshodeh_toman)) > px_tol:
                continue
        if horizon in matches:
            continue
        matches[horizon] = match
    return matches


def classify_run_mode(origin_close_epoch: int, now_epoch: int) -> str:
    """``PROSPECTIVE`` only when ``origin <= now < origin + 30m``."""

    origin_ep = int(origin_close_epoch)
    now_ep = int(now_epoch)
    if origin_ep <= now_ep < origin_ep + PROSPECTIVE_MAX_SECONDS:
        return RUN_MODE_PROSPECTIVE
    return RUN_MODE_REPLAY


def normalize_run_mode(
    run_mode: str | None, *, origin_close_epoch: int, now_epoch: int
) -> str:
    """Validate requested mode; never allow forcing ``PROSPECTIVE`` causally invalid."""

    classified = classify_run_mode(origin_close_epoch, now_epoch)
    if run_mode is None:
        return classified
    value = str(run_mode).strip().upper()
    if value not in RUN_MODES:
        raise ValueError(f"run_mode must be one of {RUN_MODES}: {run_mode!r}")
    if value == RUN_MODE_PROSPECTIVE and classified != RUN_MODE_PROSPECTIVE:
        raise ValueError(
            "cannot force PROSPECTIVE when wall time is outside [origin, origin + 30m)"
        )
    return value


# ---------------------------------------------------------------------------
# Shadow ledger
# ---------------------------------------------------------------------------
_CYCLE_COLUMNS: tuple[str, ...] = (
    "origin_close_epoch",
    "recorded_wall_epoch",
    "tehran_session_id",
    "market_status",
    "run_mode",
    "bundle_id",
    "bundle_sha256",
    "git_commit_sha",
    "origin_abshodeh_toman",
    "origin_herat_toman",
    "origin_xau_usd",
    "origin_parity_toman",
    "origin_bubble_bps",
    "is_xau_open_origin",
    "bubble_regime_bin",
    "offer_count_window",
    "incremental_inference_ms",
    "total_tick_ms",
    "rss_mb",
    "max_identity_err",
    "max_recon_err",
    "ttm_enabled",
    "notes_json",
)

_PREDICTION_COLUMNS: tuple[str, ...] = (
    "origin_close_epoch",
    "horizon_minutes",
    "model_name",
    "target_close_epoch",
    "tehran_session_id",
    "venue_regime",
    "policy_active_call",
    "raw_p10_bps",
    "raw_p25_bps",
    "raw_p50_bps",
    "raw_p75_bps",
    "raw_p90_bps",
    "raw_sigma_bps",
    "raw_pred_toman",
    "raw_prob_up",
    "raw_prob_range",
    "raw_prob_down",
    "policy_p10_bps",
    "policy_p25_bps",
    "policy_p50_bps",
    "policy_p75_bps",
    "policy_p90_bps",
    "policy_sigma_bps",
    "policy_pred_toman",
    "policy_prob_up",
    "policy_prob_range",
    "policy_prob_down",
    "calibration_stage",
    "xau_p50_bps",
    "herat_p50_bps",
    "bubble_p50_bps",
    "samples_json",
    "meta_json",
)

_OUTCOME_COLUMNS: tuple[str, ...] = (
    "origin_close_epoch",
    "horizon_minutes",
    "target_close_epoch",
    "tehran_session_id",
    "status",
    "settled_wall_epoch",
    "matched_abshodeh_close_epoch",
    "matched_herat_close_epoch",
    "matched_xau_close_epoch",
    "signed_lag_sec",
    "actual_abshodeh_toman",
    "actual_herat_toman",
    "actual_xau_usd",
    "actual_bubble_bps",
    "realized_r_a_bps",
    "realized_r_x_bps",
    "realized_r_h_bps",
    "realized_delta_b_bps",
    "realized_class",
)

_SCORE_COLUMNS: tuple[str, ...] = (
    "origin_close_epoch",
    "horizon_minutes",
    "model_name",
    "tehran_session_id",
    "settled_wall_epoch",
    "abs_err_toman_raw",
    "abs_err_toman_policy",
    "energy_score_raw_bps",
    "energy_score_policy_bps",
    "winkler_80_raw_bps",
    "winkler_80_policy_bps",
    "in_band_80_raw",
    "in_band_80_policy",
    "brier_3class_raw",
    "brier_3class_policy",
)

_CREATE_CYCLES = """
CREATE TABLE IF NOT EXISTS shadow_cycles (
    origin_close_epoch INTEGER PRIMARY KEY,
    recorded_wall_epoch INTEGER NOT NULL,
    tehran_session_id TEXT NOT NULL,
    market_status TEXT NOT NULL,
    run_mode TEXT NOT NULL DEFAULT 'PROSPECTIVE',
    bundle_id TEXT NOT NULL,
    bundle_sha256 TEXT NOT NULL,
    git_commit_sha TEXT NOT NULL,
    origin_abshodeh_toman REAL NOT NULL,
    origin_herat_toman REAL NOT NULL,
    origin_xau_usd REAL NOT NULL,
    origin_parity_toman REAL NOT NULL,
    origin_bubble_bps REAL NOT NULL,
    is_xau_open_origin INTEGER NOT NULL,
    bubble_regime_bin TEXT NOT NULL,
    offer_count_window INTEGER NOT NULL,
    incremental_inference_ms REAL NOT NULL,
    total_tick_ms REAL NOT NULL,
    rss_mb REAL NOT NULL,
    max_identity_err REAL NOT NULL,
    max_recon_err REAL NOT NULL,
    ttm_enabled INTEGER NOT NULL DEFAULT 0,
    notes_json TEXT NOT NULL
)
"""

_CREATE_PREDICTIONS = """
CREATE TABLE IF NOT EXISTS shadow_predictions (
    origin_close_epoch INTEGER NOT NULL,
    horizon_minutes INTEGER NOT NULL,
    model_name TEXT NOT NULL,
    target_close_epoch INTEGER NOT NULL,
    tehran_session_id TEXT NOT NULL,
    venue_regime TEXT NOT NULL,
    policy_active_call INTEGER NOT NULL,
    raw_p10_bps REAL NOT NULL,
    raw_p25_bps REAL NOT NULL,
    raw_p50_bps REAL NOT NULL,
    raw_p75_bps REAL NOT NULL,
    raw_p90_bps REAL NOT NULL,
    raw_sigma_bps REAL NOT NULL,
    raw_pred_toman REAL NOT NULL,
    raw_prob_up REAL NOT NULL,
    raw_prob_range REAL NOT NULL,
    raw_prob_down REAL NOT NULL,
    policy_p10_bps REAL NOT NULL,
    policy_p25_bps REAL NOT NULL,
    policy_p50_bps REAL NOT NULL,
    policy_p75_bps REAL NOT NULL,
    policy_p90_bps REAL NOT NULL,
    policy_sigma_bps REAL NOT NULL,
    policy_pred_toman REAL NOT NULL,
    policy_prob_up REAL NOT NULL,
    policy_prob_range REAL NOT NULL,
    policy_prob_down REAL NOT NULL,
    calibration_stage TEXT NOT NULL,
    xau_p50_bps REAL NOT NULL,
    herat_p50_bps REAL NOT NULL,
    bubble_p50_bps REAL NOT NULL,
    samples_json TEXT NOT NULL,
    meta_json TEXT NOT NULL,
    PRIMARY KEY (origin_close_epoch, horizon_minutes, model_name)
)
"""

_CREATE_OUTCOMES = """
CREATE TABLE IF NOT EXISTS shadow_outcomes (
    origin_close_epoch INTEGER NOT NULL,
    horizon_minutes INTEGER NOT NULL,
    target_close_epoch INTEGER NOT NULL,
    tehran_session_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('PENDING', 'EXACT', 'LATE_EXCLUDED', 'MISSING')
    ),
    settled_wall_epoch INTEGER,
    matched_abshodeh_close_epoch INTEGER,
    matched_herat_close_epoch INTEGER,
    matched_xau_close_epoch INTEGER,
    signed_lag_sec INTEGER,
    actual_abshodeh_toman REAL,
    actual_herat_toman REAL,
    actual_xau_usd REAL,
    actual_bubble_bps REAL,
    realized_r_a_bps REAL,
    realized_r_x_bps REAL,
    realized_r_h_bps REAL,
    realized_delta_b_bps REAL,
    realized_class TEXT,
    PRIMARY KEY (origin_close_epoch, horizon_minutes)
)
"""

_CREATE_SCORES = """
CREATE TABLE IF NOT EXISTS shadow_scores (
    origin_close_epoch INTEGER NOT NULL,
    horizon_minutes INTEGER NOT NULL,
    model_name TEXT NOT NULL,
    tehran_session_id TEXT NOT NULL,
    settled_wall_epoch INTEGER NOT NULL,
    abs_err_toman_raw REAL NOT NULL,
    abs_err_toman_policy REAL NOT NULL,
    energy_score_raw_bps REAL NOT NULL,
    energy_score_policy_bps REAL NOT NULL,
    winkler_80_raw_bps REAL NOT NULL,
    winkler_80_policy_bps REAL NOT NULL,
    in_band_80_raw INTEGER NOT NULL,
    in_band_80_policy INTEGER NOT NULL,
    brier_3class_raw REAL NOT NULL,
    brier_3class_policy REAL NOT NULL,
    PRIMARY KEY (origin_close_epoch, horizon_minutes, model_name)
)
"""

class ShadowLedgerStore:
    """Owns ``<shadow_dir>/v32_shadow_ledger.sqlite3`` (WAL, NORMAL sync)."""

    def __init__(self, path: str | Path, *, read_only: bool = False) -> None:
        self.path = Path(path)
        self.read_only = bool(read_only)
        if self.read_only:
            self._conn = sqlite3.connect(
                f"file:{self.path}?mode=ro", uri=True, timeout=5.0
            )
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.path), timeout=5.0)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute(_CREATE_CYCLES)
            self._conn.execute(_CREATE_PREDICTIONS)
            self._conn.execute(_CREATE_OUTCOMES)
            self._conn.execute(_CREATE_SCORES)
            self._migrate_cycle_columns()
            self._conn.commit()
        self._conn.row_factory = sqlite3.Row

    def _migrate_cycle_columns(self) -> None:
        """Idempotently add ``run_mode`` to pre-existing ``shadow_cycles`` tables.

        ``P0-09``: replayed historical cycles must never be counted as a
        prospective live soak.  Ledgers written before the column existed are
        migrated in place with the ``PROSPECTIVE`` default so their semantics
        stay explicit and queryable instead of silently ambiguous.
        """

        existing = {
            str(row[1])
            for row in self._conn.execute("PRAGMA table_info(shadow_cycles)").fetchall()
        }
        if "run_mode" not in existing:
            self._conn.execute(
                "ALTER TABLE shadow_cycles ADD COLUMN run_mode TEXT NOT NULL "
                "DEFAULT 'PROSPECTIVE'"
            )

    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:  # pragma: no cover - defensive
            pass

    def __enter__(self) -> "ShadowLedgerStore":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- reads -------------------------------------------------------------
    def has_cycle(self, origin_close_epoch: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM shadow_cycles WHERE origin_close_epoch = ?",
            (int(origin_close_epoch),),
        ).fetchone()
        return row is not None

    def fetch_pending_outcomes(self, now_epoch: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT o.origin_close_epoch, o.horizon_minutes, o.target_close_epoch, "
            "o.tehran_session_id, o.status, c.origin_abshodeh_toman, "
            "c.origin_herat_toman, c.origin_xau_usd, c.is_xau_open_origin "
            "FROM shadow_outcomes AS o "
            "JOIN shadow_cycles AS c "
            "ON c.origin_close_epoch = o.origin_close_epoch "
            "WHERE o.status = 'PENDING' AND o.target_close_epoch <= ? "
            "ORDER BY o.origin_close_epoch, o.horizon_minutes",
            (int(now_epoch),),
        ).fetchall()
        return [dict(row) for row in rows]

    def fetch_predictions(
        self, origin_close_epoch: int, horizon_minutes: int
    ) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM shadow_predictions "
            "WHERE origin_close_epoch = ? AND horizon_minutes = ? "
            "ORDER BY model_name",
            (int(origin_close_epoch), int(horizon_minutes)),
        ).fetchall()
        return [dict(row) for row in rows]

    def fetch_outcomes(self, status: str | None = None) -> list[dict[str, Any]]:
        if status is None:
            rows = self._conn.execute(
                "SELECT * FROM shadow_outcomes "
                "ORDER BY origin_close_epoch, horizon_minutes"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM shadow_outcomes WHERE status = ? "
                "ORDER BY origin_close_epoch, horizon_minutes",
                (str(status),),
            ).fetchall()
        return [dict(row) for row in rows]

    def fetch_cycles(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM shadow_cycles ORDER BY origin_close_epoch"
        ).fetchall()
        return [dict(row) for row in rows]

    def fetch_scores(self, status: str = "EXACT") -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT s.* FROM shadow_scores AS s "
            "JOIN shadow_outcomes AS o "
            "ON o.origin_close_epoch = s.origin_close_epoch "
            "AND o.horizon_minutes = s.horizon_minutes "
            "WHERE o.status = ? "
            "ORDER BY s.origin_close_epoch, s.horizon_minutes, s.model_name",
            (str(status),),
        ).fetchall()
        return [dict(row) for row in rows]

    def count_row(self, table: str) -> int:
        if table not in {
            "shadow_cycles",
            "shadow_predictions",
            "shadow_outcomes",
            "shadow_scores",
        }:
            raise ValueError(f"unknown ledger table {table!r}")
        row = self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        return int(row[0]) if row is not None else 0

    def count_predictions_for(self, origin_close_epoch: int) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM shadow_predictions WHERE origin_close_epoch = ?",
            (int(origin_close_epoch),),
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def count_outcomes_by_status(self, status: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM shadow_outcomes WHERE status = ?", (str(status),)
        ).fetchone()
        return int(row[0]) if row is not None else 0

    # -- writes ------------------------------------------------------------
    def record_cycle(
        self,
        cycle: Mapping[str, Any],
        predictions: Sequence[Mapping[str, Any]],
        outcomes: Sequence[Mapping[str, Any]],
    ) -> bool:
        """Insert one cycle + predictions + PENDING outcomes atomically."""

        if self.read_only:  # pragma: no cover - guarded by the runner
            raise RuntimeError("shadow ledger is read-only")
        origin = int(cycle["origin_close_epoch"])
        cycle_payload = dict(cycle)
        if cycle_payload.get("run_mode") is None:
            cycle_payload["run_mode"] = RUN_MODE_PROSPECTIVE
        with self._conn:
            if self.has_cycle(origin):
                return False
            self._conn.execute(
                f"INSERT INTO shadow_cycles ({', '.join(_CYCLE_COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in _CYCLE_COLUMNS)})",
                _ordered(cycle_payload, _CYCLE_COLUMNS),
            )
            self._conn.executemany(
                f"INSERT INTO shadow_predictions ({', '.join(_PREDICTION_COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in _PREDICTION_COLUMNS)})",
                [_ordered(row, _PREDICTION_COLUMNS) for row in predictions],
            )
            self._conn.executemany(
                f"INSERT INTO shadow_outcomes ({', '.join(_OUTCOME_COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in _OUTCOME_COLUMNS)})",
                [_ordered(row, _OUTCOME_COLUMNS) for row in outcomes],
            )
        return True

    def apply_settlement(
        self,
        origin_close_epoch: int,
        horizon_minutes: int,
        fields: Mapping[str, Any],
        scores: Sequence[Mapping[str, Any]],
    ) -> bool:
        """Settle one PENDING outcome; already settled rows are never mutated."""

        if self.read_only:  # pragma: no cover - guarded by the runner
            raise RuntimeError("shadow ledger is read-only")
        assign = [
            column
            for column in _OUTCOME_COLUMNS
            if column not in ("origin_close_epoch", "horizon_minutes")
            and column in fields
        ]
        values = _ordered(fields, assign)
        with self._conn:
            cursor = self._conn.execute(
                "UPDATE shadow_outcomes SET "
                + ", ".join(f"{column} = ?" for column in assign)
                + " WHERE origin_close_epoch = ? AND horizon_minutes = ? "
                "AND status = 'PENDING'",
                (*values, int(origin_close_epoch), int(horizon_minutes)),
            )
            if cursor.rowcount != 1:
                return False
            if scores:
                self._conn.executemany(
                    f"INSERT INTO shadow_scores ({', '.join(_SCORE_COLUMNS)}) "
                    f"VALUES ({', '.join('?' for _ in _SCORE_COLUMNS)})",
                    [_ordered(row, _SCORE_COLUMNS) for row in scores],
                )
        return True


def _ordered(row: Mapping[str, Any], columns: Sequence[str]) -> tuple[Any, ...]:
    return tuple(row.get(column) for column in columns)

# ---------------------------------------------------------------------------
# Settlement with a strict signed-lag law
# ---------------------------------------------------------------------------
_realized_class = realized_class


def _first_post_target_lag(series: OhlcvSeries, target: int) -> int | None:
    position = int(np.searchsorted(series.close_epochs, target, side="right"))
    if position < len(series.close_epochs):
        return int(series.close_epochs[position]) - target
    return None


def _late_or_missing_status(
    abshodeh: OhlcvSeries,
    herat: OhlcvSeries | None,
    target_close_epoch: int,
    now_epoch: int,
) -> tuple[str, int | None]:
    """Earliest post-target close on the un-matched domestic leg decides status."""

    target = int(target_close_epoch)
    now = int(now_epoch)
    ab_exact = abshodeh.exact(target) is not None
    he_exact = herat is not None and herat.exact(target) is not None
    if ab_exact and not he_exact and herat is not None:
        lag = _first_post_target_lag(herat, target)
    elif not ab_exact:
        lag = _first_post_target_lag(abshodeh, target)
    else:
        lag = None
    if lag is not None and 0 < lag <= LATE_TOLERANCE_SECONDS:
        return "LATE_EXCLUDED", lag
    if now > target + LATE_TOLERANCE_SECONDS:
        return "MISSING", None
    return "PENDING", None


def _outcome_fields(status: str, signed_lag_sec: int | None) -> dict[str, Any]:
    return {
        "status": status,
        "settled_wall_epoch": None,
        "matched_abshodeh_close_epoch": None,
        "matched_herat_close_epoch": None,
        "matched_xau_close_epoch": None,
        "signed_lag_sec": signed_lag_sec,
        "actual_abshodeh_toman": None,
        "actual_herat_toman": None,
        "actual_xau_usd": None,
        "actual_bubble_bps": None,
        "realized_r_a_bps": None,
        "realized_r_x_bps": None,
        "realized_r_h_bps": None,
        "realized_delta_b_bps": None,
        "realized_class": None,
    }


def _quantile_map(row: Mapping[str, Any], prefix: str) -> dict[str, float]:
    return {
        "P10": float(row[f"{prefix}p10_bps"]),
        "P25": float(row[f"{prefix}p25_bps"]),
        "P50": float(row[f"{prefix}p50_bps"]),
        "P75": float(row[f"{prefix}p75_bps"]),
        "P90": float(row[f"{prefix}p90_bps"]),
    }


def _prob_map(row: Mapping[str, Any], prefix: str) -> dict[str, float]:
    return {
        "UP": float(row[f"{prefix}prob_up"]),
        "RANGE": float(row[f"{prefix}prob_range"]),
        "DOWN": float(row[f"{prefix}prob_down"]),
    }

def _score_predictions(
    store: ShadowLedgerStore,
    origin_close_epoch: int,
    horizon_minutes: int,
    *,
    realized_bps: float,
    actual_abshodeh_toman: float,
    origin_abshodeh_toman: float,
    settled_wall_epoch: int,
    tehran_session_id: str,
) -> list[dict[str, Any]]:
    realized = float(realized_bps)
    outcome_class = _realized_class(realized, horizon_minutes=horizon_minutes)
    scores: list[dict[str, Any]] = []
    for prediction in store.fetch_predictions(origin_close_epoch, horizon_minutes):
        raw_quantiles = _quantile_map(prediction, "raw_")
        policy_quantiles = _quantile_map(prediction, "policy_")
        samples = np.asarray(
            json.loads(prediction["samples_json"] or "[]"), dtype=np.float64
        )
        energy = energy_score_bps(samples, realized)
        raw_pred = float(origin_abshodeh_toman) * math.exp(
            raw_quantiles["P50"] / 10000.0
        )
        policy_pred = float(origin_abshodeh_toman) * math.exp(
            policy_quantiles["P50"] / 10000.0
        )
        scores.append(
            {
                "origin_close_epoch": int(origin_close_epoch),
                "horizon_minutes": int(horizon_minutes),
                "model_name": str(prediction["model_name"]),
                "tehran_session_id": str(tehran_session_id),
                "settled_wall_epoch": int(settled_wall_epoch),
                "abs_err_toman_raw": abs(raw_pred - float(actual_abshodeh_toman)),
                "abs_err_toman_policy": abs(policy_pred - float(actual_abshodeh_toman)),
                "energy_score_raw_bps": float(energy),
                "energy_score_policy_bps": float(energy),
                "winkler_80_raw_bps": compute_winkler_80_bps(
                    realized, raw_quantiles["P10"], raw_quantiles["P90"]
                ),
                "winkler_80_policy_bps": compute_winkler_80_bps(
                    realized, policy_quantiles["P10"], policy_quantiles["P90"]
                ),
                "in_band_80_raw": int(
                    raw_quantiles["P10"] <= realized <= raw_quantiles["P90"]
                ),
                "in_band_80_policy": int(
                    policy_quantiles["P10"] <= realized <= policy_quantiles["P90"]
                ),
                "brier_3class_raw": compute_brier_3class(
                    _prob_map(prediction, "raw_"), outcome_class
                ),
                "brier_3class_policy": compute_brier_3class(
                    _prob_map(prediction, "policy_"), outcome_class
                ),
            }
        )
    return scores

def _resolve_exact_settlement(
    pending: Mapping[str, Any],
    *,
    abshodeh: OhlcvSeries,
    herat: OhlcvSeries,
    xau: OhlcvSeries,
    target: int,
    now: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """Exact synchronized settlement, or ``None`` when any leg is not exact."""

    origin = int(pending["origin_close_epoch"])
    horizon = int(pending["horizon_minutes"])
    origin_abshodeh = float(pending["origin_abshodeh_toman"])
    origin_herat = float(pending["origin_herat_toman"])
    origin_xau = float(pending["origin_xau_usd"])
    if origin_abshodeh <= 0.0 or origin_herat <= 0.0 or origin_xau <= 0.0:
        return None
    a_index = abshodeh.exact(target)
    h_index = herat.exact(target)
    if a_index is None or h_index is None:
        return None
    actual_abshodeh = float(abshodeh.close[a_index])
    actual_herat = float(herat.close[h_index])
    if actual_abshodeh <= 0.0 or actual_herat <= 0.0:
        return None
    xau_origin_open = classify_venue_instant("XAU", origin).is_open
    xau_target_open = classify_venue_instant("XAU", target).is_open
    if xau_target_open:
        x_index = xau.exact(target)
        if x_index is None:
            return None
        actual_xau = float(xau.close[x_index])
        matched_xau = int(target)
    elif not xau_origin_open:
        # Weekend / holiday carry: no new XAU information, r_x is exactly zero.
        actual_xau = origin_xau
        matched_xau = int(target)
    else:
        pair = xau.value_at_or_before(target)
        if pair is None:
            return None
        actual_xau, matched_xau = float(pair[0]), int(pair[1])
        if int(target) - matched_xau > XAU_MAX_CARRY_SECONDS:
            return None
    if actual_xau <= 0.0:
        return None
    r_a = 10000.0 * math.log(actual_abshodeh / origin_abshodeh)
    r_h = 10000.0 * math.log(actual_herat / origin_herat)
    r_x = 10000.0 * math.log(actual_xau / origin_xau)
    delta_b = r_a - (r_x + r_h)
    if abs(r_a - (r_x + r_h + delta_b)) > 1e-8:  # pragma: no cover
        raise ValueError("log-return identity error exceeds 1e-8")
    parity = compute_official_parity_toman(actual_xau, actual_herat)
    fields = {
        "status": "EXACT",
        "settled_wall_epoch": int(now),
        "matched_abshodeh_close_epoch": int(target),
        "matched_herat_close_epoch": int(target),
        "matched_xau_close_epoch": matched_xau,
        "signed_lag_sec": 0,
        "actual_abshodeh_toman": actual_abshodeh,
        "actual_herat_toman": actual_herat,
        "actual_xau_usd": actual_xau,
        "actual_bubble_bps": float(10000.0 * math.log(actual_abshodeh / parity)),
        "realized_r_a_bps": float(r_a),
        "realized_r_x_bps": float(r_x),
        "realized_r_h_bps": float(r_h),
        "realized_delta_b_bps": float(delta_b),
        "realized_class": _realized_class(r_a, horizon_minutes=horizon),
    }
    scores = _score_predictions(
        pending["_store"],
        origin,
        horizon,
        realized_bps=r_a,
        actual_abshodeh_toman=actual_abshodeh,
        origin_abshodeh_toman=origin_abshodeh,
        settled_wall_epoch=int(now),
        tehran_session_id=str(pending["tehran_session_id"]),
    )
    return fields, scores

def settle_matured_outcomes(
    store: ShadowLedgerStore, grid: OhlcvGrid, *, now_epoch: int
) -> dict[str, int]:
    """Settle matured PENDING outcomes once; settled rows are never overwritten."""

    now = int(now_epoch)
    truncated = _truncate_grid(grid, now)
    abshodeh = truncated.get("ABSHODEH_PAPER_TOMORROW")
    herat = truncated.get("HERAT_PAPER_TOMORROW")
    xau = truncated.get("XAUUSD")
    counts = {
        "settled_exact": 0,
        "settled_late_excluded": 0,
        "settled_missing": 0,
        "still_pending": 0,
    }
    for pending in store.fetch_pending_outcomes(now):
        origin = int(pending["origin_close_epoch"])
        horizon = int(pending["horizon_minutes"])
        target = int(pending["target_close_epoch"])
        resolution = None
        if abshodeh is not None and herat is not None and xau is not None:
            resolution = _resolve_exact_settlement(
                {**pending, "_store": store},
                abshodeh=abshodeh,
                herat=herat,
                xau=xau,
                target=target,
                now=now,
            )
        if resolution is not None:
            fields, scores = resolution
        else:
            status, lag = (
                _late_or_missing_status(abshodeh, herat, target, now)
                if abshodeh is not None
                else ("PENDING", None)
            )
            if status == "PENDING":
                continue
            fields = _outcome_fields(status, lag)
            fields["settled_wall_epoch"] = now
            scores = []
        if store.apply_settlement(origin, horizon, fields, scores):
            if fields["status"] == "EXACT":
                counts["settled_exact"] += 1
            elif fields["status"] == "LATE_EXCLUDED":
                counts["settled_late_excluded"] += 1
            elif fields["status"] == "MISSING":
                counts["settled_missing"] += 1
    counts["still_pending"] = store.count_outcomes_by_status("PENDING")
    return counts

# ---------------------------------------------------------------------------
# Prediction assembly
# ---------------------------------------------------------------------------
_OFFER_SIGNAL_KEYS: tuple[str, ...] = (
    "abs_engine_a",
    "abs_engine_b",
    "abs_pattern_miner",
    "abs_cross_pod_cond",
)


def _desk_centers(
    bundle: LoadedStagingBundle,
    rows: Sequence[Any],
    offers: OfferFeatureTensors,
) -> tuple[dict[int, dict[str, float]], dict[str, dict[str, int]]]:
    """Run the frozen per-horizon desk models once per live anchor row."""

    centers: dict[int, dict[str, float]] = {}
    fallbacks: dict[str, dict[str, int]] = {}
    for row in rows:
        horizon = int(row.horizon_minutes)
        horizon_bundle = bundle.horizons[horizon]
        enriched, fb = predict_desk_centers(
            horizon_bundle.fold_bundle,
            horizon_bundle.combiners,
            [row],
            offers,
        )
        item = enriched[0]
        bubble_combiner = horizon_bundle.combiners.get("BUBBLE")
        guarded_variant = effective_time_variant_for_combiner(
            str(horizon_bundle.selected_time_variant), bubble_combiner
        )
        bubble_raw = float(item["bubble_p50"])
        bubble = bubble_raw
        if guarded_variant != "none" and horizon_bundle.time_pillar is not None:
            bubble, _ = horizon_bundle.time_pillar.apply(
                item["time_key"], bubble_raw, 10.0, guarded_variant
            )
        no_offers_bubble = bubble
        if (
            bubble_combiner is not None
            and bubble_combiner.training_rows > 0
            and sum(abs(float(w)) for w in bubble_combiner.weights) > 1e-12
        ):
            sigs = item.get("signals", {})
            masked_sigs = {
                k: (0.0 if k in _OFFER_SIGNAL_KEYS else float(sigs[k]))
                for k in DESK_SIGNALS["BUBBLE"]
                if k in sigs
            }
            try:
                no_off_raw = combiner_predict_p50(
                    bubble_combiner,
                    origin_epoch=int(item["row"].origin_close_epoch),
                    horizon_minutes=horizon,
                    baseline_p50_bps=0.0,
                    baseline_sigma_bps=max(float(bubble_combiner.residual_sigma_bps), 1.0),
                    signals=masked_sigs,
                )
            except Exception:
                no_off_raw = bubble_raw
            no_offers_bubble = float(no_off_raw)
            if guarded_variant != "none" and horizon_bundle.time_pillar is not None:
                no_offers_bubble, _ = horizon_bundle.time_pillar.apply(
                    item["time_key"], no_offers_bubble, 10.0, guarded_variant
                )
        centers[horizon] = {
            "xau": float(item["xau_p50"]),
            "herat": float(item["herat_p50"]),
            "bubble": float(bubble),
            "no_offers_bubble": float(no_offers_bubble),
            "b0_mr": float(item["b0_mr_p50"]),
        }
        fallbacks[str(horizon)] = dict(fb)
    return centers, fallbacks


def _normalized_native_probs(
    probs: Mapping[str, Any] | None,
) -> dict[str, float] | None:
    """Normalize a native UP/RANGE/DOWN triple, or ``None`` when unusable."""

    if not probs:
        return None
    values: dict[str, float] = {}
    for label in ("UP", "RANGE", "DOWN"):
        raw = probs.get(label)
        if raw is None:
            return None
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value) or value < 0.0:
            return None
        values[label] = value
    total = values["UP"] + values["RANGE"] + values["DOWN"]
    if total <= 0.0:
        return None
    return {label: value / total for label, value in values.items()}


def _assemble_prediction(
    *,
    origin: int,
    horizon: int,
    model_name: str,
    target: int,
    tehran_session_id: str,
    venue_regime: str,
    raw_quantiles: Mapping[str, float],
    raw_sigma_bps: float,
    policy_quantiles: Mapping[str, float],
    policy_sigma_bps: float,
    calibration_stage: str,
    centers: Mapping[str, float],
    samples: Sequence[float],
    origin_abshodeh_toman: float,
    policy_active_call: bool = True,
    extra_meta: Mapping[str, Any] | None = None,
    native_probs: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    raw_sigma = max(float(raw_sigma_bps), 1.0)
    policy_sigma = max(float(policy_sigma_bps), 1.0)
    # ``P0-08``: a native model probability triple is preserved verbatim
    # (normalized only) instead of being replaced by a Gaussian deadband guess.
    native = _normalized_native_probs(native_probs)
    if native is not None:
        raw_probs = dict(native)
        policy_probs = dict(native)
    else:
        raw_probs = quantiles_to_props(
            raw_quantiles, raw_sigma, horizon_minutes=int(horizon)
        )
        policy_probs = quantiles_to_props(
            policy_quantiles, policy_sigma, horizon_minutes=int(horizon)
        )
    raw_p50 = float(raw_quantiles["P50"])
    policy_p50 = float(policy_quantiles["P50"])
    meta_payload = {"source": str(model_name)}
    if extra_meta:
        meta_payload.update(extra_meta)
    return {
        "origin_close_epoch": int(origin),
        "horizon_minutes": int(horizon),
        "model_name": str(model_name),
        "target_close_epoch": int(target),
        "tehran_session_id": str(tehran_session_id),
        "venue_regime": str(venue_regime),
        "policy_active_call": 1 if policy_active_call else 0,
        "raw_p10_bps": float(raw_quantiles["P10"]),
        "raw_p25_bps": float(raw_quantiles["P25"]),
        "raw_p50_bps": raw_p50,
        "raw_p75_bps": float(raw_quantiles["P75"]),
        "raw_p90_bps": float(raw_quantiles["P90"]),
        "raw_sigma_bps": raw_sigma,
        "raw_pred_toman": float(origin_abshodeh_toman)
        * math.exp(raw_p50 / 10000.0),
        "raw_prob_up": float(raw_probs["UP"]),
        "raw_prob_range": float(raw_probs["RANGE"]),
        "raw_prob_down": float(raw_probs["DOWN"]),
        "policy_p10_bps": float(policy_quantiles["P10"]),
        "policy_p25_bps": float(policy_quantiles["P25"]),
        "policy_p50_bps": policy_p50,
        "policy_p75_bps": float(policy_quantiles["P75"]),
        "policy_p90_bps": float(policy_quantiles["P90"]),
        "policy_sigma_bps": policy_sigma,
        "policy_pred_toman": float(origin_abshodeh_toman)
        * math.exp(policy_p50 / 10000.0),
        "policy_prob_up": float(policy_probs["UP"]),
        "policy_prob_range": float(policy_probs["RANGE"]),
        "policy_prob_down": float(policy_probs["DOWN"]),
        "calibration_stage": str(calibration_stage),
        "xau_p50_bps": float(centers.get("xau", 0.0)),
        "herat_p50_bps": float(centers.get("herat", 0.0)),
        "bubble_p50_bps": float(centers.get("bubble", 0.0)),
        "samples_json": json.dumps([float(value) for value in samples]),
        "meta_json": json.dumps(meta_payload, sort_keys=True),
    }

# ---------------------------------------------------------------------------
# Live tick
# ---------------------------------------------------------------------------
def run_shadow_tick(
    bundle_dir: str | Path = DEFAULT_BUNDLE_DIR,
    shadow_dir: str | Path = DEFAULT_SHADOW_DIR,
    ohlcv_db: str | Path = DEFAULT_OHLCV_DB,
    news_db: str | Path = DEFAULT_NEWS_DB,
    macro_db: str | Path = DEFAULT_MACRO_DB,
    offers_tail: str | Path = DEFAULT_OFFERS_TAIL,
    v31_ledger_db: str | Path = DEFAULT_V31_LEDGER_DB,
    now_epoch: int | None = None,
    origin_epoch: int | None = None,
    n_paths: int = 128,
    dry_run: bool = False,
    settle_only: bool = False,
    run_mode: str | None = None,
    loaded_bundle: LoadedStagingBundle | None = None,
) -> dict[str, Any]:
    """Run exactly one causal live shadow tick (or settle/refresh status only)."""

    tick_start = time.perf_counter()
    shadow_path = validate_shadow_dir(shadow_dir)
    effective_now = int(time.time()) if now_epoch is None else int(now_epoch)
    notes: list[str] = []
    grid = load_ohlcv_grid(ohlcv_db)
    store: ShadowLedgerStore | None = None
    settlement = {
        "settled_exact": 0,
        "settled_late_excluded": 0,
        "settled_missing": 0,
        "still_pending": 0,
    }
    try:
        if not dry_run:
            store = ShadowLedgerStore(shadow_path / "v32_shadow_ledger.sqlite3")
            settlement = settle_matured_outcomes(store, grid, now_epoch=effective_now)
        if settle_only:
            if store is not None:
                status = _write_status_file(
                    store,
                    shadow_path,
                    last_market_status="SETTLE_ONLY",
                    bundle=loaded_bundle,
                    notes=notes,
                )
                _refresh_latest_json(shadow_path, status, settlement)
            return {
                "market_status": "SETTLE_ONLY",
                "settlement": settlement,
                "dry_run": bool(dry_run),
            }
        anchor_epoch = (
            int(origin_epoch)
            if origin_epoch is not None
            else (effective_now // ANCHOR_SECONDS) * ANCHOR_SECONDS
        )
        # ``P0-09``: prospective vs replay is decided before the shortest 30m
        # target closes, never by whichever wall clock the export happens at.
        effective_run_mode = normalize_run_mode(
            run_mode, origin_close_epoch=anchor_epoch, now_epoch=effective_now
        )
        tehran_instant = classify_venue_instant("TEHRAN", anchor_epoch)
        if not tehran_instant.is_open or not tehran_instant.first_completed_bar_available:
            if store is not None:
                _write_status_file(
                    store,
                    shadow_path,
                    last_market_status="MARKET_CLOSED",
                    bundle=loaded_bundle,
                    notes=notes,
                    run_mode=effective_run_mode,
                )
            return {
                "market_status": "MARKET_CLOSED",
                "origin_close_epoch": anchor_epoch,
                "run_mode": effective_run_mode,
                "settlement": settlement,
            }
        if store is not None and store.has_cycle(anchor_epoch):
            status = _write_status_file(
                store,
                shadow_path,
                last_market_status="ALREADY_RECORDED",
                bundle=loaded_bundle,
                notes=notes,
                run_mode=effective_run_mode,
            )
            _refresh_latest_json(shadow_path, status, settlement)
            return {
                "market_status": "ALREADY_RECORDED",
                "origin_close_epoch": anchor_epoch,
                "run_mode": effective_run_mode,
                "settlement": settlement,
            }

        causal_grid = _truncate_grid(grid, anchor_epoch)
        news = None
        macro = None
        try:
            news = load_news_archive(news_db)
        except (FileNotFoundError, sqlite3.Error, OSError) as error:
            notes.append(f"news_unavailable:{type(error).__name__}")
        try:
            macro = load_macro_archive(macro_db)
        except (FileNotFoundError, sqlite3.Error, OSError) as error:
            notes.append(f"macro_unavailable:{type(error).__name__}")

        rows = build_live_anchor_rows(causal_grid, news, macro, anchor_epoch)
        if not rows:
            if store is not None:
                _write_status_file(
                    store,
                    shadow_path,
                    last_market_status="ORIGIN_BARS_MISSING",
                    bundle=loaded_bundle,
                    notes=notes,
                    run_mode=effective_run_mode,
                )
            return {
                "market_status": "ORIGIN_BARS_MISSING",
                "origin_close_epoch": anchor_epoch,
                "run_mode": effective_run_mode,
                "settlement": settlement,
            }

        try:
            offer_tensors, offer_count = extract_single_anchor_offer_features(
                anchor_epoch, offers_tail=offers_tail
            )
        except (FileNotFoundError, OSError, ValueError) as error:
            notes.append(f"offers_unavailable:{type(error).__name__}")
            offer_tensors, offer_count = _empty_offer_tensors(anchor_epoch), 0

        bundle = loaded_bundle
        if bundle is None:
            try:
                bundle = load_staging_bundle(bundle_dir)
            except (FileNotFoundError, OSError, ValueError) as error:
                notes.append(f"bundle_unavailable:{type(error).__name__}")
                if store is not None:
                    _write_status_file(
                        store,
                        shadow_path,
                        last_market_status="BUNDLE_UNAVAILABLE",
                        bundle=None,
                        notes=notes,
                        run_mode=effective_run_mode,
                    )
                return {
                    "market_status": "BUNDLE_UNAVAILABLE",
                    "origin_close_epoch": anchor_epoch,
                    "run_mode": effective_run_mode,
                    "settlement": settlement,
                }
        rows = [row for row in rows if int(row.horizon_minutes) in bundle.horizons]
        if not rows:
            if store is not None:
                _write_status_file(
                    store,
                    shadow_path,
                    last_market_status="HORIZONS_MISSING",
                    bundle=bundle,
                    notes=notes,
                    run_mode=effective_run_mode,
                )
            return {
                "market_status": "HORIZONS_MISSING",
                "origin_close_epoch": anchor_epoch,
                "run_mode": effective_run_mode,
                "settlement": settlement,
            }
        asserted_bundle = bundle
        t_inf0 = time.perf_counter()
        centers, fallbacks = _desk_centers(asserted_bundle, rows, offer_tensors)
        masks = VenueStepMasks.from_calendar(anchor_epoch)
        horizons = sorted(int(row.horizon_minutes) for row in rows)
        xau_curve = {h: centers[h]["xau"] for h in horizons}
        herat_curve = {h: centers[h]["herat"] for h in horizons}
        bubble_curve = {h: centers[h]["bubble"] for h in horizons}
        no_offers_curve = {
            h: centers[h].get("no_offers_bubble", centers[h]["bubble"])
            for h in horizons
        }
        b0mr_curve = {h: centers[h]["b0_mr"] for h in horizons}
        drifts = desk_curves_to_step_drifts(
            {"XAU": xau_curve, "HERAT": herat_curve, "BUBBLE": bubble_curve}, masks
        )
        pool = historical_innovation_pool(causal_grid, fit_cutoff_epoch=anchor_epoch)
        rows_by_horizon = {int(row.horizon_minutes): row for row in rows}
        rep_horizon = max(horizons)
        rep_row = rows_by_horizon[rep_horizon]
        rep_curve = asserted_bundle.horizons[rep_horizon].curve
        sim = run_anchor_4a(
            rep_row,
            rep_curve,
            pool,
            n_paths=int(n_paths),
            seed=SEED,
            desk_step_drifts=drifts,
        )
        max_identity_err = float(sim["max_identity_err"])
        max_recon_err = float(sim["max_recon_err"])
        v32_rows: dict[int, dict[str, Any]] = {}
        for horizon in horizons:
            horizon_bundle = asserted_bundle.horizons[horizon]
            raw_quantiles = dict(sim["quantiles"][horizon])
            raw_sigma = max(float(sim["sigma_bps"][horizon]), 1.0)
            samples = sim["samples"][horizon]
            row = rows_by_horizon[horizon]
            venue_regime = "XAU_OPEN" if row.is_xau_open_origin else "XAU_CLOSED"
            policy_quantiles, stage = calibrate_quantiles(
                horizon_bundle.calibrator,
                horizon_bundle.calibration_fit,
                raw_quantiles,
                horizon_minutes=horizon,
                venue_state=venue_regime,
                regime=row.bubble_regime_bin,
                origin_epoch=anchor_epoch,
            )
            v32_rows[horizon] = {
                "raw_quantiles": raw_quantiles,
                "raw_sigma": raw_sigma,
                "policy_quantiles": dict(policy_quantiles),
                "policy_sigma": raw_sigma,
                "samples": samples,
                "stage": str(stage),
            }
        incremental_inference_ms = (time.perf_counter() - t_inf0) * 1000.0
        if max_identity_err >= 1e-8 or max_recon_err >= 1e-8:
            raise AssertionError(
                "4A physics budget exceeded: "
                f"identity={max_identity_err} recon={max_recon_err}"
            )
        zero_curve = ConditionalBubbleCurve(
            flat_p50_bps=0.0, beta_up=0.0, beta_down=0.0
        )
        cf_specs = {
            "B0_zero": (
                desk_curves_to_step_drifts(
                    {"XAU": xau_curve, "HERAT": herat_curve, "BUBBLE": {}}, masks
                ),
                zero_curve,
            ),
            "B0_mr": (
                desk_curves_to_step_drifts(
                    {"XAU": {}, "HERAT": {}, "BUBBLE": b0mr_curve}, masks
                ),
                rep_curve,
            ),
            "H0": (
                desk_curves_to_step_drifts(
                    {"XAU": xau_curve, "HERAT": {}, "BUBBLE": bubble_curve}, masks
                ),
                rep_curve,
            ),
            "X0": (
                desk_curves_to_step_drifts(
                    {"XAU": {}, "HERAT": herat_curve, "BUBBLE": bubble_curve}, masks
                ),
                rep_curve,
            ),
        }
        cf_sims = {
            name: run_anchor_4a(
                rep_row,
                spec_curve,
                pool,
                n_paths=int(n_paths),
                seed=SEED,
                desk_step_drifts=spec_drifts,
            )
            for name, (spec_drifts, spec_curve) in cf_specs.items()
        }
        for cf_result in cf_sims.values():
            max_identity_err = max(max_identity_err, float(cf_result["max_identity_err"]))
            max_recon_err = max(max_recon_err, float(cf_result["max_recon_err"]))
        if any(
            abs(float(no_offers_curve[h]) - float(bubble_curve[h])) > 1e-9
            for h in horizons
        ):
            no_offers_sim = run_anchor_4a(
                rep_row,
                rep_curve,
                pool,
                n_paths=int(n_paths),
                seed=SEED,
                desk_step_drifts=desk_curves_to_step_drifts(
                    {
                        "XAU": xau_curve,
                        "HERAT": herat_curve,
                        "BUBBLE": no_offers_curve,
                    },
                    masks,
                ),
            )
            max_identity_err = max(
                max_identity_err, float(no_offers_sim["max_identity_err"])
            )
            max_recon_err = max(max_recon_err, float(no_offers_sim["max_recon_err"]))
        else:
            no_offers_sim = sim
        if max_identity_err >= 1e-8 or max_recon_err >= 1e-8:
            raise AssertionError(
                "comparator physics budget exceeded: "
                f"identity={max_identity_err} recon={max_recon_err}"
            )
        v31_match = _load_v31_live_match(
            v31_ledger_db,
            anchor_epoch,
            origin_abshodeh_toman=float(rep_row.origin_abshodeh_toman),
            max_wall_epoch=effective_now,
        )
        if not v31_match:
            notes.append("v31_unmatched")
        predictions: list[dict[str, Any]] = []
        prediction_view: dict[int, dict[str, dict[str, Any]]] = {}
        attribution_toman_by_horizon: dict[int, dict[str, float]] = {}
        origin_abshodeh = float(rep_row.origin_abshodeh_toman)
        for horizon in horizons:
            row = rows_by_horizon[horizon]
            target = int(row.target_close_epoch)
            session_id = str(row.tehran_session_id)
            venue_regime = "XAU_OPEN" if row.is_xau_open_origin else "XAU_CLOSED"
            horizon_centers = centers[horizon]
            v32 = v32_rows[horizon]
            view: dict[str, dict[str, Any]] = {}

            def add(
                model_name: str,
                raw_q,
                raw_s,
                policy_q,
                policy_s,
                stage,
                samples,
                *,
                policy_active: bool = True,
                extra_meta: Mapping[str, Any] | None = None,
                native_probs: Mapping[str, float] | None = None,
            ):
                predictions.append(
                    _assemble_prediction(
                        origin=anchor_epoch,
                        horizon=horizon,
                        model_name=model_name,
                        target=target,
                        tehran_session_id=session_id,
                        venue_regime=venue_regime,
                        raw_quantiles=raw_q,
                        raw_sigma_bps=raw_s,
                        policy_quantiles=policy_q,
                        policy_sigma_bps=policy_s,
                        calibration_stage=stage,
                        centers=horizon_centers,
                        samples=samples,
                        origin_abshodeh_toman=origin_abshodeh,
                        policy_active_call=policy_active,
                        extra_meta=extra_meta,
                        native_probs=native_probs,
                    )
                )
                view[model_name] = {
                    "raw_quantiles_bps": {key: float(raw_q[key]) for key in raw_q},
                    "policy_quantiles_bps": {key: float(policy_q[key]) for key in policy_q},
                    "raw_sigma_bps": max(float(raw_s), 1.0),
                    "policy_sigma_bps": max(float(policy_s), 1.0),
                    "raw_pred_toman": float(origin_abshodeh)
                    * math.exp(float(raw_q["P50"]) / 10000.0),
                    "policy_pred_toman": float(origin_abshodeh)
                    * math.exp(float(policy_q["P50"]) / 10000.0),
                    "calibration_stage": str(stage),
                    "policy_active_call": bool(policy_active),
                }

            v32_toman = origin_abshodeh * math.exp(
                float(v32["raw_quantiles"]["P50"]) / 10000.0
            )
            x0_toman = origin_abshodeh * math.exp(
                float(cf_sims["X0"]["quantiles"][horizon]["P50"]) / 10000.0
            )
            h0_toman = origin_abshodeh * math.exp(
                float(cf_sims["H0"]["quantiles"][horizon]["P50"]) / 10000.0
            )
            b0_zero_toman = origin_abshodeh * math.exp(
                float(cf_sims["B0_zero"]["quantiles"][horizon]["P50"]) / 10000.0
            )
            no_offers_toman = origin_abshodeh * math.exp(
                float(no_offers_sim["quantiles"][horizon]["P50"]) / 10000.0
            )
            attribution_toman = {
                "xau_toman": float(v32_toman - x0_toman),
                "herat_toman": float(v32_toman - h0_toman),
                "bubble_toman": float(v32_toman - b0_zero_toman),
                "offers_toman": float(v32_toman - no_offers_toman),
            }
            attribution_toman_by_horizon[horizon] = attribution_toman

            add(
                MODEL_V32,
                v32["raw_quantiles"],
                v32["raw_sigma"],
                v32["policy_quantiles"],
                v32["policy_sigma"],
                v32["stage"],
                v32["samples"],
                extra_meta={"attribution_toman": attribution_toman},
            )
            for comparator_name in ("B0_zero", "B0_mr", "H0", "X0"):
                cf = cf_sims[comparator_name]
                add(
                    comparator_name,
                    dict(cf["quantiles"][horizon]),
                    float(cf["sigma_bps"][horizon]),
                    dict(cf["quantiles"][horizon]),
                    float(cf["sigma_bps"][horizon]),
                    "ablation",
                    cf["samples"][horizon],
                )
            unchanged_sigma = max(
                float(asserted_bundle.horizons[horizon].dev_ra_empirical_sigma_bps), 1.0
            )
            unchanged_quantiles = _quantiles_from_center(0.0, unchanged_sigma)
            unchanged_samples = _normal_samples_from_quantiles(
                0.0, unchanged_sigma, n=int(n_paths)
            )
            add(
                MODEL_UNCHANGED,
                unchanged_quantiles,
                unchanged_sigma,
                unchanged_quantiles,
                unchanged_sigma,
                "zero_abstain",
                unchanged_samples,
            )
            if horizon in v31_match:
                match = v31_match[horizon]
                v31_quantiles, v31_samples = _v31_quantiles_and_samples(
                    match["p10_bps"],
                    match["p50_bps"],
                    match["p90_bps"],
                    n=int(n_paths),
                )
                v31_sigma = max(
                    (match["p90_bps"] - match["p10_bps"])
                    / (2.0 * 1.2815515655446004),
                    1.0,
                )
                v31_active = not str(match.get("decision_state", "")).upper().startswith("ABSTAIN")
                add(
                    "V3.1",
                    v31_quantiles,
                    v31_sigma,
                    v31_quantiles,
                    v31_sigma,
                    "frozen_v31",
                    v31_samples,
                    policy_active=v31_active,
                    extra_meta={
                        "decision_state": str(match.get("decision_state", "")),
                        "abstain_reason": str(match.get("abstain_reason", "")),
                    },
                    native_probs={
                        "UP": match.get("prob_up"),
                        "RANGE": match.get("prob_range"),
                        "DOWN": match.get("prob_down"),
                    },
                )
            prediction_view[horizon] = view

        outcomes = [
            {
                "origin_close_epoch": anchor_epoch,
                "horizon_minutes": horizon,
                "target_close_epoch": int(rows_by_horizon[horizon].target_close_epoch),
                "tehran_session_id": str(rows_by_horizon[horizon].tehran_session_id),
                "status": "PENDING",
                "settled_wall_epoch": None,
                "matched_abshodeh_close_epoch": None,
                "matched_herat_close_epoch": None,
                "matched_xau_close_epoch": None,
                "signed_lag_sec": None,
                "actual_abshodeh_toman": None,
                "actual_herat_toman": None,
                "actual_xau_usd": None,
                "actual_bubble_bps": None,
                "realized_r_a_bps": None,
                "realized_r_x_bps": None,
                "realized_r_h_bps": None,
                "realized_delta_b_bps": None,
                "realized_class": None,
            }
            for horizon in horizons
        ]
        cycle = {
            "origin_close_epoch": anchor_epoch,
            "recorded_wall_epoch": effective_now,
            "tehran_session_id": str(rep_row.tehran_session_id),
            "market_status": "OPEN",
            "run_mode": effective_run_mode,
            "bundle_id": str(asserted_bundle.bundle_id),
            "bundle_sha256": str(asserted_bundle.bundle_sha256),
            "git_commit_sha": str(asserted_bundle.git_commit_sha),
            "origin_abshodeh_toman": origin_abshodeh,
            "origin_herat_toman": float(rep_row.origin_herat_toman),
            "origin_xau_usd": float(rep_row.origin_xau_usd),
            "origin_parity_toman": float(rep_row.origin_parity_toman),
            "origin_bubble_bps": float(rep_row.origin_bubble_bps),
            "is_xau_open_origin": int(bool(rep_row.is_xau_open_origin)),
            "bubble_regime_bin": str(rep_row.bubble_regime_bin),
            "offer_count_window": int(offer_count),
            "incremental_inference_ms": float(incremental_inference_ms),
            "total_tick_ms": float((time.perf_counter() - tick_start) * 1000.0),
            "rss_mb": float(_measure_rss_mb()),
            "max_identity_err": float(max_identity_err),
            "max_recon_err": float(max_recon_err),
            "ttm_enabled": 0,
            "notes_json": json.dumps(notes),
        }
        inserted = True
        if store is not None:
            inserted = store.record_cycle(cycle, predictions, outcomes)
        if not inserted and store is not None:
            status = _write_status_file(
                store,
                shadow_path,
                last_market_status="ALREADY_RECORDED",
                bundle=asserted_bundle,
                notes=notes,
                run_mode=effective_run_mode,
            )
            _refresh_latest_json(shadow_path, status, settlement)
            return {
                "market_status": "ALREADY_RECORDED",
                "origin_close_epoch": anchor_epoch,
                "run_mode": effective_run_mode,
                "settlement": settlement,
            }
        if store is not None:
            status = build_soak_status(
                store,
                asserted_bundle,
                last_market_status="OPEN",
                notes=notes,
            )
            status["last_run_mode"] = effective_run_mode
            latest = {
                "origin_close_epoch": anchor_epoch,
                "recorded_wall_epoch": effective_now,
                "tehran_session_id": str(rep_row.tehran_session_id),
                "market_status": "OPEN",
                "run_mode": effective_run_mode,
                "bundle": {
                    "bundle_id": str(asserted_bundle.bundle_id),
                    "bundle_sha256": str(asserted_bundle.bundle_sha256),
                    "git_commit_sha": str(asserted_bundle.git_commit_sha),
                    "ttm_enabled": False,
                },
                "settlement": settlement,
                "predictions_by_horizon": {
                    str(horizon): view
                    for horizon, view in sorted(prediction_view.items())
                },
                "desk_centers_by_horizon": {
                    str(horizon): dict(values)
                    for horizon, values in sorted(centers.items())
                },
                "attribution_toman_by_horizon": {
                    str(horizon): dict(values)
                    for horizon, values in sorted(attribution_toman_by_horizon.items())
                },
                "scoreboard_by_horizon": status.get("scoreboard_by_horizon", {}),
            }
            _write_json_atomic(shadow_path / "v32_shadow_latest.json", latest)
            _write_json_atomic(
                shadow_path / "v32_shadow_soak_status.json", status
            )
        else:
            status = {
                "last_market_status": "DRY_RUN",
                "market_status": "DRY_RUN",
                "origin_close_epoch": anchor_epoch,
                "run_mode": effective_run_mode,
                "last_run_mode": effective_run_mode,
                "target_soak_sessions": TARGET_SOAK_SESSIONS,
                "ttm_enabled": False,
            }
        return {
            "market_status": "OPEN",
            "origin_close_epoch": anchor_epoch,
            "run_mode": effective_run_mode,
            "recorded_wall_epoch": effective_now,
            "settlement": settlement,
            "predictions": prediction_view,
            "desk_centers": centers,
            "attribution_toman_by_horizon": attribution_toman_by_horizon,
            "offer_count": int(offer_count),
            "max_identity_err": float(max_identity_err),
            "max_recon_err": float(max_recon_err),
            "incremental_inference_ms": float(incremental_inference_ms),
            "total_tick_ms": float(cycle["total_tick_ms"]),
            "written": bool(store is not None),
            "status": status,
        }
    finally:
        if store is not None:
            store.close()

# ---------------------------------------------------------------------------
# Soak status + evidence export
# ---------------------------------------------------------------------------
_STATUS_FIELDS = (
    "abs_err_toman_raw",
    "abs_err_toman_policy",
    "energy_score_raw_bps",
    "energy_score_policy_bps",
    "winkler_80_raw_bps",
    "winkler_80_policy_bps",
    "brier_3class_raw",
    "brier_3class_policy",
)


def _valid_prospective_horizon_keys(
    cycles: Sequence[Mapping[str, Any]],
    outcomes: Sequence[Mapping[str, Any]],
    models_by_origin_horizon: Mapping[tuple[int, int], set[str]],
    score_lookup: set[tuple[int, int, str]],
    *,
    bundle: LoadedStagingBundle | None = None,
) -> dict[str, Any]:
    """Single canonical validator shared across Status, Export, and Gate.

    Unit of validity is strictly ``(bundle_sha256, origin_close_epoch,
    horizon_minutes, model_name)`` so an expired 30m target can never ride on a
    valid 60m horizon of the same cycle, and missing V3.2 scores never count.
    """

    cycle_by_origin: dict[int, dict[str, Any]] = {}
    replay_origins: set[int] = set()
    for cycle in cycles:
        origin = int(cycle["origin_close_epoch"])
        mode = str(cycle.get("run_mode") or RUN_MODE_PROSPECTIVE)
        if mode == RUN_MODE_REPLAY:
            replay_origins.add(origin)
            continue
        cycle_by_origin[origin] = dict(cycle)

    prospective_bundle_hashes = sorted(
        {str(cycle["bundle_sha256"]) for cycle in cycle_by_origin.values()}
    )
    mixed_bundle_hashes = bool(
        len(prospective_bundle_hashes) > 1
        or (
            bundle is not None
            and any(
                hash_val != bundle.bundle_sha256
                for hash_val in prospective_bundle_hashes
            )
        )
    )
    prospective_sessions = {
        str(cycle["tehran_session_id"])
        for cycle in cycle_by_origin.values()
        if bundle is None
        or (
            str(cycle["bundle_sha256"]) == bundle.bundle_sha256
            and str(cycle["bundle_id"]) == bundle.bundle_id
        )
    }

    exact_outcomes = [item for item in outcomes if item["status"] == "EXACT"]
    valid_horizon_keys: set[tuple[int, int]] = set()
    complete_keys: set[tuple[int, int]] = set()
    fully_paired_keys: set[tuple[int, int]] = set()
    settled_prospective_sessions: set[str] = set()
    sessions_by_horizon: dict[str, set[str]] = {}
    fully_paired_by_horizon: dict[str, int] = {str(h): 0 for h in HORIZONS}
    fully_paired_sessions_by_horizon: dict[str, set[str]] = {
        str(h): set() for h in HORIZONS
    }

    for outcome in exact_outcomes:
        origin = int(outcome["origin_close_epoch"])
        horizon = int(outcome["horizon_minutes"])
        key = (origin, horizon)
        cycle = cycle_by_origin.get(origin)
        if cycle is None:
            continue
        if bundle is not None and (
            str(cycle["bundle_sha256"]) != bundle.bundle_sha256
            or str(cycle["bundle_id"]) != bundle.bundle_id
        ):
            continue
        recorded_wall = int(cycle["recorded_wall_epoch"])
        if recorded_wall < origin or recorded_wall >= int(outcome["target_close_epoch"]):
            continue
        valid_horizon_keys.add(key)
        models = models_by_origin_horizon.get(key, set())
        if MODEL_V32 not in models or (origin, horizon, MODEL_V32) not in score_lookup:
            continue
        complete_keys.add(key)
        session_id = str(outcome["tehran_session_id"])
        settled_prospective_sessions.add(session_id)
        h_str = str(horizon)
        sessions_by_horizon.setdefault(h_str, set()).add(session_id)
        if all(
            name in models and (origin, horizon, name) in score_lookup
            for name in COMPARATOR_MODEL_NAMES
        ):
            fully_paired_keys.add(key)
            fully_paired_by_horizon[h_str] = fully_paired_by_horizon.get(h_str, 0) + 1
            fully_paired_sessions_by_horizon.setdefault(h_str, set()).add(session_id)

    return {
        "cycle_by_origin": cycle_by_origin,
        "prospective_cycle_count": len(cycle_by_origin),
        "replay_cycle_count": len(replay_origins),
        "prospective_bundle_hashes": prospective_bundle_hashes,
        "mixed_bundle_hashes": mixed_bundle_hashes,
        "prospective_sessions": prospective_sessions,
        "valid_horizon_keys": valid_horizon_keys,
        "complete_keys": complete_keys,
        "fully_paired_keys": fully_paired_keys,
        "settled_prospective_sessions": settled_prospective_sessions,
        "sessions_by_horizon": sessions_by_horizon,
        "fully_paired_by_horizon": fully_paired_by_horizon,
        "fully_paired_sessions_by_horizon": fully_paired_sessions_by_horizon,
    }


def build_soak_status(
    store: ShadowLedgerStore,
    bundle: LoadedStagingBundle | None = None,
    *,
    last_market_status: str = "UNKNOWN",
    notes: Sequence[str] | None = None,
    target_sessions: int = TARGET_SOAK_SESSIONS,
) -> dict[str, Any]:
    """Read-only soak readiness tracker across the shadow ledger."""

    cycles = store.fetch_cycles()
    outcomes = store.fetch_outcomes()
    scores = store.fetch_scores("EXACT")
    status_counts: dict[str, int] = {}
    for outcome in outcomes:
        status_counts[str(outcome["status"])] = (
            status_counts.get(str(outcome["status"]), 0) + 1
        )
    exact_outcomes = [item for item in outcomes if item["status"] == "EXACT"]
    score_lookup = {
        (
            int(score["origin_close_epoch"]),
            int(score["horizon_minutes"]),
            str(score["model_name"]),
        )
        for score in scores
    }
    models_by_origin_horizon: dict[tuple[int, int], set[str]] = {}
    for outcome in exact_outcomes:
        origin = int(outcome["origin_close_epoch"])
        horizon = int(outcome["horizon_minutes"])
        models_by_origin_horizon[(origin, horizon)] = {
            str(prediction["model_name"])
            for prediction in store.fetch_predictions(origin, horizon)
        }
    validated = _valid_prospective_horizon_keys(
        cycles,
        outcomes,
        models_by_origin_horizon,
        score_lookup,
        bundle=bundle,
    )
    prospective_cycle_count = int(validated["prospective_cycle_count"])
    replay_cycle_count = int(validated["replay_cycle_count"])
    prospective_bundle_hashes = list(validated["prospective_bundle_hashes"])
    mixed_bundle_hashes = bool(validated["mixed_bundle_hashes"])
    prospective_sessions = validated["prospective_sessions"]
    settled_prospective_sessions = validated["settled_prospective_sessions"]
    sessions_by_horizon = validated["sessions_by_horizon"]
    independent_sessions = {
        horizon: len(sessions)
        for horizon, sessions in sorted(sessions_by_horizon.items())
    }
    min_independent = (
        min(independent_sessions.values()) if independent_sessions else 0
    )
    complete_valid_prospective_anchor_count = len(validated["complete_keys"])
    fully_paired_by_horizon = dict(validated["fully_paired_by_horizon"])
    fully_paired_sessions = {
        horizon: len(sessions)
        for horizon, sessions in sorted(
            validated["fully_paired_sessions_by_horizon"].items()
        )
    }
    fully_paired_anchor_count = len(validated["fully_paired_keys"])
    valid_complete_keys = validated["complete_keys"]
    latencies = [float(cycle["incremental_inference_ms"]) for cycle in cycles]
    percentiles = {
        "p50_ms": compute_percentile(latencies, 0.5) if latencies else None,
        "p95_ms": compute_percentile(latencies, 0.95) if latencies else None,
        "p99_ms": compute_percentile(latencies, 0.99) if latencies else None,
    }
    buckets: dict[str, dict[str, dict[str, float]]] = {}
    for score in scores:
        if (
            int(score["origin_close_epoch"]),
            int(score["horizon_minutes"]),
        ) not in valid_complete_keys:
            continue
        horizon = str(int(score["horizon_minutes"]))
        model = str(score["model_name"])
        bucket = buckets.setdefault(horizon, {}).setdefault(
            model,
            {"count": 0.0, "in_band_80_raw": 0.0, "in_band_80_policy": 0.0},
        )
        bucket["count"] += 1.0
        bucket["in_band_80_raw"] += float(score["in_band_80_raw"])
        bucket["in_band_80_policy"] += float(score["in_band_80_policy"])
        for field in _STATUS_FIELDS:
            bucket[field] = bucket.get(field, 0.0) + float(score[field])
    scoreboard: dict[str, dict[str, dict[str, float]]] = {}
    for horizon, models in sorted(buckets.items()):
        scoreboard[horizon] = {}
        for model, bucket in sorted(models.items()):
            count = max(bucket["count"], 1.0)
            summary = {"count": int(bucket["count"])}
            for field in _STATUS_FIELDS:
                summary[field] = bucket.get(field, 0.0) / count
            summary["in_band_80_raw"] = bucket["in_band_80_raw"] / count
            summary["in_band_80_policy"] = bucket["in_band_80_policy"] / count
            scoreboard[horizon][model] = summary
    last_cycle = cycles[-1] if cycles else None
    bundle_id = (
        bundle.bundle_id
        if bundle is not None
        else (str(last_cycle["bundle_id"]) if last_cycle else "")
    )
    bundle_sha256 = (
        bundle.bundle_sha256
        if bundle is not None
        else (str(last_cycle["bundle_sha256"]) if last_cycle else "")
    )
    git_commit_sha = (
        bundle.git_commit_sha
        if bundle is not None
        else (str(last_cycle["git_commit_sha"]) if last_cycle else "")
    )
    comparators_present = all(
        name in scoreboard.get(str(horizon), {})
        for horizon in (30, 60, 240)
        for name in (MODEL_V32, *COMPARATOR_MODEL_NAMES)
    )
    ready = bool(
        comparators_present
        and not mixed_bundle_hashes
        and all(
            independent_sessions.get(str(horizon), 0) >= int(target_sessions)
            for horizon in (30, 60, 240)
        )
        and all(
            fully_paired_sessions.get(str(horizon), 0) >= int(target_sessions)
            for horizon in (30, 60, 240)
        )
    )
    score_by_key = {
        (
            int(score["origin_close_epoch"]),
            int(score["horizon_minutes"]),
            str(score["model_name"]),
        ): score
        for score in scores
    }
    outcome_by_key = {
        (int(outcome["origin_close_epoch"]), int(outcome["horizon_minutes"])): outcome
        for outcome in exact_outcomes
    }
    mem_engine = CanonicalMemoryEngine(
        min_pairs=20,
        min_sessions=10,
        capabilities=resolve_capability_grant((), declared_capabilities=()),
    )
    now_wall = int(time.time())
    mem_by_horizon: dict[str, Any] = {}
    for horizon in (30, 60, 240):
        h_str = str(horizon)
        paired_outcomes: list[PairedSettledOutcome] = []
        for origin, o_horizon in sorted(valid_complete_keys):
            if int(o_horizon) != horizon:
                continue
            v32_sc = score_by_key.get((origin, horizon, MODEL_V32))
            b0_sc = score_by_key.get((origin, horizon, "B0_zero"))
            out_row = outcome_by_key.get((origin, horizon))
            if v32_sc is None or b0_sc is None or out_row is None:
                continue
            target_ep = int(out_row["target_close_epoch"])
            settled_ep = int(out_row.get("settled_wall_epoch") or target_ep)
            session_id = str(out_row["tehran_session_id"])
            paired_outcomes.append(
                PairedSettledOutcome(
                    outcome_id=f"{origin}-{horizon}",
                    channel="slow",
                    origin_close_epoch=origin,
                    target_close_epoch=target_ep,
                    label_available_epoch=max(target_ep, settled_ep),
                    settlement_status="EXACT",
                    exact_eligible=True,
                    tehran_session_id=session_id,
                    event_cluster_id=f"session:{session_id}",
                    candidate_loss=float(v32_sc["energy_score_policy_bps"]),
                    control_loss=float(b0_sc["energy_score_policy_bps"]),
                    raw_signal_bps=0.0,
                )
            )
        decision = mem_engine.evaluate(
            paired_outcomes,
            cutoff_epoch=max(now_wall, max((p.label_available_epoch for p in paired_outcomes), default=0)),
            channel="slow",
            strict=False,
        )
        sb_h = scoreboard.get(h_str, {})
        b0_mae = (
            float(sb_h.get("B0_zero", {}).get("abs_err_toman_policy", 0.0))
            if "B0_zero" in sb_h
            else 0.0
        )
        models_diag: dict[str, Any] = {}
        for mname, mstats in sorted(sb_h.items()):
            mae_t = float(mstats.get("abs_err_toman_policy", 0.0))
            skill_pct = (
                100.0 * (1.0 - mae_t / b0_mae) if b0_mae > 0.0 else None
            )
            models_diag[mname] = {
                "count": int(mstats.get("count", 0)),
                "mae_toman": mae_t,
                "energy_score_bps": float(mstats.get("energy_score_policy_bps", 0.0)),
                "skill_vs_b0_zero_pct": skill_pct,
            }
        mem_by_horizon[h_str] = {
            "status": str(decision.status),
            "n_pairs": int(decision.n_pairs),
            "independent_sessions": int(decision.independent_sessions),
            "reliability_weight": float(decision.reliability_weight),
            "mean_es_lift_bps": float(decision.mean_lift),
            "models": models_diag,
        }
    pod_memory_diagnostics = {
        "advisory_only": True,
        "by_horizon": mem_by_horizon,
    }

    return {
        "generated_wall_epoch": int(time.time()),
        "last_market_status": str(last_market_status),
        "last_origin_close_epoch": (
            int(last_cycle["origin_close_epoch"]) if last_cycle else None
        ),
        "independent_sessions_settled": independent_sessions,
        "min_independent_sessions_settled": int(min_independent),
        "target_soak_sessions": int(target_sessions),
        "open_cycles_logged": int(len(cycles)),
        "prospective_cycle_count": int(prospective_cycle_count),
        "replay_cycle_count": int(replay_cycle_count),
        "prospective_bundle_hashes": prospective_bundle_hashes,
        "mixed_bundle_hashes": mixed_bundle_hashes,
        "prospective_session_count": int(len(prospective_sessions)),
        "prospective_sessions_settled": sorted(settled_prospective_sessions),
        "settled_prospective_session_count": int(len(settled_prospective_sessions)),
        "complete_valid_prospective_anchor_count": int(
            complete_valid_prospective_anchor_count
        ),
        "fully_paired_prospective_anchor_count": int(fully_paired_anchor_count),
        "fully_paired_prospective_anchor_count_by_horizon": {
            str(key): int(value) for key, value in sorted(fully_paired_by_horizon.items())
        },
        "fully_paired_prospective_sessions_by_horizon": {
            str(key): int(value) for key, value in sorted(fully_paired_sessions.items())
        },
        "settled_exact_count": int(status_counts.get("EXACT", 0)),
        "settled_late_excluded_count": int(status_counts.get("LATE_EXCLUDED", 0)),
        "settled_missing_count": int(status_counts.get("MISSING", 0)),
        "pending_count": int(status_counts.get("PENDING", 0)),
        "latency_samples_count": int(len(latencies)),
        "p50_ms": percentiles["p50_ms"],
        "p95_ms": percentiles["p95_ms"],
        "p99_ms": percentiles["p99_ms"],
        "max_rss_mb": max((float(c["rss_mb"]) for c in cycles), default=0.0),
        "max_identity_err": max(
            (float(c["max_identity_err"]) for c in cycles), default=0.0
        ),
        "max_recon_err": max(
            (float(c["max_recon_err"]) for c in cycles), default=0.0
        ),
        "scoreboard_by_horizon": scoreboard,
        "pod_memory_diagnostics": pod_memory_diagnostics,
        "ready_for_release_gate": bool(ready),
        "bundle_id": bundle_id,
        "bundle_sha256": bundle_sha256,
        "git_commit_sha": git_commit_sha,
        "ttm_enabled": False,
        "notes": list(notes or ()),
    }


def _write_status_file(
    store: ShadowLedgerStore,
    shadow_path: Path,
    *,
    last_market_status: str,
    bundle: LoadedStagingBundle | None = None,
    notes: Sequence[str] | None = None,
    run_mode: str | None = None,
) -> dict[str, Any]:
    status = build_soak_status(
        store, bundle, last_market_status=last_market_status, notes=notes
    )
    if run_mode is not None:
        status["last_run_mode"] = str(run_mode)
    _write_json_atomic(shadow_path / "v32_shadow_soak_status.json", status)
    return status


def _refresh_latest_json(
    shadow_path: Path,
    status: Mapping[str, Any],
    settlement: Mapping[str, Any] | None = None,
) -> None:
    """Refresh the latest-cycle summary with the current scoreboard/settlement."""

    path = shadow_path / "v32_shadow_latest.json"
    if not path.exists():
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # pragma: no cover - corrupt file stays untouched
        return
    payload["scoreboard_by_horizon"] = status.get("scoreboard_by_horizon", {})
    if settlement is not None:
        payload["settlement"] = dict(settlement)
    _write_json_atomic(path, payload)

def _fetch_exact_predictions(store: ShadowLedgerStore) -> list[dict[str, Any]]:
    rows = store._conn.execute(
        "SELECT p.*, o.realized_r_a_bps AS o_realized_r_a_bps, "
        "o.actual_abshodeh_toman AS o_actual_abshodeh_toman, "
        "o.realized_class AS o_realized_class "
        "FROM shadow_predictions AS p "
        "JOIN shadow_outcomes AS o "
        "ON o.origin_close_epoch = p.origin_close_epoch "
        "AND o.horizon_minutes = p.horizon_minutes "
        "WHERE o.status = 'EXACT' "
        "ORDER BY p.origin_close_epoch, p.horizon_minutes, p.model_name"
    ).fetchall()
    return [dict(row) for row in rows]


def _score_lookup(store: ShadowLedgerStore) -> dict[tuple[int, int, str], dict[str, Any]]:
    lookup: dict[tuple[int, int, str], dict[str, Any]] = {}
    for score in store.fetch_scores("EXACT"):
        lookup[
            (
                int(score["origin_close_epoch"]),
                int(score["horizon_minutes"]),
                str(score["model_name"]),
            )
        ] = score
    return lookup


def _build_holdout_record(
    prediction: Mapping[str, Any],
    *,
    outcome_realized_bps: float,
    outcome_actual_abshodeh: float,
    outcome_realized_class: str,
    score: Mapping[str, Any] | None,
) -> HoldoutAnchorRecord:
    samples = np.asarray(
        json.loads(prediction["samples_json"] or "[]"), dtype=np.float64
    )
    realized_bps = float(outcome_realized_bps)
    if score is not None:
        raw_energy = float(score["energy_score_raw_bps"])
        policy_energy = float(score["energy_score_policy_bps"])
    else:  # pragma: no cover - scored exactly at settlement
        raw_energy = energy_score_bps(samples, realized_bps)
        policy_energy = raw_energy
    return HoldoutAnchorRecord(
        anchor_id=f"{int(prediction['origin_close_epoch'])}-"
        f"{int(prediction['horizon_minutes'])}",
        origin_epoch=int(prediction["origin_close_epoch"]),
        horizon_minutes=int(prediction["horizon_minutes"]),
        tehran_session_id=str(prediction["tehran_session_id"]),
        event_cluster_id=f"session:{prediction['tehran_session_id']}",
        venue_regime=str(prediction["venue_regime"]),
        is_scheduled=True,
        realized_abshodeh_toman=float(outcome_actual_abshodeh),
        realized_return_bps=realized_bps,
        realized_class=str(outcome_realized_class),
        raw_pred_toman=float(prediction["raw_pred_toman"]),
        raw_quantiles_bps=_quantile_map(prediction, "raw_"),
        raw_probs=_prob_map(prediction, "raw_"),
        raw_energy_score_bps=max(0.0, raw_energy),
        policy_active_call=bool(prediction["policy_active_call"]),
        policy_pred_toman=float(prediction["policy_pred_toman"]),
        policy_quantiles_bps=_quantile_map(prediction, "policy_"),
        policy_probs=_prob_map(prediction, "policy_"),
        policy_energy_score_bps=max(0.0, policy_energy),
    )

def export_live_evidence_bundle(
    shadow_dir: str | Path,
    bundle_dir: str | Path,
    out_path: str | Path,
    *,
    git_commit_sha: str | None = None,
) -> dict[str, Any]:
    """Export the shadow ledger as a validated ``LiveEvidenceBundle`` JSON."""

    shadow_path = validate_shadow_dir(shadow_dir)
    output = validate_output_file(out_path)
    ledger = shadow_path / "v32_shadow_ledger.sqlite3"
    if not ledger.exists():
        raise ValueError(f"shadow ledger does not exist: {ledger}")
    bundle = load_staging_bundle(bundle_dir)
    store = ShadowLedgerStore(ledger, read_only=True)
    try:
        exact_predictions = _fetch_exact_predictions(store)
        exact_scores = store.fetch_scores("EXACT")
        score_lookup = _score_lookup(store)
        cycles = store.fetch_cycles()
        exact_outcomes = store.fetch_outcomes("EXACT")
    finally:
        store.close()
    grouped: dict[tuple[int, int], dict[str, dict[str, Any]]] = {}
    for prediction in exact_predictions:
        key = (
            int(prediction["origin_close_epoch"]),
            int(prediction["horizon_minutes"]),
        )
        grouped.setdefault(key, {})[str(prediction["model_name"])] = prediction
    models_by_key = {key: set(models) for key, models in grouped.items()}
    validated = _valid_prospective_horizon_keys(
        cycles,
        exact_outcomes,
        models_by_key,
        set(score_lookup),
        bundle=bundle,
    )
    if not validated["prospective_cycle_count"]:
        raise ValueError(
            "no PROSPECTIVE shadow cycles exist; replayed history can never be "
            "exported as live soak evidence"
        )
    if validated["mixed_bundle_hashes"]:
        raise ValueError(
            "mixed or mismatched bundle hashes across prospective cycles: "
            f"{validated['prospective_bundle_hashes']}"
        )
    complete = sorted(validated["fully_paired_keys"])
    if not complete:
        raise ValueError(
            "no complete valid PROSPECTIVE EXACT anchor carries V3.2 plus all "
            f"five scored comparators {COMPARATOR_MODEL_NAMES}; refusing to "
            "export incomplete evidence"
        )
    candidates: list[HoldoutAnchorRecord] = []
    comparators: dict[str, list[HoldoutAnchorRecord]] = {
        name: [] for name in COMPARATOR_MODEL_NAMES
    }
    sessions_by_horizon: dict[int, set[str]] = {30: set(), 60: set(), 240: set()}
    for key in complete:
        models = grouped[key]
        reference = models[MODEL_V32]
        realized_bps = float(reference["o_realized_r_a_bps"])
        actual_abshodeh = float(reference["o_actual_abshodeh_toman"])
        outcome_class = str(reference["o_realized_class"])
        candidates.append(
            _build_holdout_record(
                reference,
                outcome_realized_bps=realized_bps,
                outcome_actual_abshodeh=actual_abshodeh,
                outcome_realized_class=outcome_class,
                score=score_lookup.get((key[0], key[1], MODEL_V32)),
            )
        )
        for name in COMPARATOR_MODEL_NAMES:
            comparators[name].append(
                _build_holdout_record(
                    models[name],
                    outcome_realized_bps=realized_bps,
                    outcome_actual_abshodeh=actual_abshodeh,
                    outcome_realized_class=outcome_class,
                    score=score_lookup.get((key[0], key[1], name)),
                )
            )
        sessions_by_horizon.setdefault(key[1], set()).add(
            str(reference["tehran_session_id"])
        )
    live_sessions = min(
        (len(sessions_by_horizon.get(h, set())) for h in (30, 60, 240)),
        default=0,
    )
    splits = dict(bundle.manifest.get("splits") or {})
    used_sessions = set(splits.get("warmup_sessions", ())) | set(
        splits.get("dev_sessions", ())
    )
    metadata = HoldoutAuditMetadata(
        training_cutoff_epoch=int(splits.get("training_cutoff_epoch", 0) or 0),
        holdout_start_epoch=int(splits.get("holdout_start_epoch", 0) or 0),
        used_train_origin_ids=frozenset(),
        used_train_session_ids=frozenset(used_sessions),
        used_train_cluster_ids=frozenset(),
        used_selection_origin_ids=frozenset(),
        used_selection_session_ids=frozenset(),
        used_selection_cluster_ids=frozenset(),
        used_calibration_origin_ids=frozenset(),
        used_calibration_session_ids=frozenset(used_sessions),
        used_calibration_cluster_ids=frozenset(),
    )
    latencies = [float(cycle["incremental_inference_ms"]) for cycle in cycles]
    if not latencies:
        raise ValueError("cannot export live evidence with zero latency samples")
    snapshot = OperationalMetricsSnapshot(
        latency_scope=LATENCY_SCOPE_INCREMENTAL_BUS,
        latency_samples_ms=tuple(latencies),
        p50_ms=compute_percentile(latencies, 0.5),
        p95_ms=compute_percentile(latencies, 0.95),
        p99_ms=compute_percentile(latencies, 0.99),
        full_readiness_sec=max(float(cycle["total_tick_ms"]) for cycle in cycles)
        / 1000.0,
        peak_rss_mb=max(float(cycle["rss_mb"]) for cycle in cycles),
        backlog_count=0,
        deadline_breach_count=sum(
            1 for value in latencies if value > LATENCY_TARGET_P99_MS
        ),
    )
    ledger_digest = canonical_ledger_digest(
        exact_predictions, exact_outcomes, exact_scores
    )
    payload = {
        "bundle_id": f"{bundle.bundle_id}-live-soak",
        "bundle_kind": BUNDLE_KIND_LIVE_SOAK,
        "is_live_shadow_soak": True,
        "owner_promotion_authorized": False,
        "live_shadow_soak_sessions": int(live_sessions),
        "holdout_metadata": metadata.to_dict(),
        "candidate_anchors": [record.to_dict() for record in candidates],
        "comparator_anchors_by_name": {
            name: [record.to_dict() for record in records]
            for name, records in comparators.items()
        },
        "operational_snapshot": snapshot.to_dict(),
        "rollback_route_a_passed": False,
        "rollback_route_b_passed": False,
        "min_abshodeh_mae_improvement_toman": 100.0,
        "min_energy_improvement_bps": 0.05,
        "max_abstention_rate": 0.6,
        "n_bootstrap": 400,
        "bundle_origin": BUNDLE_ORIGIN_SHADOW_LEDGER,
        "git_commit_sha": str(git_commit_sha or bundle.git_commit_sha or _repo_git_commit_sha()),
        "ledger_digest_sha256": ledger_digest,
    }
    validated = LiveEvidenceBundle.from_dict(payload)
    _write_json_atomic(output, validated.to_dict())
    return {
        "path": str(output),
        "bundle_id": validated.bundle_id,
        "candidate_anchor_count": len(candidates),
        "live_shadow_soak_sessions": int(live_sessions),
        "ledger_digest_sha256": ledger_digest,
        "required_comparators": list(REQUIRED_COMPARATOR_NAMES),
    }
