"""群聊与私聊斜杠指令路由器包（跨平台命名空间 ID + 可插拔技能分发）。"""

from __future__ import annotations

from core.commands.admin_cmds import _ADMIN_CMDS
from core.commands.handler import CommandContext, CommandHandler
from core.commands.memory_cmds import _OWNER_MEMORY_CMDS
from core.pacing import extract_command_text

__all__ = [
    "CommandContext",
    "CommandHandler",
    "extract_command_text",
    "_ADMIN_CMDS",
    "_OWNER_MEMORY_CMDS",
]
