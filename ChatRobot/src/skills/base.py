"""可插拔技能系统基类与注册中心（Skill Architecture）。

领域知识、专属斜杠指令与对话上下文增强能力通过继承 `BaseSkill` 接入 `SkillRegistry`，
使 `core/` 大脑保持对具体游戏/业务领域的零耦合。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from core.identifiers import ExternalMessageId, ExternalMessageIdInput, SessionId, UserId

logger = logging.getLogger(__name__)


@dataclass
class SkillCommandContext:
    """技能处理斜杠指令时的标准化上下文。"""

    session_id: SessionId
    target_id: str
    user_id: UserId
    self_id: UserId
    message_id: ExternalMessageIdInput
    nickname: str
    is_private: bool
    is_admin: bool
    command_prefix: str
    speaker_card: str
    reply: Callable[[str], Awaitable[ExternalMessageId | None]]
    on_reply_increment: Callable[[], None]


@dataclass
class SkillPromptInjection:
    """技能在日常对话命中时向大模型注入的上下文与采样策略。"""

    skill_name: str
    context_block: str
    length_guidance: str = ""
    temperature: float | None = None
    min_max_output_tokens: int = 600
    disable_bubble_split: bool = True
    disable_stickers_and_tools: bool = True


class BaseSkill:
    """可插拔领域技能抽象基类。"""

    name: str = "unnamed_skill"
    display_name: str = "未命名技能"

    async def on_startup(self) -> None:
        """机器人启动时的异步初始化钩子（如增量建立索引）。"""

    async def on_shutdown(self) -> None:
        """机器人关闭时的资源释放钩子。"""

    async def try_handle_command(self, cmd: str, ctx: SkillCommandContext) -> bool:
        """尝试消费一条斜杠指令；已处理返回 True。"""
        return False

    async def enrich_chat(
        self,
        query_text: str,
        *,
        is_direct: bool,
        is_private: bool,
    ) -> SkillPromptInjection | None:
        """在常规对话前按需检索并注入技能上下文；未命中返回 None。"""
        return None

    def get_help_hint(self, prefix: str) -> str:
        """返回展示在 `/帮助` 菜单中的简短指令说明。"""
        return ""

    def get_admin_command_names(self, prefix: str) -> list[str]:
        """返回展示在管理员帮助栏中的管理指令列表。"""
        return []

    def get_status_lines(self) -> list[str]:
        """返回展示在 `/状态` 面板中的技能状态摘要行。"""
        return []


class SkillRegistry:
    """技能注册与调度中心。"""

    def __init__(self) -> None:
        self._skills: list[BaseSkill] = []

    def register(self, skill: BaseSkill) -> None:
        self._skills.append(skill)

    def get_skill(self, name: str) -> BaseSkill | None:
        for skill in self._skills:
            if skill.name == name:
                return skill
        return None

    def list_skills(self) -> list[BaseSkill]:
        return list(self._skills)

    def list_skill_names(self) -> list[str]:
        return [s.name for s in self._skills]

    async def startup_all(self) -> None:
        for skill in self._skills:
            try:
                await skill.on_startup()
            except Exception as exc:
                logger.exception("技能 %s 启动初始化异常: %s", skill.name, exc)

    async def shutdown_all(self) -> None:
        for skill in self._skills:
            try:
                await skill.on_shutdown()
            except Exception as exc:
                logger.warning("技能 %s 关闭资源异常: %s", skill.name, exc)

    async def dispatch_command(self, cmd: str, ctx: SkillCommandContext) -> bool:
        for skill in self._skills:
            try:
                if await skill.try_handle_command(cmd, ctx):
                    return True
            except Exception as exc:
                logger.exception("技能 %s 处理指令 %r 异常: %s", skill.name, cmd, exc)
        return False

    async def enrich_chat(
        self,
        query_text: str,
        *,
        is_direct: bool,
        is_private: bool,
    ) -> SkillPromptInjection | None:
        for skill in self._skills:
            try:
                inj = await skill.enrich_chat(
                    query_text,
                    is_direct=is_direct,
                    is_private=is_private,
                )
                if inj is not None and inj.context_block:
                    return inj
            except Exception as exc:
                logger.warning("技能 %s 对话上下文检索异常: %s", skill.name, exc)
        return None

    def collect_help_hints(self, prefix: str) -> list[str]:
        hints: list[str] = []
        for skill in self._skills:
            hint = skill.get_help_hint(prefix).strip()
            if hint:
                hints.append(hint)
        return hints

    def collect_admin_commands(self, prefix: str) -> list[str]:
        cmds: list[str] = []
        for skill in self._skills:
            cmds.extend(skill.get_admin_command_names(prefix))
        return cmds

    def collect_status_lines(self) -> list[str]:
        lines: list[str] = []
        for skill in self._skills:
            lines.extend(skill.get_status_lines())
        return lines
