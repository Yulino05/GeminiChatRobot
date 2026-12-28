"""解耦互动工具层：统一定义上下文、工具基类与分发/Function Calling 注册中心。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from google.genai import types

from core.identifiers import (
    ExternalMessageId,
    SessionId,
    UserId,
    extract_platform,
    extract_raw_id,
    make_session_id,
    make_user_id,
)

logger = logging.getLogger(__name__)


@dataclass
class ActionContext:
    """互动工具执行上下文（通过回调注入运行时能力，与主程序解耦）。"""

    session_id: SessionId
    target_id: str
    user_id: UserId
    self_id: UserId
    text: str
    is_private: bool
    platform: str = ""
    at_user_ids: list[UserId] = field(default_factory=list)
    is_at_bot: bool = False
    has_images: bool = False
    has_pending_burst: bool = False
    is_direct_signal: bool = False
    is_public_channel: bool = False

    # 运行时配置快照与能力回调
    command_prefix: str = "暮暮"
    base_reply_probability: float = 0.0
    repeat_plus_one_probability: float = 0.0
    send_text: Callable[..., Awaitable[ExternalMessageId | None]] | None = None
    send_image: Callable[..., Awaitable[ExternalMessageId | None]] | None = None
    get_session_lock: Callable[[SessionId], asyncio.Lock] | None = None
    is_muted: Callable[[SessionId], bool] | None = None
    can_reply: Callable[[SessionId, bool], bool] | None = None
    mark_cooldown: Callable[[SessionId], None] | None = None
    record_reply_sent: Callable[[SessionId, bool], None] | None = None
    save_assistant_message: (
        Callable[[SessionId, ExternalMessageId | None, UserId, str], None] | None
    ) = None
    resolve_nickname_to_user_id: Callable[[SessionId, str], UserId | None] | None = None
    # 兼容旧版回调字段名
    resolve_nickname_to_qq: Callable[[SessionId, str], UserId | None] | None = None
    feed_bot: Callable[[str, SessionId], dict[str, Any]] | None = None
    spawn_task: Callable[[Awaitable[Any]], Any] | None = None

    def __post_init__(self) -> None:
        plat = self.platform or extract_platform(self.session_id, default="qq")
        self.platform = plat
        self.session_id = make_session_id(plat, self.session_id, is_private=self.is_private)
        self.target_id = (
            extract_raw_id(self.target_id)
            if str(self.target_id)
            else extract_raw_id(self.session_id)
        )
        self.user_id = make_user_id(plat, self.user_id)
        self.self_id = make_user_id(plat, self.self_id)
        self.at_user_ids = [make_user_id(plat, u) for u in self.at_user_ids]
        if self.resolve_nickname_to_user_id is None and self.resolve_nickname_to_qq is not None:
            self.resolve_nickname_to_user_id = self.resolve_nickname_to_qq


class ActionTool:
    """可插拔互动工具基类：按需覆写本地分发或 AI Function Calling 钩子。"""

    name: str = "unnamed_action"

    def try_handle(self, ctx: ActionContext) -> bool:
        return False

    def on_bot_replied(self, session_id: SessionId) -> None:
        """机器人通过其他路径发言后的回调。"""

    def reset_session(self, session_id: SessionId) -> None:
        """会话静音或清空上下文时重置内部状态。"""

    def get_ai_tool_declarations(self) -> list[types.FunctionDeclaration]:
        return []

    def supports_ai_tool(self, func_name: str) -> bool:
        return False

    async def execute_ai_tool(
        self,
        func_name: str,
        args: dict[str, Any],
        ctx: ActionContext,
        *,
        fallback_text: str = "",
    ) -> dict[str, Any]:
        return {"ok": False, "error": f"工具 {self.name} 未实现 {func_name}"}


class ActionRegistry:
    """工具注册中心，统一路由本地分发与 AI Function Calling。"""

    def __init__(self) -> None:
        self._tools: list[ActionTool] = []

    def register(self, tool: ActionTool) -> None:
        self._tools.append(tool)

    def list_tool_names(self) -> list[str]:
        return [t.name for t in self._tools]

    def dispatch(self, ctx: ActionContext) -> bool:
        for tool in self._tools:
            try:
                if tool.try_handle(ctx):
                    return True
            except Exception as exc:
                logger.exception("本地互动工具 %s 执行异常: %s", tool.name, exc)
        return False

    def notify_bot_replied(self, session_id: SessionId) -> None:
        for tool in self._tools:
            try:
                tool.on_bot_replied(session_id)
            except Exception as exc:
                logger.warning("通知工具 %s 机器人已回复失败: %s", tool.name, exc)

    def reset_session(self, session_id: SessionId) -> None:
        for tool in self._tools:
            try:
                tool.reset_session(session_id)
            except Exception as exc:
                logger.warning("重置工具 %s 会话状态失败: %s", tool.name, exc)

    def get_ai_tool_declarations(self) -> list[types.FunctionDeclaration]:
        decls: list[types.FunctionDeclaration] = []
        for tool in self._tools:
            try:
                decls.extend(tool.get_ai_tool_declarations())
            except Exception as exc:
                logger.warning("构建工具 %s 的 AI 声明失败: %s", tool.name, exc)
        return decls

    async def execute_ai_tool(
        self,
        func_name: str,
        args: dict[str, Any],
        ctx: ActionContext,
        *,
        fallback_text: str = "",
    ) -> dict[str, Any]:
        for tool in self._tools:
            if tool.supports_ai_tool(func_name):
                try:
                    return await tool.execute_ai_tool(
                        func_name,
                        args,
                        ctx,
                        fallback_text=fallback_text,
                    )
                except Exception as exc:
                    logger.exception("执行 AI 工具 %s.%s 失败: %s", tool.name, func_name, exc)
                    return {"ok": False, "error": str(exc)}
        return {"ok": False, "error": f"未找到已注册的 AI 工具: {func_name}"}
