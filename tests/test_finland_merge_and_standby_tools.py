import os

os.environ.setdefault("APP_ENV_FILE", "config/unit-test.env.example")

from datetime import datetime, timezone
import io
from pathlib import Path
import stat
import subprocess
import tarfile
import tempfile
import unittest
import yaml

from sqlalchemy import Column, JSON, MetaData, Table, create_engine, select

import models  # noqa: F401
from models.database import Base
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading
import urllib.parse

from scripts.iran_standby_snapshot import (
    BUNDLE_MAGIC,
    StandbySnapshotError,
    generate_key_file,
    load_s3_config,
    pack_standby_snapshot,
    pull_release_archive_from_s3,
    pull_snapshot_from_s3,
    push_release_archive_to_s3,
    push_snapshot_to_s3,
    unpack_standby_snapshot,
)
from scripts.merge_finland_databases import (
    MergeError,
    MergeParityError,
    run_finland_merge,
)
from scripts.switch_emergency_writer import apply_fence_transition, read_fence_state


REPO_ROOT = Path(__file__).resolve().parents[1]


def _tbl(name: str):
    return Base.metadata.tables[name]


def _create_sqlite_compatible_all_tables(engine) -> None:
    """Create all 59 ORM tables on SQLite without PostgreSQL-only generated/DDL clauses."""
    from sqlalchemy import BigInteger, Integer, String, UniqueConstraint

    sqlite_meta = MetaData()
    for tname, src_tbl in Base.metadata.tables.items():
        cols = []
        for c in src_tbl.columns:
            col_type = c.type
            type_cls_name = type(col_type).__name__.upper()
            if "JSON" in type_cls_name:
                col_type = JSON()
            elif isinstance(col_type, BigInteger) and c.primary_key:
                col_type = Integer()
            elif "UUID" in type_cls_name or "INET" in type_cls_name:
                col_type = String(64)

            if getattr(c, "computed", None) is not None:
                cols.append(
                    Column(
                        c.name,
                        col_type,
                        nullable=True,
                        server_default="",
                    )
                )
                continue

            has_orm_default = c.default is not None or c.server_default is not None
            cols.append(
                Column(
                    c.name,
                    col_type,
                    primary_key=c.primary_key,
                    nullable=(True if has_orm_default and not c.primary_key else c.nullable),
                    unique=c.unique,
                )
            )
        uqs = [
            UniqueConstraint(*[ucol.name for ucol in cons.columns], name=cons.name)
            for cons in src_tbl.constraints
            if isinstance(cons, UniqueConstraint)
        ]
        Table(tname, sqlite_meta, *cols, *uqs)

    sqlite_meta.create_all(engine)


class FinlandDatabaseMergeTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.web_engine = create_engine(f"sqlite:///{self.root / 'web.db'}")
        self.bot_engine = create_engine(f"sqlite:///{self.root / 'bot.db'}")
        self.target_engine = create_engine(f"sqlite:///{self.root / 'target.db'}")
        for eng in (self.web_engine, self.bot_engine, self.target_engine):
            _create_sqlite_compatible_all_tables(eng)

        self.web_uploads = self.root / "web_uploads"
        self.bot_uploads = self.root / "bot_uploads"
        self.target_uploads = self.root / "target_uploads"
        self.web_uploads.mkdir()
        self.bot_uploads.mkdir()

    def tearDown(self):
        self.web_engine.dispose()
        self.bot_engine.dispose()
        self.target_engine.dispose()
        self.tmpdir.cleanup()

    def _seed_matching_shared_and_local_state(self, *, offer_status: str = "EXPIRED", bot_price: int = 50000):
        now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        (self.web_uploads / "avatars").mkdir(parents=True, exist_ok=True)
        (self.web_uploads / "avatars" / "u1.png").write_bytes(b"PNGDATA-U1")

        with self.web_engine.begin() as w:
            w.execute(
                _tbl("users").insert().values(
                    id=101,
                    account_name="TraderOne",
                    mobile_number="09121112233",
                    full_name="تاجر یک",
                    address="تهران",
                    telegram_id=90001,
                    role="STANDARD",
                    account_status="active",
                    home_server="iran",
                    created_at=now,
                )
            )
            w.execute(
                _tbl("chat_files").insert().values(
                    id="cf-uuid-501",
                    uploader_id=101,
                    s3_key="uploads/avatars/u1.png",
                    file_name="u1.png",
                    mime_type="image/png",
                    size=10,
                    created_at=now,
                )
            )
            w.execute(
                _tbl("users").update().where(_tbl("users").c.id == 101).values(avatar_file_id="cf-uuid-501")
            )
            w.execute(
                _tbl("chats").insert().values(
                    id=301,
                    type="CHANNEL",
                    title=" General ",
                    created_by_id=101,
                    created_at=now,
                )
            )
            w.execute(
                _tbl("messages").insert().values(
                    id=401,
                    sender_id=101,
                    receiver_id=101,
                    chat_id=301,
                    content="سلام",
                    message_type="TEXT",
                    created_at=now,
                )
            )
            w.execute(
                _tbl("chats").update().where(_tbl("chats").c.id == 301).values(last_message_id=401)
            )
            w.execute(
                _tbl("commodities").insert().values(
                    id=1,
                    name="سکه امامی",
                )
            )
            w.execute(
                _tbl("offers").insert().values(
                    id=201,
                    offer_public_id="off_pub_001",
                    version_id=1,
                    user_id=101,
                    home_server="iran",
                    offer_type="SELL",
                    settlement_type="CASH",
                    commodity_id=1,
                    quantity=5,
                    remaining_quantity=0,
                    price=50000,
                    is_wholesale=True,
                    status=offer_status,
                    channel_message_id=None,
                    created_at=now,
                )
            )
            w.execute(
                _tbl("offer_publication_states").insert().values(
                    id=601,
                    version_id=1,
                    offer_id=201,
                    offer_public_id="off_pub_001",
                    offer_home_server="iran",
                    surface="telegram_channel",
                    publication_owner_server="foreign",
                    status="sent",
                    dedupe_key="pub:telegram:off_pub_001",
                    telegram_message_id=None,
                    created_at=now,
                )
            )
            w.execute(
                _tbl("telegram_notification_outbox").insert().values(
                    id=10,
                    dedupe_key="notif:outbox:1",
                    source_type="trade",
                    source_id="1",
                    recipient_user_id=101,
                    telegram_id_at_enqueue=90001,
                    text="معامله ثبت شد",
                    status="sent",
                    attempt_count=1,
                    queue_job_id=None,
                    created_at=now,
                )
            )

        with self.bot_engine.begin() as b:
            b.execute(
                _tbl("users").insert().values(
                    id=777,
                    account_name="TraderOne",
                    mobile_number="09121112233",
                    full_name="تاجر یک",
                    address="تهران",
                    telegram_id=90001,
                    role="STANDARD",
                    account_status="active",
                    home_server="iran",
                    created_at=now,
                )
            )
            b.execute(
                _tbl("commodities").insert().values(
                    id=9,
                    name="سکه امامی",
                )
            )
            b.execute(
                _tbl("offers").insert().values(
                    id=888,
                    offer_public_id="off_pub_001",
                    version_id=1,
                    user_id=777,
                    home_server="iran",
                    offer_type="SELL",
                    settlement_type="CASH",
                    commodity_id=9,
                    quantity=5,
                    remaining_quantity=0,
                    price=bot_price,
                    is_wholesale=True,
                    status=offer_status,
                    channel_message_id=998877,
                    created_at=now,
                )
            )
            b.execute(
                _tbl("offer_publication_states").insert().values(
                    id=901,
                    version_id=1,
                    offer_id=888,
                    offer_public_id="off_pub_001",
                    offer_home_server="iran",
                    surface="telegram_channel",
                    publication_owner_server="foreign",
                    status="sent",
                    dedupe_key="pub:telegram:off_pub_001",
                    telegram_chat_id=-10012345,
                    telegram_message_id=998877,
                    created_at=now,
                )
            )
            b.execute(
                _tbl("telegram_delivery_jobs").insert().values(
                    id=900,
                    enqueued_seq=1,
                    dedupe_key="qjob:1",
                    feeder_kind="trade",
                    feeder_rank=1,
                    source_natural_id="notif:outbox:1",
                    source_version=1,
                    action_kind="trade_result",
                    bot_identity="primary",
                    destination_key="tg:90001",
                    destination_class="private",
                    method="sendMessage",
                    payload={"text": "معامله ثبت شد"},
                    template_version=1,
                    payload_hash="abc123",
                    priority="normal",
                    priority_rank=10,
                    eligible_at=now,
                    source_order_at=now,
                    state="sent",
                    attempt_count=1,
                    provider_attempt_count=1,
                    rate_limit_probe=False,
                    retention_legal_hold=False,
                    telegram_message_id=554433,
                    created_at=now,
                    updated_at=now,
                )
            )
            b.execute(
                _tbl("telegram_notification_outbox").insert().values(
                    id=55,
                    dedupe_key="notif:outbox:1",
                    source_type="trade",
                    source_id="1",
                    recipient_user_id=777,
                    telegram_id_at_enqueue=90001,
                    text="معامله ثبت شد",
                    status="sent",
                    attempt_count=1,
                    queue_job_id=900,
                    created_at=now,
                )
            )
            b.execute(
                _tbl("telegram_scheduled_operations").insert().values(
                    id=50,
                    dedupe_key="sched:1",
                    action_kind="delete_message",
                    source_id="1",
                    source_version=1,
                    recipient_user_id=777,
                    destination_class="private_chat",
                    chat_id=90001,
                    message_id=554433,
                    method="deleteMessage",
                    payload={},
                    payload_hash="h1",
                    template_version=1,
                    due_at=now,
                    scope_allowed=True,
                    status="pending",
                    attempt_count=0,
                    queue_job_id=900,
                    created_at=now,
                    updated_at=now,
                )
            )
            b.execute(
                _tbl("telegram_channel_membership_sagas").insert().values(
                    id=60,
                    source_dedupe_key="saga:1",
                    source_outbox_id=55,
                    source_user_id=777,
                    source_kind="lock",
                    source_version=1,
                    telegram_id=90001,
                    channel_id=-10012345,
                    state="completed",
                    ban_job_id=900,
                    created_at=now,
                    updated_at=now,
                )
            )

    def test_merge_rejects_active_offers_by_default(self):
        self._seed_matching_shared_and_local_state(offer_status="ACTIVE")
        with self.assertRaisesRegex(MergeParityError, "active offers"):
            run_finland_merge(
                web_engine=self.web_engine,
                bot_engine=self.bot_engine,
                target_engine=self.target_engine,
                copy_base_from_web=True,
            )

    def test_merge_rejects_shared_business_drift(self):
        self._seed_matching_shared_and_local_state(offer_status="EXPIRED", bot_price=99999)
        with self.assertRaisesRegex(MergeParityError, "hash mismatch"):
            run_finland_merge(
                web_engine=self.web_engine,
                bot_engine=self.bot_engine,
                target_engine=self.target_engine,
                copy_base_from_web=True,
            )

    def test_full_merge_remaps_fks_hydrates_bot_fields_and_is_idempotent(self):
        self._seed_matching_shared_and_local_state()
        # Dry run rolls back cleanly
        dry = run_finland_merge(
            web_engine=self.web_engine,
            bot_engine=self.bot_engine,
            target_engine=self.target_engine,
            copy_base_from_web=True,
            web_uploads_dir=self.web_uploads,
            bot_uploads_dir=self.bot_uploads,
            target_uploads_dir=self.target_uploads,
            dry_run=True,
        )
        self.assertTrue(dry.dry_run)
        with self.target_engine.connect() as conn:
            self.assertEqual(len(conn.execute(select(_tbl("users"))).all()), 0)

        # First real merge
        rep1 = run_finland_merge(
            web_engine=self.web_engine,
            bot_engine=self.bot_engine,
            target_engine=self.target_engine,
            copy_base_from_web=True,
            web_uploads_dir=self.web_uploads,
            bot_uploads_dir=self.bot_uploads,
            target_uploads_dir=self.target_uploads,
        )
        self.assertEqual(rep1.shared_tables_verified, 23)
        self.assertEqual(rep1.jobs_imported, 1)
        self.assertEqual(rep1.uploads_copied, 1)
        self.assertEqual(rep1.uploads_verified, 1)

        # Second run is 100% idempotent (0 newly inserted duplicate rows)
        rep2 = run_finland_merge(
            web_engine=self.web_engine,
            bot_engine=self.bot_engine,
            target_engine=self.target_engine,
            copy_base_from_web=True,
            web_uploads_dir=self.web_uploads,
            bot_uploads_dir=self.bot_uploads,
            target_uploads_dir=self.target_uploads,
        )
        self.assertEqual(rep2.jobs_imported, 0)
        self.assertEqual(rep2.bot_rows_imported["telegram_scheduled_operations"], 0)

        with self.target_engine.connect() as conn:
            u = conn.execute(select(_tbl("users"))).mappings().one()
            self.assertEqual(u["id"], 101)
            self.assertEqual(u["avatar_file_id"], "cf-uuid-501")

            chat = conn.execute(select(_tbl("chats"))).mappings().one()
            self.assertEqual(chat["last_message_id"], 401)

            offer = conn.execute(select(_tbl("offers"))).mappings().one()
            self.assertEqual(offer["channel_message_id"], 998877)

            pub = conn.execute(select(_tbl("offer_publication_states"))).mappings().one()
            self.assertEqual(pub["telegram_message_id"], 998877)

            outbox = conn.execute(select(_tbl("telegram_notification_outbox"))).mappings().one()
            self.assertEqual(outbox["queue_job_id"], 900)

            sched = conn.execute(select(_tbl("telegram_scheduled_operations"))).mappings().one()
            self.assertEqual(sched["recipient_user_id"], 101)
            self.assertEqual(sched["queue_job_id"], 900)

            saga = conn.execute(select(_tbl("telegram_channel_membership_sagas"))).mappings().one()
            self.assertEqual(saga["source_user_id"], 101)
            self.assertEqual(saga["source_outbox_id"], 10)

        # Conflicting file contents on same relative path fail closed
        (self.bot_uploads / "avatars").mkdir(parents=True, exist_ok=True)
        (self.bot_uploads / "avatars" / "u1.png").write_bytes(b"DIFFERENT-BYTES")
        with self.assertRaisesRegex(MergeError, "SHA-256 collision"):
            run_finland_merge(
                web_engine=self.web_engine,
                bot_engine=self.bot_engine,
                target_engine=self.target_engine,
                web_uploads_dir=self.web_uploads,
                bot_uploads_dir=self.bot_uploads,
                target_uploads_dir=self.target_uploads,
            )


