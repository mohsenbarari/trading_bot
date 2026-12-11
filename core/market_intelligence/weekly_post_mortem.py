"""Weekly Post-Mortem (`gemini-4-hydrogen`, Phase 3B Task 2).

Pure Python stdlib module (imports identically under system ``/usr/bin/python3``
without ``numpy``/``pandas``/``requests``/``httpx``).

Once a week (or on ``force``) the premium `models/gemini-4-hydrogen` model reads
a *read-only* seven-day metric digest — Layer-1 scenario ledger accuracy, the
XAU strategist / second-opinion outcomes and the non-binding Shadow Bubble &
Herat challenger scorecard — and writes one Persian post-mortem report plus a
short list of concrete calibration actions.

Strict invariants:
- This module never writes a Layer-1 number, a `.pkl` bundle or any market
  state: it only reads SQLite/JSON artifacts and appends its own report row.
- Every step is fail-open: missing DBs, a spent Gemini free-credit budget, an
  HTTP error or invalid JSON simply produce ``status='SKIPPED_*'``/``ERROR``.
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
    GEMINI_HYDROGEN_MODEL_ID,
    call_gemini_json,
    estimate_call_cost_usd,
    get_gemini_daily_spend_usd,
    load_gemini_api_key,
)
from core.market_intelligence.news_intel import (
    DEFAULT_NEWS_DB,
    DEFAULT_NEWS_ENV_PATH,
    DEFAULT_POD_OUTPUT_DIR,
    NewsIntelStore,
    _atomic_write_json,
)
from core.market_intelligence.pod_orchestrator.contracts import (
    DEFAULT_SCENARIO_LEDGER_DB,
)
from core.market_intelligence.shadow_bubble_herat_predictor import (
    DEFAULT_SHADOW_BUBBLE_DB,
    build_shadow_bubble_dashboard_summary,
)

DEFAULT_POSTMORTEM_LATEST_JSON = DEFAULT_POD_OUTPUT_DIR / "weekly_post_mortem_latest.json"
DEFAULT_POSTMORTEM_INTERVAL_SEC = 7 * 86400
POSTMORTEM_MODEL_ID = GEMINI_HYDROGEN_MODEL_ID
POSTMORTEM_WINDOW_SEC = 7 * 86400
POSTMORTEM_MAX_OUTPUT_TOKENS = 2048
POSTMORTEM_THINKING_LEVEL = "low"
POSTMORTEM_TIMEOUT_SEC = 60
POSTMORTEM_MAX_LIST_ITEMS = 6

POSTMORTEM_REQUIRED_KEYS: tuple[str, ...] = (
    "headline_fa",
    "top_failure_patterns",
    "bubble_herat_challenger_verdict_fa",
    "xau_strategist_diagnosis_fa",
    "calibration_actions",
)
POSTMORTEM_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "headline_fa": {"type": "string"},
        "top_failure_patterns": {"type": "array", "items": {"type": "string"}},
        "bubble_herat_challenger_verdict_fa": {"type": "string"},
        "xau_strategist_diagnosis_fa": {"type": "string"},
        "calibration_actions": {"type": "array", "items": {"type": "string"}},
    },
    "required": list(POSTMORTEM_REQUIRED_KEYS),
}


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
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).strftime("%Y-%m-%d")


def _safe_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _opt_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _pct(numerator: Any, denominator: Any) -> float | None:
    try:
        num = float(numerator or 0)
        den = float(denominator or 0)
    except (TypeError, ValueError):
        return None
    if den <= 0.0:
        return None
    return round(100.0 * num / den, 1)


def init_postmortem_schema(db_path: Path | str = DEFAULT_NEWS_DB) -> None:
    """Ensure the ``weekly_post_mortems`` table exists in `news_intel.sqlite3`."""

    NewsIntelStore(db_path)  # Ensures the base WAL database & core tables exist
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS weekly_post_mortems (
                report_id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_epoch INTEGER NOT NULL,
                utc_date TEXT NOT NULL,
                model_id TEXT NOT NULL,
                status TEXT NOT NULL,
                headline_fa TEXT,
                top_failure_patterns_json TEXT,
                bubble_herat_challenger_verdict_fa TEXT,
                xau_strategist_diagnosis_fa TEXT,
                calibration_actions_json TEXT,
                summary_metrics_json TEXT,
                latency_ms INTEGER DEFAULT 0,
                est_cost_usd REAL DEFAULT 0.0,
                raw_response_json TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_weekly_post_mortems_ts
                ON weekly_post_mortems(ts_epoch DESC);
            """
        )
        conn.commit()
    finally:
        conn.close()


