"""Online residual self-calibration and a live prediction ledger (stdlib only).

The V2 gold models are trained offline, but the channel's own premium drifts
between weekly retrainings.  This module keeps a bounded SQLite ledger of every
published prediction, reconciles it strictly after the horizon has matured, and
turns the exponentially weighted residual into one small, clamped bias per
horizon.

Three properties are deliberate:

* **Zero lookahead**: a row for bar ``u`` is only reconciled once
  ``u + horizon <= current_bar_epoch``.  Nothing that has not happened yet can
  influence the applied bias.
* **Bounded correction**: every bias is shrunk by ``weight / (weight + 6.0)``
  and hard-clamped, so a handful of early samples cannot move the published
  price far.
* **Fail-open**: every method is safe to call with an empty dataset; the caller
  decides whether a missing ledger disables calibration entirely.
"""

from __future__ import annotations

from bisect import bisect_left
import math
from pathlib import Path
import sqlite3
import time
from typing import Any, Mapping, Sequence

from .private_gold_factor_features import CausalBarDataset


CALIBRATION_SCHEMA = "private_gold_online_calibration/v1"
CALIBRATION_LEDGER_FILENAME = "private-gold-calibration.sqlite3"
LEDGER_TABLE = "private_gold_prediction_ledger"
LEDGER_INDEX = "private_gold_prediction_ledger_maturity_idx"

NOWCAST_HORIZON = "nowcast"
# ``nowcast`` measures the channel's basis drift over the next bar, the four
# forward horizons measure realised log price returns.
CALIBRATION_HORIZONS: tuple[str, ...] = ("nowcast", "15m", "2h", "1d", "7d")
FORWARD_HORIZONS: tuple[str, ...] = ("15m", "2h", "1d", "7d")

CALIBRATION_HORIZON_LABELS_FA: dict[str, str] = {
    "nowcast": "ارزش منصفانه لحظه‌ای",
    "15m": "۱۵ دقیقه",
    "2h": "۲ ساعت",
    "1d": "روزانه (۲۴ ساعت)",
    "7d": "هفتگی (۷ روز)",
}

# ``horizon -> (maturity seconds, nearest-bar tolerance seconds)``.
MATURITY_SECONDS: dict[str, tuple[int, int]] = {
    "15m": (900, 300),
    "2h": (7_200, 900),
    "1d": (86_400, 14_400),
    "7d": (604_800, 43_200),
}
NOWCAST_MATURITY_SECONDS = 300
NOWCAST_TOLERANCE_SECONDS = 300

HALF_LIFE_SECONDS: dict[str, float] = {
    "nowcast": 6 * 3_600.0,
    "15m": 6 * 3_600.0,
    "2h": 24 * 3_600.0,
    "1d": 72 * 3_600.0,
    "7d": 7 * 86_400.0,
}

MIN_CALIBRATION_SAMPLES: dict[str, int] = {
    "nowcast": 8,
    "15m": 8,
    "2h": 8,
    "1d": 4,
    "7d": 3,
}

MAX_BIAS_CLAMP_BPS: dict[str, float] = {
    "nowcast": 25.0,
    "15m": 15.0,
    "2h": 30.0,
    "1d": 60.0,
    "7d": 90.0,
}

SHRINKAGE_WEIGHT = 6.0
DRIFT_THRESHOLDS_BPS: dict[str, float] = {"nowcast": 18.0, "15m": 12.0}

PRUNE_RETENTION_SECONDS = 90 * 86_400
PRUNE_INTERVAL_SECONDS = 3_600.0

