"""Independent live SQLite ledger & strictly causal auto-settler.

Invariant locks:
- Uses ``ON CONFLICT(origin_epoch) DO UPDATE ... WHERE outcome_status = 'PENDING'``
  so settled forecast rows are strictly immutable.
- Signed post-target lookup ONLY: earliest closed 15s tick inside
  ``[target_epoch, min(as_of_epoch, target_epoch + max_lag)]`` (never ``abs()``).
- Never emits ``NO_TARGET_BAR`` until ledger watermark ``max_tick_epoch`` reaches
  ``target_epoch + max_lag``.
- Marks targets falling outside Tehran open hours (09:00-22:00) as ``CLOSED_TARGET``.
- Zero imports from ``v4_brain``.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import sqlite3
import threading
from typing import Any, Final

import numpy as np
from scipy.stats import spearmanr

from .basis import HORIZON_STEPS, STEP_SEC
from .clock import tehran_clock_info

DEFAULT_LIVE_LEDGER_DB: Final[Path] = Path(
    "/srv/trading-bot/market-data/abshodeh-trajectory/trajectory_live.sqlite3"
)

_HORIZONS: Final[tuple[tuple[str, int, int], ...]] = (
    ("1m", 60, 3),
    ("3m", 180, 11),
    ("5m", 300, 19),
    ("10m", 600, 39),
    ("15m", 900, 59),
)


class LiveTrajectoryStore:
    """WAL-mode SQLite persistence & causal scorer for 15s live trajectory forecasts."""

    def __init__(self, db_path: Path | str = DEFAULT_LIVE_LEDGER_DB) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=15.0)
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA synchronous=NORMAL;")
        con.execute("PRAGMA busy_timeout=15000;")
        return con

    def _init_schema(self) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ticks_15s (
                        tick_epoch INTEGER PRIMARY KEY,
                        mid_px REAL NOT NULL,
                        spread_bps REAL NOT NULL,
                        pn_age_sec REAL NOT NULL,
                        offers_in_tick INTEGER NOT NULL,
                        active_json TEXT NOT NULL
                    )
                    """
                )
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS trajectory_forecasts (
                        origin_epoch INTEGER PRIMARY KEY,
                        origin_mid_px REAL NOT NULL,
                        model_version TEXT NOT NULL,
                        trained_epoch INTEGER NOT NULL,
                        signal_tier TEXT NOT NULL,
                        step_latency_ms REAL NOT NULL,
                        pred_1m_bps REAL NOT NULL,
                        pred_3m_bps REAL NOT NULL,
                        pred_5m_bps REAL NOT NULL,
                        pred_10m_bps REAL NOT NULL,
                        pred_15m_bps REAL NOT NULL,
                        p10_json TEXT NOT NULL,
                        p50_json TEXT NOT NULL,
                        p90_json TEXT NOT NULL,
                        hawkes_p50_json TEXT NOT NULL,
                        gru_p50_json TEXT NOT NULL,
                        active_patterns_json TEXT NOT NULL,
                        top_drivers_json TEXT NOT NULL,
                        outcome_status TEXT NOT NULL DEFAULT 'PENDING',
                        actual_1m_bps REAL,
                        actual_3m_bps REAL,
                        actual_5m_bps REAL,
                        actual_10m_bps REAL,
                        actual_15m_bps REAL,
                        path_rmse_bps REAL,
                        path_cov80 REAL,
                        settled_epoch INTEGER
                    )
                    """
                )
                con.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_traj_status_origin
                    ON trajectory_forecasts(outcome_status, origin_epoch)
                    """
                )
                con.commit()
            finally:
                con.close()

    def upsert_tick(
        self,
        tick_epoch: int,
        mid_px: float,
        spread_bps: float,
        pn_age_sec: float,
        offers_in_tick: int,
        active_dict: dict[str, Any],
    ) -> None:
        if not (math.isfinite(mid_px) and mid_px > 0.0):
            return
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    """
                    INSERT INTO ticks_15s
                        (tick_epoch, mid_px, spread_bps, pn_age_sec, offers_in_tick, active_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tick_epoch) DO UPDATE SET
                        mid_px = excluded.mid_px,
                        spread_bps = excluded.spread_bps,
                        pn_age_sec = excluded.pn_age_sec,
                        offers_in_tick = excluded.offers_in_tick,
                        active_json = excluded.active_json
                    """,
                    (
                        int(tick_epoch),
                        float(mid_px),
                        float(spread_bps) if math.isfinite(spread_bps) else 0.0,
                        float(pn_age_sec) if math.isfinite(pn_age_sec) else 0.0,
                        int(max(0, offers_in_tick)),
                        json.dumps(active_dict, ensure_ascii=False, separators=(",", ":")),
                    ),
                )
                con.commit()
            finally:
                con.close()

    def upsert_forecast(
        self,
        *,
        origin_epoch: int,
        origin_mid_px: float,
        model_version: str,
        trained_epoch: int,
        signal_tier: str,
        step_latency_ms: float,
        p10: np.ndarray | list[float],
        p50: np.ndarray | list[float],
        p90: np.ndarray | list[float],
        hawkes_p50: np.ndarray | list[float],
        gru_p50: np.ndarray | list[float],
        active_patterns: list[dict[str, Any]],
        top_drivers: list[dict[str, Any]],
    ) -> None:
        p10_l = [round(float(v), 3) for v in p10]
        p50_l = [round(float(v), 3) for v in p50]
        p90_l = [round(float(v), 3) for v in p90]
        hk_l = [round(float(v), 3) for v in hawkes_p50]
        gr_l = [round(float(v), 3) for v in gru_p50]
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    """
                    INSERT INTO trajectory_forecasts (
                        origin_epoch, origin_mid_px, model_version, trained_epoch,
                        signal_tier, step_latency_ms,
                        pred_1m_bps, pred_3m_bps, pred_5m_bps, pred_10m_bps, pred_15m_bps,
                        p10_json, p50_json, p90_json, hawkes_p50_json, gru_p50_json,
                        active_patterns_json, top_drivers_json, outcome_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')
                    ON CONFLICT(origin_epoch) DO UPDATE SET
                        origin_mid_px = excluded.origin_mid_px,
                        model_version = excluded.model_version,
                        trained_epoch = excluded.trained_epoch,
                        signal_tier = excluded.signal_tier,
                        step_latency_ms = excluded.step_latency_ms,
                        pred_1m_bps = excluded.pred_1m_bps,
                        pred_3m_bps = excluded.pred_3m_bps,
                        pred_5m_bps = excluded.pred_5m_bps,
                        pred_10m_bps = excluded.pred_10m_bps,
                        pred_15m_bps = excluded.pred_15m_bps,
                        p10_json = excluded.p10_json,
                        p50_json = excluded.p50_json,
                        p90_json = excluded.p90_json,
                        hawkes_p50_json = excluded.hawkes_p50_json,
                        gru_p50_json = excluded.gru_p50_json,
                        active_patterns_json = excluded.active_patterns_json,
                        top_drivers_json = excluded.top_drivers_json
                    WHERE outcome_status = 'PENDING'
                    """,
                    (
                        int(origin_epoch),
                        float(origin_mid_px),
                        str(model_version),
                        int(trained_epoch),
                        str(signal_tier),
                        float(step_latency_ms),
                        float(p50_l[3]),
                        float(p50_l[11]),
                        float(p50_l[19]),
                        float(p50_l[39]),
                        float(p50_l[59]),
                        json.dumps(p10_l, separators=(",", ":")),
                        json.dumps(p50_l, separators=(",", ":")),
                        json.dumps(p90_l, separators=(",", ":")),
                        json.dumps(hk_l, separators=(",", ":")),
                        json.dumps(gr_l, separators=(",", ":")),
                        json.dumps(active_patterns, ensure_ascii=False, separators=(",", ":")),
                        json.dumps(top_drivers, ensure_ascii=False, separators=(",", ":")),
                    ),
                )
                con.commit()
            finally:
                con.close()

    def settle_pending_forecasts(self, as_of_epoch: int) -> dict[str, int]:
        """Strictly causal settlement using signed post-target tick lookup only."""
        as_of = int(as_of_epoch)
        counts = {"settled": 0, "closed_target": 0, "no_target_bar": 0, "still_pending": 0}
        with self._lock:
            con = self._connect()
            try:
                wm_row = con.execute(
                    "SELECT MAX(tick_epoch) FROM ticks_15s WHERE tick_epoch <= ?",
                    (as_of,),
                ).fetchone()
                max_tick_ep = int(wm_row[0]) if wm_row and wm_row[0] is not None else -1

                pending_rows = con.execute(
                    """
                    SELECT origin_epoch, origin_mid_px, p10_json, p50_json, p90_json
                    FROM trajectory_forecasts
                    WHERE outcome_status = 'PENDING' AND (origin_epoch + 900) <= ?
                    ORDER BY origin_epoch ASC
                    LIMIT 500
                    """,
                    (as_of,),
                ).fetchall()

                for origin_ep_raw, origin_mid_raw, p10_j, p50_j, p90_j in pending_rows:
                    origin_ep = int(origin_ep_raw)
                    origin_mid = float(origin_mid_raw)
                    end_ep = origin_ep + 900

                    if not tehran_clock_info(end_ep).is_open:
                        con.execute(
                            """
                            UPDATE trajectory_forecasts
                            SET outcome_status = 'CLOSED_TARGET', settled_epoch = ?
                            WHERE origin_epoch = ? AND outcome_status = 'PENDING'
                            """,
                            (as_of, origin_ep),
                        )
                        counts["closed_target"] += 1
                        continue

                    if max_tick_ep < end_ep:
                        counts["still_pending"] += 1
                        continue

                    # Load closed ticks strictly in [origin_ep + 15, min(as_of, end_ep + 60)]
                    tick_rows = con.execute(
                        """
                        SELECT tick_epoch, mid_px FROM ticks_15s
                        WHERE tick_epoch >= ? AND tick_epoch <= ?
                        ORDER BY tick_epoch ASC
                        """,
                        (origin_ep + STEP_SEC, min(as_of, end_ep + 60)),
                    ).fetchall()
                    tick_eps = [int(r[0]) for r in tick_rows]
                    tick_pxs = [float(r[1]) for r in tick_rows]

                    def _find_post_target(target_ep: int, max_lag: int) -> float | None:
                        hi_ep = min(as_of, target_ep + max_lag)
                        for te, tp in zip(tick_eps, tick_pxs):
                            if te < target_ep:
                                continue
                            if te <= hi_ep:
                                return tp
                            break
                        return None

                    end_px = _find_post_target(end_ep, 60)
                    if end_px is None or not (math.isfinite(origin_mid) and origin_mid > 0.0):
                        if max_tick_ep >= end_ep + 60:
                            con.execute(
                                """
                                UPDATE trajectory_forecasts
                                SET outcome_status = 'NO_TARGET_BAR', settled_epoch = ?
                                WHERE origin_epoch = ? AND outcome_status = 'PENDING'
                                """,
                                (as_of, origin_ep),
                            )
                            counts["no_target_bar"] += 1
                        else:
                            counts["still_pending"] += 1
                        continue

                    actuals: dict[str, float | None] = {}
                    for h_label, h_sec, _ in _HORIZONS:
                        px = end_px if h_sec == 900 else _find_post_target(origin_ep + h_sec, 60)
                        if px is not None and px > 0.0:
                            actuals[h_label] = math.log(px / origin_mid) * 10_000.0
                        else:
                            actuals[h_label] = None

                    # Evaluate full 60-step curve RMSE and P10-P90 coverage
                    p10_arr = np.asarray(json.loads(p10_j), dtype=np.float64)
                    p50_arr = np.asarray(json.loads(p50_j), dtype=np.float64)
                    p90_arr = np.asarray(json.loads(p90_j), dtype=np.float64)
                    sq_errs: list[float] = []
                    hits: list[float] = []
                    for k in range(min(HORIZON_STEPS, len(p50_arr))):
                        tk = origin_ep + (k + 1) * STEP_SEC
                        px_k = _find_post_target(tk, 30)
                        if px_k is None or px_k <= 0.0:
                            continue
                        act_k = math.log(px_k / origin_mid) * 10_000.0
                        sq_errs.append((act_k - float(p50_arr[k])) ** 2)
                        hits.append(1.0 if float(p10_arr[k]) <= act_k <= float(p90_arr[k]) else 0.0)

                    path_rmse = float(math.sqrt(sum(sq_errs) / len(sq_errs))) if sq_errs else None
                    path_cov = float(sum(hits) / len(hits)) if hits else None

                    con.execute(
                        """
                        UPDATE trajectory_forecasts
                        SET outcome_status = 'SETTLED',
                            actual_1m_bps = ?,
                            actual_3m_bps = ?,
                            actual_5m_bps = ?,
                            actual_10m_bps = ?,
                            actual_15m_bps = ?,
                            path_rmse_bps = ?,
                            path_cov80 = ?,
                            settled_epoch = ?
                        WHERE origin_epoch = ? AND outcome_status = 'PENDING'
                        """,
                        (
                            actuals["1m"],
                            actuals["3m"],
                            actuals["5m"],
                            actuals["10m"],
                            actuals["15m"],
                            path_rmse,
                            path_cov,
                            as_of,
                            origin_ep,
                        ),
                    )
                    counts["settled"] += 1
                con.commit()
            finally:
                con.close()
        return counts

    def get_recent_ticks(self, since_epoch: int | None = None, limit: int = 360) -> list[dict[str, Any]]:
        with self._lock:
            con = self._connect()
            try:
                if since_epoch is not None:
                    rows = con.execute(
                        """
                        SELECT tick_epoch, mid_px, spread_bps, pn_age_sec, offers_in_tick
                        FROM ticks_15s
                        WHERE tick_epoch >= ?
                        ORDER BY tick_epoch DESC
                        LIMIT ?
                        """,
                        (int(since_epoch), int(limit)),
                    ).fetchall()
                else:
                    rows = con.execute(
                        """
                        SELECT tick_epoch, mid_px, spread_bps, pn_age_sec, offers_in_tick
                        FROM ticks_15s
                        ORDER BY tick_epoch DESC
                        LIMIT ?
                        """,
                        (int(limit),),
                    ).fetchall()
            finally:
                con.close()
        rows.reverse()
        return [
            {
                "tick_epoch": int(r[0]),
                "mid_px": float(r[1]),
                "spread_bps": round(float(r[2]), 2),
                "pn_age_sec": round(float(r[3]), 1),
                "offers_in_tick": int(r[4]),
            }
            for r in rows
        ]

    def get_ghost_forecast(self, now_epoch: int, target_age_sec: int = 300) -> dict[str, Any] | None:
        """Select the forecast closest to ``now_epoch - 300s`` inside ``[now-450, now-180]``."""
        target = int(now_epoch) - int(target_age_sec)
        lo = int(now_epoch) - 450
        hi = int(now_epoch) - 180
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    """
                    SELECT origin_epoch, origin_mid_px, signal_tier, p50_json
                    FROM trajectory_forecasts
                    WHERE origin_epoch BETWEEN ? AND ?
                    ORDER BY ABS(origin_epoch - ?) ASC
                    LIMIT 1
                    """,
                    (lo, hi, target),
                ).fetchone()
            finally:
                con.close()
        if not row:
            return None
        origin_ep = int(row[0])
        origin_mid = float(row[1])
        p50_bps = json.loads(row[3])
        p50_px = [round(origin_mid * math.exp(float(b) / 10_000.0)) for b in p50_bps]
        return {
            "origin_epoch": origin_ep,
            "origin_mid_px": origin_mid,
            "signal_tier": str(row[2]),
            "age_sec": int(now_epoch) - origin_ep,
            "p50_bps": p50_bps,
            "p50_price": p50_px,
        }

    def get_historical_forecast_trails(
        self,
        since_epoch: int,
        now_epoch: int,
    ) -> dict[str, list[list[float | int]]]:
        """Return realized past prediction points per lead horizon (``target_ep <= now_epoch``).

        Each row in ``trails[label]`` is ``[target_ep, origin_ep, p50_px, p10_px, p90_px]``.
        """
        s_ep = int(since_epoch)
        n_ep = int(now_epoch)
        trails: dict[str, list[list[float | int]]] = {h_label: [] for h_label, _, _ in _HORIZONS}
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    """
                    SELECT origin_epoch, origin_mid_px, p10_json, p50_json, p90_json
                    FROM trajectory_forecasts
                    WHERE origin_epoch >= ? AND origin_epoch <= ?
                    ORDER BY origin_epoch ASC
                    """,
                    (s_ep - 900, n_ep - 60),
                ).fetchall()
            finally:
                con.close()

        for origin_ep_raw, origin_mid_raw, p10_j, p50_j, p90_j in rows:
            origin_ep = int(origin_ep_raw)
            origin_mid = float(origin_mid_raw)
            if not (math.isfinite(origin_mid) and origin_mid > 0.0):
                continue
            p10_bps = json.loads(p10_j)
            p50_bps = json.loads(p50_j)
            p90_bps = json.loads(p90_j)
            for h_label, h_sec, step_idx in _HORIZONS:
                target_ep = origin_ep + h_sec
                if target_ep < s_ep or target_ep > n_ep:
                    continue
                if step_idx >= len(p50_bps):
                    continue
                p50_px = round(origin_mid * math.exp(float(p50_bps[step_idx]) / 10_000.0))
                p10_px = round(origin_mid * math.exp(float(p10_bps[step_idx]) / 10_000.0))
                p90_px = round(origin_mid * math.exp(float(p90_bps[step_idx]) / 10_000.0))
                trails[h_label].append([target_ep, origin_ep, p50_px, p10_px, p90_px])
        return trails

    def get_forecast_at_origin(
        self,
        origin_epoch: int,
        tolerance_sec: int = 30,
    ) -> dict[str, Any] | None:
        """Fetch full 60-step forecast curve closest to ``origin_epoch`` within tolerance."""
        target = int(origin_epoch)
        tol = max(0, int(tolerance_sec))
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    """
                    SELECT origin_epoch, origin_mid_px, signal_tier, p10_json, p50_json, p90_json
                    FROM trajectory_forecasts
                    WHERE origin_epoch BETWEEN ? AND ?
                    ORDER BY ABS(origin_epoch - ?) ASC
                    LIMIT 1
                    """,
                    (target - tol, target + tol, target),
                ).fetchone()
            finally:
                con.close()
        if not row:
            return None
        origin_ep = int(row[0])
        origin_mid = float(row[1])
        p10_bps = json.loads(row[3])
        p50_bps = json.loads(row[4])
        p90_bps = json.loads(row[5])
        return {
            "origin_epoch": origin_ep,
            "origin_mid_px": origin_mid,
            "signal_tier": str(row[2]),
            "p10_bps": p10_bps,
            "p50_bps": p50_bps,
            "p90_bps": p90_bps,
            "p10_price": [round(origin_mid * math.exp(float(b) / 10_000.0)) for b in p10_bps],
            "p50_price": [round(origin_mid * math.exp(float(b) / 10_000.0)) for b in p50_bps],
            "p90_price": [round(origin_mid * math.exp(float(b) / 10_000.0)) for b in p90_bps],
        }

    def get_accuracy_summary(self, now_epoch: int, hours: int = 24) -> dict[str, Any]:
        since = int(now_epoch) - int(hours) * 3_600
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    """
                    SELECT signal_tier,
                           pred_1m_bps, pred_3m_bps, pred_5m_bps, pred_10m_bps, pred_15m_bps,
                           actual_1m_bps, actual_3m_bps, actual_5m_bps, actual_10m_bps, actual_15m_bps,
                           path_rmse_bps, path_cov80
                    FROM trajectory_forecasts
                    WHERE outcome_status = 'SETTLED' AND origin_epoch >= ?
                    ORDER BY origin_epoch ASC
                    """,
                    (since,),
                ).fetchall()
                pending_cnt = int(
                    con.execute(
                        "SELECT COUNT(*) FROM trajectory_forecasts WHERE outcome_status = 'PENDING'"
                    ).fetchone()[0]
                )
            finally:
                con.close()

        horizons_out: list[dict[str, Any]] = []
        n_total = len(rows)
        tiers = [str(r[0]) for r in rows]
        rmses = [float(r[11]) for r in rows if r[11] is not None and math.isfinite(float(r[11]))]
        covs = [float(r[12]) for r in rows if r[12] is not None and math.isfinite(float(r[12]))]

        for h_idx, (h_label, _, _) in enumerate(_HORIZONS):
            preds: list[float] = []
            acts: list[float] = []
            strong_hits: list[float] = []
            for r in rows:
                pv = r[1 + h_idx]
                av = r[6 + h_idx]
                if pv is None or av is None:
                    continue
                pf, af = float(pv), float(av)
                if not (math.isfinite(pf) and math.isfinite(af)):
                    continue
                preds.append(pf)
                acts.append(af)
                if str(r[0]) in ("STRONG_UP", "STRONG_DOWN") and abs(af) > 1e-6:
                    strong_hits.append(1.0 if (pf > 0) == (af > 0) else 0.0)

            n_h = len(preds)
            nz = [(p, a) for p, a in zip(preds, acts) if abs(a) > 1e-6 and abs(p) > 1e-6]
            hit_rate = (sum(1.0 for p, a in nz if (p > 0) == (a > 0)) / len(nz) * 100.0) if nz else None
            strong_hit = (sum(strong_hits) / len(strong_hits) * 100.0) if strong_hits else None
            mae = (sum(abs(p - a) for p, a in zip(preds, acts)) / n_h) if n_h > 0 else None
            ic = None
            if n_h >= 15 and np.std(preds) > 1e-6 and np.std(acts) > 1e-6:
                rho = spearmanr(preds, acts).statistic
                if rho is not None and math.isfinite(float(rho)):
                    ic = round(float(rho), 4)
            horizons_out.append({
                "horizon": h_label,
                "n": n_h,
                "hit_rate_pct": round(hit_rate, 1) if hit_rate is not None else None,
                "strong_hit_pct": round(strong_hit, 1) if strong_hit is not None else None,
                "strong_n": len(strong_hits),
                "mae_bps": round(mae, 2) if mae is not None else None,
                "ic": ic,
            })

        return {
            "window_hours": int(hours),
            "settled_count": n_total,
            "pending_count": pending_cnt,
            "strong_signal_count": sum(1 for t in tiers if t in ("STRONG_UP", "STRONG_DOWN")),
            "mean_path_rmse_bps": round(float(sum(rmses) / len(rmses)), 2) if rmses else None,
            "mean_path_cov80_pct": round(float(sum(covs) / len(covs) * 100.0), 1) if covs else None,
            "horizons": horizons_out,
        }

    def prune_old_rows(self, now_epoch: int, keep_days: int = 14) -> int:
        cutoff = int(now_epoch) - int(keep_days) * 86_400
        with self._lock:
            con = self._connect()
            try:
                c1 = con.execute("DELETE FROM ticks_15s WHERE tick_epoch < ?", (cutoff,)).rowcount
                c2 = con.execute(
                    "DELETE FROM trajectory_forecasts WHERE origin_epoch < ? AND outcome_status != 'PENDING'",
                    (cutoff,),
                ).rowcount
                con.commit()
                return int(c1 or 0) + int(c2 or 0)
            finally:
                con.close()
