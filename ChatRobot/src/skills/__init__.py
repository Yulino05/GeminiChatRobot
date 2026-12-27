"""可插拔领域技能包。

视频技能通过懒加载导出，避免平台动作模块仅导入中立视频协议时触发
完整技能装配，从而形成循环导入。
"""

from __future__ import annotations

from skills.base import BaseSkill, SkillCommandContext, SkillPromptInjection, SkillRegistry
from skills.star_citizen_guide import StarCitizenGuideSkill

__all__ = [
    "BaseSkill",
    "SkillCommandContext",
    "SkillPromptInjection",
    "SkillRegistry",
    "StarCitizenGuideSkill",
    "VideoReport",
    "VideoWatcherReader",
    "VideoWatcherSkill",
]


def __getattr__(name: str):
    if name in {"VideoReport", "VideoWatcherReader", "VideoWatcherSkill"}:
        from skills.video_watcher import VideoReport, VideoWatcherReader, VideoWatcherSkill

        return {
            "VideoReport": VideoReport,
            "VideoWatcherReader": VideoWatcherReader,
            "VideoWatcherSkill": VideoWatcherSkill,
        }[name]
    raise AttributeError(name)
