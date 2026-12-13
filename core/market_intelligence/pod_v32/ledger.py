"""Isolated SQLite candidate/outcome/consumption ledger (Stage 1).

The ledger never opens an implicit production path.  It refuses any database
inside the live ``/srv/trading-bot`` tree unless a caller explicitly opts in for
a test or sandbox, and it never imports, reads or writes the incumbent store.

Owned tables are immutable where the evidence is historical:

* ``cycles`` / ``decisions`` / ``predictions`` insert once and reject conflicts;
* ``consumptions`` and ``settlement_revisions`` are append-only;
* ``settlements`` keeps the first non-pending row and audits later bars only in
  ``settlement_revisions``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import json
import math
from pathlib import Path
import sqlite3
from types import MappingProxyType
from typing import Any

from .clock_calendar import classify_venue_window
from .contracts import (
    ALLOWED_TARGETS,
    OUTPUT_KINDS,
    NUMERIC_CAPABILITIES,
    ConsumptionRecord,
    CycleSnapshot,
    DecisionSpec,
    PodMessage,
    canonical_json,
    compute_official_parity_toman,
    validate_quantiles,
)
from .settlement import (
    SETTLEMENT_VENUES,
    STATUS_EARLY,
    STATUS_MISSING,
    STATUS_PENDING,
    STATUS_TARGET_MISMATCH,
    STATUS_UNSYNCHRONIZED,
    ClosedBarCandidate,
    SettlementRecord,
    SettledLeg,
    evaluate_settlement,
)

PRODUCTION_ROOTS: tuple[Path, ...] = (Path("/srv/trading-bot"),)
# ``P2-11``: live incumbent database filenames may never be opened as a candidate
# ledger, regardless of any caller-supplied override.
INCUMBENT_PRODUCTION_FILENAMES: frozenset[str] = frozenset(
    {
        "v3_eval_ledger.sqlite3",
        "herat-abshodeh-ohlcv.sqlite3",
        "news_intel.sqlite3",
        "pod_orchestrator.sqlite3",
        "pod_bus.sqlite3",
        "bubble_lab_tape.sqlite3",
        "estimator_state.sqlite3",
        "trading_bot.db",
    }
)
ISOLATED_SHADOW_SUBDIR = "pod_v32_shadow"
ISOLATED_SHADOW_FILE_PREFIX = "v32_candidate_"
MIN_EMBARGO_SECONDS = 86400
_PARITY_TOLERANCE = 1e-6
_CALENDAR_VENUES = {
    "ABSHODEH": "TEHRAN_ABSHODEH",
    "HERAT": "HERAT_FX",
    "XAU": "GLOBAL_XAU",
}

_LEG_FIELDS = (
    "venue",
    "is_open",
    "bar_close_epoch",
    "price",
    "available_epoch",
    "lag_seconds",
    "status",
    "label_available_epoch",
    "excluded_from_exact_denominator",
    "revision",
    "reason",
)


class LedgerError(RuntimeError):
    """Base ledger failure with a stable machine code."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


class LedgerConflict(LedgerError):
    """An immutable row would have been overwritten differently."""


class LedgerRejection(LedgerError):
    """A settlement or row violates a fail-closed acceptance gate."""


@dataclass(frozen=True)
class SettledRow:
    """One causally settled decision row used for training/support queries."""

    decision_id: str
    cycle_id: str
    horizon_minutes: int
    origin_close_epoch: int
    target_close_epoch: int
    settlement_status: str
    exact_eligible: bool
    label_available_epoch: int | None
    common_matched_close_epoch: int | None
    origin_bubble_bps: float
    tehran_session_id: str
    event_cluster_id: str


@dataclass(frozen=True)
class SupportCounts:
    """Independent support counts; sessions and clusters are never aliases."""

    bar_rows: int
    independent_sessions: int
    event_clusters: int


def _coerce_path(db_path: Path | str) -> Path:
    if not isinstance(db_path, (Path, str)):
        raise TypeError("db_path must be a Path or str")
    return Path(db_path).expanduser()


def _is_production_path(path: Path) -> bool:
    resolved = path.resolve()
    for root in PRODUCTION_ROOTS:
        try:
            if resolved == root or resolved.is_relative_to(root):
                return True
        except ValueError:
            continue
    return False


