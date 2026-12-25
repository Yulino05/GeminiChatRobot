"""及其猫聊天机器人（版本号自动同步自仓库 docs/UPDATELOG.md）。"""

try:
    from .core.changelog_tool import get_current_version
except ImportError:
    from core.changelog_tool import get_current_version

__version__: str = get_current_version()

__all__ = ["__version__", "get_current_version"]