class IranStandbySnapshotAndSwitchTests(unittest.TestCase):
    def test_snapshot_encryption_roundtrip_tamper_and_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key_file = root / "standby.key"
            generate_key_file(key_file)
            self.assertEqual(stat.S_IMODE(key_file.stat().st_mode), 0o600)

            dump_file = root / "finland.dump"
            dump_file.write_bytes(b"PGDMP-TEST-CONTENT-12345")
            uploads = root / "uploads"
            uploads.mkdir()
            (uploads / "voice.ogg").write_bytes(b"OGG-DATA")

            out_dir = root / "out"
            m1 = pack_standby_snapshot(
                db_dump_file=dump_file,
                uploads_dir=uploads,
                key_file=key_file,
                output_dir=out_dir,
                keep_last=2,
                snapshot_id="standby-001",
            )
            pack_standby_snapshot(
                db_dump_file=dump_file,
                uploads_dir=uploads,
                key_file=key_file,
                output_dir=out_dir,
                keep_last=2,
                snapshot_id="standby-002",
            )
            m3 = pack_standby_snapshot(
                db_dump_file=dump_file,
                uploads_dir=uploads,
                key_file=key_file,
                output_dir=out_dir,
                keep_last=2,
                snapshot_id="standby-003",
            )
            # Retention pruned standby-001 and kept 002 + 003
            self.assertFalse((out_dir / m1["bundle_filename"]).exists())
            bundle3 = out_dir / m3["bundle_filename"]
            self.assertTrue(bundle3.exists())

            unpack_dir = root / "restored"
            res = unpack_standby_snapshot(
                bundle_file=bundle3,
                manifest_file=out_dir / "latest.manifest.json",
                key_file=key_file,
                output_dir=unpack_dir,
            )
            self.assertTrue(res["verified"])
            self.assertEqual((unpack_dir / "db" / "database.dump").read_bytes(), b"PGDMP-TEST-CONTENT-12345")
            self.assertEqual((unpack_dir / "uploads" / "voice.ogg").read_bytes(), b"OGG-DATA")

            # Tampered ciphertext is rejected
            tampered = bytearray(bundle3.read_bytes())
            tampered[-1] ^= 0xFF
            tampered_path = root / "tampered.bundle.enc"
            tampered_path.write_bytes(bytes(tampered))
            with self.assertRaises(StandbySnapshotError):
                unpack_standby_snapshot(
                    bundle_file=tampered_path,
                    manifest_file=out_dir / "latest.manifest.json",
                    key_file=key_file,
                    output_dir=root / "bad",
                )

            # Open permissions on key file fail closed
            os.chmod(key_file, 0o644)
            with self.assertRaisesRegex(StandbySnapshotError, "permissions"):
                pack_standby_snapshot(
                    db_dump_file=dump_file,
                    uploads_dir=None,
                    key_file=key_file,
                    output_dir=out_dir,
                )

    def test_emergency_writer_switch_preserves_secrets_and_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("JWT_SECRET_KEY=super-secret-do-not-print\nSERVER_MODE=iran\n", encoding="utf-8")
            os.chmod(env_file, 0o600)

            r1 = apply_fence_transition(env_file, "fence-finland")
            self.assertEqual(r1["applied"], {"WEB_WRITE_FENCED": "true", "TRADING_WRITE_FENCED": "true"})
            self.assertNotIn("super-secret", str(r1))
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
            self.assertEqual(
                read_fence_state(env_file),
                {"WEB_WRITE_FENCED": "true", "TRADING_WRITE_FENCED": "true"},
            )
            self.assertIn("JWT_SECRET_KEY=super-secret-do-not-print", env_file.read_text(encoding="utf-8"))

            apply_fence_transition(env_file, "activate-iran")
            self.assertEqual(
                read_fence_state(env_file),
                {"WEB_WRITE_FENCED": "false", "TRADING_WRITE_FENCED": "false"},
            )

    def test_compose_and_provision_scripts_meet_security_invariants(self):
        finland_compose = yaml.safe_load((REPO_ROOT / "docker-compose.finland.yml").read_text(encoding="utf-8"))
        services = finland_compose["services"]
        self.assertEqual(services["app"]["environment"]["BOT_TOKEN"], "")
        self.assertEqual(services["app"]["environment"]["CO_LOCATED_FINLAND_MODE"], "true")
        self.assertEqual(services["bot"]["environment"]["SMSIR_API_KEY"], "")
        self.assertEqual(services["bot"]["environment"]["CO_LOCATED_FINLAND_MODE"], "true")
        self.assertEqual(services["migration"]["environment"]["SERVER_MODE"], "foreign")
        self.assertEqual(services["migration"]["environment"]["CO_LOCATED_FINLAND_MODE"], "true")
        for svc_name, svc in services.items():
            for port_mapping in svc.get("ports", []):
                self.assertTrue(
                    str(port_mapping).startswith("127.0.0.1:"),
                    f"Service {svc_name} must bind ports to 127.0.0.1 only: {port_mapping}",
                )

        iran_compose = yaml.safe_load((REPO_ROOT / "docker-compose.iran.yml").read_text(encoding="utf-8"))
        self.assertIn("true", str(iran_compose["services"]["app"]["environment"]["WEB_WRITE_FENCED"]))
        self.assertEqual(iran_compose["services"]["app"]["environment"]["BOT_TOKEN"], "")

        market_finland = yaml.safe_load(
            (REPO_ROOT / "deploy" / "market-data" / "compose.finland.yml").read_text(encoding="utf-8")
        )
        m_services = market_finland["services"]
        self.assertEqual(
            m_services["market-store-adapter"]["environment"]["MARKET_PIPELINE_ADAPTER_SOURCE"],
            "postgres",
        )
        self.assertEqual(
            m_services["coin-estimator"]["environment"]["MARKET_PIPELINE_CO_LOCATED_SNAPSHOT_SINK"],
            "1",
        )
        self.assertEqual(
            m_services["market-fact-receiver"]["profiles"],
            ["legacy-two-server-transport"],
        )
        self.assertEqual(
            m_services["estimator-snapshot-receiver"]["profiles"],
            ["legacy-two-server-transport"],
        )

        proc = subprocess.run(
            ["bash", "-n", str(REPO_ROOT / "scripts" / "provision_finland_primary.sh")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        proc_sync = subprocess.run(
            ["bash", "-n", str(REPO_ROOT / "scripts" / "sync_iran_standby_from_s3.sh")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_sync.returncode, 0, proc_sync.stderr)

    def test_s3_object_storage_roundtrip_retention_and_fence_guard(self):
        store: dict[str, bytes] = {}

        class _LoopbackS3Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_PUT(self):  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                # Verify SigV4 header presence
                if "AWS4-HMAC-SHA256" not in (self.headers.get("Authorization") or ""):
                    self.send_response(403)
                    self.end_headers()
                    return
                key = parsed.path.lstrip("/").split("/", 1)[1]
                store[key] = body
                self.send_response(200)
                self.end_headers()

            def do_GET(self):  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                parts = parsed.path.lstrip("/").split("/", 1)
                if "list-type" in qs:
                    prefix = qs.get("prefix", [""])[0]
                    matched = sorted(k for k in store if k.startswith(prefix))
                    items_xml = "".join(
                        f"<Contents><Key>{k}</Key><Size>{len(store[k])}</Size></Contents>"
                        for k in matched
                    )
                    xml_body = (
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        f"<ListBucketResult>{items_xml}</ListBucketResult>"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/xml")
                    self.send_header("Content-Length", str(len(xml_body)))
                    self.end_headers()
                    self.wfile.write(xml_body)
                    return
                key = parts[1] if len(parts) > 1 else ""
                if key not in store:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = store[key]
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_DELETE(self):  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                key = parsed.path.lstrip("/").split("/", 1)[1]
                store.pop(key, None)
                self.send_response(204)
                self.end_headers()

        # Bind strictly to 127.0.0.1 per testing security rules
        server = HTTPServer(("127.0.0.1", 0), _LoopbackS3Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                key_file = root / "iran_standby.key"
                generate_key_file(key_file)

                s3_env = root / "arvan_s3.env"
                s3_env.write_text(
                    f"ARVAN_S3_ENDPOINT=http://127.0.0.1:{port}\n"
                    "ARVAN_S3_REGION=ir-thr-at1\n"
                    "ARVAN_S3_BUCKET=production-sync-coin\n"
                    "ARVAN_S3_ACCESS_KEY=test-ak\n"
                    "ARVAN_S3_SECRET_KEY=test-sk\n",
                    encoding="utf-8",
                )
                os.chmod(s3_env, 0o600)

                # Reject loopback HTTP unless explicit test flag is enabled
                with self.assertRaisesRegex(StandbySnapshotError, "Loopback"):
                    load_s3_config(s3_env, allow_loopback_http=False)

                # Reject untrusted external S3 hosts even over HTTPS
                bad_env = root / "bad_s3.env"
                bad_env.write_text(
                    "ARVAN_S3_ENDPOINT=https://evil.example.com\n"
                    "ARVAN_S3_REGION=ir-thr-at1\n"
                    "ARVAN_S3_BUCKET=production-sync-coin\n"
                    "ARVAN_S3_ACCESS_KEY=test-ak\n"
                    "ARVAN_S3_SECRET_KEY=test-sk\n",
                    encoding="utf-8",
                )
                os.chmod(bad_env, 0o600)
                with self.assertRaisesRegex(StandbySnapshotError, "allowlist"):
                    load_s3_config(bad_env)

                s3_cfg = load_s3_config(s3_env, allow_loopback_http=True)

                dump_file = root / "db.dump"
                uploads_dir = root / "uploads"
                uploads_dir.mkdir()
                (uploads_dir / "doc.png").write_bytes(b"PNG-PAYLOAD")
                outbox = root / "outbox"

                for idx in (1, 2, 3):
                    dump_file.write_bytes(f"PGDMP-REV-{idx}".encode("utf-8"))
                    pack_standby_snapshot(
                        db_dump_file=dump_file,
                        uploads_dir=uploads_dir,
                        key_file=key_file,
                        output_dir=outbox,
                        keep_last=3,
                        snapshot_id=f"standby-00{idx}",
                    )
                    push_res = push_snapshot_to_s3(
                        s3_cfg=s3_cfg,
                        manifest_file=outbox / "latest.manifest.json",
                        prefix="lean-standby-v1",
                        keep_last=2,
                    )
                self.assertEqual(push_res["status"], "uploaded")
                # S3 retention kept only standby-002 and standby-003
                self.assertNotIn("lean-standby-v1/snapshots/standby-001.bundle.enc", store)
                self.assertIn("lean-standby-v1/snapshots/standby-003.bundle.enc", store)

                # Fail-closed guard: active Iran writer (WEB_WRITE_FENCED=false) blocks restore
                active_env = root / "active.env"
                active_env.write_text("WEB_WRITE_FENCED=false\n", encoding="utf-8")
                with self.assertRaisesRegex(StandbySnapshotError, "WEB_WRITE_FENCED"):
                    pull_snapshot_from_s3(
                        s3_cfg=s3_cfg,
                        key_file=key_file,
                        output_dir=root / "blocked",
                        prefix="lean-standby-v1",
                        fenced_env_file=active_env,
                    )

                fenced_env = root / "fenced.env"
                fenced_env.write_text("WEB_WRITE_FENCED=true\n", encoding="utf-8")
                state_file = root / "applied.json"
                pulled = pull_snapshot_from_s3(
                    s3_cfg=s3_cfg,
                    key_file=key_file,
                    output_dir=root / "restored",
                    prefix="lean-standby-v1",
                    state_file=state_file,
                    fenced_env_file=fenced_env,
                )
                self.assertEqual(pulled["status"], "downloaded")
                self.assertEqual(pulled["snapshot_id"], "standby-003")
                self.assertEqual(
                    (root / "restored" / "db" / "database.dump").read_bytes(),
                    b"PGDMP-REV-3",
                )

                # Idempotent skip when state_file already matches latest snapshot_id
                state_file.write_text(
                    json.dumps({"last_applied_snapshot_id": "standby-003"}),
                    encoding="utf-8",
                )
                skipped = pull_snapshot_from_s3(
                    s3_cfg=s3_cfg,
                    key_file=key_file,
                    output_dir=root / "restored",
                    prefix="lean-standby-v1",
                    state_file=state_file,
                    fenced_env_file=fenced_env,
                )
                self.assertEqual(skipped["status"], "up_to_date")

                # Release archive roundtrip via S3
                rel_src = root / "release.tar.gz"
                rel_src.write_bytes(b"FAKE-TAR-GZ-RELEASE-ARCHIVE")
                up_rel = push_release_archive_to_s3(
                    s3_cfg=s3_cfg,
                    archive_file=rel_src,
                    release_id="main-123456",
                    key_file=key_file,
                    prefix="lean-standby-v1",
                )
                self.assertEqual(up_rel["status"], "release_uploaded")
                rel_dst = root / "downloaded-release.tar.gz"
                dl_rel = pull_release_archive_from_s3(
                    s3_cfg=s3_cfg,
                    key_file=key_file,
                    output_archive_file=rel_dst,
                    prefix="lean-standby-v1",
                )
                self.assertEqual(dl_rel["release_id"], "main-123456")
                self.assertEqual(rel_dst.read_bytes(), b"FAKE-TAR-GZ-RELEASE-ARCHIVE")
        finally:
            server.shutdown()
            server.server_close()