def _open_readonly(db_path: Path | str) -> sqlite3.Connection | None:
    """Read-only connection or ``None`` (missing/corrupt/locked files fail open)."""

    path = Path(db_path)
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    try:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
                (str(name),),
            ).fetchone()
            is not None
        )
    except sqlite3.Error:
        return False



def collect_scenario_metrics(
    scenario_db_path: Path | str = DEFAULT_SCENARIO_LEDGER_DB,
    *,
    since_epoch: int,
    until_epoch: int,
) -> dict[str, Any]:
    """Layer-1 scenario-ledger accuracy for the post-mortem window (read-only)."""

    metrics: dict[str, Any] = {
        "available": False,
        "total": 0,
        "matured": 0,
        "main_hit_pct": None,
        "top2_hit_pct": None,
        "in_main_band_pct": None,
        "mean_brier": None,
        "mean_anchor_err_toman": None,
        "mean_zero_err_toman": None,
        "by_horizon": [],
    }
    conn = _open_readonly(scenario_db_path)
    if conn is None or not _table_exists(conn, "scenario_forecasts"):
        if conn is not None:
            conn.close()
        return metrics
    try:
        rows = conn.execute(
            """
            SELECT horizon,
                   COUNT(*) AS total,
                   SUM(CASE WHEN matured_at_utc IS NOT NULL THEN 1 ELSE 0 END) AS matured,
                   SUM(CASE WHEN main_hit = 1 THEN 1 ELSE 0 END) AS main_hits,
                   SUM(CASE WHEN main_hit IN (0, 1) THEN 1 ELSE 0 END) AS main_graded,
                   SUM(CASE WHEN top2_hit = 1 THEN 1 ELSE 0 END) AS top2_hits,
                   SUM(CASE WHEN top2_hit IN (0, 1) THEN 1 ELSE 0 END) AS top2_graded,
                   SUM(CASE WHEN in_main_band = 1 THEN 1 ELSE 0 END) AS band_hits,
                   SUM(CASE WHEN in_main_band IN (0, 1) THEN 1 ELSE 0 END) AS band_graded,
                   AVG(scenario_brier) AS mean_brier,
                   AVG(anchor_abs_err_toman) AS mean_anchor_err_toman,
                   AVG(zero_abs_err_toman) AS mean_zero_err_toman
            FROM scenario_forecasts
            WHERE target_epoch >= ? AND target_epoch <= ?
            GROUP BY horizon
            ORDER BY horizon ASC
            """,
            (int(since_epoch), int(until_epoch)),
        ).fetchall()
    except sqlite3.Error:
        conn.close()
        return metrics
    conn.close()

    by_horizon: list[dict[str, Any]] = []
    totals = {
        "total": 0,
        "matured": 0,
        "main_hits": 0,
        "main_graded": 0,
        "top2_hits": 0,
        "top2_graded": 0,
        "band_hits": 0,
        "band_graded": 0,
    }
    brier_values: list[float] = []
    anchor_values: list[float] = []
    zero_values: list[float] = []
    for row in rows:
        by_horizon.append(
            {
                "horizon": str(row["horizon"]),
                "total": int(row["total"] or 0),
                "matured": int(row["matured"] or 0),
                "main_hit_pct": _pct(row["main_hits"], row["main_graded"]),
                "top2_hit_pct": _pct(row["top2_hits"], row["top2_graded"]),
                "in_main_band_pct": _pct(row["band_hits"], row["band_graded"]),
                "mean_brier": _opt_float(row["mean_brier"]),
                "mean_anchor_err_toman": _opt_float(row["mean_anchor_err_toman"]),
                "mean_zero_err_toman": _opt_float(row["mean_zero_err_toman"]),
            }
        )
        for key in totals:
            totals[key] += int(row[key] or 0)
        brier = _opt_float(row["mean_brier"])
        anchor = _opt_float(row["mean_anchor_err_toman"])
        zero = _opt_float(row["mean_zero_err_toman"])
        if brier is not None:
            brier_values.append(brier)
        if anchor is not None:
            anchor_values.append(anchor)
        if zero is not None:
            zero_values.append(zero)

    def _mean(values: Sequence[float]) -> float | None:
        return round(sum(values) / len(values), 4) if values else None

    metrics.update(
        {
            "available": bool(rows),
            "total": totals["total"],
            "matured": totals["matured"],
            "main_hit_pct": _pct(totals["main_hits"], totals["main_graded"]),
            "top2_hit_pct": _pct(totals["top2_hits"], totals["top2_graded"]),
            "in_main_band_pct": _pct(totals["band_hits"], totals["band_graded"]),
            "mean_brier": _mean(brier_values),
            "mean_anchor_err_toman": _mean(anchor_values),
            "mean_zero_err_toman": _mean(zero_values),
            "by_horizon": by_horizon,
        }
    )
    return metrics



