"""Secure, re-encoded media storage for broker storefront logos and receipts.

Every uploaded raster is decoded once, re-rendered from its raw pixel data onto
a fresh canvas, and written atomically. Nothing from the original file (EXIF,
ICC profiles, trailing bytes, text chunks) can survive re-encoding, so
polyglot/HTML/SVG payloads and metadata leaks are rejected or destroyed.
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import logging
import os
from pathlib import Path, PurePosixPath
import re
import stat as stat_module
import threading
import uuid

from PIL import Image, ImageOps, UnidentifiedImageError

from core.services.broker_storefront_service import BrokerStorefrontError

logger = logging.getLogger(__name__)

MAX_LOGO_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_RECEIPT_UPLOAD_BYTES = 8 * 1024 * 1024
ALLOWED_IMAGE_FORMATS = frozenset({"PNG", "JPEG", "WEBP"})
LOGO_MAX_PIXELS = 16_000_000
RECEIPT_MAX_PIXELS = 25_000_000
LOGO_MIN_DIM = 32
LOGO_MAX_DIM = 4096
RECEIPT_MIN_DIM = 32
RECEIPT_MAX_DIM = 8192

_LOGO_EDGE_PX = 512
_ICON_192_PX = 192
_ICON_512_PX = 512
_RECEIPT_JPEG_QUALITY = 88
_FILE_MODE = 0o640

_WINDOWS_DRIVE_PATTERN = re.compile(r"^[A-Za-z]:")
_PILLOW_LIMIT_LOCK = threading.Lock()

_INVALID_LOGO_DETAIL = "فایل لوگو معتبر نیست؛ فقط تصویر PNG، JPEG یا WEBP مجاز است."
_INVALID_RECEIPT_DETAIL = "فایل رسید معتبر نیست؛ فقط تصویر PNG، JPEG یا WEBP مجاز است."
_FILE_NOT_FOUND_DETAIL = "فایل یافت نشد."


@dataclass(frozen=True)
class StorefrontLogoPaths:
    logo_file_path: str
    icon_192_file_path: str
    icon_512_file_path: str


@dataclass(frozen=True)
class StoredReceiptFile:
    file_id: str
    file_path: str
    mime_type: str
    size_bytes: int


def _default_upload_root() -> Path:
    return Path(os.getcwd()) / "uploads"


def _resolve_upload_root(upload_root: Path | None) -> Path:
    return Path(upload_root) if upload_root is not None else _default_upload_root()


def _media_error(*, code: str, detail: str, status_code: int = 400) -> BrokerStorefrontError:
    return BrokerStorefrontError(code=code, detail=detail, status_code=status_code)


def _positive_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _media_error(code="invalid_logo_image", detail=_INVALID_LOGO_DETAIL)
    return int(value)


def _looks_like_markup(raw_bytes: bytes) -> bool:
    head = raw_bytes[:1024]
    stripped = head.lstrip(b"\xef\xbb\xbf \t\r\n")
    lowered = stripped[:256].lower()
    if stripped[:1] == b"<":
        return True
    for marker in (b"<svg", b"<html", b"<!doctype", b"<?xml", b"<script", b"<!--"):
        if lowered.startswith(marker):
            return True
    return False


def _load_raster(
    raw_bytes: bytes,
    *,
    max_bytes: int,
    max_pixels: int,
    min_dim: int,
    max_dim: int,
    detail: str,
    error_code: str = "invalid_logo_image",
) -> tuple[Image.Image, str]:
    """Decode untrusted bytes into a fully-loaded Pillow image or fail closed."""

    if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
        raise _media_error(code=error_code, detail=detail)
    raw_bytes = bytes(raw_bytes)
    if len(raw_bytes) > max_bytes:
        raise _media_error(code=error_code, detail=detail)
    if _looks_like_markup(raw_bytes):
        raise _media_error(code=error_code, detail=detail)

    with _PILLOW_LIMIT_LOCK:
        original_limit = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = max_pixels
        image: Image.Image | None = None
        try:
            image = Image.open(BytesIO(raw_bytes))
            image_format = str(image.format or "").upper()
            if image_format not in ALLOWED_IMAGE_FORMATS:
                raise _media_error(code=error_code, detail=detail)
            width, height = image.size
            if width <= 0 or height <= 0 or (width * height) > max_pixels:
                raise _media_error(code=error_code, detail=detail)
            if width < min_dim or height < min_dim or width > max_dim or height > max_dim:
                raise _media_error(code=error_code, detail=detail)
            # Force a full decode so truncated/corrupt payloads fail closed.
            image.load()
            return image, image_format
        except BrokerStorefrontError:
            raise
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError, SyntaxError) as exc:
            raise _media_error(code=error_code, detail=detail) from exc
        finally:
            Image.MAX_IMAGE_PIXELS = original_limit

def _fresh_rgba(image: Image.Image) -> Image.Image:
    """Copy pixel data onto a brand-new RGBA canvas (drops all metadata)."""

    source = image.convert("RGBA")
    clean = Image.new("RGBA", source.size, (0, 0, 0, 0))
    clean.paste(source, (0, 0))
    return clean


def _fresh_rgb(image: Image.Image) -> Image.Image:
    """Copy pixel data onto a brand-new RGB canvas, compositing alpha on white."""

    if image.mode in ("RGBA", "LA", "PA"):
        rgba = image.convert("RGBA")
        backdrop = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        backdrop.alpha_composite(rgba)
        return backdrop.convert("RGB")
    return image.convert("RGB")


def _atomic_save(image: Image.Image, target: Path, *, image_format: str, **save_kwargs: object) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path = target.parent / f".{target.name}.{uuid.uuid4().hex}.tmp"
    try:
        image.save(temp_path, format=image_format, **save_kwargs)
        os.chmod(temp_path, _FILE_MODE)
        os.replace(temp_path, target)
    finally:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except OSError:  # pragma: no cover - best-effort temp cleanup
            logger.warning("Failed to clean up temporary storefront media file", exc_info=True)


def save_storefront_logo_images(
    storefront_id: int,
    raw_bytes: bytes,
    *,
    upload_root: Path | None = None,
) -> StorefrontLogoPaths:
    """Validate, re-encode and persist logo + icon renditions for a storefront."""

    try:
        normalized_storefront_id = _positive_int(storefront_id)
    except BrokerStorefrontError as exc:
        raise _media_error(code="invalid_logo_image", detail=_INVALID_LOGO_DETAIL) from exc

    image, _image_format = _load_raster(
        raw_bytes,
        max_bytes=MAX_LOGO_UPLOAD_BYTES,
        max_pixels=LOGO_MAX_PIXELS,
        min_dim=LOGO_MIN_DIM,
        max_dim=LOGO_MAX_DIM,
        detail=_INVALID_LOGO_DETAIL,
    )

    base = _fresh_rgba(ImageOps.exif_transpose(image))
    logo_image = _fresh_rgba(
        ImageOps.contain(base, (_LOGO_EDGE_PX, _LOGO_EDGE_PX), Image.Resampling.LANCZOS)
    )
    icon_192_image = _fresh_rgba(
        ImageOps.pad(
            base,
            (_ICON_192_PX, _ICON_192_PX),
            method=Image.Resampling.LANCZOS,
            color=(0, 0, 0, 0),
        )
    )
    icon_512_image = _fresh_rgba(
        ImageOps.pad(
            base,
            (_ICON_512_PX, _ICON_512_PX),
            method=Image.Resampling.LANCZOS,
            color=(0, 0, 0, 0),
        )
    )

    root = _resolve_upload_root(upload_root)
    target_dir = root / "storefront" / "logos" / str(normalized_storefront_id)

    logo_name = f"logo_{uuid.uuid4().hex}.png"
    icon_192_name = f"icon192_{uuid.uuid4().hex}.png"
    icon_512_name = f"icon512_{uuid.uuid4().hex}.png"

    written: list[Path] = []
    try:
        for img_obj, target_name in (
            (logo_image, logo_name),
            (icon_192_image, icon_192_name),
            (icon_512_image, icon_512_name),
        ):
            target_path = target_dir / target_name
            _atomic_save(img_obj, target_path, image_format="PNG", optimize=True)
            written.append(target_path)
    except BrokerStorefrontError:
        for path in written:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Failed to clean up partial storefront logo file", exc_info=True)
        raise
    except (OSError, ValueError) as exc:
        for path in written:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Failed to clean up partial storefront logo file", exc_info=True)
        raise _media_error(code="invalid_logo_image", detail=_INVALID_LOGO_DETAIL) from exc

    relative_dir = f"uploads/storefront/logos/{normalized_storefront_id}"
    return StorefrontLogoPaths(
        logo_file_path=f"{relative_dir}/{logo_name}",
        icon_192_file_path=f"{relative_dir}/{icon_192_name}",
        icon_512_file_path=f"{relative_dir}/{icon_512_name}",
    )

def save_storefront_receipt_image(
    storefront_id: int,
    customer_id: int,
    raw_bytes: bytes,
    *,
    upload_root: Path | None = None,
) -> StoredReceiptFile:
    """Validate, re-encode and persist a single chat receipt image."""

    if isinstance(storefront_id, bool) or not isinstance(storefront_id, int) or storefront_id <= 0:
        raise _media_error(code="invalid_receipt_image", detail=_INVALID_RECEIPT_DETAIL)
    if isinstance(customer_id, bool) or not isinstance(customer_id, int) or customer_id <= 0:
        raise _media_error(code="invalid_receipt_image", detail=_INVALID_RECEIPT_DETAIL)

    image, image_format = _load_raster(
        raw_bytes,
        max_bytes=MAX_RECEIPT_UPLOAD_BYTES,
        max_pixels=RECEIPT_MAX_PIXELS,
        min_dim=RECEIPT_MIN_DIM,
        max_dim=RECEIPT_MAX_DIM,
        detail=_INVALID_RECEIPT_DETAIL,
        error_code="invalid_receipt_image",
    )

    transposed = ImageOps.exif_transpose(image)
    has_alpha = transposed.mode in ("RGBA", "LA", "PA") or "transparency" in transposed.info
    keep_alpha = image_format == "PNG" and has_alpha

    file_id = uuid.uuid4().hex
    root = _resolve_upload_root(upload_root)
    target_dir = root / "storefront" / "receipts" / str(int(storefront_id)) / str(int(customer_id))

    if keep_alpha:
        output_image = _fresh_rgba(transposed)
        extension = "png"
        mime_type = "image/png"
    else:
        output_image = _fresh_rgb(transposed)
        extension = "jpg"
        mime_type = "image/jpeg"

    target = target_dir / f"{file_id}.{extension}"
    try:
        if keep_alpha:
            _atomic_save(output_image, target, image_format="PNG", optimize=True)
        else:
            _atomic_save(
                output_image,
                target,
                image_format="JPEG",
                quality=_RECEIPT_JPEG_QUALITY,
                optimize=True,
            )
    except (OSError, ValueError) as exc:
        raise _media_error(code="invalid_receipt_image", detail=_INVALID_RECEIPT_DETAIL) from exc

    size_bytes = int(target.stat().st_size)
    relative_path = (
        f"uploads/storefront/receipts/{int(storefront_id)}/{int(customer_id)}/{file_id}.{extension}"
    )
    return StoredReceiptFile(
        file_id=file_id,
        file_path=relative_path,
        mime_type=mime_type,
        size_bytes=size_bytes,
    )


def _validate_expected_subdir(expected_subdir: str) -> str:
    if not isinstance(expected_subdir, str) or not expected_subdir:
        raise _media_error(code="storefront_file_not_found", detail=_FILE_NOT_FOUND_DETAIL, status_code=404)
    if "/" in expected_subdir or "\\" in expected_subdir or expected_subdir in (".", ".."):
        raise _media_error(code="storefront_file_not_found", detail=_FILE_NOT_FOUND_DETAIL, status_code=404)
    return expected_subdir


def _split_safe_relative_path(stored_path: object) -> tuple[list[str], bool]:
    """Return (relative parts, had_uploads_prefix) or raise 404."""

    if not isinstance(stored_path, str):
        raise _media_error(code="storefront_file_not_found", detail=_FILE_NOT_FOUND_DETAIL, status_code=404)
    raw = stored_path.strip()
    if not raw:
        raise _media_error(code="storefront_file_not_found", detail=_FILE_NOT_FOUND_DETAIL, status_code=404)
    if "\x00" in raw or "\\" in raw:
        raise _media_error(code="storefront_file_not_found", detail=_FILE_NOT_FOUND_DETAIL, status_code=404)
    if ".." in raw:
        raise _media_error(code="storefront_file_not_found", detail=_FILE_NOT_FOUND_DETAIL, status_code=404)
    if _WINDOWS_DRIVE_PATTERN.match(raw):
        raise _media_error(code="storefront_file_not_found", detail=_FILE_NOT_FOUND_DETAIL, status_code=404)
    if raw.startswith("/") or raw.startswith("~"):
        raise _media_error(code="storefront_file_not_found", detail=_FILE_NOT_FOUND_DETAIL, status_code=404)

    pure = PurePosixPath(raw)
    parts = [part for part in pure.parts if part not in ("", ".")]
    if not parts or any(part in ("..", ".") for part in parts):
        raise _media_error(code="storefront_file_not_found", detail=_FILE_NOT_FOUND_DETAIL, status_code=404)

    had_uploads_prefix = False
    if parts[0] == "uploads":
        had_uploads_prefix = True
        parts = parts[1:]
    if not parts:
        raise _media_error(code="storefront_file_not_found", detail=_FILE_NOT_FOUND_DETAIL, status_code=404)
    return parts, had_uploads_prefix


def _has_symlink_component(base: Path, parts: list[str]) -> bool:
    probe = base
    for part in parts:
        probe = probe / part
        try:
            stat_result = probe.lstat()
        except OSError:
            return False
        if stat_module.S_ISLNK(stat_result.st_mode):
            return True
    return False


def resolve_contained_storefront_file(
    stored_path: str | None,
    *,
    expected_subdir: str,
    upload_root: Path | None = None,
) -> Path:
    """Resolve a stored path only when it stays inside the expected upload subtree."""

    subdir = _validate_expected_subdir(expected_subdir)
    parts, _had_uploads_prefix = _split_safe_relative_path(stored_path)

    root = _resolve_upload_root(upload_root).resolve()
    candidate = root.joinpath(*parts)

    if _has_symlink_component(root, parts):
        raise _media_error(code="storefront_file_not_found", detail=_FILE_NOT_FOUND_DETAIL, status_code=404)

    try:
        resolved_candidate = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise _media_error(code="storefront_file_not_found", detail=_FILE_NOT_FOUND_DETAIL, status_code=404) from exc
    if not resolved_candidate.is_relative_to(root):
        raise _media_error(code="storefront_file_not_found", detail=_FILE_NOT_FOUND_DETAIL, status_code=404)

    allowed_root = (root / "storefront" / subdir).resolve()
    if not resolved_candidate.is_relative_to(allowed_root):
        raise _media_error(code="storefront_file_not_found", detail=_FILE_NOT_FOUND_DETAIL, status_code=404)
    if not resolved_candidate.is_file():
        raise _media_error(code="storefront_file_not_found", detail=_FILE_NOT_FOUND_DETAIL, status_code=404)
    return resolved_candidate


def safe_remove_storefront_file(
    stored_path: str | None,
    *,
    expected_subdir: str,
    upload_root: Path | None = None,
) -> None:
    """Best-effort removal that silently ignores anything outside the upload root."""

    if not stored_path:
        return
    try:
        resolved = resolve_contained_storefront_file(
            stored_path,
            expected_subdir=expected_subdir,
            upload_root=upload_root,
        )
    except BrokerStorefrontError:
        logger.warning(
            "Refusing to remove storefront file outside the allowed upload subtree",
            extra={"event": "broker_storefront.media.remove_rejected"},
        )
        return
    try:
        resolved.unlink()
    except FileNotFoundError:
        return
    except OSError:
        logger.warning(
            "Failed to remove storefront media file",
            extra={"event": "broker_storefront.media.remove_failed"},
            exc_info=True,
        )
