"""桌面陪伴回环桥接 HTTP/1.1 有界帧编解码与参数校验工具（零三方依赖）。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from http import HTTPStatus
from typing import Any

from adapters.desktop.dto import sanitize_desktop_text

MAX_HEADER_BYTES: int = 16 * 1024
MAX_BODY_BYTES: int = 64 * 1024
HTTP_READ_TIMEOUT_SECONDS: float = 15.0
MAX_SQLITE_INT64: int = (1 << 63) - 1


class HttpRequestError(Exception):
    """受控 HTTP 请求错误，用于统一返回脱敏 JSON 错误响应。"""

    def __init__(self, status: HTTPStatus, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.message = sanitize_desktop_text(message or code, max_chars=240)


def strict_positive_int(raw: Any, *, field_name: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise HttpRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_parameter",
            f"{field_name} must be a positive integer",
        )
    if raw <= 0 or raw > MAX_SQLITE_INT64:
        raise HttpRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_parameter",
            f"{field_name} must be between 1 and {MAX_SQLITE_INT64}",
        )
    return raw


def parse_query_limit(
    query_pairs: Sequence[tuple[str, str]],
    *,
    default: int,
    max_value: int,
) -> int:
    limit = default
    for key, val in query_pairs:
        if key != "limit":
            continue
        cleaned = val.strip()
        if not cleaned or len(cleaned) > 4 or not cleaned.isascii() or not cleaned.isdigit():
            raise HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_limit",
                f"limit must be a positive integer between 1 and {max_value}",
            )
        try:
            parsed = int(cleaned)
        except ValueError as exc:
            raise HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_limit",
                f"limit must be a positive integer between 1 and {max_value}",
            ) from exc
        if parsed <= 0 or parsed > max_value:
            raise HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "invalid_limit",
                f"limit must be a positive integer between 1 and {max_value}",
            )
        limit = parsed
    return limit


def format_http_json_response(
    status: HTTPStatus,
    payload: Mapping[str, Any],
    *,
    extra_headers: Mapping[str, str] | None = None,
) -> bytes:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    lines = [
        f"HTTP/1.1 {status.value} {status.phrase}",
        "Content-Type: application/json; charset=utf-8",
        f"Content-Length: {len(body)}",
        "Cache-Control: no-store",
        "Connection: close",
    ]
    if extra_headers:
        for k, v in extra_headers.items():
            lines.append(f"{k}: {v}")
    header_blob = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
    return header_blob + body


async def read_http_head(reader: asyncio.StreamReader) -> bytes | None:
    """读取有界 HTTP 请求头（上限 16 KiB），返回包含末尾 `\r\n\r\n` 的原始字节。"""
    buf = bytearray()
    while True:
        remaining = (MAX_HEADER_BYTES + 4) - len(buf)
        if remaining <= 0:
            raise HttpRequestError(
                HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE,
                "headers_too_large",
                "request headers exceed 16 KiB limit",
            )
        try:
            chunk = await asyncio.wait_for(
                reader.read(min(4096, remaining)),
                timeout=HTTP_READ_TIMEOUT_SECONDS,
            )
        except TimeoutError as exc:
            raise HttpRequestError(
                HTTPStatus.REQUEST_TIMEOUT,
                "read_timeout",
                "request header read timed out",
            ) from exc
        if not chunk:
            return None if not buf else bytes(buf)
        buf.extend(chunk)
        sep_idx = buf.find(b"\r\n\r\n")
        if sep_idx != -1:
            if sep_idx > MAX_HEADER_BYTES:
                raise HttpRequestError(
                    HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE,
                    "headers_too_large",
                    "request headers exceed 16 KiB limit",
                )
            return bytes(buf)
        if len(buf) > MAX_HEADER_BYTES:
            raise HttpRequestError(
                HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE,
                "headers_too_large",
                "request headers exceed 16 KiB limit",
            )


def parse_http_head(raw_head: bytes) -> tuple[str, str, dict[str, str], bytes]:
    sep_idx = raw_head.find(b"\r\n\r\n")
    if sep_idx == -1:
        raise HttpRequestError(
            HTTPStatus.BAD_REQUEST,
            "malformed_http",
            "incomplete HTTP request headers",
        )
    head_bytes = raw_head[:sep_idx]
    leftover = raw_head[sep_idx + 4 :]
    try:
        head_text = head_bytes.decode("iso-8859-1")
    except UnicodeDecodeError as exc:
        raise HttpRequestError(
            HTTPStatus.BAD_REQUEST,
            "malformed_http",
            "invalid HTTP header encoding",
        ) from exc
    lines = head_text.split("\r\n")
    if not lines or not lines[0].strip():
        raise HttpRequestError(
            HTTPStatus.BAD_REQUEST,
            "malformed_http",
            "empty HTTP request line",
        )
    parts = lines[0].split(" ")
    if len(parts) != 3:
        raise HttpRequestError(
            HTTPStatus.BAD_REQUEST,
            "malformed_http",
            "malformed HTTP request line",
        )
    method, target, version = parts
    if not version.startswith("HTTP/1."):
        raise HttpRequestError(
            HTTPStatus.HTTP_VERSION_NOT_SUPPORTED,
            "unsupported_http_version",
            "only HTTP/1.x is supported",
        )
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            raise HttpRequestError(
                HTTPStatus.BAD_REQUEST,
                "malformed_header",
                "malformed HTTP header line",
            )
        key, val = line.split(":", 1)
        k_norm = key.strip().lower()
        v_norm = val.strip()
        if k_norm in headers:
            if k_norm == "authorization":
                raise HttpRequestError(
                    HTTPStatus.UNAUTHORIZED,
                    "unauthorized",
                    "duplicate Authorization header is forbidden",
                )
            headers[k_norm] = f"{headers[k_norm]}, {v_norm}"
        else:
            headers[k_norm] = v_norm
    return method.upper(), target, headers, leftover


async def read_http_body(
    reader: asyncio.StreamReader,
    headers: Mapping[str, str],
    leftover: bytes,
) -> bytes:
    if "transfer-encoding" in headers:
        raise HttpRequestError(
            HTTPStatus.BAD_REQUEST,
            "unsupported_transfer_encoding",
            "chunked transfer encoding is not supported",
        )
    raw_len = headers.get("content-length")
    if raw_len is None:
        if len(leftover) > MAX_BODY_BYTES:
            raise HttpRequestError(
                HTTPStatus.CONTENT_TOO_LARGE,
                "payload_too_large",
                "request body exceeds 64 KiB limit",
            )
        return leftover
    cleaned = raw_len.strip()
    if not cleaned or len(cleaned) > 10 or not cleaned.isascii() or not cleaned.isdigit():
        raise HttpRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_content_length",
            "invalid Content-Length header",
        )
    try:
        content_length = int(cleaned)
    except ValueError as exc:
        raise HttpRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_content_length",
            "invalid Content-Length header",
        ) from exc
    if content_length > MAX_BODY_BYTES:
        raise HttpRequestError(
            HTTPStatus.CONTENT_TOO_LARGE,
            "payload_too_large",
            "request body exceeds 64 KiB limit",
        )
    if len(leftover) >= content_length:
        return leftover[:content_length]
    need = content_length - len(leftover)
    try:
        rest = await asyncio.wait_for(
            reader.readexactly(need),
            timeout=HTTP_READ_TIMEOUT_SECONDS,
        )
    except (TimeoutError, asyncio.IncompleteReadError) as exc:
        raise HttpRequestError(
            HTTPStatus.BAD_REQUEST,
            "incomplete_body",
            "incomplete HTTP request body",
        ) from exc
    return leftover + rest


def parse_json_object(body: bytes, *, allow_empty: bool = False) -> dict[str, Any]:
    if not body or not body.strip():
        if allow_empty:
            return {}
        raise HttpRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_json",
            "request body must be a JSON object",
        )
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HttpRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_json",
            "malformed JSON body",
        ) from exc
    if not isinstance(parsed, dict):
        raise HttpRequestError(
            HTTPStatus.BAD_REQUEST,
            "invalid_json",
            "JSON body root must be an object",
        )
    return parsed


__all__ = [
    "HTTP_READ_TIMEOUT_SECONDS",
    "MAX_BODY_BYTES",
    "MAX_HEADER_BYTES",
    "MAX_SQLITE_INT64",
    "HttpRequestError",
    "format_http_json_response",
    "parse_http_head",
    "parse_json_object",
    "parse_query_limit",
    "read_http_body",
    "read_http_head",
    "strict_positive_int",
]
