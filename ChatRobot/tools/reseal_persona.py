"""独立 CLI：一键无损重封存 MUAI 人设快照（`id_snapshot.md`），绝不触碰 `memory.db`。

用法（在 ChatRobot 目录下）：
    python tools/reseal_persona.py
    python tools/reseal_persona.py --persona mumu --instance-id mumu_main --dry-run
    python tools/reseal_persona.py --persona mumu --instance-id mumu_main
"""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import stat
import sys
from typing import Any

_CHATROBOT_ROOT = Path(__file__).resolve().parent.parent
_SRC_DIR = _CHATROBOT_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from core.config import INSTANCES_DIR, PERSONAS_DIR  # noqa: E402
from core.persona.instance_manager import InstanceManager  # noqa: E402


def _compute_normalized_sha256(path: Path) -> str:
    raw = path.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def reseal_persona(
    *,
    persona_id: str = "mumu",
    instance_id: str = "mumu_main",
    personas_dir: Path | str = PERSONAS_DIR,
    instances_dir: Path | str = INSTANCES_DIR,
    dry_run: bool = False,
) -> dict[str, Any]:
    """校验新旧人设并无损刷新只读 `id_snapshot.md` 与 SHA-256 指纹（绝不修改 `memory.db`）。"""
    mgr = InstanceManager(personas_dir, instances_dir)
    # 1. 预校验蓝图语法与字段合法性
    new_preset = mgr.preview(persona_id)
    assert new_preset.source_path is not None
    new_sha256 = _compute_normalized_sha256(new_preset.source_path)

    instance_dir = Path(instances_dir) / instance_id
    snapshot_path = instance_dir / "id_snapshot.md"
    old_sha256: str | None = None
    existed = snapshot_path.is_file()

    if existed:
        old_snap = mgr.verify_snapshot(instance_id)
        old_sha256 = old_snap.sha256

    if dry_run:
        return {
            "dry_run": True,
            "persona_id": persona_id,
            "instance_id": instance_id,
            "existed": existed,
            "old_sha256": old_sha256,
            "new_sha256": new_sha256,
            "changed": old_sha256 != new_sha256,
            "snapshot_path": str(snapshot_path),
        }

    backup_path: Path | None = None
    if existed:
        backup_path = instance_dir / ".id_snapshot.md.reseal.bak"
        os.chmod(snapshot_path, stat.S_IWRITE | stat.S_IREAD)
        shutil.copy2(snapshot_path, backup_path)
        snapshot_path.unlink()

    try:
        sealed = mgr.seal(persona_id, instance_id)
        verified = mgr.verify_snapshot(instance_id)
        if backup_path is not None and backup_path.exists():
            os.chmod(backup_path, stat.S_IWRITE | stat.S_IREAD)
            backup_path.unlink()
    except Exception:
        if backup_path is not None and backup_path.exists():
            if snapshot_path.exists():
                os.chmod(snapshot_path, stat.S_IWRITE | stat.S_IREAD)
                snapshot_path.unlink()
            shutil.move(str(backup_path), str(snapshot_path))
            os.chmod(snapshot_path, stat.S_IREAD)
        raise

    return {
        "dry_run": False,
        "persona_id": persona_id,
        "instance_id": instance_id,
        "existed": existed,
        "old_sha256": old_sha256,
        "new_sha256": verified.sha256,
        "changed": old_sha256 != verified.sha256,
        "snapshot_path": str(sealed.snapshot_path),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="一键无损重封存 MUAI 实例人设快照（id_snapshot.md），绝不触碰 memory.db",
    )
    parser.add_argument("--persona", default="mumu", help="人设蓝图目录名（默认 mumu）")
    parser.add_argument("--instance-id", default="mumu_main", help="目标实例 ID（默认 mumu_main）")
    parser.add_argument("--dry-run", action="store_true", help="仅预校验与比对 SHA-256 指纹，不写入磁盘")
    args = parser.parse_args(argv)

    result = reseal_persona(
        persona_id=args.persona,
        instance_id=args.instance_id,
        dry_run=args.dry_run,
    )
    mode = "[DRY-RUN]" if result["dry_run"] else "[OK]"
    old_short = (result["old_sha256"] or "无")[:12]
    new_short = str(result["new_sha256"])[:12]
    print(
        f"{mode} persona={result['persona_id']} instance={result['instance_id']} "
        f"sha256: {old_short} -> {new_short} (changed={result['changed']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