def collect_xau_metrics(
    news_db_path: Path | str = DEFAULT_NEWS_DB,
    *,
    since_epoch: int,
    until_epoch: int,
) -> dict[str, Any]:
    """XAU strategist + second-opinion outcomes for the window (read-only)."""

    metrics: dict[str, Any] = {
        "available": False,
        "outcomes": [],
        "second_opinions": {
            "total": 0,
            "by_agreement": {},
            "graded": 0,
            "hits": 0,
            "hit_pct": None,
        },
    }
    conn = _open_readonly(news_db_path)
    if conn is None:
        return metrics
    try:
        if _table_exists(conn, "xau_strategist_outcomes"):
            metrics["available"] = True
            try:
                rows = conn.execute(
                    """
                    SELECT symbol, horizon_label,
                           COUNT(*) AS total,
                           SUM(CASE WHEN actual_outcome IN ('INCREASE', 'DECREASE', 'NO_EFFECT') THEN 1 ELSE 0 END) AS settled,
                           SUM(CASE WHEN ai_hit = 1 THEN 1 ELSE 0 END) AS hits,
                           SUM(CASE WHEN ai_hit IN (0, 1) THEN 1 ELSE 0 END) AS graded,
                           AVG(CASE WHEN return_bps IS NOT NULL THEN ABS(return_bps) END) AS mean_abs_bps
                    FROM xau_strategist_outcomes
                    WHERE target_epoch >= ? AND target_epoch <= ?
                    GROUP BY symbol, horizon_label
                    ORDER BY symbol ASC, horizon_label ASC
                    """,
                    (int(since_epoch), int(until_epoch)),
                ).fetchall()
            except sqlite3.Error:
                rows = []
            metrics["outcomes"] = [
                {
                    "symbol": str(row["symbol"]),
                    "horizon_label": str(row["horizon_label"]),
                    "total": int(row["total"] or 0),
                    "settled": int(row["settled"] or 0),
                    "hits": int(row["hits"] or 0),
                    "graded": int(row["graded"] or 0),
                    "hit_pct": _pct(row["hits"], row["graded"]),
                    "mean_abs_bps": _opt_float(row["mean_abs_bps"]),
                }
                for row in rows
            ]

        if _table_exists(conn, "xau_second_opinions"):
            try:
                agreement_rows = conn.execute(
                    """
                    SELECT agreement_state, COUNT(*) AS total
                    FROM xau_second_opinions
                    WHERE ts_epoch >= ? AND ts_epoch <= ?
                    GROUP BY agreement_state
                    """,
                    (int(since_epoch), int(until_epoch)),
                ).fetchall()
            except sqlite3.Error:
                agreement_rows = []
            by_agreement = {
                str(row["agreement_state"]): int(row["total"] or 0)
                for row in agreement_rows
            }
            graded = 0
            hits = 0
            if _table_exists(conn, "xau_second_opinion_outcomes"):
                try:
                    hit_row = conn.execute(
                        """
                        SELECT SUM(CASE WHEN ai_hit = 1 THEN 1 ELSE 0 END) AS hits,
                               SUM(CASE WHEN ai_hit IN (0, 1) THEN 1 ELSE 0 END) AS graded
                        FROM xau_second_opinion_outcomes
                        WHERE target_epoch >= ? AND target_epoch <= ?
                        """,
                        (int(since_epoch), int(until_epoch)),
                    ).fetchone()
                except sqlite3.Error:
                    hit_row = None
                if hit_row is not None:
                    hits = int(hit_row["hits"] or 0)
                    graded = int(hit_row["graded"] or 0)
            metrics["second_opinions"] = {
                "total": sum(by_agreement.values()),
                "by_agreement": by_agreement,
                "graded": graded,
                "hits": hits,
                "hit_pct": _pct(hits, graded),
            }
    finally:
        conn.close()
    return metrics


