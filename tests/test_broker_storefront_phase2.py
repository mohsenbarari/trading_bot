from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException, UploadFile
from PIL import Image

import schemas
from api.routers import broker_console
from api.routers import storefront as storefront_router
from api.routers.users import update_user
from core.background_job_authority import (
    JOB_BROKER_ORDER_EXPIRY,
    BackgroundJobAuthorityError,
    assert_background_job_authority,
    check_background_job_authority,
)
from core.broker_order_expiry import (
    BROKER_ORDER_EXPIRED_EVENT,
    publish_storefront_realtime_event,
    storefront_events_channel,
)
from core.enums import UserAccountStatus, UserRole
from core.services import broker_storefront_ops as ops
from core.services.broker_storefront_media import (
    ALLOWED_IMAGE_FORMATS,
    MAX_LOGO_UPLOAD_BYTES,
    MAX_RECEIPT_UPLOAD_BYTES,
    resolve_contained_storefront_file,
    safe_remove_storefront_file,
    save_storefront_logo_images,
    save_storefront_receipt_image,
)
from core.services.broker_storefront_service import (
    SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE,
    BrokerStorefrontError,
    SubdomainLockedError,
)
from models.broker_storefront import (
    BrokerChatMessage,
    BrokerChatSenderRole,
    BrokerCustomer,
    BrokerOrder,
    BrokerOrderStatus,
    BrokerStorefront,
    BrokerStorefrontCommodity,
    StorefrontOrderApprovalMode,
    StorefrontPricingMode,
    StorefrontSpreadType,
)


_MISSING = object()


class FakeScalarResult:
    def __init__(self, values):
        self._values = list(values or [])

    def all(self):
        return list(self._values)

    def unique(self):
        return self

    def first(self):
        return self._values[0] if self._values else None


class FakeExecuteResult:
    def __init__(self, values=None, scalar_one_value=_MISSING, rows=None):
        self._values = list(values or [])
        self._scalar_one_value = scalar_one_value
        self._rows = list(rows or [])

    def scalars(self):
        return FakeScalarResult(self._values)

    def scalar_one_or_none(self):
        return None if self._scalar_one_value is _MISSING else self._scalar_one_value

    def scalar_one(self):
        if self._scalar_one_value is _MISSING:
            raise AssertionError("scalar_one requested without a configured value")
        return self._scalar_one_value

    def all(self):
        return list(self._rows)


class FakeAsyncDB:
    def __init__(self, execute_results=None, get_result=None):
        self.execute_results = list(execute_results or [])
        self.get_result = get_result
        self.executed_statements = []
        self.added = []
        self.deleted = []
        self.flush_count = 0
        self.commit_count = 0
        self.rollback_count = 0
        self._next_id = 500

    async def execute(self, stmt):
        self.executed_statements.append(stmt)
        if not self.execute_results:
            raise AssertionError("Unexpected execute() call")
        return self.execute_results.pop(0)

    async def get(self, model, pk):
        return self.get_result

    def add(self, obj):
        self.added.append(obj)

    async def delete(self, obj):
        self.deleted.append(obj)

    async def flush(self):
        self.flush_count += 1
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                self._next_id += 1
                obj.id = self._next_id

    async def commit(self):
        self.commit_count += 1

    async def rollback(self):
        self.rollback_count += 1


