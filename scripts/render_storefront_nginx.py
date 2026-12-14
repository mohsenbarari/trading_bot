#!/usr/bin/env python3
"""Render the storefront Nginx vhost templates and the SNI ``stream`` map.

Every placeholder value is validated with a strict allow-list so an operator
mistake (semicolon, brace, quote, newline, variable) can never inject extra
Nginx directives into the rendered vhost.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_DIR = REPO_ROOT / "deploy" / "production"
TEMPLATES = {
    "finland": TEMPLATE_DIR / "nginx-storefront-finland.conf.template",
    "iran": TEMPLATE_DIR / "nginx-storefront-iran-https.conf.template",
}
DEFAULT_DOMAIN = "talahub.net"
DEFAULT_ROOT = "/srv/trading-bot/app/storefront_dist"
DEFAULT_SSL_DIR = "/etc/letsencrypt/live/talahub.net"
DEFAULT_UPSTREAM = "trading_bot_api"
SNI_BACKEND = "127.0.0.1:8443"

_DOMAIN_RE = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")
_PATH_RE = re.compile(r"^/[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")
_UPSTREAM_RE = re.compile(r"^[A-Za-z0-9_]+$")


class RenderError(ValueError):
    """Raised when an operator-supplied placeholder value is unsafe."""


def validate_domain(value: str) -> str:
    text = value if isinstance(value, str) else ""
    if any(char.isspace() for char in text) or not _DOMAIN_RE.match(text):
        raise RenderError("invalid --domain value")
    return text


def validate_path(option: str, value: str) -> str:
    text = value if isinstance(value, str) else ""
    if any(char.isspace() for char in text) or any(
        ord(char) < 0x20 or ord(char) == 0x7F for char in text
    ):
        raise RenderError(f"invalid {option} value")
    while len(text) > 1 and text.endswith("/"):
        text = text[:-1]
    if not _PATH_RE.match(text):
        raise RenderError(f"invalid {option} value")
    return text


def validate_upstream(value: str) -> str:
    text = value if isinstance(value, str) else ""
    if any(char.isspace() for char in text) or not _UPSTREAM_RE.match(text):
        raise RenderError("invalid --upstream value")
    return text


def render_config(
    mode: str,
    *,
    domain: str = DEFAULT_DOMAIN,
    root: str = DEFAULT_ROOT,
    ssl_dir: str = DEFAULT_SSL_DIR,
    upstream: str = DEFAULT_UPSTREAM,
) -> str:
    """Return the fully rendered vhost for ``mode``."""
    if mode not in TEMPLATES:
        raise RenderError("unsupported --mode value")
    domain = validate_domain(domain)
    root = validate_path("--root", root)
    ssl_dir = validate_path("--ssl-dir", ssl_dir)
    upstream = validate_upstream(upstream)
    template_path = TEMPLATES[mode]
    try:
        template = template_path.read_text(encoding="utf-8")
    except OSError:
        raise RenderError("storefront Nginx template is missing") from None
    rendered = (
        template.replace("__STOREFRONT_DOMAIN__", domain)
        .replace("__STOREFRONT_ROOT__", root)
        .replace("__SSL_CERT_DIR__", ssl_dir)
        .replace("__UPSTREAM_NAME__", upstream)
    )
    if "__STOREFRONT_" in rendered or "__SSL_CERT_DIR__" in rendered or "__UPSTREAM_NAME__" in rendered:
        raise RenderError("storefront Nginx template has unresolved placeholders")
    return rendered


def sni_snippet(domain: str = DEFAULT_DOMAIN) -> str:
    """Return the Nginx ``stream`` map that routes storefront SNI to the mux."""
    validated = validate_domain(domain)
    escaped = re.escape(validated)
    lines = [
        "map $ssl_preread_server_name $storefront_tls_backend {",
        '    default "";',
        f"    {validated} {SNI_BACKEND};",
        f"    ~*^[a-z0-9-]+\\.{escaped}$ {SNI_BACKEND};",
        "}",
        "",
    ]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="render_storefront_nginx.py",
        description="Render the storefront Nginx vhost templates safely.",
    )
    parser.add_argument("--mode", choices=sorted(TEMPLATES), default=None)
    parser.add_argument("--domain", default=DEFAULT_DOMAIN)
    parser.add_argument("--root", default=DEFAULT_ROOT)
    parser.add_argument("--ssl-dir", default=DEFAULT_SSL_DIR)
    parser.add_argument("--upstream", default=DEFAULT_UPSTREAM)
    parser.add_argument("--output", default=None)
    parser.add_argument(
        "--print-sni-snippet",
        action="store_true",
        help="Print only the Nginx stream map snippet for the domain.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.print_sni_snippet and not args.mode:
        print(
            "render_storefront_nginx: --mode is required unless --print-sni-snippet is used",
            file=sys.stderr,
        )
        return 2
    try:
        if args.print_sni_snippet:
            sys.stdout.write(sni_snippet(args.domain))
            return 0
        rendered = render_config(
            args.mode,
            domain=args.domain,
            root=args.root,
            ssl_dir=args.ssl_dir,
            upstream=args.upstream,
        )
        if args.output:
            try:
                Path(args.output).write_text(rendered, encoding="utf-8")
            except OSError as exc:
                print(
                    f"render_storefront_nginx: unable to write output file: {exc.strerror or exc}",
                    file=sys.stderr,
                )
                return 1
            print(f"rendered {args.mode} storefront vhost", file=sys.stderr)
            return 0
        sys.stdout.write(rendered)
        return 0
    except RenderError as exc:
        print(f"render_storefront_nginx: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

