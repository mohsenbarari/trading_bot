"""Signal bus, scenario ledger, and atomic JSON helpers for the pod bus.

Every external SQLite database is opened read-only (``mode=ro`` with an
``immutable=1`` fallback). Only the two pod-orchestrator stores below are
written to, and they always live inside ``output_dir``.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Mapping, Sequence

import numpy as np

from core.market_intelligence.pod_orchestrator.contracts import (
    HORIZON_MINUTES,
    POD_HORIZONS,
    SCENARIO_IDS,
    SCHEMA_VERSION,
    HorizonScenarioPack,
    PodHealth,
    PodSignal,
    ScenarioItem,
    epoch_to_utc_iso,
    is_tehran_abshodeh_open,
    normalize_probabilities,
    utc_now_iso,
)

BPS = 10_000.0
SETTLE_MATCH_TOLERANCE_SECONDS = 600
BAR_SHIFT_SECONDS_5M = 300
CLOSED_MARKET_WINNING_ID = "MARKET_CLOSED"


def open_readonly_sqlite(
    path: Path | str, probe_sql: str | None = None
) -> sqlite3.Connection:
    """Open an external SQLite store strictly read-only.

    ``mode=ro`` is tried first (correct for WAL stores that still have their
    sidecars); ``mode=ro&immutable=1`` is the fallback for frozen snapshots
    that are mounted read-only without ``-shm``/``-wal`` sidecars.
    """

    db_path = Path(path)
    if not db_path.exists():
        raise FileNotFoundError(f"missing sqlite store: {db_path}")

    last_error: Exception | None = None
    for uri in (
        f"file:{db_path}?mode=ro",
        f"file:{db_path}?mode=ro&immutable=1",
    ):
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(uri, uri=True, timeout=2.0)
            connection.row_factory = sqlite3.Row
            if probe_sql:
                connection.execute(probe_sql).fetchall()
            return connection
        except (sqlite3.Error, OSError) as exc:
            last_error = exc
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
    raise sqlite3.OperationalError(
        f"cannot open read-only sqlite store {db_path}: {last_error}"
    )


def write_json_atomic(path: Path | str, payload: Any) -> Path:
    """Write JSON atomically (``.tmp`` in the same directory, then replace)."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f"{target.name}.tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    with open(tmp_path, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, target)
    return target


def _connect_writable(db_path: Path | str) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path), timeout=15.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    return connection


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


_POD_SIGNAL_COLUMNS: tuple[str, ...] = (
    "schema_version",
    "tick_epoch",
    "pod_name",
    "horizon",
    "status",
    "direction",
    "strength",
    "confidence",
    "pred_bps",
    "pred_toman",
    "p10_bps",
    "p50_bps",
    "p90_bps",
    "regime",
    "source_bar_epoch",
    "freshness_sec",
    "latency_ms",
    "evidence_json",
)

_POD_HEALTH_COLUMNS: tuple[str, ...] = (
    "tick_epoch",
    "pod_name",
    "label_fa",
    "role_fa",
    "status",
    "optional",
    "last_tick_epoch",
    "last_ok_epoch",
    "freshness_sec",
    "latency_ms",
    "error_msg",
    "version",
)


