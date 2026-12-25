"""可插拔领域技能包：统一导出技能基类、注册中心与内置的星际公民攻略技能。"""

from skills.base import BaseSkill, SkillCommandContext, SkillPromptInjection, SkillRegistry
from skills.star_citizen_guide import StarCitizenGuideSkill
from skills.video_watcher import VideoReport, VideoWatcherReader, VideoWatcherSkill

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
