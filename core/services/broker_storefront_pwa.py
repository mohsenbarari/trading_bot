"""Dynamic PWA manifest, HTML shell rendering and Host-based storefront serving."""

from __future__ import annotations

import html
import json
from pathlib import Path, PureWindowsPath
import re

from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response

from core.frontend_static import (
    BLOCKED_FRONTEND_PROBE_PATHS,
    _contained_frontend_path,
)
from core.services.broker_storefront_auth import (
    StorefrontHostKind,
    classify_storefront_host,
    resolve_storefront_for_host,
)
from core.services.broker_storefront_schedule import (
    build_settlement_calendar,
    evaluate_storefront_trading_status,
    resolve_customer_messages,
)
from core.services.broker_storefront_service import (
    DEFAULT_BRAND_PRIMARY_COLOR,
    BrokerStorefrontError,
    _configured_base_domain,
    normalize_and_validate_hex_color,
)
from models.broker_storefront import BrokerStorefront


STOREFRONT_MANIFEST_PATH = "manifest.webmanifest"
STOREFRONT_SW_PATH = "sw.js"
STOREFRONT_SW_HEADERS = {
    "Cache-Control": "no-cache, must-revalidate",
    "Service-Worker-Allowed": "/",
    "Referrer-Policy": "no-referrer",
}
STOREFRONT_DOCUMENT_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate",
    "Referrer-Policy": "no-referrer",
}
STOREFRONT_MANIFEST_HEADERS = {"Cache-Control": "no-cache, must-revalidate"}
STOREFRONT_STATIC_HEADERS = {"Referrer-Policy": "no-referrer"}


def _safe_color(storefront: BrokerStorefront) -> str:
    try:
        return normalize_and_validate_hex_color(
            getattr(storefront, "primary_color", None)
        )
    except BrokerStorefrontError:
        return DEFAULT_BRAND_PRIMARY_COLOR


def _version_id(storefront: BrokerStorefront) -> int:
    try:
        return max(1, int(getattr(storefront, "version_id", 1) or 1))
    except (TypeError, ValueError):
        return 1


def _icon_entry(
    storefront: BrokerStorefront,
    *,
    field_name: str,
    size: int,
    fallback: str,
    purpose: str = "any",
) -> dict:
    if getattr(storefront, field_name, None):
        src = f"/api/storefront/public/icon-{size}.png?v={_version_id(storefront)}"
    else:
        src = fallback
    return {
        "src": src,
        "sizes": f"{size}x{size}",
        "type": "image/png",
        "purpose": purpose,
    }


def build_storefront_manifest(storefront: BrokerStorefront) -> dict:
    """Return the Web App Manifest for one storefront."""

    brand_name = str(getattr(storefront, "brand_name", "") or "")
    welcome_note = str(getattr(storefront, "welcome_note", "") or "")
    return {
        "id": "/",
        "name": brand_name,
        "short_name": brand_name[:24],
        "lang": "fa",
        "dir": "rtl",
        "description": welcome_note or f"وب‌اپ اختصاصی {brand_name}",
        "theme_color": _safe_color(storefront),
        "background_color": "#FCF9F4",
        "display": "standalone",
        "display_override": ["standalone", "minimal-ui"],
        "prefer_related_applications": False,
        "launch_handler": {"client_mode": ["focus-existing", "auto"]},
        "start_url": "/",
        "scope": "/",
        "orientation": "portrait",
        "icons": [
            _icon_entry(
                storefront,
                field_name="icon_192_file_path",
                size=192,
                fallback="/pwa-192x192.png",
                purpose="any",
            ),
            _icon_entry(
                storefront,
                field_name="icon_512_file_path",
                size=512,
                fallback="/pwa-512x512.png",
                purpose="any",
            ),
            _icon_entry(
                storefront,
                field_name="icon_192_file_path",
                size=192,
                fallback="/pwa-192x192.png",
                purpose="maskable",
            ),
            _icon_entry(
                storefront,
                field_name="icon_512_file_path",
                size=512,
                fallback="/pwa-512x512.png",
                purpose="maskable",
            ),
        ],
    }


# ------------------------------------------------------------ HTML rendering