_DDL = """
CREATE TABLE IF NOT EXISTS cycles (
    cycle_id TEXT PRIMARY KEY,
    input_hash TEXT NOT NULL,
    source_revisions_json TEXT NOT NULL,
    clock_basis TEXT NOT NULL,
    calendar_version TEXT NOT NULL,
    information_cutoff_epoch INTEGER NOT NULL,
    raw_latest_first_readable_epoch INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
    decision_id TEXT PRIMARY KEY,
    cycle_id TEXT NOT NULL,
    horizon_minutes INTEGER NOT NULL,
    origin_close_epoch INTEGER NOT NULL,
    target_close_epoch INTEGER NOT NULL,
    decision_deadline_epoch INTEGER NOT NULL,
    origin_abshodeh_toman REAL NOT NULL,
    origin_herat_toman REAL NOT NULL,
    origin_xauusd REAL NOT NULL,
    origin_parity_toman REAL NOT NULL,
    origin_bubble_bps REAL NOT NULL,
    tehran_session_id TEXT NOT NULL,
    event_cluster_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS predictions (
    artifact_id TEXT PRIMARY KEY,
    decision_id TEXT NOT NULL,
    cycle_id TEXT NOT NULL,
    source TEXT NOT NULL,
    variant TEXT NOT NULL,
    model_version TEXT NOT NULL,
    feature_version TEXT NOT NULL,
    output_kind TEXT NOT NULL,
    target TEXT NOT NULL,
    predicts_abshodeh_return INTEGER NOT NULL,
    p10_bps REAL NOT NULL,
    p25_bps REAL NOT NULL,
    p50_bps REAL NOT NULL,
    p75_bps REAL NOT NULL,
    p90_bps REAL NOT NULL,
    authority_json TEXT NOT NULL,
    capabilities_json TEXT NOT NULL,
    emitted_epoch INTEGER NOT NULL,
    first_readable_epoch INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS consumptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    consumer_node TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    cycle_id TEXT NOT NULL,
    decision_id TEXT NOT NULL,
    consumed_epoch INTEGER NOT NULL,
    capabilities_json TEXT NOT NULL,
    effect_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settlements (
    decision_id TEXT PRIMARY KEY,
    cycle_id TEXT NOT NULL,
    horizon_minutes INTEGER NOT NULL,
    origin_close_epoch INTEGER NOT NULL,
    target_close_epoch INTEGER NOT NULL,
    settlement_status TEXT NOT NULL,
    exact_eligible INTEGER NOT NULL,
    synchronized INTEGER NOT NULL,
    common_matched_close_epoch INTEGER,
    label_available_epoch INTEGER,
    recorded_epoch INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settlement_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id TEXT NOT NULL,
    venue TEXT NOT NULL,
    bar_close_epoch INTEGER NOT NULL,
    price REAL NOT NULL,
    revision INTEGER NOT NULL,
    recorded_epoch INTEGER NOT NULL
);
"""


def _settlement_to_payload(record: SettlementRecord) -> dict[str, Any]:
    return {
        "origin_close_epoch": record.origin_close_epoch,
        "horizon_minutes": record.horizon_minutes,
        "target_close_epoch": record.target_close_epoch,
        "legs": {
            venue: {field: getattr(leg, field) for field in _LEG_FIELDS}
            for venue, leg in sorted(record.legs.items())
        },
        "common_matched_close_epoch": record.common_matched_close_epoch,
        "settlement_status": record.settlement_status,
        "label_available_epoch": record.label_available_epoch,
        "exact_eligible": bool(record.exact_eligible),
        "synchronized": bool(record.synchronized),
        "delayed": bool(record.delayed),
        "reasons": list(record.reasons),
    }


def _settlement_from_payload(payload: Mapping[str, Any]) -> SettlementRecord:
    legs = {
        venue: SettledLeg(**{field: data[field] for field in _LEG_FIELDS})
        for venue, data in dict(payload["legs"]).items()
    }
    return SettlementRecord(
        origin_close_epoch=int(payload["origin_close_epoch"]),
        horizon_minutes=int(payload["horizon_minutes"]),
        target_close_epoch=int(payload["target_close_epoch"]),
        legs=MappingProxyType(legs),
        common_matched_close_epoch=payload["common_matched_close_epoch"],
        settlement_status=str(payload["settlement_status"]),
        label_available_epoch=payload["label_available_epoch"],
        exact_eligible=bool(payload["exact_eligible"]),
        synchronized=bool(payload["synchronized"]),
        delayed=bool(payload["delayed"]),
        reasons=tuple(payload["reasons"]),
    )