def collect_shadow_metrics(
    shadow_db_path: Path | str = DEFAULT_SHADOW_BUBBLE_DB,
) -> dict[str, Any]:
    """Non-binding Shadow Bubble & Herat challenger scorecard (read-only)."""

    try:
        summary = build_shadow_bubble_dashboard_summary(shadow_db_path)
    except Exception:  # noqa: BLE001 - the post-mortem must never fail on a challenger DB
        return {"available": False, "scorecard": [], "latest_by_role": {}}
    return {
        "available": bool(summary.get("available")),
        "last_run_utc": summary.get("last_run_utc"),
        "scorecard": list(summary.get("scorecard") or []),
        "latest_by_role": dict(summary.get("latest_by_role") or {}),
    }


def build_postmortem_metrics(
    *,
    news_db_path: Path | str = DEFAULT_NEWS_DB,
    scenario_db_path: Path | str = DEFAULT_SCENARIO_LEDGER_DB,
    shadow_db_path: Path | str = DEFAULT_SHADOW_BUBBLE_DB,
    now_epoch: int,
    window_sec: int = POSTMORTEM_WINDOW_SEC,
) -> dict[str, Any]:
    """Read-only seven-day metric digest handed to the post-mortem model."""

    until_epoch = int(now_epoch)
    since_epoch = until_epoch - int(window_sec)
    return {
        "window": {
            "since_utc": _utc_iso(since_epoch),
            "until_utc": _utc_iso(until_epoch),
            "window_days": round(int(window_sec) / 86400.0, 2),
        },
        "scenarios": collect_scenario_metrics(
            scenario_db_path, since_epoch=since_epoch, until_epoch=until_epoch
        ),
        "xau_strategist": collect_xau_metrics(
            news_db_path, since_epoch=since_epoch, until_epoch=until_epoch
        ),
        "shadow_bubble_herat": collect_shadow_metrics(shadow_db_path),
    }