def make_storefront(**overrides):
    data = {
        "id": 5,
        "owner_user_id": 10,
        "subdomain": "ali-gold",
        "brand_name": "طلای علی",
        "primary_color": "#8C5A00",
        "logo_file_path": None,
        "icon_192_file_path": None,
        "icon_512_file_path": None,
        "contact_phone": None,
        "contact_address": None,
        "welcome_note": None,
        "is_active": True,
        "is_trading_open": True,
        "order_approval_mode": StorefrontOrderApprovalMode.MANUAL_APPROVAL,
        "order_timeout_seconds": 60,
        "default_commission_rate": Decimal("0.00"),
        "version_id": 1,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def make_customer(**overrides):
    data = {
        "id": 7,
        "storefront_id": 5,
        "full_name": "مشتری هفت",
        "mobile_number": "09120000007",
        "normalized_mobile_number": "09120000007",
        "commission_rate": None,
        "min_trade_quantity": None,
        "max_trade_quantity": None,
        "max_daily_trades": None,
        "is_active": True,
        "trading_restricted_until": None,
        "notes": None,
        "deleted_at": None,
        "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def make_order(**overrides):
    data = {
        "id": 33,
        "order_public_id": "TH-ABC123",
        "storefront_id": 5,
        "broker_customer_id": 7,
        "commodity_id": 9,
        "commodity_name_snapshot": "سکه امامی",
        "side": SimpleNamespace(value="buy"),
        "quantity": Decimal("1.000"),
        "base_reference_price_toman": 10_000_000,
        "quoted_price_toman": 10_050_000,
        "commission_rate_snapshot": Decimal("0.50"),
        "total_amount_toman": 10_050_000,
        "status": BrokerOrderStatus.PENDING,
        "customer_note": None,
        "rejection_reason": None,
        "expires_at": None,
        "decided_at": None,
        "decided_by_user_id": None,
        "version_id": 1,
        "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
        "broker_customer": make_customer(),
        "storefront": make_storefront(),
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def image_bytes(fmt="PNG", size=(64, 64), color=(10, 20, 30, 255), exif=False) -> bytes:
    mode = "RGBA" if fmt in ("PNG", "WEBP") else "RGB"
    if mode == "RGB" and len(color) == 4:
        color = color[:3]
    image = Image.new(mode, size, color)
    buffer = io.BytesIO()
    kwargs = {}
    if exif:
        exif_obj = Image.Exif()
        exif_obj[0x010F] = "EvilCameraMake"
        exif_obj[0x0110] = "EvilCameraModel"
        kwargs["exif"] = exif_obj
    image.save(buffer, format=fmt, **kwargs)
    return buffer.getvalue()


def absolute_uploaded_path(root: Path, relative: str) -> Path:
    parts = relative.split("/")
    if parts and parts[0] == "uploads":
        parts = parts[1:]
    return root.joinpath(*parts)


class BrokerStorefrontMediaSecurityTests(unittest.TestCase):
    def test_valid_logo_formats_produce_three_clean_pngs_without_exif(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "uploads"
            for fmt in ("PNG", "JPEG", "WEBP"):
                with self.subTest(fmt=fmt):
                    raw = image_bytes(fmt=fmt, size=(256, 128), exif=(fmt == "JPEG"))
                    paths = save_storefront_logo_images(5, raw, upload_root=root)
                    self.assertEqual(ALLOWED_IMAGE_FORMATS, frozenset({"PNG", "JPEG", "WEBP"}))

                    logo_path = absolute_uploaded_path(root, paths.logo_file_path)
                    icon_192_path = absolute_uploaded_path(root, paths.icon_192_file_path)
                    icon_512_path = absolute_uploaded_path(root, paths.icon_512_file_path)
                    for saved in (logo_path, icon_192_path, icon_512_path):
                        self.assertTrue(saved.is_file())
                        self.assertEqual(saved.suffix, ".png")
                        self.assertEqual(os.stat(saved).st_mode & 0o777, 0o640)
                        with Image.open(saved) as rendered:
                            self.assertEqual(rendered.format, "PNG")
                            self.assertEqual(rendered.mode, "RGBA")
                            self.assertEqual(len(rendered.getexif()), 0)
                            self.assertNotIn("exif", rendered.info)

                    with Image.open(logo_path) as logo:
                        self.assertEqual(logo.size, (512, 512))
                    with Image.open(icon_192_path) as icon_192:
                        self.assertEqual(icon_192.size, (192, 192))
                    with Image.open(icon_512_path) as icon_512:
                        self.assertEqual(icon_512.size, (512, 512))

    def test_universal_logo_formats_wide_tall_transparent_and_gradient(self):
        from PIL import ImageDraw

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "uploads"

            # 1. Wide horizontal 800x200 on solid white background
            wide = Image.new("RGB", (800, 200), (255, 255, 255))
            ImageDraw.Draw(wide).rectangle((180, 40, 620, 160), fill=(140, 90, 0))
            buf = io.BytesIO()
            wide.save(buf, format="PNG")
            wide_paths = save_storefront_logo_images(5, buf.getvalue(), upload_root=root)
            with Image.open(absolute_uploaded_path(root, wide_paths.icon_192_file_path)) as icon:
                self.assertEqual(icon.size, (192, 192))
                self.assertEqual(icon.getpixel((0, 0)), (255, 255, 255, 255))
                self.assertEqual(icon.getpixel((96, 96))[:3], (140, 90, 0))

            # 2. Tall vertical 200x800 gradient/textured image -> opaque corners, zero alpha=0
            tall = Image.new("RGB", (200, 800))
            for y in range(800):
                for x in range(200):
                    tall.putpixel((x, y), ((x + y) % 200 + 20, (y * 255) // 800, 90))
            buf = io.BytesIO()
            tall.save(buf, format="PNG")
            tall_paths = save_storefront_logo_images(5, buf.getvalue(), upload_root=root)
            with Image.open(absolute_uploaded_path(root, tall_paths.icon_512_file_path)) as icon:
                self.assertEqual(icon.size, (512, 512))
                self.assertEqual(icon.getpixel((0, 0))[3], 255)
                self.assertEqual(icon.getpixel((511, 511))[3], 255)

            # 3. Transparent PNG with large invisible margin + light emblem + dark primary_color
            light_cutout = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
            ImageDraw.Draw(light_cutout).ellipse((150, 150, 250, 250), fill=(250, 250, 250, 255))
            buf = io.BytesIO()
            light_cutout.save(buf, format="PNG")
            light_paths = save_storefront_logo_images(
                5, buf.getvalue(), upload_root=root, primary_color="#6A1B9A"
            )
            with Image.open(absolute_uploaded_path(root, light_paths.icon_192_file_path)) as icon:
                self.assertEqual(icon.size, (192, 192))
                self.assertEqual(icon.getpixel((0, 0)), (106, 27, 154, 255))
                self.assertEqual(icon.getpixel((96, 96)), (250, 250, 250, 255))

            # 4. Transparent dark emblem defaults to warm ivory opaque canvas
            dark_cutout = Image.new("RGBA", (300, 300), (0, 0, 0, 0))
            ImageDraw.Draw(dark_cutout).ellipse((100, 100, 200, 200), fill=(25, 25, 25, 255))
            buf = io.BytesIO()
            dark_cutout.save(buf, format="PNG")
            dark_paths = save_storefront_logo_images(5, buf.getvalue(), upload_root=root)
            with Image.open(absolute_uploaded_path(root, dark_paths.icon_192_file_path)) as icon:
                self.assertEqual(icon.size, (192, 192))
                self.assertEqual(icon.getpixel((0, 0)), (252, 249, 244, 255))

            # 5. Edge cases: fully transparent PNG + extreme panoramic 1000x40
            empty_alpha = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
            buf = io.BytesIO()
            empty_alpha.save(buf, format="PNG")
            empty_paths = save_storefront_logo_images(5, buf.getvalue(), upload_root=root)
            with Image.open(absolute_uploaded_path(root, empty_paths.icon_192_file_path)) as icon:
                self.assertEqual(icon.size, (192, 192))
                self.assertEqual(icon.getpixel((0, 0))[3], 255)

            banner = Image.new("RGB", (1000, 40), (18, 45, 72))
            ImageDraw.Draw(banner).rectangle((200, 8, 800, 32), fill=(240, 195, 70))
            buf = io.BytesIO()
            banner.save(buf, format="PNG")
            banner_paths = save_storefront_logo_images(5, buf.getvalue(), upload_root=root)
            with Image.open(absolute_uploaded_path(root, banner_paths.icon_192_file_path)) as icon:
                self.assertEqual(icon.size, (192, 192))
                self.assertEqual(icon.getpixel((0, 0))[3], 255)

    def test_markup_and_fake_or_corrupt_payloads_are_rejected(self):
        rejected = [
            b"",
            b"<svg onload=alert(1)></svg>",
            b"<?xml version='1.0'?><svg></svg>",
            b"<!DOCTYPE html><html><body>x</body></html>",
            b"\x89PNG\r\n\x1a\nnot-a-real-png",
            b"GIF89a" + b"0" * 128,
            b"\xff\xd8\xff\xe0" + b"0" * 512,
            os.urandom(512),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "uploads"
            for raw in rejected:
                with self.subTest(payload=raw[:24]):
                    with self.assertRaises(BrokerStorefrontError) as ctx:
                        save_storefront_logo_images(5, raw, upload_root=root)
                    self.assertEqual(ctx.exception.status_code, 400)
                    self.assertEqual(ctx.exception.code, "invalid_logo_image")

    def test_oversized_and_too_small_images_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "uploads"
            oversized_logo = b"\x89PNG\r\n\x1a\n" + b"0" * (MAX_LOGO_UPLOAD_BYTES + 1)
            with self.assertRaises(BrokerStorefrontError) as ctx:
                save_storefront_logo_images(5, oversized_logo, upload_root=root)
            self.assertEqual(ctx.exception.status_code, 400)

            tiny = image_bytes("PNG", size=(16, 16))
            with self.assertRaises(BrokerStorefrontError) as ctx:
                save_storefront_logo_images(5, tiny, upload_root=root)
            self.assertEqual(ctx.exception.status_code, 400)

            oversized_receipt = b"\x89PNG\r\n\x1a\n" + b"0" * (MAX_RECEIPT_UPLOAD_BYTES + 1)
            with self.assertRaises(BrokerStorefrontError) as ctx:
                save_storefront_receipt_image(5, 7, oversized_receipt, upload_root=root)
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertEqual(ctx.exception.code, "invalid_receipt_image")

    def test_receipt_reencoding_uses_jpeg_for_rgb_and_png_for_transparency(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "uploads"

            jpeg_receipt = save_storefront_receipt_image(
                5,
                7,
                image_bytes("JPEG", size=(120, 90), exif=True),
                upload_root=root,
            )
            self.assertEqual(jpeg_receipt.mime_type, "image/jpeg")
            self.assertTrue(jpeg_receipt.file_path.endswith(f"{jpeg_receipt.file_id}.jpg"))
            saved_jpeg = absolute_uploaded_path(root, jpeg_receipt.file_path)
            self.assertGreater(jpeg_receipt.size_bytes, 0)
            self.assertEqual(jpeg_receipt.size_bytes, saved_jpeg.stat().st_size)
            with Image.open(saved_jpeg) as rendered:
                self.assertEqual(rendered.format, "JPEG")
                self.assertEqual(len(rendered.getexif()), 0)

            transparent_png = image_bytes("PNG", size=(64, 64), color=(1, 2, 3, 0))
            png_receipt = save_storefront_receipt_image(5, 7, transparent_png, upload_root=root)
            self.assertEqual(png_receipt.mime_type, "image/png")
            self.assertTrue(png_receipt.file_path.endswith(f"{png_receipt.file_id}.png"))

            webp_receipt = save_storefront_receipt_image(
                5,
                7,
                image_bytes("WEBP", size=(80, 80)),
                upload_root=root,
            )
            self.assertEqual(webp_receipt.mime_type, "image/jpeg")

    def test_path_traversal_and_containment_violations_are_404(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "uploads"
            receipt_dir = root / "storefront" / "receipts" / "5" / "7"
            receipt_dir.mkdir(parents=True)
            (receipt_dir / "receipt.jpg").write_bytes(b"stored")

            resolved = resolve_contained_storefront_file(
                "uploads/storefront/receipts/5/7/receipt.jpg",
                expected_subdir="receipts",
                upload_root=root,
            )
            self.assertEqual(resolved, (receipt_dir / "receipt.jpg").resolve())

            bad_paths = [
                None,
                "",
                "../secret.jpg",
                "uploads/../secret.jpg",
                "uploads/storefront/receipts/../../secret.jpg",
                "..\\\\secret.jpg",
                "uploads\\storefront\\receipts\\5\\7\\receipt.jpg",
                "uploads/storefront/receipts/5/7/receipt\x00.jpg",
                "C:evil.jpg",
                "C:\\\\windows\\evil.jpg",
                "/etc/passwd",
                "uploads/storefront/logos/5/logo.png",
                "uploads/storefront/receipts/5/7/missing.jpg",
            ]
            for bad in bad_paths:
                with self.subTest(path=bad):
                    with self.assertRaises(BrokerStorefrontError) as ctx:
                        resolve_contained_storefront_file(
                            bad,
                            expected_subdir="receipts",
                            upload_root=root,
                        )
                    self.assertEqual(ctx.exception.status_code, 404)
                    self.assertEqual(ctx.exception.code, "storefront_file_not_found")

    def test_symlink_escape_is_rejected_and_safe_remove_never_deletes_outside(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "uploads"
            receipt_dir = root / "storefront" / "receipts" / "5" / "7"
            receipt_dir.mkdir(parents=True)
            outside = Path(tmp) / "secret.jpg"
            outside.write_bytes(b"outside-secret")
            link = receipt_dir / "link.jpg"
            link.symlink_to(outside)

            with self.assertRaises(BrokerStorefrontError) as ctx:
                resolve_contained_storefront_file(
                    "uploads/storefront/receipts/5/7/link.jpg",
                    expected_subdir="receipts",
                    upload_root=root,
                )
            self.assertEqual(ctx.exception.status_code, 404)

            safe_remove_storefront_file(
                "uploads/storefront/receipts/5/7/link.jpg",
                expected_subdir="receipts",
                upload_root=root,
            )
            self.assertTrue(outside.is_file())

            real = receipt_dir / "real.jpg"
            real.write_bytes(b"stored")
            safe_remove_storefront_file(
                "uploads/storefront/receipts/5/7/real.jpg",
                expected_subdir="receipts",
                upload_root=root,
            )
            self.assertFalse(real.exists())
            safe_remove_storefront_file(
                "../../etc/passwd",
                expected_subdir="receipts",
                upload_root=root,
            )


class BrokerStorefrontOpsAtomicityTests(unittest.IsolatedAsyncioTestCase):
    async def test_approve_and_reject_fresh_pending_orders(self):
        now = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
        storefront = make_storefront()

        approve_order = make_order(expires_at=now + timedelta(minutes=2))
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=storefront),
                FakeExecuteResult(scalar_one_value=approve_order),
            ]
        )
        approved = await ops.decide_broker_order(
            db,
            storefront_id=5,
            owner_user_id=10,
            order_id=33,
            approve=True,
            now=now,
        )
        self.assertEqual(approved.status, BrokerOrderStatus.APPROVED)
        self.assertEqual(approved.decided_at, now)
        self.assertEqual(approved.decided_by_user_id, 10)
        self.assertEqual(approved.version_id, 2)
        self.assertIsNone(approved.rejection_reason)
        self.assertGreaterEqual(db.flush_count, 1)

        reject_order = make_order(expires_at=now + timedelta(minutes=2))
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=storefront),
                FakeExecuteResult(scalar_one_value=reject_order),
            ]
        )
        rejected = await ops.decide_broker_order(
            db,
            storefront_id=5,
            owner_user_id=10,
            order_id=33,
            approve=False,
            rejection_reason="  دلیل   تست  ",
            now=now,
        )
        self.assertEqual(rejected.status, BrokerOrderStatus.REJECTED)
        self.assertEqual(rejected.rejection_reason, "دلیل   تست")
        self.assertEqual(rejected.version_id, 2)

        unsafe_order = make_order(expires_at=now + timedelta(minutes=2))
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=storefront),
                FakeExecuteResult(scalar_one_value=unsafe_order),
            ]
        )
        with self.assertRaises(BrokerStorefrontError) as ctx:
            await ops.decide_broker_order(
                db,
                storefront_id=5,
                owner_user_id=10,
                order_id=33,
                approve=False,
                rejection_reason="<script>bad</script>",
                now=now,
            )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.code, "unsafe_text_field")

    async def test_expired_order_transitions_then_raises_409(self):
        now = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
        order = make_order(expires_at=now - timedelta(seconds=1), version_id=4)
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=make_storefront()),
                FakeExecuteResult(scalar_one_value=order),
            ]
        )

        with self.assertRaises(BrokerStorefrontError) as ctx:
            await ops.decide_broker_order(
                db,
                storefront_id=5,
                owner_user_id=10,
                order_id=33,
                approve=True,
                now=now,
            )

        self.assertEqual(ctx.exception.code, "order_expired")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(order.status, BrokerOrderStatus.EXPIRED)
        self.assertEqual(order.decided_at, now)
        self.assertEqual(order.version_id, 5)
        self.assertGreaterEqual(db.flush_count, 1)

    async def test_double_approve_and_reject_after_approve_are_rejected(self):
        now = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
        for status in (BrokerOrderStatus.APPROVED, BrokerOrderStatus.REJECTED, BrokerOrderStatus.EXPIRED):
            with self.subTest(status=status):
                order = make_order(status=status)
                db = FakeAsyncDB(
                    [
                        FakeExecuteResult(scalar_one_value=make_storefront()),
                        FakeExecuteResult(scalar_one_value=order),
                    ]
                )
                with self.assertRaises(BrokerStorefrontError) as ctx:
                    await ops.decide_broker_order(
                        db,
                        storefront_id=5,
                        owner_user_id=10,
                        order_id=33,
                        approve=True,
                        now=now,
                    )
                self.assertEqual(ctx.exception.code, "order_already_decided")
                self.assertEqual(ctx.exception.status_code, 409)
                self.assertEqual(order.status, status)

    async def test_expire_due_orders_only_mutates_due_pending_batch(self):
        now = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
        due_one = make_order(id=1, expires_at=now - timedelta(minutes=2), version_id=2)
        due_two = make_order(id=2, expires_at=now - timedelta(minutes=1))
        approved = make_order(id=3, status=BrokerOrderStatus.APPROVED, expires_at=now - timedelta(minutes=5))
        not_due = make_order(id=4, expires_at=now + timedelta(minutes=5))

        db = FakeAsyncDB([FakeExecuteResult(values=[due_one, due_two])])
        expired = await ops.expire_due_broker_orders(db, now=now, batch_limit=50)

        self.assertEqual([row.id for row in expired], [1, 2])
        self.assertEqual(due_one.status, BrokerOrderStatus.EXPIRED)
        self.assertEqual(due_one.decided_at, now)
        self.assertEqual(due_one.version_id, 3)
        self.assertEqual(due_two.status, BrokerOrderStatus.EXPIRED)
        self.assertEqual(approved.status, BrokerOrderStatus.APPROVED)
        self.assertIsNone(approved.decided_at)
        self.assertEqual(not_due.status, BrokerOrderStatus.PENDING)
        self.assertIsNone(not_due.decided_at)
        self.assertGreaterEqual(db.flush_count, 1)

    async def test_backend_authority_allows_iran_and_denies_foreign(self):
        self.assertEqual(assert_background_job_authority(JOB_BROKER_ORDER_EXPIRY, server_mode="iran").ok, True)
        self.assertTrue(check_background_job_authority(JOB_BROKER_ORDER_EXPIRY, server_mode="iran").ok)
        denied = check_background_job_authority(JOB_BROKER_ORDER_EXPIRY, server_mode="foreign")
        self.assertFalse(denied.ok)
        self.assertEqual(denied.reason, "background_job_not_allowed_on_server")
        with self.assertRaises(BackgroundJobAuthorityError):
            assert_background_job_authority(JOB_BROKER_ORDER_EXPIRY, server_mode="foreign")

    async def test_commodity_pricing_validation(self):
        storefront = make_storefront()
        commodity = SimpleNamespace(id=9, name="سکه امامی")

        async def call_upsert(**overrides):
            payload = {
                "display_name": "سکه",
                "display_order": 0,
                "is_enabled": True,
                "pricing_mode": StorefrontPricingMode.AUTO_MARKET,
                "spread_type": StorefrontSpreadType.FIXED_TOMAN,
                "buy_spread_value": Decimal("0"),
                "sell_spread_value": Decimal("0"),
                "manual_buy_price_toman": None,
                "manual_sell_price_toman": None,
                "min_quantity": None,
                "max_quantity": None,
            }
            payload.update(overrides)
            db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=storefront)], get_result=commodity)
            return await ops.upsert_storefront_commodity(
                db,
                storefront_id=5,
                owner_user_id=10,
                commodity_id=9,
                **payload,
            ), db

        with self.assertRaises(BrokerStorefrontError) as ctx:
            await call_upsert(pricing_mode=StorefrontPricingMode.MANUAL)
        self.assertEqual(ctx.exception.code, "manual_prices_required")
        self.assertEqual(ctx.exception.status_code, 400)

        with self.assertRaises(BrokerStorefrontError) as ctx:
            await call_upsert(
                pricing_mode=StorefrontPricingMode.MANUAL,
                manual_buy_price_toman=9_000_000,
                manual_sell_price_toman=10_000_000,
            )
        self.assertEqual(ctx.exception.code, "manual_buy_below_sell")
        self.assertEqual(ctx.exception.status_code, 400)

        with self.assertRaises(BrokerStorefrontError) as ctx:
            await call_upsert(buy_spread_value=Decimal("-1"))
        self.assertEqual(ctx.exception.code, "negative_spread")

        with self.assertRaises(BrokerStorefrontError) as ctx:
            await call_upsert(
                spread_type=StorefrontSpreadType.PERCENT,
                buy_spread_value=Decimal("25.5"),
            )
        self.assertEqual(ctx.exception.code, "spread_percent_out_of_range")

        with self.assertRaises(BrokerStorefrontError) as ctx:
            await call_upsert(is_enabled="yes")
        self.assertEqual(ctx.exception.code, "invalid_enabled_flag")

        with self.assertRaises(BrokerStorefrontError) as ctx:
            await call_upsert(min_quantity=Decimal("5"), max_quantity=Decimal("2"))
        self.assertEqual(ctx.exception.code, "quantity_bounds_inverted")

    async def test_commodity_upsert_creates_manual_row_only_when_valid(self):
        storefront = make_storefront()
        commodity = SimpleNamespace(id=9, name="سکه امامی")
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=storefront),
                FakeExecuteResult(scalar_one_value=None),
            ],
            get_result=commodity,
        )
        row = await ops.upsert_storefront_commodity(
            db,
            storefront_id=5,
            owner_user_id=10,
            commodity_id=9,
            display_name="  سکه ویژه  ",
            display_order=2,
            is_enabled=True,
            pricing_mode=StorefrontPricingMode.MANUAL,
            spread_type=StorefrontSpreadType.PERCENT,
            buy_spread_value=Decimal("1.50"),
            sell_spread_value=Decimal("1.50"),
            manual_buy_price_toman=11_000_000,
            manual_sell_price_toman=10_000_000,
            min_quantity=Decimal("1"),
            max_quantity=Decimal("10"),
        )
        self.assertIsInstance(row, BrokerStorefrontCommodity)
        self.assertEqual(row.display_name, "سکه ویژه")
        self.assertEqual(row.pricing_mode, StorefrontPricingMode.MANUAL)
        self.assertEqual(row.spread_type, StorefrontSpreadType.PERCENT)
        self.assertEqual(row.manual_buy_price_toman, 11_000_000)
        self.assertEqual(row.manual_sell_price_toman, 10_000_000)
        self.assertEqual(db.added, [row])
        self.assertGreaterEqual(db.flush_count, 1)


    async def test_upsert_commodity_updates_storefront_default_commission_toman_fresh_dict(self):
        storefront = make_storefront(default_commissions_toman={"3": 50000}, version_id=4)
        original_map = storefront.default_commissions_toman
        commodity = SimpleNamespace(id=9, name="سکه امامی")
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=storefront),
                FakeExecuteResult(scalar_one_value=None),
            ],
            get_result=commodity,
        )
        row = await ops.upsert_storefront_commodity(
            db,
            storefront_id=5,
            owner_user_id=10,
            commodity_id=9,
            default_commission_toman="۱۲۰٬۰۰۰",
        )
        self.assertIsInstance(row, BrokerStorefrontCommodity)
        self.assertIsNot(storefront.default_commissions_toman, original_map)
        self.assertEqual(storefront.default_commissions_toman, {"3": 50000, "9": 120000})
        self.assertEqual(original_map, {"3": 50000})
        self.assertEqual(storefront.version_id, 5)

        clear_storefront = make_storefront(default_commissions_toman={"3": 50000}, version_id=2)
        clear_original = clear_storefront.default_commissions_toman
        clear_db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=clear_storefront),
                FakeExecuteResult(scalar_one_value=None),
            ],
            get_result=SimpleNamespace(id=3, name="بهار"),
        )
        await ops.upsert_storefront_commodity(
            clear_db,
            storefront_id=5,
            owner_user_id=10,
            commodity_id=3,
            default_commission_toman=None,
        )
        self.assertIsNot(clear_storefront.default_commissions_toman, clear_original)
        self.assertEqual(clear_storefront.default_commissions_toman, {})
        self.assertEqual(clear_original, {"3": 50000})
        self.assertEqual(clear_storefront.version_id, 3)

    async def test_update_customer_normalizes_commodity_commissions_toman(self):
        customer = make_customer(commodity_commissions_toman={"9": 1000})
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=make_storefront()),
                FakeExecuteResult(scalar_one_value=customer),
            ]
        )
        updated = await ops.update_broker_customer(
            db,
            storefront_id=5,
            owner_user_id=10,
            customer_id=7,
            commodity_commissions_toman={"9": "100000", "10": 0, "11": ""},
        )
        self.assertEqual(updated.commodity_commissions_toman, {"9": 100000, "10": 0})

        db_empty = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=make_storefront()),
                FakeExecuteResult(scalar_one_value=customer),
            ]
        )
        cleared = await ops.update_broker_customer(
            db_empty,
            storefront_id=5,
            owner_user_id=10,
            customer_id=7,
            commodity_commissions_toman=None,
        )
        self.assertEqual(cleared.commodity_commissions_toman, {})