class CandidateOutcomeLedger:
    """Isolated immutable candidate-outcome store on a caller-supplied path."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        allow_production_path: bool = False,
        isolated_shadow_root: Path | str | None = None,
    ) -> None:
        path = _coerce_path(db_path)
        resolved = path.resolve()
        # 1. Incumbent live DB names are forbidden unconditionally.
        if path.name.lower() in INCUMBENT_PRODUCTION_FILENAMES:
            raise LedgerRejection(
                "REFUSED_INCUMBENT_STORE_NAME",
                f"{path.name} is a live incumbent store filename; sandbox only",
            )
        # 2. ``allow_production_path`` is removed entirely.
        if allow_production_path:
            raise LedgerRejection(
                "ALLOW_PRODUCTION_PATH_FORBIDDEN",
                "allow_production_path is removed; use explicit isolated_shadow_root",
            )
        # 3. Any explicit shadow root or production-rooted path enforces the
        # isolated ``pod_v32_shadow/v32_candidate_*`` boundary.
        is_prod = _is_production_path(path)
        if is_prod or isolated_shadow_root is not None:
            permitted = False
            if isolated_shadow_root is not None:
                shadow_root = (
                    Path(isolated_shadow_root).expanduser().resolve()
                    / ISOLATED_SHADOW_SUBDIR
                )
                try:
                    inside = resolved.is_relative_to(shadow_root)
                except ValueError:
                    inside = False
                if inside and path.name.startswith(ISOLATED_SHADOW_FILE_PREFIX):
                    permitted = True
            if not permitted:
                code = (
                    "REFUSED_PRODUCTION_PATH"
                    if is_prod
                    else "REFUSED_SHADOW_PATH"
                )
                raise LedgerRejection(
                    code,
                    f"{path} must live under isolated_shadow_root/"
                    f"{ISOLATED_SHADOW_SUBDIR} with {ISOLATED_SHADOW_FILE_PREFIX!r} prefix",
                )
        if path.exists() and path.is_dir():
            raise LedgerRejection("DB_PATH_IS_DIRECTORY", str(path))
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = path
        self._conn = sqlite3.connect(str(path))
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.executescript(_DDL)
            self._conn.commit()
        except Exception:
            self._conn.close()
            raise

    # -- lifecycle ---------------------------------------------------------
    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "CandidateOutcomeLedger":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- immutable cycle/decision/prediction rows --------------------------
    def record_cycle(
        self, cycle: CycleSnapshot, raw_latest_first_readable_epoch: int
    ) -> None:
        if not isinstance(cycle, CycleSnapshot):
            raise TypeError("cycle must be a CycleSnapshot")
        if isinstance(raw_latest_first_readable_epoch, bool) or not isinstance(
            raw_latest_first_readable_epoch, int
        ):
            raise TypeError("raw_latest_first_readable_epoch must be an int")
        if raw_latest_first_readable_epoch > cycle.information_cutoff_epoch:
            raise LedgerRejection(
                "FUTURE_RAW_LEAK",
                f"raw latest readable {raw_latest_first_readable_epoch} > "
                f"cutoff {cycle.information_cutoff_epoch}",
            )
        revisions_json = canonical_json(dict(cycle.source_revisions))
        row = self._conn.execute(
            "SELECT * FROM cycles WHERE cycle_id = ?", (cycle.cycle_id,)
        ).fetchone()
        if row is not None:
            same = (
                row["input_hash"] == cycle.input_hash
                and row["source_revisions_json"] == revisions_json
                and row["clock_basis"] == cycle.clock_basis
                and row["calendar_version"] == cycle.calendar_version
                and row["information_cutoff_epoch"]
                == cycle.information_cutoff_epoch
                and row["raw_latest_first_readable_epoch"]
                == raw_latest_first_readable_epoch
            )
            if not same:
                raise LedgerConflict(
                    "CYCLE_CONFLICT",
                    f"{cycle.cycle_id} already stored with different evidence",
                )
            return
        with self._conn:
            self._conn.execute(
                "INSERT INTO cycles (cycle_id, input_hash, source_revisions_json, "
                "clock_basis, calendar_version, information_cutoff_epoch, "
                "raw_latest_first_readable_epoch) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    cycle.cycle_id,
                    cycle.input_hash,
                    revisions_json,
                    cycle.clock_basis,
                    cycle.calendar_version,
                    cycle.information_cutoff_epoch,
                    raw_latest_first_readable_epoch,
                ),
            )


    def record_decision(
        self,
        decision: DecisionSpec,
        *,
        origin_abshodeh_toman: float,
        origin_herat_toman: float,
        origin_xauusd: float,
        origin_parity_toman: float,
        origin_bubble_bps: float,
        tehran_session_id: str,
        event_cluster_id: str,
    ) -> None:
        if not isinstance(decision, DecisionSpec):
            raise TypeError("decision must be a DecisionSpec")
        cycle_row = self._conn.execute(
            "SELECT cycle_id, information_cutoff_epoch FROM cycles WHERE cycle_id = ?",
            (decision.cycle_id,),
        ).fetchone()
        if cycle_row is None:
            raise LedgerRejection(
                "UNKNOWN_CYCLE", f"{decision.cycle_id} not recorded"
            )
        if decision.origin_close_epoch < int(cycle_row["information_cutoff_epoch"]):
            raise LedgerRejection(
                "NON_CAUSAL_DECISION",
                f"origin {decision.origin_close_epoch} < cycle cutoff "
                f"{cycle_row['information_cutoff_epoch']}",
            )
        expected_parity = compute_official_parity_toman(
            origin_xauusd, origin_herat_toman
        )
        if not math.isclose(
            float(origin_parity_toman),
            expected_parity,
            rel_tol=0.0,
            abs_tol=_PARITY_TOLERANCE,
        ):
            raise LedgerRejection(
                "PARITY_MISMATCH",
                f"stored {origin_parity_toman} != recomputed {expected_parity}",
            )
        for name, value in (
            ("origin_abshodeh_toman", origin_abshodeh_toman),
            ("origin_herat_toman", origin_herat_toman),
            ("origin_xauusd", origin_xauusd),
            ("origin_parity_toman", origin_parity_toman),
            ("origin_bubble_bps", origin_bubble_bps),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} must be numeric")
            if not math.isfinite(float(value)):
                raise ValueError(f"{name} must be finite")
        for name, value in (
            ("origin_abshodeh_toman", origin_abshodeh_toman),
            ("origin_herat_toman", origin_herat_toman),
            ("origin_xauusd", origin_xauusd),
        ):
            if float(value) <= 0.0:
                raise LedgerRejection(
                    "INVALID_ORIGIN_PRICE", f"{name} must be > 0, got {value}"
                )
        expected_bubble = 10000.0 * math.log(
            float(origin_abshodeh_toman) / expected_parity
        )
        if abs(float(origin_bubble_bps) - expected_bubble) > 1e-2:
            raise LedgerRejection(
                "BUBBLE_MISMATCH",
                f"stored {origin_bubble_bps} != recomputed {expected_bubble}",
            )
        for name, value in (
            ("tehran_session_id", tehran_session_id),
            ("event_cluster_id", event_cluster_id),
        ):
            if not isinstance(value, str) or not value:
                raise ValueError(f"{name} must be a non-empty string")
        columns = (
            "decision_id",
            "cycle_id",
            "horizon_minutes",
            "origin_close_epoch",
            "target_close_epoch",
            "decision_deadline_epoch",
            "origin_abshodeh_toman",
            "origin_herat_toman",
            "origin_xauusd",
            "origin_parity_toman",
            "origin_bubble_bps",
            "tehran_session_id",
            "event_cluster_id",
        )
        values = (
            decision.decision_id,
            decision.cycle_id,
            decision.horizon_minutes,
            decision.origin_close_epoch,
            decision.target_close_epoch,
            decision.decision_deadline_epoch,
            float(origin_abshodeh_toman),
            float(origin_herat_toman),
            float(origin_xauusd),
            float(origin_parity_toman),
            float(origin_bubble_bps),
            tehran_session_id,
            event_cluster_id,
        )
        existing = self._conn.execute(
            "SELECT * FROM decisions WHERE decision_id = ?",
            (decision.decision_id,),
        ).fetchone()
        if existing is not None:
            if any(
                existing[column] != value
                for column, value in zip(columns, values)
            ):
                raise LedgerConflict(
                    "DECISION_CONFLICT",
                    f"{decision.decision_id} already stored differently",
                )
            return
        with self._conn:
            self._conn.execute(
                f"INSERT INTO decisions ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                values,
            )


    def record_prediction(self, message: PodMessage) -> None:
        if not isinstance(message, PodMessage):
            raise TypeError("message must be a PodMessage")
        quantiles = message.quantiles_bps
        if quantiles is None:
            raise LedgerRejection(
                "MISSING_QUANTILES", f"{message.artifact_id} has no distribution"
            )
        quantiles = validate_quantiles(quantiles)
        assert quantiles is not None
        if message.target in ("xau_ret", "herat_ret", "bubble_delta"):
            if message.predicts_abshodeh_return:
                raise LedgerRejection(
                    "TARGET_ASSERTION",
                    f"factor target {message.target!r} cannot predict total",
                )
        decision_row = self._conn.execute(
            "SELECT * FROM decisions WHERE decision_id = ?",
            (message.decision_id,),
        ).fetchone()
        if decision_row is None:
            raise LedgerRejection(
                "UNKNOWN_DECISION",
                f"{message.decision_id} must be recorded before predictions",
            )
        cycle_row = self._conn.execute(
            "SELECT * FROM cycles WHERE cycle_id = ?",
            (decision_row["cycle_id"],),
        ).fetchone()
        if cycle_row is None:
            raise LedgerRejection(
                "UNKNOWN_CYCLE",
                f"{decision_row['cycle_id']} must be recorded before predictions",
            )
        if message.cycle_id != decision_row["cycle_id"]:
            raise LedgerRejection(
                "CYCLE_MISMATCH",
                f"message cycle {message.cycle_id!r} != decision cycle "
                f"{decision_row['cycle_id']!r}",
            )
        if not (
            int(cycle_row["information_cutoff_epoch"])
            <= int(decision_row["origin_close_epoch"])
            <= message.emitted_epoch
            <= message.first_readable_epoch
            <= int(decision_row["decision_deadline_epoch"])
            < int(decision_row["target_close_epoch"])
        ):
            raise LedgerRejection(
                "NON_CAUSAL_PREDICTION",
                "require cycle cutoff <= origin <= emitted <= first_readable "
                "<= deadline < target",
            )
        if message.target not in ALLOWED_TARGETS:
            raise LedgerRejection(
                "INVALID_TARGET", f"{message.target!r} is not an allowed target"
            )
        if message.output_kind not in OUTPUT_KINDS:
            raise LedgerRejection(
                "INVALID_OUTPUT_KIND",
                f"{message.output_kind!r} is not an output kind",
            )
        if message.units != "bps":
            raise LedgerRejection(
                "INVALID_UNITS", f"prediction units must be 'bps', got {message.units!r}"
            )
        effective = frozenset(message.capabilities.effective_permissions)
        if (effective & NUMERIC_CAPABILITIES) and message.support <= 0:
            raise LedgerRejection(
                "ZERO_SUPPORT_NUMERIC_AUTHORITY",
                f"{message.artifact_id} has zero support with numeric authority",
            )
        authority_fields = (
            "source",
            "variant",
            "model_version",
            "feature_version",
            "output_kind",
            "target",
            "horizon",
            "three_venue_state",
            "availability_mask",
            "policy_version",
        )
        authority_json = canonical_json(
            {
                name: value
                for name, value in zip(
                    authority_fields, message.authority_key.as_tuple()
                )
            }
        )
        grant = message.capabilities
        capabilities_json = canonical_json(
            {
                "requested": sorted(grant.requested_permissions),
                "effective": sorted(grant.effective_permissions),
                "legacy_allowlist_version": grant.legacy_allowlist_version,
            }
        )
        existing = self._conn.execute(
            "SELECT * FROM predictions WHERE artifact_id = ?",
            (message.artifact_id,),
        ).fetchone()
        if existing is not None:
            # Predictions are insert-once; no silent payload rewrite.
            raise LedgerConflict(
                "PREDICTION_CONFLICT",
                f"{message.artifact_id} already stored",
            )
        with self._conn:
            self._conn.execute(
                "INSERT INTO predictions (artifact_id, decision_id, cycle_id, "
                "source, variant, model_version, feature_version, output_kind, "
                "target, predicts_abshodeh_return, p10_bps, p25_bps, p50_bps, "
                "p75_bps, p90_bps, authority_json, capabilities_json, "
                "emitted_epoch, first_readable_epoch) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    message.artifact_id,
                    message.decision_id,
                    message.cycle_id,
                    message.authority_key.source,
                    message.authority_key.variant,
                    message.authority_key.model_version,
                    message.authority_key.feature_version,
                    message.output_kind,
                    message.target,
                    1 if message.predicts_abshodeh_return else 0,
                    quantiles["P10"],
                    quantiles["P25"],
                    quantiles["P50"],
                    quantiles["P75"],
                    quantiles["P90"],
                    authority_json,
                    capabilities_json,
                    message.emitted_epoch,
                    message.first_readable_epoch,
                ),
            )

    def record_consumption(self, record: ConsumptionRecord) -> None:
        if not isinstance(record, ConsumptionRecord):
            raise TypeError("record must be a ConsumptionRecord")
        with self._conn:
            self._conn.execute(
                "INSERT INTO consumptions (consumer_node, artifact_id, cycle_id, "
                "decision_id, consumed_epoch, capabilities_json, effect_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    record.consumer_node,
                    record.artifact_id,
                    record.cycle_id,
                    record.decision_id,
                    record.consumed_epoch,
                    canonical_json(sorted(record.consumed_capabilities)),
                    canonical_json(dict(record.effect_summary)),
                ),
            )

    # -- resumable idempotency probes --------------------------------------
    def prediction_exists(self, artifact_id: str) -> bool:
        """Whether an ``artifact_id`` prediction row is already inserted."""

        row = self._conn.execute(
            "SELECT 1 FROM predictions WHERE artifact_id = ? LIMIT 1", (artifact_id,)
        ).fetchone()
        return row is not None

    def consumption_exists(self, record: ConsumptionRecord) -> bool:
        """Whether the exact ``(node, artifact, decision, epoch)`` consumption exists."""

        row = self._conn.execute(
            "SELECT 1 FROM consumptions WHERE consumer_node = ? AND artifact_id = ? "
            "AND decision_id = ? AND consumed_epoch = ? LIMIT 1",
            (
                record.consumer_node,
                record.artifact_id,
                record.decision_id,
                record.consumed_epoch,
            ),
        ).fetchone()
        return row is not None

    def consumption_count(self) -> int:
        """Total append-only consumption rows recorded so far."""

        row = self._conn.execute("SELECT COUNT(*) FROM consumptions").fetchone()
        return int(row[0]) if row is not None else 0


    # -- settlements -------------------------------------------------------
    def _decision_record(self, decision_id: str) -> sqlite3.Row:
        row = self._conn.execute(
            "SELECT * FROM decisions WHERE decision_id = ?", (decision_id,)
        ).fetchone()
        if row is None:
            raise LedgerRejection(
                "UNKNOWN_DECISION", f"{decision_id} is not recorded"
            )
        return row

    def _log_revisions(
        self,
        decision_id: str,
        candidates: Sequence[ClosedBarCandidate],
        recorded_epoch: int,
        stored_payload: Mapping[str, Any] | None,
    ) -> None:
        stored_legs = (
            dict(stored_payload["legs"]) if stored_payload is not None else {}
        )
        logged = {
            (row["venue"], row["bar_close_epoch"], row["price"], row["revision"])
            for row in self._conn.execute(
                "SELECT venue, bar_close_epoch, price, revision "
                "FROM settlement_revisions WHERE decision_id = ?",
                (decision_id,),
            )
        }
        with self._conn:
            for candidate in candidates:
                stored = stored_legs.get(candidate.venue, {})
                unchanged = (
                    stored.get("bar_close_epoch") == candidate.bar_close_epoch
                    and stored.get("price") == float(candidate.price)
                    and stored.get("revision") == candidate.revision
                )
                signature = (
                    candidate.venue,
                    candidate.bar_close_epoch,
                    float(candidate.price),
                    candidate.revision,
                )
                if unchanged or signature in logged:
                    continue
                logged.add(signature)
                self._conn.execute(
                    "INSERT INTO settlement_revisions (decision_id, venue, "
                    "bar_close_epoch, price, revision, recorded_epoch) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        decision_id,
                        candidate.venue,
                        candidate.bar_close_epoch,
                        float(candidate.price),
                        candidate.revision,
                        recorded_epoch,
                    ),
                )

    def record_settlement(
        self,
        decision_id: str,
        candidates: Sequence[ClosedBarCandidate] = (),
        open_venues: Iterable[str] = (),
        *,
        now_epoch: int | None = None,
        recorded_epoch: int | None = None,
    ) -> SettlementRecord:
        decision = self._decision_record(decision_id)
        horizon = int(decision["horizon_minutes"])
        origin = int(decision["origin_close_epoch"])
        target = int(decision["target_close_epoch"])
        open_set = set(open_venues)
        for venue in SETTLEMENT_VENUES:
            window = classify_venue_window(
                _CALENDAR_VENUES[venue], origin, horizon
            )
            if window.open_leg_required:
                open_set.add(venue)
        record = evaluate_settlement(
            origin_close_epoch=origin,
            horizon_minutes=horizon,
            target_close_epoch=target,
            candidates=tuple(candidates),
            open_venues=sorted(open_set),
            now_epoch=now_epoch,
        )
        if record.settlement_status == STATUS_TARGET_MISMATCH:
            raise LedgerRejection("TARGET_MISMATCH", decision_id)
        if record.settlement_status == STATUS_EARLY or any(
            leg.status == STATUS_EARLY for leg in record.open_legs()
        ):
            raise LedgerRejection(
                "EARLY_SETTLEMENT_REJECTED",
                f"{decision_id} includes a pre-target bar (lag < 0)",
            )
        if record.settlement_status == STATUS_UNSYNCHRONIZED:
            raise LedgerRejection(
                "UNSYNCHRONIZED_LEGS",
                f"{decision_id} open legs lack one common matched close",
            )
        available = [
            candidate.available_epoch
            for candidate in candidates
            if candidate.available_epoch is not None
        ]
        stamp = (
            int(recorded_epoch)
            if recorded_epoch is not None
            else (max(available) if available else target)
        )
        payload = _settlement_to_payload(record)
        payload_json = canonical_json(payload)
        existing = self._conn.execute(
            "SELECT * FROM settlements WHERE decision_id = ?", (decision_id,)
        ).fetchone()
        if existing is not None and existing["settlement_status"] not in (
            STATUS_PENDING,
            STATUS_MISSING,
        ):
            stored_payload = json.loads(existing["payload_json"])
            self._log_revisions(decision_id, candidates, stamp, stored_payload)
            return _settlement_from_payload(stored_payload)
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO settlements (decision_id, cycle_id, "
                "horizon_minutes, origin_close_epoch, target_close_epoch, "
                "settlement_status, exact_eligible, synchronized, "
                "common_matched_close_epoch, label_available_epoch, "
                "recorded_epoch, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    decision_id,
                    decision["cycle_id"],
                    horizon,
                    origin,
                    target,
                    record.settlement_status,
                    1 if record.exact_eligible else 0,
                    1 if record.synchronized else 0,
                    record.common_matched_close_epoch,
                    record.label_available_epoch,
                    stamp,
                    payload_json,
                ),
            )
        return record


    # -- causal training / support queries ---------------------------------
    def _settled_rows(
        self,
        *,
        target_boundary: int,
        label_boundary: int,
        exact_only: bool,
        horizon_minutes: int | None,
    ) -> tuple[SettledRow, ...]:
        sql = (
            "SELECT s.*, d.origin_bubble_bps, d.tehran_session_id, "
            "d.event_cluster_id FROM settlements s "
            "JOIN decisions d ON d.decision_id = s.decision_id "
            "WHERE s.target_close_epoch <= ? "
            "AND s.label_available_epoch IS NOT NULL "
            "AND s.label_available_epoch <= ?"
        )
        params: list[Any] = [target_boundary, label_boundary]
        if exact_only:
            sql += " AND s.exact_eligible = 1"
        if horizon_minutes is not None:
            sql += " AND s.horizon_minutes = ?"
            params.append(int(horizon_minutes))
        sql += " ORDER BY s.target_close_epoch, s.decision_id"
        mapped = (
            SettledRow(
                decision_id=row["decision_id"],
                cycle_id=row["cycle_id"],
                horizon_minutes=int(row["horizon_minutes"]),
                origin_close_epoch=int(row["origin_close_epoch"]),
                target_close_epoch=int(row["target_close_epoch"]),
                settlement_status=str(row["settlement_status"]),
                exact_eligible=bool(row["exact_eligible"]),
                label_available_epoch=row["label_available_epoch"],
                common_matched_close_epoch=row["common_matched_close_epoch"],
                origin_bubble_bps=float(row["origin_bubble_bps"]),
                tehran_session_id=str(row["tehran_session_id"]),
                event_cluster_id=str(row["event_cluster_id"]),
            )
            for row in self._conn.execute(sql, params)
        )
        return tuple(mapped)

    def query_causally_settled(
        self,
        as_of_cutoff_epoch: int,
        *,
        exact_only: bool = True,
        horizon_minutes: int | None = None,
    ) -> tuple[SettledRow, ...]:
        if isinstance(as_of_cutoff_epoch, bool) or not isinstance(
            as_of_cutoff_epoch, int
        ):
            raise TypeError("as_of_cutoff_epoch must be an int")
        if as_of_cutoff_epoch < 0:
            raise ValueError("as_of_cutoff_epoch must be >= 0")
        return self._settled_rows(
            target_boundary=as_of_cutoff_epoch,
            label_boundary=as_of_cutoff_epoch,
            exact_only=exact_only,
            horizon_minutes=horizon_minutes,
        )

    def query_purged_training_rows(
        self,
        split_origin_epoch: int,
        *,
        embargo_seconds: int = MIN_EMBARGO_SECONDS,
        exact_only: bool = True,
        horizon_minutes: int | None = None,
    ) -> tuple[SettledRow, ...]:
        if isinstance(split_origin_epoch, bool) or not isinstance(
            split_origin_epoch, int
        ):
            raise TypeError("split_origin_epoch must be an int")
        if isinstance(embargo_seconds, bool) or not isinstance(
            embargo_seconds, int
        ):
            raise TypeError("embargo_seconds must be an int")
        if embargo_seconds < MIN_EMBARGO_SECONDS:
            raise ValueError(
                "embargo_seconds must be >= "
                f"{MIN_EMBARGO_SECONDS} (got {embargo_seconds})"
            )
        boundary = split_origin_epoch - embargo_seconds
        return self._settled_rows(
            target_boundary=boundary,
            label_boundary=boundary,
            exact_only=exact_only,
            horizon_minutes=horizon_minutes,
        )

    def count_independent_support(
        self, rows: Iterable[SettledRow | Mapping[str, Any]]
    ) -> SupportCounts:
        materialized = tuple(rows)
        sessions: set[str] = set()
        clusters: set[str] = set()
        for row in materialized:
            session = _field(row, "tehran_session_id")
            cluster = _field(row, "event_cluster_id")
            if isinstance(session, str) and session.strip():
                sessions.add(session)
            if isinstance(cluster, str) and cluster.strip():
                clusters.add(cluster)
        return SupportCounts(
            bar_rows=len(materialized),
            independent_sessions=len(sessions),
            event_clusters=len(clusters),
        )

    def settlement_revisions(self, decision_id: str) -> tuple[dict[str, Any], ...]:
        cursor = self._conn.execute(
            "SELECT decision_id, venue, bar_close_epoch, price, revision, "
            "recorded_epoch FROM settlement_revisions WHERE decision_id = ? "
            "ORDER BY id",
            (decision_id,),
        )
        return tuple(dict(row) for row in cursor)


def _field(row: SettledRow | Mapping[str, Any], name: str) -> Any:
    if isinstance(row, Mapping):
        return row.get(name)
    return getattr(row, name, None)