def last_postmortem_epoch(db_path: Path | str = DEFAULT_NEWS_DB) -> int | None:
    """Epoch of the newest stored post-mortem report (``None`` when absent)."""

    conn = _open_readonly(db_path)
    if conn is None or not _table_exists(conn, "weekly_post_mortems"):
        if conn is not None:
            conn.close()
        return None
    try:
        row = conn.execute(
            "SELECT MAX(ts_epoch) AS last_ts FROM weekly_post_mortems"
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    last_ts = _opt_float(row["last_ts"]) if row is not None else None
    return int(last_ts) if last_ts else None


def should_run_post_mortem(
    db_path: Path | str = DEFAULT_NEWS_DB,
    *,
    now_epoch: int | None = None,
    force: bool = False,
    interval_sec: int = DEFAULT_POSTMORTEM_INTERVAL_SEC,
) -> tuple[bool, str]:
    """``(due, reason)`` for the weekly post-mortem (``force`` always wins)."""

    now_ts = int(now_epoch if now_epoch is not None else time.time())
    if force:
        return True, "FORCED"
    last_ts = last_postmortem_epoch(db_path)
    if last_ts is None:
        return True, "SCHEDULED_FIRST_RUN"
    elapsed = max(0, now_ts - last_ts)
    if elapsed < max(int(interval_sec), 1):
        return False, f"COOLDOWN:{elapsed}"
    return True, "SCHEDULED_WEEKLY"


def verify_postmortem_report(
    decoded: Mapping[str, Any] | Any,
) -> tuple[bool, list[str], dict[str, Any]]:
    """Validate the five required post-mortem keys and normalise their values."""

    reasons: list[str] = []
    meta: dict[str, Any] = {}
    if not isinstance(decoded, Mapping):
        return False, ["decoded: not a JSON object"], meta

    missing = [key for key in POSTMORTEM_REQUIRED_KEYS if key not in decoded]
    if missing:
        reasons.append("missing_keys: " + ",".join(missing))

    headline = str(decoded.get("headline_fa") or "").strip()
    meta["headline_fa"] = headline[:240]
    if not headline:
        reasons.append("headline_fa: empty text")

    for list_key in ("top_failure_patterns", "calibration_actions"):
        raw = decoded.get(list_key)
        items: list[str] = []
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            for item in raw:
                text = str(item or "").strip()
                if text:
                    items.append(text[:240])
        elif isinstance(raw, str) and raw.strip():
            items = [raw.strip()[:240]]
        if not items:
            reasons.append(f"{list_key}: empty or invalid list")
        meta[list_key] = items[:POSTMORTEM_MAX_LIST_ITEMS]

    for text_key in (
        "bubble_herat_challenger_verdict_fa",
        "xau_strategist_diagnosis_fa",
    ):
        text = str(decoded.get(text_key) or "").strip()
        meta[text_key] = text[:400]
        if not text:
            reasons.append(f"{text_key}: empty text")
    return (not reasons), reasons, meta


def _postmortem_prompt(metrics: Mapping[str, Any]) -> tuple[str, str]:
    """Deterministic (system, user) prompt pair for the weekly post-mortem."""

    system_prompt = (
        "You are the weekly post-mortem analyst for a Persian-first gold trading\n"
        "intelligence system. You receive a READ-ONLY seven-day metric digest:\n"
        "Layer-1 scenario-ledger accuracy, XAU strategist (Gemini 4 Neon) outcomes,\n"
        "the XAU second-opinion (Claude Haiku) auditor record, and the NON-BINDING\n"
        "Shadow Bubble & Herat challenger scorecard (claude-haiku-5.5 vs gpt-6-luna\n"
        "against the deterministic Layer-1 baseline).\n"
        "Rules:\n"
        "- Diagnose real failure patterns only from the metrics; never invent numbers.\n"
        "- The shadow challengers are advisory: recommend a calibration action only\n"
        "  when their tracked error is genuinely smaller than the Layer-1 baseline.\n"
        "- Every field must be Persian (fa); be specific and short.\n"
        "- top_failure_patterns: 2-5 concrete patterns. calibration_actions: 2-4\n"
        "  concrete, reversible actions with the metric they must improve.\n"
        "Return exactly one JSON object with these 5 keys and nothing else:\n"
        '{"headline_fa":"","top_failure_patterns":[""],'
        '"bubble_herat_challenger_verdict_fa":"","xau_strategist_diagnosis_fa":"",'
        '"calibration_actions":[""]}\n'
        "No markdown, no commentary outside the JSON."
    )
    return system_prompt, json.dumps(dict(metrics), ensure_ascii=False)


def _call_postmortem(
    metrics: Mapping[str, Any],
    *,
    api_key: str,
    call_fn: Callable[..., Any] | None = None,
    model_id: str = POSTMORTEM_MODEL_ID,
    timeout_sec: int = POSTMORTEM_TIMEOUT_SEC,
) -> tuple[dict[str, Any] | None, dict[str, Any], str | None, int]:
    """One fail-open Gemini post-mortem call ``(decoded, tokens, error, latency_ms)``."""

    system_prompt, user_content = _postmortem_prompt(metrics)
    runner: Callable[..., Any] = call_fn or call_gemini_json
    started = time.monotonic()
    try:
        decoded, tokens, err = runner(
            system_prompt=system_prompt,
            user_content=user_content,
            api_key=str(api_key or ""),
            model_id=str(model_id),
            response_schema=dict(POSTMORTEM_RESPONSE_SCHEMA),
            temperature=0.20,
            max_output_tokens=POSTMORTEM_MAX_OUTPUT_TOKENS,
            thinking_level=POSTMORTEM_THINKING_LEVEL,
            timeout_sec=max(int(timeout_sec or POSTMORTEM_TIMEOUT_SEC), 20),
        )
    except Exception as exc:  # noqa: BLE001 - the post-mortem must never break a daemon
        latency_ms = int((time.monotonic() - started) * 1000)
        return None, {}, f"{type(exc).__name__}: {str(exc)[:160]}", latency_ms
    latency_ms = int((time.monotonic() - started) * 1000)
    token_map = dict(tokens) if isinstance(tokens, Mapping) else {}
    return decoded, token_map, err, latency_ms



def _record_postmortem_usage(
    news_db_path: Path | str,
    *,
    now_ts: int,
    tokens: Mapping[str, Any],
    latency_ms: int,
    status: str,
    error_text: str,
) -> None:
    """Fail-open ``news_api_usage`` bookkeeping for one Gemini post-mortem call."""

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
            model_id=POSTMORTEM_MODEL_ID,
        )
    except (sqlite3.Error, OSError, ValueError, TypeError):
        pass


