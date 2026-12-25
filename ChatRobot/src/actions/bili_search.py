"""B 站只读视频搜索动作（Layer 3 配套：复用 Layer 1 BilibiliClient 只读搜索）。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import httpx

from integrations.bilibili.auth import BiliAuthManager
from integrations.bilibili.client import BilibiliClient


@dataclass(frozen=True)
class BiliSearchResult:
    """只读搜索结果轻量契约（不含私域或交互字段）。"""

    bvid: str
    title: str
    author: str
    duration_sec: int
    source_url: str
    description: str = ""

    @property
    def media_id(self) -> str:
        return f"bili:video:{self.bvid}"


class BiliSearchAction:
    """主大脑按需检索 B 站只读视频候选的动作封装（零写操作）。"""

    name: str = "bili_search"

    def __init__(
        self,
        *,
        client: BilibiliClient | None = None,
        credentials_path: Path | str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if client is not None:
            self.client = client
        else:
            auth = BiliAuthManager(credentials_path) if credentials_path is not None else None
            self.client = BilibiliClient(auth=auth, http_client=http_client)

    async def search_readonly(self, query: str, *, limit: int = 5) -> list[BiliSearchResult]:
        """按关键词只读搜索 B 站视频，返回标准化 `BiliSearchResult` 列表。"""
        items = await self.client.search_videos(query, limit=limit)
        return [
            BiliSearchResult(
                bvid=it.bvid,
                title=it.title,
                author=it.author,
                duration_sec=it.duration_sec,
                source_url=it.source_url,
                description=it.description,
            )
            for it in items
        ]