class SignalBusStore:
    """Append-only pod signal/health bus backed by a local SQLite store."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._conn = _connect_writable(self.db_path)
        self._create_schema()

    def _create_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS pod_signals (
                schema_version TEXT NOT NULL,
                tick_epoch INTEGER NOT NULL,
                pod_name TEXT NOT NULL,
                horizon TEXT NOT NULL,
                status TEXT NOT NULL,
                direction TEXT NOT NULL,
                strength REAL NOT NULL,
                confidence REAL NOT NULL,
                pred_bps REAL NOT NULL,
                pred_toman REAL NOT NULL,
                p10_bps REAL NOT NULL,
                p50_bps REAL NOT NULL,
                p90_bps REAL NOT NULL,
                regime TEXT NOT NULL,
                source_bar_epoch INTEGER NOT NULL,
                freshness_sec INTEGER NOT NULL,
                latency_ms REAL NOT NULL,
                evidence_json TEXT NOT NULL,
                PRIMARY KEY (tick_epoch, pod_name, horizon)
            );
            CREATE TABLE IF NOT EXISTS pod_health (
                tick_epoch INTEGER NOT NULL,
                pod_name TEXT NOT NULL,
                label_fa TEXT NOT NULL,
                role_fa TEXT NOT NULL,
                status TEXT NOT NULL,
                optional INTEGER NOT NULL,
                last_tick_epoch INTEGER NOT NULL,
                last_ok_epoch INTEGER,
                freshness_sec INTEGER NOT NULL,
                latency_ms REAL NOT NULL,
                error_msg TEXT NOT NULL,
                version TEXT NOT NULL,
                PRIMARY KEY (tick_epoch, pod_name)
            );
            CREATE INDEX IF NOT EXISTS idx_pod_signals_pod
                ON pod_signals (pod_name, horizon, tick_epoch);
            """
        )
        self._conn.commit()

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass

    def __enter__(self) -> "SignalBusStore":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # -- writes ------------------------------------------------------------
    def publish_tick(
        self,
        tick_epoch: int,
        signals: Sequence[PodSignal],
        health: Sequence[PodHealth],
        *,
        bus_json_path: Path | str | None = None,
    ) -> None:
        tick = int(tick_epoch)
        signal_rows: list[tuple[Any, ...]] = []
        for signal in signals:
            row = signal.to_dict()
            signal_rows.append(
                (
                    str(row["schema_version"]),
                    tick,
                    str(row["pod_name"]),
                    str(row["horizon"]),
                    str(row["status"]),
                    str(row["direction"]),
                    float(row["strength"]),
                    float(row["confidence"]),
                    float(row["pred_bps"]),
                    float(row["pred_toman"]),
                    float(row["p10_bps"]),
                    float(row["p50_bps"]),
                    float(row["p90_bps"]),
                    str(row["regime"]),
                    int(row["source_bar_epoch"]),
                    int(row["freshness_sec"]),
                    float(row["latency_ms"]),
                    json.dumps(row["evidence"], ensure_ascii=False, default=str),
                )
            )
        health_rows: list[tuple[Any, ...]] = []
        for item in health:
            row = item.to_dict()
            health_rows.append(
                (
                    tick,
                    str(row["pod_name"]),
                    str(row["label_fa"]),
                    str(row["role_fa"]),
                    str(row["status"]),
                    int(bool(row["optional"])),
                    int(row["last_tick_epoch"]),
                    None if row["last_ok_epoch"] is None else int(row["last_ok_epoch"]),
                    int(row["freshness_sec"]),
                    float(row["latency_ms"]),
                    str(row["error_msg"]),
                    str(row["version"]),
                )
            )
        placeholders = ", ".join("?" for _ in _POD_SIGNAL_COLUMNS)
        health_placeholders = ", ".join("?" for _ in _POD_HEALTH_COLUMNS)
        with self._conn:
            if signal_rows:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO pod_signals "
                    f"({', '.join(_POD_SIGNAL_COLUMNS)}) VALUES ({placeholders})",
                    signal_rows,
                )
            if health_rows:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO pod_health "
                    f"({', '.join(_POD_HEALTH_COLUMNS)}) "
                    f"VALUES ({health_placeholders})",
                    health_rows,
                )
        if bus_json_path is not None:
            write_json_atomic(
                bus_json_path,
                {
                    "schema_version": SCHEMA_VERSION,
                    "tick_epoch": tick,
                    "generated_at_utc": utc_now_iso(),
                    "signals": [item.to_dict() for item in signals],
                    "health": [item.to_dict() for item in health],
                },
            )

    # -- reads -------------------------------------------------------------
    def latest_tick_epoch(self) -> int | None:
        row = self._conn.execute(
            "SELECT MAX(tick_epoch) AS tick FROM pod_signals"
        ).fetchone()
        return None if row is None or row["tick"] is None else int(row["tick"])

    def read_tick(
        self, tick_epoch: int
    ) -> tuple[list[PodSignal], list[PodHealth]]:
        tick = int(tick_epoch)
        signals = [
            PodSignal.from_dict({**dict(row), "evidence": row["evidence_json"]})
            for row in self._conn.execute(
                "SELECT * FROM pod_signals WHERE tick_epoch = ? "
                "ORDER BY pod_name, horizon",
                (tick,),
            ).fetchall()
        ]
        health = [
            PodHealth.from_dict(dict(row))
            for row in self._conn.execute(
                "SELECT * FROM pod_health WHERE tick_epoch = ? ORDER BY pod_name",
                (tick,),
            ).fetchall()
        ]
        return signals, health


# ---------------------------------------------------------------------------
# Scenario ledger
# ---------------------------------------------------------------------------

_FORECAST_UPSERT_COLUMNS: tuple[str, ...] = (
    "horizon",
    "minutes",
    "target_epoch",
    "crosses_overnight",
    "origin_abshodeh_toman",
    "origin_parity_toman",
    "origin_herat_toman",
    "origin_xauusd",
    "start_bubble_bps",
    "anchor_price_toman",
    "bubble_only_price_toman",
    "dollar_implied_price_toman",
    "divergence_gap_toman",
    "conflict_state",
    "conflict_score",
    "consensus_direction",
    "main_scenario_id",
    "main_target_toman",
    "main_p10_toman",
    "main_p90_toman",
    "prob_main",
    "prob_alt",
    "prob_risk",
    "alt_target_toman",
    "risk_target_toman",
    "ai_mode",
    "ai_verified",
    "scenarios_json",
    "ai_narrative_json",
)