def _insert_postmortem(
    news_db_path: Path | str,
    *,
    now_ts: int,
    status: str,
    meta: Mapping[str, Any],
    metrics: Mapping[str, Any],
    latency_ms: int,
    est_cost_usd: float,
    raw_json: str,
) -> int | None:
    """Append one report row (``None`` on any SQLite failure)."""

    try:
        conn = sqlite3.connect(str(news_db_path), timeout=30.0)
    except sqlite3.Error:
        return None
    try:
        cur = conn.execute(
            """
            INSERT INTO weekly_post_mortems (
                ts_epoch, utc_date, model_id, status, headline_fa,
                top_failure_patterns_json, bubble_herat_challenger_verdict_fa,
                xau_strategist_diagnosis_fa, calibration_actions_json,
                summary_metrics_json, latency_ms, est_cost_usd, raw_response_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(now_ts),
                _utc_date(now_ts),
                POSTMORTEM_MODEL_ID,
                str(status),
                str(meta.get("headline_fa") or ""),
                json.dumps(list(meta.get("top_failure_patterns") or []), ensure_ascii=False),
                str(meta.get("bubble_herat_challenger_verdict_fa") or ""),
                str(meta.get("xau_strategist_diagnosis_fa") or ""),
                json.dumps(list(meta.get("calibration_actions") or []), ensure_ascii=False),
                json.dumps(dict(metrics), ensure_ascii=False),
                int(latency_ms),
                round(float(est_cost_usd), 6),
                str(raw_json or "")[:40000],
            ),
        )
        conn.commit()
        return int(cur.lastrowid)
    except (sqlite3.Error, ValueError, TypeError):
        return None
    finally:
        conn.close()


def _row_to_report(row: sqlite3.Row) -> dict[str, Any]:
    """JSON-safe projection of one stored post-mortem row."""

    def _load_list(raw: Any) -> list[str]:
        if not raw:
            return []
        try:
            value = json.loads(str(raw))
        except (json.JSONDecodeError, TypeError, ValueError):
            return []
        return [str(item) for item in value] if isinstance(value, list) else []

    try:
        metrics = json.loads(str(row["summary_metrics_json"] or "{}"))
    except (json.JSONDecodeError, TypeError, ValueError):
        metrics = {}
    return {
        "report_id": int(row["report_id"]),
        "ts_epoch": int(row["ts_epoch"]),
        "ts_utc": _utc_iso(int(row["ts_epoch"])),
        "utc_date": str(row["utc_date"]),
        "model_id": str(row["model_id"]),
        "status": str(row["status"]),
        "headline_fa": str(row["headline_fa"] or ""),
        "top_failure_patterns": _load_list(row["top_failure_patterns_json"]),
        "bubble_herat_challenger_verdict_fa": str(
            row["bubble_herat_challenger_verdict_fa"] or ""
        ),
        "xau_strategist_diagnosis_fa": str(row["xau_strategist_diagnosis_fa"] or ""),
        "calibration_actions": _load_list(row["calibration_actions_json"]),
        "summary_metrics": metrics if isinstance(metrics, dict) else {},
        "latency_ms": int(row["latency_ms"] or 0),
        "est_cost_usd": round(_safe_float(row["est_cost_usd"], 0.0), 6),
    }



def build_weekly_post_mortem_summary(
    news_db_path: Path | str = DEFAULT_NEWS_DB,
    *,
    as_of_epoch: int | None = None,
) -> dict[str, Any]:
    """Read-only dashboard block: latest report + the recent report list."""

    path = Path(news_db_path)
    now_ts = int(as_of_epoch if as_of_epoch is not None else time.time())
    summary: dict[str, Any] = {
        "available": False,
        "model_id": POSTMORTEM_MODEL_ID,
        "interval_sec": DEFAULT_POSTMORTEM_INTERVAL_SEC,
        "generated_utc": _utc_iso(now_ts),
        "last_run_utc": None,
        "latest": None,
        "recent_reports": [],
    }
    conn = _open_readonly(path)
    if conn is None or not _table_exists(conn, "weekly_post_mortems"):
        if conn is not None:
            conn.close()
        return summary
    try:
        rows = conn.execute(
            """
            SELECT * FROM weekly_post_mortems
            WHERE ts_epoch <= ?
            ORDER BY ts_epoch DESC, report_id DESC
            LIMIT 8
            """,
            (now_ts,),
        ).fetchall()
    except sqlite3.Error:
        return summary
    finally:
        conn.close()

    reports = [_row_to_report(row) for row in rows]
    latest = next(
        (report for report in reports if report["status"] == "OK"),
        reports[0] if reports else None,
    )
    summary["available"] = latest is not None
    summary["recent_reports"] = reports
    summary["latest"] = latest
    summary["last_run_utc"] = latest.get("ts_utc") if latest else None
    if latest is not None:
        summary["headline_fa"] = latest["headline_fa"]
        summary["top_failure_patterns"] = latest["top_failure_patterns"]
        summary["bubble_herat_challenger_verdict_fa"] = latest[
            "bubble_herat_challenger_verdict_fa"
        ]
        summary["xau_strategist_diagnosis_fa"] = latest["xau_strategist_diagnosis_fa"]
        summary["calibration_actions"] = latest["calibration_actions"]
        summary["summary_metrics"] = latest["summary_metrics"]
        summary["status"] = latest["status"]
        summary["est_cost_usd"] = latest["est_cost_usd"]
    return summary



def run_weekly_post_mortem_cycle(
    *,
    news_db_path: Path | str = DEFAULT_NEWS_DB,
    scenario_db_path: Path | str = DEFAULT_SCENARIO_LEDGER_DB,
    shadow_db_path: Path | str = DEFAULT_SHADOW_BUBBLE_DB,
    latest_json_path: Path | str = DEFAULT_POSTMORTEM_LATEST_JSON,
    env_path: Path | str = DEFAULT_NEWS_ENV_PATH,
    now_epoch: int | None = None,
    force: bool = False,
    window_sec: int = POSTMORTEM_WINDOW_SEC,
    call_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run the weekly post-mortem when due (or ``force``) and refresh the JSON.

    Gemini free-credit budget exhaustion blocks routine runs only: ``force``
    always runs so an operator can still ask for a report on demand.
    """

    now_ts = int(now_epoch if now_epoch is not None else time.time())
    init_postmortem_schema(news_db_path)
    due, trigger_reason = should_run_post_mortem(
        news_db_path, now_epoch=now_ts, force=force
    )

    status = f"SKIPPED:{trigger_reason}"
    report_id: int | None = None
    est_cost = 0.0
    latency_ms = 0
    analyzed = 0
    metrics: dict[str, Any] = {}

    if due and not force:
        budget = get_gemini_daily_spend_usd(news_db_path, utc_date=_utc_date(now_ts))
        if not bool(budget.get("budget_available")):
            due = False
            trigger_reason = "GEMINI_DAILY_BUDGET_REACHED"
            status = f"SKIPPED:{trigger_reason}"

    if due:
        metrics = build_postmortem_metrics(
            news_db_path=news_db_path,
            scenario_db_path=scenario_db_path,
            shadow_db_path=shadow_db_path,
            now_epoch=now_ts,
            window_sec=window_sec,
        )
        api_key = ""
        try:
            api_key = str(load_gemini_api_key(env_path) or "")
        except Exception:  # noqa: BLE001 - a missing key only skips this cycle
            api_key = ""
        if not api_key:
            status = "SKIPPED_NO_API_KEY"
        else:
            decoded, tokens, err, latency_ms = _call_postmortem(
                metrics, api_key=api_key, call_fn=call_fn
            )
            est_cost = estimate_call_cost_usd(
                POSTMORTEM_MODEL_ID,
                prompt_tokens=int(_safe_float(tokens.get("prompt_tokens"), 0.0)),
                candidates_tokens=int(
                    _safe_float(tokens.get("candidates_tokens"), 0.0)
                ),
                thoughts_tokens=int(_safe_float(tokens.get("thoughts_tokens"), 0.0)),
            )
            ok = False
            reasons: list[str] = []
            meta: dict[str, Any] = {}
            if err is None and isinstance(decoded, Mapping):
                ok, reasons, meta = verify_postmortem_report(decoded)
            elif err is None:
                err = "invalid_json_payload"

            final_status = "OK" if ok else ("ERROR" if err is not None else "REJECTED")
            error_text = (
                "" if ok else (str(err) if err is not None else "; ".join(reasons))
            )
            raw_json = (
                json.dumps(decoded, ensure_ascii=False)
                if isinstance(decoded, Mapping)
                else ""
            )
            report_id = _insert_postmortem(
                news_db_path,
                now_ts=now_ts,
                status=final_status,
                meta=meta,
                metrics=metrics,
                latency_ms=latency_ms,
                est_cost_usd=est_cost,
                raw_json=raw_json,
            )
            _record_postmortem_usage(
                news_db_path,
                now_ts=now_ts,
                tokens=tokens,
                latency_ms=latency_ms,
                status="OK" if ok else "ERROR",
                error_text=error_text,
            )
            status = final_status if report_id is not None else "ERROR:PERSIST"
            if ok:
                analyzed = 1

    summary = build_weekly_post_mortem_summary(news_db_path, as_of_epoch=now_ts)
    summary["last_cycle"] = {
        "due": due,
        "trigger_reason": trigger_reason,
        "status": status,
        "report_id": report_id,
        "analyzed": analyzed,
        "latency_ms": latency_ms,
        "est_cost_usd": round(float(est_cost), 6),
        "window": metrics.get("window") if metrics else None,
    }
    try:
        _atomic_write_json(latest_json_path, summary)
    except OSError:
        pass
    return summary

