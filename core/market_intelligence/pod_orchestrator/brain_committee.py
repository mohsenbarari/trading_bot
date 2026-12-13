"""V3 Phase 4B: incremental 3-agent LLM committee on top of Phase 4A.

The committee is a strictly bounded, fail-open advisory layer over the pure
quant Phase 4A core (``master_brain.py``). It never invents a price: every
agent only proposes a small ``shift_bps`` tilt on the **exact** Phase 4A
Monte-Carlo paths, and ``master_brain.recompute_distribution_from_shifted_paths``
turns that tilt into coherent ``P10/P50/P90``, ``{UP, RANGE, DOWN}`` and Toman
targets.

Approved agents (never any other model):

* ``GPT-6 Luna`` (``openai/gpt-6-luna``) - catalyst & missed-link analyst.
* ``Claude Haiku 5.5`` (``anthropic/claude-haiku-5.5``) - dual pass: a true
  blind structural read (strict information wall) plus a trap critic.
* ``Gemini 4`` (``models/gemini-4-hydrogen``) - chief arbiter, called **only**
  on deterministic escalation triggers, inside the shared ``$1.15/day``
  Gemini free-credit governor.

Safety invariants (all deterministic, none of them LLM-controlled):

* Individual **and** collective horizon caps ``15/25/45 bps``; three agents can
  never stack three caps because the aggregate shift is clipped once more.
* Closed markets, volatility shields and bazaar closures are hard locks: every
  tilt is forced to ``0.0`` and ``decision_state`` stays ``"ABSTAIN"`` with the
  exact Phase 4A structural reason.
* Zero-floor rolling trust weights: a net-negative agent decays to ``0.0``
  (never floored at ``0.20``) and weights are never re-normalised back up, so
  the committee reverts smoothly to ``quant_core_4a``.

This module is 100% pure stdlib: it imports only ``dataclasses``/``datetime``/
``json``/``math``/``os``/``pathlib``/``sqlite3``/``statistics``/``time``/
``typing`` plus the pure-stdlib local modules ``contracts``, ``eval_ledger``,
``master_brain``, ``llm_router`` and (lazily) ``news_intel``. No numpy/pandas/
scipy/lightgbm/requests/httpx and no ``bus``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import statistics
import time
from typing import Any, Mapping, Sequence

from core.market_intelligence.pod_orchestrator.contracts import (
    DEFAULT_NEWS_DB,
    DEFAULT_POD_OUTPUT_DIR,
    POD_HORIZONS,
    epoch_to_utc_iso,
    utc_now_iso,
)
from core.market_intelligence.pod_orchestrator.eval_ledger import (
    ABSHODEH_SERIES,
    DEFAULT_V3_EVAL_LEDGER_DB,
    EVAL_DEADBAND_BPS,
    BranchPrediction,
    log_bubble_bps,
)
from core.market_intelligence.pod_orchestrator.master_brain import (
    recompute_distribution_from_factor_shifts,
    recompute_distribution_from_shifted_paths,
)
from core.market_intelligence.llm_router import (
    DEFAULT_GEMINI_DAILY_BUDGET_USD,
    DEFAULT_NEWS_ENV_PATH,
    GEMINI_HYDROGEN_MODEL_ID,
    OPENROUTER_CLAUDE_HAIKU_MODEL_ID,
    OPENROUTER_GPT_LUNA_MODEL_ID,
    call_gemini_json,
    call_openrouter_json,
    estimate_call_cost_usd,
    get_gemini_daily_spend_usd,
    load_gemini_api_key,
    load_openrouter_api_key,
)

BRAIN_COMMITTEE_4B_SCHEMA_VERSION = "v3_brain_committee_4b_v1"
DEFAULT_BRAIN_COMMITTEE_DB = DEFAULT_POD_OUTPUT_DIR / "brain_committee.sqlite3"
DEFAULT_MASTER_BRAIN_4B_LATEST_JSON = (
    DEFAULT_POD_OUTPUT_DIR / "master_brain_4b_latest.json"
)

#: The four canonical Phase 4B counterfactual branches (per horizon).
COMMITTEE_BRANCH_IDS: tuple[str, ...] = (
    "brain_plus_luna",
    "brain_plus_haiku",
    "brain_no_gemini_escalated",
    "brain_final_4b",
)

#: Canonical structural trap flags the Haiku critic may raise.
CANONICAL_TRAP_FLAGS: tuple[str, ...] = (
    "HERAT_BUBBLE_ABSORPTION",
    "PRICED_IN_HEADLINE",
    "FAKEOUT_NO_USDT",
    "OVERNIGHT_GAP_TRAP",
    "DESK_DIVERGENCE_TRAP",
    "THIN_BOOK_SPIKE",
    "AUCTION_COMPRESSION_TRAP",
)

#: Deterministic escalation triggers for the Gemini chief arbiter.
ESCALATION_TRIGGERS: tuple[str, ...] = (
    "L3_OR_L4_CATALYST",
    "HIGH_DESK_CONFLICT",
    "HIGH_TRAP_RISK",
    "AGENT_DISAGREEMENT",
    "HIGH_VOL_TEHRAN_ACTIVE",
    "LUNA_REQUESTED_ESCALATION",
)

#: Honest Gemini skip/fallback reasons (never an empty silent failure).
GEMINI_FALLBACK_REASONS: tuple[str, ...] = (
    "GEMINI_DAILY_BUDGET_REACHED",
    "GEMINI_DAILY_CAP_REACHED",
    "GEMINI_CALL_FAILED",
    "MISSING_GEMINI_API_KEY",
    "NOT_ESCALATED",
)

#: Committee cadence / skip modes.
COMMITTEE_MODES: tuple[str, ...] = (
    "ACTIVE_COMMITTEE",
    "MARKET_CLOSED_SKIP",
    "COMMITTEE_COOLDOWN",
    "SKIPPED_RESEARCH_TICK",
)

#: Phase 4A fusion modes where the LLM has zero authority (hard safety lock).
HARD_LOCK_FUSION_MODES: tuple[str, ...] = (
    "CLOSED_ZERO",
    "UNAVAILABLE",
    "SHIELD_ABSTAIN",
    "BAZAAR_CLOSURE_ABSTAIN",
    "DEGRADED_OPEN_DESK_ABSTAIN",
)

#: Phase 4A fusion modes that are still actively tradable (tilts allowed).
ACTIVE_FUSION_MODES: tuple[str, ...] = (
    "QUANT_CORE_JOINT_MC",
    "DOMESTIC_BUBBLE_ONLY_MC",
    "REOPEN_GAP_GUARD",
)
#: Agent roles recorded in ``committee_agent_calls``.
AGENT_ROLES: tuple[str, ...] = (
    "luna",
    "haiku_blind",
    "haiku_critic",
    "gemini_arbiter",
)

#: Statuses that count against a daily cap (failed calls still burn a slot so a
#: broken provider cannot trigger an infinite retry storm).
BILLED_CALL_STATUSES: tuple[str, ...] = (
    "OK",
    "HTTP_ERROR",
    "INVALID_JSON",
    "TIMEOUT",
)

AGENT_MODEL_IDS: dict[str, str] = {
    "luna": OPENROUTER_GPT_LUNA_MODEL_ID,
    "haiku_blind": OPENROUTER_CLAUDE_HAIKU_MODEL_ID,
    "haiku_critic": OPENROUTER_CLAUDE_HAIKU_MODEL_ID,
    "gemini_arbiter": GEMINI_HYDROGEN_MODEL_ID,
}

#: Experimental structural priors (never fitted, always tagged in the audit).
BRAIN_COMMITTEE_DEFAULT_PRIORS: dict[str, Any] = {
    "horizon_cap_bps": {"30m": 15.0, "60m": 25.0, "240m": 45.0},
    "committee_interval_sec": 1800,
    "luna_daily_cap": 28,
    "haiku_pass1_daily_cap": 28,
    "haiku_pass2_daily_cap": 28,
    "gemini_arbiter_daily_cap": 10,
    "gemini_daily_budget_usd": DEFAULT_GEMINI_DAILY_BUDGET_USD,
    "openrouter_timeout_sec": 45,
    "gemini_timeout_sec": 45,
    "openrouter_max_tokens": 2400,
    "openrouter_reasoning_effort": "low",
    "gemini_max_output_tokens": 1536,
    "gemini_thinking_level": "low",
    "trust_window_ticks": 60,
    "min_trust_samples": 24,
    "min_trust_days": 5,
    "cold_start_weights_no_gemini": {"luna": 0.50, "haiku": 0.50},
    "cold_start_weights_with_gemini": {
        "luna": 0.35,
        "haiku": 0.35,
        "gemini": 0.30,
    },
    "trust_gain_slope": 1.5,
    "haiku_abstain_trap_threshold": 0.70,
    "escalation_conflict_threshold": 0.55,
    "escalation_trap_threshold": 0.65,
    "escalation_agent_diff_bps": {"30m": 12.0, "60m": 18.0, "240m": 30.0},
    "escalation_high_vol_spread_bps": {"30m": 65.0, "60m": 95.0, "240m": 180.0},
    "call_prob_threshold": 0.45,
    "call_margin_min": 0.08,
    "flat_conviction_prob_threshold": 0.50,
    "flat_max_desk_conflict": 0.45,
    "reopen_call_z_threshold": 1.0,
    "abshodeh_cap_bps": {"30m": 120.0, "60m": 180.0, "240m": 320.0},
    "experimental_prior": True,
}

#: Base weights used before calibration departs from the cold-start prior.
_AGENT_BASE_WEIGHTS: dict[str, float] = {"luna": 0.50, "haiku": 0.50, "gemini": 0.30}
_AGENT_REF_BRANCHES: dict[str, tuple[str, str]] = {
    "luna": ("brain_plus_luna", "quant_core_4a"),
    "haiku": ("brain_plus_haiku", "quant_core_4a"),
    "gemini": ("brain_final_4b", "brain_no_gemini_escalated"),
}

_MAX_FRESH_CATALYST_AGE_MIN = 240.0
_MAX_BLIND_HEADLINES = 8
_MAX_BLIND_MACRO_EVENTS = 6
_SIGMA_DIVISOR = 2.563103131
# ---------------------------------------------------------------------------
# Small numeric / IO helpers
# ---------------------------------------------------------------------------


def _f(value: Any, default: float = 0.0) -> float:
    """Best-effort finite float coercion."""

    try:
        result = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(result):
        return float(default)
    return result


def _opt_float(value: Any) -> float | None:
    """Finite float or ``None`` (for honest "no number" paths)."""

    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result):
        return None
    return result


def _clip(value: float, low: float, high: float) -> float:
    """Clamp ``value`` into ``[low, high]``."""

    return max(float(low), min(float(high), float(value)))


def _field(obj: Any, name: str, default: Any = None) -> Any:
    """Read ``name`` from a mapping or an object uniformly."""

    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _as_bool(value: Any) -> bool:
    """Tolerant boolean coercion for LLM JSON payloads."""

    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().lower()
    return text in ("1", "true", "yes", "y", "on")


def _deadband_for(horizon: str) -> float:
    """Canonical Abshodeh dead-band (bps) for one horizon."""

    band = EVAL_DEADBAND_BPS.get(ABSHODEH_SERIES) or {}
    return _f(band.get(str(horizon)), 15.0)


def _utc_date(epoch: int | float) -> str:
    """UTC calendar date of one epoch (``YYYY-MM-DD``)."""

    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%d")


def _write_json_atomic(path: Path | str, payload: Mapping[str, Any]) -> Path:
    """Atomic JSON publication (tmp file + ``os.replace``)."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, sort_keys=True, indent=2)
        handle.write("\n")
    os.replace(tmp, target)
    return target


def _open_readonly_sqlite(path: Path | str | None) -> sqlite3.Connection | None:
    """Read-only SQLite connection (``mode=ro`` -> ``immutable=1`` fallback)."""

    if path is None:
        return None
    candidate = Path(path)
    if not candidate.exists():
        return None
    for suffix in ("mode=ro", "immutable=1"):
        try:
            conn = sqlite3.connect(
                f"file:{candidate}?{suffix}", uri=True, timeout=10.0
            )
            conn.row_factory = sqlite3.Row
            return conn
        except sqlite3.Error:
            continue
    return None


def _scrub_error(text: Any, secrets: Sequence[str] = ()) -> str:
    """Error text that can never leak an API key (and stays compact)."""

    cleaned = " ".join(str(text or "").split())[:220]
    for secret in secrets:
        token = str(secret or "").strip()
        if len(token) >= 8 and token in cleaned:
            cleaned = cleaned.replace(token, "[REDACTED]")
    return cleaned


def _prior_map(priors: Mapping[str, Any], key: str) -> dict[str, float]:
    """One nested bps map from the resolved priors."""

    return {
        str(horizon): _f(value)
        for horizon, value in dict(priors.get(key) or {}).items()
    }