def _builtin_shell(brand_name: str) -> str:
    safe_brand = html.escape(brand_name, quote=True)
    return (
        "<!doctype html>\n"
        '<html lang="fa" dir="rtl">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{safe_brand}</title>\n"
        "</head>\n"
        '<body><div id="app"></div></body>\n'
        "</html>"
    )


def _apply_meta(document: str, name: str, content: str) -> tuple[str, str | None]:
    pattern = re.compile(
        r"<meta\s+name=[\"']" + re.escape(name) + r"[\"'][^>]*>",
        re.IGNORECASE,
    )
    replacement = f'<meta name="{name}" content="{content}">'
    if pattern.search(document):
        return pattern.sub(lambda _match: replacement, document, count=1), None
    return document, replacement


def _apply_link(document: str, rel: str, href: str) -> tuple[str, str | None]:
    pattern = re.compile(
        r"<link\s+[^>]*\brel=[\"']" + re.escape(rel) + r"[\"'][^>]*>",
        re.IGNORECASE,
    )
    replacement = f'<link rel="{rel}" href="{href}">'
    if pattern.search(document):
        return pattern.sub(lambda _match: replacement, document, count=1), None
    return document, replacement


def _append_to_head(document: str, snippet: str) -> str:
    if not snippet:
        return document
    head_close = re.search(r"</head\s*>", document, re.IGNORECASE)
    if head_close is not None:
        return (
            document[: head_close.start()]
            + snippet
            + "\n"
            + document[head_close.start():]
        )
    head_open = re.search(r"<head\b[^>]*>", document, re.IGNORECASE)
    if head_open is not None:
        return document[: head_open.end()] + "\n" + snippet + document[head_open.end():]
    html_open = re.search(r"<html\b[^>]*>", document, re.IGNORECASE)
    if html_open is not None:
        return (
            document[: html_open.end()]
            + "\n<head>"
            + snippet
            + "</head>"
            + document[html_open.end():]
        )
    return f"<head>{snippet}</head>" + document


def _bootstrap_payload(storefront: BrokerStorefront) -> dict:
    try:
        base_domain = _configured_base_domain()
    except ValueError:
        base_domain = "talahub.net"
    subdomain = str(getattr(storefront, "subdomain", "") or "")
    version_id = _version_id(storefront)
    has_logo = bool(getattr(storefront, "logo_file_path", None))
    has_icon_192 = bool(getattr(storefront, "icon_192_file_path", None))
    has_icon_512 = bool(getattr(storefront, "icon_512_file_path", None))
    trading_status = evaluate_storefront_trading_status(storefront)
    settlement_calendar = build_settlement_calendar(storefront)
    messages = resolve_customer_messages(storefront)
    return {
        "storefront": {
            "id": int(getattr(storefront, "id", 0) or 0),
            "subdomain": subdomain,
            "brand_name": str(getattr(storefront, "brand_name", "") or ""),
            "primary_color": _safe_color(storefront),
            "welcome_note": getattr(storefront, "welcome_note", None),
            "contact_phone": getattr(storefront, "contact_phone", None),
            "contact_address": getattr(storefront, "contact_address", None),
            "is_trading_open": trading_status["is_open"],
            "trading_status": trading_status,
            "settlement_calendar": settlement_calendar,
            "market_header_message": messages["market_header_message"],
            "entry_notice": messages["entry_notice"],
            "order_approval_mode": str(
                getattr(
                    getattr(storefront, "order_approval_mode", ""),
                    "value",
                    getattr(storefront, "order_approval_mode", ""),
                )
            ),
            "order_timeout_seconds": int(
                getattr(storefront, "order_timeout_seconds", 60) or 60
            ),
            "version_id": version_id,
            "has_logo": has_logo,
            "logo_url": f"/api/storefront/public/logo?v={version_id}" if has_logo else None,
            "icon_192_url": (
                f"/api/storefront/public/icon-192.png?v={version_id}"
                if has_icon_192
                else None
            ),
            "icon_512_url": (
                f"/api/storefront/public/icon-512.png?v={version_id}"
                if has_icon_512
                else None
            ),
        },
        "base_url": f"https://{subdomain}.{base_domain}" if subdomain else "",
    }