STATUS_LABELS_FA: dict[str, str] = {
    "CALIBRATED": "کالیبره و پایدار",
    "DRIFT_CORRECTING": "در حال اصلاح انحراف لحظه‌ای بازار",
    "WARMING_UP": "در حال انباشت نمونه برای کالیبراسیون آنلاین",
}

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    f"""
    CREATE TABLE IF NOT EXISTS {LEDGER_TABLE} (
        bar_end_epoch INTEGER NOT NULL,
        horizon TEXT NOT NULL,
        recorded_at_epoch REAL NOT NULL,
        base_price_toman REAL NOT NULL,
        parity_price_toman REAL NOT NULL,
        observed_basis_bps REAL NOT NULL,
        raw_pred_bps REAL NOT NULL,
        raw_pred_basis_change_bps REAL,
        applied_bias_bps REAL NOT NULL DEFAULT 0.0,
        calibrated_pred_bps REAL NOT NULL,
        realized_bps REAL,
        residual_bps REAL,
        reconciled_at_epoch REAL,
        PRIMARY KEY (bar_end_epoch, horizon)
    )
    """,
    f"""
    CREATE INDEX IF NOT EXISTS {LEDGER_INDEX}
    ON {LEDGER_TABLE} (horizon, reconciled_at_epoch, bar_end_epoch)
    """,
)


def _number(value: object, *, default: float = 0.0) -> float:
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return float(default)
    return parsed if math.isfinite(parsed) else float(default)


def _nearest_value(
    epochs: Sequence[int], values: Sequence[float], target: float, tolerance: float
) -> float | None:
    """Nearest sample to ``target`` inside ``tolerance`` seconds, else ``None``."""

    if not epochs:
        return None
    index = bisect_left(epochs, target)
    best_gap = float(tolerance) + 1.0
    best: float | None = None
    for candidate in (index - 1, index):
        if not 0 <= candidate < len(epochs):
            continue
        gap = abs(float(epochs[candidate]) - float(target))
        if gap <= tolerance and gap < best_gap:
            best_gap = gap
            best = float(values[candidate])
    return best


