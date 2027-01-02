"""后台任务执行器子包：周期学习、视频学习、B 站自主浏览与本地感知维护。"""

from __future__ import annotations

from core.scheduler.bili_browse import (
    BILI_BROWSE_FAILURE_BACKOFF_SECONDS,
    run_bili_auto_browse_tick,
)
from core.scheduler.learning_tasks import (
    LEARNING_DAILY_INTERVAL_SECONDS,
    LEARNING_MEDIA_PLACEHOLDERS,
    LEARNING_SNIPPET_MAX_MESSAGES,
    format_desensitized_group_snippet,
    resolve_primary_owner_dm_target,
    run_learning_tick,
    run_sleep_consolidation_if_sleeping,
)
from core.scheduler.perception_maintenance import run_local_perception_maintenance_tick
from core.scheduler.video_learning import (
    build_watched_video_learning_material,
    learn_from_watched_videos,
)

__all__ = [
    "BILI_BROWSE_FAILURE_BACKOFF_SECONDS",
    "LEARNING_DAILY_INTERVAL_SECONDS",
    "LEARNING_MEDIA_PLACEHOLDERS",
    "LEARNING_SNIPPET_MAX_MESSAGES",
    "build_watched_video_learning_material",
    "format_desensitized_group_snippet",
    "learn_from_watched_videos",
    "resolve_primary_owner_dm_target",
    "run_bili_auto_browse_tick",
    "run_learning_tick",
    "run_local_perception_maintenance_tick",
    "run_sleep_consolidation_if_sleeping",
]