class BrokerStorefrontChatReplyTests(unittest.IsolatedAsyncioTestCase):
    def _reply_db(self, *, customer=True, order_id_value=_MISSING):
        results = [
            FakeExecuteResult(scalar_one_value=make_storefront()),
            FakeExecuteResult(
                scalar_one_value=make_customer() if customer else None
            ),
        ]
        if order_id_value is not _MISSING:
            results.append(FakeExecuteResult(scalar_one_value=order_id_value))
        return FakeAsyncDB(results)

    async def test_send_reply_persists_text_message_with_broker_read_flags(self):
        db = self._reply_db()
        message = await ops.send_broker_chat_reply(
            db,
            storefront_id=5,
            owner_user_id=10,
            customer_id=7,
            text="  پاسخ بنکدار  ",
        )
        self.assertEqual(message.sender_role, BrokerChatSenderRole.BROKER)
        self.assertEqual(message.sender_user_id, 10)
        self.assertEqual(message.text, "پاسخ بنکدار")
        self.assertTrue(message.is_read_by_broker)
        self.assertFalse(message.is_read_by_customer)
        self.assertIn(message, db.added)
        self.assertGreaterEqual(db.flush_count, 1)

    async def test_send_reply_persists_receipt_only_message(self):
        receipt = SimpleNamespace(
            file_id="receipt-1",
            file_path="uploads/storefront/receipts/5/7/receipt-1.jpg",
            mime_type="image/jpeg",
            size_bytes=1234,
        )
        db = self._reply_db()
        message = await ops.send_broker_chat_reply(
            db,
            storefront_id=5,
            owner_user_id=10,
            customer_id=7,
            text=None,
            receipt_file=receipt,
        )
        self.assertIsNone(message.text)
        self.assertEqual(message.receipt_file_id, "receipt-1")
        self.assertEqual(message.receipt_mime_type, "image/jpeg")
        self.assertEqual(message.receipt_size_bytes, 1234)
        self.assertTrue(message.is_read_by_broker)
        self.assertFalse(message.is_read_by_customer)

    async def test_send_reply_validates_empty_and_unsafe_text(self):
        with self.assertRaises(BrokerStorefrontError) as empty_ctx:
            await ops.send_broker_chat_reply(
                self._reply_db(),
                storefront_id=5,
                owner_user_id=10,
                customer_id=7,
                text="   ",
            )
        self.assertEqual(empty_ctx.exception.code, "empty_chat_message")
        self.assertEqual(empty_ctx.exception.status_code, 400)

        with self.assertRaises(BrokerStorefrontError) as unsafe_ctx:
            await ops.send_broker_chat_reply(
                self._reply_db(),
                storefront_id=5,
                owner_user_id=10,
                customer_id=7,
                text="<script>bad</script>",
            )
        self.assertEqual(unsafe_ctx.exception.code, "unsafe_chat_text")
        self.assertEqual(unsafe_ctx.exception.status_code, 400)

        with self.assertRaises(BrokerStorefrontError) as long_ctx:
            await ops.send_broker_chat_reply(
                self._reply_db(),
                storefront_id=5,
                owner_user_id=10,
                customer_id=7,
                text="x" * 1001,
            )
        self.assertEqual(long_ctx.exception.code, "chat_text_too_long")
        self.assertEqual(long_ctx.exception.status_code, 400)



    async def test_send_reply_missing_customer_is_404(self):
        with self.assertRaises(BrokerStorefrontError) as ctx:
            await ops.send_broker_chat_reply(
                self._reply_db(customer=False),
                storefront_id=5,
                owner_user_id=10,
                customer_id=999,
                text="سلام",
            )
        self.assertEqual(ctx.exception.code, "broker_customer_not_found")
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_send_reply_validates_related_order_id(self):
        with self.assertRaises(BrokerStorefrontError) as invalid_ctx:
            await ops.send_broker_chat_reply(
                self._reply_db(),
                storefront_id=5,
                owner_user_id=10,
                customer_id=7,
                text="سلام",
                related_order_id="33",  # type: ignore[arg-type]
            )
        self.assertEqual(invalid_ctx.exception.code, "invalid_related_order")
        self.assertEqual(invalid_ctx.exception.status_code, 400)

        with self.assertRaises(BrokerStorefrontError) as missing_ctx:
            await ops.send_broker_chat_reply(
                self._reply_db(order_id_value=None),
                storefront_id=5,
                owner_user_id=10,
                customer_id=7,
                text="سلام",
                related_order_id=33,
            )
        self.assertEqual(missing_ctx.exception.code, "related_order_not_found")
        self.assertEqual(missing_ctx.exception.status_code, 404)

        db = self._reply_db(order_id_value=33)
        message = await ops.send_broker_chat_reply(
            db,
            storefront_id=5,
            owner_user_id=10,
            customer_id=7,
            text="سلام",
            related_order_id=33,
        )
        self.assertEqual(message.related_order_id, 33)



class BrokerStorefrontCrossTenantIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_foreign_storefront_or_order_is_never_mutated(self):
        # Broker A (owner 10) tries to lock Broker B's storefront id -> 404.
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=None)])
        with self.assertRaises(BrokerStorefrontError) as ctx:
            await ops.decide_broker_order(
                db,
                storefront_id=999,
                owner_user_id=10,
                order_id=33,
                approve=True,
            )
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.code, "storefront_not_found")

        # Own storefront but someone else's order id -> 404.
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=make_storefront()),
                FakeExecuteResult(scalar_one_value=None),
            ]
        )
        with self.assertRaises(BrokerStorefrontError) as ctx:
            await ops.decide_broker_order(
                db,
                storefront_id=5,
                owner_user_id=10,
                order_id=777,
                approve=True,
            )
        self.assertEqual(ctx.exception.code, "broker_order_not_found")

        # Customer of another storefront -> 404 on update.
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=make_storefront()),
                FakeExecuteResult(scalar_one_value=None),
            ]
        )
        with self.assertRaises(BrokerStorefrontError) as ctx:
            await ops.update_broker_customer(
                db,
                storefront_id=5,
                owner_user_id=10,
                customer_id=888,
                notes="x",
            )
        self.assertEqual(ctx.exception.code, "broker_customer_not_found")
        self.assertEqual(ctx.exception.status_code, 404)

        # Chat messages of another storefront's customer -> 404.
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=None)])
        with self.assertRaises(BrokerStorefrontError) as ctx:
            await ops.list_broker_chat_messages(
                db,
                storefront_id=5,
                customer_id=888,
            )
        self.assertEqual(ctx.exception.code, "broker_customer_not_found")

        # Receipt file id from another tenant -> 404 (IDOR guard).
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=None)])
        with self.assertRaises(BrokerStorefrontError) as ctx:
            await ops.get_storefront_receipt_message(
                db,
                storefront_id=5,
                receipt_file_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            )
        self.assertEqual(ctx.exception.code, "storefront_receipt_not_found")
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_customer_update_merges_quantity_bounds_with_existing_values(self):
        customer = make_customer(min_trade_quantity=Decimal("2.000"), max_trade_quantity=Decimal("5.000"))
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=make_storefront()),
                FakeExecuteResult(scalar_one_value=customer),
            ]
        )
        with self.assertRaises(BrokerStorefrontError) as ctx:
            await ops.update_broker_customer(
                db,
                storefront_id=5,
                owner_user_id=10,
                customer_id=7,
                min_trade_quantity=Decimal("9"),
            )
        self.assertEqual(ctx.exception.code, "quantity_bounds_inverted")
        self.assertEqual(customer.min_trade_quantity, Decimal("2.000"))

        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=make_storefront()),
                FakeExecuteResult(scalar_one_value=customer),
            ]
        )
        updated = await ops.update_broker_customer(
            db,
            storefront_id=5,
            owner_user_id=10,
            customer_id=7,
            max_trade_quantity=Decimal("20"),
            commission_rate=Decimal("2.5"),
            is_active=False,
            notes="  یادداشت  ",
        )
        self.assertEqual(updated.max_trade_quantity, Decimal("20.000"))
        self.assertEqual(updated.commission_rate, Decimal("2.50"))
        self.assertFalse(updated.is_active)
        self.assertEqual(updated.notes, "یادداشت")

    async def test_chat_message_listing_returns_chronological_and_marks_read(self):
        newer = SimpleNamespace(
            id=12,
            storefront_id=5,
            broker_customer_id=7,
            sender_role=BrokerChatSenderRole.CUSTOMER,
            text="دوم",
            is_read_by_broker=False,
            receipt_file_id=None,
            related_order_id=None,
            sender_user_id=None,
            receipt_mime_type=None,
            receipt_size_bytes=None,
            is_read_by_customer=True,
            created_at=datetime(2026, 1, 1, 10, 1, tzinfo=timezone.utc),
        )
        older = SimpleNamespace(
            id=11,
            storefront_id=5,
            broker_customer_id=7,
            sender_role=BrokerChatSenderRole.CUSTOMER,
            text="اول",
            is_read_by_broker=True,
            receipt_file_id=None,
            related_order_id=None,
            sender_user_id=None,
            receipt_mime_type=None,
            receipt_size_bytes=None,
            is_read_by_customer=True,
            created_at=datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc),
        )
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=make_customer()),
                FakeExecuteResult(values=[newer, older]),
            ]
        )
        messages = await ops.list_broker_chat_messages(
            db,
            storefront_id=5,
            customer_id=7,
            limit=50,
        )
        self.assertEqual([message.id for message in messages], [11, 12])
        self.assertTrue(newer.is_read_by_broker)
        self.assertGreaterEqual(db.flush_count, 1)