def render_storefront_html_shell(
    template_html: str, storefront: BrokerStorefront
) -> str:
    """Personalize the SPA shell with escaped tenant branding + PWA metadata."""

    brand_name = html.escape(
        str(getattr(storefront, "brand_name", "") or ""), quote=True
    )
    welcome_note = html.escape(
        str(getattr(storefront, "welcome_note", "") or ""), quote=True
    )
    contact_phone = html.escape(
        str(getattr(storefront, "contact_phone", "") or ""), quote=True
    )
    color = _safe_color(storefront)

    document = (
        template_html
        if isinstance(template_html, str) and template_html.strip()
        else _builtin_shell(brand_name)
    )

    document = re.sub(
        r"<title\b[^>]*>.*?</title>",
        lambda _match: f"<title>{brand_name}</title>",
        document,
        count=1,
        flags=re.DOTALL | re.IGNORECASE,
    )

    staged: list[str] = []
    meta_entries: list[tuple[str, str]] = [
        ("theme-color", color),
        ("apple-mobile-web-app-title", brand_name),
        ("application-name", brand_name),
    ]
    if welcome_note:
        meta_entries.append(("description", welcome_note))
    if contact_phone:
        meta_entries.append(("storefront-contact-phone", contact_phone))

    for name, content in meta_entries:
        document, pending = _apply_meta(document, name, content)
        if pending:
            staged.append(pending)

    version_id = _version_id(storefront)
    has_custom_icon_192 = bool(getattr(storefront, "icon_192_file_path", None))
    icon_192_href = (
        f"/api/storefront/public/icon-192.png?v={version_id}"
        if has_custom_icon_192
        else "/pwa-192x192.png"
    )
    links: list[tuple[str, str]] = [
        ("manifest", "/manifest.webmanifest"),
        ("apple-touch-icon", icon_192_href),
    ]
    if has_custom_icon_192:
        links.append(("icon", icon_192_href))
    for rel, href in links:
        document, pending_link = _apply_link(document, rel, href)
        if pending_link:
            staged.append(pending_link)

    safe_json = json.dumps(
        _bootstrap_payload(storefront), ensure_ascii=False
    ).replace("</", "<\\/")
    bootstrap_script = (
        '<script id="storefront-bootstrap" type="application/json">'
        + safe_json
        + "</script>"
    )
    bootstrap_pattern = re.compile(
        r"<script\b[^>]*\bid=[\"']storefront-bootstrap[\"'][^>]*>.*?</script>",
        re.DOTALL | re.IGNORECASE,
    )
    if bootstrap_pattern.search(document):
        document = bootstrap_pattern.sub(
            lambda _match: bootstrap_script, document, count=1
        )
    else:
        staged.append(bootstrap_script)

    return _append_to_head(document, "\n".join(staged))


_STATUS_PAGE_STYLE = (
    "*{box-sizing:border-box}"
    "html,body{margin:0;padding:0}"
    "body{font-family:'Vazirmatn','Segoe UI',Tahoma,sans-serif;background:#FCF9F4;"
    "color:#1F1B16;min-height:100vh;display:flex;align-items:center;"
    "justify-content:center;padding:24px;line-height:1.9}"
    "main.sf-card{background:#FFFFFF;border:1px solid #E5DDD0;border-radius:24px;"
    "box-shadow:0 12px 32px rgba(31,27,22,.08);max-width:26rem;width:100%;"
    "padding:32px 24px;text-align:center}"
    ".sf-emblem{width:64px;height:64px;margin:0 auto 18px;display:block}"
    "h1{font-size:1.25rem;font-weight:700;margin:0 0 10px;color:#1F1B16}"
    "p{margin:0;color:#6C6255;font-size:.95rem}"
    "p+p{margin-top:10px}"
    ".muted{color:#8C5A00;font-weight:500;word-break:break-all;"
    "background:#F4EFE6;border-radius:12px;padding:8px 12px;display:inline-block;"
    "margin-top:16px;font-size:.9rem}"
    "@media (max-width:420px){body{padding:16px}"
    "main.sf-card{padding:24px 18px;border-radius:20px}}"
)


