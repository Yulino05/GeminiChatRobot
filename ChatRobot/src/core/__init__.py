"""MUAI（暮暮）核心大脑包（全平台共用：LLM、模块化记忆层、可插拔技能协议、注意力、人设资产与统一事件编排）。"""

from core.changelog_tool import get_current_version
from core.config import BASE_DIR, Settings, settings
from core.identifiers import (
    SessionId,
    UserId,
    extract_platform,
    extract_raw_id,
    is_private_session_id,
    make_dm_session_id_for_user,
    make_session_id,
    make_user_id,
    normalize_session_id,
    normalize_user_id,
)
from core.protocol import (
    ChannelAdapter,
    ExecutionResult,
    IncomingMessage,
    PlatformAdapter,
    PublishDecision,
    PublishGate,
    SessionScope,
    TaskSchedule,
)

__version__: str = get_current_version()

__all__ = [
    "BASE_DIR",
    "ChannelAdapter",
    "ExecutionResult",
    "IncomingMessage",
    "PlatformAdapter",
    "PublishDecision",
    "PublishGate",
    "SessionId",
    "SessionScope",
    "Settings",
    "TaskSchedule",
    "UserId",
    "__version__",
    "extract_platform",
    "extract_raw_id",
    "get_current_version",
    "is_private_session_id",
    "make_dm_session_id_for_user",
    "make_session_id",
    "make_user_id",
    "normalize_session_id",
    "normalize_user_id",
    "settings",
]