class BrokerConsoleRouterTests(unittest.IsolatedAsyncioTestCase):
    async def test_eligibility_reports_ineligible_reason_without_storefront(self):
        current_user = SimpleNamespace(id=10)
        with patch.object(
            broker_console,
            "check_user_storefront_eligibility",
            AsyncMock(return_value=(False, "role_not_allowed")),
        ), patch.object(
            broker_console,
            "get_storefront_by_owner",
            AsyncMock(return_value=None),
        ):
            payload = await broker_console.get_eligibility(
                current_user=current_user,
                db=FakeAsyncDB(),
            )
        self.assertFalse(payload["eligible"])
        self.assertEqual(payload["reason_code"], "role_not_allowed")
        self.assertFalse(payload["has_storefront"])
        self.assertIsNone(payload["subdomain_lock_message"])

    async def test_ineligible_dependency_rejects_with_403_and_error_code(self):
        cases = [
            (False, "role_not_allowed"),
            (False, "accountant_not_allowed"),
            (False, "platform_customer_not_allowed"),
            (False, "storefront_disabled_by_admin"),
        ]
        for eligible, reason in cases:
            with self.subTest(reason=reason):
                with patch.object(
                    broker_console,
                    "check_user_storefront_eligibility",
                    AsyncMock(return_value=(eligible, reason)),
                ):
                    with self.assertRaises(HTTPException) as ctx:
                        await broker_console.get_eligible_broker_user(
                            current_user=SimpleNamespace(id=10),
                            db=FakeAsyncDB(),
                        )
                self.assertEqual(ctx.exception.status_code, 403)
                self.assertEqual(ctx.exception.headers["X-Error-Code"], reason)

    async def test_subdomain_lock_then_customer_delete_unlocks_patch(self):
        current_user = SimpleNamespace(id=10)
        storefront = make_storefront()
        db = FakeAsyncDB()

        with patch.object(
            broker_console,
            "get_storefront_by_owner",
            AsyncMock(return_value=storefront),
        ), patch.object(
            broker_console,
            "update_broker_storefront",
            AsyncMock(side_effect=SubdomainLockedError()),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await broker_console.patch_storefront(
                    broker_console.StorefrontUpdateRequest(subdomain="ali-new"),
                    current_user=current_user,
                    db=db,
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail, SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE)
        self.assertEqual(ctx.exception.headers["X-Error-Code"], "subdomain_locked_has_customers")

        with patch.object(
            broker_console,
            "get_storefront_by_owner",
            AsyncMock(return_value=storefront),
        ), patch.object(
            broker_console,
            "soft_delete_broker_customer",
            AsyncMock(),
        ), patch.object(
            broker_console,
            "count_active_storefront_customers",
            AsyncMock(return_value=0),
        ):
            deleted = await broker_console.delete_storefront_customer(
                7,
                current_user=current_user,
                db=FakeAsyncDB(),
            )
        self.assertTrue(deleted["deleted"])
        self.assertEqual(deleted["remaining_customer_count"], 0)
        self.assertFalse(deleted["subdomain_locked"])
        self.assertIsNone(deleted["subdomain_lock_message"])

        with patch.object(
            broker_console,
            "get_storefront_by_owner",
            AsyncMock(return_value=storefront),
        ), patch.object(
            broker_console,
            "update_broker_storefront",
            AsyncMock(return_value=make_storefront(subdomain="ali-new", version_id=2)),
        ), patch.object(
            broker_console,
            "count_active_storefront_customers",
            AsyncMock(return_value=0),
        ):
            updated = await broker_console.patch_storefront(
                broker_console.StorefrontUpdateRequest(subdomain="ali-new"),
                current_user=current_user,
                db=FakeAsyncDB(),
            )
        self.assertEqual(updated["subdomain"], "ali-new")
        self.assertFalse(updated["subdomain_locked"])

    async def test_approve_expired_order_commits_transition_before_409(self):
        db = FakeAsyncDB()
        expired_error = BrokerStorefrontError(
            code="order_expired",
            detail="مهلت تأیید این سفارش به پایان رسیده است.",
            status_code=409,
        )
        with patch.object(
            broker_console,
            "get_storefront_by_owner",
            AsyncMock(return_value=make_storefront()),
        ), patch.object(
            broker_console,
            "decide_broker_order",
            AsyncMock(side_effect=expired_error),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await broker_console.approve_broker_order(
                    33,
                    current_user=SimpleNamespace(id=10),
                    db=db,
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.headers["X-Error-Code"], "order_expired")
        self.assertEqual(db.commit_count, 1)
        self.assertEqual(db.rollback_count, 0)

    async def test_approve_success_publishes_realtime_event_after_commit(self):
        decided_at = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
        order = make_order(
            status=BrokerOrderStatus.APPROVED,
            decided_at=decided_at,
            decided_by_user_id=10,
            version_id=2,
        )
        db = FakeAsyncDB()
        with patch.object(
            broker_console,
            "get_storefront_by_owner",
            AsyncMock(return_value=make_storefront()),
        ), patch.object(
            broker_console,
            "decide_broker_order",
            AsyncMock(return_value=order),
        ), patch.object(
            broker_console,
            "publish_storefront_realtime_event",
            MagicMock(),
        ) as publish_mock:
            payload = await broker_console.approve_broker_order(
                33,
                current_user=SimpleNamespace(id=10),
                db=db,
            )
        self.assertEqual(payload["status"], "approved")
        self.assertEqual(payload["decided_by_user_id"], 10)
        self.assertEqual(db.commit_count, 1)
        publish_mock.assert_called_once()
        args = publish_mock.call_args.args
        self.assertEqual(args[0], 5)
        self.assertEqual(args[1], 10)
        self.assertEqual(args[2], "broker_storefront:order_updated")

    async def test_post_chat_message_uses_real_send_broker_chat_reply(self):
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=make_customer()),
                FakeExecuteResult(scalar_one_value=make_storefront()),
                FakeExecuteResult(scalar_one_value=make_customer()),
            ]
        )
        with patch.object(
            broker_console,
            "get_storefront_by_owner",
            AsyncMock(return_value=make_storefront()),
        ), patch.object(
            broker_console,
            "publish_storefront_realtime_event",
            MagicMock(),
        ) as publish_mock:
            payload = await broker_console.post_chat_message(
                7,
                text="پاسخ واقعی",
                related_order_id=None,
                receipt=None,
                current_user=SimpleNamespace(id=10),
                db=db,
            )
        self.assertEqual(payload["sender_role"], "broker")
        self.assertTrue(payload["is_read_by_broker"])
        self.assertFalse(payload["is_read_by_customer"])
        self.assertEqual(payload["text"], "پاسخ واقعی")
        self.assertEqual(db.commit_count, 1)
        publish_mock.assert_called_once()

    async def test_chat_receipt_upload_is_cleaned_up_when_reply_fails(self):
        stored_receipt = SimpleNamespace(
            file_id="abc123",
            file_path="uploads/storefront/receipts/5/7/abc123.jpg",
            mime_type="image/jpeg",
            size_bytes=10,
        )
        upload = UploadFile(file=io.BytesIO(image_bytes("JPEG", size=(64, 64))), filename="r.jpg")
        db = FakeAsyncDB()
        with patch.object(
            broker_console,
            "get_storefront_by_owner",
            AsyncMock(return_value=make_storefront()),
        ), patch.object(
            broker_console,
            "ensure_storefront_customer_exists",
            AsyncMock(return_value=make_customer()),
        ), patch.object(
            broker_console,
            "save_storefront_receipt_image",
            MagicMock(return_value=stored_receipt),
        ), patch.object(
            broker_console,
            "send_broker_chat_reply",
            AsyncMock(side_effect=BrokerStorefrontError(code="related_order_not_found", detail="سفارش مرتبط یافت نشد.", status_code=404)),
        ), patch.object(
            broker_console,
            "safe_remove_storefront_file",
            MagicMock(),
        ) as remove_mock:
            with self.assertRaises(HTTPException) as ctx:
                await broker_console.post_chat_message(
                    7,
                    text=None,
                    related_order_id=None,
                    receipt=upload,
                    current_user=SimpleNamespace(id=10),
                    db=db,
                )
        self.assertEqual(ctx.exception.status_code, 404)
        remove_mock.assert_called_once_with(
            "uploads/storefront/receipts/5/7/abc123.jpg",
            expected_subdir="receipts",
        )

    async def test_receipt_fetch_is_storefront_scoped_and_no_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "uploads"
            receipt_dir = root / "storefront" / "receipts" / "5" / "7"
            receipt_dir.mkdir(parents=True)
            receipt_path = receipt_dir / "file.jpg"
            receipt_path.write_bytes(b"jpeg-bytes")
            message = SimpleNamespace(
                receipt_file_path="uploads/storefront/receipts/5/7/file.jpg",
                receipt_mime_type="image/jpeg",
            )

            with patch.object(
                broker_console,
                "get_storefront_by_owner",
                AsyncMock(return_value=make_storefront()),
            ), patch.object(
                broker_console,
                "get_storefront_receipt_message",
                AsyncMock(return_value=message),
            ), patch.object(
                broker_console,
                "resolve_contained_storefront_file",
                MagicMock(return_value=receipt_path),
            ):
                response = await broker_console.get_chat_receipt(
                    "abc123",
                    current_user=SimpleNamespace(id=10),
                    db=FakeAsyncDB(),
                )
            self.assertEqual(response.media_type, "image/jpeg")
            self.assertEqual(response.headers["cache-control"], "private, no-store")
            self.assertEqual(response.headers["x-content-type-options"], "nosniff")

        with patch.object(
            broker_console,
            "get_storefront_by_owner",
            AsyncMock(return_value=make_storefront()),
        ), patch.object(
            broker_console,
            "get_storefront_receipt_message",
            AsyncMock(side_effect=BrokerStorefrontError(code="storefront_receipt_not_found", detail="رسید یافت نشد.", status_code=404)),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await broker_console.get_chat_receipt(
                    "12345678901234567890123456789012",
                    current_user=SimpleNamespace(id=10),
                    db=FakeAsyncDB(),
                )
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_commodity_manual_price_validation_maps_to_400(self):
        with patch.object(
            broker_console,
            "get_storefront_by_owner",
            AsyncMock(return_value=make_storefront()),
        ), patch.object(
            broker_console,
            "upsert_storefront_commodity",
            AsyncMock(
                side_effect=BrokerStorefrontError(
                    code="manual_prices_required",
                    detail="در حالت قیمت دستی، وارد کردن قیمت خرید و فروش الزامی است.",
                    status_code=400,
                )
            ),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await broker_console.put_storefront_commodity(
                    9,
                    broker_console.CommodityUpsertRequest(
                        pricing_mode=StorefrontPricingMode.MANUAL,
                        is_enabled=True,
                    ),
                    current_user=SimpleNamespace(id=10),
                    db=FakeAsyncDB(),
                )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.headers["X-Error-Code"], "manual_prices_required")


class StorefrontRealtimeHelperTests(unittest.TestCase):
    def test_storefront_channel_name_and_event_constant(self):
        self.assertEqual(storefront_events_channel(5), "storefront:5:events")
        self.assertEqual(BROKER_ORDER_EXPIRED_EVENT, "broker_storefront:order_expired")

    def test_publish_is_best_effort_and_never_raises(self):
        def _fail_without_leaking(coroutine):
            coroutine.close()
            raise RuntimeError("no loop")

        with patch(
            "core.broker_order_expiry._publish_storefront_realtime_event_async",
            AsyncMock(),
        ) as publish_mock, patch(
            "core.broker_order_expiry.asyncio.run",
            side_effect=_fail_without_leaking,
        ):
            # Must swallow loop/Redis scheduling failures so HTTP commits survive.
            publish_storefront_realtime_event(5, 10, "broker_storefront:test", {"x": 1})
        publish_mock.assert_called_once_with(5, 10, "broker_storefront:test", {"x": 1})


def make_user(**overrides):
    data = {
        "id": 5,
        "telegram_id": 999,
        "username": None,
        "full_name": "user5",
        "account_name": "user5",
        "mobile_number": "09120000005",
        "role": UserRole.WATCH,
        "account_status": UserAccountStatus.ACTIVE,
        "deactivated_at": None,
        "messenger_grace_expires_at": None,
        "messenger_blocked_at": None,
        "is_deleted": False,
        "deleted_at": None,
        "avatar_file_id": None,
        "created_at": datetime(2026, 1, 1),
        "has_bot_access": True,
        "trading_restricted_until": None,
        "max_daily_trades": None,
        "max_active_commodities": None,
        "max_daily_requests": None,
        "limitations_expire_at": None,
        "trades_count": 1,
        "commodities_traded_count": 2,
        "channel_messages_count": 3,
        "last_seen_at": None,
        "max_sessions": 1,
        "max_accountants": 3,
        "max_customers": 5,
        "can_block_users": True,
        "max_blocked_users": 10,
        "can_use_storefront": True,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


class FakeUsersDB:
    def __init__(self, user):
        self.user = user
        self.commits = 0
        self.refreshes = 0
        self.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None))

    async def get(self, model, user_id):
        return self.user

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        self.refreshes += 1


