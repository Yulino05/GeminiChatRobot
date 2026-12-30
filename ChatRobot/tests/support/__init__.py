"""离线测试公共夹具与 Windows 临时资源清理辅助。

仅提供合成人设路径、预览/封存快捷入口和只读快照权限恢复函数，
确保功能测试与 `ChatRobot/personas/` 下的生产人设彻底解耦。
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from core.persona import InstanceManager, PresetData, SealedSnapshot

TESTS_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = TESTS_ROOT / "fixtures"
FIXTURE_PERSONAS_DIR = FIXTURES_DIR / "personas"
FIXTURE_PERSONA_ID = "synthetic_companion"
FIXTURE_INSTANCE_ID = "synthetic_main"
FIXTURE_PERSONA_PATH = FIXTURE_PERSONAS_DIR / FIXTURE_PERSONA_ID / "persona.md"


def clear_readonly_tree(root: Path) -> None:
    """递归恢复临时目录下只读文件（如 `id_snapshot.md`）的写权限，避免 Windows 清理报错。"""
    if not root.exists():
        return
    for path in [root, *root.rglob("*")]:
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass


def close_brain_databases(brain: object | None) -> None:
    """在同步测试的异常中断路径上幂等关闭 `BotBrain` 持有的本地 SQLite 连接。"""
    if brain is None:
        return
    memory = getattr(brain, "memory", None)
    if memory is not None and hasattr(memory, "close"):
        memory.close()
    kb = getattr(brain, "kb", None)
    if kb is not None and hasattr(kb, "close"):
        kb.close()


def preview_fixture_persona(instances_dir: Path | None = None) -> PresetData:
    """从 `tests/fixtures/personas/` 预览合成人设，不创建实例目录或数据库。"""
    target_instances = (
        instances_dir if instances_dir is not None else (FIXTURES_DIR / "_unused_instances")
    )
    return InstanceManager(FIXTURE_PERSONAS_DIR, target_instances).preview(FIXTURE_PERSONA_ID)


def seal_fixture_instance(
    instances_dir: Path,
    instance_id: str = FIXTURE_INSTANCE_ID,
    *,
    personas_dir: Path = FIXTURE_PERSONAS_DIR,
    persona_id: str = FIXTURE_PERSONA_ID,
) -> SealedSnapshot:
    """将合成测试人设封存到指定的临时 `instances_dir`。"""
    return InstanceManager(personas_dir, instances_dir).seal(persona_id, instance_id)


from tests.support.env_factory import StubChannelAdapter, TestEnv, make_test_env  # noqa: E402

__all__ = [
    "FIXTURES_DIR",
    "FIXTURE_INSTANCE_ID",
    "FIXTURE_PERSONAS_DIR",
    "FIXTURE_PERSONA_ID",
    "FIXTURE_PERSONA_PATH",
    "TESTS_ROOT",
    "StubChannelAdapter",
    "TestEnv",
    "clear_readonly_tree",
    "close_brain_databases",
    "make_test_env",
    "preview_fixture_persona",
    "seal_fixture_instance",
]