class ScenarioLedgerStore:
    """Issued-scenario ledger with strict, non-premature settlement."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._conn = _connect_writable(self.db_path)
        self._create_schema()

    def _create_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS scenario_runs (
                run_id INTEGER PRIMARY KEY AUTOINCREMENT,
                tick_epoch INTEGER,
                started_at_utc TEXT,
                finished_at_utc TEXT,
                status TEXT,
                ai_mode TEXT,
                ai_verified INTEGER,
                ai_model TEXT,
                gpu_latency_ms REAL,
                inserted_rows INTEGER,
                settled_rows INTEGER,
                message TEXT
            );
            CREATE TABLE IF NOT EXISTS scenario_forecasts (
                tick_epoch INTEGER NOT NULL,
                horizon TEXT NOT NULL,
                minutes INTEGER NOT NULL,
                target_epoch INTEGER NOT NULL,
                crosses_overnight INTEGER NOT NULL,
                origin_abshodeh_toman REAL NOT NULL,
                origin_parity_toman REAL NOT NULL,
                origin_herat_toman REAL NOT NULL,
                origin_xauusd REAL NOT NULL,
                start_bubble_bps REAL NOT NULL,
                anchor_price_toman REAL NOT NULL,
                bubble_only_price_toman REAL NOT NULL,
                dollar_implied_price_toman REAL NOT NULL,
                divergence_gap_toman REAL NOT NULL,
                conflict_state TEXT NOT NULL,
                conflict_score REAL NOT NULL,
                consensus_direction TEXT NOT NULL,
                main_scenario_id TEXT NOT NULL,
                main_target_toman REAL NOT NULL,
                main_p10_toman REAL NOT NULL,
                main_p90_toman REAL NOT NULL,
                prob_main REAL NOT NULL,
                prob_alt REAL NOT NULL,
                prob_risk REAL NOT NULL,
                alt_target_toman REAL NOT NULL,
                risk_target_toman REAL NOT NULL,
                ai_mode TEXT NOT NULL,
                ai_verified INTEGER NOT NULL,
                scenarios_json TEXT NOT NULL,
                ai_narrative_json TEXT NOT NULL,
                matured_at_utc TEXT,
                matched_bar_epoch INTEGER,
                actual_abshodeh_toman REAL,
                actual_herat_toman REAL,
                actual_xauusd REAL,
                actual_ret_bps REAL,
                winning_scenario_id TEXT,
                main_hit INTEGER,
                top2_hit INTEGER,
                in_main_band INTEGER,
                scenario_brier REAL,
                anchor_abs_err_toman REAL,
                zero_abs_err_toman REAL,
                PRIMARY KEY (tick_epoch, horizon)
            );
            CREATE INDEX IF NOT EXISTS idx_scenario_forecasts_target
                ON scenario_forecasts (target_epoch, matured_at_utc);
            """
        )
        self._conn.commit()

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass

    def __enter__(self) -> "ScenarioLedgerStore":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # -- writes ------------------------------------------------------------
    def record_run(
        self,
        *,
        tick_epoch: int | None = None,
        started_at_utc: str | None = None,
        finished_at_utc: str | None = None,
        status: str = "OK",
        ai_mode: str = "cpu",
        ai_verified: int = 0,
        ai_model: str = "",
        gpu_latency_ms: float = 0.0,
        inserted_rows: int = 0,
        settled_rows: int = 0,
        message: str = "",
    ) -> int:
        with self._conn:
            cursor = self._conn.execute(
                """
                INSERT INTO scenario_runs (
                    tick_epoch, started_at_utc, finished_at_utc, status, ai_mode,
                    ai_verified, ai_model, gpu_latency_ms, inserted_rows,
                    settled_rows, message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    None if tick_epoch is None else int(tick_epoch),
                    started_at_utc or utc_now_iso(),
                    finished_at_utc or utc_now_iso(),
                    str(status),
                    str(ai_mode),
                    int(bool(ai_verified)),
                    str(ai_model),
                    _safe_float(gpu_latency_ms),
                    int(inserted_rows),
                    int(settled_rows),
                    str(message),
                ),
            )
        return int(cursor.lastrowid or 0)

    def record_tick(
        self,
        tick_epoch: int,
        packs: Sequence[HorizonScenarioPack],
        *,
        ai_mode: str = "cpu",
        ai_verified: int = 0,
        ai_narrative: Mapping[str, Any] | None = None,
    ) -> int:
        tick = int(tick_epoch)
        narrative_json = json.dumps(
            dict(ai_narrative or {}), ensure_ascii=False, default=str
        )
        rows: list[tuple[Any, ...]] = []
        for pack in packs:
            main = pack.scenario(SCENARIO_IDS[0])
            alt = pack.scenario(SCENARIO_IDS[1])
            risk = pack.scenario(SCENARIO_IDS[2])
            probabilities = normalize_probabilities(
                [
                    main.probability if main else 0.0,
                    alt.probability if alt else 0.0,
                    risk.probability if risk else 0.0,
                ]
            )
            rows.append(
                (
                    tick,
                    *_forecast_values(
                        pack,
                        main,
                        alt,
                        risk,
                        probabilities,
                        ai_mode=ai_mode,
                        ai_verified=ai_verified,
                        narrative_json=narrative_json,
                    ),
                )
            )
        insert_columns = ("tick_epoch",) + _FORECAST_UPSERT_COLUMNS
        placeholders = ", ".join("?" for _ in insert_columns)
        updates = ", ".join(
            f"{column} = excluded.{column}"
            for column in _FORECAST_UPSERT_COLUMNS
            if column != "horizon"
        )
        with self._conn:
            self._conn.executemany(
                f"INSERT INTO scenario_forecasts ({', '.join(insert_columns)}) "
                f"VALUES ({placeholders}) "
                f"ON CONFLICT(tick_epoch, horizon) DO UPDATE SET {updates}",
                rows,
            )
        return len(rows)

    def update_tick_narrative(
        self,
        *,
        tick_epoch: int,
        scenarios: Sequence[HorizonScenarioPack | Mapping[str, Any]] | None = None,
        summary_by_horizon: Mapping[str, Mapping[str, Any]] | None = None,
        ai_mode: str | None = None,
        ai_verified: int | None = None,
        ai_narrative: Mapping[str, Any] | None = None,
    ) -> int:
        """Attach late Layer-2 narrative text to an already recorded tick.

        Phase 1 of ``run_pod_orchestrator.py`` publishes Layer-1 numbers
        immediately; a slow GPU narrative then lands here. Only narrative columns
        are written (``scenarios_json`` text fields, ``ai_narrative_json``,
        ``ai_mode``, ``ai_verified``): numeric predictions, origins, bands, the
        scenario targets, and every settlement column stay byte-identical to the
        Phase-1 row. Returns the number of scenario rows refreshed.
        """

        tick = int(tick_epoch)
        summaries = {
            str(horizon): dict(block or {})
            for horizon, block in (summary_by_horizon or {}).items()
        }
        narrative_payload = dict(ai_narrative or {})
        if summaries:
            horizons_block = dict(narrative_payload.get("horizons") or {})
            horizons_block.update(summaries)
            narrative_payload["horizons"] = horizons_block
        narrative_json = (
            None
            if ai_narrative is None and not summaries
            else json.dumps(narrative_payload, ensure_ascii=False, default=str)
        )

        scenario_rows: list[tuple[str, int, str]] = []
        for item in scenarios or []:
            if isinstance(item, HorizonScenarioPack):
                horizon = str(item.horizon)
                scenarios_payload: Any = [scenario.to_dict() for scenario in item.scenarios]
            elif isinstance(item, Mapping):
                horizon = str(item.get("horizon") or "")
                scenarios_payload = list(item.get("scenarios") or [])
            else:
                continue
            if not horizon:
                continue
            scenario_rows.append(
                (
                    json.dumps(scenarios_payload, ensure_ascii=False, default=str),
                    tick,
                    horizon,
                )
            )

        with self._conn:
            if scenario_rows:
                self._conn.executemany(
                    "UPDATE scenario_forecasts SET scenarios_json = ? "
                    "WHERE tick_epoch = ? AND horizon = ?",
                    scenario_rows,
                )
            if narrative_json is not None:
                assignments = ["ai_narrative_json = ?"]
                values: list[Any] = [narrative_json]
                if ai_mode is not None:
                    assignments.append("ai_mode = ?")
                    values.append(str(ai_mode))
                if ai_verified is not None:
                    assignments.append("ai_verified = ?")
                    values.append(int(bool(ai_verified)))
                self._conn.execute(
                    f"UPDATE scenario_forecasts SET {', '.join(assignments)} "
                    "WHERE tick_epoch = ?",
                    (*values, tick),
                )
        return len(scenario_rows)

    # -- settlement --------------------------------------------------------
    def settle_matured_scenarios(
        self, ohlcv_db_path: Path | str, now_epoch: int | None = None
    ) -> int:
        """Settle every matured forecast; never settle a target prematurely."""

        pending = self._conn.execute(
            "SELECT * FROM scenario_forecasts "
            "WHERE matured_at_utc IS NULL ORDER BY target_epoch ASC"
        ).fetchall()
        if not pending:
            return 0
        now = int(now_epoch if now_epoch is not None else time.time())
        targets = [int(row["target_epoch"]) for row in pending if row["target_epoch"]]
        if not targets:
            return 0
        try:
            connection = open_readonly_sqlite(
                ohlcv_db_path, probe_sql="SELECT 1 FROM rollup_bars LIMIT 1"
            )
        except (FileNotFoundError, sqlite3.Error):
            return 0
        try:
            window_lo = int(min(targets)) - 6 * 3600
            window_hi = int(max(targets)) + 6 * 3600
            absh_ep, absh_px = _read_5m_closes(
                connection,
                "ABSHODEH_PAPER_TOMORROW",
                window_lo,
                window_hi,
                max_close_epoch=now,
            )
            herat_ep, herat_px = _read_5m_closes(
                connection,
                "HERAT_PAPER_TOMORROW",
                window_lo,
                window_hi,
                max_close_epoch=now,
            )
            xau_ep, xau_px = _read_5m_closes(
                connection, "XAUUSD", window_lo, window_hi, max_close_epoch=now
            )
            latest_close = _latest_close_epoch(
                connection, "ABSHODEH_PAPER_TOMORROW", max_close_epoch=now
            )
        finally:
            connection.close()
        if absh_ep.size == 0:
            return 0

        updates: list[tuple[Any, ...]] = []
        for row in pending:
            payload = _settle_pending_row(
                dict(row),
                absh_ep=absh_ep,
                absh_px=absh_px,
                herat_ep=herat_ep,
                herat_px=herat_px,
                xau_ep=xau_ep,
                xau_px=xau_px,
                latest_close_epoch=latest_close,
                now_epoch=now,
            )
            if payload is None:
                continue
            updates.append((*payload, int(row["tick_epoch"]), str(row["horizon"])))
        if not updates:
            return 0
        assignments = ", ".join(f"{column} = ?" for column in _SETTLEMENT_COLUMNS)
        with self._conn:
            self._conn.executemany(
                f"UPDATE scenario_forecasts SET {assignments} "
                "WHERE tick_epoch = ? AND horizon = ?",
                updates,
            )
        return len(updates)

    # -- reads -------------------------------------------------------------
    def read_forecast(self, tick_epoch: int, horizon: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM scenario_forecasts WHERE tick_epoch = ? AND horizon = ?",
            (int(tick_epoch), str(horizon)),
        ).fetchone()
        return None if row is None else dict(row)

    def pending_targets(self) -> list[tuple[int, str, int]]:
        return [
            (int(row["tick_epoch"]), str(row["horizon"]), int(row["target_epoch"]))
            for row in self._conn.execute(
                "SELECT tick_epoch, horizon, target_epoch FROM scenario_forecasts "
                "WHERE matured_at_utc IS NULL ORDER BY target_epoch ASC"
            ).fetchall()
        ]

    # -- scoreboard --------------------------------------------------------
    def compute_scoreboard(self, lookback_hours: int = 168) -> dict[str, Any]:
        lookback = max(int(lookback_hours), 1)
        now = int(time.time())
        window_start = now - lookback * 3600
        rows = [
            dict(row)
            for row in self._conn.execute(
                "SELECT * FROM scenario_forecasts "
                "WHERE matured_at_utc IS NOT NULL "
                "AND actual_abshodeh_toman IS NOT NULL "
                "AND COALESCE(winning_scenario_id, '') != 'MARKET_CLOSED' "
                "AND tick_epoch >= ? "
                "ORDER BY tick_epoch DESC",
                (window_start,),
            ).fetchall()
        ]
        pending_row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM scenario_forecasts "
            "WHERE matured_at_utc IS NULL AND target_epoch <= ?",
            (now,),
        ).fetchone()
        closed_row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM scenario_forecasts "
            "WHERE winning_scenario_id = 'MARKET_CLOSED' AND tick_epoch >= ?",
            (window_start,),
        ).fetchone()
        board: dict[str, Any] = {
            "lookback_hours": lookback,
            "generated_at_utc": utc_now_iso(),
            "window_start_epoch": window_start,
            "settled": len(rows),
            "pending_matured": int(pending_row["n"] or 0),
            "closed_market_skipped": int(closed_row["n"] or 0),
            "overall": _aggregate_scoreboard(rows),
            "by_horizon": {
                horizon: _aggregate_scoreboard(
                    [row for row in rows if row["horizon"] == horizon]
                )
                for horizon in POD_HORIZONS
            },
            "by_conflict_state": {},
        }
        groups: dict[str, tuple[str, ...]] = {
            "ALIGNED": ("ALIGNED_BULL", "ALIGNED_BEAR"),
            "DIVERGENCE": (
                "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN",
                "DIVERGENCE_BUBBLE_DOWN_DOLLAR_UP",
            ),
            "NEUTRAL": ("NEUTRAL_RANGE",),
        }
        for name, states in groups.items():
            board["by_conflict_state"][name] = _aggregate_scoreboard(
                [row for row in rows if row["conflict_state"] in states]
            )
        return board



_SETTLEMENT_COLUMNS: tuple[str, ...] = (
    "matured_at_utc",
    "matched_bar_epoch",
    "actual_abshodeh_toman",
    "actual_herat_toman",
    "actual_xauusd",
    "actual_ret_bps",
    "winning_scenario_id",
    "main_hit",
    "top2_hit",
    "in_main_band",
    "scenario_brier",
    "anchor_abs_err_toman",
    "zero_abs_err_toman",
)


def _forecast_values(
    pack: HorizonScenarioPack,
    main: ScenarioItem | None,
    alt: ScenarioItem | None,
    risk: ScenarioItem | None,
    probabilities: Sequence[float],
    *,
    ai_mode: str,
    ai_verified: int,
    narrative_json: str,
) -> tuple[Any, ...]:
    """Flatten one scenario pack into the ledger's column order."""

    probs = list(probabilities) + [0.0] * (3 - len(probabilities))
    origin = _safe_float(pack.origin_abshodeh_toman)
    main_target = _safe_float(main.target_price_toman if main else origin) or origin
    main_p10 = _safe_float(main.p10_price_toman if main else origin) or origin
    main_p90 = _safe_float(main.p90_price_toman if main else origin) or origin
    return (
        str(pack.horizon),
        int(pack.minutes or HORIZON_MINUTES.get(pack.horizon, 60)),
        int(pack.target_epoch),
        int(bool(pack.crosses_overnight)),
        origin,
        _safe_float(pack.origin_parity_toman),
        _safe_float(pack.origin_herat_toman),
        _safe_float(pack.origin_xauusd),
        _safe_float(pack.start_bubble_bps),
        _safe_float(pack.anchor_price_toman) or origin,
        _safe_float(pack.bubble_only_price_toman) or origin,
        _safe_float(pack.dollar_implied_price_toman) or origin,
        _safe_float(pack.divergence_gap_toman),
        str(pack.conflict_state),
        _safe_float(pack.conflict_score),
        str(pack.consensus_direction),
        SCENARIO_IDS[0],
        main_target,
        min(main_p10, main_target),
        max(main_p90, main_target),
        float(probs[0]),
        float(probs[1]),
        float(probs[2]),
        _safe_float(alt.target_price_toman if alt else origin) or origin,
        _safe_float(risk.target_price_toman if risk else origin) or origin,
        str(ai_mode),
        int(bool(ai_verified)),
        json.dumps([item.to_dict() for item in pack.scenarios], ensure_ascii=False),
        narrative_json,
    )


def _read_5m_closes(
    connection: sqlite3.Connection,
    series_code: str,
    min_epoch: int,
    max_epoch: int,
    *,
    max_close_epoch: int | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Read 5m bars and shift bucket-start epochs to exact bar-close epochs.

    ``max_close_epoch`` clamps the feed to already-closed bars: an in-progress
    5m bucket (``bar_epoch + BAR_SHIFT_SECONDS_5M > max_close_epoch``) is never
    read, so a partial bar can never settle a matured scenario.
    """

    query_max_epoch = int(max_epoch)
    if max_close_epoch is not None:
        query_max_epoch = min(
            query_max_epoch, int(max_close_epoch) - BAR_SHIFT_SECONDS_5M
        )
    rows = connection.execute(
        """
        SELECT bar_epoch, close FROM rollup_bars
        WHERE timeframe = '5m' AND series_code = ?
          AND bar_epoch >= ? AND bar_epoch <= ?
        ORDER BY bar_epoch ASC
        """,
        (str(series_code), int(min_epoch), query_max_epoch),
    ).fetchall()
    if not rows:
        return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.float64)
    close_epochs = np.asarray(
        [int(row[0]) + BAR_SHIFT_SECONDS_5M for row in rows], dtype=np.int64
    )
    closes = np.asarray([_safe_float(row[1]) for row in rows], dtype=np.float64)
    valid = np.isfinite(closes) & (closes > 0.0)
    if max_close_epoch is not None:
        valid &= close_epochs <= int(max_close_epoch)
    return close_epochs[valid], closes[valid]


def _latest_close_epoch(
    connection: sqlite3.Connection,
    series_code: str,
    *,
    max_close_epoch: int | None = None,
) -> int:
    if max_close_epoch is not None:
        row = connection.execute(
            "SELECT MAX(bar_epoch) AS bar_epoch FROM rollup_bars "
            "WHERE timeframe = '5m' AND series_code = ? AND bar_epoch <= ?",
            (str(series_code), int(max_close_epoch) - BAR_SHIFT_SECONDS_5M),
        ).fetchone()
    else:
        row = connection.execute(
            "SELECT MAX(bar_epoch) AS bar_epoch FROM rollup_bars "
            "WHERE timeframe = '5m' AND series_code = ?",
            (str(series_code),),
        ).fetchone()
    if row is None or row["bar_epoch"] is None:
        return 0
    return int(row["bar_epoch"]) + BAR_SHIFT_SECONDS_5M


def _asof_price(
    close_epochs: np.ndarray, prices: np.ndarray, epoch: int
) -> float:
    """Latest observed price at or before ``epoch`` (causal as-of join)."""

    ep = np.asarray(close_epochs, dtype=np.int64)
    if ep.size == 0:
        return 0.0
    index = int(np.searchsorted(ep, int(epoch), side="right")) - 1
    if index < 0:
        return 0.0
    return _safe_float(prices[index])


def _match_close_index(
    close_epochs: np.ndarray,
    target_epoch: int,
    latest_close_epoch: int,
    tolerance_seconds: int = SETTLE_MATCH_TOLERANCE_SECONDS,
    now_epoch: int | None = None,
) -> int | None:
    """Strictly post-target close-epoch match (never premature, never early).

    Only bars whose close epoch is at or *after* ``target_epoch`` and within
    ``[0, tolerance]`` may settle a forecast.  Any bar strictly before the
    target is ignored, so a delayed feed can never settle a scenario on a
    pre-target price.  ``now_epoch`` is accepted for backwards compatibility of
    existing callers and is not needed by the strictly causal rule.
    """

    ep = np.asarray(close_epochs, dtype=np.int64)
    if ep.size == 0:
        return None
    target = int(target_epoch)
    if now_epoch is not None and int(now_epoch) < target:
        return None
    if int(latest_close_epoch) < target:
        return None
    diffs = ep - target
    tolerance = int(tolerance_seconds)
    if now_epoch is not None:
        post = np.flatnonzero((diffs >= 0) & (diffs <= tolerance) & (ep <= int(now_epoch)))
    else:
        post = np.flatnonzero((diffs >= 0) & (diffs <= tolerance))
    if post.size == 0:
        return None
    earliest = post[int(np.argmin(diffs[post]))]
    return int(earliest)


def _winning_scenario(
    scenarios: Sequence[ScenarioItem], actual_price_toman: float
) -> str:
    """Deterministic nearest-center winner across the three issued scenarios."""

    best_id = SCENARIO_IDS[0]
    best_distance = math.inf
    if actual_price_toman <= 0.0:
        return best_id
    for item in scenarios:
        center = _safe_float(item.target_price_toman)
        if center <= 0.0:
            continue
        distance = abs(math.log(actual_price_toman / center))
        if distance < best_distance - 1e-12:
            best_distance = distance
            best_id = str(item.scenario_id)
    return best_id



def _settle_pending_row(
    row: Mapping[str, Any],
    *,
    absh_ep: np.ndarray,
    absh_px: np.ndarray,
    herat_ep: np.ndarray,
    herat_px: np.ndarray,
    xau_ep: np.ndarray,
    xau_px: np.ndarray,
    latest_close_epoch: int,
    now_epoch: int,
) -> tuple[Any, ...] | None:
    """Settlement payload for one forecast row (``None`` = stay unsettled)."""

    target = int(row.get("target_epoch") or 0)
    if target <= 0:
        return None
    index = _match_close_index(
        absh_ep, target, latest_close_epoch, now_epoch=int(now_epoch)
    )
    if index is None:
        # Overnight gap: the market was closed across the whole horizon, so the
        # next session open would be a fake "move". Mark it as closed instead of
        # settling on a gap bar — but only once BOTH bar time and wall-clock time
        # passed the tolerance window, so a delayed feed can never settle early.
        if (
            int(latest_close_epoch) > target + SETTLE_MATCH_TOLERANCE_SECONDS
            and int(now_epoch) > target + SETTLE_MATCH_TOLERANCE_SECONDS
            and not is_tehran_abshodeh_open(target)
        ):
            return (
                epoch_to_utc_iso(now_epoch) or utc_now_iso(),
                None,
                None,
                None,
                None,
                None,
                CLOSED_MARKET_WINNING_ID,
                None,
                None,
                None,
                None,
                None,
                None,
            )
        return None
    matched_epoch = int(absh_ep[index])
    actual_absh = _safe_float(absh_px[index])
    if not math.isfinite(actual_absh) or actual_absh <= 0.0:
        return None

    origin = _safe_float(row.get("origin_abshodeh_toman"))
    anchor = _safe_float(row.get("anchor_price_toman")) or origin
    actual_herat = _asof_price(herat_ep, herat_px, matched_epoch)
    actual_xau = _asof_price(xau_ep, xau_px, matched_epoch)
    actual_ret_bps = BPS * math.log(actual_absh / origin) if origin > 0.0 else 0.0

    scenarios: list[ScenarioItem] = []
    try:
        raw_scenarios = json.loads(row.get("scenarios_json") or "[]")
        scenarios = [ScenarioItem.from_dict(item) for item in raw_scenarios]
    except (TypeError, ValueError):
        scenarios = []

    winner = _winning_scenario(scenarios, actual_absh)
    probabilities = {
        SCENARIO_IDS[0]: _safe_float(row.get("prob_main")),
        SCENARIO_IDS[1]: _safe_float(row.get("prob_alt")),
        SCENARIO_IDS[2]: _safe_float(row.get("prob_risk")),
    }
    brier = float(
        sum(
            (prob - (1.0 if scenario_id == winner else 0.0)) ** 2
            for scenario_id, prob in probabilities.items()
        )
    )
    main_hit = int(winner == SCENARIO_IDS[0])
    top2_hit = int(winner in (SCENARIO_IDS[0], SCENARIO_IDS[1]))
    main_p10 = _safe_float(row.get("main_p10_toman"))
    main_p90 = _safe_float(row.get("main_p90_toman"))
    in_main_band = int(
        (main_p10 <= actual_absh <= main_p90) if main_p10 > 0.0 and main_p90 > 0.0 else 0
    )
    anchor_abs_err = abs(anchor - actual_absh) if anchor > 0.0 else 0.0
    zero_abs_err = abs(origin - actual_absh) if origin > 0.0 else 0.0
    return (
        epoch_to_utc_iso(now_epoch) or utc_now_iso(),
        matched_epoch,
        actual_absh,
        actual_herat,
        actual_xau,
        actual_ret_bps,
        winner,
        main_hit,
        top2_hit,
        in_main_band,
        brier,
        anchor_abs_err,
        zero_abs_err,
    )


def _aggregate_scoreboard(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate settled rows into hit-rate / Brier / MAE statistics."""

    total = len(rows)
    empty: dict[str, Any] = {
        "n": 0,
        "main_hit_rate": None,
        "top2_hit_rate": None,
        "main_band_coverage": None,
        "mean_scenario_brier": None,
        "anchor_mae_toman": None,
        "zero_mae_toman": None,
        "anchor_skill_pct": None,
        "direction_accuracy": None,
        "direction_calls_scored": 0,
        "direction_calls_skipped_range": 0,
    }
    if total == 0:
        return empty

    def _mean(key: str) -> float | None:
        values = [
            _safe_float(row.get(key))
            for row in rows
            if row.get(key) is not None
        ]
        return float(np.mean(values)) if values else None

    anchor_mae = _mean("anchor_abs_err_toman")
    zero_mae = _mean("zero_abs_err_toman")
    skill: float | None = None
    if anchor_mae is not None and zero_mae is not None and zero_mae > 0.0:
        skill = float(100.0 * (1.0 - anchor_mae / zero_mae))

    direction_hits: list[float] = []
    committed_avoided = 0
    for row in rows:
        actual_ret = row.get("actual_ret_bps")
        if actual_ret is None:
            continue
        realised = _direction_word(_safe_float(actual_ret))
        if realised == "RANGE":
            continue
        called = str(row.get("consensus_direction") or "RANGE")
        if called == "RANGE":
            committed_avoided += 1
            continue
        direction_hits.append(1.0 if called == realised else 0.0)

    return {
        "n": total,
        "main_hit_rate": _mean("main_hit"),
        "top2_hit_rate": _mean("top2_hit"),
        "main_band_coverage": _mean("in_main_band"),
        "mean_scenario_brier": _mean("scenario_brier"),
        "anchor_mae_toman": anchor_mae,
        "zero_mae_toman": zero_mae,
        "anchor_skill_pct": skill,
        "direction_accuracy": (
            float(np.mean(direction_hits)) if direction_hits else None
        ),
        "direction_calls_scored": len(direction_hits),
        "direction_calls_skipped_range": committed_avoided,
    }


def _direction_word(bps: float, deadband_bps: float = 1.5) -> str:
    if bps > deadband_bps:
        return "UP"
    if bps < -deadband_bps:
        return "DOWN"
    return "RANGE"