class SuperAdminStorefrontCapabilityTests(unittest.IsolatedAsyncioTestCase):
    def _patch_context(self):
        return (
            patch("api.routers.users.is_user_accountant", new=AsyncMock(return_value=False)),
            patch("api.routers.users.track_limitation_changes", return_value=([], False, False)),
            patch("api.routers.users.sync_mandatory_channel_for_user_state_change", new=AsyncMock()),
            patch("core.cache.invalidate_user_cache", new=AsyncMock()),
            patch("api.routers.users.send_block_notification", new=AsyncMock()),
            patch("api.routers.users.send_limitation_notification", new=AsyncMock()),
            patch("api.routers.users.asyncio.create_task"),
        )

    async def _run_update(self, *, actor, can_use_storefront):
        user = make_user(can_use_storefront=True)
        db = FakeUsersDB(user)
        patches = self._patch_context()
        try:
            for patcher in patches:
                patcher.start()
            result = await update_user(
                5,
                schemas.UserUpdate(can_use_storefront=can_use_storefront),
                db=db,
                actor=actor,
            )
        finally:
            for patcher in patches:
                patcher.stop()
        return user, db, result

    async def test_super_admin_can_disable_and_enable_storefront_capability(self):
        actor = SimpleNamespace(id=1, role=UserRole.SUPER_ADMIN)

        user, db, result = await self._run_update(actor=actor, can_use_storefront=False)
        self.assertFalse(user.can_use_storefront)
        self.assertFalse(result.can_use_storefront)
        self.assertEqual(db.commits, 1)

        user, db, result = await self._run_update(actor=actor, can_use_storefront=True)
        self.assertTrue(user.can_use_storefront)
        self.assertTrue(result.can_use_storefront)

    async def test_middle_manager_cannot_change_storefront_capability(self):
        actor = SimpleNamespace(id=1, role=UserRole.MIDDLE_MANAGER)
        user = make_user(can_use_storefront=True)
        db = FakeUsersDB(user)
        patches = self._patch_context()
        try:
            for patcher in patches:
                patcher.start()
            with self.assertRaises(HTTPException) as ctx:
                await update_user(
                    5,
                    schemas.UserUpdate(can_use_storefront=False),
                    db=db,
                    actor=actor,
                )
        finally:
            for patcher in patches:
                patcher.stop()
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(
            ctx.exception.detail,
            "فقط مدیر ارشد می‌تواند دسترسی وب‌اپ اختصاصی کاربر را تغییر دهد",
        )
        self.assertTrue(user.can_use_storefront)
        self.assertEqual(db.commits, 0)


