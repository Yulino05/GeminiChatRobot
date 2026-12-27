"""跨平台视频阅读器（Layer 3）：严格执行「阶段一客观事实汇总」与 media_cache 缓存。

解耦边界：
- 仅依赖 Layer 1 `integrations/bilibili/` 只读接口与 `AssetRepository.media_cache`；
- 严禁依赖 `adapters/bilibili/` 或 `core/brain.py`；
- 阶段一提示词严格保持中立客观（无猫娘人设），确保 `media_cache` 可在 QQ / B 站 / 未来微信间纯净复用。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import shutil
import subprocess
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from PIL import Image

from core.config import VIDEO_WATCHER_PROMPT_PATH
from core.media import PreparedImage, _to_rgb_white_bg
from core.memory.asset_store import AssetRepository
from core.memory.timeline_store import TimelineRepository
from platform_constants import BILI_SOURCE_PLATFORM
from skills.video_watcher.models import VideoReport
from skills.video_watcher.protocols import (
    SourceComment,
    SourceVideo,
    SourceVideoRef,
    SummaryCaller,
    VideoSourceClient,
)

logger = logging.getLogger("muai.bili.reader")

# 原生 Structured Outputs Schema（阶段一客观事实汇总，严格去人设）
VIDEO_REPORT_SUMMARY_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "summary": {"type": "STRING"},
        "hooks": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
        },
    },
    "required": ["summary", "hooks"],
}

_OBJECTIVE_SUMMARY_PROMPT = """你是一个中立、客观的视频事实整理助手（不要使用任何角色扮演、口癖或主观情绪语气）。

请严格根据下方提供的 B 站视频元数据、简介（含可能的时间轴目录）、字幕摘录与热评抽样，提炼一份简洁、准确的客观事实汇总：
1. `summary`（120~260 字）：直接陈述视频正文的具体内容与核心结论，写清主体与角色关系（谁做了什么、核心事件/笑点/反转或各要点细节），并在句尾单独简述评论区主要讨论倾向；严禁使用“字幕摘录显示”“视频围绕……展开”等空泛元描述，短视频保持精炼不凑字数。
2. `hooks`（2~4 条短句，每条 <= 35 字）：提炼最具体的看点、笑点、争议点或关键结论（写清主语与具体内容，便于后续讨论直接接话）。
3. 严格区分视频正文与评论区内容：若字幕主要是背景音乐歌词或零碎语气词，不要把歌词当成剧情，也不要把评论区玩梗误写为视频原话；信息不足时仅基于已有信息概括，严禁编造未出现的画面、台词或数据。

【视频元数据】
- 标题：{title}
- UP主：{author}
- 分区：{tname}
- 时长：{duration_sec} 秒
- 简介：{description}

【字幕摘录】
{subtitles_block}