def _status_document(
    *,
    title: str,
    heading: str,
    paragraphs: list[str],
    accent_line: str | None,
    icon_svg: str,
) -> str:
    body_parts = [f"<h1>{heading}</h1>"]
    body_parts.extend(f"<p>{paragraph}</p>" for paragraph in paragraphs)
    if accent_line:
        body_parts.append(f'<p class="muted">{accent_line}</p>')
    return (
        "<!doctype html>\n"
        '<html lang="fa" dir="rtl">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1.0">\n'
        f"<title>{title}</title>\n"
        "<style>" + _STATUS_PAGE_STYLE + "</style>\n"
        "</head>\n"
        '<body><main class="sf-card">'
        + icon_svg
        + "".join(body_parts)
        + "</main></body>\n"
        "</html>"
    )


_NOT_FOUND_ICON = (
    '<svg class="sf-emblem" viewBox="0 0 64 64" fill="none" '
    'xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
    '<rect x="2" y="2" width="60" height="60" rx="18" fill="#F4EFE6"/>'
    '<circle cx="32" cy="32" r="15" stroke="#8C5A00" stroke-width="3"/>'
    '<path d="M32 24v9" stroke="#8C5A00" stroke-width="3" '
    'stroke-linecap="round"/>'
    '<circle cx="32" cy="40" r="1.8" fill="#8C5A00"/>'
    "</svg>"
)

_SUSPENDED_ICON = (
    '<svg class="sf-emblem" viewBox="0 0 64 64" fill="none" '
    'xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
    '<rect x="2" y="2" width="60" height="60" rx="18" fill="#F4EFE6"/>'
    '<path d="M20 26h24v18a3 3 0 0 1-3 3H23a3 3 0 0 1-3-3V26Z" '
    'stroke="#8C5A00" stroke-width="3"/>'
    '<path d="M26 26v-4a6 6 0 0 1 12 0v4" stroke="#8C5A00" stroke-width="3"/>'
    "</svg>"
)

_APEX_ICON = (
    '<svg class="sf-emblem" viewBox="0 0 64 64" fill="none" '
    'xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
    '<rect x="2" y="2" width="60" height="60" rx="18" fill="#F4EFE6"/>'
    '<path d="M32 14 48 40H16L32 14Z" fill="#8C5A00" fill-opacity=".18" '
    'stroke="#8C5A00" stroke-width="3" stroke-linejoin="round"/>'
    '<path d="M20 47h24" stroke="#8C5A00" stroke-width="3" '
    'stroke-linecap="round"/>'
    "</svg>"
)


def render_storefront_not_found_html(subdomain: str | None = None) -> str:
    safe_subdomain = html.escape(str(subdomain or ""), quote=True)
    return _status_document(
        title="وب‌اپ یافت نشد",
        heading="وب‌اپ مورد نظر یافت نشد",
        paragraphs=["آدرسی که وارد کرده‌اید وجود ندارد یا حذف شده است."],
        accent_line=safe_subdomain or None,
        icon_svg=_NOT_FOUND_ICON,
    )


def render_storefront_suspended_html(brand_name: str | None = None) -> str:
    safe_brand = html.escape(str(brand_name or ""), quote=True)
    return _status_document(
        title="وب‌اپ موقتاً غیرفعال است",
        heading="وب‌اپ موقتاً غیرفعال است",
        paragraphs=[
            "این مجموعه در حال حاضر در دسترس نیست؛ لطفاً بعداً تلاش کنید."
        ],
        accent_line=safe_brand or None,
        icon_svg=_SUSPENDED_ICON,
    )


def render_storefront_apex_landing_html(base_domain: str) -> str:
    safe_domain = html.escape(str(base_domain or ""), quote=True)
    return _status_document(
        title="تالاهاب",
        heading="تالاهاب",
        paragraphs=[
            "وب‌اپ اختصاصی هر مجموعه را با نشانی زیرمجموعهٔ آن باز کنید."
        ],
        accent_line=safe_domain or None,
        icon_svg=_APEX_ICON,
    )


# ------------------------------------------------------- host-based serving


