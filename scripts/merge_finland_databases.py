#!/usr/bin/env python3
"""Deterministic, idempotent database & media merge for Finland consolidation.

Strategy:
  1. Verify pre-merge invariants between ``web_db`` (Web-Finland) and ``bot_db``
     (Bot-Finland): zero active offers (unless ``--allow-active-offers`` for
     dry-run rehearsal) and matching business rows across all 23 ``SYNC`` tables.
  2. Use ``web_db`` as the canonical base (either pre-restored into ``target_db``
     via ``pg_dump/pg_restore``, or copied via ``--copy-base-from-web``), which
     preserves 100% of Web-local tables (Messenger, chat_files, avatars,
     sessions, login requests, push subscriptions) with zero ID translation.
  3. Build exact natural-key ID maps (``users``, ``offers``, ``offer_requests``,
     ``telegram_notification_outbox``, ``telegram_admin_broadcast_receipts``,
     ``offer_publication_states``) from ``bot_db -> target_db``.
  4. Idempotently merge all Bot-owned ``NO_SYNC`` Telegram execution tables and
     dual-host receipt/audit tables into ``target_db``, remapping foreign keys.
  5. Hydrate Bot-only local runtime fields on ``SYNC`` tables
     (``offers.channel_message_id``, ``offer_publication_states`` Telegram
     metadata, ``queue_job_id``, ``telegram_delivery_job_id``).
  6. Reset legacy internal sync bookkeeping (``sync_apply_watermarks``,
     ``sync_blocks``, optionally ``change_log``) and realign PostgreSQL serial
     sequences + ``trade_number_seq`` (retaining odd/even parity separation so
     future V2 outage trades never collide).
  7. Optionally merge ``uploads`` directories with SHA-256 conflict detection
     and verify that every ``chat_files`` record resolves on disk.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

os.environ.setdefault("APP_ENV_FILE", str(REPO_ROOT / "config" / "unit-test.env.example"))

import models  # noqa: F401 - register all ORM tables
from sqlalchemy import Integer, create_engine, delete, func, inspect as sa_inspect, select, text, update
from sqlalchemy.engine import Connection, Engine

from core.sync_field_policy import SyncFieldClassification, get_sync_field_policy_entry
from core.sync_parity import IDENTITY_FIELDS_BY_TABLE, _hash_payload, _local_only_fields, _volatile_fields
from core.sync_registry import SyncPolicy, sync_registry_entries
from models.database import Base


class MergeError(RuntimeError):
    """Raised on any fail-closed merge invariant violation."""


class MergeParityError(MergeError):
    """Raised when Web-Finland and Bot-Finland shared tables diverge."""


# Circular nullable columns deferred when copying base tables into an empty target DB.
_DEFERRED_BASE_COLUMNS: dict[str, tuple[str, ...]] = {
    "users": ("avatar_file_id",),
    "chats": ("last_message_id", "pinned_message_id", "avatar_file_id"),
    "conversations": ("last_message_id",),
    "session_login_requests": ("resolved_by_session_id",),
    "single_session_recovery_admin_targets": ("current_action_message_id",),
}

_BASE_COPY_ORDER: tuple[str, ...] = (
    "users",
    "commodities",
    "commodity_aliases",
    "trading_settings",
    "market_runtime_state",
    "market_schedule_overrides",
    "invitations",
    "invitation_identity_reservations",
    "invitation_sms_deliveries",
    "accountant_relations",
    "customer_relations",
    "user_blocks",
    "user_flags",
    "user_notification_preferences",
    "notifications",
    "offers",
    "trades",
    "offer_publication_states",
    "telegram_delivery_jobs",
    "telegram_notification_outbox",
    "offer_requests",
    "trade_delivery_receipts",
    "admin_broadcast_messages",
    "admin_market_messages",
    "telegram_admin_broadcasts",
    "telegram_admin_broadcast_receipts",
    "telegram_link_tokens",
    "chat_files",
    "chats",
    "messages",
    "chat_members",
    "conversations",
    "upload_batches",
    "upload_sessions",
    "push_subscriptions",
    "user_sessions",
    "session_login_requests",
    "single_session_recovery_requests",
    "single_session_recovery_admin_targets",
    "offer_expiry_command_receipts",
    "user_counter_event_receipts",
    "coin_intelligence_inference_audits",
    "coin_intelligence_inference_outcomes",
    "coin_intelligence_market_outbox",
    "telegram_registration_command_receipts",
)


@dataclass
class MergeReport:
    dry_run: bool
    shared_tables_verified: int = 0
    users_mapped: int = 0
    offers_mapped: int = 0
    outbox_mapped: int = 0
    jobs_imported: int = 0
    bot_rows_imported: dict[str, int] = field(default_factory=dict)
    hydrated_sync_rows: dict[str, int] = field(default_factory=dict)
    sequences_realigned: int = 0
    uploads_copied: int = 0
    uploads_verified: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "shared_tables_verified": self.shared_tables_verified,
            "users_mapped": self.users_mapped,
            "offers_mapped": self.offers_mapped,
            "outbox_mapped": self.outbox_mapped,
            "jobs_imported": self.jobs_imported,
            "bot_rows_imported": dict(sorted(self.bot_rows_imported.items())),
            "hydrated_sync_rows": dict(sorted(self.hydrated_sync_rows.items())),
            "sequences_realigned": self.sequences_realigned,
            "uploads_copied": self.uploads_copied,
            "uploads_verified": self.uploads_verified,
        }


def _sync_url(url: str) -> str:
    if url.startswith("postgresql+asyncpg://"):
        return url.replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg2://", 1)
    return url


def _table(name: str):
    return Base.metadata.tables[name]


def _fetch_dicts(conn: Connection, table_name: str) -> list[dict[str, Any]]:
    tbl = _table(table_name)
    rows = conn.execute(select(tbl)).mappings().all()
    return [dict(r) for r in rows]


def _user_natural_key(row: Mapping[str, Any]) -> tuple[str, str]:
    mobile = str(row.get("mobile_number") or "").strip()
    if mobile:
        return ("mobile", mobile)
    tg = row.get("telegram_id")
    if tg is not None:
        return ("telegram_id", str(tg))
    acc = str(row.get("account_name") or "").strip().lower()
    if acc:
        return ("account_name", acc)
    raise MergeParityError(f"User id={row.get('id')} has no natural identity")


def _row_identity_key(
    table_name: str,
    row: Mapping[str, Any],
    *,
    user_key_by_id: Mapping[int, tuple[str, str]],
    broadcast_key_by_id: Mapping[int, str],
) -> tuple[Any, ...]:
    if table_name == "users":
        return _user_natural_key(row)
    if table_name == "user_blocks":
        b1 = user_key_by_id.get(int(row["blocker_id"]))
        b2 = user_key_by_id.get(int(row["blocked_id"]))
        return ("user_block", b1, b2)
    if table_name == "user_notification_preferences":
        return ("user_pref", user_key_by_id.get(int(row["user_id"])))
    if table_name == "telegram_admin_broadcasts":
        # Created by single-writer admin; match by (created_at, message_text, media_type)
        return (
            "tg_broadcast",
            str(row.get("created_at")),
            str(row.get("message_text") or ""),
            str(row.get("media_type") or ""),
        )
    if table_name in {"admin_broadcast_messages", "admin_market_messages"}:
        return (
            table_name,
            str(row.get("created_at")),
            str(row.get("body") or row.get("message_text") or row.get("content") or ""),
        )
    if table_name == "market_runtime_state":
        return ("singleton",)
    fields = IDENTITY_FIELDS_BY_TABLE.get(table_name)
    if fields:
        vals = tuple(row.get(f) for f in fields)
        if all(v not in (None, "") for v in vals):
            return (table_name, *vals)
    # Fallback for notifications or rows with nullable dedupe_key
    if table_name == "notifications":
        uk = user_key_by_id.get(int(row["user_id"])) if row.get("user_id") is not None else None
        return (
            "notification_fallback",
            uk,
            str(row.get("category") or ""),
            str(row.get("title") or ""),
            str(row.get("message") or ""),
            str(row.get("created_at") or ""),
        )
    _ = broadcast_key_by_id
    return (table_name, "id", row.get("id"))


def _business_digest_for_row(
    table_name: str,
    row: Mapping[str, Any],
    *,
    user_key_by_id: Mapping[int, tuple[str, str]],
) -> str:
    ignored = (
        {"id", "sync_version"}
        | _volatile_fields(table_name)
        | _local_only_fields(table_name)
        | {
            "normalized_account_name",
            "normalized_mobile_number",
            "admin_password_hash",
            "must_change_password",
            "avatar_file_id",
        }
    )
    user_fk_cols = {
        "user_id",
        "owner_user_id",
        "created_by_user_id",
        "accountant_user_id",
        "customer_user_id",
        "created_by_id",
        "registered_user_id",
        "actor_user_id",
        "expired_by_user_id",
        "expired_by_actor_user_id",
        "offer_owner_user_id",
        "requester_user_id",
        "decided_by_user_id",
        "customer_owner_user_id",
        "offer_user_id",
        "responder_user_id",
        "recipient_user_id",
        "blocker_id",
        "blocked_id",
    }
    normalized_payload: dict[str, Any] = {}
    for col, val in sorted(row.items()):
        if col in ignored:
            continue
        fpol = get_sync_field_policy_entry(table_name, col)
        if fpol is not None and fpol.classification == SyncFieldClassification.NO_SYNC:
            continue
        if col in user_fk_cols and val is not None:
            normalized_payload[col] = user_key_by_id.get(int(val), ("missing_user", int(val)))
        elif table_name == "telegram_admin_broadcast_receipts" and col == "broadcast_id":
            continue
        else:
            normalized_payload[col] = val
    return _hash_payload(normalized_payload)


def verify_shared_tables_and_build_maps(
    web_conn: Connection,
    bot_conn: Connection,
    *,
    allow_active_offers: bool = False,
) -> dict[str, dict[int, int]]:
    """Verify all 23 SYNC tables agree on business state and build Bot->Web ID maps."""
    offers_tbl = _table("offers")
    if not allow_active_offers:
        for label, conn in (("web_db", web_conn), ("bot_db", bot_conn)):
            active_count = int(
                conn.scalar(
                    select(func.count())
                    .select_from(offers_tbl)
                    .where(func.lower(func.cast(offers_tbl.c.status, offers_tbl.c.home_server.type)) == "active")
                )
                or 0
            )
            if active_count > 0:
                raise MergeParityError(
                    f"{label} has {active_count} active offers; wait for market close or expire offers first"
                )

    web_users = _fetch_dicts(web_conn, "users")
    bot_users = _fetch_dicts(bot_conn, "users")
    web_user_by_key = {_user_natural_key(u): u for u in web_users}
    bot_user_by_key = {_user_natural_key(u): u for u in bot_users}

    if set(web_user_by_key.keys()) != set(bot_user_by_key.keys()):
        only_web = len(set(web_user_by_key) - set(bot_user_by_key))
        only_bot = len(set(bot_user_by_key) - set(web_user_by_key))
        raise MergeParityError(
            f"users natural-key mismatch between web_db and bot_db (only_web={only_web}, only_bot={only_bot})"
        )

    web_user_key_by_id = {int(u["id"]): _user_natural_key(u) for u in web_users}
    bot_user_key_by_id = {int(u["id"]): _user_natural_key(u) for u in bot_users}
    user_id_map = {
        int(bot_u["id"]): int(web_user_by_key[key]["id"])
        for key, bot_u in bot_user_by_key.items()
    }

    sync_tables = sorted(
        tname
        for tname, entry in sync_registry_entries(include_planned=False).items()
        if entry.policy == SyncPolicy.SYNC
    )

    id_maps: dict[str, dict[int, int]] = {"users": user_id_map}
    map_needed_tables = {
        "offers",
        "offer_requests",
        "offer_publication_states",
        "telegram_notification_outbox",
        "telegram_admin_broadcast_receipts",
    }

    for tname in sync_tables:
        web_rows = _fetch_dicts(web_conn, tname)
        bot_rows = _fetch_dicts(bot_conn, tname)
        web_indexed = {
            _row_identity_key(tname, r, user_key_by_id=web_user_key_by_id, broadcast_key_by_id={}): r
            for r in web_rows
        }
        bot_indexed = {
            _row_identity_key(tname, r, user_key_by_id=bot_user_key_by_id, broadcast_key_by_id={}): r
            for r in bot_rows
        }
        if set(web_indexed.keys()) != set(bot_indexed.keys()):
            only_w_keys = set(web_indexed) - set(bot_indexed)
            only_b_keys = set(bot_indexed) - set(web_indexed)
            # Bot-originated direct Queue-v1 outbox rows (e.g. queue_action:*) are
            # legitimately written only on Bot-Finland without change_log sync; we
            # import them during merge while still rejecting any missing Web row.
            if tname == "telegram_notification_outbox" and not only_w_keys:
                pass
            else:
                raise MergeParityError(
                    f"SYNC table '{tname}' row-set mismatch (web={len(web_rows)}, bot={len(bot_rows)}, "
                    f"only_web={len(only_w_keys)}, only_bot={len(only_b_keys)})"
                )
        for key in set(web_indexed) & set(bot_indexed):
            w_row = web_indexed[key]
            b_row = bot_indexed[key]
            w_hash = _business_digest_for_row(tname, w_row, user_key_by_id=web_user_key_by_id)
            b_hash = _business_digest_for_row(tname, b_row, user_key_by_id=bot_user_key_by_id)
            if w_hash != b_hash:
                raise MergeParityError(
                    f"SYNC table '{tname}' business-field hash mismatch on key={key!r}"
                )
        if tname in map_needed_tables:
            id_maps[tname] = {
                int(bot_indexed[k]["id"]): int(web_indexed[k]["id"])
                for k in (set(web_indexed) & set(bot_indexed))
                if bot_indexed[k].get("id") is not None and web_indexed[k].get("id") is not None
            }

    id_maps["_meta"] = {"sync_table_count": len(sync_tables)}  # type: ignore[dict-item]
    return id_maps


def copy_web_base_into_empty_target(web_conn: Connection, target_conn: Connection) -> None:
    """Populate an empty schema in ``target_conn`` with all base rows from ``web_conn``."""
    existing_users = int(target_conn.scalar(select(func.count()).select_from(_table("users"))) or 0)
    if existing_users > 0:
        return

    deferred_updates: list[tuple[str, Any, dict[str, Any]]] = []
    inspector = sa_inspect(web_conn)
    existing_web_tables = set(inspector.get_table_names())

    for tname in _BASE_COPY_ORDER:
        if tname not in existing_web_tables:
            continue
        tbl = _table(tname)
        computed_cols = {
            c.name for c in tbl.columns if getattr(c, "computed", None) is not None
        }
        defer_cols = set(_DEFERRED_BASE_COLUMNS.get(tname, ()))
        rows = _fetch_dicts(web_conn, tname)
        if not rows:
            continue
        clean_rows: list[dict[str, Any]] = []
        for row in rows:
            deferred_vals = {c: row[c] for c in defer_cols if row.get(c) is not None}
            if deferred_vals and row.get("id") is not None:
                deferred_updates.append((tname, row["id"], deferred_vals))
            clean = {
                k: (None if k in defer_cols else v)
                for k, v in row.items()
                if k not in computed_cols
            }
            clean_rows.append(clean)
        target_conn.execute(tbl.insert(), clean_rows)

    for tname, row_id, vals in deferred_updates:
        tbl = _table(tname)
        target_conn.execute(tbl.update().where(tbl.c.id == row_id).values(**vals))


def _upsert_rows_by_natural_key(
    target_conn: Connection,
    table_name: str,
    bot_rows: Sequence[Mapping[str, Any]],
    *,
    key_fn,
    transform_fn=None,
) -> tuple[int, dict[int, int]]:
    """Insert missing rows by natural key and return ``(inserted_count, bot_id->target_id)``."""
    if not bot_rows:
        return 0, {}
    tbl = _table(table_name)
    computed_cols = {c.name for c in tbl.columns if getattr(c, "computed", None) is not None}
    has_int_id = "id" in tbl.c and isinstance(tbl.c.id.type, Integer)

    existing_rows = _fetch_dicts(target_conn, table_name)
    existing_by_key = {key_fn(r): r for r in existing_rows}
    used_ids = {int(r["id"]) for r in existing_rows if has_int_id and r.get("id") is not None}
    next_free_id = (max(used_ids) + 1) if used_ids else 1

    inserted = 0
    id_map: dict[int, int] = {}

    for raw in bot_rows:
        row = dict(transform_fn(dict(raw)) if transform_fn else raw)
        k = key_fn(row)
        bot_id = int(raw["id"]) if has_int_id and raw.get("id") is not None else None
        if k in existing_by_key:
            if bot_id is not None and existing_by_key[k].get("id") is not None:
                id_map[bot_id] = int(existing_by_key[k]["id"])
            continue

        insert_payload = {col: val for col, val in row.items() if col not in computed_cols}
        if has_int_id and bot_id is not None:
            if bot_id in used_ids:
                assigned_id = next_free_id
                next_free_id += 1
            else:
                assigned_id = bot_id
                next_free_id = max(next_free_id, assigned_id + 1)
            used_ids.add(assigned_id)
            insert_payload["id"] = assigned_id
            id_map[bot_id] = assigned_id

        target_conn.execute(tbl.insert().values(**insert_payload))
        existing_by_key[k] = insert_payload
        inserted += 1

    return inserted, id_map


def _merge_bot_tables_and_hydrate(
    bot_conn: Connection,
    target_conn: Connection,
    id_maps: Mapping[str, Mapping[int, int]],
    report: MergeReport,
) -> None:
    user_map = id_maps["users"]
    outbox_map = dict(id_maps.get("telegram_notification_outbox", {}))

    def map_user(uid: Any) -> int | None:
        if uid is None:
            return None
        mapped = user_map.get(int(uid))
        if mapped is None:
            raise MergeError(f"Unmapped Bot user_id={uid}")
        return mapped

    def map_outbox(oid: Any) -> int | None:
        if oid is None:
            return None
        mapped = outbox_map.get(int(oid))
        if mapped is None:
            raise MergeError(f"Unmapped Bot telegram_notification_outbox.id={oid}")
        return mapped

    # 1. telegram_delivery_jobs (root of queue_job_id FKs)
    jobs_ins, job_map = _upsert_rows_by_natural_key(
        target_conn,
        "telegram_delivery_jobs",
        _fetch_dicts(bot_conn, "telegram_delivery_jobs"),
        key_fn=lambda r: (str(r["dedupe_key"]),),
    )
    report.jobs_imported = jobs_ins
    report.bot_rows_imported["telegram_delivery_jobs"] = jobs_ins

    def map_job(jid: Any) -> int | None:
        if jid is None:
            return None
        mapped = job_map.get(int(jid))
        if mapped is None:
            raise MergeError(f"Unmapped Bot telegram_delivery_jobs.id={jid}")
        return mapped

    # 1b. Import any Bot-only telegram_notification_outbox rows (e.g. queue_action:*)
    # before dependent sagas/anchors reference outbox_map.
    outbox_ins, extra_outbox_map = _upsert_rows_by_natural_key(
        target_conn,
        "telegram_notification_outbox",
        _fetch_dicts(bot_conn, "telegram_notification_outbox"),
        key_fn=lambda r: (str(r["dedupe_key"]),),
        transform_fn=lambda r: {
            **r,
            "recipient_user_id": map_user(r.get("recipient_user_id")),
            "queue_job_id": map_job(r.get("queue_job_id")),
        },
    )
    outbox_map.update(extra_outbox_map)
    report.bot_rows_imported["telegram_notification_outbox"] = outbox_ins

    # 2. Dependent Queue-v1 tables
    table_specs = (
        (
            "telegram_delivery_provider_outcomes",
            lambda r: (int(r["job_id"]), str(r["lease_token"])),
            lambda r: {**r, "job_id": map_job(r["job_id"])},
        ),
        (
            "telegram_delivery_reconciliation_evidence",
            lambda r: (int(r["job_id"]), str(r["evidence_hash"]), str(r["decision_action"])),
            lambda r: {**r, "job_id": map_job(r["job_id"])},
        ),
        (
            "telegram_publisher_dispatch_commands",
            lambda r: (str(r["command_id"]),),
            lambda r: {**r, "job_id": map_job(r["job_id"])},
        ),
        (
            "telegram_delivery_feeder_states",
            lambda r: (str(r["feeder_kind"]),),
            None,
        ),
        (
            "telegram_delivery_resume_operations",
            lambda r: (str(r["request_id"]),),
            None,
        ),
        (
            "telegram_delivery_runtime_gates",
            lambda r: (str(r["gate_key"]),),
            None,
        ),
        (
            "market_channel_notice_receipts",
            lambda r: (str(r["dedupe_key"]),),
            lambda r: {**r, "queue_job_id": map_job(r.get("queue_job_id"))},
        ),
        (
            "telegram_registration_command_receipts",
            lambda r: (str(r["command_id"]),),
            lambda r: {
                **r,
                "authoritative_user_id": (
                    map_user(r["authoritative_user_id"])
                    if r.get("authoritative_user_id") in user_map
                    else r.get("authoritative_user_id")
                ),
            },
        ),
        (
            "telegram_registration_intents",
            lambda r: (str(r["idempotency_key"]),),
            lambda r: {
                **r,
                "projected_user_id": map_user(r.get("projected_user_id")),
                "authoritative_user_id": (
                    map_user(r["authoritative_user_id"])
                    if r.get("authoritative_user_id") in user_map
                    else r.get("authoritative_user_id")
                ),
            },
        ),
        (
            "telegram_scheduled_operations",
            lambda r: (str(r["dedupe_key"]),),
            lambda r: {
                **r,
                "recipient_user_id": map_user(r.get("recipient_user_id")),
                "queue_job_id": map_job(r.get("queue_job_id")),
            },
        ),
        (
            "telegram_channel_membership_sagas",
            lambda r: (str(r["source_dedupe_key"]),),
            lambda r: {
                **r,
                "source_user_id": map_user(r.get("source_user_id")),
                "source_outbox_id": map_outbox(r.get("source_outbox_id")),
                "ban_job_id": map_job(r.get("ban_job_id")),
                "unban_job_id": map_job(r.get("unban_job_id")),
            },
        ),
        (
            "telegram_interaction_anchor_states",
            lambda r: (int(r["chat_id"]),),
            lambda r: {
                **r,
                "recipient_user_id": map_user(r.get("recipient_user_id")),
                "desired_outbox_id": map_outbox(r.get("desired_outbox_id")),
                "active_outbox_id": map_outbox(r.get("active_outbox_id")),
            },
        ),
        (
            "offer_expiry_command_receipts",
            lambda r: (str(r["command_id"]),),
            None,
        ),
        (
            "coin_intelligence_inference_audits",
            lambda r: (str(r["decision_key"]),),
            None,
        ),
        (
            "coin_intelligence_inference_outcomes",
            lambda r: (str(r["decision_key"]),),
            None,
        ),
    )

    for tname, key_fn, transform_fn in table_specs:
        count, _ = _upsert_rows_by_natural_key(
            target_conn,
            tname,
            _fetch_dicts(bot_conn, tname),
            key_fn=key_fn,
            transform_fn=transform_fn,
        )
        report.bot_rows_imported[tname] = count

    # Dual-key guard for user_counter_event_receipts (PK event_id + UQ (user_id, event_epoch))
    existing_counter_rows = _fetch_dicts(target_conn, "user_counter_event_receipts")
    existing_event_ids = {str(r["event_id"]) for r in existing_counter_rows}
    existing_user_epochs = {(int(r["user_id"]), int(r["event_epoch"])) for r in existing_counter_rows}
    counter_tbl = _table("user_counter_event_receipts")
    counter_ins = 0
    for r in _fetch_dicts(bot_conn, "user_counter_event_receipts"):
        mapped_uid = map_user(r["user_id"])
        assert mapped_uid is not None
        epoch = int(r["event_epoch"])
        ev_id = str(r["event_id"])
        if ev_id in existing_event_ids or (mapped_uid, epoch) in existing_user_epochs:
            continue
        payload = {**r, "user_id": mapped_uid}
        target_conn.execute(counter_tbl.insert().values(**payload))
        existing_event_ids.add(ev_id)
        existing_user_epochs.add((mapped_uid, epoch))
        counter_ins += 1
    report.bot_rows_imported["user_counter_event_receipts"] = counter_ins

    # 3. Hydrate Bot-only local columns on shared SYNC rows
    offers_tbl = _table("offers")
    offer_map = id_maps.get("offers", {})
    offers_hydrated = 0
    target_offers = {int(r["id"]): r for r in _fetch_dicts(target_conn, "offers")}
    for b_offer in _fetch_dicts(bot_conn, "offers"):
        target_id = offer_map.get(int(b_offer["id"]))
        if target_id is None:
            continue
        t_offer = target_offers.get(target_id, {})
        if b_offer.get("channel_message_id") is not None and t_offer.get("channel_message_id") is None:
            target_conn.execute(
                update(offers_tbl)
                .where(offers_tbl.c.id == target_id)
                .values(channel_message_id=b_offer["channel_message_id"])
            )
            offers_hydrated += 1
    report.hydrated_sync_rows["offers"] = offers_hydrated

    pub_tbl = _table("offer_publication_states")
    pub_map = id_maps.get("offer_publication_states", {})
    pub_hydrated = 0
    for b_pub in _fetch_dicts(bot_conn, "offer_publication_states"):
        target_id = pub_map.get(int(b_pub["id"]))
        if target_id is None:
            continue
        raw_surface = getattr(b_pub.get("surface"), "value", b_pub.get("surface"))
        if str(raw_surface or "").lower() in {"telegram_channel", "telegram"} or b_pub.get("telegram_message_id") is not None:
            vals = {
                col: b_pub[col]
                for col in (
                    "surface_resource_id",
                    "telegram_chat_id",
                    "telegram_message_id",
                    "error_code",
                    "error_message",
                    "state_metadata",
                )
                if b_pub.get(col) is not None
            }
            if vals:
                target_conn.execute(update(pub_tbl).where(pub_tbl.c.id == target_id).values(**vals))
                pub_hydrated += 1
    report.hydrated_sync_rows["offer_publication_states"] = pub_hydrated

    req_tbl = _table("offer_requests")
    req_map = id_maps.get("offer_requests", {})
    req_hydrated = 0
    for b_req in _fetch_dicts(bot_conn, "offer_requests"):
        target_id = req_map.get(int(b_req["id"]))
        if target_id is None:
            continue
        vals = {}
        if b_req.get("telegram_delivery_job_id") is not None:
            vals["telegram_delivery_job_id"] = map_job(b_req["telegram_delivery_job_id"])
        if b_req.get("requester_status_outbox_id") is not None:
            vals["requester_status_outbox_id"] = map_outbox(b_req["requester_status_outbox_id"])
        if vals:
            target_conn.execute(update(req_tbl).where(req_tbl.c.id == target_id).values(**vals))
            req_hydrated += 1
    report.hydrated_sync_rows["offer_requests"] = req_hydrated

    for sync_q_table in ("telegram_notification_outbox", "telegram_admin_broadcast_receipts"):
        s_tbl = _table(sync_q_table)
        s_map = id_maps.get(sync_q_table, {})
        hydrated = 0
        for b_row in _fetch_dicts(bot_conn, sync_q_table):
            target_id = s_map.get(int(b_row["id"]))
            if target_id is not None and b_row.get("queue_job_id") is not None:
                target_conn.execute(
                    update(s_tbl)
                    .where(s_tbl.c.id == target_id)
                    .values(queue_job_id=map_job(b_row["queue_job_id"]))
                )
                hydrated += 1
        report.hydrated_sync_rows[sync_q_table] = hydrated


def _reset_bookkeeping_and_realign_sequences(
    target_conn: Connection,
    *,
    clear_change_log: bool,
    report: MergeReport,
) -> None:
    target_conn.execute(delete(_table("sync_apply_watermarks")))
    target_conn.execute(delete(_table("sync_blocks")))
    if clear_change_log:
        target_conn.execute(delete(_table("change_log")))

    if target_conn.dialect.name != "postgresql":
        return

    realigned = 0
    for tname, tbl in sorted(Base.metadata.tables.items()):
        if "id" not in tbl.c:
            continue
        seq_name = target_conn.scalar(
            text("SELECT pg_get_serial_sequence(:tname, 'id')"),
            {"tname": tname},
        )
        if not seq_name:
            continue
        max_id = target_conn.scalar(select(func.max(tbl.c.id)))
        if max_id is None:
            target_conn.execute(text("SELECT setval(:seq, 1, false)"), {"seq": seq_name})
        else:
            target_conn.execute(text("SELECT setval(:seq, :val, true)"), {"seq": seq_name, "val": int(max_id)})
        realigned += 1

    # Realign trade_number_seq above global MAX(trade_number) with even Finland parity (0),
    # leaving odd parity (1) exclusively for Iran Standby / future V2 outage trades.
    seq_exists = target_conn.scalar(
        text("SELECT to_regclass('public.trade_number_seq')")
    )
    if seq_exists:
        max_trade_num = int(target_conn.scalar(select(func.max(_table("trades").c.trade_number))) or 9999)
        next_even = max(max_trade_num + 1, 10000)
        if next_even % 2 != 0:
            next_even += 1
        target_conn.execute(text("ALTER SEQUENCE trade_number_seq INCREMENT BY 2"))
        target_conn.execute(text("SELECT setval('trade_number_seq', :val, false)"), {"val": next_even})
        realigned += 1

    report.sequences_realigned = realigned


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def merge_and_verify_uploads(
    target_conn: Connection,
    *,
    web_uploads_dir: Path | None,
    bot_uploads_dir: Path | None,
    target_uploads_dir: Path,
    dry_run: bool,
    report: MergeReport,
) -> None:
    target_root = target_uploads_dir.resolve()
    if not dry_run:
        target_root.mkdir(parents=True, exist_ok=True)

    staged_hashes: dict[str, str] = {}
    if target_root.exists():
        for existing in target_root.rglob("*"):
            if existing.is_file():
                rel = existing.relative_to(target_root).as_posix()
                staged_hashes[rel] = _sha256_file(existing)

    copied = 0
    for src_dir in (web_uploads_dir, bot_uploads_dir):
        if src_dir is None or not src_dir.exists():
            continue
        src_root = src_dir.resolve()
        for src_file in sorted(src_root.rglob("*")):
            if not src_file.is_file():
                continue
            rel = src_file.relative_to(src_root).as_posix()
            src_hash = _sha256_file(src_file)
            if rel in staged_hashes:
                if staged_hashes[rel] != src_hash:
                    raise MergeError(
                        f"Upload file SHA-256 collision on relative path '{rel}'"
                    )
                continue
            staged_hashes[rel] = src_hash
            if not dry_run:
                dest_file = (target_root / rel).resolve()
                if not str(dest_file).startswith(str(target_root) + os.sep):
                    raise MergeError(f"Unsafe upload path traversal rejected: {rel!r}")
                dest_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dest_file)
            copied += 1

    # Verify every chat_files row resolves inside target_uploads_dir
    verified = 0
    for cf in _fetch_dicts(target_conn, "chat_files"):
        raw_rel = str(cf.get("s3_key") or cf.get("file_path") or cf.get("storage_path") or "").strip()
        if not raw_rel:
            continue
        clean_rel = raw_rel.lstrip("/")
        if clean_rel.startswith("uploads/"):
            clean_rel = clean_rel[len("uploads/") :]
        if clean_rel not in staged_hashes:
            raise MergeError(
                f"chat_files id={cf.get('id')} references missing file '{raw_rel}'"
            )
        verified += 1

    report.uploads_copied = copied
    report.uploads_verified = verified


def run_finland_merge(
    *,
    web_engine: Engine,
    bot_engine: Engine,
    target_engine: Engine,
    copy_base_from_web: bool = False,
    allow_active_offers: bool = False,
    clear_change_log: bool = False,
    dry_run: bool = False,
    web_uploads_dir: Path | None = None,
    bot_uploads_dir: Path | None = None,
    target_uploads_dir: Path | None = None,
) -> MergeReport:
    report = MergeReport(dry_run=dry_run)
    with web_engine.connect() as web_conn, bot_engine.connect() as bot_conn:
        id_maps = verify_shared_tables_and_build_maps(
            web_conn,
            bot_conn,
            allow_active_offers=allow_active_offers,
        )
        report.shared_tables_verified = int(id_maps["_meta"]["sync_table_count"])  # type: ignore[index]
        report.users_mapped = len(id_maps["users"])
        report.offers_mapped = len(id_maps.get("offers", {}))
        report.outbox_mapped = len(id_maps.get("telegram_notification_outbox", {}))

        with target_engine.connect() as target_conn:
            trans = target_conn.begin()
            try:
                if copy_base_from_web:
                    copy_web_base_into_empty_target(web_conn, target_conn)
                _merge_bot_tables_and_hydrate(bot_conn, target_conn, id_maps, report)
                _reset_bookkeeping_and_realign_sequences(
                    target_conn,
                    clear_change_log=clear_change_log,
                    report=report,
                )
                if target_uploads_dir is not None:
                    merge_and_verify_uploads(
                        target_conn,
                        web_uploads_dir=web_uploads_dir,
                        bot_uploads_dir=bot_uploads_dir,
                        target_uploads_dir=target_uploads_dir,
                        dry_run=dry_run,
                        report=report,
                    )
                if dry_run:
                    trans.rollback()
                else:
                    trans.commit()
            except Exception:
                trans.rollback()
                raise

    return report


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web-db-url", required=True, help="Read-only URL for Web-Finland DB")
    parser.add_argument("--bot-db-url", required=True, help="Read-only URL for Bot-Finland DB")
    parser.add_argument("--target-db-url", required=True, help="Target Finland Primary DB URL")
    parser.add_argument(
        "--copy-base-from-web",
        action="store_true",
        help="Copy base shared + Web-local rows from --web-db-url if target schema is empty",
    )
    parser.add_argument(
        "--allow-active-offers",
        action="store_true",
        help="Allow running rehearsal while active offers exist (recommended with --dry-run only)",
    )
    parser.add_argument(
        "--clear-change-log",
        action="store_true",
        help="Clear pre-consolidation change_log rows on target",
    )
    parser.add_argument("--web-uploads-dir", type=Path, default=None)
    parser.add_argument("--bot-uploads-dir", type=Path, default=None)
    parser.add_argument("--target-uploads-dir", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true", help="Roll back target transaction after verification")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    web_engine = create_engine(_sync_url(args.web_db_url))
    bot_engine = create_engine(_sync_url(args.bot_db_url))
    target_engine = create_engine(_sync_url(args.target_db_url))
    try:
        report = run_finland_merge(
            web_engine=web_engine,
            bot_engine=bot_engine,
            target_engine=target_engine,
            copy_base_from_web=args.copy_base_from_web,
            allow_active_offers=args.allow_active_offers,
            clear_change_log=args.clear_change_log,
            dry_run=args.dry_run,
            web_uploads_dir=args.web_uploads_dir,
            bot_uploads_dir=args.bot_uploads_dir,
            target_uploads_dir=args.target_uploads_dir,
        )
    finally:
        web_engine.dispose()
        bot_engine.dispose()
        target_engine.dispose()

    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
