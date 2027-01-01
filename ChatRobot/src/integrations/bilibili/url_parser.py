"""B 站 URL 与短链解析工具（QQ / B 站 / 微信等全平台共用）。"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

import httpx

from integrations.common.url_safety import (
    DEFAULT_MAX_REDIRECTS,
    RedirectDnsResolver,
    safe_expand_redirect_url,
)

if TYPE_CHECKING:
    import httpcore

logger = logging.getLogger("muai.bili.url_parser")

# B 站短链展开逐跳允许的域名后缀白名单
BILI_SHORT_URL_ALLOWED_HOSTS: tuple[str, ...] = ("b23.tv", "bili2233.cn", "bilibili.com")

# 标准 12 位 BV 号（BV + 10 位 Base58/字母数字）
_BVID_RE = re.compile(r"(?<![0-9A-Za-z])(BV[0-9A-Za-z]{10})(?![0-9A-Za-z])")
# B 站短链（b23.tv / bili2233.cn）
_B23_URL_RE = re.compile(
    r"https?://(?:b23\.tv|bili2233\.cn)/[0-9A-Za-z._~-]+",
    re.IGNORECASE,
)


def extract_bvid(text: str) -> str | None:
    """从任意文本或链接中提取首个 B 站 BV 号。"""
    if not text:
        return None
    match = _BVID_RE.search(text)
    return match.group(1) if match else None


def extract_all_bvids(text: str) -> list[str]:
    """提取文本中出现的全部去重 BV 号（保持出现顺序）。"""
    if not text:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for match in _BVID_RE.finditer(text):
        bvid = match.group(1)
        if bvid not in seen:
            seen.add(bvid)
            result.append(bvid)
    return result


def extract_b23_urls(text: str) -> list[str]:
    """提取文本中的 B 站短链 URL（去重并保持顺序）。"""
    if not text:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for match in _B23_URL_RE.finditer(text):
        url = match.group(0).rstrip(".,;:!?)】》」'\"")
        if url not in seen:
            seen.add(url)
            result.append(url)
    return result


def normalize_bili_video_url(bvid: str) -> str:
    """将 BV 号标准化为 B 站视频直链。"""
    return f"https://www.bilibili.com/video/{bvid.strip()}"


async def expand_b23_url(
    short_url: str,
    http_client: httpx.AsyncClient | None = None,
    *,
    timeout: float = 8.0,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    resolver: RedirectDnsResolver | None = None,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
) -> str | None:
    """安全逐跳跟踪重定向，将 `b23.tv` 等短链展开为白名单内的真实 B 站目标 URL。"""
    cleaned = (short_url or "").strip()
    if not cleaned:
        return None
    try:
        final_url = await safe_expand_redirect_url(
            cleaned,
            http_client,
            allowed_hosts=BILI_SHORT_URL_ALLOWED_HOSTS,
            max_redirects=max_redirects,
            timeout=timeout,
            resolver=resolver,
            network_backend=network_backend,
        )
        return final_url or None
    except Exception as exc:
        logger.warning("展开 B 站短链失败 (%s): %s", cleaned, exc)
        return None


async def resolve_bvids_in_text(
    text: str,
    http_client: httpx.AsyncClient | None = None,
    *,
    max_short_links: int = 3,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    resolver: RedirectDnsResolver | None = None,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
) -> list[str]:
    """综合解析文本中的直链 BV 号与 `b23.tv` 短链，返回去重 BV 号列表。"""
    bvids = extract_all_bvids(text)
    seen = set(bvids)

    if http_client is not None or network_backend is not None:
        short_urls = extract_b23_urls(text)[: max(0, int(max_short_links))]
        for s_url in short_urls:
            expanded = await expand_b23_url(
                s_url,
                http_client,
                max_redirects=max_redirects,
                resolver=resolver,
                network_backend=network_backend,
            )
            if not expanded:
                continue
            for bvid in extract_all_bvids(expanded):
                if bvid not in seen:
                    seen.add(bvid)
                    bvids.append(bvid)
    return bvids
