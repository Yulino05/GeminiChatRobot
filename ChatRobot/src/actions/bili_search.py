"""B 站只读视频搜索动作（Layer 3 配套：复用 Layer 1 BilibiliClient 只读搜索）。"""

from __future__ import annotations

from dataclasses import dataclass

from skills.video_watcher.protocols import SourceVideoRef, VideoSourceClient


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

    @property
    def ref(self) -> SourceVideoRef:
        return SourceVideoRef("bili", self.bvid, self.source_url)


class BiliSearchAction:
    """主大脑按需检索 B 站只读视频候选的动作封装（零写操作）。"""

    name: str = "bili_search"

    def __init__(
        self,
        *,
        client: VideoSourceClient | None = None,
    ) -> None:
        if client is None:
            raise ValueError("BiliSearchAction 必须由装配层注入 VideoSourceClient")
        self.client = client

    async def search_readonly(self, query: str, *, limit: int = 5) -> list[BiliSearchResult]:
        """按关键词只读搜索 B 站视频，返回标准化 `BiliSearchResult` 列表。"""
        items = await self.client.search(query, limit=limit)
        return [
            BiliSearchResult(
                bvid=it.ref.source_id,
                title=it.title,
                author=it.author,
                duration_sec=it.duration_sec,
                source_url=it.ref.source_url,
                description=it.description,
            )
            for it in items
        ]
