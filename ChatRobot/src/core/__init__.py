"""及其猫核心大脑包（全平台共用：LLM、记忆、知识库、注意力、人设资产与统一事件编排）。"""

from core.changelog_tool import get_current_version
from core.config import BASE_DIR, Settings, settings
from core.protocol import IncomingMessage, PlatformAdapter

__version__: str = get_current_version()

__all__ = [
    "BASE_DIR",
    "IncomingMessage",
    "PlatformAdapter",
    "Settings",
    "__version__",
    "get_current_version",
    "settings",
]