def _is_unsafe_path(clean_path: str) -> bool:
    return (
        "\x00" in clean_path
        or "\\" in clean_path
        or clean_path.startswith("/")
        or bool(PureWindowsPath(clean_path).drive)
        or any(part in {".", ".."} for part in clean_path.split("/"))
    )


def _is_blocked_probe_path(clean_path: str) -> bool:
    return (
        clean_path.startswith("api/")
        or clean_path in BLOCKED_FRONTEND_PROBE_PATHS
        or clean_path.startswith("docs/")
        or clean_path.startswith("redoc/")
    )


def _not_found_json() -> JSONResponse:
    return JSONResponse({"detail": "Not Found"}, status_code=404)


async def storefront_host_response(
    db,
    *,
    host: str | None,
    full_path: str,
    storefront_dist_dir: Path | None = None,
) -> Response | None:
    """Serve a storefront/apex host, or return None for the main application."""

    kind, subdomain = classify_storefront_host(host)
    if kind is StorefrontHostKind.NOT_STOREFRONT:
        # Critical: the main application owns every non-storefront host.
        return None

    clean_path = str(full_path or "").lstrip("/")
    if _is_blocked_probe_path(clean_path) or _is_unsafe_path(clean_path):
        return _not_found_json()

    if kind is StorefrontHostKind.APEX:
        return HTMLResponse(
            render_storefront_apex_landing_html(_configured_base_domain()),
            status_code=200,
        )

    resolution = await resolve_storefront_for_host(db, host)
    if resolution.kind is StorefrontHostKind.NOT_FOUND:
        return HTMLResponse(
            render_storefront_not_found_html(subdomain),
            status_code=404,
        )
    if resolution.kind is StorefrontHostKind.SUSPENDED:
        brand_name = getattr(resolution.storefront, "brand_name", None)
        return HTMLResponse(
            render_storefront_suspended_html(brand_name),
            status_code=503,
        )
    if resolution.kind is not StorefrontHostKind.ACTIVE or resolution.storefront is None:
        return _not_found_json()

    storefront = resolution.storefront
    if clean_path == STOREFRONT_MANIFEST_PATH:
        return JSONResponse(
            build_storefront_manifest(storefront),
            media_type="application/manifest+json",
            headers=STOREFRONT_MANIFEST_HEADERS,
        )

    template_html: str | None = None
    dist_dir = Path(storefront_dist_dir) if storefront_dist_dir is not None else None
    if dist_dir is not None:
        if clean_path == STOREFRONT_SW_PATH:
            sw_path = _contained_frontend_path(dist_dir, clean_path)
            if sw_path is not None:
                try:
                    if sw_path.is_file():
                        return FileResponse(
                            sw_path,
                            media_type="application/javascript",
                            headers=STOREFRONT_SW_HEADERS,
                        )
                except (OSError, ValueError):
                    pass
        if clean_path:
            file_path = _contained_frontend_path(dist_dir, clean_path)
            if file_path is not None:
                try:
                    if file_path.is_file():
                        return FileResponse(file_path, headers=STOREFRONT_STATIC_HEADERS)
                except (OSError, ValueError):
                    pass
            if clean_path.startswith("assets/") and clean_path.endswith(".js"):
                return Response(
                    status_code=410,
                    headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
                )
        index_path = _contained_frontend_path(dist_dir, "index.html")
        if index_path is not None:
            try:
                if index_path.is_file():
                    template_html = index_path.read_text(
                        encoding="utf-8", errors="replace"
                    )
            except (OSError, ValueError):
                template_html = None

    return HTMLResponse(
        render_storefront_html_shell(template_html or "", storefront),
        status_code=200,
        headers=STOREFRONT_DOCUMENT_HEADERS,
    )


__all__ = [
    "STOREFRONT_DOCUMENT_HEADERS",
    "STOREFRONT_MANIFEST_PATH",
    "STOREFRONT_SW_HEADERS",
    "STOREFRONT_SW_PATH",
    "build_storefront_manifest",
    "render_storefront_apex_landing_html",
    "render_storefront_html_shell",
    "render_storefront_not_found_html",
    "render_storefront_suspended_html",
    "storefront_host_response",
]