def resolve_brain_committee_priors(
    priors: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge caller overrides on top of the experimental structural priors."""

    resolved: dict[str, Any] = {}
    for key, value in BRAIN_COMMITTEE_DEFAULT_PRIORS.items():
        resolved[key] = dict(value) if isinstance(value, Mapping) else value
    for key, value in dict(priors or {}).items():
        base = resolved.get(str(key))
        if isinstance(base, Mapping) and isinstance(value, Mapping):
            merged = dict(base)
            merged.update(dict(value))
            resolved[str(key)] = merged
        else:
            resolved[str(key)] = value
    resolved["experimental_prior"] = True
    return resolved
# ---------------------------------------------------------------------------
# Isolated committee audit store (own SQLite file, fail-open everywhere)
# ---------------------------------------------------------------------------


_COMMITTEE_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS committee_rounds (
    tick_epoch INTEGER PRIMARY KEY,
    generated_utc TEXT,
    utc_date TEXT,
    committee_mode TEXT,
    escalated INTEGER DEFAULT 0,
    escalation_reasons_json TEXT,
    gemini_fallback_reason TEXT,
    origin_abshodeh_toman REAL,
    agent_status_json TEXT,
    trust_json TEXT,
    branches_json TEXT,
    catalyst_signature TEXT DEFAULT '',
    latency_ms INTEGER DEFAULT 0,
    error_text TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_committee_rounds_utc_date
    ON committee_rounds(utc_date);

CREATE TABLE IF NOT EXISTS committee_agent_calls (
    call_id INTEGER PRIMARY KEY AUTOINCREMENT,
    tick_epoch INTEGER NOT NULL,
    utc_date TEXT NOT NULL,
    agent_role TEXT NOT NULL,
    model_id TEXT NOT NULL,
    status TEXT NOT NULL,
    latency_ms INTEGER DEFAULT 0,
    prompt_tokens INTEGER DEFAULT 0,
    candidates_tokens INTEGER DEFAULT 0,
    thoughts_tokens INTEGER DEFAULT 0,
    est_cost_usd REAL DEFAULT 0.0,
    error_text TEXT DEFAULT '',
    response_json TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_committee_calls_role
    ON committee_agent_calls(agent_role, utc_date);

CREATE INDEX IF NOT EXISTS idx_committee_calls_tick
    ON committee_agent_calls(tick_epoch DESC);
"""


class BrainCommitteeStore:
    """Owned SQLite audit store for Phase 4B rounds and individual agent calls."""

    def __init__(self, db_path: Path | str = DEFAULT_BRAIN_COMMITTEE_DB) -> None:
        self.db_path = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(_COMMITTEE_SCHEMA_DDL)
            cols = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(committee_rounds)").fetchall()
            }
            if "catalyst_signature" not in cols:
                conn.execute(
                    "ALTER TABLE committee_rounds "
                    "ADD COLUMN catalyst_signature TEXT DEFAULT ''"
                )
            conn.commit()
        finally:
            conn.close()

    def count_calls_today(self, utc_date: str, agent_role: str) -> int:
        """Billed attempts for one role on one UTC date (fail-open ``0``)."""

        if not self.db_path.exists():
            return 0
        conn = _open_readonly_sqlite(self.db_path)
        if conn is None:
            return 0
        placeholders = ",".join("?" for _ in BILLED_CALL_STATUSES)
        try:
            row = conn.execute(
                f"""
                SELECT COUNT(*) AS calls FROM committee_agent_calls
                WHERE utc_date = ? AND agent_role = ?
                  AND status IN ({placeholders})
                """,
                (str(utc_date), str(agent_role), *BILLED_CALL_STATUSES),
            ).fetchone()
        except sqlite3.Error:
            return 0
        finally:
            conn.close()
        return int(row["calls"] or 0) if row is not None else 0

    def last_active_round_epoch(self) -> int | None:
        """Latest ``tick_epoch`` that actually ran an active committee round."""

        last_tick, _sig = self.last_active_round_info()
        return last_tick

    def last_active_round_info(self) -> tuple[int | None, str]:
        """Latest ``(tick_epoch, catalyst_signature)`` of an active round."""

        if not self.db_path.exists():
            return None, ""
        conn = _open_readonly_sqlite(self.db_path)
        if conn is None:
            return None, ""
        try:
            cols = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(committee_rounds)").fetchall()
            }
            if "catalyst_signature" in cols:
                row = conn.execute(
                    """
                    SELECT tick_epoch, catalyst_signature FROM committee_rounds
                    WHERE committee_mode = 'ACTIVE_COMMITTEE'
                    ORDER BY tick_epoch DESC
                    LIMIT 1
                    """
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT tick_epoch, '' AS catalyst_signature FROM committee_rounds
                    WHERE committee_mode = 'ACTIVE_COMMITTEE'
                    ORDER BY tick_epoch DESC
                    LIMIT 1
                    """
                ).fetchone()
        except sqlite3.Error:
            return None, ""
        finally:
            conn.close()
        if row is None:
            return None, ""
        last = _opt_float(row["tick_epoch"])
        if last is None:
            return None, ""
        return int(last), str(row["catalyst_signature"] or "")
    def record_agent_call(
        self,
        *,
        tick_epoch: int,
        agent_role: str,
        model_id: str,
        status: str,
        latency_ms: int = 0,
        prompt_tokens: int = 0,
        candidates_tokens: int = 0,
        thoughts_tokens: int = 0,
        est_cost_usd: float = 0.0,
        error_text: str = "",
        response_json: str = "",
    ) -> None:
        """Persist one agent attempt (fail-open)."""

        self.init_schema()
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO committee_agent_calls (
                    tick_epoch, utc_date, agent_role, model_id, status,
                    latency_ms, prompt_tokens, candidates_tokens, thoughts_tokens,
                    est_cost_usd, error_text, response_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(tick_epoch),
                    _utc_date(tick_epoch),
                    str(agent_role),
                    str(model_id),
                    str(status),
                    int(latency_ms),
                    int(prompt_tokens),
                    int(candidates_tokens),
                    int(thoughts_tokens),
                    round(float(est_cost_usd), 6),
                    str(error_text or "")[:400],
                    str(response_json or "")[:20000],
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def save_round(
        self,
        *,
        tick_epoch: int,
        committee_mode: str,
        escalated: bool,
        escalation_reasons: Sequence[str] = (),
        gemini_fallback_reason: str = "",
        origin_abshodeh_toman: float = 0.0,
        agent_status: Mapping[str, Any] | None = None,
        trust: Mapping[str, Any] | None = None,
        branches: Sequence[Mapping[str, Any]] = (),
        catalyst_signature: str = "",
        latency_ms: int = 0,
        error_text: str = "",
    ) -> None:
        """Upsert one committee round (fail-open)."""

        self.init_schema()
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO committee_rounds (
                    tick_epoch, generated_utc, utc_date, committee_mode, escalated,
                    escalation_reasons_json, gemini_fallback_reason,
                    origin_abshodeh_toman, agent_status_json, trust_json,
                    branches_json, catalyst_signature, latency_ms, error_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(tick_epoch),
                    epoch_to_utc_iso(tick_epoch) or utc_now_iso(),
                    _utc_date(tick_epoch),
                    str(committee_mode),
                    int(bool(escalated)),
                    json.dumps(list(escalation_reasons or []), ensure_ascii=False),
                    str(gemini_fallback_reason or ""),
                    float(origin_abshodeh_toman),
                    json.dumps(dict(agent_status or {}), ensure_ascii=False, default=str),
                    json.dumps(dict(trust or {}), ensure_ascii=False, default=str),
                    json.dumps(list(branches or []), ensure_ascii=False, default=str),
                    str(catalyst_signature or "")[:500],
                    int(latency_ms),
                    str(error_text or "")[:400],
                ),
            )
            conn.commit()
        finally:
            conn.close()


def _record_news_api_usage(
    news_db_path: Path | str | None,
    *,
    now_epoch: int,
    model_id: str,
    tokens: Mapping[str, Any],
    latency_ms: int,
    status: str,
    error_text: str,
) -> bool:
    """Fail-open ``news_api_usage`` bookkeeping (shared billing surface)."""

    if news_db_path is None:
        return False
    try:
        from core.market_intelligence.news_intel import NewsIntelStore

        NewsIntelStore(news_db_path).record_api_usage(
            now_epoch=int(now_epoch),
            cluster_count=1,
            prompt_tokens=int(_f(tokens.get("prompt_tokens"), 0.0)),
            candidates_tokens=int(_f(tokens.get("candidates_tokens"), 0.0)),
            thoughts_tokens=int(_f(tokens.get("thoughts_tokens"), 0.0)),
            latency_ms=int(latency_ms),
            status=str(status),
            error_text=str(error_text or "")[:200],
            model_id=str(model_id),
        )
        return True
    except (sqlite3.Error, OSError, ValueError, TypeError, ImportError):
        return False
# ---------------------------------------------------------------------------
# Strictly causal zero-floor rolling trust weights
# ---------------------------------------------------------------------------


def _trust_metrics(
    records: Mapping[tuple[int, str], Mapping[str, Mapping[str, Any]]],
    branch_id: str,
) -> dict[str, float]:
    """Matched MAE / Winkler80 / event-Brier for one branch (finite means)."""

    errors: list[float] = []
    winklers: list[float] = []
    briers: list[float] = []
    for key in records:
        row = records[key].get(branch_id)
        if row is None:
            continue
        err = _opt_float(row.get("native_err_bps"))
        if err is None:
            continue
        errors.append(abs(float(err)))
        winkler = _opt_float(row.get("native_winkler_80_bps"))
        if winkler is not None:
            winklers.append(float(winkler))
        brier = _opt_float(row.get("native_event_brier"))
        if brier is not None:
            briers.append(float(brier))
    return {
        "mae": statistics.fmean(errors) if errors else 0.0,
        "winkler": statistics.fmean(winklers) if winklers else 0.0,
        "brier": statistics.fmean(briers) if briers else 0.0,
        "samples": float(len(errors)),
    }


def _load_trust_records(
    eval_ledger_db_path: Path | str | None,
    *,
    origin_bar_epoch: int,
    window_ticks: int,
    pairs: Sequence[tuple[str, str]],
) -> tuple[dict[tuple[int, str], dict[str, dict[str, Any]]], dict[tuple[int, str], str]]:
    """Most recent causally settled matched rows (``settled_epoch <= origin``)."""

    empty: dict[tuple[int, str], dict[str, dict[str, Any]]] = {}
    branch_ids: list[str] = []
    for agent_branch, ref_branch in pairs:
        for branch in (str(agent_branch), str(ref_branch)):
            if branch not in branch_ids:
                branch_ids.append(branch)
    if eval_ledger_db_path is None or not branch_ids:
        return empty, {}
    conn = _open_readonly_sqlite(eval_ledger_db_path)
    if conn is None:
        return empty, {}
    placeholders = ",".join("?" for _ in branch_ids)
    try:
        rows = conn.execute(
            f"""
            SELECT s.tick_epoch, s.horizon, s.branch_id, s.native_err_bps,
                   s.native_winkler_80_bps, s.native_event_brier, s.tehran_date,
                   p.meta_json
            FROM eval_branch_scores s
            JOIN eval_branch_predictions p
              ON p.tick_epoch = s.tick_epoch
             AND p.horizon = s.horizon
             AND p.branch_id = s.branch_id
            WHERE s.branch_id IN ({placeholders})
              AND p.available = 1
              AND s.settled_epoch IS NOT NULL
              AND s.settled_epoch <= ?
            ORDER BY s.tick_epoch DESC, s.horizon ASC
            """,
            (*branch_ids, int(origin_bar_epoch)),
        ).fetchall()
    except sqlite3.Error:
        return empty, {}
    finally:
        conn.close()

    grouped: dict[tuple[int, str], dict[str, dict[str, Any]]] = {}
    days: dict[tuple[int, str], str] = {}
    # Forced zero-shift copy rows (hard safety lock / skipped committee round)
    # are NOT real agent predictions: they must never dilute the rolling window.
    filtered: list[tuple[tuple[int, str], sqlite3.Row, bool]] = []
    for row in rows:
        key = (int(_f(row["tick_epoch"])), str(row["horizon"]))
        meta: dict[str, Any] = {}
        raw_meta = row["meta_json"]
        if raw_meta:
            try:
                parsed = json.loads(raw_meta)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, Mapping):
                meta = dict(parsed)
        forced_copy = bool(meta.get("hard_safety_lock")) or bool(meta.get("skipped"))
        filtered.append((key, row, forced_copy))
    locked_keys = {key for key, _row, forced in filtered if forced}
    for key, row, _forced in filtered:
        if key in locked_keys:
            continue
        grouped.setdefault(key, {})[str(row["branch_id"])] = {
            "native_err_bps": row["native_err_bps"],
            "native_winkler_80_bps": row["native_winkler_80_bps"],
            "native_event_brier": row["native_event_brier"],
        }
        days[key] = str(row["tehran_date"] or "")

    # Select the most recent ``window_ticks`` matched pairs INDEPENDENTLY per
    # (agent_branch, ref_branch) pair so frequent routine Luna/Haiku ticks can
    # never starve Gemini's rarer escalated rolling calibration window.
    ordered_keys = sorted(grouped, key=lambda item: (item[0], item[1]), reverse=True)
    selected: dict[tuple[int, str], dict[str, dict[str, Any]]] = {}
    window = max(int(window_ticks), 1)
    pair_counts: dict[tuple[str, str], int] = {pair: 0 for pair in pairs}
    for key in ordered_keys:
        record = grouped[key]
        keep = False
        for pair in pairs:
            if pair_counts[pair] >= window:
                continue
            agent_branch, ref_branch = pair
            if agent_branch not in record or ref_branch not in record:
                continue
            if _opt_float(record[agent_branch]["native_err_bps"]) is None:
                continue
            if _opt_float(record[ref_branch]["native_err_bps"]) is None:
                continue
            pair_counts[pair] += 1
            keep = True
        if keep:
            selected[key] = record
        if all(count >= window for count in pair_counts.values()):
            break
    return selected, {key: days.get(key, "") for key in selected}
def compute_agent_trust_weights(
    eval_ledger_db_path: Path | str | None = DEFAULT_V3_EVAL_LEDGER_DB,
    *,
    origin_bar_epoch: int,
    priors: Mapping[str, Any] | None = None,
    active_agents: Sequence[str] = ("luna", "haiku", "gemini"),
) -> dict[str, Any]:
    """Zero-floor self-calibrating rolling trust weights for the active agents.

    Each agent is scored against its exact baseline over the latest
    ``trust_window_ticks`` causally settled matched predictions, using the
    composite proper-score gain ``0.45*MAE + 0.35*Winkler80 + 0.20*EventBrier``.
    The raw weight floors at **exactly ``0.0``** (never ``0.20``) and weights are
    only ever scaled *down* so a decayed committee genuinely loses authority.
    """

    resolved = resolve_brain_committee_priors(priors)
    agents = [
        str(agent) for agent in active_agents if str(agent) in _AGENT_REF_BRANCHES
    ]
    window = max(int(_f(resolved.get("trust_window_ticks"), 60)), 1)
    min_samples = max(int(_f(resolved.get("min_trust_samples"), 24)), 1)
    min_days = max(int(_f(resolved.get("min_trust_days"), 5)), 1)
    slope = _f(resolved.get("trust_gain_slope"), 1.5)
    cold_with_gemini = dict(resolved.get("cold_start_weights_with_gemini") or {})
    cold_no_gemini = dict(resolved.get("cold_start_weights_no_gemini") or {})

    records, key_days = _load_trust_records(
        eval_ledger_db_path,
        origin_bar_epoch=int(origin_bar_epoch),
        window_ticks=window,
        pairs=[_AGENT_REF_BRANCHES[agent] for agent in agents],
    )

    active_cold = cold_with_gemini if "gemini" in agents else cold_no_gemini
    agent_blocks: dict[str, dict[str, Any]] = {}
    any_calibrated = False
    for agent in agents:
        agent_branch, ref_branch = _AGENT_REF_BRANCHES[agent]
        pair_keys = [
            key
            for key in sorted(records, key=lambda item: (item[0], item[1]), reverse=True)
            if agent_branch in records[key]
            and ref_branch in records[key]
            and _opt_float(records[key][agent_branch]["native_err_bps"]) is not None
            and _opt_float(records[key][ref_branch]["native_err_bps"]) is not None
        ][:window]
        subset = {key: records[key] for key in pair_keys}
        samples = int(_trust_metrics(subset, agent_branch)["samples"])
        days = len({day for key, day in key_days.items() if key in subset and day})
        base = _f(
            active_cold.get(agent),
            _f(_AGENT_BASE_WEIGHTS.get(agent, 0.30), 0.30),
        )
        block: dict[str, Any] = {
            "base_weight": base,
            "matched_samples": samples,
            "distinct_days": days,
            "calibrated": False,
            "weight_zeroed": False,
            "raw_weight": base,
            "gain": 0.0,
            "mae_gain": 0.0,
            "winkler_gain": 0.0,
            "brier_gain": 0.0,
        }
        if samples >= min_samples and days >= min_days:
            agent_metrics = _trust_metrics(subset, agent_branch)
            ref_metrics = _trust_metrics(subset, ref_branch)
            mae_gain = (ref_metrics["mae"] - agent_metrics["mae"]) / max(
                ref_metrics["mae"], 5.0
            )
            winkler_gain = (ref_metrics["winkler"] - agent_metrics["winkler"]) / max(
                ref_metrics["winkler"], 20.0
            )
            brier_gain = (ref_metrics["brier"] - agent_metrics["brier"]) / max(
                ref_metrics["brier"], 0.10
            )
            composite = 0.45 * mae_gain + 0.35 * winkler_gain + 0.20 * brier_gain
            raw = _clip(base + slope * composite, 0.0, 1.0)
            block.update(
                {
                    "calibrated": True,
                    "raw_weight": float(raw),
                    "gain": float(composite),
                    "mae_gain": float(mae_gain),
                    "winkler_gain": float(winkler_gain),
                    "brier_gain": float(brier_gain),
                    "weight_zeroed": bool(raw <= 1e-9),
                    "mae_agent": float(agent_metrics["mae"]),
                    "mae_ref": float(ref_metrics["mae"]),
                    "winkler_agent": float(agent_metrics["winkler"]),
                    "winkler_ref": float(ref_metrics["winkler"]),
                    "brier_agent": float(agent_metrics["brier"]),
                    "brier_ref": float(ref_metrics["brier"]),
                }
            )
            any_calibrated = True
        agent_blocks[agent] = block

    base_payload: dict[str, Any] = {
        "active_agents": agents,
        "matched_samples": {
            agent: int(agent_blocks[agent]["matched_samples"]) for agent in agents
        },
        "distinct_days": {
            agent: int(agent_blocks[agent]["distinct_days"]) for agent in agents
        },
        "agents": agent_blocks,
        "window_ticks": window,
        "min_trust_samples": min_samples,
        "min_trust_days": min_days,
        "origin_bar_epoch": int(origin_bar_epoch),
        "experimental_prior": True,
    }

    if not any_calibrated:
        # Cold start: exact approved priors for the active subset.
        cold = cold_with_gemini if "gemini" in agents else cold_no_gemini
        weights = {agent: round(_f(cold.get(agent), 0.0), 6) for agent in agents}
        for agent in agents:
            agent_blocks[agent]["raw_weight"] = weights[agent]
            agent_blocks[agent]["weight"] = weights[agent]
        base_payload.update(
            {
                "trust_mode": "COLD_START_PRIOR",
                "weights": weights,
                "raw_weights": dict(weights),
                "sum_weights": round(sum(weights.values()), 6),
            }
        )
        return base_payload

    raw_weights = {
        agent: round(_f(agent_blocks[agent]["raw_weight"]), 6) for agent in agents
    }
    total = sum(raw_weights.values())
    if total > 1.0:
        # Scale DOWN proportionally so collective authority stays <= 1.0.
        weights = {
            agent: round(value / total, 6) for agent, value in raw_weights.items()
        }
    else:
        # NEVER re-normalise up: a decayed committee loses real authority.
        weights = dict(raw_weights)
    for agent in agents:
        agent_blocks[agent]["weight"] = weights[agent]
    base_payload.update(
        {
            "trust_mode": "CALIBRATED",
            "weights": weights,
            "raw_weights": raw_weights,
            "sum_weights": round(sum(weights.values()), 6),
        }
    )
    return base_payload
# ---------------------------------------------------------------------------
# Raw observed market / headline extraction (blind information wall inputs)
# ---------------------------------------------------------------------------


def _market_snapshot_of(layer1_snapshot: Any) -> Mapping[str, Any]:
    """The Layer-1 ``market_snapshot`` mapping (empty when absent)."""

    if not isinstance(layer1_snapshot, Mapping):
        return {}
    market = layer1_snapshot.get("market_snapshot")
    return market if isinstance(market, Mapping) else {}


def _deep_find(obj: Any, key: str, depth: int = 3) -> Any:
    """First non-``None`` value of ``key`` inside nested mappings/lists."""

    if depth < 0:
        return None
    if isinstance(obj, Mapping):
        if key in obj and obj.get(key) is not None:
            return obj.get(key)
        for value in obj.values():
            found = _deep_find(value, key, depth - 1)
            if found is not None:
                return found
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            found = _deep_find(value, key, depth - 1)
            if found is not None:
                return found
    return None


def _observed_market_state(
    layer1_snapshot: Any,
    brain_4a_synthesis: Any,
    bubble_synthesis: Any,
    signals: Any = None,
) -> dict[str, Any]:
    """Raw observed market state only (never a Phase 4A or desk forecast number)."""

    market = _market_snapshot_of(layer1_snapshot)
    bubble_horizons = _field(bubble_synthesis, "horizons")
    bubble_first = None
    if isinstance(bubble_horizons, Mapping):
        for horizon in POD_HORIZONS:
            candidate = bubble_horizons.get(horizon)
            if candidate is not None:
                bubble_first = candidate
                break
    origin_abshodeh = _opt_float(market.get("origin_abshodeh_toman"))
    if origin_abshodeh is None:
        origin_abshodeh = _opt_float(_field(brain_4a_synthesis, "origin_abshodeh_toman"))
    origin_herat = _opt_float(market.get("origin_herat_toman"))
    origin_xau = _opt_float(market.get("origin_xauusd"))
    bubble_bps = _opt_float(_field(bubble_first, "start_bubble_bps"))
    if bubble_bps is None:
        bubble_bps = _opt_float(market.get("start_bubble_bps"))
    if (
        bubble_bps is None
        and origin_abshodeh is not None
        and origin_xau is not None
        and origin_herat is not None
    ):
        computed_bubble = log_bubble_bps(origin_abshodeh, origin_xau, origin_herat)
        if computed_bubble is not None:
            bubble_bps = round(float(computed_bubble), 3)
    bubble_z = _opt_float(_field(bubble_first, "bubble_z_288"))
    if bubble_z is None:
        bubble_meta = _field(bubble_first, "meta")
        if isinstance(bubble_meta, Mapping):
            bubble_z = _opt_float(bubble_meta.get("bubble_z_288"))
    if bubble_z is None:
        bubble_z = _opt_float(_deep_find(bubble_synthesis, "bubble_z_288"))

    # Raw observed order-flow / USDT scalars ONLY (strictly never pred_bps/p50).
    offer_feat = _field(bubble_first, "offer_features")
    log_bs = (
        _opt_float(offer_feat.get("abshodeh_log_bs_1h"))
        if isinstance(offer_feat, Mapping)
        else _opt_float(_deep_find(bubble_first, "abshodeh_log_bs_1h"))
    )
    usdt_chg = _opt_float(_deep_find(bubble_first, "usdt_irt_chg_1h_bps"))
    usdt_close = _opt_float(_deep_find(bubble_first, "usdt_irt_close"))
    for signal in _signal_list(signals):
        pod = str(_field(signal, "pod_name", ""))
        evidence = _field(signal, "evidence")
        if not isinstance(evidence, Mapping):
            continue
        if pod == "offer_microstructure_pod" and log_bs is None:
            log_bs = _opt_float(evidence.get("abshodeh_log_bs_1h"))
        elif pod == "cross_asset_leadlag_pod":
            if usdt_chg is None:
                usdt_chg = _opt_float(
                    evidence.get("usdt_irt_chg_1h_bps")
                    if evidence.get("usdt_irt_chg_1h_bps") is not None
                    else evidence.get("usdt_irt_chg_60m_bps")
                )
            if usdt_close is None:
                usdt_close = _opt_float(evidence.get("usdt_irt_close"))
    return {
        "origin_abshodeh_toman": origin_abshodeh,
        "origin_herat_toman": origin_herat,
        "origin_xauusd": origin_xau,
        "observed_log_bubble_bps": bubble_bps,
        "bubble_z_288": bubble_z,
        "usdt_irt_chg_1h_bps": usdt_chg,
        "usdt_irt_close": usdt_close,
        "abshodeh_log_bs_1h": log_bs,
    }


def _venue_clock_states(
    brain_4a_synthesis: Any, clocks: Mapping[str, Any] | None = None
) -> dict[str, dict[str, str]]:
    """Per-horizon open/close clock states only (never a Phase 4A number)."""

    states: dict[str, dict[str, str]] = {}
    horizons = _field(brain_4a_synthesis, "horizons")
    for horizon in POD_HORIZONS:
        clock = (clocks or {}).get(horizon)
        verdict = horizons.get(horizon) if isinstance(horizons, Mapping) else None
        xau = str(_field(clock, "xau_state", "") or _field(verdict, "xau_market_state", ""))
        herat = str(
            _field(clock, "herat_state", "") or _field(verdict, "herat_market_state", "")
        )
        tehran = str(
            _field(clock, "tehran_state", "")
            or _field(verdict, "tehran_market_state", "")
        )
        states[str(horizon)] = {
            "xau": xau.upper() or "UNKNOWN",
            "herat": herat.upper() or "UNKNOWN",
            "tehran": tehran.upper() or "UNKNOWN",
        }
    return states


def _signal_list(signals: Any) -> list[Any]:
    """Normalise ``signals`` (sequence or ``{key: signal}`` mapping) to a list."""

    if signals is None:
        return []
    if isinstance(signals, Mapping):
        return list(signals.values())
    if isinstance(signals, (list, tuple)):
        return list(signals)
    return []
def _raw_headlines(
    signals: Any, now_epoch: int, limit: int = _MAX_BLIND_HEADLINES
) -> list[dict[str, Any]]:
    """Raw top news headlines (title/source/event_status/age_min/channel)."""

    news_pods = ("global_macro_news_pod", "iran_news_pod", "xau_cloud_news_pod")
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for signal in _signal_list(signals):
        pod = str(_field(signal, "pod_name", ""))
        if pod not in news_pods:
            continue
        evidence = _field(signal, "evidence") or {}
        if not isinstance(evidence, Mapping):
            continue
        for item in list(evidence.get("top_catalysts") or [])[:4]:
            if not isinstance(item, Mapping):
                continue
            title = str(item.get("title") or "").strip()
            if not title or title in seen:
                continue
            seen.add(title)
            rows.append(
                {
                    "title": title[:220],
                    "source": pod,
                    "event_status": str(item.get("event_status") or ""),
                    "age_min": _opt_float(item.get("age_min")),
                    "channel": str(item.get("action_ladder") or ""),
                }
            )
        for title_raw in list(evidence.get("top_headlines_fa") or [])[:3]:
            title = str(title_raw or "").strip()
            if not title or title in seen:
                continue
            seen.add(title)
            rows.append(
                {
                    "title": title[:220],
                    "source": pod,
                    "event_status": str(evidence.get("dominant_event_status") or ""),
                    "age_min": None,
                    "channel": str(evidence.get("dominant_ladder") or ""),
                }
            )

    def _age(row: Mapping[str, Any]) -> float:
        value = _opt_float(row.get("age_min"))
        return 1e9 if value is None else float(value)

    rows.sort(key=_age)
    return rows[: max(int(limit), 0)]


def _upcoming_macro_events(
    macro_calendar_ctx: Mapping[str, Any] | None, now_epoch: int
) -> list[dict[str, Any]]:
    """Upcoming macro event names only (no numbers that reveal a verdict)."""

    ctx = macro_calendar_ctx if isinstance(macro_calendar_ctx, Mapping) else {}
    raw_events: list[Any] = []
    for key in ("upcoming_macro_events", "spotlights", "red_tier1", "events"):
        candidate = ctx.get(key)
        if isinstance(candidate, (list, tuple)) and candidate:
            raw_events = list(candidate)
            break
    rows: list[dict[str, Any]] = []
    for item in raw_events[: _MAX_BLIND_MACRO_EVENTS]:
        if not isinstance(item, Mapping):
            continue
        title = str(
            item.get("title_fa") or item.get("title_en") or item.get("title") or ""
        ).strip()
        if not title:
            continue
        minutes = _opt_float(item.get("minutes_to_event"))
        if minutes is None:
            event_epoch = _opt_float(item.get("event_epoch"))
            if event_epoch is not None and event_epoch > 0:
                minutes = round((event_epoch - float(now_epoch)) / 60.0, 1)
        rows.append(
            {
                "title": title[:200],
                "country": str(item.get("country") or ""),
                "minutes_to_event": minutes,
            }
        )
    return rows


def _detect_model_overlap(signals: Any, extra: bool = False) -> bool:
    """Honest ``model_overlap_flag``: did ``claude-haiku-5.5`` touch this tick?

    True when the reserved ``xau_cloud_news_pod`` carries a Haiku second
    opinion, when any signal evidence names Haiku as a shadow challenger, or
    when the caller explicitly reports a same-tick shadow challenger.
    """

    if extra:
        return True
    for signal in _signal_list(signals):
        evidence = _field(signal, "evidence") or {}
        if not isinstance(evidence, Mapping):
            continue
        second = evidence.get("second_opinion")
        if isinstance(second, Mapping):
            model = str(second.get("model_id") or "").lower()
            if "haiku" in model:
                return True
        blob = json.dumps(
            {
                "second_opinion": second,
                "shadow_challenger": evidence.get("shadow_challenger"),
                "model_id": evidence.get("model_id"),
                "challenger_model": evidence.get("challenger_model"),
            },
            ensure_ascii=False,
            default=str,
        ).lower()
        if "haiku" in blob:
            return True
    return False


def _trap_flags(row: Mapping[str, Any] | None) -> list[str]:
    """Canonical trap flags only (unknown flags are dropped, never invented)."""

    if not isinstance(row, Mapping):
        return []
    raw = row.get("trap_flags")
    values: list[str] = []
    if isinstance(raw, str):
        values = [part.strip() for part in raw.replace(";", ",").split(",")]
    elif isinstance(raw, (list, tuple)):
        values = [str(item).strip() for item in raw]
    flags: list[str] = []
    for value in values:
        token = value.upper()
        if token in CANONICAL_TRAP_FLAGS and token not in flags:
            flags.append(token)
    return flags
# ---------------------------------------------------------------------------
# Structured prompt builders (blind wall first, then the committee rounds)
# ---------------------------------------------------------------------------

#: Sentinels that may NEVER appear in the Haiku Pass-1 blind payload.
_BLIND_FORBIDDEN_TOKENS: tuple[str, ...] = (
    "quant_core_4a",
    "p10_bps",
    "p50_bps",
    "p90_bps",
    "prob_up",
    "prob_down",
    "desk_xau",
    "desk_herat",
    "desk_bubble",
    "SCENARIO_A",
    "SCENARIO_B",
    "SCENARIO_C",
    "layer1_baseline",
    "luna",
)

_HAIKU_BLIND_SYSTEM_PROMPT = (
    "You are Claude Haiku 5.5 in TRUE BLIND MODE for the Tehran melted-gold\n"
    "(Abshodeh) market. You receive ONLY raw observed market state, raw news\n"
    "headlines and upcoming macro events. No quant model band, no desk verdict,\n"
    "no other agent opinion and no scenario target is available to you.\n"
    "Task: state your own bounded directional tilt for the Abshodeh price over\n"
    "30m / 60m / 240m, in basis points, using ONLY the payload below.\n"
    "Rules:\n"
    "- Never invent prices, levels, or headline facts that are not in the JSON.\n"
    "- shift_bps_<h> is your expected log-return tilt in bps, clamped to the\n"
    "  per-horizon cap_bps given in the payload.\n"
    "- 0 <= confidence <= 1; key_drivers_fa / invalidation_fa are concise Persian.\n"
    "- If the evidence is genuinely ambiguous, return 0.0 tilts and say so.\n"
    "- Optional factor attribution: target_factor (HERAT|XAU|BUBBLE|ABSHODEH),\n"
    "  factor_shifts_bps and evidence_tag name WHICH desk leg your tilt belongs\n"
    "  to, so the Bubble Desk can absorb a Herat/XAU shock path-by-path.\n"
    "Return exactly one JSON object and nothing else:\n"
    '{"shift_bps_30m":0.0,"shift_bps_60m":0.0,"shift_bps_240m":0.0,'
    '"confidence":0.0,"key_drivers_fa":"","invalidation_fa":""}'
)

_LUNA_SYSTEM_PROMPT = (
    "You are GPT-6 Luna, the catalyst & missed-link analyst of a 3-agent\n"
    "committee forecasting the Tehran melted-gold (Abshodeh) price. A pure\n"
    "quant structural core already published a joint Monte-Carlo distribution;\n"
    "your ONLY job is to propose a small bounded conditional tilt when a fresh\n"
    "catalyst or a cross-desk link (XAU/Herat/bubble) was not captured by the\n"
    "quant models. NEVER restate or override the quant band as a new forecast.\n"
    "Rules:\n"
    "- shift_bps_<h> is an incremental tilt in bps on top of quant_core_4a,\n"
    "  clamped to the cap_bps given per horizon.\n"
    "- Priced-in or already-realized news deserves 0.0, not a second tilt.\n"
    "- Optional factor attribution: target_factor (HERAT|XAU|BUBBLE|ABSHODEH),\n"
    "  factor_shifts_bps and evidence_tag name WHICH desk leg your tilt belongs\n"
    "  to, so the Bubble Desk absorbs a Herat/XAU shock path-by-path.\n"
    "- catalyst_seen=true only for a genuinely fresh, verifiable catalyst.\n"
    "- request_escalation=true only when a Gemini chief arbiter is truly needed.\n"
    "- Persian text keys stay concise and evidence-bound.\n"
    "Return exactly one JSON object and nothing else:\n"
    '{"shift_bps_30m":0.0,"shift_bps_60m":0.0,"shift_bps_240m":0.0,'
    '"confidence":0.0,"catalyst_seen":false,"catalyst_summary_fa":"",'
    '"request_escalation":false}'
)

_HAIKU_CRITIC_SYSTEM_PROMPT = (
    "You are Claude Haiku 5.5, the trap critic of a 3-agent committee. You now\n"
    "see the desk summaries, the quant_core_4a distribution, Luna's proposal and\n"
    "your own earlier blind read. Your job is to detect structural traps and\n"
    "propose a bounded DEFENSIVE tilt, never an aggressive one.\n"
    "Canonical trap flags (use these exact tokens only):\n"
    "HERAT_BUBBLE_ABSORPTION, PRICED_IN_HEADLINE, FAKEOUT_NO_USDT,\n"
    "OVERNIGHT_GAP_TRAP, DESK_DIVERGENCE_TRAP, THIN_BOOK_SPIKE,\n"
    "AUCTION_COMPRESSION_TRAP.\n"
    "Rules:\n"
    "- trap_risk_score in [0,1]; abstain_vote=true when the trap risk is high\n"
    "  enough that a committee tilt would be unsafe.\n"
    "- shift_bps_<h> is your bounded tilt, clamped to cap_bps per horizon.\n"
    "- Optional factor attribution: target_factor (HERAT|XAU|BUBBLE|ABSHODEH),\n"
    "  factor_shifts_bps and evidence_tag name WHICH desk leg your tilt belongs\n"
    "  to, so the Bubble Desk absorbs a Herat/XAU shock path-by-path.\n"
    "- critique_fa is a concise Persian explanation.\n"
    "Return exactly one JSON object and nothing else:\n"
    '{"trap_flags":[],"trap_risk_score":0.0,"abstain_vote":false,'
    '"shift_bps_30m":0.0,"shift_bps_60m":0.0,"shift_bps_240m":0.0,'
    '"critique_fa":""}'
)

_GEMINI_ARBITER_SYSTEM_PROMPT = (
    "You are Gemini 4, the chief arbiter of a 3-agent committee forecasting the\n"
    "Tehran melted-gold (Abshodeh) price. This call is expensive and rare: you\n"
    "only run on explicit deterministic escalation triggers.\n"
    "Your job: arbitrate between Luna and Haiku, resolve the escalated risk, and\n"
    "return ONE bounded committee tilt per horizon on top of quant_core_4a.\n"
    "Rules:\n"
    "- shift_bps_<h> is clamped to cap_bps per horizon; never exceed it.\n"
    "- Optional factor attribution: target_factor (HERAT|XAU|BUBBLE|ABSHODEH),\n"
    "  factor_shifts_bps and evidence_tag name WHICH desk leg your tilt belongs\n"
    "  to, so the Bubble Desk absorbs a Herat/XAU shock path-by-path.\n"
    "- abstain_override=true only when the safest answer is no committee tilt.\n"
    "- clear_trap_abstain=true only when Haiku voted abstain_vote=true AND you\n"
    "  verify from the evidence that the trap is a false alarm.\n"
    "- trust_preference is one of LUNA, HAIKU, BALANCED.\n"
    "- arbiter_summary_fa: at most two concise Persian sentences.\n"
    "Return exactly one JSON object and nothing else:\n"
    '{"shift_bps_30m":0.0,"shift_bps_60m":0.0,"shift_bps_240m":0.0,'
    '"abstain_override":false,"clear_trap_abstain":false,'
    '"trust_preference":"BALANCED","arbiter_summary_fa":""}'
)
def build_haiku_blind_prompt(
    layer1_snapshot: Any,
    signals: Any,
    macro_calendar_ctx: Mapping[str, Any] | None,
    brain_4a_synthesis: Any,
    bubble_synthesis: Any,
    *,
    priors: Mapping[str, Any] | None = None,
    clocks: Mapping[str, Any] | None = None,
    now_epoch: int | None = None,
) -> tuple[str, str, dict[str, Any]]:
    """Haiku Pass-1 blind prompt: raw observations only (information wall).

    The returned ``audit_meta`` proves the wall: it records the exact included
    key list and self-audits the serialised payload against every forbidden
    sentinel (``quant_core_4a`` numbers, desk verdicts, Luna, scenarios).
    """

    resolved = resolve_brain_committee_priors(priors)
    tick = int(
        now_epoch
        if now_epoch is not None
        else (_f(_field(layer1_snapshot, "tick_epoch"), _field(brain_4a_synthesis, "tick_epoch")))
    )
    market = _observed_market_state(
        layer1_snapshot, brain_4a_synthesis, bubble_synthesis, signals=signals
    )
    payload = {
        "as_of_utc": epoch_to_utc_iso(tick) or "",
        "observed_market": market,
        "venue_clock_states": _venue_clock_states(brain_4a_synthesis, clocks),
        "top_raw_headlines": _raw_headlines(signals, tick),
        "upcoming_macro_events": _upcoming_macro_events(macro_calendar_ctx, tick),
        "cap_bps": _prior_map(resolved, "horizon_cap_bps"),
    }
    user_content = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    lowered = user_content.lower()
    hits = [
        token
        for token in _BLIND_FORBIDDEN_TOKENS
        if token.lower() in lowered
    ]
    audit_meta: dict[str, Any] = {
        "blind_wall_verified": not hits,
        "forbidden_token_hits": hits,
        "included_keys": sorted(payload),
        "observed_market_keys": sorted(market),
        "headline_count": len(payload["top_raw_headlines"]),
        "macro_event_count": len(payload["upcoming_macro_events"]),
        "prompt_chars": len(user_content),
        "model_overlap_flag": _detect_model_overlap(signals),
    }
    return _HAIKU_BLIND_SYSTEM_PROMPT, user_content, audit_meta


def _quant_summary(brain_4a_synthesis: Any) -> dict[str, Any]:
    """Compact ``quant_core_4a`` numbers for the non-blind committee prompts."""

    summary: dict[str, Any] = {}
    horizons = _field(brain_4a_synthesis, "horizons")
    if not isinstance(horizons, Mapping):
        return summary
    for horizon in POD_HORIZONS:
        verdict = horizons.get(horizon)
        if verdict is None:
            continue
        branch = _field(verdict, "quant_branch")
        summary[str(horizon)] = {
            "fusion_mode": str(_field(verdict, "fusion_mode") or ""),
            "status": str(_field(verdict, "status") or ""),
            "decision_state": str(_field(branch, "decision_state") or ""),
            "abstain_reason": str(_field(branch, "abstain_reason") or ""),
            "p10_bps": _opt_float(_field(branch, "p10_bps")),
            "p50_bps": _opt_float(_field(branch, "p50_bps")),
            "p90_bps": _opt_float(_field(branch, "p90_bps")),
            "prob_up": _opt_float(_field(branch, "prob_up")),
            "prob_range": _opt_float(_field(branch, "prob_range")),
            "prob_down": _opt_float(_field(branch, "prob_down")),
            "desk_conflict_score": _f(_field(verdict, "desk_conflict_score")),
            "tehran_market_state": str(_field(verdict, "tehran_market_state") or ""),
            "xau_market_state": str(_field(verdict, "xau_market_state") or ""),
            "herat_market_state": str(_field(verdict, "herat_market_state") or ""),
        }
    return summary


def _desk_summary(synthesis: Any, branch_attr: str = "fused_branch") -> dict[str, Any]:
    """Compact desk verdict summary (bps band + decision only)."""

    summary: dict[str, Any] = {}
    horizons = _field(synthesis, "horizons")
    if not isinstance(horizons, Mapping):
        return summary
    for horizon in POD_HORIZONS:
        verdict = horizons.get(horizon)
        if verdict is None:
            continue
        branch = _field(verdict, branch_attr)
        summary[str(horizon)] = {
            "available": bool(_field(branch, "available", False)),
            "decision_state": str(_field(branch, "decision_state") or ""),
            "abstain_reason": str(_field(branch, "abstain_reason") or ""),
            "p10_bps": _opt_float(_field(branch, "p10_bps")),
            "p50_bps": _opt_float(_field(branch, "p50_bps")),
            "p90_bps": _opt_float(_field(branch, "p90_bps")),
            "fusion_mode": str(_field(verdict, "fusion_mode") or ""),
            "shield_mode": str(_field(verdict, "shield_mode") or ""),
        }
    return summary
def build_luna_prompt(
    layer1_snapshot: Any,
    signals: Any,
    macro_calendar_ctx: Mapping[str, Any] | None,
    brain_4a_synthesis: Any,
    xau_synthesis: Any = None,
    herat_synthesis: Any = None,
    bubble_synthesis: Any = None,
    *,
    priors: Mapping[str, Any] | None = None,
    now_epoch: int | None = None,
) -> tuple[str, str]:
    """GPT-6 Luna catalyst & missed-link prompt (bounded tilt proposal)."""

    resolved = resolve_brain_committee_priors(priors)
    tick = int(
        now_epoch
        if now_epoch is not None
        else _f(_field(brain_4a_synthesis, "tick_epoch"), 0.0)
    )
    ctx = macro_calendar_ctx if isinstance(macro_calendar_ctx, Mapping) else {}
    payload = {
        "as_of_utc": epoch_to_utc_iso(tick) or "",
        "origin_abshodeh_toman": _field(
            brain_4a_synthesis, "origin_abshodeh_toman"
        ),
        "quant_core_4a": _quant_summary(brain_4a_synthesis),
        "desk_xau_fused": _desk_summary(xau_synthesis),
        "desk_herat_fused": _desk_summary(herat_synthesis),
        "desk_bubble_offer_session": _desk_summary(
            bubble_synthesis, "offer_session_branch"
        ),
        "news_catalysts": _raw_headlines(signals, tick),
        "upcoming_macro_events": _upcoming_macro_events(ctx, tick),
        "equity_regime_tag": str(ctx.get("equity_regime_tag") or ""),
        "macro_shield_by_horizon": dict(ctx.get("shield_by_horizon") or {}),
        "cap_bps": _prior_map(resolved, "horizon_cap_bps"),
    }
    return _LUNA_SYSTEM_PROMPT, json.dumps(payload, ensure_ascii=False, sort_keys=True)


def build_haiku_critic_prompt(
    layer1_snapshot: Any,
    signals: Any,
    macro_calendar_ctx: Mapping[str, Any] | None,
    brain_4a_synthesis: Any,
    luna_result: Mapping[str, Any] | None,
    haiku_blind_result: Mapping[str, Any] | None,
    *,
    xau_synthesis: Any = None,
    herat_synthesis: Any = None,
    bubble_synthesis: Any = None,
    priors: Mapping[str, Any] | None = None,
    now_epoch: int | None = None,
) -> tuple[str, str]:
    """Haiku Pass-2 trap critic prompt (desk + quant + Luna + blind read)."""

    resolved = resolve_brain_committee_priors(priors)
    tick = int(
        now_epoch
        if now_epoch is not None
        else _f(_field(brain_4a_synthesis, "tick_epoch"), 0.0)
    )
    ctx = macro_calendar_ctx if isinstance(macro_calendar_ctx, Mapping) else {}
    payload = {
        "as_of_utc": epoch_to_utc_iso(tick) or "",
        "quant_core_4a": _quant_summary(brain_4a_synthesis),
        "desk_xau_fused": _desk_summary(xau_synthesis),
        "desk_herat_fused": _desk_summary(herat_synthesis),
        "desk_bubble_offer_session": _desk_summary(
            bubble_synthesis, "offer_session_branch"
        ),
        "luna_proposal": {
            "shift_bps_30m": _opt_float(_field(luna_result, "shift_bps_30m")),
            "shift_bps_60m": _opt_float(_field(luna_result, "shift_bps_60m")),
            "shift_bps_240m": _opt_float(_field(luna_result, "shift_bps_240m")),
            "catalyst_seen": bool(_field(luna_result, "catalyst_seen")),
            "catalyst_summary_fa": str(
                _field(luna_result, "catalyst_summary_fa") or ""
            )[:400],
        },
        "haiku_blind_read": {
            "shift_bps_30m": _opt_float(_field(haiku_blind_result, "shift_bps_30m")),
            "shift_bps_60m": _opt_float(_field(haiku_blind_result, "shift_bps_60m")),
            "shift_bps_240m": _opt_float(_field(haiku_blind_result, "shift_bps_240m")),
            "key_drivers_fa": str(_field(haiku_blind_result, "key_drivers_fa") or "")[
                :400
            ],
        },
        "news_catalysts": _raw_headlines(signals, tick),
        "upcoming_macro_events": _upcoming_macro_events(ctx, tick),
        "venue_clock_states": _venue_clock_states(brain_4a_synthesis),
        "canonical_trap_flags": list(CANONICAL_TRAP_FLAGS),
        "cap_bps": _prior_map(resolved, "horizon_cap_bps"),
    }
    return _HAIKU_CRITIC_SYSTEM_PROMPT, json.dumps(
        payload, ensure_ascii=False, sort_keys=True
    )


def build_gemini_arbiter_prompt(
    layer1_snapshot: Any,
    signals: Any,
    macro_calendar_ctx: Mapping[str, Any] | None,
    brain_4a_synthesis: Any,
    luna_result: Mapping[str, Any] | None,
    haiku_blind_result: Mapping[str, Any] | None,
    haiku_critic_result: Mapping[str, Any] | None,
    escalation_reasons: Sequence[str],
    trust: Mapping[str, Any] | None,
    *,
    xau_synthesis: Any = None,
    herat_synthesis: Any = None,
    bubble_synthesis: Any = None,
    priors: Mapping[str, Any] | None = None,
    now_epoch: int | None = None,
) -> tuple[str, str]:
    """Gemini 4 chief arbiter prompt (escalated rounds only)."""

    resolved = resolve_brain_committee_priors(priors)
    tick = int(
        now_epoch
        if now_epoch is not None
        else _f(_field(brain_4a_synthesis, "tick_epoch"), 0.0)
    )
    ctx = macro_calendar_ctx if isinstance(macro_calendar_ctx, Mapping) else {}
    payload = {
        "as_of_utc": epoch_to_utc_iso(tick) or "",
        "escalation_reasons": list(escalation_reasons or []),
        "quant_core_4a": _quant_summary(brain_4a_synthesis),
        "desk_xau_fused": _desk_summary(xau_synthesis),
        "desk_herat_fused": _desk_summary(herat_synthesis),
        "desk_bubble_offer_session": _desk_summary(
            bubble_synthesis, "offer_session_branch"
        ),
        "luna_proposal": dict(luna_result or {}),
        "haiku_blind_read": dict(haiku_blind_result or {}),
        "haiku_trap_critic": dict(haiku_critic_result or {}),
        "trust_weights": dict((trust or {}).get("weights") or {}),
        "news_catalysts": _raw_headlines(signals, tick),
        "upcoming_macro_events": _upcoming_macro_events(ctx, tick),
        "cap_bps": _prior_map(resolved, "horizon_cap_bps"),
    }
    return _GEMINI_ARBITER_SYSTEM_PROMPT, json.dumps(
        payload, ensure_ascii=False, sort_keys=True
    )
# ---------------------------------------------------------------------------
# Agent call plumbing (injectable, fail-open, zero key leakage)
# ---------------------------------------------------------------------------


@dataclass
class AgentCall:
    """One fail-open agent attempt (audit row + parsed payload)."""

    role: str
    model_id: str
    status: str = "OK"
    payload: dict[str, Any] | None = None
    tokens: dict[str, Any] = field(default_factory=dict)
    latency_ms: int = 0
    est_cost_usd: float = 0.0
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": str(self.role),
            "model_id": str(self.model_id),
            "status": str(self.status),
            "latency_ms": int(self.latency_ms),
            "est_cost_usd": round(float(self.est_cost_usd), 6),
            "prompt_tokens": int(_f(self.tokens.get("prompt_tokens"), 0.0)),
            "candidates_tokens": int(_f(self.tokens.get("candidates_tokens"), 0.0)),
            "thoughts_tokens": int(_f(self.tokens.get("thoughts_tokens"), 0.0)),
            "error": str(self.error or "")[:220],
        }


def _payload_shift(payload: Mapping[str, Any] | None, horizon: str) -> float:
    """Raw ``shift_bps_<horizon>`` from one payload (0.0 when absent)."""

    if not isinstance(payload, Mapping):
        return 0.0
    value = payload.get(f"shift_bps_{horizon}")
    if value is None:
        for container_key in ("per_horizon", "horizons"):
            nested = payload.get(container_key)
            if isinstance(nested, Mapping):
                block = nested.get(str(horizon))
                if isinstance(block, Mapping):
                    value = block.get("shift_bps")
                    if value is not None:
                        break
    return _f(value)


def _agent_shifts(
    payload: Mapping[str, Any] | None, priors: Mapping[str, Any]
) -> dict[str, float]:
    """Per-horizon shifts clamped to the INDIVIDUAL cap (never stacked)."""

    caps = _prior_map(priors, "horizon_cap_bps")
    shifts: dict[str, float] = {}
    for horizon in POD_HORIZONS:
        cap = abs(caps.get(horizon, 0.0))
        shifts[horizon] = _clip(_payload_shift(payload, horizon), -cap, cap)
    return shifts


#: Factor channels the LLM may target explicitly (backward-compatible opt-in).
FACTOR_TARGETS: tuple[str, ...] = ("XAU", "HERAT", "BUBBLE", "ABSHODEH")


def _horizon_block(payload: Mapping[str, Any] | None, horizon: str) -> dict[str, Any]:
    """The nested ``per_horizon``/``horizons`` block for one horizon (or ``{}``)."""

    if not isinstance(payload, Mapping):
        return {}
    for container_key in ("per_horizon", "horizons"):
        nested = payload.get(container_key)
        if isinstance(nested, Mapping):
            block = nested.get(str(horizon))
            if isinstance(block, Mapping):
                return dict(block)
    return {}


def _coerce_factor_shifts(raw: Any) -> dict[str, float]:
    """``{FACTOR: bps}`` mapping -> a clean canonical factor shift map."""

    shifts: dict[str, float] = {}
    if isinstance(raw, Mapping):
        for factor, value in raw.items():
            key = str(factor or "").strip().upper()
            if key in FACTOR_TARGETS:
                shifts[key] = _f(value)
    return shifts


def _agent_factor_shifts(
    payload: Mapping[str, Any] | None, resolved: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """Opt-in per-horizon factor-channel plans from one agent payload.

    Completely backward compatible: when the payload names neither
    ``target_factor`` nor ``factor_shifts_bps`` this returns ``{}`` and every
    caller keeps the exact flat ``recompute_distribution_from_shifted_paths``
    behaviour. When it does, the plan carries ``target_factor``,
    ``factor_shifts_bps`` (clamped here to the individual horizon cap) plus the
    optional ``evidence_tag`` / ``already_priced_bps`` / ``invalidation_fa``
    audit fields.
    """

    caps = _prior_map(resolved, "horizon_cap_bps")
    plans: dict[str, dict[str, Any]] = {}
    if not isinstance(payload, Mapping):
        return plans
    for horizon in POD_HORIZONS:
        cap = abs(caps.get(horizon, 0.0))
        sources: list[Mapping[str, Any]] = []
        if any(
            key in payload
            for key in ("target_factor", "factor_shifts_bps", "evidence_tag")
        ):
            sources.append(payload)
        block = _horizon_block(payload, horizon)
        if block:
            sources.append(block)
        factor_shifts: dict[str, float] = {}
        target_factor = ""
        evidence_tag = ""
        already_priced = 0.0
        invalidation_fa = ""
        for source in sources:
            factor = str(source.get("target_factor") or "").strip().upper()
            if factor in FACTOR_TARGETS and not target_factor:
                target_factor = factor
            shifts = _coerce_factor_shifts(source.get("factor_shifts_bps"))
            if not shifts and source.get("factor_shifts_bps") is not None:
                # A bare scalar is attributed to the declared target factor.
                scalar = _opt_float(source.get("factor_shifts_bps"))
                if scalar is not None and factor in FACTOR_TARGETS:
                    shifts = {factor: scalar}
            for factor_key, value in shifts.items():
                factor_shifts[factor_key] = factor_shifts.get(factor_key, 0.0) + value
            evidence_tag = evidence_tag or str(source.get("evidence_tag") or "")[:120]
            invalidation_fa = invalidation_fa or str(
                source.get("invalidation_fa") or ""
            )[:200]
            priced = _opt_float(source.get("already_priced_bps"))
            if priced is not None:
                already_priced += float(priced)
        if not factor_shifts and not target_factor:
            continue
        if not factor_shifts:
            factor_shifts = {target_factor: _payload_shift(payload, horizon)}
        factor_shifts = {
            key: _clip(value, -cap, cap) for key, value in factor_shifts.items()
        }
        plans[horizon] = {
            "target_factor": target_factor,
            "factor_shifts_bps": factor_shifts,
            "evidence_tag": evidence_tag,
            "already_priced_bps": round(float(already_priced), 6),
            "invalidation_fa": invalidation_fa,
        }
    return plans


def _combine_factor_plans(
    entries: Sequence[tuple[Mapping[str, Any] | None, float]],
) -> dict[str, Any] | None:
    """Weighted union of several agent plans (aggregate-branch attribution)."""

    combined: dict[str, float] = {}
    target_mass: dict[str, float] = {}
    evidence_tag = ""
    invalidation_fa = ""
    already_priced = 0.0
    for plan, weight in entries:
        if not isinstance(plan, Mapping):
            continue
        mass = float(weight)
        if mass <= 0.0:
            continue
        for factor, value in dict(plan.get("factor_shifts_bps") or {}).items():
            key = str(factor).upper()
            if key in FACTOR_TARGETS:
                combined[key] = combined.get(key, 0.0) + mass * _f(value)
        factor = str(plan.get("target_factor") or "").upper()
        if factor in FACTOR_TARGETS:
            target_mass[factor] = target_mass.get(factor, 0.0) + mass
        evidence_tag = evidence_tag or str(plan.get("evidence_tag") or "")
        invalidation_fa = invalidation_fa or str(plan.get("invalidation_fa") or "")
        already_priced += mass * _f(plan.get("already_priced_bps"))
    if not combined:
        return None
    target_factor = (
        max(target_mass, key=lambda item: target_mass[item]) if target_mass else ""
    )
    return {
        "target_factor": target_factor,
        "factor_shifts_bps": combined,
        "evidence_tag": evidence_tag,
        "already_priced_bps": round(float(already_priced), 6),
        "invalidation_fa": invalidation_fa,
    }


def _classify_call_status(error: Any) -> str:
    """Map one router error string onto an auditable call status."""

    text = str(error or "").strip()
    if not text:
        return "OK"
    lowered = text.lower()
    if lowered == "missing_api_key":
        return "SKIPPED_NO_API_KEY"
    if "json" in lowered:
        return "INVALID_JSON"
    if "timeout" in lowered or "timed out" in lowered:
        return "TIMEOUT"
    if lowered.startswith("http_"):
        return "HTTP_ERROR"
    return "ERROR"


def _invoke_caller(runner: Any, kwargs: Mapping[str, Any]) -> Any:
    """Call an injected router function (tolerating narrower signatures)."""

    try:
        return runner(**dict(kwargs))
    except TypeError:
        minimal = {
            key: kwargs[key]
            for key in ("system_prompt", "user_content", "api_key", "model_id")
            if key in kwargs
        }
        return runner(**minimal)


def _cost_usd(model_id: str, tokens: Mapping[str, Any]) -> float:
    """Billed cost when the router reports it, else the pricing estimate."""

    billed = _opt_float(tokens.get("billed_cost_usd"))
    if billed is not None:
        return float(billed)
    return estimate_call_cost_usd(
        model_id,
        prompt_tokens=int(_f(tokens.get("prompt_tokens"), 0.0)),
        candidates_tokens=int(_f(tokens.get("candidates_tokens"), 0.0)),
        thoughts_tokens=int(_f(tokens.get("thoughts_tokens"), 0.0)),
    )
def _call_openrouter_agent(
    role: str,
    *,
    system_prompt: str,
    user_content: str,
    caller: Any,
    api_key: str,
    timeout_sec: int,
    max_tokens: int,
    reasoning_effort: str | None = "low",
    now_epoch: int,
    news_db_path: Path | str | None,
    secrets: Sequence[str] = (),
) -> AgentCall:
    """One OpenRouter agent call (Luna / Haiku) recorded fail-open."""

    model_id = AGENT_MODEL_IDS.get(role, OPENROUTER_GPT_LUNA_MODEL_ID)
    if not str(api_key or "").strip() and caller is None:
        return AgentCall(role=role, model_id=model_id, status="SKIPPED_NO_API_KEY")
    runner = caller or call_openrouter_json
    started = time.monotonic()
    call_kwargs: dict[str, Any] = {
        "system_prompt": str(system_prompt),
        "user_content": str(user_content),
        "api_key": str(api_key or ""),
        "model_id": model_id,
        "temperature": 0.15,
        "max_tokens": int(max_tokens),
        "timeout_sec": int(timeout_sec),
    }
    if reasoning_effort:
        call_kwargs["reasoning_effort"] = str(reasoning_effort)
    try:
        decoded, tokens, error = _invoke_caller(runner, call_kwargs)
    except Exception as exc:  # noqa: BLE001 - an agent must never break a tick
        latency_ms = int((time.monotonic() - started) * 1000)
        message = _scrub_error(f"{type(exc).__name__}: {exc}", secrets)
        _record_news_api_usage(
            news_db_path,
            now_epoch=now_epoch,
            model_id=model_id,
            tokens={},
            latency_ms=latency_ms,
            status="ERROR",
            error_text=message,
        )
        return AgentCall(
            role=role,
            model_id=model_id,
            status="ERROR",
            latency_ms=latency_ms,
            error=message,
        )
    latency_ms = int((time.monotonic() - started) * 1000)
    token_map = dict(tokens) if isinstance(tokens, Mapping) else {}
    error_text = _scrub_error(error, secrets)
    payload = dict(decoded) if isinstance(decoded, Mapping) else None
    if payload is not None:
        status = "OK"
    elif error_text:
        status = _classify_call_status(error_text)
    else:
        status = "INVALID_JSON"
    cost = _cost_usd(model_id, token_map)
    _record_news_api_usage(
        news_db_path,
        now_epoch=now_epoch,
        model_id=model_id,
        tokens=token_map,
        latency_ms=latency_ms,
        status=status,
        error_text=error_text,
    )
    return AgentCall(
        role=role,
        model_id=model_id,
        status=status,
        payload=payload,
        tokens=token_map,
        latency_ms=latency_ms,
        est_cost_usd=cost,
        error=error_text,
    )


def _call_gemini_agent(
    *,
    system_prompt: str,
    user_content: str,
    caller: Any,
    api_key: str,
    timeout_sec: int,
    max_output_tokens: int,
    thinking_level: str,
    now_epoch: int,
    news_db_path: Path | str | None,
    secrets: Sequence[str] = (),
) -> AgentCall:
    """One Gemini chief-arbiter call recorded fail-open."""

    role = "gemini_arbiter"
    model_id = GEMINI_HYDROGEN_MODEL_ID
    if not str(api_key or "").strip() and caller is None:
        return AgentCall(role=role, model_id=model_id, status="SKIPPED_NO_API_KEY")
    runner = caller or call_gemini_json
    started = time.monotonic()
    try:
        decoded, tokens, error = _invoke_caller(
            runner,
            {
                "system_prompt": str(system_prompt),
                "user_content": str(user_content),
                "api_key": str(api_key or ""),
                "model_id": model_id,
                "temperature": 0.15,
                "max_output_tokens": int(max_output_tokens),
                "thinking_level": str(thinking_level),
                "timeout_sec": int(timeout_sec),
            },
        )
    except Exception as exc:  # noqa: BLE001 - the arbiter never breaks a tick
        latency_ms = int((time.monotonic() - started) * 1000)
        message = _scrub_error(f"{type(exc).__name__}: {exc}", secrets)
        _record_news_api_usage(
            news_db_path,
            now_epoch=now_epoch,
            model_id=model_id,
            tokens={},
            latency_ms=latency_ms,
            status="ERROR",
            error_text=message,
        )
        return AgentCall(
            role=role,
            model_id=model_id,
            status="ERROR",
            latency_ms=latency_ms,
            error=message,
        )
    latency_ms = int((time.monotonic() - started) * 1000)
    token_map = dict(tokens) if isinstance(tokens, Mapping) else {}
    error_text = _scrub_error(error, secrets)
    payload = dict(decoded) if isinstance(decoded, Mapping) else None
    if payload is not None:
        status = "OK"
    elif error_text:
        status = _classify_call_status(error_text)
    else:
        status = "INVALID_JSON"
    cost = _cost_usd(model_id, token_map)
    _record_news_api_usage(
        news_db_path,
        now_epoch=now_epoch,
        model_id=model_id,
        tokens=token_map,
        latency_ms=latency_ms,
        status=status,
        error_text=error_text,
    )
    return AgentCall(
        role=role,
        model_id=model_id,
        status=status,
        payload=payload,
        tokens=token_map,
        latency_ms=latency_ms,
        est_cost_usd=cost,
        error=error_text,
    )
# ---------------------------------------------------------------------------
# Deterministic escalation triggers (the only gateway to the Gemini arbiter)
# ---------------------------------------------------------------------------


def _active_horizons(brain_4a_synthesis: Any) -> list[str]:
    """Horizons the committee may actually tilt (never a hard-locked one)."""

    horizons = _field(brain_4a_synthesis, "horizons")
    active: list[str] = []
    if not isinstance(horizons, Mapping):
        return active
    for horizon in POD_HORIZONS:
        verdict = horizons.get(horizon)
        if verdict is None:
            continue
        mode = str(_field(verdict, "fusion_mode", "") or "").upper()
        if mode in ACTIVE_FUSION_MODES:
            active.append(horizon)
    return active


def _news_catalyst_rows(signals: Any) -> list[dict[str, Any]]:
    """Flatten raw news catalyst rows from the advisory news pods."""

    news_pods = ("global_macro_news_pod", "iran_news_pod", "xau_cloud_news_pod")
    rows: list[dict[str, Any]] = []
    for signal in _signal_list(signals):
        pod = str(_field(signal, "pod_name", ""))
        if pod not in news_pods:
            continue
        evidence = _field(signal, "evidence") or {}
        if not isinstance(evidence, Mapping):
            continue
        for item in evidence.get("top_catalysts") or []:
            if isinstance(item, Mapping):
                rows.append(dict(item))
    return rows


def _is_fresh_hard_catalyst(item: Mapping[str, Any]) -> bool:
    """A fresh, non-denied, non-priced-in-flat ``L3_POLICY_ACTION`` / ``L4_KINETIC_CLOSURE``."""

    ladder = str(item.get("action_ladder") or "").upper()
    if ladder not in ("L3_POLICY_ACTION", "L4_KINETIC_CLOSURE"):
        return False
    status = str(item.get("event_status") or "").upper()
    if status in ("DENIED", "CANCELLED", "RUMOR", "SPECULATION", "UNVERIFIED"):
        return False
    tape_status = str(item.get("tape_status") or "").upper()
    if tape_status in ("TAPE_PRICED_IN_FLAT", "TAPE_REVERSED"):
        return False
    age = _opt_float(item.get("age_min"))
    if age is not None and age > _MAX_FRESH_CATALYST_AGE_MIN:
        return False
    return True


def _hard_catalyst_signature(
    signals: Any, macro_calendar_ctx: Mapping[str, Any] | None = None
) -> str:
    """Deterministic fingerprint of active L3/L4 catalysts for cooldown dedup."""

    tokens: list[str] = []
    for item in _news_catalyst_rows(signals):
        if not _is_fresh_hard_catalyst(item):
            continue
        ident = str(item.get("cluster_id") or "").strip() or str(
            item.get("title") or ""
        ).strip().lower()[:80]
        if ident and ident not in tokens:
            tokens.append(ident)
    if not tokens:
        for signal in _signal_list(signals):
            pod = str(_field(signal, "pod_name", ""))
            if pod not in ("global_macro_news_pod", "iran_news_pod", "xau_cloud_news_pod"):
                continue
            evidence = _field(signal, "evidence") or {}
            if not isinstance(evidence, Mapping):
                continue
            if evidence.get("top_catalysts"):
                # Concrete catalysts were inspected above (e.g. all priced-in flat).
                continue
            ladder = str(evidence.get("dominant_ladder") or "").upper()
            if ladder in ("L3_POLICY_ACTION", "L4_KINETIC_CLOSURE") and int(
                _f(evidence.get("high_impact_count"), 0.0)
            ) > 0:
                title = str(evidence.get("high_top_title_fa") or ladder).strip().lower()[:80]
                token = f"{pod}:{title}"
                if token not in tokens:
                    tokens.append(token)
    ctx = macro_calendar_ctx if isinstance(macro_calendar_ctx, Mapping) else {}
    if bool(ctx.get("fresh_catalyst")):
        ev = str(ctx.get("active_event_cluster_key") or "fresh_macro").strip().lower()[:80]
        if ev not in tokens:
            tokens.append(ev)
    tokens.sort()
    return "|".join(tokens)[:500]


def _has_fresh_l3_l4_catalyst(
    signals: Any, macro_calendar_ctx: Mapping[str, Any] | None = None
) -> bool:
    """True when a fresh non-priced-in L3/L4 catalyst (or sniper actual) is active.

    Does NOT fire on routine ``any_spanning_red`` (a scheduled macro release
    hours away is already handled by the Phase 0B calendar shield, and must
    never bypass cooldown or burn Gemini's daily cap hours before release).
    """

    return bool(_hard_catalyst_signature(signals, macro_calendar_ctx))
def evaluate_escalation_triggers(
    brain_4a_synthesis: Any,
    signals: Any,
    macro_calendar_ctx: Mapping[str, Any] | None,
    luna_result: Mapping[str, Any] | None,
    haiku_blind_result: Mapping[str, Any] | None,
    haiku_critic_result: Mapping[str, Any] | None,
    priors: Mapping[str, Any] | None = None,
) -> tuple[bool, list[str]]:
    """All six deterministic escalation rules over active horizons only."""

    resolved = resolve_brain_committee_priors(priors)
    active = _active_horizons(brain_4a_synthesis)
    reasons: list[str] = []
    if not active:
        return False, reasons

    horizons = _field(brain_4a_synthesis, "horizons")
    conflict_threshold = _f(resolved.get("escalation_conflict_threshold"), 0.55)
    trap_threshold = _f(resolved.get("escalation_trap_threshold"), 0.65)
    diff_map = _prior_map(resolved, "escalation_agent_diff_bps")
    vol_map = _prior_map(resolved, "escalation_high_vol_spread_bps")

    if _has_fresh_l3_l4_catalyst(signals, macro_calendar_ctx):
        reasons.append("L3_OR_L4_CATALYST")

    high_conflict = any(
        _f(_field(horizons.get(horizon), "desk_conflict_score")) >= conflict_threshold
        for horizon in active
    )
    if high_conflict:
        reasons.append("HIGH_DESK_CONFLICT")

    trap_risk = _f(_field(haiku_critic_result, "trap_risk_score"))
    if trap_risk >= trap_threshold or _as_bool(_field(haiku_critic_result, "abstain_vote")):
        reasons.append("HIGH_TRAP_RISK")

    disagreement = False
    for horizon in active:
        luna_shift = _payload_shift(luna_result, horizon)
        haiku_payload = (
            haiku_critic_result
            if isinstance(haiku_critic_result, Mapping)
            and any(
                horizon_key in haiku_critic_result
                for horizon_key in (
                    "shift_bps_30m",
                    "shift_bps_60m",
                    "shift_bps_240m",
                    "per_horizon",
                    "horizons",
                )
            )
            else haiku_blind_result
        )
        haiku_shift = _payload_shift(haiku_payload, horizon)
        threshold = _f(diff_map.get(horizon), 18.0)
        opposing = (
            luna_shift * haiku_shift < 0.0
            and abs(luna_shift) >= 6.0
            and abs(haiku_shift) >= 6.0
        )
        if abs(luna_shift - haiku_shift) >= threshold or opposing:
            disagreement = True
            break
    if disagreement:
        reasons.append("AGENT_DISAGREEMENT")

    high_vol = False
    ctx = macro_calendar_ctx if isinstance(macro_calendar_ctx, Mapping) else {}
    equity_tag = str(ctx.get("equity_regime_tag") or "").upper()
    tehran_open_any = any(
        str(_field(horizons.get(horizon), "tehran_market_state", "") or "").upper()
        == "OPEN"
        for horizon in active
    )
    if tehran_open_any and equity_tag in ("TECH_SHOCK_WATCH", "RISK_OFF_LIQUIDATION"):
        high_vol = True
    # The spread loop is a *Tehran-active* volatility trigger only: a pre-open
    # (REOPENS_MID_HORIZON) wide reopen-gap band must never escalate Gemini.
    if tehran_open_any:
        for horizon in active:
            if high_vol:
                break
            if (
                str(_field(horizons.get(horizon), "tehran_market_state", "") or "").upper()
                != "OPEN"
            ):
                continue
            branch = _field(horizons.get(horizon), "quant_branch")
            p10 = _opt_float(_field(branch, "p10_bps"))
            p90 = _opt_float(_field(branch, "p90_bps"))
            if p10 is None or p90 is None:
                continue
            if (float(p90) - float(p10)) >= _f(vol_map.get(horizon), 95.0):
                high_vol = True
                break
    if high_vol:
        reasons.append("HIGH_VOL_TEHRAN_ACTIVE")

    if _as_bool(_field(luna_result, "request_escalation")) or _as_bool(
        _field(luna_result, "escalation_recommended")
    ):
        reasons.append("LUNA_REQUESTED_ESCALATION")

    ordered = [reason for reason in ESCALATION_TRIGGERS if reason in reasons]
    return bool(ordered), ordered


def _haiku_abstains(
    critic_result: Mapping[str, Any] | None, priors: Mapping[str, Any]
) -> bool:
    """Haiku Pass-2 abstention authority (explicit vote or extreme trap risk)."""

    if not isinstance(critic_result, Mapping):
        return False
    vote = _as_bool(critic_result.get("abstain_vote"))
    risk = _f(critic_result.get("trap_risk_score"))
    threshold = _f(priors.get("haiku_abstain_trap_threshold"), 0.70)
    return bool(vote and risk >= threshold) or risk >= 0.90
# ---------------------------------------------------------------------------
# Deterministic shift application (Phase 4A guardrails stay in charge)
# ---------------------------------------------------------------------------


def _directional_decision(
    *,
    prob_up: float,
    prob_range: float,
    prob_down: float,
    p50_bps: float,
    deadband_bps: float,
    desk_conflict_score: float,
    priors: Mapping[str, Any],
) -> tuple[str, str, str]:
    """``(decision_state, brain_decision_regime, abstain_reason)`` (Phase 4A)."""

    threshold = _f(priors.get("call_prob_threshold"), 0.45)
    margin = _f(priors.get("call_margin_min"), 0.08)
    flat_threshold = _f(priors.get("flat_conviction_prob_threshold"), 0.50)
    flat_conflict = _f(priors.get("flat_max_desk_conflict"), 0.45)
    if (
        prob_up >= max(prob_range, prob_down)
        and prob_up >= threshold
        and (prob_up - prob_down) >= margin
    ):
        return "CALL_UP", "BRAIN_DIRECTIONAL_CALL", ""
    if (
        prob_down >= max(prob_up, prob_range)
        and prob_down >= threshold
        and (prob_down - prob_up) >= margin
    ):
        return "CALL_DOWN", "BRAIN_DIRECTIONAL_CALL", ""
    if (
        prob_range >= flat_threshold
        and abs(p50_bps) <= abs(deadband_bps)
        and desk_conflict_score <= flat_conflict
    ):
        return "CALL_RANGE", "BRAIN_FLAT_CONVICTION", ""
    if desk_conflict_score > flat_conflict:
        return "ABSTAIN", "BRAIN_ABSTAIN", "HIGH_DESK_CONFLICT"
    return "ABSTAIN", "BRAIN_ABSTAIN", "NO_DIRECTIONAL_EDGE"


def _committee_branch(
    branch_id: str,
    horizon: str,
    *,
    available: bool,
    p10: float | None = None,
    p50: float | None = None,
    p90: float | None = None,
    prob_up: float | None = None,
    prob_range: float | None = None,
    prob_down: float | None = None,
    confidence: float | None = None,
    decision_state: str = "ABSTAIN",
    abstain_reason: str = "",
    meta: Mapping[str, Any] | None = None,
) -> BranchPrediction:
    """One Phase 4B committee branch prediction (Abshodeh native)."""

    return BranchPrediction(
        branch_id=str(branch_id),
        horizon=str(horizon),
        desk_group="BRAIN",
        native_asset=ABSHODEH_SERIES,
        available=bool(available),
        decision_state=str(decision_state),
        abstain_reason=str(abstain_reason),
        p10_bps=None if p10 is None else float(p10),
        p50_bps=None if p50 is None else float(p50),
        p90_bps=None if p90 is None else float(p90),
        prob_up=None if prob_up is None else float(prob_up),
        prob_range=None if prob_range is None else float(prob_range),
        prob_down=None if prob_down is None else float(prob_down),
        confidence=None if confidence is None else float(confidence),
        meta=dict(meta or {}),
    )


def _mirror_quant_branch(
    quant_verdict: Any,
    *,
    branch_id: str,
    reason_override: str = "",
    extra_meta: Mapping[str, Any] | None = None,
) -> BranchPrediction:
    """Mirror the exact Phase 4A branch (hard lock / closed market)."""

    branch = _field(quant_verdict, "quant_branch")
    meta = dict(_field(branch, "meta") or {})
    meta.update(
        {
            "committee_branch": str(branch_id),
            "applied_shift_bps": 0.0,
            "horizon_cap_bps": 0.0,
            "quant_4a_p50_bps": _opt_float(_field(branch, "p50_bps")),
            "cap_enforced": True,
            "llm_authority_enabled": False,
            "hard_safety_lock": True,
        }
    )
    meta.update(dict(extra_meta or {}))
    return _committee_branch(
        branch_id,
        str(_field(quant_verdict, "horizon", "")),
        available=bool(_field(branch, "available", False)),
        p10=_opt_float(_field(branch, "p10_bps")),
        p50=_opt_float(_field(branch, "p50_bps")),
        p90=_opt_float(_field(branch, "p90_bps")),
        prob_up=_opt_float(_field(branch, "prob_up")),
        prob_range=_opt_float(_field(branch, "prob_range")),
        prob_down=_opt_float(_field(branch, "prob_down")),
        confidence=_opt_float(_field(branch, "confidence")),
        decision_state=str(_field(branch, "decision_state") or "ABSTAIN"),
        abstain_reason=str(reason_override or _field(branch, "abstain_reason") or ""),
        meta=meta,
    )
def apply_committee_shift_to_horizon(
    quant_verdict: Any,
    *,
    branch_id: str,
    raw_shift_bps: float,
    cap_bps: float,
    deadband_bps: float,
    abshodeh_cap_bps: float,
    abstain_override: bool = False,
    abstain_reason_override: str = "",
    priors: Mapping[str, Any] | None = None,
    extra_meta: Mapping[str, Any] | None = None,
    factor_shift_plan: Mapping[str, Any] | None = None,
) -> tuple[BranchPrediction, dict[str, float]]:
    """Apply one bounded shift to the exact Phase 4A paths (safety first).

    Hard locks (``CLOSED_ZERO``/``UNAVAILABLE``/``SHIELD_ABSTAIN``/
    ``BAZAAR_CLOSURE_ABSTAIN``) mirror Phase 4A exactly with ``shift = 0.0`` so
    the LLM can never override a closed market, shield or bazaar closure.
    """

    resolved = resolve_brain_committee_priors(priors)
    horizon = str(_field(quant_verdict, "horizon", ""))
    mode = str(_field(quant_verdict, "fusion_mode", "") or "").upper()
    quant_branch = _field(quant_verdict, "quant_branch")
    zero_dist: dict[str, float] = {
        "shift_bps": 0.0,
        "p10_bps": 0.0,
        "p50_bps": 0.0,
        "p90_bps": 0.0,
        "prob_up": 0.0,
        "prob_range": 1.0,
        "prob_down": 0.0,
    }
    if mode in ("CLOSED_ZERO", "UNAVAILABLE", "DEGRADED_OPEN_DESK_ABSTAIN"):
        return (
            _mirror_quant_branch(
                quant_verdict, branch_id=branch_id, extra_meta=extra_meta
            ),
            zero_dist,
        )
    if mode in ("SHIELD_ABSTAIN", "BAZAAR_CLOSURE_ABSTAIN"):
        quant_reason = str(_field(quant_branch, "abstain_reason") or "") or (
            "BAZAAR_CLOSURE_ALERT"
            if mode == "BAZAAR_CLOSURE_ABSTAIN"
            else "PRE_EVENT_VOLATILITY_SHIELD"
        )
        mirrored = _mirror_quant_branch(
            quant_verdict,
            branch_id=branch_id,
            reason_override=quant_reason,
            extra_meta=extra_meta,
        )
        return mirrored, {
            "shift_bps": 0.0,
            "p10_bps": _f(_field(quant_branch, "p10_bps")),
            "p50_bps": _f(_field(quant_branch, "p50_bps")),
            "p90_bps": _f(_field(quant_branch, "p90_bps")),
            "prob_up": _f(_field(quant_branch, "prob_up")),
            "prob_range": _f(_field(quant_branch, "prob_range")),
            "prob_down": _f(_field(quant_branch, "prob_down")),
        }

    paths = tuple(getattr(quant_verdict, "paths_bps", ()) or ())
    if not paths:
        return (
            _committee_branch(
                branch_id,
                horizon,
                available=False,
                decision_state="ABSTAIN",
                abstain_reason="COMMITTEE_NO_QUANT_PATHS",
                meta=dict(extra_meta or {}),
            ),
            zero_dist,
        )

    cap = abs(_f(cap_bps))
    applied = _clip(_f(raw_shift_bps), -cap, cap)
    origin = max(_f(_field(quant_verdict, "origin_abshodeh_toman")), 0.0)
    factor_plan = factor_shift_plan if isinstance(factor_shift_plan, Mapping) else {}
    factor_shifts = _coerce_factor_shifts(factor_plan.get("factor_shifts_bps"))
    effective_shift: float | None = None
    if factor_shifts and not abstain_override:
        # Factor-channel attribution: the incremental remaining tilt lands on
        # the named desk leg (already_priced_bps is audit disclosure, never
        # subtracted a second time) and the exact per-path conditional bubble
        # response absorbs it honestly.
        factor_shifts = {
            key: _clip(value, -cap, cap) for key, value in factor_shifts.items()
        }
        distribution = recompute_distribution_from_factor_shifts(
            quant_verdict,
            dxau_bps=factor_shifts.get("XAU", 0.0),
            dherat_bps=factor_shifts.get("HERAT", 0.0),
            dbubble_bps=factor_shifts.get("BUBBLE", 0.0),
            dabshodeh_bps=factor_shifts.get("ABSHODEH", 0.0),
            deadband_bps=abs(_f(deadband_bps)),
            origin_abshodeh_toman=origin,
            cap_bps=abs(_f(abshodeh_cap_bps)) or None,
        )
        effective_shift = _f(distribution.get("effective_shift_bps"))
        applied = _clip(effective_shift, -cap, cap)
    else:
        factor_shifts = {}
        distribution = recompute_distribution_from_shifted_paths(
            paths,
            shift_bps=applied,
            deadband_bps=abs(_f(deadband_bps)),
            origin_abshodeh_toman=origin,
            cap_bps=abs(_f(abshodeh_cap_bps)) or None,
        )
    p10 = float(distribution["p10_bps"])
    p50 = float(distribution["p50_bps"])
    p90 = float(distribution["p90_bps"])
    prob_up = float(distribution["prob_up"])
    prob_range = float(distribution["prob_range"])
    prob_down = float(distribution["prob_down"])
    conflict = _f(_field(quant_verdict, "desk_conflict_score"))
    deadband = abs(_f(deadband_bps))
    if abstain_override:
        decision_state = "ABSTAIN"
        brain_regime = "BRAIN_ABSTAIN"
        abstain_reason = str(abstain_reason_override or "COMMITTEE_ABSTAIN")
    elif mode == "REOPEN_GAP_GUARD":
        sigma_ref = max(float(distribution["std_bps"]), 1.0)
        needed = _f(resolved.get("reopen_call_z_threshold"), 1.0) * sigma_ref
        if abs(p50) >= needed:
            decision_state, brain_regime, abstain_reason = _directional_decision(
                prob_up=prob_up,
                prob_range=prob_range,
                prob_down=prob_down,
                p50_bps=p50,
                deadband_bps=deadband,
                desk_conflict_score=conflict,
                priors=resolved,
            )
            if decision_state == "ABSTAIN" and abstain_reason == "NO_DIRECTIONAL_EDGE":
                abstain_reason = "TEHRAN_REOPENS_MID_HORIZON_GAP_RISK"
        else:
            decision_state = "ABSTAIN"
            brain_regime = "BRAIN_ABSTAIN"
            abstain_reason = "TEHRAN_REOPENS_MID_HORIZON_GAP_RISK"
    else:
        decision_state, brain_regime, abstain_reason = _directional_decision(
            prob_up=prob_up,
            prob_range=prob_range,
            prob_down=prob_down,
            p50_bps=p50,
            deadband_bps=deadband,
            desk_conflict_score=conflict,
            priors=resolved,
        )

    meta = dict(_field(quant_branch, "meta") or {})
    meta.update(
        {
            "committee_branch": str(branch_id),
            "applied_shift_bps": round(float(applied), 6),
            "raw_shift_bps": round(_f(raw_shift_bps), 6),
            "horizon_cap_bps": round(float(cap), 6),
            "abshodeh_cap_bps": round(abs(_f(abshodeh_cap_bps)), 6),
            "quant_4a_p50_bps": _f(_field(quant_branch, "p50_bps")),
            "quant_4a_fusion_mode": mode,
            "cap_enforced": True,
            "brain_decision_regime": str(brain_regime),
            "abstain_override": bool(abstain_override),
            "llm_authority_enabled": True,
            "llm_authority_bounded": True,
        }
    )
    if factor_shifts:
        meta.update(
            {
                "factor_attribution": "FACTOR_CHANNEL",
                "target_factor": str(factor_plan.get("target_factor") or ""),
                "factor_shifts_bps": {
                    str(key): round(float(value), 6)
                    for key, value in factor_shifts.items()
                },
                "effective_shift_bps": round(
                    float(effective_shift if effective_shift is not None else applied), 6
                ),
                "evidence_tag": str(factor_plan.get("evidence_tag") or ""),
                "already_priced_bps": round(
                    _f(factor_plan.get("already_priced_bps")), 6
                ),
                "invalidation_fa": str(factor_plan.get("invalidation_fa") or ""),
                "factor_means_bps": dict(distribution.get("factor_means_bps") or {}),
            }
        )
    meta.update(dict(extra_meta or {}))
    branch = _committee_branch(
        branch_id,
        horizon,
        available=True,
        p10=round(p10, 3),
        p50=round(p50, 3),
        p90=round(p90, 3),
        prob_up=prob_up,
        prob_range=prob_range,
        prob_down=prob_down,
        confidence=_clip(max(prob_up, prob_range, prob_down), 0.0, 0.95),
        decision_state=decision_state,
        abstain_reason=abstain_reason,
        meta=meta,
    )
    return branch, distribution
# ---------------------------------------------------------------------------
# Dataclasses: one horizon verdict + the full committee synthesis
# ---------------------------------------------------------------------------


def _branch_to_dict(branch: BranchPrediction) -> dict[str, Any]:
    """JSON-safe view of one branch prediction."""

    return {
        "branch_id": str(branch.branch_id),
        "horizon": str(branch.horizon),
        "desk_group": str(branch.desk_group),
        "native_asset": str(branch.native_asset),
        "available": bool(branch.available),
        "decision_state": str(branch.decision_state),
        "abstain_reason": str(branch.abstain_reason),
        "p10_bps": branch.p10_bps,
        "p50_bps": branch.p50_bps,
        "p90_bps": branch.p90_bps,
        "prob_up": branch.prob_up,
        "prob_range": branch.prob_range,
        "prob_down": branch.prob_down,
        "confidence": branch.confidence,
        "meta": dict(branch.meta),
    }


@dataclass(frozen=True)
class Brain4BHorizonVerdict:
    """One horizon of the Phase 4B committee: 4 branches + audit diagnostics."""

    tick_epoch: int
    horizon: str
    origin_bar_epoch: int
    target_epoch: int
    origin_abshodeh_toman: float
    quant4a_fusion_mode: str
    quant4a_decision_state: str
    quant4a_p50_bps: float | None
    quant4a_p10_bps: float | None
    quant4a_p90_bps: float | None
    desk_conflict_score: float
    agent_shifts_bps: dict[str, float]
    applied_shifts_bps: dict[str, float]
    trust_weights: dict[str, float]
    trap_flags: list[str]
    trap_risk_score: float
    branches: dict[str, BranchPrediction]
    meta: dict[str, Any] = field(default_factory=dict)

    def branch(self, branch_id: str) -> BranchPrediction | None:
        return self.branches.get(str(branch_id))

    def to_dict(self) -> dict[str, Any]:
        return {
            "tick_epoch": int(self.tick_epoch),
            "horizon": str(self.horizon),
            "origin_bar_epoch": int(self.origin_bar_epoch),
            "target_epoch": int(self.target_epoch),
            "origin_abshodeh_toman": float(self.origin_abshodeh_toman),
            "quant4a_fusion_mode": str(self.quant4a_fusion_mode),
            "quant4a_decision_state": str(self.quant4a_decision_state),
            "quant4a_p50_bps": self.quant4a_p50_bps,
            "quant4a_p10_bps": self.quant4a_p10_bps,
            "quant4a_p90_bps": self.quant4a_p90_bps,
            "desk_conflict_score": float(self.desk_conflict_score),
            "agent_shifts_bps": {
                str(key): float(value) for key, value in self.agent_shifts_bps.items()
            },
            "applied_shifts_bps": {
                str(key): float(value)
                for key, value in self.applied_shifts_bps.items()
            },
            "trust_weights": {
                str(key): float(value) for key, value in self.trust_weights.items()
            },
            "trap_flags": [str(item) for item in self.trap_flags],
            "trap_risk_score": float(self.trap_risk_score),
            "branches": {
                str(branch_id): _branch_to_dict(branch)
                for branch_id, branch in self.branches.items()
            },
            "meta": dict(self.meta),
        }


@dataclass(frozen=True)
class BrainCommittee4BSynthesis:
    """Full 3-horizon Phase 4B committee synthesis (12 branch predictions)."""

    schema_version: str
    tick_epoch: int
    generated_utc: str
    origin_abshodeh_toman: float
    committee_mode: str
    escalated: bool
    escalation_reasons: list[str]
    gemini_fallback_reason: str
    horizons: dict[str, Brain4BHorizonVerdict]
    agents: dict[str, dict[str, Any]] = field(default_factory=dict)
    trust: dict[str, Any] = field(default_factory=dict)
    trust_no_gemini: dict[str, Any] = field(default_factory=dict)
    llm_authority_enabled: bool = True
    experimental_priors: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def all_branch_predictions(self) -> list[BranchPrediction]:
        """All ``len(horizons) * 4`` committee branches for the eval ledger."""

        predictions: list[BranchPrediction] = []
        for horizon in POD_HORIZONS:
            verdict = self.horizons.get(horizon)
            if verdict is None:
                continue
            for branch_id in COMMITTEE_BRANCH_IDS:
                branch = verdict.branches.get(branch_id)
                if branch is not None:
                    predictions.append(branch)
        return predictions

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": str(self.schema_version),
            "tick_epoch": int(self.tick_epoch),
            "generated_utc": str(self.generated_utc),
            "origin_abshodeh_toman": float(self.origin_abshodeh_toman),
            "committee_mode": str(self.committee_mode),
            "escalated": bool(self.escalated),
            "escalation_reasons": [str(item) for item in self.escalation_reasons],
            "gemini_fallback_reason": str(self.gemini_fallback_reason),
            "llm_authority_enabled": bool(self.llm_authority_enabled),
            "experimental_priors": dict(self.experimental_priors),
            "agents": {
                str(role): dict(block) for role, block in self.agents.items()
            },
            "trust": dict(self.trust),
            "trust_no_gemini": dict(self.trust_no_gemini),
            "horizons": {
                str(horizon): verdict.to_dict()
                for horizon, verdict in self.horizons.items()
            },
            "meta": dict(self.meta),
            "branch_ids": list(COMMITTEE_BRANCH_IDS),
            "branch_count": int(len(self.all_branch_predictions())),
        }
# ---------------------------------------------------------------------------
# High-level entry points
# ---------------------------------------------------------------------------


def _skip_reason_for(committee_mode: str, fusion_mode: str) -> str:
    """Abstain reason used by every unavailable committee stub."""

    if committee_mode == "MARKET_CLOSED_SKIP":
        return "ALL_HORIZONS_CLOSED" if fusion_mode != "CLOSED_ZERO" else ""
    return str(committee_mode or "COMMITTEE_SKIPPED")


def _skipped_horizon(
    quant_verdict: Any,
    *,
    committee_mode: str,
    tick_epoch: int,
) -> Brain4BHorizonVerdict:
    """One horizon with zero LLM authority (closed market / cooldown)."""

    horizon = str(_field(quant_verdict, "horizon", ""))
    fusion_mode = str(_field(quant_verdict, "fusion_mode", "") or "").upper()
    quant_branch = _field(quant_verdict, "quant_branch")
    reason = _skip_reason_for(committee_mode, fusion_mode)
    branches: dict[str, BranchPrediction] = {}
    for branch_id in COMMITTEE_BRANCH_IDS:
        if fusion_mode == "CLOSED_ZERO":
            branches[branch_id] = _mirror_quant_branch(
                quant_verdict,
                branch_id=branch_id,
                extra_meta={
                    "committee_mode": committee_mode,
                    "non_binding": committee_mode == "SKIPPED_RESEARCH_TICK",
                },
            )
        else:
            branches[branch_id] = _committee_branch(
                branch_id,
                horizon,
                available=False,
                decision_state="ABSTAIN",
                abstain_reason=reason or str(committee_mode),
                meta={
                    "committee_mode": committee_mode,
                    "quant_4a_fusion_mode": fusion_mode,
                    "applied_shift_bps": 0.0,
                    "cap_enforced": True,
                    "non_binding": committee_mode == "SKIPPED_RESEARCH_TICK",
                },
            )
    return Brain4BHorizonVerdict(
        tick_epoch=int(tick_epoch),
        horizon=horizon,
        origin_bar_epoch=int(_f(_field(quant_verdict, "origin_bar_epoch"), tick_epoch)),
        target_epoch=int(_f(_field(quant_verdict, "target_epoch"), tick_epoch)),
        origin_abshodeh_toman=_f(_field(quant_verdict, "origin_abshodeh_toman")),
        quant4a_fusion_mode=fusion_mode,
        quant4a_decision_state=str(_field(quant_branch, "decision_state") or ""),
        quant4a_p50_bps=_opt_float(_field(quant_branch, "p50_bps")),
        quant4a_p10_bps=_opt_float(_field(quant_branch, "p10_bps")),
        quant4a_p90_bps=_opt_float(_field(quant_branch, "p90_bps")),
        desk_conflict_score=_f(_field(quant_verdict, "desk_conflict_score")),
        agent_shifts_bps={},
        applied_shifts_bps={branch_id: 0.0 for branch_id in COMMITTEE_BRANCH_IDS},
        trust_weights={},
        trap_flags=[],
        trap_risk_score=0.0,
        branches=branches,
        meta={
            "committee_mode": committee_mode,
            "skipped": True,
            "non_binding": committee_mode == "SKIPPED_RESEARCH_TICK",
        },
    )


def _build_skipped_synthesis(
    *,
    brain_4a_synthesis: Any,
    committee_mode: str,
    tick_epoch: int,
    priors: Mapping[str, Any],
    reason: str = "",
) -> BrainCommittee4BSynthesis:
    """A zero-call synthesis (closed market / cooldown / research tick)."""

    horizons = _field(brain_4a_synthesis, "horizons")
    verdicts: dict[str, Brain4BHorizonVerdict] = {}
    if isinstance(horizons, Mapping):
        for horizon in POD_HORIZONS:
            quant_verdict = horizons.get(horizon)
            if quant_verdict is None:
                continue
            verdicts[horizon] = _skipped_horizon(
                quant_verdict, committee_mode=committee_mode, tick_epoch=tick_epoch
            )
    origin = _f(_field(brain_4a_synthesis, "origin_abshodeh_toman"))
    agents = {
        role: {
            "role": role,
            "model_id": AGENT_MODEL_IDS[role],
            "status": committee_mode,
            "latency_ms": 0,
            "est_cost_usd": 0.0,
        }
        for role in AGENT_ROLES
    }
    return BrainCommittee4BSynthesis(
        schema_version=BRAIN_COMMITTEE_4B_SCHEMA_VERSION,
        tick_epoch=int(tick_epoch),
        generated_utc=epoch_to_utc_iso(tick_epoch) or utc_now_iso(),
        origin_abshodeh_toman=origin,
        committee_mode=committee_mode,
        escalated=False,
        escalation_reasons=[],
        gemini_fallback_reason=str(reason or ""),
        horizons=verdicts,
        agents=agents,
        trust={},
        trust_no_gemini={},
        llm_authority_enabled=False,
        experimental_priors=dict(priors),
        meta={
            "non_binding": True,
            "skipped": True,
            "zero_http_calls": True,
            "committee_mode": committee_mode,
            "experimental_prior": True,
        },
    )
def synthesize_brain_committee_4b(
    *,
    brain_4a_synthesis: Any,
    xau_synthesis: Any = None,
    herat_synthesis: Any = None,
    bubble_synthesis: Any = None,
    layer1_snapshot: Any = None,
    signals: Any = None,
    macro_calendar_ctx: Mapping[str, Any] | None = None,
    tick_epoch: int | None = None,
    clocks: Mapping[str, Any] | None = None,
    eval_ledger_db_path: Path | str | None = DEFAULT_V3_EVAL_LEDGER_DB,
    news_db_path: Path | str | None = DEFAULT_NEWS_DB,
    committee_mode: str = "ACTIVE_COMMITTEE",
    allow_luna: bool = True,
    allow_haiku: bool = True,
    allow_gemini: bool = True,
    gemini_fallback_reason: str = "",
    force_escalation: bool = False,
    openrouter_caller: Any = None,
    gemini_caller: Any = None,
    openrouter_api_key: str = "",
    gemini_api_key: str = "",
    trust: Mapping[str, Any] | None = None,
    trust_no_gemini: Mapping[str, Any] | None = None,
    priors: Mapping[str, Any] | None = None,
    now_epoch: int | None = None,
    gemini_budget_check: bool = True,
) -> BrainCommittee4BSynthesis:
    """Synthesise the bounded 3-agent committee on top of ``quant_core_4a``.

    Every agent only proposes ``shift_bps``; the deterministic guardrails
    (individual + collective caps, hard safety locks, zero-floor trust weights
    and exact path-level recomputation) decide what actually reaches the
    branches. ``committee_mode`` other than ``ACTIVE_COMMITTEE`` makes ZERO HTTP
    calls and returns clean skip stubs.
    """

    resolved = resolve_brain_committee_priors(priors)
    tick = int(
        tick_epoch
        if tick_epoch is not None
        else (
            now_epoch
            if now_epoch is not None
            else _f(
                _field(brain_4a_synthesis, "tick_epoch"),
                time.time(),
            )
        )
    )
    mode = str(committee_mode or "ACTIVE_COMMITTEE").upper()
    if mode not in COMMITTEE_MODES:
        mode = "ACTIVE_COMMITTEE"
    if mode == "ACTIVE_COMMITTEE" and not _active_horizons(brain_4a_synthesis):
        mode = "MARKET_CLOSED_SKIP"
    if mode != "ACTIVE_COMMITTEE":
        return _build_skipped_synthesis(
            brain_4a_synthesis=brain_4a_synthesis,
            committee_mode=mode,
            tick_epoch=tick,
            priors=resolved,
        )

    horizons = _field(brain_4a_synthesis, "horizons")
    verdicts_in: dict[str, Any] = {}
    if isinstance(horizons, Mapping):
        for horizon in POD_HORIZONS:
            quant_verdict = horizons.get(horizon)
            if quant_verdict is not None:
                verdicts_in[horizon] = quant_verdict
    if not verdicts_in:
        return _build_skipped_synthesis(
            brain_4a_synthesis=brain_4a_synthesis,
            committee_mode="MARKET_CLOSED_SKIP",
            tick_epoch=tick,
            priors=resolved,
        )

    origin_bar_epoch = int(
        min(
            _f(_field(verdict, "origin_bar_epoch"), tick)
            for verdict in verdicts_in.values()
        )
    )
    trust_all = dict(
        trust
        if isinstance(trust, Mapping)
        else compute_agent_trust_weights(
            eval_ledger_db_path,
            origin_bar_epoch=origin_bar_epoch,
            priors=resolved,
            active_agents=("luna", "haiku", "gemini"),
        )
    )
    trust_two = dict(
        trust_no_gemini
        if isinstance(trust_no_gemini, Mapping)
        else compute_agent_trust_weights(
            eval_ledger_db_path,
            origin_bar_epoch=origin_bar_epoch,
            priors=resolved,
            active_agents=("luna", "haiku"),
        )
    )
    weights_all = dict(trust_all.get("weights") or {})
    weights_two = dict(trust_two.get("weights") or {})

    blind_system, blind_user, blind_audit = build_haiku_blind_prompt(
        layer1_snapshot,
        signals,
        macro_calendar_ctx,
        brain_4a_synthesis,
        bubble_synthesis,
        priors=resolved,
        clocks=clocks,
        now_epoch=tick,
    )
    reasoning_effort = str(resolved.get("openrouter_reasoning_effort") or "low")
    secrets = [str(openrouter_api_key or ""), str(gemini_api_key or "")]
    if allow_luna:
        luna_system, luna_user = build_luna_prompt(
            layer1_snapshot,
            signals,
            macro_calendar_ctx,
            brain_4a_synthesis,
            xau_synthesis,
            herat_synthesis,
            bubble_synthesis,
            priors=resolved,
            now_epoch=tick,
        )
        luna_call = _call_openrouter_agent(
            "luna",
            system_prompt=luna_system,
            user_content=luna_user,
            caller=openrouter_caller,
            api_key=openrouter_api_key,
            timeout_sec=int(_f(resolved.get("openrouter_timeout_sec"), 45)),
            max_tokens=int(_f(resolved.get("openrouter_max_tokens"), 2400)),
            reasoning_effort=reasoning_effort,
            now_epoch=tick,
            news_db_path=news_db_path,
            secrets=secrets,
        )
    else:
        luna_call = AgentCall(
            role="luna",
            model_id=AGENT_MODEL_IDS["luna"],
            status="SKIPPED_DAILY_CAP",
        )

    if allow_haiku:
        blind_call = _call_openrouter_agent(
            "haiku_blind",
            system_prompt=blind_system,
            user_content=blind_user,
            caller=openrouter_caller,
            api_key=openrouter_api_key,
            timeout_sec=int(_f(resolved.get("openrouter_timeout_sec"), 45)),
            max_tokens=int(_f(resolved.get("openrouter_max_tokens"), 2400)),
            reasoning_effort=reasoning_effort,
            now_epoch=tick,
            news_db_path=news_db_path,
            secrets=secrets,
        )
        critic_system, critic_user = build_haiku_critic_prompt(
            layer1_snapshot,
            signals,
            macro_calendar_ctx,
            brain_4a_synthesis,
            luna_call.payload,
            blind_call.payload,
            xau_synthesis=xau_synthesis,
            herat_synthesis=herat_synthesis,
            bubble_synthesis=bubble_synthesis,
            priors=resolved,
            now_epoch=tick,
        )
        critic_call = _call_openrouter_agent(
            "haiku_critic",
            system_prompt=critic_system,
            user_content=critic_user,
            caller=openrouter_caller,
            api_key=openrouter_api_key,
            timeout_sec=int(_f(resolved.get("openrouter_timeout_sec"), 45)),
            max_tokens=int(_f(resolved.get("openrouter_max_tokens"), 2400)),
            reasoning_effort=reasoning_effort,
            now_epoch=tick,
            news_db_path=news_db_path,
            secrets=secrets,
        )
    else:
        blind_call = AgentCall(
            role="haiku_blind",
            model_id=AGENT_MODEL_IDS["haiku_blind"],
            status="SKIPPED_DAILY_CAP",
        )
        critic_call = AgentCall(
            role="haiku_critic",
            model_id=AGENT_MODEL_IDS["haiku_critic"],
            status="SKIPPED_DAILY_CAP",
        )

    escalated, escalation_reasons = evaluate_escalation_triggers(
        brain_4a_synthesis,
        signals,
        macro_calendar_ctx,
        luna_call.payload,
        blind_call.payload,
        critic_call.payload,
        resolved,
    )
    if force_escalation and not escalated:
        escalated = True
        escalation_reasons = ["LUNA_REQUESTED_ESCALATION"]

    fallback = str(gemini_fallback_reason or "")
    gemini_call: AgentCall | None = None
    if not escalated:
        fallback = "NOT_ESCALATED"
    elif not allow_gemini:
        fallback = fallback or "GEMINI_DAILY_CAP_REACHED"
    elif not str(gemini_api_key or "").strip() and gemini_caller is None:
        fallback = "MISSING_GEMINI_API_KEY"
    else:
        if gemini_budget_check and news_db_path is not None:
            budget = get_gemini_daily_spend_usd(
                news_db_path,
                utc_date=_utc_date(tick),
                daily_budget_usd=_f(
                    resolved.get("gemini_daily_budget_usd"),
                    DEFAULT_GEMINI_DAILY_BUDGET_USD,
                ),
                fail_closed_on_error=True,
            )
            if not bool(budget.get("budget_available", True)):
                fallback = "GEMINI_DAILY_BUDGET_REACHED"
        if not fallback:
            gemini_system, gemini_user = build_gemini_arbiter_prompt(
                layer1_snapshot,
                signals,
                macro_calendar_ctx,
                brain_4a_synthesis,
                luna_call.payload,
                blind_call.payload,
                critic_call.payload,
                escalation_reasons,
                trust_all,
                xau_synthesis=xau_synthesis,
                herat_synthesis=herat_synthesis,
                bubble_synthesis=bubble_synthesis,
                priors=resolved,
                now_epoch=tick,
            )
            gemini_call = _call_gemini_agent(
                system_prompt=gemini_system,
                user_content=gemini_user,
                caller=gemini_caller,
                api_key=gemini_api_key,
                timeout_sec=int(_f(resolved.get("gemini_timeout_sec"), 45)),
                max_output_tokens=int(
                    _f(resolved.get("gemini_max_output_tokens"), 1536)
                ),
                thinking_level=str(resolved.get("gemini_thinking_level") or "low"),
                now_epoch=tick,
                news_db_path=news_db_path,
                secrets=secrets,
            )
            if gemini_call.status != "OK":
                fallback = "GEMINI_CALL_FAILED"
    gemini_available = gemini_call is not None and gemini_call.status == "OK"
    # Zero-weight authority invariance: a Gemini arbiter with a calibrated
    # weight of exactly 0.0 has NO authority (it can never veto a CALL_UP into
    # an ABSTAIN, and it must never change the final branch beyond the
    # matched no-Gemini counterfactual). It is still called and logged so the
    # counterfactual scoring continues to work.
    gemini_weight = _f(weights_all.get("gemini"))
    gemini_effective = bool(gemini_available and gemini_weight > 0.0)
    # Without a real Gemini arbitration the committee is a Luna+Haiku body, so
    # the final aggregate must use the no-Gemini priors (never 0.35/0.35 on a
    # quiet tick, which would silently disagree with brain_no_gemini_escalated).
    active_weights = weights_all if gemini_effective else weights_two
    luna_available = luna_call.status == "OK"
    haiku_available = blind_call.status == "OK" or critic_call.status == "OK"
    luna_shifts = _agent_shifts(luna_call.payload, resolved)
    blind_shifts = _agent_shifts(blind_call.payload, resolved)
    critic_shifts = _agent_shifts(critic_call.payload, resolved)
    haiku_shifts = critic_shifts if critic_call.status == "OK" else blind_shifts
    gemini_shifts = _agent_shifts(
        gemini_call.payload if gemini_call is not None else None, resolved
    )
    luna_factor_shifts = _agent_factor_shifts(luna_call.payload, resolved)
    blind_factor_shifts = _agent_factor_shifts(blind_call.payload, resolved)
    critic_factor_shifts = _agent_factor_shifts(critic_call.payload, resolved)
    haiku_factor_shifts = (
        critic_factor_shifts if critic_call.status == "OK" else blind_factor_shifts
    )
    gemini_factor_shifts = _agent_factor_shifts(
        gemini_call.payload if gemini_call is not None else None, resolved
    )
    haiku_abstain = haiku_available and _haiku_abstains(critic_call.payload, resolved)
    haiku_abstain_no_gemini = haiku_abstain and _f(weights_two.get("haiku")) > 0.0
    gemini_abstain = bool(
        gemini_effective and _as_bool(_field(gemini_call.payload, "abstain_override"))
    )
    # A trusted, higher-weight Haiku trap abstention can only be overridden by a
    # Gemini arbiter that is BOTH effective (weight > 0) and explicitly clearing
    # the trap (``clear_trap_abstain``); a zero-weight Gemini never overrides.
    haiku_abstain_with_gemini = bool(
        haiku_abstain
        and _f(active_weights.get("haiku")) > 0.0
        and gemini_weight < _f(active_weights.get("haiku"))
        and not _as_bool(
            _field(
                gemini_call.payload if gemini_call is not None else None,
                "clear_trap_abstain",
            )
        )
    )
    # Without an effective Gemini override the final committee honours Haiku's
    # trap abstention (zeroing shift and abstaining cleanly).
    final_abstain = bool(
        gemini_abstain
        or ((not gemini_effective) and haiku_abstain_no_gemini)
        or (gemini_effective and haiku_abstain_with_gemini)
    )
    final_abstain_reason = (
        "COMMITTEE_ARBITER_ABSTAIN" if gemini_abstain else "COMMITTEE_TRAP_ABSTAIN"
    )
    any_agent_available = bool(luna_available or haiku_available or gemini_available)
    trap_flags = _trap_flags(critic_call.payload)
    trap_risk = _f(_field(critic_call.payload, "trap_risk_score"))

    caps = _prior_map(resolved, "horizon_cap_bps")
    absh_caps = _prior_map(resolved, "abshodeh_cap_bps")
    verdicts: dict[str, Brain4BHorizonVerdict] = {}
    for horizon in POD_HORIZONS:
        quant_verdict = verdicts_in.get(horizon)
        if quant_verdict is None:
            continue
        cap = abs(caps.get(horizon, 0.0))
        absh_cap = abs(absh_caps.get(horizon, 0.0))
        deadband = _deadband_for(horizon)
        fusion_mode = str(_field(quant_verdict, "fusion_mode", "") or "").upper()
        luna_shift = luna_shifts.get(horizon, 0.0) if luna_available else 0.0
        haiku_shift = haiku_shifts.get(horizon, 0.0) if haiku_available else 0.0
        gemini_shift = gemini_shifts.get(horizon, 0.0) if gemini_available else 0.0
        weighted_two = _clip(
            _f(weights_two.get("luna")) * luna_shift
            + _f(weights_two.get("haiku"))
            * (0.0 if haiku_abstain else haiku_shift),
            -cap,
            cap,
        )
        weighted_final = _clip(
            _f(active_weights.get("luna")) * luna_shift
            + _f(active_weights.get("haiku"))
            * (0.0 if haiku_abstain else haiku_shift)
            + _f(active_weights.get("gemini")) * gemini_shift,
            -cap,
            cap,
        )
        branch_meta = {
            "escalated": bool(escalated),
            "committee_mode": mode,
            "trust_mode": str(trust_all.get("trust_mode") or ""),
            "trust_weights": {
                "luna": _f(active_weights.get("luna")),
                "haiku": _f(active_weights.get("haiku")),
                "gemini": _f(active_weights.get("gemini")),
            },
            "gemini_effective": bool(gemini_effective),
            "agent_shifts_bps": {
                "luna": round(float(luna_shift), 6),
                "haiku": round(float(haiku_shift), 6),
                "gemini": round(float(gemini_shift), 6),
            },
            # Blind and critic reads are logged SEPARATELY so a critic override
            # never hides what the information-wall blind pass actually said.
            "haiku_blind_shifts_bps": {
                str(h): round(float(v), 6) for h, v in blind_shifts.items()
            },
            "haiku_critic_shifts_bps": {
                str(h): round(float(v), 6) for h, v in critic_shifts.items()
            },
            "haiku_pass_used": "CRITIC" if critic_call.status == "OK" else "BLIND",
            "trap_risk_score": round(float(trap_risk), 4),
            "model_overlap_flag": bool(blind_audit.get("model_overlap_flag")),
        }
        branches: dict[str, BranchPrediction] = {}
        luna_factor_plan = luna_factor_shifts.get(horizon)
        haiku_factor_plan = haiku_factor_shifts.get(horizon)
        gemini_factor_plan = gemini_factor_shifts.get(horizon)
        no_gemini_factor_plan = _combine_factor_plans(
            [
                (luna_factor_plan, _f(weights_two.get("luna"))),
                (
                    haiku_factor_plan,
                    0.0
                    if haiku_abstain
                    else _f(weights_two.get("haiku")),
                ),
            ]
        )
        final_factor_plan = _combine_factor_plans(
            [
                (luna_factor_plan, _f(active_weights.get("luna"))),
                (
                    haiku_factor_plan,
                    0.0
                    if haiku_abstain
                    else _f(active_weights.get("haiku")),
                ),
                (gemini_factor_plan, _f(active_weights.get("gemini"))),
            ]
        )
        if fusion_mode in HARD_LOCK_FUSION_MODES:
            for branch_id in COMMITTEE_BRANCH_IDS:
                branches[branch_id] = _mirror_quant_branch(
                    quant_verdict,
                    branch_id=branch_id,
                    extra_meta=dict(branch_meta, hard_safety_lock=True),
                )
        else:
            if luna_available:
                branches["brain_plus_luna"], _ = apply_committee_shift_to_horizon(
                    quant_verdict,
                    branch_id="brain_plus_luna",
                    raw_shift_bps=luna_shift,
                    cap_bps=cap,
                    deadband_bps=deadband,
                    abshodeh_cap_bps=absh_cap,
                    priors=resolved,
                    factor_shift_plan=luna_factor_plan,
                    extra_meta=dict(
                        branch_meta, trust_weight=_f(active_weights.get("luna"))
                    ),
                )
            else:
                branches["brain_plus_luna"] = _committee_branch(
                    "brain_plus_luna",
                    horizon,
                    available=False,
                    decision_state="ABSTAIN",
                    abstain_reason="AGENT_UNAVAILABLE",
                    meta=dict(branch_meta, agent_status=str(luna_call.status)),
                )
            if haiku_available:
                branches["brain_plus_haiku"], _ = apply_committee_shift_to_horizon(
                    quant_verdict,
                    branch_id="brain_plus_haiku",
                    raw_shift_bps=0.0 if haiku_abstain else haiku_shift,
                    cap_bps=cap,
                    deadband_bps=deadband,
                    abshodeh_cap_bps=absh_cap,
                    abstain_override=haiku_abstain,
                    abstain_reason_override="COMMITTEE_TRAP_ABSTAIN",
                    priors=resolved,
                    factor_shift_plan=(
                        None if haiku_abstain else haiku_factor_plan
                    ),
                    extra_meta=dict(
                        branch_meta,
                        trust_weight=_f(active_weights.get("haiku")),
                        trap_flags=list(trap_flags),
                    ),
                )
            else:
                branches["brain_plus_haiku"] = _committee_branch(
                    "brain_plus_haiku",
                    horizon,
                    available=False,
                    decision_state="ABSTAIN",
                    abstain_reason="AGENT_UNAVAILABLE",
                    meta=dict(branch_meta, agent_status=str(blind_call.status)),
                )
            if gemini_available:
                (
                    branches["brain_no_gemini_escalated"],
                    _,
                ) = apply_committee_shift_to_horizon(
                    quant_verdict,
                    branch_id="brain_no_gemini_escalated",
                    raw_shift_bps=0.0 if haiku_abstain_no_gemini else weighted_two,
                    cap_bps=cap,
                    deadband_bps=deadband,
                    abshodeh_cap_bps=absh_cap,
                    abstain_override=haiku_abstain_no_gemini,
                    abstain_reason_override="COMMITTEE_TRAP_ABSTAIN",
                    priors=resolved,
                    factor_shift_plan=(
                        None if haiku_abstain_no_gemini else no_gemini_factor_plan
                    ),
                    extra_meta=dict(branch_meta, counterfactual="NO_GEMINI"),
                )
            else:
                branches["brain_no_gemini_escalated"] = _committee_branch(
                    "brain_no_gemini_escalated",
                    horizon,
                    available=False,
                    decision_state="ABSTAIN",
                    abstain_reason=str(fallback or "NOT_ESCALATED"),
                    meta=dict(
                        branch_meta,
                        gemini_fallback_reason=str(fallback or "NOT_ESCALATED"),
                    ),
                )
            branches["brain_final_4b"], _ = apply_committee_shift_to_horizon(
                quant_verdict,
                branch_id="brain_final_4b",
                raw_shift_bps=0.0 if final_abstain else weighted_final,
                cap_bps=cap,
                deadband_bps=deadband,
                abshodeh_cap_bps=absh_cap,
                abstain_override=final_abstain,
                abstain_reason_override=final_abstain_reason,
                priors=resolved,
                factor_shift_plan=(
                    None if final_abstain else final_factor_plan
                ),
                extra_meta=dict(
                    branch_meta,
                    committee_aggregate=True,
                    any_agent_available=any_agent_available,
                ),
            )

        applied = {
            branch_id: _f(_field(branch, "meta").get("applied_shift_bps"))
            for branch_id, branch in branches.items()
        }
        verdicts[horizon] = Brain4BHorizonVerdict(
            tick_epoch=int(tick),
            horizon=str(horizon),
            origin_bar_epoch=int(_f(_field(quant_verdict, "origin_bar_epoch"), tick)),
            target_epoch=int(_f(_field(quant_verdict, "target_epoch"), tick)),
            origin_abshodeh_toman=_f(_field(quant_verdict, "origin_abshodeh_toman")),
            quant4a_fusion_mode=fusion_mode,
            quant4a_decision_state=str(
                _field(_field(quant_verdict, "quant_branch"), "decision_state") or ""
            ),
            quant4a_p50_bps=_opt_float(
                _field(_field(quant_verdict, "quant_branch"), "p50_bps")
            ),
            quant4a_p10_bps=_opt_float(
                _field(_field(quant_verdict, "quant_branch"), "p10_bps")
            ),
            quant4a_p90_bps=_opt_float(
                _field(_field(quant_verdict, "quant_branch"), "p90_bps")
            ),
            desk_conflict_score=_f(_field(quant_verdict, "desk_conflict_score")),
            agent_shifts_bps={
                "luna": round(float(luna_shift), 6),
                "haiku": round(float(haiku_shift), 6),
                "gemini": round(float(gemini_shift), 6),
            },
            applied_shifts_bps=applied,
            trust_weights={
                "luna": _f(active_weights.get("luna")),
                "haiku": _f(active_weights.get("haiku")),
                "gemini": _f(active_weights.get("gemini")),
            },
            trap_flags=list(trap_flags),
            trap_risk_score=float(trap_risk),
            branches=branches,
            meta={
                "escalated": bool(escalated),
                "escalation_reasons": list(escalation_reasons),
                "gemini_fallback_reason": str(fallback or ""),
                "hard_safety_lock": fusion_mode in HARD_LOCK_FUSION_MODES,
                "collective_shift_cap_bps": round(float(cap), 6),
                "haiku_abstain": bool(haiku_abstain),
                "gemini_abstain_override": bool(gemini_abstain),
                "gemini_effective": bool(gemini_effective),
                "gemini_weight": float(gemini_weight),
                "haiku_blind_shifts_bps": {
                    str(h): round(float(v), 6) for h, v in blind_shifts.items()
                },
                "haiku_critic_shifts_bps": {
                    str(h): round(float(v), 6) for h, v in critic_shifts.items()
                },
                "haiku_pass_used": "CRITIC" if critic_call.status == "OK" else "BLIND",
                "experimental_prior": True,
            },
        )

    gemini_block: dict[str, Any]
    if gemini_call is not None:
        gemini_block = gemini_call.to_dict()
    else:
        gemini_block = {
            "role": "gemini_arbiter",
            "model_id": GEMINI_HYDROGEN_MODEL_ID,
            "status": "SKIPPED_NOT_ESCALATED" if not escalated else "SKIPPED",
            "latency_ms": 0,
            "est_cost_usd": 0.0,
            "prompt_tokens": 0,
            "candidates_tokens": 0,
            "thoughts_tokens": 0,
            "error": "",
        }
    agents = {
        "luna": luna_call.to_dict(),
        "haiku_blind": blind_call.to_dict(),
        "haiku_critic": critic_call.to_dict(),
        "gemini_arbiter": gemini_block,
    }
    agent_calls = [
        call.to_dict() for call in (luna_call, blind_call, critic_call, gemini_call)
        if call is not None
    ]
    return BrainCommittee4BSynthesis(
        schema_version=BRAIN_COMMITTEE_4B_SCHEMA_VERSION,
        tick_epoch=int(tick),
        generated_utc=epoch_to_utc_iso(tick) or utc_now_iso(),
        origin_abshodeh_toman=_f(_field(brain_4a_synthesis, "origin_abshodeh_toman")),
        committee_mode=mode,
        escalated=bool(escalated),
        escalation_reasons=list(escalation_reasons),
        gemini_fallback_reason=str(fallback or ""),
        horizons=verdicts,
        agents=agents,
        trust=trust_all,
        trust_no_gemini=trust_two,
        llm_authority_enabled=True,
        experimental_priors=dict(resolved),
        meta={
            "non_binding": True,
            "experimental_prior": True,
            "zero_http_calls": False,
            "blind_wall_verified": bool(blind_audit.get("blind_wall_verified")),
            "blind_audit": dict(blind_audit),
            "model_overlap_flag": bool(blind_audit.get("model_overlap_flag")),
            "agent_calls": agent_calls,
            "origin_bar_epoch": int(origin_bar_epoch),
            "trust_mode": str(trust_all.get("trust_mode") or ""),
            "trust_no_gemini_mode": str(trust_two.get("trust_mode") or ""),
            "active_weights": dict(active_weights),
            "any_agent_available": any_agent_available,
            "catalyst_signature": _hard_catalyst_signature(signals, macro_calendar_ctx),
            "agent_status": {
                role: str(block.get("status") or "") for role, block in agents.items()
            },
            "force_escalation": bool(force_escalation),
        },
    )
def _daily_cap_allows(
    store: BrainCommitteeStore, utc_day: str, role: str, cap: float
) -> bool:
    """Daily cap gate (``cap <= 0`` means unlimited)."""

    limit = int(_f(cap, 0.0))
    if limit <= 0:
        return True
    return store.count_calls_today(utc_day, role) < limit


def run_brain_committee_cycle(
    *,
    brain_4a_synthesis: Any,
    xau_synthesis: Any = None,
    herat_synthesis: Any = None,
    bubble_synthesis: Any = None,
    layer1_snapshot: Any = None,
    signals: Any = None,
    macro_calendar_ctx: Mapping[str, Any] | None = None,
    tick_epoch: int | None = None,
    now_epoch: int | None = None,
    clocks: Mapping[str, Any] | None = None,
    committee_db_path: Path | str = DEFAULT_BRAIN_COMMITTEE_DB,
    latest_json_path: Path | str = DEFAULT_MASTER_BRAIN_4B_LATEST_JSON,
    news_db_path: Path | str = DEFAULT_NEWS_DB,
    eval_ledger_db_path: Path | str = DEFAULT_V3_EVAL_LEDGER_DB,
    env_path: Path | str = DEFAULT_NEWS_ENV_PATH,
    openrouter_caller: Any = None,
    gemini_caller: Any = None,
    force: bool = False,
    priors: Mapping[str, Any] | None = None,
) -> tuple[BrainCommittee4BSynthesis, list[BranchPrediction]]:
    """Run one fail-open committee cycle, persist the audit and publish JSON.

    Zero HTTP calls happen on closed-market skips, cooldown skips and research
    ticks. The Gemini arbiter is gated by BOTH the daily cap and the shared
    ``get_gemini_daily_spend_usd`` free-credit budget before any call.
    """

    started = time.monotonic()
    resolved = resolve_brain_committee_priors(priors)
    tick = int(
        tick_epoch
        if tick_epoch is not None
        else (
            now_epoch
            if now_epoch is not None
            else _f(_field(brain_4a_synthesis, "tick_epoch"), time.time())
        )
    )
    store = BrainCommitteeStore(committee_db_path)
    try:
        store.init_schema()
    except (sqlite3.Error, OSError):
        pass
    utc_day = _utc_date(tick)
    interval = max(int(_f(resolved.get("committee_interval_sec"), 1800)), 0)

    openrouter_key = ""
    gemini_key = ""
    if openrouter_caller is None:
        try:
            openrouter_key = str(load_openrouter_api_key(env_path) or "")
        except Exception:  # noqa: BLE001 - a missing env file never breaks a tick
            openrouter_key = ""
    if gemini_caller is None:
        try:
            gemini_key = str(load_gemini_api_key(env_path) or "")
        except Exception:  # noqa: BLE001
            gemini_key = ""

    allow_luna = True
    allow_haiku = True
    allow_gemini = True
    fallback = ""
    current_catalyst_sig = _hard_catalyst_signature(signals, macro_calendar_ctx)
    try:
        tehran_open_any = any(
            str(_field(v, "tehran_market_state", "") or "").upper() == "OPEN"
            for v in (_field(brain_4a_synthesis, "horizons") or {}).values()
        )
        if not _active_horizons(brain_4a_synthesis) or (
            not force and not tehran_open_any and not current_catalyst_sig
        ):
            # Nothing tradable (closed / pre-open / all hard-locked) and no
            # catalyst: a routine tick must never burn an LLM call.
            committee_mode = "MARKET_CLOSED_SKIP"
        else:
            last_active, last_catalyst_sig = store.last_active_round_info()
            # Only a NEW hard L3/L4 catalyst (not already processed in the
            # previous active round) may bypass the 30-minute cooldown.
            fresh_new_catalyst = bool(
                current_catalyst_sig and current_catalyst_sig != last_catalyst_sig
            )
            cooldown = (
                not force
                and last_active is not None
                and interval > 0
                and (tick - int(last_active)) < interval
                and not fresh_new_catalyst
            )
            committee_mode = "COMMITTEE_COOLDOWN" if cooldown else "ACTIVE_COMMITTEE"
            if committee_mode == "ACTIVE_COMMITTEE":
                allow_luna = _daily_cap_allows(
                    store, utc_day, "luna", _f(resolved.get("luna_daily_cap"), 28)
                )
                allow_haiku = bool(
                    _daily_cap_allows(
                        store,
                        utc_day,
                        "haiku_blind",
                        _f(resolved.get("haiku_pass1_daily_cap"), 28),
                    )
                    and _daily_cap_allows(
                        store,
                        utc_day,
                        "haiku_critic",
                        _f(resolved.get("haiku_pass2_daily_cap"), 28),
                    )
                )
                if not _daily_cap_allows(
                    store,
                    utc_day,
                    "gemini_arbiter",
                    _f(resolved.get("gemini_arbiter_daily_cap"), 10),
                ):
                    allow_gemini = False
                    fallback = "GEMINI_DAILY_CAP_REACHED"
                else:
                    budget = get_gemini_daily_spend_usd(
                        news_db_path,
                        utc_date=utc_day,
                        daily_budget_usd=_f(
                            resolved.get("gemini_daily_budget_usd"),
                            DEFAULT_GEMINI_DAILY_BUDGET_USD,
                        ),
                        fail_closed_on_error=True,
                    )
                    if not bool(budget.get("budget_available", True)):
                        allow_gemini = False
                        fallback = "GEMINI_DAILY_BUDGET_REACHED"
                    elif not gemini_key and gemini_caller is None:
                        allow_gemini = False
                        fallback = "MISSING_GEMINI_API_KEY"
        synthesis = synthesize_brain_committee_4b(
            brain_4a_synthesis=brain_4a_synthesis,
            xau_synthesis=xau_synthesis,
            herat_synthesis=herat_synthesis,
            bubble_synthesis=bubble_synthesis,
            layer1_snapshot=layer1_snapshot,
            signals=signals,
            macro_calendar_ctx=macro_calendar_ctx,
            tick_epoch=tick,
            clocks=clocks,
            eval_ledger_db_path=eval_ledger_db_path,
            news_db_path=news_db_path,
            committee_mode=committee_mode,
            allow_luna=allow_luna,
            allow_haiku=allow_haiku,
            allow_gemini=allow_gemini,
            gemini_fallback_reason=fallback,
            openrouter_caller=openrouter_caller,
            gemini_caller=gemini_caller,
            openrouter_api_key=openrouter_key,
            gemini_api_key=gemini_key,
            priors=resolved,
            now_epoch=tick,
        )
    except Exception as exc:  # noqa: BLE001 - the committee never breaks a tick
        synthesis = _build_skipped_synthesis(
            brain_4a_synthesis=brain_4a_synthesis,
            committee_mode="COMMITTEE_COOLDOWN",
            tick_epoch=tick,
            priors=resolved,
            reason="COMMITTEE_ERROR",
        )
        synthesis.meta["error"] = _scrub_error(
            f"{type(exc).__name__}: {exc}", (openrouter_key, gemini_key)
        )
    branches = synthesis.all_branch_predictions()
    latency_ms = int((time.monotonic() - started) * 1000)
    try:
        for call in synthesis.meta.get("agent_calls") or []:
            if not isinstance(call, Mapping):
                continue
            store.record_agent_call(
                tick_epoch=int(tick),
                agent_role=str(call.get("role") or ""),
                model_id=str(call.get("model_id") or ""),
                status=str(call.get("status") or ""),
                latency_ms=int(_f(call.get("latency_ms"), 0.0)),
                prompt_tokens=int(_f(call.get("prompt_tokens"), 0.0)),
                candidates_tokens=int(_f(call.get("candidates_tokens"), 0.0)),
                thoughts_tokens=int(_f(call.get("thoughts_tokens"), 0.0)),
                est_cost_usd=_f(call.get("est_cost_usd"), 0.0),
                error_text=str(call.get("error") or ""),
            )
        store.save_round(
            tick_epoch=int(tick),
            committee_mode=str(synthesis.committee_mode),
            escalated=bool(synthesis.escalated),
            escalation_reasons=list(synthesis.escalation_reasons),
            gemini_fallback_reason=str(synthesis.gemini_fallback_reason),
            origin_abshodeh_toman=float(synthesis.origin_abshodeh_toman),
            agent_status=dict(synthesis.agents),
            trust=dict(synthesis.trust),
            branches=[_branch_to_dict(branch) for branch in branches],
            catalyst_signature=(
                current_catalyst_sig
                if synthesis.committee_mode == "ACTIVE_COMMITTEE"
                else ""
            ),
            latency_ms=int(latency_ms),
            error_text=str(synthesis.meta.get("error") or ""),
        )
    except (sqlite3.Error, OSError, ValueError, TypeError):
        pass
    try:
        _write_json_atomic(latest_json_path, synthesis.to_dict())
    except OSError:
        pass
    return synthesis, branches
