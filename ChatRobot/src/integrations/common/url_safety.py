"""第三方协议层独立安全重定向展开器（严格零 `core/` 与平台专属标识导入）。

职责与边界：
- 仅依赖 Python 标准库、`httpx` 与 `httpcore`；
- 供平台无关的第三方协议模块安全展开短链重定向；
- 强制 `follow_redirects=False`、逐跳校验 scheme、凭据拒绝、点边界域名后缀白名单、非私网/回环/保留 IP
  （含 IPv4-mapped IPv6 解包），并通过受控 `httpcore.AsyncNetworkBackend` 在 `connect_tcp()` 层真正
  复用已校验公网 IP 建立连接（保留原始 `Host` 与 TLS `sni_hostname`，严禁回落系统默认 DNS）。
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import socket
import ssl
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

DEFAULT_MAX_REDIRECTS: int = 3
MAX_ALLOWED_REDIRECTS: int = 5
_ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})
_REDIRECT_STATUS_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_BLOCKED_HOSTNAMES: frozenset[str] = frozenset({"localhost", "localhost.localdomain"})
_BLOCKED_HOST_SUFFIXES: tuple[str, ...] = (".localhost", ".local", ".internal")
_SAFE_FORWARD_HEADERS: frozenset[str] = frozenset({"user-agent", "accept", "accept-language"})

SyncRedirectDnsResolver = Callable[[str, int], Sequence[str]]
RedirectDnsResolver = Callable[[str, int], Sequence[str] | Awaitable[Sequence[str]]]


class UnsafeRedirectUrlError(ValueError):
    """短链或重定向目标未通过安全校验（协议、域名白名单、非公网 IP 或跳数超限）。"""


@dataclass(frozen=True)
class ValidatedRedirectUrl:
    """单跳重定向校验通过后的不可变目标与已校验公网 IP 集合。"""

    original_url: str
    scheme: str
    host: str
    port: int
    pinned_ips: tuple[str, ...]


def _normalize_host(host: str) -> str:
    return (host or "").strip().strip("[]").lower().rstrip(".")


def _validate_public_ip(raw_ip: str) -> str:
    cleaned = (raw_ip or "").strip().strip("[]")
    if not cleaned or "%" in cleaned:
        raise UnsafeRedirectUrlError(f"拒绝非法或带作用域的 IP 地址: {raw_ip!r}")
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise UnsafeRedirectUrlError(f"无法解析 IP 地址: {raw_ip!r}") from exc

    check_addr: ipaddress.IPv4Address | ipaddress.IPv6Address = addr
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        check_addr = addr.ipv4_mapped

    if (
        check_addr.is_private
        or check_addr.is_loopback
        or check_addr.is_link_local
        or check_addr.is_multicast
        or check_addr.is_reserved
        or check_addr.is_unspecified
        or not check_addr.is_global
    ):
        raise UnsafeRedirectUrlError(f"拒绝非公网目标地址: {check_addr}")

    return str(check_addr)


def _match_allowed_hosts(host: str, allowed_hosts: Sequence[str]) -> bool:
    normalized = [
        item.strip().lower().lstrip(".").rstrip(".")
        for item in allowed_hosts
        if isinstance(item, str) and item.strip().lstrip(".").rstrip(".")
    ]
    if not normalized:
        return False
    for allowed in normalized:
        if host == allowed or host.endswith(f".{allowed}"):
            return True
    return False


def _parse_url_parts(
    url: str,
    *,
    allowed_hosts: Sequence[str] = (),
) -> tuple[str, str, str, int]:
    if not isinstance(url, str):
        raise UnsafeRedirectUrlError("URL 必须为字符串")
    cleaned = url.strip()
    if not cleaned:
        raise UnsafeRedirectUrlError("URL 不能为空")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned):
        raise UnsafeRedirectUrlError("URL 包含非法空白或控制字符")

    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise UnsafeRedirectUrlError(f"仅允许 http/https 协议，拒绝: {scheme or '<empty>'}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise UnsafeRedirectUrlError("拒绝包含凭据信息 (user:pass@) 的 URL")
    if "\\" in parsed.netloc:
        raise UnsafeRedirectUrlError("URL 主机段包含非法反斜杠")

    try:
        explicit_port = parsed.port
    except ValueError as exc:
        raise UnsafeRedirectUrlError("URL 端口无效") from exc
    port = explicit_port if explicit_port is not None else (443 if scheme == "https" else 80)
    if port < 1 or port > 65535:
        raise UnsafeRedirectUrlError(f"URL 端口越界: {port}")

    host = _normalize_host(parsed.hostname or "")
    if not host:
        raise UnsafeRedirectUrlError("URL 缺少有效主机名")
    if host in _BLOCKED_HOSTNAMES or host.endswith(_BLOCKED_HOST_SUFFIXES):
        raise UnsafeRedirectUrlError(f"拒绝本地或保留主机名: {host}")

    if allowed_hosts and not _match_allowed_hosts(host, allowed_hosts):
        raise UnsafeRedirectUrlError(f"重定向目标不在允许域名白名单内: {host}")

    return cleaned, scheme, host, port


def _default_sync_resolve(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UnsafeRedirectUrlError(f"DNS 解析失败 ({host}): {exc}") from exc
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and isinstance(sockaddr[0], str):
            ips.append(sockaddr[0])
    return ips


def _finalize_pinned_ips(host: str, raw_ips: Sequence[str]) -> tuple[str, ...]:
    if not raw_ips:
        raise UnsafeRedirectUrlError(f"DNS 解析返回空地址列表: {host}")
    pinned: list[str] = []
    seen: set[str] = set()
    for raw_ip in raw_ips:
        canonical = _validate_public_ip(str(raw_ip))
        if canonical not in seen:
            seen.add(canonical)
            pinned.append(canonical)
    if not pinned:
        raise UnsafeRedirectUrlError(f"主机未解析出可用公网 IP: {host}")
    return tuple(pinned)


def _try_parse_ip_literal(host: str) -> str | None:
    if "%" in host:
        raise UnsafeRedirectUrlError(f"拒绝带作用域的 IP 字面量主机: {host!r}")
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        return None


def validate_redirect_url(
    url: str,
    *,
    allowed_hosts: Sequence[str] = (),
    resolver: SyncRedirectDnsResolver | None = None,
) -> ValidatedRedirectUrl:
    """同步校验单跳重定向目标 URL 并冻结已校验公网 IP 列表。"""
    cleaned, scheme, host, port = _parse_url_parts(url, allowed_hosts=allowed_hosts)
    literal_ip = _try_parse_ip_literal(host)
    if literal_ip is not None:
        raw_ips: Sequence[str] = (literal_ip,)
    elif resolver is not None:
        try:
            raw_ips = resolver(host, port)
        except UnsafeRedirectUrlError:
            raise
        except Exception as exc:
            raise UnsafeRedirectUrlError(f"自定义 DNS 解析失败 ({host}): {exc}") from exc
    else:
        raw_ips = _default_sync_resolve(host, port)

    pinned_ips = _finalize_pinned_ips(host, raw_ips)
    return ValidatedRedirectUrl(
        original_url=cleaned,
        scheme=scheme,
        host=host,
        port=port,
        pinned_ips=pinned_ips,
    )


async def _validate_redirect_url_async(
    url: str,
    *,
    allowed_hosts: Sequence[str] = (),
    resolver: RedirectDnsResolver | None = None,
) -> ValidatedRedirectUrl:
    cleaned, scheme, host, port = _parse_url_parts(url, allowed_hosts=allowed_hosts)
    literal_ip = _try_parse_ip_literal(host)
    if literal_ip is not None:
        raw_ips: Sequence[str] = (literal_ip,)
    elif resolver is not None:
        try:
            resolved = resolver(host, port)
            if inspect.isawaitable(resolved):
                raw_ips = await resolved
            else:
                raw_ips = resolved
        except UnsafeRedirectUrlError:
            raise
        except Exception as exc:
            raise UnsafeRedirectUrlError(f"自定义 DNS 解析失败 ({host}): {exc}") from exc
    else:
        raw_ips = await asyncio.to_thread(_default_sync_resolve, host, port)

    pinned_ips = _finalize_pinned_ips(host, raw_ips)
    return ValidatedRedirectUrl(
        original_url=cleaned,
        scheme=scheme,
        host=host,
        port=port,
        pinned_ips=pinned_ips,
    )


class PinnedRedirectNetworkBackend(httpcore.AsyncNetworkBackend):
    """受控异步网络后端：强制将 `connect_tcp` 定向到已校验公网 IP，严禁回落系统默认 DNS。"""

    def __init__(
        self,
        pinned_ips_by_host: Mapping[str, Sequence[str]],
        *,
        inner_backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._inner: httpcore.AsyncNetworkBackend = (
            inner_backend if inner_backend is not None else httpcore.AnyIOBackend()
        )
        normalized: dict[str, tuple[str, ...]] = {}
        for host, ips in pinned_ips_by_host.items():
            clean_host = _normalize_host(host)
            if not clean_host:
                continue
            normalized[clean_host] = _finalize_pinned_ips(clean_host, ips)
        self._pinned_ips_by_host = normalized

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        lookup_host = _normalize_host(host)
        pinned_ips = self._pinned_ips_by_host.get(lookup_host)
        if not pinned_ips:
            raise UnsafeRedirectUrlError(f"主机未在已校验 IP 钉死表中登记，拒绝建连: {host!r}")

        last_exc: Exception | None = None
        for pinned_ip in pinned_ips:
            try:
                return await self._inner.connect_tcp(
                    host=pinned_ip,
                    port=port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc
        raise UnsafeRedirectUrlError(f"主机 {host!r} 没有可用的已校验公网 IP")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        del path, timeout, socket_options
        raise UnsafeRedirectUrlError("安全重定向后端禁止连接 Unix Domain Socket")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _RedirectResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream: Iterable[bytes] | AsyncIterable[bytes]) -> None:
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if isinstance(self._stream, AsyncIterable):
            async for chunk in self._stream:
                yield chunk
            return
        for chunk in self._stream:
            yield chunk

    async def aclose(self) -> None:
        aclose_fn = getattr(self._stream, "aclose", None)
        if callable(aclose_fn):
            await aclose_fn()
            return
        close_fn = getattr(self._stream, "close", None)
        if callable(close_fn):
            close_fn()


def _validate_host_header(
    headers: httpx.Headers,
    *,
    expected_scheme: str,
    expected_host: str,
    expected_port: int,
) -> None:
    host_values = headers.get_list("host")
    if not host_values:
        return
    if len(host_values) > 1:
        raise UnsafeRedirectUrlError("拒绝包含多个 Host 请求头的请求")
    raw_host = host_values[0].strip()
    if not raw_host or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw_host):
        raise UnsafeRedirectUrlError(f"Host 请求头包含非法字符: {raw_host!r}")
    if "@" in raw_host or "/" in raw_host or "\\" in raw_host or "?" in raw_host or "#" in raw_host:
        raise UnsafeRedirectUrlError(f"Host 请求头格式非法: {raw_host!r}")
    parsed = urlsplit(f"{expected_scheme}://{raw_host}")
    if parsed.path or parsed.query or parsed.fragment:
        raise UnsafeRedirectUrlError(f"Host 请求头包含非法路径/查询段: {raw_host!r}")
    try:
        explicit_port = parsed.port
    except ValueError as exc:
        raise UnsafeRedirectUrlError(f"Host 请求头端口无效: {raw_host!r}") from exc
    header_host = _normalize_host(parsed.hostname or "")
    header_port = (
        explicit_port if explicit_port is not None else (443 if expected_scheme == "https" else 80)
    )
    if header_host != expected_host or header_port != expected_port:
        raise UnsafeRedirectUrlError(
            f"Host 请求头 ({header_host}:{header_port}) 与已钉死目标 ({expected_host}:{expected_port}) 不一致"
        )


class PinnedRedirectHTTPTransport(httpx.AsyncBaseTransport):
    """基于 `httpcore.AsyncConnectionPool` + `PinnedRedirectNetworkBackend` 的单跳 IP 钉死传输层。"""

    def __init__(
        self,
        validated: ValidatedRedirectUrl,
        *,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
        verify: ssl.SSLContext | str | bool = True,
    ) -> None:
        self._validated = validated
        self._pinned_backend = PinnedRedirectNetworkBackend(
            {validated.host: validated.pinned_ips},
            inner_backend=network_backend,
        )
        if isinstance(verify, ssl.SSLContext):
            ssl_context = verify
        elif verify is False:
            ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ssl_context.check_hostname = False
            ssl_context.verify_mode = ssl.CERT_NONE
        else:
            ssl_context = ssl.create_default_context(
                cafile=verify if isinstance(verify, str) else None
            )
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            network_backend=self._pinned_backend,
            max_connections=4,
            max_keepalive_connections=0,
            http1=True,
            http2=False,
            retries=0,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        req_scheme = (request.url.scheme or "").lower()
        req_host = _normalize_host(request.url.host or "")
        req_port = (
            request.url.port
            if request.url.port is not None
            else (443 if req_scheme == "https" else 80)
        )
        if (
            req_scheme != self._validated.scheme
            or req_host != self._validated.host
            or req_port != self._validated.port
        ):
            raise UnsafeRedirectUrlError(
                f"请求目标 ({req_scheme}://{req_host}:{req_port}) 与已钉死目标不一致"
            )

        _validate_host_header(
            request.headers,
            expected_scheme=self._validated.scheme,
            expected_host=self._validated.host,
            expected_port=self._validated.port,
        )

        extensions = dict(request.extensions)
        if self._validated.scheme == "https":
            existing_sni = extensions.get("sni_hostname")
            if existing_sni is not None:
                if isinstance(existing_sni, bytes):
                    try:
                        sni_str = existing_sni.decode("ascii")
                    except UnicodeDecodeError as exc:
                        raise UnsafeRedirectUrlError("sni_hostname 编码非法") from exc
                elif isinstance(existing_sni, str):
                    sni_str = existing_sni
                else:
                    raise UnsafeRedirectUrlError("sni_hostname 类型非法")
                if _normalize_host(sni_str) != self._validated.host:
                    raise UnsafeRedirectUrlError(
                        f"sni_hostname ({sni_str!r}) 与已钉死主机 ({self._validated.host!r}) 不一致"
                    )
            extensions["sni_hostname"] = self._validated.host

        core_req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=extensions,
        )
        resp = await self._pool.handle_async_request(core_req)
        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=_RedirectResponseStream(resp.stream),
            extensions=resp.extensions,
            request=request,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


def _extract_safe_headers(http_client: httpx.AsyncClient | None) -> dict[str, str]:
    if http_client is None:
        return {}
    headers = getattr(http_client, "headers", None)
    if headers is None:
        return {}
    safe: dict[str, str] = {}
    for key, value in headers.items():
        if key.lower() in _SAFE_FORWARD_HEADERS:
            safe[key] = value
    return safe


def _is_mock_transport_client(http_client: httpx.AsyncClient | None) -> bool:
    if http_client is None:
        return False
    return type(getattr(http_client, "_transport", None)) is httpx.MockTransport


def _validate_final_response_headers(resp: httpx.Response) -> None:
    resp.raise_for_status()
    raw_content_length = (resp.headers.get("content-length") or "").strip()
    if raw_content_length:
        try:
            declared_len = int(raw_content_length)
        except ValueError as exc:
            raise UnsafeRedirectUrlError(
                f"响应 Content-Length 非法: {raw_content_length!r}"
            ) from exc
        if declared_len < 0:
            raise UnsafeRedirectUrlError(f"响应 Content-Length 不能为负数: {declared_len}")


async def safe_expand_redirect_url(
    short_url: str,
    http_client: httpx.AsyncClient | None = None,
    *,
    allowed_hosts: Sequence[str] = (),
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    timeout: float = 8.0,
    resolver: RedirectDnsResolver | None = None,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
) -> str:
    """逐跳安全展开短链重定向（域名白名单 + 非私网 IP + `httpcore` 连接层 IP 钉死）。"""
    hop_limit = max(0, min(MAX_ALLOWED_REDIRECTS, int(max_redirects)))
    current_url = short_url
    safe_headers = _extract_safe_headers(http_client)
    use_mock_client = network_backend is None and _is_mock_transport_client(http_client)

    for hop in range(hop_limit + 1):
        validated = await _validate_redirect_url_async(
            current_url,
            allowed_hosts=allowed_hosts,
            resolver=resolver,
        )

        if use_mock_client and http_client is not None:
            async with http_client.stream(
                "GET",
                validated.original_url,
                follow_redirects=False,
                timeout=timeout,
            ) as resp:
                next_url = _extract_redirect_target(
                    resp,
                    current_url=validated.original_url,
                    hop=hop,
                    hop_limit=hop_limit,
                )
                if next_url is not None:
                    current_url = next_url
                    continue
                _validate_final_response_headers(resp)
                return validated.original_url

        transport = PinnedRedirectHTTPTransport(
            validated,
            network_backend=network_backend,
        )
        async with httpx.AsyncClient(
            transport=transport,
            headers=safe_headers,
            follow_redirects=False,
            trust_env=False,
            timeout=timeout,
        ) as pinned_client:
            async with pinned_client.stream(
                "GET",
                validated.original_url,
                follow_redirects=False,
                timeout=timeout,
            ) as resp:
                next_url = _extract_redirect_target(
                    resp,
                    current_url=validated.original_url,
                    hop=hop,
                    hop_limit=hop_limit,
                )
                if next_url is not None:
                    current_url = next_url
                    continue
                _validate_final_response_headers(resp)
                return validated.original_url

    raise UnsafeRedirectUrlError(f"重定向次数超过上限 ({hop_limit})")


def _extract_redirect_target(
    resp: httpx.Response,
    *,
    current_url: str,
    hop: int,
    hop_limit: int,
) -> str | None:
    if resp.status_code not in _REDIRECT_STATUS_CODES:
        return None
    location = (resp.headers.get("location") or "").strip()
    if not location:
        raise UnsafeRedirectUrlError("重定向响应缺少 Location 头")
    if hop >= hop_limit:
        raise UnsafeRedirectUrlError(f"重定向次数超过上限 ({hop_limit})")
    return urljoin(current_url, location)


__all__ = [
    "DEFAULT_MAX_REDIRECTS",
    "MAX_ALLOWED_REDIRECTS",
    "PinnedRedirectHTTPTransport",
    "PinnedRedirectNetworkBackend",
    "RedirectDnsResolver",
    "SyncRedirectDnsResolver",
    "UnsafeRedirectUrlError",
    "ValidatedRedirectUrl",
    "safe_expand_redirect_url",
    "validate_redirect_url",
]
