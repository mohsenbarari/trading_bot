"""Project privacy-minimized Market Store observations into archived facts."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
import sqlite3
from typing import Any, Mapping

from pydantic import TypeAdapter

from .market_fact_archive import (
    MarketFactArchiveError,
    _fact_semantic_fingerprint,
    build_and_publish_fact,
    stable_fact_id,
)
from .private_pipeline_contracts import FactPayload, content_hash, load_source_registry
from .research_archive import (
    ResearchArchiveKey,
    archive_fact_research_context,
    has_archived_research_context,
    research_contexts_for_rows,
)
from .xau_model_input import (
    XAU_MODEL_INPUT_BUCKET_SECONDS,
    XAU_MODEL_INPUT_EXPORT_SETTLE_SECONDS,
    xau_model_input_bucket,
)


PROJECTION_VERSION = "market-fact-projection-v2-xau-model-input"
MAX_EXPORT_PER_CYCLE = 5_000
XAU_MODEL_INPUT_REFRESH_PER_CYCLE = 50_000
HISTORY_DISCOVERY_WINDOW = 500
RESEARCH_CONTEXT_SOURCES = frozenset(
    {
        "GROUP_1",
        "GROUP_2",
        "PRIVATE_GOLD_CHANNEL",
        "MELTED_AGGREGATE",
        "MELTED_FLOW",
    }
)
_REASON_TOKEN = re.compile(r"[^A-Z0-9_]+")
_FACT_PAYLOAD_ADAPTER = TypeAdapter(FactPayload)


class MarketFactProjectionError(RuntimeError):
    """A payload-free projection failure."""


def _normalize_projection_payload(value: Mapping[str, Any]) -> FactPayload:
    return _FACT_PAYLOAD_ADAPTER.validate_python(value)


@dataclass(frozen=True, slots=True)
class ExportReport:
    selected: int
    published: int
    unchanged: int
    rejected: int
    research_contexts_required: int = 0
    research_contexts_archived: int = 0
    research_contexts_unavailable: int = 0


def initialize_export_ledger(connection: sqlite3.Connection) -> None:
    connection.executescript(
        f"""
        CREATE TABLE IF NOT EXISTS market_fact_export_ledger (
            event_key BLOB PRIMARY KEY,
            observation_inserted_at_utc TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('SUCCESS','REJECTED')),
            fact_id TEXT,
            fact_revision INTEGER,
            reason_code TEXT,
            attempts INTEGER NOT NULL CHECK(attempts > 0),
            updated_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS market_fact_export_retry_idx
        ON market_fact_export_ledger(status,observation_inserted_at_utc);
        CREATE TABLE IF NOT EXISTS market_fact_export_semantics (
            event_key BLOB PRIMARY KEY,
            observation_inserted_at_utc TEXT NOT NULL,
            fact_id TEXT NOT NULL CHECK(length(fact_id)=64),
            fact_revision INTEGER NOT NULL CHECK(fact_revision>0),
            source_sequence INTEGER NOT NULL CHECK(source_sequence>0),
            delivery_sequence INTEGER NOT NULL CHECK(delivery_sequence>0),
            payload_hash TEXT NOT NULL CHECK(length(payload_hash)=64),
            quality_state TEXT NOT NULL,
            semantic_fingerprint TEXT NOT NULL CHECK(length(semantic_fingerprint)=64),
            envelope_hash TEXT NOT NULL CHECK(length(envelope_hash)=64),
            updated_at_utc TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS market_fact_export_history (
            fact_id TEXT NOT NULL CHECK(length(fact_id)=64),
            fact_revision INTEGER NOT NULL CHECK(fact_revision>0),
            event_key BLOB NOT NULL,
            observation_inserted_at_utc TEXT NOT NULL,
            source_sequence INTEGER NOT NULL CHECK(source_sequence>0),
            delivery_sequence INTEGER NOT NULL CHECK(delivery_sequence>0),
            payload_hash TEXT NOT NULL CHECK(length(payload_hash)=64),
            quality_state TEXT NOT NULL,
            semantic_fingerprint TEXT NOT NULL CHECK(length(semantic_fingerprint)=64),
            envelope_hash TEXT NOT NULL CHECK(length(envelope_hash)=64),
            exported_at_utc TEXT NOT NULL,
            PRIMARY KEY(fact_id,fact_revision)
        );
        CREATE INDEX IF NOT EXISTS market_fact_export_history_event_idx
        ON market_fact_export_history(event_key,fact_revision);
        CREATE TABLE IF NOT EXISTS market_fact_export_discovery_cursor (
            partition_name TEXT PRIMARY KEY,
            last_order_key INTEGER NOT NULL CHECK(last_order_key>=0)
        );
        CREATE INDEX IF NOT EXISTS idx_market_observations_export_event_time
        ON market_observations(event_time_utc DESC,id DESC);
        CREATE INDEX IF NOT EXISTS idx_market_observations_export_non_xau_id
        ON market_observations(id) WHERE source_code<>'XAUUSD';
        CREATE INDEX IF NOT EXISTS idx_market_observations_export_non_xau_state
        ON market_observations(id,event_key,inserted_at_utc,source_code)
        WHERE source_code<>'XAUUSD';
        CREATE INDEX IF NOT EXISTS idx_market_observations_export_xau_state
        ON market_observations(event_key,inserted_at_utc,id,source_code)
        WHERE source_code='XAUUSD';
        CREATE INDEX IF NOT EXISTS idx_market_observations_export_source_latest
        ON market_observations(source_code,event_time_utc DESC,id DESC)
        WHERE source_code<>'XAUUSD';
        CREATE INDEX IF NOT EXISTS market_fact_export_ledger_state_idx
        ON market_fact_export_ledger(
            event_key,observation_inserted_at_utc,status,reason_code
        );
        CREATE INDEX IF NOT EXISTS market_fact_export_semantics_state_idx
        ON market_fact_export_semantics(event_key,observation_inserted_at_utc);
        CREATE TABLE IF NOT EXISTS market_xau_model_input_buckets (
            bucket_number INTEGER PRIMARY KEY,
            selected_event_key BLOB NOT NULL UNIQUE,
            selected_event_time_utc TEXT NOT NULL,
            selected_inserted_at_utc TEXT NOT NULL,
            selected_observation_id INTEGER NOT NULL CHECK(selected_observation_id>0),
            updated_at_utc TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS market_xau_model_input_cursor (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            last_inserted_at_utc TEXT NOT NULL,
            last_observation_id INTEGER NOT NULL CHECK(last_observation_id>=0),
            updated_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS market_xau_model_input_insert_cursor_idx
        ON market_observations(
            source_code,
            (CASE WHEN instr(inserted_at_utc,'.')=0
                  THEN replace(inserted_at_utc,'Z','.000000Z')
                  ELSE inserted_at_utc END),
            id
        ) WHERE source_code='XAUUSD';
        CREATE INDEX IF NOT EXISTS market_xau_model_input_bucket_lookup_idx
        ON market_observations(
            source_code,
            (CAST(strftime('%s',event_time_utc) AS INTEGER)
             / {XAU_MODEL_INPUT_BUCKET_SECONDS}),
            event_time_utc DESC,
            id DESC
        ) WHERE source_code='XAUUSD';
        """
    )
    cursor = connection.execute(
        "SELECT 1 FROM market_xau_model_input_cursor WHERE singleton=1"
    ).fetchone()
    if cursor is None:
        # One-time, deterministic adoption of an existing raw XAU Store.  Raw
        # quotes remain intact; this small materialized index only identifies
        # the latest real quote in each established 15-second input bucket.
        connection.execute(
            f"""
            INSERT INTO market_xau_model_input_buckets(
                bucket_number,selected_event_key,selected_event_time_utc,
                selected_inserted_at_utc,selected_observation_id,updated_at_utc
            )
            SELECT bucket_number,event_key,event_time_utc,insert_order,id,
                   strftime('%Y-%m-%dT%H:%M:%SZ','now')
            FROM (
                SELECT id,event_key,event_time_utc,
                       CASE WHEN instr(inserted_at_utc,'.')=0
                            THEN replace(inserted_at_utc,'Z','.000000Z')
                            ELSE inserted_at_utc END AS insert_order,
                       CAST(strftime('%s',event_time_utc) AS INTEGER)
                           / {XAU_MODEL_INPUT_BUCKET_SECONDS} AS bucket_number,
                       ROW_NUMBER() OVER (
                           PARTITION BY CAST(strftime('%s',event_time_utc) AS INTEGER)
                                        / {XAU_MODEL_INPUT_BUCKET_SECONDS}
                           ORDER BY event_time_utc DESC,id DESC
                       ) AS bucket_rank
                FROM market_observations
                WHERE source_code='XAUUSD'
            )
            WHERE bucket_rank=1
            """
        )
        latest = connection.execute(
            """
            SELECT CASE WHEN instr(inserted_at_utc,'.')=0
                        THEN replace(inserted_at_utc,'Z','.000000Z')
                        ELSE inserted_at_utc END AS insert_order,id
            FROM market_observations
            WHERE source_code='XAUUSD'
            ORDER BY insert_order DESC,id DESC
            LIMIT 1
            """
        ).fetchone()
        connection.execute(
            """
            INSERT INTO market_xau_model_input_cursor(
                singleton,last_inserted_at_utc,last_observation_id,updated_at_utc
            ) VALUES(1,?,?,strftime('%Y-%m-%dT%H:%M:%SZ','now'))
            """,
            (
                str(latest["insert_order"]) if latest is not None else "",
                int(latest["id"]) if latest is not None else 0,
            ),
        )


def _refresh_xau_model_input_buckets(
    connection: sqlite3.Connection,
    *,
    max_rows: int = MAX_EXPORT_PER_CYCLE,
) -> int:
    """Incrementally index new/edited raw XAU rows without deleting raw data."""

    state = connection.execute(
        "SELECT last_inserted_at_utc,last_observation_id "
        "FROM market_xau_model_input_cursor WHERE singleton=1"
    ).fetchone()
    if state is None:
        raise MarketFactProjectionError("xau_model_input_cursor_missing")
    insert_order_expr = (
        "CASE WHEN instr(inserted_at_utc,'.')=0 "
        "THEN replace(inserted_at_utc,'Z','.000000Z') "
        "ELSE inserted_at_utc END"
    )
    rows = connection.execute(
        f"""
        SELECT id,event_key,event_time_utc,
               {insert_order_expr} AS insert_order
        FROM market_observations
        WHERE source_code='XAUUSD'
          AND ({insert_order_expr})>=?
          AND (
                ({insert_order_expr})>?
                OR (
                    ({insert_order_expr})=?
                    AND id>?
                )
              )
        ORDER BY insert_order,id
        LIMIT ?
        """,
        (
            str(state["last_inserted_at_utc"]),
            str(state["last_inserted_at_utc"]),
            str(state["last_inserted_at_utc"]),
            int(state["last_observation_id"]),
            max(1, int(max_rows)),
        ),
    ).fetchall()
    for row in rows:
        bucket = xau_model_input_bucket(row["event_time_utc"])
        connection.execute(
            """
            INSERT INTO market_xau_model_input_buckets(
                bucket_number,selected_event_key,selected_event_time_utc,
                selected_inserted_at_utc,selected_observation_id,updated_at_utc
            ) VALUES(?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%SZ','now'))
            ON CONFLICT(bucket_number) DO UPDATE SET
                selected_event_key=excluded.selected_event_key,
                selected_event_time_utc=excluded.selected_event_time_utc,
                selected_inserted_at_utc=excluded.selected_inserted_at_utc,
                selected_observation_id=excluded.selected_observation_id,
                updated_at_utc=excluded.updated_at_utc
            WHERE excluded.selected_event_time_utc>
                      market_xau_model_input_buckets.selected_event_time_utc
               OR (
                    excluded.selected_event_time_utc=
                        market_xau_model_input_buckets.selected_event_time_utc
                    AND excluded.selected_observation_id>
                        market_xau_model_input_buckets.selected_observation_id
                  )
            """,
            (
                bucket,
                row["event_key"],
                str(row["event_time_utc"]),
                str(row["insert_order"]),
                int(row["id"]),
            ),
        )
    if rows:
        latest = rows[-1]
        connection.execute(
            """
            UPDATE market_xau_model_input_cursor
            SET last_inserted_at_utc=?,last_observation_id=?,
                updated_at_utc=strftime('%Y-%m-%dT%H:%M:%SZ','now')
            WHERE singleton=1
            """,
            (str(latest["insert_order"]), int(latest["id"])),
        )
    return len(rows)


def _bounded_export_history(market, *, pending, excluded, limit):
    """Discover old work in bounded cyclic windows, retaining unselected work.

    No permanent ledger/ACK reset. The cursor belongs only to discovery, and is
    committed with the normal export transaction. A full sweep wraps so edits
    and retractions behind a prior window are eventually rediscovered as well.
    """
    windows = {}
    pending_rows = {}
    for partition in ("non_xau", "xau"):
        row = market.execute("SELECT last_order_key FROM market_fact_export_discovery_cursor WHERE partition_name=?", (partition,)).fetchone()
        previous = int(row[0]) if row else 0
        if partition == "non_xau":
            window = market.execute(
                "SELECT id AS order_key,id FROM market_observations INDEXED BY idx_market_observations_export_non_xau_state "
                "WHERE source_code<>'XAUUSD' AND id>? ORDER BY id LIMIT ?",
                (previous, HISTORY_DISCOVERY_WINDOW),
            ).fetchall()
        else:
            window = market.execute(
                "SELECT bucket_number AS order_key,selected_observation_id AS id FROM market_xau_model_input_buckets "
                "WHERE bucket_number>? AND CAST(strftime('%s','now') AS INTEGER) >= "
                f"(bucket_number+1)*{XAU_MODEL_INPUT_BUCKET_SECONDS}+{XAU_MODEL_INPUT_EXPORT_SETTLE_SECONDS} "
                "ORDER BY bucket_number LIMIT ?", (previous, HISTORY_DISCOVERY_WINDOW),
            ).fetchall()
        windows[partition] = (previous, window)
        identities = tuple(int(item["id"]) for item in window)
        if not identities:
            continue
        placeholders = ",".join("?" for _ in identities)
        for item in market.execute(
            "SELECT o.id,o.event_key FROM market_observations o "
            "LEFT JOIN market_fact_export_ledger l INDEXED BY market_fact_export_ledger_state_idx ON l.event_key=o.event_key "
            "LEFT JOIN market_fact_export_semantics s INDEXED BY market_fact_export_semantics_state_idx ON s.event_key=o.event_key "
            f"WHERE o.id IN ({placeholders}) AND {pending}", identities,
        ):
            if bytes(item["event_key"]) not in excluded:
                pending_rows[int(item["id"])] = item
    selected = set(sorted(pending_rows)[:limit])
    for partition, (previous, window) in windows.items():
        safe_key = previous
        for item in window:
            identity = int(item["id"])
            if identity in pending_rows and identity not in selected:
                break  # Never advance past pending work left outside this batch.
            safe_key = int(item["order_key"])
        if not window:
            safe_key = 0  # End of sweep, not a stream/checkpoint reset.
        market.execute(
            "INSERT INTO market_fact_export_discovery_cursor VALUES(?,?) ON CONFLICT(partition_name) DO UPDATE SET last_order_key=excluded.last_order_key",
            (partition, safe_key),
        )
    if not selected:
        return []
    return market.execute("SELECT * FROM market_observations WHERE id IN (" + ",".join("?" for _ in selected) + ") ORDER BY id", tuple(sorted(selected))).fetchall()


def _pending_export_rows(
    market: sqlite3.Connection,
    *,
    max_rows: int,
    force_event_keys: tuple[bytes, ...] | None = None,
) -> list[sqlite3.Row]:
    if force_event_keys is not None:
        keys = tuple(dict.fromkeys(bytes(value) for value in force_event_keys))
        if not keys:
            return []
        if len(keys) > max_rows or any(len(value) != 32 for value in keys):
            raise MarketFactProjectionError(
                "market_fact_projection_force_scope_invalid"
            )
        placeholders = ",".join("?" for _ in keys)
        return market.execute(
            f"""
            SELECT o.*
            FROM market_observations o
            WHERE o.event_key IN ({placeholders})
            ORDER BY o.event_time_utc,
                     CASE o.event_type WHEN 'OFFER' THEN 0 WHEN 'TRADE' THEN 1 ELSE 2 END,
                     o.event_key
            """,
            keys,
        ).fetchall()
    # Indexing raw XAU observations is local SQLite work and must not inherit
    # the much smaller network export batch.  Coupling both limits made a
    # replay leave the latest 15-second XAU bucket hours behind even after all
    # raw observations had been projected successfully.
    _refresh_xau_model_input_buckets(
        market,
        max_rows=max(max_rows, XAU_MODEL_INPUT_REFRESH_PER_CYCLE),
    )
    eligible = f"""
        (o.source_code<>'XAUUSD' OR EXISTS (
            SELECT 1
            FROM market_xau_model_input_buckets b
            WHERE b.selected_event_key=o.event_key
              AND CAST(strftime('%s','now') AS INTEGER) >=
                  (b.bucket_number + 1) * {XAU_MODEL_INPUT_BUCKET_SECONDS}
                  + {XAU_MODEL_INPUT_EXPORT_SETTLE_SECONDS}
        ))
    """
    pending = """
        (l.event_key IS NULL
         OR l.observation_inserted_at_utc<>o.inserted_at_utc
         OR (
              l.status='SUCCESS'
              AND (
                  s.event_key IS NULL
                  OR s.observation_inserted_at_utc<>o.inserted_at_utc
              )
            )
         OR (
              l.status='REJECTED'
              AND instr(COALESCE(l.reason_code,''),'fact_payload_hash_mismatch')>0
            )
        )
    """

    def select(
        extra_where: str, parameters: tuple[object, ...], limit: int,
        *, from_sql: str = "market_observations o", eligibility: str = eligible,
        columns: str = "o.*",
    ):
        return market.execute(
            f"""
            SELECT {columns}
            FROM {from_sql}
            LEFT JOIN market_fact_export_ledger l
              INDEXED BY market_fact_export_ledger_state_idx ON l.event_key=o.event_key
            LEFT JOIN market_fact_export_semantics s
              INDEXED BY market_fact_export_semantics_state_idx ON s.event_key=o.event_key
            WHERE {eligibility} AND {pending} {extra_where}
            LIMIT ?
            """,
            (*parameters, limit),
        ).fetchall()

    def select_live_reference(
        source: str,
        limit: int,
        excluded: tuple[bytes, ...] = (),
    ):
        exclusion = (
            "AND o.event_key NOT IN (" + ",".join("?" for _ in excluded) + ") "
            if excluded
            else ""
        )
        if source == "XAUUSD":
            return select(
                exclusion + "ORDER BY b.bucket_number DESC",
                excluded,
                limit,
                from_sql=(
                    "market_xau_model_input_buckets b CROSS JOIN "
                    "market_observations o INDEXED BY idx_market_observations_export_xau_state"
                ),
                eligibility=(
                    "o.event_key=b.selected_event_key AND o.source_code='XAUUSD' "
                    "AND b.bucket_number >= CAST(strftime('%s','now') AS INTEGER) / "
                    f"{XAU_MODEL_INPUT_BUCKET_SECONDS} - {600 // XAU_MODEL_INPUT_BUCKET_SECONDS} "
                    "AND CAST(strftime('%s','now') AS INTEGER) >= "
                    f"(b.bucket_number + 1) * {XAU_MODEL_INPUT_BUCKET_SECONDS} "
                    f"+ {XAU_MODEL_INPUT_EXPORT_SETTLE_SECONDS}"
                ),
            )
        order_by = (
            "ORDER BY o.event_time_utc DESC,"
            "CASE o.trade_form WHEN 'PAPER_NORMAL' THEN 0 ELSE 1 END,"
            "CASE o.settlement_term WHEN 'TODAY' THEN 0 WHEN 'TOMORROW' THEN 1 ELSE 2 END,"
            "o.id DESC"
            if source == "PRIVATE_GOLD_PAPER_MINUTE"
            else "ORDER BY o.event_time_utc DESC,o.id DESC"
        )
        return select(
            "AND o.source_code=? "
            + exclusion
            + "AND o.event_time_utc >= "
            + "strftime('%Y-%m-%dT%H:%M:%SZ','now','-10 minutes') "
            + order_by,
            (source, *excluded),
            limit,
            from_sql="market_observations o INDEXED BY idx_market_observations_export_source_latest",
            eligibility="o.source_code<>'XAUUSD'",
        )

    def select_live_group(
        source: str,
        limit: int,
        excluded: tuple[bytes, ...] = (),
    ):
        exclusion = (
            "AND o.event_key NOT IN (" + ",".join("?" for _ in excluded) + ") "
            if excluded
            else ""
        )
        return select(
            "AND o.source_code=? "
            + exclusion
            + "AND o.event_time_utc >= "
            + "strftime('%Y-%m-%dT%H:%M:%SZ','now','-10 minutes') "
            + "ORDER BY CASE o.event_type WHEN 'OFFER' THEN 0 ELSE 1 END,"
            + "o.event_time_utc DESC,o.id DESC",
            (source, *excluded),
            limit,
            from_sql="market_observations o INDEXED BY idx_market_observations_export_source_latest",
            eligibility="o.source_code<>'XAUUSD'",
        )

    # Coin-group facts are the primary estimator input and must not be starved
    # by the continuous public-reference stream. Offers sort ahead of trades,
    # so dependent trades follow their offer roots in this or an earlier batch.
    references = [code for code, source in load_source_registry().by_code().items()
                  if source.transfer_to_bot and code not in {"GROUP_1", "GROUP_2"}]
    fair_batch = max_rows >= max(10, len(references) + 3)
    if fair_batch:
        # A day of coin replay must not hide fresh gold/Herat references from
        # the model. Bound every source's live share, and reserve history work.
        # Source-time indexes restrict empty/acknowledged searches to ten
        # minutes instead of sorting the entire permanent group history.
        rows = []
        history_reserve = min(max(1, max_rows // 5), max_rows - len(references) - 2)
        live_target = max(0, max_rows - history_reserve)
        group_budget = min(max_rows // 2, max_rows - len(references) - history_reserve)
        group_share = max(1, group_budget // 2)
        overflow_groups: list[str] = []
        for source in ("GROUP_1", "GROUP_2"):
            # A newly resolved old offer is new economic knowledge too. Its
            # source clock must remain historical, but waiting for the cyclic
            # history scan leaves the dashboard showing its superseded review
            # state. Reserve a bounded share for recent-availability revisions
            # using the existing source/availability index; preserve live and
            # other-source capacity and the original observation clocks.
            revisions = select(
                "AND o.source_code=? AND o.available_at_utc >= "
                "strftime('%Y-%m-%dT%H:%M:%SZ','now','-2 hours') "
                "AND o.event_time_utc < "
                "strftime('%Y-%m-%dT%H:%M:%SZ','now','-10 minutes') "
                "ORDER BY CASE o.event_type WHEN 'OFFER' THEN 0 ELSE 1 END,"
                "o.available_at_utc,o.id", (source,), max(1, group_share // 4),
                from_sql="market_observations o INDEXED BY idx_market_observations_source_available",
                eligibility="o.source_code<>'XAUUSD'",
            )
            rows.extend(revisions)
            live_limit = group_share - len(revisions)
            live_group = (
                select_live_group(source, live_limit)
                if live_limit > 0
                else []
            )
            rows.extend(live_group)
            if live_limit > 0 and len(live_group) >= live_limit:
                overflow_groups.append(source)
        reference_share = max(
            1, (live_target - len(rows)) // max(1, len(references))
        )
        overflow_references: list[str] = []
        for source in references:
            remaining_live = live_target - len(rows)
            if remaining_live <= 0:
                break
            share = min(reference_share, remaining_live)
            batch = select_live_reference(source, share)
            rows.extend(batch)
            if len(batch) >= share:
                overflow_references.append(source)
        for candidates, selector in (
            (overflow_references, select_live_reference),
            (overflow_groups, select_live_group),
        ):
            active = list(candidates)
            while active and len(rows) < live_target:
                remaining_live = live_target - len(rows)
                per_source = max(1, remaining_live // len(active))
                next_active: list[str] = []
                excluded_keys = tuple(bytes(row["event_key"]) for row in rows)
                for source in active:
                    remaining_live = live_target - len(rows)
                    if remaining_live <= 0:
                        break
                    share = min(per_source, remaining_live)
                    batch = selector(source, share, excluded_keys)
                    if batch:
                        rows.extend(batch)
                        excluded_keys = tuple(
                            bytes(row["event_key"]) for row in rows
                        )
                    if len(batch) >= share:
                        next_active.append(source)
                active = next_active
    else:
        rows = select(
            "AND o.source_code IN ('GROUP_1','GROUP_2') "
            "ORDER BY CASE o.event_type WHEN 'OFFER' THEN 0 ELSE 1 END,"
            "o.event_time_utc DESC,o.id DESC", (), max_rows,
        )
    remaining = max_rows - len(rows)
    if remaining:
        if fair_batch:
            rows.extend(_bounded_export_history(
                market, pending=pending,
                excluded={bytes(row["event_key"]) for row in rows}, limit=remaining,
            ))
            return rows
        selected = tuple(bytes(row["event_key"]) for row in rows)
        exclusion = (
            "AND o.event_key NOT IN ("
            + ",".join("?" for _ in selected)
            + ") "
            if selected
            else ""
        )
        fresh = select(
            exclusion
            + "AND o.event_time_utc >= "
            + "strftime('%Y-%m-%dT%H:%M:%SZ','now','-10 minutes') "
            + "ORDER BY o.event_time_utc DESC,o.id DESC",
            selected,
            max(0, remaining - min(remaining, history_reserve)) if fair_batch else remaining,
        )
        fresh.sort(
            key=lambda row: (
                str(row["event_time_utc"]),
                {"OFFER": 0, "TRADE": 1}.get(str(row["event_type"]), 2),
                bytes(row["event_key"]),
            )
        )
        rows.extend(fresh)
        remaining -= len(fresh)
    if remaining:
        selected = tuple(bytes(row["event_key"]) for row in rows)
        exclusion = (
            "AND o.event_key NOT IN ("
            + ",".join("?" for _ in selected)
            + ") "
            if selected
            else ""
        )
        # Most stored history consists of raw XAU ticks, while only one real
        # tick per closed 15-second bucket is eligible for model transport.
        # Scanning every raw row by ID to find the next pending fact caused
        # multi-GB reads on every cycle. Scan the non-XAU partial index and
        # drive XAU from its selected bucket keys instead. The first N rows
        # of each disjoint partition contain the exact global first N IDs.
        historical = select(
            exclusion + "AND o.source_code<>'XAUUSD' ORDER BY o.id",
            selected, remaining,
            from_sql=("market_observations o INDEXED BY "
                      "idx_market_observations_export_non_xau_state"),
            eligibility="1", columns="o.id",
        )
        historical.extend(select(
            exclusion + "ORDER BY o.id", selected, remaining,
            from_sql=("market_xau_model_input_buckets b "
                      "CROSS JOIN market_observations o INDEXED BY "
                      "idx_market_observations_export_xau_state"),
            columns="o.id", eligibility=(
                "o.event_key=b.selected_event_key AND o.source_code='XAUUSD' "
                "AND CAST(strftime('%s','now') AS INTEGER) >= "
                f"(b.bucket_number + 1) * {XAU_MODEL_INPUT_BUCKET_SECONDS} "
                f"+ {XAU_MODEL_INPUT_EXPORT_SETTLE_SECONDS}"
            ),
        ))
        # Read wide payload rows only after bounded candidate selection. All
        # non-XAU readiness checks now use covering indexes, including both
        # receipts; no per-row random read of the large payload tables.
        identities = tuple(int(row["id"]) for row in
                           sorted(historical, key=lambda row: int(row["id"]))[:remaining])
        if identities:
            rows.extend(market.execute(
                "SELECT * FROM market_observations WHERE id IN ("
                + ",".join("?" for _ in identities) + ") ORDER BY id", identities,
            ).fetchall())
    return rows


def _quality(value: str) -> str:
    return {
        "ELIGIBLE": "ELIGIBLE",
        "PENDING_REVIEW": "REVIEW",
        "AMBIGUOUS": "REVIEW",
        "REJECTED": "REJECTED",
        "IGNORED": "AUDIT_ONLY",
    }.get(value.upper(), "REJECTED")


def _reason_codes(row: sqlite3.Row, attributes: Mapping[str, Any]) -> tuple[str, ...]:
    values: list[str] = []
    if _quality(str(row["quality_state"])) != "ELIGIBLE":
        candidate = str(attributes.get("resolution_reason") or row["quality_state"])
        token = _REASON_TOKEN.sub("_", candidate.upper()).strip("_")[:95]
        if token and (token[0].isalpha()):
            values.append(token)
    if bool(row["is_conditional"]):
        values.append("CONDITIONAL_MARKET_FACT")
        severity_raw = attributes.get("condition_severity_score")
        if isinstance(severity_raw, (int, float)) and not isinstance(severity_raw, bool):
            severity = int(severity_raw)
            if severity > 0:
                if severity <= 30:
                    values.append("CONDITION_SEVERITY_LOW")
                elif severity <= 65:
                    values.append("CONDITION_SEVERITY_MEDIUM")
                else:
                    values.append("CONDITION_SEVERITY_HIGH")
    return tuple(dict.fromkeys(values))


def _attributes(row: sqlite3.Row) -> dict[str, Any]:
    try:
        value = json.loads(str(row["attributes_json"] or "{}"))
    except (TypeError, ValueError) as exc:
        raise MarketFactProjectionError("market_fact_projection_attributes_invalid") from exc
    if not isinstance(value, dict):
        raise MarketFactProjectionError("market_fact_projection_attributes_invalid")
    return value


def observation_fact_semantics(
    market: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    source_sequence: int,
) -> tuple[str, str, str]:
    """Return payload hash, transfer quality and full semantic fingerprint."""

    source_code = str(row["source_code"])
    source = load_source_registry().by_code().get(source_code)
    if source is None or not source.transfer_to_bot:
        raise MarketFactProjectionError(
            "market_fact_projection_source_not_transferable"
        )
    payload = observation_payload(market, row)
    quality_state = _quality(str(row["quality_state"]))
    normalized_payload = _normalize_projection_payload(payload)
    payload_hash = content_hash(normalized_payload)
    fingerprint = _fact_semantic_fingerprint(
        event_key=bytes(row["event_key"]).hex(),
        origin_event_key=bytes(row["event_key"]).hex(),
        source_code=source_code,
        stream_id=source.fact_stream_id,
        source_sequence=source_sequence,
        occurred_at_utc=str(row["event_time_utc"]),
        available_at_utc=str(row["available_at_utc"]),
        parser_version=str(row["parser_version"]),
        quality_state=quality_state,
        quality_reason_codes=_reason_codes(row, _attributes(row)),
        payload=normalized_payload,
    )
    return payload_hash, quality_state, fingerprint


def _root_offer_fact_id(row: sqlite3.Row, attributes: Mapping[str, Any]) -> str:
    event_key = str(attributes.get("root_offer_event_key") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", event_key):
        raise MarketFactProjectionError("market_fact_projection_offer_reference_missing")
    return stable_fact_id(
        source_code=str(row["source_code"]),
        event_key=event_key,
        fact_kind=(
            "COIN_OFFER"
            if str(row["source_code"]).startswith("GROUP_")
            else "PRIVATE_GOLD_OFFER"
        ),
    )


def _require_root_offer_observation(
    market: sqlite3.Connection,
    row: sqlite3.Row,
    attributes: Mapping[str, Any],
) -> None:
    event_key = str(attributes.get("root_offer_event_key") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", event_key):
        raise MarketFactProjectionError("market_fact_projection_offer_reference_missing")
    root = market.execute(
        "SELECT source_code,event_type FROM market_observations WHERE event_key=?",
        (bytes.fromhex(event_key),),
    ).fetchone()
    if (
        root is None
        or str(root["source_code"]) != str(row["source_code"])
        or str(root["event_type"]) != "OFFER"
    ):
        raise MarketFactProjectionError(
            "market_fact_projection_offer_dependency_missing"
        )


def _root_quantity(
    market: sqlite3.Connection,
    attributes: Mapping[str, Any],
) -> str | None:
    key = str(attributes.get("root_offer_event_key") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        return None
    row = market.execute(
        "SELECT quantity_value FROM market_observations WHERE event_key=?",
        (bytes.fromhex(key),),
    ).fetchone()
    return str(row[0]) if row and row[0] is not None else None


def observation_payload(
    market: sqlite3.Connection,
    row: sqlite3.Row,
) -> dict[str, Any]:
    source = str(row["source_code"])
    event_type = str(row["event_type"])
    attributes = _attributes(row)
    quantity = str(row["quantity_value"]) if row["quantity_value"] is not None else None
    quantity_unit = str(row["quantity_unit"]) if row["quantity_unit"] is not None else None
    if source in {"GROUP_1", "GROUP_2"} and event_type == "OFFER":
        return {
            "kind": "COIN_OFFER",
            "group_code": int(source[-1]),
            "instrument": str(row["instrument"]),
            "side": str(row["side"]),
            "settlement": str(row["settlement_term"]),
            "trade_form": str(row["trade_form"]),
            "offered_price_value": str(row["price_value"]),
            "price_unit": str(row["price_unit"]),
            "quantity_value": quantity,
            "quantity_unit": quantity_unit,
        }
    if source in {"GROUP_1", "GROUP_2"} and event_type == "TRADE":
        _require_root_offer_observation(market, row, attributes)
        quality = _quality(str(row["quality_state"]))
        if quality == "ELIGIBLE":
            root_quantity = _root_quantity(market, attributes)
            outcome = "CONFIRMED_FULL"
            if root_quantity is not None and quantity is not None:
                from decimal import Decimal

                if Decimal(quantity) < Decimal(root_quantity):
                    outcome = "CONFIRMED_PARTIAL"
            return {
                "kind": "COIN_TRADE",
                "offer_fact_id": _root_offer_fact_id(row, attributes),
                "outcome": outcome,
                "agreed_price_value": str(row["price_value"]),
                "price_unit": str(row["price_unit"]),
                "agreed_quantity_value": quantity,
                "quantity_unit": quantity_unit,
            }
        return {
            "kind": "COIN_TRADE",
            "offer_fact_id": _root_offer_fact_id(row, attributes),
            "outcome": "AMBIGUOUS" if quality == "REVIEW" else "REJECTED",
        }
    if source == "PRIVATE_GOLD_CHANNEL" and event_type == "OFFER":
        return {
            "kind": "PRIVATE_GOLD_OFFER",
            "instrument": "MELTED_GOLD_PRIVATE",
            "side": str(row["side"]),
            "settlement": str(row["settlement_term"]),
            "trade_form": str(row["trade_form"]),
            "offered_price_value": str(row["price_value"]),
            "price_unit": "TOMAN_PER_MESGHAL_750",
            "quantity_value": quantity,
            "quantity_unit": quantity_unit,
            "lifetime_seconds": 120,
        }
    if source == "PRIVATE_GOLD_CHANNEL" and event_type == "TRADE":
        _require_root_offer_observation(market, row, attributes)
        remaining = attributes.get("remaining_quantity")
        offer_quantity = attributes.get("offer_quantity")
        outcome = "FULL"
        if remaining not in {None, 0, "0"}:
            outcome = "PARTIAL"
        executed = quantity
        if executed is None and offer_quantity is not None and remaining is not None:
            from decimal import Decimal

            executed = str(Decimal(str(offer_quantity)) - Decimal(str(remaining)))
        return {
            "kind": "PRIVATE_GOLD_OUTCOME",
            "offer_fact_id": _root_offer_fact_id(row, attributes),
            "outcome": outcome,
            "executed_quantity_value": executed,
            "remaining_quantity_value": str(remaining) if remaining is not None else None,
            "quantity_unit": quantity_unit,
        }
    if source in {
        "XAUUSD",
        "WALLEX_PUBLIC_API",
        "BINANCE_PAXG_PUBLIC_API",
    }:
        side = str(row["side"])
        return {
            "kind": "EXTERNAL_QUOTE",
            "instrument": str(row["instrument"]),
            "quote_kind": {"BUY": "BID", "SELL": "ASK", "MID": "MID"}.get(
                side, "LAST"
            ),
            "price_value": str(row["price_value"]),
            "price_unit": str(row["price_unit"]),
            "currency": str(row["currency"]),
        }
    return {
        "kind": "OBSERVATION",
        "instrument": str(row["instrument"]),
        "event_type": event_type,
        "side": str(row["side"]),
        "settlement": str(row["settlement_term"]),
        "trade_form": str(row["trade_form"]),
        "price_value": str(row["price_value"]),
        "price_unit": str(row["price_unit"]),
        "currency": str(row["currency"]),
        "quantity_value": quantity,
        "quantity_unit": quantity_unit,
    }


def _ensure_offer_dependency_archived(
    market: sqlite3.Connection,
    archive_connection,
    row: sqlite3.Row,
    payload: Mapping[str, Any],
    *,
    capture_staging: sqlite3.Connection | None = None,
    research_key: ResearchArchiveKey | None = None,
) -> tuple[int, int]:
    """Materialize a real offer parent before its dependent trade/outcome.

    The SQLite export ledger is not proof that a PostgreSQL projection still
    exists after a restore.  Check the authoritative projection and replay the
    existing canonical parent when it is absent.  No synthetic parent is ever
    created and no missing local dependency is waived.
    """

    kind = str(payload.get("kind") or "")
    table = {
        "COIN_TRADE": "market_data.coin_offers",
        "PRIVATE_GOLD_OUTCOME": "market_data.private_gold_offers",
    }.get(kind)
    if table is None:
        return 0, 0
    offer_fact_id = str(payload.get("offer_fact_id") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", offer_fact_id):
        raise MarketFactProjectionError(
            "market_fact_projection_offer_reference_missing"
        )
    with archive_connection.cursor() as cursor:
        cursor.execute(
            f"SELECT 1 FROM {table} WHERE fact_id=decode(%s,'hex')",
            (offer_fact_id,),
        )
        if cursor.fetchone() is not None:
            return 0, 0

    attributes = _attributes(row)
    parent_event_key = str(attributes.get("root_offer_event_key") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", parent_event_key):
        raise MarketFactProjectionError(
            "market_fact_projection_offer_reference_missing"
        )
    parent = market.execute(
        "SELECT * FROM market_observations WHERE event_key=?",
        (bytes.fromhex(parent_event_key),),
    ).fetchone()
    if (
        parent is None
        or str(parent["source_code"]) != str(row["source_code"])
        or str(parent["event_type"]) != "OFFER"
    ):
        raise MarketFactProjectionError(
            "market_fact_projection_offer_dependency_missing"
        )
    parent_payload = observation_payload(market, parent)
    expected_fact_id = stable_fact_id(
        source_code=str(parent["source_code"]),
        event_key=parent_event_key,
        fact_kind=str(parent_payload["kind"]),
    )
    if expected_fact_id != offer_fact_id:
        raise MarketFactProjectionError(
            "market_fact_projection_offer_dependency_identity_mismatch"
        )
    result = build_and_publish_fact(
        archive_connection,
        event_key=parent_event_key,
        origin_event_key=parent_event_key,
        source_code=str(parent["source_code"]),
        occurred_at_utc=str(parent["event_time_utc"]),
        available_at_utc=str(parent["available_at_utc"]),
        parser_version=str(parent["parser_version"]),
        quality_state=_quality(str(parent["quality_state"])),
        quality_reason_codes=_reason_codes(parent, _attributes(parent)),
        payload=parent_payload,
    )
    if result.fact.fact_id != offer_fact_id:
        raise MarketFactProjectionError(
            "market_fact_projection_offer_dependency_identity_mismatch"
        )
    research_required = int(str(parent["source_code"]) in RESEARCH_CONTEXT_SOURCES)
    research_archived = 0
    if capture_staging is not None and research_key is not None:
        context = research_contexts_for_rows(capture_staging, [parent]).get(
            bytes(parent["event_key"])
        )
        if context is not None:
            with archive_connection.cursor() as cursor:
                archive_fact_research_context(
                    cursor,
                    fact_id=result.fact.fact_id,
                    fact_revision=result.fact.fact_revision,
                    context=context,
                    key=research_key,
                )
            research_archived = 1
    with archive_connection.cursor() as cursor:
        cursor.execute(
            f"SELECT 1 FROM {table} WHERE fact_id=decode(%s,'hex')",
            (offer_fact_id,),
        )
        if cursor.fetchone() is None:
            raise MarketFactProjectionError(
                "market_fact_projection_offer_dependency_not_materialized"
            )
    if research_required and not research_archived:
        with archive_connection.cursor() as cursor:
            research_archived = int(has_archived_research_context(
                cursor, fact_id=result.fact.fact_id,
                fact_revision=result.fact.fact_revision, source_code=str(parent["source_code"]),
            ))
    return research_required, research_archived


def export_market_store_facts(
    market: sqlite3.Connection,
    archive_connection,
    *,
    max_rows: int = MAX_EXPORT_PER_CYCLE,
    capture_staging: sqlite3.Connection | None = None,
    research_key: ResearchArchiveKey | None = None,
    force_event_keys: tuple[bytes, ...] | None = None,
) -> ExportReport:
    initialize_export_ledger(market)
    allowed = load_source_registry().by_code()
    rows = _pending_export_rows(
        market,
        max_rows=max_rows,
        force_event_keys=force_event_keys,
    )
    research_required = sum(
        str(row["source_code"]) in RESEARCH_CONTEXT_SOURCES for row in rows
    )
    contexts = (
        research_contexts_for_rows(capture_staging, rows)
        if capture_staging is not None and research_key is not None
        else {}
    )
    research_archived = 0
    published = unchanged = rejected = 0
    for index, row in enumerate(rows):
        event_key = bytes(row["event_key"]).hex()
        source_code = str(row["source_code"])
        reason: str | None = None
        fact_id: str | None = None
        revision: int | None = None
        delivery_sequence: int | None = None
        envelope_hash: str | None = None
        dependency_required = dependency_archived = 0
        try:
            source = allowed.get(source_code)
            if source is None or not source.transfer_to_bot:
                raise MarketFactProjectionError("market_fact_projection_source_not_transferable")
            payload = observation_payload(market, row)
            with archive_connection.cursor() as cursor:
                savepoint = f"market_fact_projection_{index}"
                cursor.execute(f"SAVEPOINT {savepoint}")
                try:
                    dependency_required, dependency_archived = (
                        _ensure_offer_dependency_archived(
                            market,
                            archive_connection,
                            row,
                            payload,
                            capture_staging=capture_staging,
                            research_key=research_key,
                        )
                    )
                    result = build_and_publish_fact(
                        archive_connection,
                        event_key=event_key,
                        origin_event_key=event_key,
                        source_code=source_code,
                        occurred_at_utc=str(row["event_time_utc"]),
                        available_at_utc=str(row["available_at_utc"]),
                        parser_version=str(row["parser_version"]),
                        quality_state=_quality(str(row["quality_state"])),
                        quality_reason_codes=_reason_codes(row, _attributes(row)),
                        payload=payload,
                    )
                    cursor.execute(
                        "SELECT delivery_sequence,encode(envelope_hash,'hex') "
                        "FROM market_data.market_fact_outbox "
                        "WHERE fact_id=decode(%s,'hex') AND fact_revision=%s",
                        (result.fact.fact_id, result.fact.fact_revision),
                    )
                    outbox = cursor.fetchone()
                    if (
                        outbox is None
                        or int(outbox[0]) < 1
                        or not re.fullmatch(r"[0-9a-f]{64}", str(outbox[1]))
                    ):
                        raise MarketFactProjectionError(
                            "market_fact_projection_outbox_lineage_missing"
                        )
                    delivery_sequence = int(outbox[0])
                    envelope_hash = str(outbox[1])
                    context = contexts.get(bytes(row["event_key"]))
                    if context is not None and research_key is not None:
                        archive_fact_research_context(
                            cursor,
                            fact_id=result.fact.fact_id,
                            fact_revision=result.fact.fact_revision,
                            context=context,
                            key=research_key,
                        )
                        research_archived += 1
                    elif source_code in RESEARCH_CONTEXT_SOURCES and has_archived_research_context(
                        cursor, fact_id=result.fact.fact_id,
                        fact_revision=result.fact.fact_revision, source_code=source_code,
                    ):
                        # An unchanged historical delivery can outlive local
                        # raw TTL while its exact durable archive is intact.
                        # Never substitute another revision or synthesize raw.
                        research_archived += 1
                except BaseException:
                    cursor.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    raise
                finally:
                    cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
            research_required += dependency_required
            research_archived += dependency_archived
            fact_id = result.fact.fact_id
            revision = result.fact.fact_revision
            published += int(result.changed)
            unchanged += int(not result.changed)
            status = "SUCCESS"
        except (MarketFactProjectionError, MarketFactArchiveError, ValueError) as exc:
            reason = str(exc)[:96]
            status = "REJECTED"
            rejected += 1
        market.execute(
            """
            INSERT INTO market_fact_export_ledger(
                event_key,observation_inserted_at_utc,status,fact_id,fact_revision,
                reason_code,attempts,updated_at_utc
            ) VALUES(?,?,?,?,?,?,1,strftime('%Y-%m-%dT%H:%M:%SZ','now'))
            ON CONFLICT(event_key) DO UPDATE SET
                observation_inserted_at_utc=excluded.observation_inserted_at_utc,
                status=excluded.status,fact_id=excluded.fact_id,
                fact_revision=excluded.fact_revision,reason_code=excluded.reason_code,
                attempts=market_fact_export_ledger.attempts+1,
                updated_at_utc=excluded.updated_at_utc
            """,
            (
                row["event_key"],
                str(row["inserted_at_utc"]),
                status,
                fact_id,
                revision,
                reason,
            ),
        )
        if status == "SUCCESS":
            if delivery_sequence is None or envelope_hash is None:
                raise MarketFactProjectionError(
                    "market_fact_projection_outbox_lineage_missing"
                )
            semantic_fingerprint = _fact_semantic_fingerprint(
                event_key=result.fact.event_key,
                origin_event_key=result.fact.origin_event_key,
                source_code=result.fact.source_code,
                stream_id=result.fact.stream_id,
                source_sequence=result.fact.source_sequence,
                occurred_at_utc=result.fact.occurred_at_utc,
                available_at_utc=result.fact.available_at_utc,
                parser_version=result.fact.parser_version,
                quality_state=result.fact.quality_state,
                quality_reason_codes=result.fact.quality_reason_codes,
                payload=result.fact.payload,
            )
            market.execute(
                """
                INSERT INTO market_fact_export_semantics(
                    event_key,observation_inserted_at_utc,fact_id,fact_revision,
                    source_sequence,delivery_sequence,payload_hash,quality_state,
                    semantic_fingerprint,envelope_hash,updated_at_utc
                ) VALUES(?,?,?,?,?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%SZ','now'))
                ON CONFLICT(event_key) DO UPDATE SET
                    observation_inserted_at_utc=excluded.observation_inserted_at_utc,
                    fact_id=excluded.fact_id,fact_revision=excluded.fact_revision,
                    source_sequence=excluded.source_sequence,
                    delivery_sequence=excluded.delivery_sequence,
                    payload_hash=excluded.payload_hash,
                    quality_state=excluded.quality_state,
                    semantic_fingerprint=excluded.semantic_fingerprint,
                    envelope_hash=excluded.envelope_hash,
                    updated_at_utc=excluded.updated_at_utc
                """,
                (
                    row["event_key"],
                    str(row["inserted_at_utc"]),
                    result.fact.fact_id,
                    result.fact.fact_revision,
                    result.fact.source_sequence,
                    delivery_sequence,
                    result.fact.payload_hash,
                    result.fact.quality_state,
                    semantic_fingerprint,
                    envelope_hash,
                ),
            )
            market.execute(
                """
                INSERT INTO market_fact_export_history(
                    fact_id,fact_revision,event_key,
                    observation_inserted_at_utc,source_sequence,delivery_sequence,payload_hash,
                    quality_state,semantic_fingerprint,envelope_hash,exported_at_utc
                ) VALUES(?,?,?,?,?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%SZ','now'))
                ON CONFLICT(fact_id,fact_revision) DO UPDATE SET
                    event_key=excluded.event_key,
                    observation_inserted_at_utc=excluded.observation_inserted_at_utc,
                    source_sequence=excluded.source_sequence,
                    delivery_sequence=excluded.delivery_sequence,
                    payload_hash=excluded.payload_hash,
                    quality_state=excluded.quality_state,
                    semantic_fingerprint=excluded.semantic_fingerprint,
                    envelope_hash=excluded.envelope_hash,
                    exported_at_utc=excluded.exported_at_utc
                """,
                (
                    result.fact.fact_id,
                    result.fact.fact_revision,
                    row["event_key"],
                    str(row["inserted_at_utc"]),
                    result.fact.source_sequence,
                    delivery_sequence,
                    result.fact.payload_hash,
                    result.fact.quality_state,
                    semantic_fingerprint,
                    envelope_hash,
                ),
            )
        else:
            market.execute(
                "DELETE FROM market_fact_export_semantics WHERE event_key=?",
                (row["event_key"],),
            )
    return ExportReport(
        selected=len(rows),
        published=published,
        unchanged=unchanged,
        rejected=rejected,
        research_contexts_required=research_required,
        research_contexts_archived=research_archived,
        research_contexts_unavailable=max(0, research_required - research_archived),
    )
