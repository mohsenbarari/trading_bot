"""Fail-closed write fences for standby and emergency cutover modes."""
from __future__ import annotations

from typing import Optional

from core.config import settings

WEB_WRITE_FENCED_CODE = "WEB_WRITE_FENCED"
TRADING_WRITE_FENCED_CODE = "TRADING_WRITE_FENCED"

WEB_WRITE_FENCED_DETAIL = (
    "درگاه وب در حال حاضر در حالت آماده‌باش (فقط‌خواندنی) است."
)
TRADING_WRITE_FENCED_DETAIL = (
    "بازار موقتاً روی درگاه اضطراری فعال است و ثبت یا تغییر لفظ و معامله در این درگاه بسته شده است."
)

_SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_TRADING_API_PREFIXES = ("/api/offers", "/api/trades")


def is_web_write_fenced(settings_obj=None) -> bool:
    cfg = settings if settings_obj is None else settings_obj
    return getattr(cfg, "web_write_fenced", False) is True


def is_trading_write_fenced(settings_obj=None) -> bool:
    cfg = settings if settings_obj is None else settings_obj
    return getattr(cfg, "trading_write_fenced", False) is True


def _matches_prefix(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(f"{prefix}/")


def evaluate_http_write_fence(
    *,
    method: str,
    path: str,
    settings_obj=None,
) -> Optional[tuple[str, str]]:
    """Return ``(error_code, detail)`` when an HTTP request must be fenced."""
    normalized_method = str(method or "").strip().upper()
    if normalized_method in _SAFE_HTTP_METHODS:
        return None

    normalized_path = str(path or "").strip()
    if not normalized_path.startswith("/api/"):
        return None

    if is_web_write_fenced(settings_obj):
        return WEB_WRITE_FENCED_CODE, WEB_WRITE_FENCED_DETAIL

    if is_trading_write_fenced(settings_obj) and any(
        _matches_prefix(normalized_path, prefix) for prefix in _TRADING_API_PREFIXES
    ):
        return TRADING_WRITE_FENCED_CODE, TRADING_WRITE_FENCED_DETAIL

    return None
