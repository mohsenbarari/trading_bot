"""Stdlib-only fail-closed Unix-socket HTTP client for the ShieldTrade bridge.

The bridge runs on a local Unix domain socket and speaks minimal JSON-over-HTTP.
Every transport/configuration/parse failure is treated as a denied decision so
authoritative trade paths can never accidentally execute without confirmation.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

from core.config import settings


logger = logging.getLogger(__name__)
BRIDGE_TIMEOUT_SECONDS = 2.5


@dataclass(frozen=True)
class BridgeDecision:
    allowed: bool
    reason: str = ""
    reply_message_id: int | None = None
    remaining_quantity: int | None = None


class _BridgeClientError(RuntimeError):
    pass


def is_bridged_offer(offer: Any) -> bool:
    return (
        getattr(offer, "external_source", None) == "shieldtrade_group"
        and bool(getattr(offer, "external_source_key", None))
    )


def has_auto_floating_lots(offer: Any) -> bool:
    """True for bridged group offers AND native offers with automatic floating lots.

    Unlike ``is_bridged_offer()``, this MUST NOT trigger ShieldTrade HTTP calls;
    it only governs floating re-lotting and partial-lot owner approval.
    """
    return bool(is_bridged_offer(offer) or getattr(offer, "auto_floating_lots", False))


def _positive_int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed > 0 else None


async def _read_http_response(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    raw_headers = await reader.readuntil(b"\r\n\r\n")
    header_text = raw_headers.decode("iso-8859-1")
    lines = header_text.split("\r\n")
    if not lines or not lines[0]:
        raise _BridgeClientError("bridge_invalid_http_response")
    parts = lines[0].split(" ", 2)
    if len(parts) < 2:
        raise _BridgeClientError("bridge_invalid_http_status")
    try:
        status_code = int(parts[1])
    except ValueError as exc:
        raise _BridgeClientError("bridge_invalid_http_status") from exc

    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line or ":" not in line:
            continue
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()

    transfer_encoding = headers.get("transfer-encoding", "").lower()
    if "chunked" in transfer_encoding:
        chunks: list[bytes] = []
        while True:
            size_line = await reader.readuntil(b"\r\n")
            try:
                chunk_size = int(size_line.strip().split(b";", 1)[0], 16)
            except ValueError as exc:
                raise _BridgeClientError("bridge_invalid_chunked_response") from exc
            if chunk_size <= 0:
                try:
                    await reader.readuntil(b"\r\n")
                except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                    pass
                break
            chunk = await reader.readexactly(chunk_size)
            chunks.append(chunk)
            await reader.readexactly(2)
        return status_code, b"".join(chunks)

    content_length = headers.get("content-length")
    if content_length is not None:
        try:
            length = int(content_length)
        except ValueError as exc:
            raise _BridgeClientError("bridge_invalid_content_length") from exc
        body = await reader.readexactly(max(0, length)) if length > 0 else b""
        return status_code, body

    body = await reader.read()
    return status_code, body


async def _post_json(
    path: str,
    payload: dict[str, Any],
    *,
    socket_path: str,
    token: str,
) -> tuple[int, dict[str, Any]]:
    body = json.dumps(
        payload,
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("utf-8")
    request = (
        f"POST {path} HTTP/1.1\r\n"
        f"Host: localhost\r\n"
        f"Authorization: Bearer {token}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n"
        "\r\n"
    ).encode("ascii") + body

    reader, writer = await asyncio.open_unix_connection(socket_path)
    try:
        writer.write(request)
        await writer.drain()
        status_code, raw_body = await _read_http_response(reader)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass

    if not raw_body.strip():
        return status_code, {}
    try:
        decoded = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _BridgeClientError("bridge_invalid_json_response") from exc
    if not isinstance(decoded, dict):
        raise _BridgeClientError("bridge_invalid_json_response")
    return status_code, decoded


async def _request_json(
    path: str,
    payload: dict[str, Any],
    *,
    socket_path: str | None,
    token: str | None,
) -> tuple[int, dict[str, Any]]:
    effective_socket = (
        socket_path
        if socket_path is not None
        else str(getattr(settings, "shieldtrade_bridge_socket_path", "") or "")
    )
    if not effective_socket:
        raise _BridgeClientError("bridge_socket_path_missing")
    effective_token = (
        token
        if token is not None
        else str(getattr(settings, "shieldtrade_bridge_token", "") or "")
    )
    if not effective_token:
        raise _BridgeClientError("bridge_token_missing")
    return await asyncio.wait_for(
        _post_json(
            path,
            payload,
            socket_path=effective_socket,
            token=effective_token,
        ),
        timeout=BRIDGE_TIMEOUT_SECONDS,
    )


def _failure_reason(exc: BaseException) -> str:
    if isinstance(exc, _BridgeClientError):
        return str(exc) or "bridge_error"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "bridge_timeout"
    if isinstance(exc, FileNotFoundError):
        return "bridge_socket_missing"
    if isinstance(exc, ConnectionRefusedError):
        return "bridge_connection_refused"
    if isinstance(exc, OSError):
        return "bridge_unavailable"
    return "bridge_error"


def _decision_from_response(status_code: int, payload: dict[str, Any]) -> BridgeDecision:
    if not 200 <= int(status_code) < 300:
        reason = (
            payload.get("reason")
            or payload.get("detail")
            or f"bridge_http_{int(status_code)}"
        )
        return BridgeDecision(allowed=False, reason=str(reason))
    allowed = payload.get("allowed") is True
    reason = payload.get("reason") or ("" if allowed else "bridge_denied")
    raw_rem = payload.get("remaining_quantity")
    remaining_quantity = (
        int(raw_rem)
        if isinstance(raw_rem, int) and not isinstance(raw_rem, bool) and raw_rem >= 0
        else None
    )
    return BridgeDecision(
        allowed=allowed,
        reason=str(reason),
        reply_message_id=_positive_int_or_none(payload.get("reply_message_id")),
        remaining_quantity=remaining_quantity,
    )


async def check_offer_available(
    external_source_key: str,
    *,
    requested_quantity: int | None = None,
    socket_path: str | None = None,
    token: str | None = None,
) -> BridgeDecision:
    key = str(external_source_key or "").strip()
    if not key:
        return BridgeDecision(allowed=False, reason="external_source_key_missing")
    body: dict[str, Any] = {"external_source_key": key}
    req_qty = _positive_int_or_none(requested_quantity)
    if req_qty is not None:
        body["requested_quantity"] = req_qty
    try:
        status_code, payload = await _request_json(
            "/v1/check",
            body,
            socket_path=socket_path,
            token=token,
        )
    except Exception as exc:
        return BridgeDecision(allowed=False, reason=_failure_reason(exc))
    return _decision_from_response(status_code, payload)


async def reserve_and_mark_traded(
    external_source_key: str,
    *,
    trade_idempotency_key: str | None,
    buyer_user_id: int,
    quantity: int | None = None,
    socket_path: str | None = None,
    token: str | None = None,
) -> BridgeDecision:
    key = str(external_source_key or "").strip()
    if not key:
        return BridgeDecision(allowed=False, reason="external_source_key_missing")
    body: dict[str, Any] = {
        "external_source_key": key,
        "trade_idempotency_key": trade_idempotency_key,
        "buyer_user_id": int(buyer_user_id),
    }
    req_qty = _positive_int_or_none(quantity)
    if req_qty is not None:
        body["quantity"] = req_qty
    try:
        status_code, payload = await _request_json(
            "/v1/reserve-and-mark",
            body,
            socket_path=socket_path,
            token=token,
        )
    except Exception as exc:
        return BridgeDecision(allowed=False, reason=_failure_reason(exc))
    return _decision_from_response(status_code, payload)


async def release_on_commit_failure(
    external_source_key: str,
    *,
    reply_message_id: int | None,
    quantity: int | None = None,
    socket_path: str | None = None,
    token: str | None = None,
) -> bool:
    key = str(external_source_key or "").strip()
    if not key:
        return False
    body: dict[str, Any] = {
        "external_source_key": key,
        "reply_message_id": reply_message_id,
    }
    req_qty = _positive_int_or_none(quantity)
    if req_qty is not None:
        body["quantity"] = req_qty
    try:
        status_code, payload = await _request_json(
            "/v1/release-on-failure",
            body,
            socket_path=socket_path,
            token=token,
        )
    except Exception as exc:
        logger.warning(
            "ShieldTrade bridge release-on-failure failed closed",
            extra={
                "event": "shieldtrade_bridge.release_failed",
                "reason": _failure_reason(exc),
            },
        )
        return False
    if not 200 <= int(status_code) < 300:
        return False
    if "released" in payload:
        return payload.get("released") is True
    if "ok" in payload:
        return payload.get("ok") is True
    if "allowed" in payload:
        return payload.get("allowed") is True
    return True