class BrokerChatThreadTests(unittest.IsolatedAsyncioTestCase):
    async def test_threads_expose_unread_receipts_and_mixed_timezone_sorting(self):
        customer_one = make_customer(id=7, full_name="مشتری یک")
        customer_two = make_customer(id=8, full_name="مشتری دو")
        latest_one = SimpleNamespace(
            id=12,
            broker_customer_id=7,
            text="سلام",
            created_at=datetime(2026, 1, 1, 10, 0),  # naive on purpose
            receipt_file_id=None,
        )
        latest_two = SimpleNamespace(
            id=20,
            broker_customer_id=8,
            text="رسید فرستادم",
            created_at=None,
            receipt_file_id="receipt-1",
        )
        db = FakeAsyncDB(
            [
                FakeExecuteResult(values=[customer_one, customer_two]),
                FakeExecuteResult(rows=[(7, 12), (8, 20)]),
                FakeExecuteResult(values=[latest_one, latest_two]),
                FakeExecuteResult(rows=[(7, 2), (8, 1)]),
                FakeExecuteResult(rows=[(8,)]),
            ]
        )
        threads = await ops.list_broker_chat_threads(db, storefront_id=5)

        self.assertEqual([thread["customer_id"] for thread in threads], [7, 8])
        self.assertEqual(threads[0]["unread_count"], 2)
        self.assertFalse(threads[0]["has_receipt"])
        self.assertEqual(threads[0]["last_message_text"], "سلام")
        self.assertEqual(threads[1]["unread_count"], 1)
        self.assertTrue(threads[1]["has_receipt"])
        self.assertEqual(threads[1]["last_message_text"], "رسید فرستادم")