【热评抽样】
{comments_block}
"""

_KEYFRAME_MAX_EDGE: int = 512
_KEYFRAME_JPEG_QUALITY: int = 82
_KEYFRAME_MAX_BYTES: int = 100 * 1024 * 1024
_KEYFRAME_MAX_DURATION_SEC: int = 30 * 60
_KEYFRAME_MAX_TOTAL_SECONDS: float = 30.0


def build_keyframe_collage(frame_bytes_list: Sequence[bytes], *, max_frames: int = 4) -> PreparedImage | None:
    """将最多 4 张视频关键帧拼接为单张紧凑 JPEG（2x2 或横向拼图），复用 core/media.py 视觉规范。"""
    images: list[Image.Image] = []
    for raw in list(frame_bytes_list)[: max(1, int(max_frames))]:
        if not raw:
            continue
        try:
            with Image.open(io.BytesIO(raw)) as im:
                rgb = _to_rgb_white_bg(im)
                rgb.thumbnail((_KEYFRAME_MAX_EDGE, _KEYFRAME_MAX_EDGE))
                images.append(rgb)
        except Exception:
            continue

    if not images:
        return None

    canvas: Any
    if len(images) == 1:
        canvas = images[0]
    elif len(images) == 2:
        w = sum(im.width for im in images)
        h = max(im.height for im in images)
        canvas = Image.new("RGB", (w, h), (255, 255, 255))
        canvas.paste(images[0], (0, (h - images[0].height) // 2))
        canvas.paste(images[1], (images[0].width, (h - images[1].height) // 2))
    else:
        # 2x2 网格拼图
        cell_w = max(im.width for im in images)
        cell_h = max(im.height for im in images)
        canvas = Image.new("RGB", (cell_w * 2, cell_h * 2), (255, 255, 255))
        positions = [(0, 0), (cell_w, 0), (0, cell_h), (cell_w, cell_h)]
        for frame_image, (px, py) in zip(images[:4], positions, strict=False):
            canvas.paste(
                frame_image,
                (
                    px + (cell_w - frame_image.width) // 2,
                    py + (cell_h - frame_image.height) // 2,
                ),
            )

    out = io.BytesIO()
    canvas.save(out, format="JPEG", quality=_KEYFRAME_JPEG_QUALITY, optimize=True)
    data = out.getvalue()
    return PreparedImage(
        data=data,
        mime_type="image/jpeg",
        source_url="ffmpeg:keyframes",
        sha256=hashlib.sha256(data).hexdigest(),
    )


def extract_keyframes_with_ffmpeg(
    media_source: str,
    *,
    duration_sec: int = 0,
    max_frames: int = 4,
    timeout_seconds: float = 15.0,
    max_bytes: int = _KEYFRAME_MAX_BYTES,
    max_duration_sec: int = _KEYFRAME_MAX_DURATION_SEC,
) -> PreparedImage | None:
    """Tier 2 可选关键帧抽取：未安装 ffmpeg 或抽取失败时静默返回 None 自动降级。"""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not media_source:
        return None
    media_path = Path(media_source)
    if not media_path.is_file() or media_path.stat().st_size > max(1, int(max_bytes)):
        return None
    if duration_sec > max(1, int(max_duration_sec)):
        return None

    count = max(1, min(4, int(max_frames)))
    started = time.monotonic()
    if duration_sec > 8:
        step = duration_sec / (count + 1)
        timestamps = [max(1, int(step * (i + 1))) for i in range(count)]
    else:
        timestamps = [1]

    frame_bytes: list[bytes] = []
    try:
        with tempfile.TemporaryDirectory() as td:
            for idx, ts in enumerate(timestamps):
                out_path = Path(td) / f"frame_{idx}.jpg"
                cmd = [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-ss",
                    str(ts),
                    "-i",
                    media_source,
                    "-frames:v",
                    "1",
                    "-q:v",
                    "5",
                    "-y",
                    str(out_path),
                ]
                remaining = max(0.1, float(timeout_seconds) - (time.monotonic() - started))
                proc = subprocess.run(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=min(remaining, _KEYFRAME_MAX_TOTAL_SECONDS),
                    check=False,
                )
                if proc.returncode == 0 and out_path.is_file():
                    frame_bytes.append(out_path.read_bytes())
    except Exception as exc:
        logger.debug("Tier 2 ffmpeg 关键帧抽取失败，已自动降级: %s", exc)
        return None

    collage = build_keyframe_collage(frame_bytes, max_frames=count)
    if collage is not None and len(collage.data) > 8 * 1024 * 1024:
        return None
    return collage


_SUBTITLE_MAX_CHARS: int = 3500
_SUBTITLE_HEAD_CHARS: int = 1400
_SUBTITLE_MID_CHARS: int = 1100
_SUBTITLE_TAIL_CHARS: int = 1000
_DESCRIPTION_MAX_CHARS: int = 500


def sample_long_subtitles(
    subtitles_text: str,
    *,
    max_chars: int = _SUBTITLE_MAX_CHARS,
    head_chars: int = _SUBTITLE_HEAD_CHARS,
    mid_chars: int = _SUBTITLE_MID_CHARS,
    tail_chars: int = _SUBTITLE_TAIL_CHARS,
) -> str:
    """长字幕（> 3500 字）按前 1400 + 中段 1100 + 尾段 1000 均匀抽样，覆盖全片脉络且 0 额外 Token。"""
    text = subtitles_text or ""
    if len(text) <= max_chars:
        return text
    total = len(text)
    head = text[:head_chars]
    mid_start = max(head_chars, (total - mid_chars) // 2)
    mid_end = min(total - tail_chars, mid_start + mid_chars)
    if mid_end <= mid_start:
        mid_start = head_chars
        mid_end = min(total, head_chars + mid_chars)
    mid = text[mid_start:mid_end]
    tail = text[-tail_chars:] if tail_chars > 0 else ""
    return f"{head}\n…（中段抽样）…\n{mid}\n…（尾段抽样）…\n{tail}"


def _load_objective_prompt_template(prompt_path: Path | str | None = None) -> str:
    """热读取 prompts/skills/video_watcher.md，缺失或读取失败时安全回退内置模板。"""
    path = Path(prompt_path) if prompt_path is not None else VIDEO_WATCHER_PROMPT_PATH
    try:
        if path.is_file():
            content = path.read_text(encoding="utf-8").strip()
            if content and "{title}" in content and "{subtitles_block}" in content:
                return content
    except OSError as exc:
        logger.debug("读取视频阅读提示词失败，回退内置模板 (%s): %s", path, exc)
    return _OBJECTIVE_SUMMARY_PROMPT


def _format_objective_prompt(
    info: SourceVideo,
    subtitles: Sequence[str],
    comments: Sequence[SourceComment],
    *,
    prompt_path: Path | str | None = None,
) -> str:
    raw_sub = "\n".join(subtitles) if subtitles else "（无可用字幕）"
    sub_block = sample_long_subtitles(raw_sub) if subtitles else raw_sub
    cmt_block = (
        "\n".join(f"- [赞 {c.likes}] {c.content}" for c in comments[:8])
        if comments
        else "（无热评抽样）"
    )
    tpl = _load_objective_prompt_template(prompt_path)
    return tpl.format(
        title=info.title or info.ref.source_id,
        author=info.author or "未知UP主",
        tname="未分区",
        duration_sec=info.duration_sec,
        description=(info.description or "无")[:_DESCRIPTION_MAX_CHARS],
        subtitles_block=sub_block,
        comments_block=cmt_block,
    )


def _fallback_metadata_summary(
    info: SourceVideo,
    comments: Sequence[SourceComment],
) -> tuple[str, tuple[str, ...]]:
    desc = (info.description or "").strip()[:140]
    base = f"视频《{info.title}》（UP主：{info.author or '未知'}，时长 {info.duration_sec} 秒）"
    summary = f"{base}。简介：{desc}" if desc else f"{base}。"
    hooks = tuple(c.content[:30] for c in comments[:2] if c.content.strip())
    return summary, hooks


class VideoWatcherReader:
    """B 站视频两段式管线的阶段一执行器：查缓存 → Tier 1/2 抽取 → 客观汇总 → 写回 media_cache。"""

    def __init__(
        self,
        *,
        client: VideoSourceClient,
        assets: AssetRepository | None = None,
        timeline: TimelineRepository | None = None,
        summary_caller: SummaryCaller | None = None,
        llm_timeout_seconds: float = 20.0,
        prompt_path: Path | str | None = None,
    ) -> None:
        self.client = client
        self.assets = assets
        self.timeline = timeline
        self._summary_caller = summary_caller
        self.llm_timeout_seconds = max(3.0, float(llm_timeout_seconds))
        self.prompt_path: Path = Path(prompt_path) if prompt_path is not None else VIDEO_WATCHER_PROMPT_PATH

    async def read_video(
        self,
        ref: SourceVideoRef | str,
        *,
        source_url: str = "",
        video_focus: str = "details_and_mood",
        record_timeline: bool = True,
        allow_tier2_keyframes: bool = False,
        tier2_media_source: str = "",
    ) -> VideoReport:
        if isinstance(ref, str):
            clean_id = ref.strip()
            if not clean_id:
                raise ValueError("source_id 不能为空")
            source_ref = SourceVideoRef(BILI_SOURCE_PLATFORM, clean_id)
        else:
            source_ref = ref
        if not source_ref.source_id.strip():
            raise ValueError("source_id 不能为空")

        cache_key = f"video:{source_ref.source_platform}:{source_ref.source_id}"
        if self.assets is not None:
            cached = self.assets.get_media_cache(cache_key)
            if cached is not None:
                return VideoReport.from_cache_payload(cached)

        info = await self.client.get_video(source_ref)
        try:
            subtitles = await self.client.get_subtitles(source_ref)
        except Exception as exc:
            logger.warning("视频字幕读取失败 (%s): %s", source_ref.source_id, type(exc).__name__)
            if self._summary_caller is not None:
                raise
            subtitles = []
        try:
            comments = await self.client.get_comments(source_ref, limit=8)
        except Exception as exc:
            logger.warning("视频热评读取失败 (%s): %s", source_ref.source_id, type(exc).__name__)
            if self._summary_caller is not None:
                raise
            comments = []

        # Tier 2 可选 ffmpeg 关键帧（仅在无字幕且显式允许时尝试，未装 ffmpeg 自动降级）
        keyframe_images: list[PreparedImage] = []
        if allow_tier2_keyframes and not subtitles and tier2_media_source:
            collage = await asyncio.to_thread(
                extract_keyframes_with_ffmpeg,
                tier2_media_source,
                duration_sec=info.duration_sec,
            )
            if collage is not None:
                keyframe_images.append(collage)

        tier_used = (
            "tier2_keyframes"
            if keyframe_images
            else (
                "tier1_subtitle_comments"
                if subtitles
                else ("tier1_comments" if comments else "tier0_metadata")
            )
        )

        summary_text = ""
        hooks: tuple[str, ...] = ()
        analysis_succeeded = self._summary_caller is None
        if self._summary_caller is not None:
            prompt = _format_objective_prompt(
                info,
                subtitles,
                comments,
                prompt_path=self.prompt_path,
            )
            try:
                raw = await asyncio.wait_for(
                    self._summary_caller(prompt, VIDEO_REPORT_SUMMARY_SCHEMA, keyframe_images),
                    timeout=self.llm_timeout_seconds,
                )
                if isinstance(raw, dict):
                    summary_text = str(raw.get("summary") or "").strip()
                    raw_hooks = raw.get("hooks") or []
                    if isinstance(raw_hooks, list):
                        hooks = tuple(
                            str(h).strip()[:40] for h in raw_hooks if str(h).strip()
                        )[:3]
                elif isinstance(raw, str) and raw.strip():
                    summary_text = raw.strip()[:260]
                analysis_succeeded = bool(summary_text)
            except Exception as exc:
                logger.warning("视频客观汇总 LLM 调用失败，降级为标题+简介 (%s): %s", source_ref.source_id, exc)
                analysis_succeeded = False

        if not summary_text:
            summary_text, hooks = _fallback_metadata_summary(info, comments)
            tier_used = "tier0_metadata"

        report = VideoReport(
            source_id=info.ref.source_id,
            title=info.title or info.ref.source_id,
            author=info.author or "未知UP主",
            duration_sec=info.duration_sec,
            tier_used=tier_used,
            source_url=(source_url or info.source_url or info.ref.source_url),
            summary=summary_text,
            hooks=hooks,
            video_focus=video_focus,
            source_platform=info.ref.source_platform,
            analysis_succeeded=analysis_succeeded,
        )

        if analysis_succeeded and self.assets is not None:
            self.assets.save_media_cache(report.cache_key, report.to_cache_payload())

        if analysis_succeeded and record_timeline and self.timeline is not None:
            try:
                self.timeline.add_event(
                    event_type="watched_video",
                    first_person_summary=report.to_timeline_summary(),
                    sanitized_source_platform="public",
                    source_ref_id=report.cache_key,
                    mood_tag="video",
                )
            except Exception as exc:
                logger.debug("写入 watched_video 时间线失败（已忽略）: %s", exc)

        return report

    async def read_bili_video(
        self,
        bvid: str,
        *,
        source_url: str = "",
        video_focus: str = "details_and_mood",
        record_timeline: bool = True,
    ) -> VideoReport:
        """迁移期间保留的 B 站兼容入口。"""
        return await self.read_video(
            SourceVideoRef(BILI_SOURCE_PLATFORM, bvid, source_url),
            source_url=source_url,
            video_focus=video_focus,
            record_timeline=record_timeline,
        )
