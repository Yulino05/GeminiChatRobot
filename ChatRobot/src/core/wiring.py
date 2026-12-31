"""核心大脑默认互动工具与领域技能组合根装配模块。

职责与边界：
- 提供不可变依赖快照 `SkillWiringDeps`、`ActionWiringDeps` 与默认装配工厂
  `build_default_skill_registry(...)`、`build_default_action_registry(...)`、
  `default_skill_registry_factory(...)`、`default_action_registry_factory(...)`；
- 供 `src/main.py` 组合根显式传入 `BotBrain`，也供 `BotBrain.__init__` 在未传入自定义注册表时
  保持 100% 向后兼容默认装配；
- 严禁导入 `adapters/`、`integrations/` 或 `tools/`，保持 `core/` 单向依赖边界。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from actions import (
    ActionRegistry,
    FeedBotAction,
    KeywordStickerAction,
    MemoryRecallAction,
    RepeatPlusOneAction,
)
from core.config import Settings
from core.content_assets import FoodLexiconManager, StickerManager
from core.knowledge import KnowledgeBase, KnowledgeMaintainer
from core.llm import GeminiLLM
from core.memory import MemoryStore
from skills import SkillRegistry, StarCitizenGuideSkill, VideoWatcherSkill
from skills.video_watcher.protocols import VideoSourceClient

LocalEmbedCallback = Callable[..., Awaitable[Sequence[Sequence[float]] | None]]
LocalEmbeddingSignatureSpec = str | Callable[[], str]


@dataclass(frozen=True)
class SkillWiringDeps:
    """装配默认 `SkillRegistry` 所需的只读核心依赖集合。"""

    cfg: Settings
    llm: GeminiLLM
    memory: MemoryStore
    stickers: StickerManager
    video_source_client: VideoSourceClient | None = None
    local_embed_fn: LocalEmbedCallback | None = None
    local_embedding_signature: LocalEmbeddingSignatureSpec | None = None


@dataclass(frozen=True)
class ActionWiringDeps:
    """装配默认 `ActionRegistry` 所需的只读核心依赖集合。"""

    cfg: Settings
    memory: MemoryStore
    stickers: StickerManager
    foods: FoodLexiconManager
    knowledge: KnowledgeBase | None = None
    knowledge_maintainer: KnowledgeMaintainer | None = None


SkillRegistryFactory = Callable[[SkillWiringDeps], SkillRegistry]
ActionRegistryFactory = Callable[[ActionWiringDeps], ActionRegistry]


def build_default_skill_registry(
    *,
    cfg: Settings,
    llm: GeminiLLM,
    memory: MemoryStore,
    stickers: StickerManager,
    video_source_client: VideoSourceClient | None = None,
    local_embed_fn: LocalEmbedCallback | None = None,
    local_embedding_signature: LocalEmbeddingSignatureSpec | None = None,
) -> SkillRegistry:
    """按默认策略装配跨平台领域技能注册表（攻略 RAG + 公开视频阅读）。"""
    registry = SkillRegistry()
    registry.register(
        StarCitizenGuideSkill(
            cfg=cfg,
            llm=llm,
            memory=memory,
            stickers=stickers,
            local_embed_fn=local_embed_fn,
            local_embedding_signature=local_embedding_signature,
        )
    )
    registry.register(
        VideoWatcherSkill(
            cfg=cfg,
            llm=llm,
            memory=memory,
            client=video_source_client,
        )
    )
    return registry


def build_default_action_registry(
    *,
    cfg: Settings,
    memory: MemoryStore,
    stickers: StickerManager,
    foods: FoodLexiconManager,
    knowledge: KnowledgeBase | None = None,
    knowledge_maintainer: KnowledgeMaintainer | None = None,
) -> ActionRegistry:
    """按默认策略装配跨平台互动工具注册表（关键词贴纸、投喂、+1 复读与按需记忆召回）。"""
    registry = ActionRegistry()
    registry.register(
        KeywordStickerAction(
            rules_path=cfg.keyword_stickers_path,
            stickers=stickers,
        )
    )
    if cfg.enable_satiety:
        registry.register(
            FeedBotAction(
                foods=foods,
                stickers=stickers,
                is_enabled=lambda: cfg.enable_satiety,
            )
        )
    registry.register(RepeatPlusOneAction())
    registry.register(
        MemoryRecallAction(
            memory=memory,
            knowledge=knowledge,
            knowledge_maintainer=knowledge_maintainer,
            owner_user_ids=cfg.owner_users,
            is_enabled=lambda: cfg.enable_memory_pull_tools,
        )
    )
    return registry


def default_skill_registry_factory(deps: SkillWiringDeps) -> SkillRegistry:
    """组合根默认技能工厂：从 `SkillWiringDeps` 构建默认 `SkillRegistry`。"""
    return build_default_skill_registry(
        cfg=deps.cfg,
        llm=deps.llm,
        memory=deps.memory,
        stickers=deps.stickers,
        video_source_client=deps.video_source_client,
        local_embed_fn=deps.local_embed_fn,
        local_embedding_signature=deps.local_embedding_signature,
    )


def default_action_registry_factory(deps: ActionWiringDeps) -> ActionRegistry:
    """组合根默认互动工具工厂：从 `ActionWiringDeps` 构建默认 `ActionRegistry`。"""
    return build_default_action_registry(
        cfg=deps.cfg,
        memory=deps.memory,
        stickers=deps.stickers,
        foods=deps.foods,
        knowledge=deps.knowledge,
        knowledge_maintainer=deps.knowledge_maintainer,
    )


__all__ = [
    "ActionRegistryFactory",
    "ActionWiringDeps",
    "SkillRegistryFactory",
    "SkillWiringDeps",
    "build_default_action_registry",
    "build_default_skill_registry",
    "default_action_registry_factory",
    "default_skill_registry_factory",
]