class PostAuditRegressionTests(unittest.IsolatedAsyncioTestCase):
    def test_resolve_contained_storefront_file_supports_custom_non_uploads_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            custom_root = Path(tmp) / "custom_media_root"
            buf = io.BytesIO()
            Image.new("RGBA", (40, 40), (1, 2, 3, 255)).save(buf, format="PNG")
            saved = save_storefront_receipt_image(
                5,
                7,
                buf.getvalue(),
                upload_root=custom_root,
            )
            self.assertTrue(saved.file_path.startswith("uploads/storefront/receipts/5/7/"))
            resolved = resolve_contained_storefront_file(
                saved.file_path,
                expected_subdir="receipts",
                upload_root=custom_root,
            )
            self.assertTrue(resolved.is_file())
            self.assertTrue(resolved.is_relative_to(custom_root.resolve()))

            with self.assertRaises(BrokerStorefrontError):
                resolve_contained_storefront_file(
                    "../etc/passwd",
                    expected_subdir="receipts",
                    upload_root=custom_root,
                )

    def test_save_storefront_logo_images_cleans_up_partial_files_on_write_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "media_root"
            buf = io.BytesIO()
            Image.new("RGBA", (64, 64), (10, 20, 30, 255)).save(buf, format="PNG")
            raw = buf.getvalue()

            call_count = {"n": 0}
            from core.services import broker_storefront_media as media_mod

            real_atomic_save = media_mod._atomic_save

            def _fail_third(image, target, *, image_format, **save_kwargs):
                call_count["n"] += 1
                if call_count["n"] == 3:
                    raise OSError("disk full")
                return real_atomic_save(image, target, image_format=image_format, **save_kwargs)

            with patch.object(media_mod, "_atomic_save", side_effect=_fail_third):
                with self.assertRaises(BrokerStorefrontError) as ctx:
                    save_storefront_logo_images(5, raw, upload_root=root)
            self.assertEqual(ctx.exception.status_code, 400)
            logo_dir = root / "storefront" / "logos" / "5"
            remaining = list(logo_dir.iterdir()) if logo_dir.exists() else []
            self.assertEqual(remaining, [])

    async def test_chat_receipt_not_written_when_customer_not_owned(self):
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), (20, 30, 40)).save(buf, format="JPEG")
        upload = UploadFile(file=io.BytesIO(buf.getvalue()), filename="r.jpg")
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=None)])

        with patch.object(
            broker_console,
            "get_storefront_by_owner",
            AsyncMock(return_value=make_storefront()),
        ), patch.object(
            broker_console,
            "save_storefront_receipt_image",
            MagicMock(),
        ) as save_mock:
            with self.assertRaises(HTTPException) as ctx:
                await broker_console.post_chat_message(
                    999,
                    text="فیش",
                    related_order_id=None,
                    receipt=upload,
                    current_user=SimpleNamespace(id=10),
                    db=db,
                )
        self.assertEqual(ctx.exception.status_code, 404)
        save_mock.assert_not_called()

    async def test_upsert_commodity_populates_relation_and_serializers_avoid_lazy_load(self):
        class _RaisingRelation:
            @property
            def commodity(self):
                raise AssertionError("lazy load triggered on commodity")

            @property
            def broker_customer(self):
                raise AssertionError("lazy load triggered on broker_customer")

            def __init__(self, **attrs):
                self.__dict__.update(attrs)

        commodity_obj = SimpleNamespace(id=3, name="سکه امامی")
        sf_row = make_storefront()
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=sf_row),
                FakeExecuteResult(scalar_one_value=None),
            ],
            get_result=commodity_obj,
        )
        created = await ops.upsert_storefront_commodity(
            db,
            storefront_id=5,
            owner_user_id=10,
            commodity_id=3,
        )
        self.assertIs(created.commodity, commodity_obj)

        unloaded_commodity = _RaisingRelation(
            id=1,
            storefront_id=5,
            commodity_id=3,
            display_name=None,
            display_order=0,
            is_enabled=True,
            pricing_mode=StorefrontPricingMode.AUTO_MARKET,
            spread_type=StorefrontSpreadType.FIXED_TOMAN,
            buy_spread_value=Decimal("0"),
            sell_spread_value=Decimal("0"),
            manual_buy_price_toman=None,
            manual_sell_price_toman=None,
            min_quantity=None,
            max_quantity=None,
        )
        serialized_c = broker_console._serialize_commodity(unloaded_commodity)
        self.assertIsNone(serialized_c["commodity_name"])

        unloaded_order = _RaisingRelation(
            id=2,
            order_public_id="TH-1234",
            storefront_id=5,
            broker_customer_id=7,
            commodity_id=3,
            commodity_name_snapshot="سکه",
            side="buy",
            quantity=Decimal("1"),
            base_reference_price_toman=50_000_000,
            quoted_price_toman=50_000_000,
            commission_rate_snapshot=Decimal("0"),
            total_amount_toman=50_000_000,
            status=BrokerOrderStatus.APPROVED,
            customer_note=None,
            rejection_reason=None,
            expires_at=None,
            decided_at=None,
            decided_by_user_id=10,
            version_id=2,
        )
        serialized_o = broker_console._serialize_order(unloaded_order)
        self.assertIsNone(serialized_o["customer_name"])

    async def test_publish_storefront_realtime_event_tracks_task_and_closes_on_failure(self):
        import asyncio
        import warnings
        from core import broker_order_expiry as expiry_mod

        with patch.object(
            expiry_mod,
            "_publish_storefront_realtime_event_async",
            new=AsyncMock(return_value=None),
        ):
            publish_storefront_realtime_event(5, 10, "broker_storefront:test", {"ok": True})
            self.assertEqual(len(expiry_mod._BACKGROUND_PUBLISH_TASKS), 1)
            await asyncio.gather(*list(expiry_mod._BACKGROUND_PUBLISH_TASKS))
            await asyncio.sleep(0)
            self.assertEqual(len(expiry_mod._BACKGROUND_PUBLISH_TASKS), 0)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)
            with patch.object(
                expiry_mod.asyncio,
                "get_running_loop",
                side_effect=RuntimeError("no loop"),
            ), patch.object(
                expiry_mod.asyncio,
                "run",
                side_effect=RuntimeError("run failed"),
            ), patch.object(
                expiry_mod,
                "_publish_storefront_realtime_event_async",
                new=AsyncMock(return_value=None),
            ):
                publish_storefront_realtime_event(5, 10, "broker_storefront:test", {"ok": True})
        runtime_warnings = [w for w in caught if issubclass(w.category, RuntimeWarning)]
        self.assertEqual(runtime_warnings, [])

    async def test_publish_user_event_serializes_datetime_payload_without_redis_publish_error(self):
        from core import db as core_db
        from core import production_test_isolation as isolation
        from core import utils as core_utils

        published = []

        class _FakeRedisClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def publish(self, channel, message):
                published.append((channel, message))
                return 1

        class _SessionContext:
            async def __aenter__(self):
                return SimpleNamespace()

            async def __aexit__(self, exc_type, exc, tb):
                return False

        created_at = datetime(2026, 5, 1, 12, 30, tzinfo=timezone.utc)
        with patch.object(
            core_db, "AsyncSessionLocal", MagicMock(return_value=_SessionContext())
        ), patch.object(
            isolation,
            "should_suppress_user_notification",
            AsyncMock(return_value=False),
        ), patch.object(
            core_utils,
            "redis",
            SimpleNamespace(Redis=MagicMock(return_value=_FakeRedisClient())),
        ), patch.object(
            core_utils.logger, "warning"
        ) as warning_mock:
            await core_utils.publish_user_event(
                10,
                "broker_storefront:chat_message",
                {"created_at": created_at, "amount": Decimal("1.5")},
            )

        self.assertEqual(len(published), 1)
        channel, raw = published[0]
        self.assertEqual(channel, "notifications:10")
        payload = json.loads(raw)
        self.assertEqual(payload["event"], "broker_storefront:chat_message")
        serialized_created_at = payload["data"]["created_at"]
        self.assertIsInstance(serialized_created_at, str)
        self.assertEqual(datetime.fromisoformat(serialized_created_at), created_at)
        self.assertEqual(payload["data"]["amount"], "1.5")
        for call in warning_mock.call_args_list:
            self.assertNotIn("Redis Publish Error", str(call))

    async def test_post_chat_message_publishes_iso_created_at_and_customer_scoped_event(self):
        import asyncio
        from core import broker_order_expiry as expiry_mod

        created_at = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)

        class _StampedFakeDB(FakeAsyncDB):
            async def flush(self):
                await super().flush()
                for obj in self.added:
                    if getattr(obj, "created_at", None) is None:
                        obj.created_at = created_at

        db = _StampedFakeDB(
            [
                FakeExecuteResult(scalar_one_value=make_customer()),
                FakeExecuteResult(scalar_one_value=make_storefront()),
                FakeExecuteResult(scalar_one_value=make_customer()),
            ]
        )
        user_channel_events = []
        storefront_channel_payloads = []

        class _FakeRedisClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def publish(self, channel, message):
                storefront_channel_payloads.append((channel, message))
                return 1

        async def _capture_user_event(user_id, event, payload):
            user_channel_events.append((user_id, event, payload))

        with patch.object(
            broker_console,
            "get_storefront_by_owner",
            AsyncMock(return_value=make_storefront()),
        ), patch.object(
            expiry_mod,
            "publish_user_event",
            AsyncMock(side_effect=_capture_user_event),
        ), patch.object(
            expiry_mod,
            "redis",
            SimpleNamespace(Redis=MagicMock(return_value=_FakeRedisClient())),
        ):
            payload = await broker_console.post_chat_message(
                7,
                text="پاسخ",
                related_order_id=None,
                receipt=None,
                current_user=SimpleNamespace(id=10),
                db=db,
            )
            if expiry_mod._BACKGROUND_PUBLISH_TASKS:
                await asyncio.gather(*list(expiry_mod._BACKGROUND_PUBLISH_TASKS))

        self.assertEqual(payload["created_at"], created_at.isoformat())
        self.assertEqual(len(user_channel_events), 1)
        user_id, event_type, user_payload = user_channel_events[0]
        self.assertEqual(user_id, 10)
        self.assertEqual(event_type, "broker_storefront:chat_message")
        self.assertEqual(user_payload["created_at"], created_at.isoformat())

        self.assertEqual(len(storefront_channel_payloads), 1)
        channel, raw = storefront_channel_payloads[0]
        self.assertEqual(channel, "storefront:5:events")
        storefront_event = json.loads(raw)
        self.assertEqual(storefront_event["event"], "broker_storefront:chat_message")
        self.assertEqual(storefront_event["data"]["created_at"], created_at.isoformat())
        self.assertEqual(storefront_event["data"]["broker_customer_id"], 7)
        visible = storefront_router.storefront_event_visible_to_customer
        self.assertTrue(visible(storefront_event, 7))
        self.assertFalse(visible(storefront_event, 8))

    async def test_storefront_logo_variant_thumb_serves_icon_192_and_falls_back_to_logo(self):
        logo_path = "uploads/storefront/logos/5/logo.png"
        thumb_path = "uploads/storefront/logos/5/icon192.png"
        with tempfile.TemporaryDirectory() as tmp:
            resolved_path = Path(tmp) / "logo.png"
            resolved_path.write_bytes(b"png-bytes")

            with patch.object(
                broker_console,
                "get_storefront_by_owner",
                AsyncMock(
                    return_value=make_storefront(
                        logo_file_path=logo_path,
                        icon_192_file_path=thumb_path,
                    )
                ),
            ), patch.object(
                broker_console,
                "resolve_contained_storefront_file",
                MagicMock(return_value=resolved_path),
            ) as resolve_mock:
                response = await broker_console.get_storefront_logo(
                    variant="thumb",
                    current_user=SimpleNamespace(id=10),
                    db=FakeAsyncDB(),
                )
            resolve_mock.assert_called_once_with(thumb_path, expected_subdir="logos")
            self.assertEqual(response.media_type, "image/png")
            self.assertEqual(response.headers["cache-control"], "private, no-store")

            with patch.object(
                broker_console,
                "get_storefront_by_owner",
                AsyncMock(
                    return_value=make_storefront(
                        logo_file_path=logo_path,
                        icon_192_file_path=None,
                    )
                ),
            ), patch.object(
                broker_console,
                "resolve_contained_storefront_file",
                MagicMock(return_value=resolved_path),
            ) as resolve_mock:
                fallback = await broker_console.get_storefront_logo(
                    variant="thumb",
                    current_user=SimpleNamespace(id=10),
                    db=FakeAsyncDB(),
                )
            resolve_mock.assert_called_once_with(logo_path, expected_subdir="logos")
            self.assertEqual(fallback.media_type, "image/png")
            self.assertEqual(fallback.headers["cache-control"], "private, no-store")


if __name__ == "__main__":
    unittest.main()
