"""MUAI Phase 6（预留占位）：独立视频理解技能包。

本轮仅锁定契约与只读缓存回流接口，严禁包含视频抓取、登录态 Cookie 或 WBI 签名逻辑。
"""

from __future__ import annotations

from skills.video_watcher.models import VideoReport


class VideoWatcherSkill:
    """独立视频理解技能占位（遵循可替换感官源契约）。"""

    name: str = "video_watcher"

    async def analyze_video(
        self,
        *,
        bvid: str,
        source_url: str,
        video_focus: str = "details_and_mood",
    ) -> VideoReport:
        raise NotImplementedError("Phase 6 预留占位：当前版本不含联网抓取或视频解析实现")


__all__ = [
    "VideoReport",
    "VideoWatcherSkill",
]
