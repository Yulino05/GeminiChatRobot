"""跨平台视频阅读技能包（Layer 3）：将客观 VideoReport 注入对话上下文，交由 BotBrain 主观判断。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Sequence

import httpx

from actions.bili_search import BiliSearchAction, BiliSearchResult
from core.media import PreparedImage
from core.memory import MemoryStore
from integrations.bilibili.auth import BiliAuthManager
from integrations.bilibili.client import BilibiliClient
from integrations.bilibili.url_parser import normalize_bili_video_url, resolve_bvids_in_text
from skills.base import BaseSkill, SkillPromptInjection
from skills.video_watcher.models import VideoReport
from skills.video_watcher.reader import (
    VIDEO_REPORT_SUMMARY_SCHEMA,
    VideoWatcherReader,
    build_keyframe_collage,
    extract_keyframes_with_ffmpeg,
)

logger = logging.getLogger(__name__)


class VideoWatcherSkill(BaseSkill):
    """跨平台视频理解技能：支持 QQ / B 站 / 未来微信共享 `media_cache` 客观视频摘要。"""

    name: str = "video_watcher"
    display_name: str = "B站视频阅读"

    def __init__(
        self,
        *,
        cfg: Any = None,
        llm: Any = None,
        memory: MemoryStore | None = None,
        http_client: httpx.AsyncClient | None = None,
        reader: VideoWatcherReader | None = None,
        credentials_path: Path | str | None = None,
    ) -> None:
        self.cfg = cfg
        self.llm = llm
        self.memory = memory
        self._http_client = http_client

        if reader is not None:
            self.reader: VideoWatcherReader | None = reader
        else:
            cred_path = credentials_path or (
                getattr(cfg, "bili_credentials_path", None) if cfg is not None else None
            )
            auth = BiliAuthManager(cred_path) if cred_path is not None else None
            client = BilibiliClient(auth=auth, http_client=http_client)
            assets = memory.assets if memory is not None else None
            timeline = memory.timeline if memory is not None else None
            summary_caller = self._make_objective_llm_caller() if llm is not None else None
            prompt_path = getattr(cfg, "video_watcher_prompt_path", None) if cfg is not None else None
            self.reader = VideoWatcherReader(
                client=client,
                assets=assets,
                timeline=timeline,
                summary_caller=summary_caller,
                prompt_path=prompt_path,
            )
        self._search_action = BiliSearchAction(client=self.reader.client)

    def _make_objective_llm_caller(self):
        async def _call(
            prompt: str,
            schema: dict[str, Any],
            images: Sequence[PreparedImage],
        ) -> Any:
            return await self.llm.generate_structured_json(
                prompt=prompt,
                response_schema=schema,
                operation="视频客观内容汇总",
                thinking_level="low",
                images=images,
            )

        return _call

    def _is_enabled(self) -> bool:
        if self.cfg is None:
            return True
        return bool(getattr(self.cfg, "enable_video_watcher", True))

    async def analyze_video(
        self,
        *,
        bvid: str,
        source_url: str = "",
        video_focus: str = "details_and_mood",
        record_timeline: bool = True,
    ) -> VideoReport:
        if self.reader is None:
            raise RuntimeError("VideoWatcherReader 未初始化")
        return await self.reader.read_video(
            bvid=bvid,
            source_url=source_url or normalize_bili_video_url(bvid),
            video_focus=video_focus,
            record_timeline=record_timeline,
        )

    async def resolve_bvids(self, text: str) -> list[str]:
        """解析文本中的 BV 号或 b23.tv 短链（供命令层解耦调用，避免 core 直接 import integrations）。"""
        return await resolve_bvids_in_text(text, http_client=self._http_client)

    async def search_videos(self, query: str, *, limit: int = 5) -> list[BiliSearchResult]:
        """只读搜索 B 站视频（供 /搜B站 与 Phase 4 自主探索复用）。"""
        return await self._search_action.search_readonly(query, limit=limit)

    async def browse_by_topic(self, topic: str, *, limit: int = 5) -> VideoReport | None:
        """Phase 4 兴趣探索：只读搜索候选 → 过滤 media_cache 已看 → 选 1 条做客观汇总并写入 watched_video。"""
        clean_topic = (topic or "").strip()
        if not clean_topic or self.reader is None:
            return None
        candidates = await self.search_videos(clean_topic, limit=limit)
        if not candidates:
            return None

        assets = self.reader.assets
        chosen: BiliSearchResult | None = None
        for item in candidates:
            cache_key = f"video:bili:{item.bvid}"
            if assets is not None and assets.get_media_cache(cache_key) is not None:
                continue
            chosen = item
            break
        if chosen is None:
            return None

        return await self.reader.read_video(
            bvid=chosen.bvid,
            source_url=chosen.source_url,
            record_timeline=True,
        )

    async def enrich_chat(
        self,
        query_text: str,
        *,
        is_direct: bool,
        is_private: bool,
    ) -> SkillPromptInjection | None:
        if not self._is_enabled() or self.reader is None:
            return None
        bvids = await resolve_bvids_in_text(query_text, http_client=self._http_client)
        if not bvids:
            return None

        bvid = bvids[0]
        try:
            report = await self.analyze_video(
                bvid=bvid,
                source_url=normalize_bili_video_url(bvid),
                record_timeline=True,
            )
        except Exception as exc:
            logger.warning("读取 B 站视频失败 (%s): %s", bvid, exc)
            return None

        hooks_line = f"\n- 核心看点/争议点：{'；'.join(report.hooks)}" if report.hooks else ""
        context_block = (
            "【视频客观资料（阶段一中立事实汇总；请结合你自己的人设、当前状态与兴趣自主发表主观评价，不要机械照抄）】\n"
            f"- 标题：{report.title}\n"
            f"- UP主：{report.author} | 时长：{report.duration_sec} 秒 | 链接：{report.source_url}\n"
            f"- 客观摘要：{report.summary}"
            f"{hooks_line}"
        )
        return SkillPromptInjection(
            skill_name=self.name,
            context_block=context_block,
            length_guidance="结合视频客观资料，用自然口语发表你的真实看法或吐槽，简洁有观点即可。",
            temperature=None,
            min_max_output_tokens=0,
            disable_bubble_split=False,
            disable_stickers_and_tools=False,
        )

    def get_status_lines(self) -> list[str]:
        flag = "开" if self._is_enabled() else "关"
        return [f"- 视频阅读技能（B站链接自动总结）：{flag}"]


__all__ = [
    "VIDEO_REPORT_SUMMARY_SCHEMA",
    "VideoReport",
    "VideoWatcherReader",
    "VideoWatcherSkill",
    "build_keyframe_collage",
    "extract_keyframes_with_ffmpeg",
]
