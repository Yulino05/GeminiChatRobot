"""已观看视频（watched_video）客观资料读取与兴趣/知识增量学习执行器。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from core.runtime_context import RuntimeContext
from core.scheduler.learning_tasks import LEARNING_DAILY_INTERVAL_SECONDS

logger = logging.getLogger("muai.bili.scheduler")


def build_watched_video_learning_material(
    host: Any,
    bvid_ref: str,
    fallback_summary: str,
) -> str:
    """优先读取 media_cache 中的视频客观资料，缺失时退回时间线摘要。"""
    clean_ref = (bvid_ref or "").strip()
    if clean_ref:
        cache_key = clean_ref if clean_ref.startswith("video:") else f"video:bili:{clean_ref}"
        data = host.memory.assets.get_media_cache(cache_key)
        if isinstance(data, dict):
            title = str(data.get("title") or "").strip()
            author = str(data.get("author") or "").strip()
            obj_summary = str(data.get("summary") or "").strip()
            hooks = data.get("hooks") if isinstance(data.get("hooks"), list) else []
            parts = [
                f"观看视频：《{title}》（UP主：{author}）" if title else "",
                f"客观摘要：{obj_summary}" if obj_summary else "",
                f"看点：{'；'.join(str(h) for h in hooks[:4])}" if hooks else "",
            ]
            text = "\n".join(p for p in parts if p).strip()
            if text:
                return text
    return (fallback_summary or "").strip()


async def learn_from_watched_videos(
    host: Any,
    ctx: RuntimeContext,
    ts: int,
    summary: dict[str, Any],
    *,
    material_builder: Callable[[str, str], str] | None = None,
) -> None:
    """抽取近期未学习过的 watched_video 客观摘要（按 source_ref_id 去重），送入兴趣与知识维护。"""
    if not host.cfg.enable_interest_evolution and not host.cfg.enable_self_knowledge_maintenance:
        return
    since_ts = ts - 7 * LEARNING_DAILY_INTERVAL_SECONDS
    video_events = host.memory.timeline.get_recent_events(
        limit=20,
        event_types=("watched_video",),
        since_ts=since_ts,
    )
    if not video_events:
        return

    kb_caller = (
        host._make_bg_structured_caller("视频知识归档")
        if host.cfg.enable_self_knowledge_maintenance
        else None
    )
    build_material = material_builder or (
        lambda ref, fallback: build_watched_video_learning_material(host, ref, fallback)
    )
    for ev in reversed(video_events):
        ref_key = (ev.source_ref_id or "").strip() or f"tl:{ev.id}"
        if ref_key in ctx.learned_video_refs:
            continue
        cache_marker_key = f"learned_video:{ref_key}"
        if host.memory.assets.get_media_cache(cache_marker_key) is not None:
            ctx.learned_video_refs.add(ref_key)
            continue

        material = build_material(ev.source_ref_id, ev.first_person_summary)
        if not material:
            ctx.learned_video_refs.add(ref_key)
            host.memory.assets.save_media_cache(cache_marker_key, {"learned_at": ts})
            continue

        had_error = False
        if host.cfg.enable_interest_evolution:
            prev_err_ts = host.interest_service._last_error_ts
            if (
                prev_err_ts > 0
                and (ts - prev_err_ts) < host.interest_service._error_cooldown_seconds
            ):
                had_error = True
            else:
                try:
                    updated = await host.interest_service.evaluate_and_update(
                        material,
                        now_ts=ts,
                        weight=1.0,
                    )
                    if host.interest_service._last_error_ts != prev_err_ts:
                        had_error = True
                    summary["interests_updated"] += len(updated)
                    if updated:
                        logger.info(
                            "长期学习[视频兴趣] %s 更新 %d 条兴趣: %s",
                            ref_key,
                            len(updated),
                            "、".join(f"{it.topic}({it.score:.0f})" for it in updated),
                        )
                except Exception as exc:
                    had_error = True
                    logger.warning("长期学习[视频兴趣] %s 异常: %s", ref_key, exc)

        if host.cfg.enable_self_knowledge_maintenance and kb_caller is not None:
            try:
                decision, note = await host.knowledge_maintainer.process_candidate(
                    raw_content=material,
                    source_trust="medium",
                    source_ref=f"watched_video:{ref_key}",
                    llm_caller=kb_caller,
                    now_ts=ts,
                )
                if decision.rejected_reason == "empty_or_malformed_proposal":
                    had_error = True
                if note is not None:
                    summary["knowledge_notes_written"] += 1
                    logger.info(
                        "长期学习[视频知识] %s %s 笔记 %s (%s)",
                        ref_key,
                        decision.action,
                        note.id,
                        note.title,
                    )
            except Exception as exc:
                had_error = True
                logger.warning("长期学习[视频知识] %s 异常: %s", ref_key, exc)

        if not had_error:
            ctx.learned_video_refs.add(ref_key)
            host.memory.assets.save_media_cache(cache_marker_key, {"learned_at": ts})
