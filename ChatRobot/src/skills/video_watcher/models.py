"""跨平台视频阅读报告契约（VideoReport，供 QQ / B 站 / 未来微信共享 media_cache）。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from platform_constants import BILI_SOURCE_PLATFORM


@dataclass(frozen=True)
class VideoReport:
    """伙伴导向的视频/内容理解报告契约（可复用于 B 站、RSS、博客或更新日志）。"""

    source_id: str
    title: str
    author: str
    duration_sec: int
    tier_used: str
    source_url: str
    summary: str
    hooks: tuple[str, ...] = ()
    video_focus: str = "details_and_mood"
    source_platform: str = BILI_SOURCE_PLATFORM
    analysis_succeeded: bool = True
    schema_version: int = 2

    @property
    def bvid(self) -> str:
        """B 站兼容读取器，新的通用序列化不再写入 `bvid` 字段。"""
        return self.source_id

    @property
    def cache_key(self) -> str:
        return f"video:{self.source_platform}:{self.source_id}"

    def to_cache_payload(self) -> dict[str, Any]:
        data = asdict(self)
        data["hooks"] = list(self.hooks)
        return data

    @classmethod
    def from_cache_payload(cls, payload: Mapping[str, Any]) -> VideoReport:
        source_platform = str(payload.get("source_platform", BILI_SOURCE_PLATFORM))
        source_id = str(payload.get("source_id") or payload.get("bvid") or "")
        return cls(
            source_id=source_id,
            title=str(payload.get("title", "")),
            author=str(payload.get("author", "")),
            duration_sec=int(payload.get("duration_sec", 0)),
            tier_used=str(payload.get("tier_used", "placeholder")),
            source_url=str(payload.get("source_url", "")),
            summary=str(payload.get("summary", "")),
            hooks=tuple(str(h) for h in (payload.get("hooks") or []) if str(h).strip()),
            video_focus=str(payload.get("video_focus", "details_and_mood")),
            source_platform=source_platform,
            analysis_succeeded=bool(payload.get("analysis_succeeded", True)),
            schema_version=2,
        )

    def to_timeline_summary(self) -> str:
        """生成适合写回 `self_timeline`（`event_type='watched_video'`）的第一人称简短摘要。"""
        hook_part = f"（槽点/钩子：{self.hooks[0]}）" if self.hooks else ""
        return f"刚看了《{self.title}》：{self.summary[:100]}{hook_part}"[:200]
