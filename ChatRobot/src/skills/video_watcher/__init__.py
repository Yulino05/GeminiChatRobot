"""跨平台视频阅读技能包（Layer 3）：将客观 VideoReport 注入对话上下文，交由 BotBrain 主观判断。"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from typing import Any

from core.media import PreparedImage
from core.memory import MemoryStore
from platform_constants import BILI_SOURCE_PLATFORM
from skills.base import BaseSkill, SkillPromptInjection
from skills.video_watcher.models import VideoReport
from skills.video_watcher.protocols import (
    BrowseOutcome,
    BrowseStatus,
    SourceSearchItem,
    SourceVideoRef,
    VideoSourceClient,
)
from skills.video_watcher.reader import (
    VIDEO_REPORT_SUMMARY_SCHEMA,
    VideoWatcherReader,
    build_keyframe_collage,
    extract_keyframes_with_ffmpeg,
)

logger = logging.getLogger("muai.bili.skill")

_MAX_CANDIDATE_FAILURES = 3
_TOPIC_SEGMENT_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+")


def _extract_topic_terms(topic: str) -> list[str]:
    """按中英数字边界提取检索相关性词项，避免无空格中文/中英混排短语误杀候选。"""
    normalized = (topic or "").strip().casefold()
    if not normalized:
        return []
    terms: list[str] = []
    seen: set[str] = set()

    def _add(term: str) -> None:
        if term and term not in seen:
            seen.add(term)
            terms.append(term)

    _add(normalized)
    for seg in _TOPIC_SEGMENT_RE.findall(normalized):
        if len(seg) >= 2:
            _add(seg)
        if len(seg) >= 4 and seg[0] >= "\u4e00":
            for idx in range(len(seg) - 1):
                _add(seg[idx : idx + 2])
    return terms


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
        client: VideoSourceClient | None = None,
        http_client: Any | None = None,
        reader: VideoWatcherReader | None = None,
        source_platform: str = BILI_SOURCE_PLATFORM,
    ) -> None:
        self.cfg = cfg
        self.llm = llm
        self.memory = memory
        self.source_platform = str(source_platform or BILI_SOURCE_PLATFORM)
        self.client: VideoSourceClient | None = client

        if reader is not None:
            self.reader: VideoWatcherReader | None = reader
            if self.client is None:
                self.client = getattr(reader, "client", None)
        elif client is not None:
            self.reader = VideoWatcherReader(
                client=client,
                assets=memory.assets if memory is not None else None,
                timeline=memory.timeline if memory is not None else None,
                summary_caller=self._make_objective_llm_caller() if llm is not None else None,
                prompt_path=getattr(cfg, "video_watcher_prompt_path", None)
                if cfg is not None
                else None,
            )
        else:
            self.reader = None
        self._candidate_failures: dict[str, int] = {}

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
                thinking_level="minimal" if images else "medium",
                images=images,
                raise_on_budget_exceeded=True,
            )

        return _call

    def _is_enabled(self) -> bool:
        if self.cfg is None:
            return True
        return bool(getattr(self.cfg, "enable_video_watcher", True))

    @staticmethod
    def _browse_failure(exc: Exception) -> BrowseOutcome:
        category = str(getattr(exc, "category", "") or type(exc).__name__)
        retry_after = max(900, int(float(getattr(exc, "retry_after_seconds", 0) or 0)))
        return BrowseOutcome(
            BrowseStatus.FAILED,
            error_category=category,
            retry_after_seconds=min(900, retry_after),
        )

    async def resolve_bvids(self, text: str) -> list[str]:
        """通过注入来源客户端解析平台引用，保留 B 站字符串兼容返回。"""
        if self.reader is None:
            return []
        if self.client is None:
            return []
        refs = await self.client.resolve(text)
        return [ref.source_id for ref in refs if ref.source_platform == self.source_platform]

    async def search_videos(
        self, query: str, *, limit: int = 5, page: int = 1
    ) -> list[SourceSearchItem]:
        """通过注入的中立来源客户端执行只读搜索。"""
        if self.reader is None or self.client is None:
            return []
        try:
            return await self.client.search(query, limit=limit, page=page)
        except TypeError as exc:
            if page != 1 or "page" not in str(exc):
                raise
            return await self.client.search(query, limit=limit)

    async def browse_by_topic(self, topic: str, *, limit: int = 5) -> BrowseOutcome:
        """只读搜索候选并返回明确的成功、空结果或失败状态。"""
        clean_topic = (topic or "").strip()
        if not clean_topic or self.reader is None:
            return BrowseOutcome(BrowseStatus.EMPTY)
        try:
            pages = max(1, int(getattr(self.cfg, "bili_auto_browse_pages", 1) or 1))
            page_size = max(1, int(getattr(self.cfg, "bili_auto_browse_page_size", limit) or limit))
            candidates: list[SourceSearchItem] = []
            seen_ids: set[str] = set()
            for page in range(1, pages + 1):
                for item in await self.search_videos(clean_topic, limit=page_size, page=page):
                    ref = getattr(item, "ref", None)
                    source_id = str(
                        getattr(ref, "source_id", "") or getattr(item, "source_id", "") or ""
                    ).strip()
                    if source_id and source_id not in seen_ids:
                        seen_ids.add(source_id)
                        candidates.append(item)
        except Exception as exc:
            logger.warning("B 站只读搜索失败: %s", exc)
            return self._browse_failure(exc)
        if not candidates:
            logger.info(
                "B 站只读搜索无候选 (topic=%s, pages=%d, page_size=%d)",
                clean_topic,
                pages,
                page_size,
            )
            return BrowseOutcome(BrowseStatus.EMPTY)

        assets = self.reader.assets
        chosen: Any | None = None
        topic_text = clean_topic.casefold()
        # 生产装配会注入 Settings。缺少配置对象时保持协议注入测试的旧兼容行为。
        min_duration = (
            max(0, int(getattr(self.cfg, "bili_auto_browse_min_duration_seconds", 30)))
            if self.cfg is not None
            else 0
        )
        max_duration = (
            max(
                min_duration,
                int(getattr(self.cfg, "bili_auto_browse_max_duration_seconds", 1800)),
            )
            if self.cfg is not None
            else 2**31 - 1
        )
        skipped_invalid = 0
        skipped_failed = 0
        skipped_duration = 0
        skipped_relevance = 0
        skipped_cached = 0
        topic_terms = _extract_topic_terms(topic_text)
        for item in candidates:
            ref = getattr(item, "ref", None)
            source_id = str(
                getattr(ref, "source_id", "") or getattr(item, "source_id", "") or ""
            ).strip()
            if not source_id or len(source_id) < 4:
                skipped_invalid += 1
                continue
            failure_count = self._candidate_failures.get(source_id, 0)
            if failure_count >= _MAX_CANDIDATE_FAILURES:
                skipped_failed += 1
                continue
            duration_sec = int(getattr(item, "duration_sec", 0) or 0)
            if duration_sec < min_duration or duration_sec > max_duration:
                skipped_duration += 1
                logger.debug(
                    "跳过时长不合适的视频 %s（%ds，不在 %d-%ds）",
                    source_id,
                    duration_sec,
                    min_duration,
                    max_duration,
                )
                continue
            searchable = " ".join(
                str(getattr(item, field, "") or "") for field in ("title", "description", "author")
            ).casefold()
            # 标题相关性优先，按中英边界与中文二字词片匹配，避免无空格短语误杀有效候选。
            if topic_terms and not any(term in searchable for term in topic_terms):
                skipped_relevance += 1
                continue
            cache_key = f"video:{self.source_platform}:{source_id}"
            if assets is not None and assets.get_media_cache(cache_key) is not None:
                skipped_cached += 1
                continue
            chosen = item
            break
        if chosen is None:
            logger.info(
                "B 站只读候选全部被过滤 (topic=%s, total=%d, duration=%d, relevance=%d, cached=%d, failed=%d, invalid=%d)",
                clean_topic,
                len(candidates),
                skipped_duration,
                skipped_relevance,
                skipped_cached,
                skipped_failed,
                skipped_invalid,
            )
            return BrowseOutcome(BrowseStatus.EMPTY)

        try:
            source_ref = getattr(chosen, "ref", None)
            chosen_ref = SourceVideoRef(
                source_platform=self.source_platform,
                source_id=str(
                    getattr(source_ref, "source_id", "") or getattr(chosen, "source_id", "") or ""
                ),
                source_url=str(
                    getattr(chosen, "source_url", "") or getattr(source_ref, "source_url", "") or ""
                ),
            )
            report = await self.reader.read_video(
                chosen_ref,
                source_url=str(
                    getattr(chosen, "source_url", "") or getattr(chosen_ref, "source_url", "") or ""
                ),
                record_timeline=True,
            )
        except Exception as exc:
            self._candidate_failures[chosen_ref.source_id] = (
                self._candidate_failures.get(chosen_ref.source_id, 0) + 1
            )
            logger.warning("视频读取失败 (%s): %s", chosen_ref.source_id, exc)
            return self._browse_failure(exc)
        if report.budget_blocked_reason:
            return BrowseOutcome(
                BrowseStatus.BUDGET_BLOCKED,
                report=report,
                error_category=report.budget_blocked_reason,
            )
        if not report.analysis_succeeded:
            self._candidate_failures[chosen_ref.source_id] = (
                self._candidate_failures.get(chosen_ref.source_id, 0) + 1
            )
            return BrowseOutcome(
                BrowseStatus.FAILED,
                report=report,
                error_category="analysis_failed",
                retry_after_seconds=900,
            )
        self._candidate_failures.pop(chosen_ref.source_id, None)
        return BrowseOutcome(BrowseStatus.SUCCESS, report=report)

    async def browse_once(self, topic: str, *, limit: int = 5) -> BrowseOutcome:
        """公开自主浏览端口，调度器只依赖此端口。"""
        return await self.browse_by_topic(topic, limit=limit)

    async def enrich_chat(
        self,
        query_text: str,
        *,
        is_direct: bool,
        is_private: bool,
    ) -> SkillPromptInjection | None:
        if not self._is_enabled() or self.reader is None:
            return None
        bvids = await self.resolve_bvids(query_text)
        if not bvids:
            return None

        bvid = bvids[0]
        try:
            source_url = f"https://www.bilibili.com/video/{bvid}"
            report = await self.reader.read_video(
                SourceVideoRef(self.source_platform, bvid, source_url),
                source_url=source_url,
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
    "BrowseOutcome",
    "BrowseStatus",
    "build_keyframe_collage",
    "extract_keyframes_with_ffmpeg",
]