class PrivateGoldOnlineCalibrator:
    """Append-only prediction ledger plus a bounded EWMA residual correction."""

    def __init__(self, path: str | Path, *, clock: Any = time.time) -> None:
        self._path = Path(path)
        self._clock = clock
        self._connection: sqlite3.Connection | None = None
        self._last_prune_epoch: float | None = None
        self._ensure_schema()

    # -- storage ----------------------------------------------------------
    @property
    def path(self) -> Path:
        return self._path

    def _connect(self) -> sqlite3.Connection:
        if self._connection is None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(str(self._path), timeout=10.0)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute("PRAGMA busy_timeout=5000")
            self._connection = connection
        return self._connection

    def _ensure_schema(self) -> None:
        connection = self._connect()
        for statement in _SCHEMA_STATEMENTS:
            connection.execute(statement)
        connection.commit()

    def close(self) -> None:
        if self._connection is not None:
            try:
                self._connection.close()
            except sqlite3.Error:
                pass
        self._connection = None

    # -- public API -------------------------------------------------------
    def reconcile_and_calibrate(
        self,
        dataset: CausalBarDataset,
        *,
        nowcast_basis_bps: float | None = None,
        price_return_bps: Mapping[str, float] | None = None,
        basis_change_bps: Mapping[str, float] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Mature old rows, derive the applied bias, and record this bar.

        The returned mapping carries the published ``calibration`` document plus
        the exact raw/calibrated values of the bar that was just recorded.
        """

        connection = self._connect()
        now_epoch = float(self._clock() if now is None else now)
        empty = {
            "applied_bias_bps": {horizon: 0.0 for horizon in CALIBRATION_HORIZONS},
            "raw_nowcast_basis_bps": None,
            "calibrated_nowcast_basis_bps": None,
            "raw_price_return_bps": {},
            "calibrated_price_return_bps": {},
        }
        if len(dataset) == 0:
            empty["calibration"] = {
                "schema_version": CALIBRATION_SCHEMA,
                "status": "WARMING_UP",
                "label_fa": STATUS_LABELS_FA["WARMING_UP"],
                "horizons": {},
            }
            return empty
        current_epoch = int(dataset.bar_end_epoch[-1])
        epochs, prices, basis = self._series(dataset)
        reconciled_rows = self._reconcile_matured(
            connection,
            epochs=epochs,
            prices=prices,
            basis=basis,
            current_bar_epoch=current_epoch,
            reconciled_at_epoch=now_epoch,
        )
        biases = self._ewma_biases(connection, reference_epoch=now_epoch)
        result: dict[str, Any] = {
            "applied_bias_bps": {key: float(value) for key, value in biases.items()},
            "raw_nowcast_basis_bps": None,
            "calibrated_nowcast_basis_bps": None,
            "raw_price_return_bps": {},
            "calibrated_price_return_bps": {},
        }
        recorded_rows = 0
        if nowcast_basis_bps is not None or price_return_bps:
            recorded_rows = self._record_current(
                connection,
                dataset=dataset,
                current_bar_epoch=current_epoch,
                recorded_at_epoch=now_epoch,
                nowcast_basis_bps=nowcast_basis_bps,
                price_return_bps=price_return_bps or {},
                basis_change_bps=basis_change_bps or {},
                biases=biases,
                result=result,
            )
        summary = self._horizon_summary(connection, applied=biases)
        status = self._status(biases, summary)
        self._maybe_prune(connection, now_epoch)
        result["calibration"] = {
            "schema_version": CALIBRATION_SCHEMA,
            "status": status,
            "label_fa": STATUS_LABELS_FA[status],
            "reconciled_rows": int(reconciled_rows),
            "recorded_rows": int(recorded_rows),
            "generated_at_epoch": round(now_epoch, 3),
            "horizons": summary,
        }
        return result

    # -- reconciliation ---------------------------------------------------
    def _series(
        self, dataset: CausalBarDataset
    ) -> tuple[list[int], list[float], list[float]]:
        epochs: list[int] = []
        prices: list[float] = []
        basis: list[float] = []
        for index, raw_epoch in enumerate(dataset.bar_end_epoch):
            epochs.append(int(raw_epoch))
            prices.append(_number(dataset.bar_price_toman[index], default=math.nan))
            basis.append(_number(dataset.target_basis_bps[index], default=math.nan))
        return epochs, prices, basis

    def _matured_value(
        self,
        horizon: str,
        bar_epoch: int,
        epochs: Sequence[int],
        values: Sequence[float],
        *,
        current_bar_epoch: int,
    ) -> float | None:
        if horizon == NOWCAST_HORIZON:
            maturity = NOWCAST_MATURITY_SECONDS
            tolerance = NOWCAST_TOLERANCE_SECONDS
        else:
            maturity, tolerance = MATURITY_SECONDS[horizon]
        target = int(bar_epoch) + int(maturity)
        if target > int(current_bar_epoch):
            # Zero lookahead: the bar that would resolve this row has not closed.
            return None
        observed = _nearest_value(epochs, values, float(target), float(tolerance))
        if observed is None or not math.isfinite(observed):
            return None
        return observed

    def _reconcile_matured(
        self,
        connection: sqlite3.Connection,
        *,
        epochs: Sequence[int],
        prices: Sequence[float],
        basis: Sequence[float],
        current_bar_epoch: int,
        reconciled_at_epoch: float,
    ) -> int:
        if not epochs:
            return 0
        rows = connection.execute(
            f"SELECT bar_end_epoch, horizon, raw_pred_bps FROM {LEDGER_TABLE} "
            "WHERE reconciled_at_epoch IS NULL ORDER BY bar_end_epoch"
        ).fetchall()
        updates: list[tuple[float, float, float, int, str]] = []
        for row in rows:
            horizon = str(row["horizon"])
            bar_epoch = int(row["bar_end_epoch"])
            raw_pred = _number(row["raw_pred_bps"], default=math.nan)
            if not math.isfinite(raw_pred):
                continue
            if horizon == NOWCAST_HORIZON:
                realized = self._matured_value(
                    horizon,
                    bar_epoch,
                    epochs,
                    basis,
                    current_bar_epoch=current_bar_epoch,
                )
            elif horizon in MATURITY_SECONDS:
                base_price = _nearest_value(
                    epochs, prices, float(bar_epoch), NOWCAST_TOLERANCE_SECONDS
                )
                future_price = self._matured_value(
                    horizon,
                    bar_epoch,
                    epochs,
                    prices,
                    current_bar_epoch=current_bar_epoch,
                )
                realized = (
                    None
                    if base_price is None
                    or future_price is None
                    or base_price <= 0.0
                    or future_price <= 0.0
                    else 10_000.0 * math.log(future_price / base_price)
                )
            else:
                continue
            if realized is None:
                continue
            updates.append(
                (
                    float(realized),
                    float(realized) - float(raw_pred),
                    float(reconciled_at_epoch),
                    bar_epoch,
                    horizon,
                )
            )
        if not updates:
            return 0
        connection.executemany(
            f"UPDATE {LEDGER_TABLE} SET realized_bps = ?, residual_bps = ?, "
            "reconciled_at_epoch = ? WHERE bar_end_epoch = ? AND horizon = ?",
            updates,
        )
        connection.commit()
        return len(updates)

    # -- calibration ------------------------------------------------------
    def _ewma_biases(
        self, connection: sqlite3.Connection, *, reference_epoch: float
    ) -> dict[str, float]:
        """Half-life weighted mean residual, shrunk and clamped per horizon."""

        biases: dict[str, float] = {}
        for horizon in CALIBRATION_HORIZONS:
            rows = connection.execute(
                f"SELECT bar_end_epoch, residual_bps FROM {LEDGER_TABLE} "
                "WHERE horizon = ? AND reconciled_at_epoch IS NOT NULL "
                "AND residual_bps IS NOT NULL ORDER BY bar_end_epoch",
                (horizon,),
            ).fetchall()
            minimum = MIN_CALIBRATION_SAMPLES[horizon]
            if len(rows) < minimum:
                biases[horizon] = 0.0
                continue
            decay = math.log(2.0) / float(HALF_LIFE_SECONDS[horizon])
            total_weight = 0.0
            weighted = 0.0
            for row in rows:
                age = max(0.0, float(reference_epoch) - float(row["bar_end_epoch"]))
                weight = math.exp(-decay * age)
                total_weight += weight
                weighted += weight * _number(row["residual_bps"], default=0.0)
            if total_weight <= 0.0:
                biases[horizon] = 0.0
                continue
            estimate = weighted / total_weight
            shrinkage = total_weight / (total_weight + SHRINKAGE_WEIGHT)
            clamp = float(MAX_BIAS_CLAMP_BPS[horizon])
            applied = estimate * shrinkage
            biases[horizon] = round(max(-clamp, min(clamp, applied)), 4)
        return biases

    def _record_current(
        self,
        connection: sqlite3.Connection,
        *,
        dataset: CausalBarDataset,
        current_bar_epoch: int,
        recorded_at_epoch: float,
        nowcast_basis_bps: float | None,
        price_return_bps: Mapping[str, float],
        basis_change_bps: Mapping[str, float],
        biases: Mapping[str, float],
        result: dict[str, Any],
    ) -> int:
        index = len(dataset) - 1
        base_price = _number(dataset.bar_price_toman[index], default=0.0)
        parity = _number(dataset.parity_price_toman[index], default=0.0)
        observed_basis = _number(dataset.target_basis_bps[index], default=0.0)
        rows: list[tuple[Any, ...]] = []
        if nowcast_basis_bps is not None:
            raw_nowcast = _number(nowcast_basis_bps, default=math.nan)
            if math.isfinite(raw_nowcast):
                bias = _number(biases.get(NOWCAST_HORIZON), default=0.0)
                result["raw_nowcast_basis_bps"] = raw_nowcast
                result["calibrated_nowcast_basis_bps"] = round(raw_nowcast + bias, 2)
                rows.append(
                    (
                        int(current_bar_epoch),
                        NOWCAST_HORIZON,
                        float(recorded_at_epoch),
                        float(base_price),
                        float(parity),
                        float(observed_basis),
                        float(raw_nowcast),
                        None,
                        float(bias),
                        round(raw_nowcast + bias, 4),
                    )
                )
        for horizon in FORWARD_HORIZONS:
            if horizon not in price_return_bps:
                continue
            raw_return = _number(price_return_bps.get(horizon), default=math.nan)
            if not math.isfinite(raw_return):
                continue
            bias = _number(biases.get(horizon), default=0.0)
            change = basis_change_bps.get(horizon)
            change_value = None if change is None else float(_number(change))
            result["raw_price_return_bps"][horizon] = raw_return
            result["calibrated_price_return_bps"][horizon] = round(
                raw_return + bias, 2
            )
            rows.append(
                (
                    int(current_bar_epoch),
                    horizon,
                    float(recorded_at_epoch),
                    float(base_price),
                    float(parity),
                    float(observed_basis),
                    float(raw_return),
                    change_value,
                    float(bias),
                    round(raw_return + bias, 4),
                )
            )
        if not rows:
            return 0
        connection.executemany(
            f"INSERT INTO {LEDGER_TABLE} ("
            "bar_end_epoch, horizon, recorded_at_epoch, base_price_toman, "
            "parity_price_toman, observed_basis_bps, raw_pred_bps, "
            "raw_pred_basis_change_bps, applied_bias_bps, calibrated_pred_bps"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(bar_end_epoch, horizon) DO UPDATE SET "
            "recorded_at_epoch = excluded.recorded_at_epoch, "
            "base_price_toman = excluded.base_price_toman, "
            "parity_price_toman = excluded.parity_price_toman, "
            "observed_basis_bps = excluded.observed_basis_bps, "
            "raw_pred_bps = excluded.raw_pred_bps, "
            "raw_pred_basis_change_bps = excluded.raw_pred_basis_change_bps, "
            "applied_bias_bps = excluded.applied_bias_bps, "
            "calibrated_pred_bps = excluded.calibrated_pred_bps",
            rows,
        )
        connection.commit()
        return len(rows)

    # -- reporting --------------------------------------------------------
    def _horizon_summary(
        self, connection: sqlite3.Connection, *, applied: Mapping[str, float]
    ) -> dict[str, Any]:
        summary: dict[str, Any] = {}
        for horizon in CALIBRATION_HORIZONS:
            matured = connection.execute(
                f"SELECT COUNT(*) AS total, "
                "AVG(ABS(calibrated_pred_bps - realized_bps)) AS mae_calibrated, "
                "AVG(ABS(raw_pred_bps - realized_bps)) AS mae_raw "
                f"FROM {LEDGER_TABLE} WHERE horizon = ? "
                "AND reconciled_at_epoch IS NOT NULL AND realized_bps IS NOT NULL",
                (horizon,),
            ).fetchone()
            pending = connection.execute(
                f"SELECT COUNT(*) AS total FROM {LEDGER_TABLE} "
                "WHERE horizon = ? AND reconciled_at_epoch IS NULL",
                (horizon,),
            ).fetchone()
            direction = connection.execute(
                f"SELECT SUM(CASE WHEN (calibrated_pred_bps > 0 AND realized_bps > 0) "
                "OR (calibrated_pred_bps < 0 AND realized_bps < 0) THEN 1 ELSE 0 END) "
                "AS hits, SUM(CASE WHEN (raw_pred_bps > 0 AND realized_bps > 0) "
                "OR (raw_pred_bps < 0 AND realized_bps < 0) THEN 1 ELSE 0 END) "
                "AS raw_hits, COUNT(*) AS total "
                f"FROM {LEDGER_TABLE} WHERE horizon = ? "
                "AND reconciled_at_epoch IS NOT NULL AND realized_bps IS NOT NULL "
                "AND realized_bps != 0",
                (horizon,),
            ).fetchone()
            matured_samples = int(matured["total"] or 0) if matured else 0
            direction_total = int(direction["total"] or 0) if direction else 0
            summary[horizon] = {
                "label_fa": CALIBRATION_HORIZON_LABELS_FA[horizon],
                "matured_samples": matured_samples,
                "pending_samples": int(pending["total"] or 0) if pending else 0,
                "live_mae_bps": (
                    None
                    if matured is None or matured["mae_calibrated"] is None
                    else round(_number(matured["mae_calibrated"]), 2)
                ),
                "live_raw_mae_bps": (
                    None
                    if matured is None or matured["mae_raw"] is None
                    else round(_number(matured["mae_raw"]), 2)
                ),
                "live_directional_accuracy": (
                    None
                    if direction_total <= 0
                    else round(float(direction["hits"] or 0) / direction_total, 4)
                ),
                "live_raw_directional_accuracy": (
                    None
                    if direction_total <= 0
                    else round(float(direction["raw_hits"] or 0) / direction_total, 4)
                ),
                "applied_bias_bps": round(
                    _number(applied.get(horizon), default=0.0), 2
                ),
            }
        return summary

    def _status(
        self, biases: Mapping[str, float], summary: Mapping[str, Any]
    ) -> str:
        bias_15m = abs(_number(biases.get("15m"), default=0.0))
        bias_nowcast = abs(_number(biases.get(NOWCAST_HORIZON), default=0.0))
        block = summary.get("15m")
        matured_15m = int(block.get("matured_samples", 0)) if isinstance(block, Mapping) else 0
        if (
            matured_15m >= MIN_CALIBRATION_SAMPLES["15m"]
            and bias_15m < DRIFT_THRESHOLDS_BPS["15m"]
        ):
            return "CALIBRATED"
        if (
            bias_15m >= DRIFT_THRESHOLDS_BPS["15m"]
            or bias_nowcast >= DRIFT_THRESHOLDS_BPS["nowcast"]
        ):
            return "DRIFT_CORRECTING"
        return "WARMING_UP"

    def _maybe_prune(
        self, connection: sqlite3.Connection, reference_epoch: float
    ) -> None:
        if (
            self._last_prune_epoch is not None
            and (reference_epoch - self._last_prune_epoch) < PRUNE_INTERVAL_SECONDS
        ):
            return
        cutoff = int(reference_epoch) - PRUNE_RETENTION_SECONDS
        connection.execute(
            f"DELETE FROM {LEDGER_TABLE} WHERE bar_end_epoch < ?", (cutoff,)
        )
        connection.commit()
        self._last_prune_epoch = reference_epoch


__all__ = [
    "CALIBRATION_HORIZONS",
    "CALIBRATION_HORIZON_LABELS_FA",
    "CALIBRATION_LEDGER_FILENAME",
    "CALIBRATION_SCHEMA",
    "DRIFT_THRESHOLDS_BPS",
    "FORWARD_HORIZONS",
    "HALF_LIFE_SECONDS",
    "LEDGER_INDEX",
    "LEDGER_TABLE",
    "MATURITY_SECONDS",
    "MAX_BIAS_CLAMP_BPS",
    "MIN_CALIBRATION_SAMPLES",
    "NOWCAST_HORIZON",
    "NOWCAST_MATURITY_SECONDS",
    "PRUNE_RETENTION_SECONDS",
    "PrivateGoldOnlineCalibrator",
    "SHRINKAGE_WEIGHT",
    "STATUS_LABELS_FA",
]
