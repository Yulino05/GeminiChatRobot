"""跨平台通用已处理事件持久化防重存储（100% 平台无关）。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time


class ProcessedEventStore:
    """按 `(platform, event_id)` 持久化去重集合，防止进程重启后重复回复历史事件。"""

    def __init__(
        self,
        path: Path | str,
        *,
        max_entries: int = 10000,
    ) -> None:
        self.path = Path(path)
        self.max_entries = max(100, int(max_entries))
        self._entries: dict[str, int] = {}
        self.reload()

    @staticmethod
    def _make_key(platform: str, event_id: str | int) -> str:
        plat = (platform or "").strip().lower()
        eid = str(event_id).strip()
        if not plat or not eid:
            raise ValueError("platform 与 event_id 不能为空")
        return f"{plat}:{eid}"

    def reload(self) -> None:
        self._entries.clear()
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(k, str) and k:
                    try:
                        self._entries[k] = int(v)
                    except (TypeError, ValueError):
                        self._entries[k] = 0

    def _persist(self) -> None:
        if len(self._entries) > self.max_entries:
            # 按写入时间戳保留最新的 max_entries 条
            ordered = sorted(self._entries.items(), key=lambda kv: kv[1])
            self._entries = dict(ordered[-self.max_entries :])

        self.path.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(self._entries, ensure_ascii=False)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.",
            suffix=".tmp",
            dir=str(self.path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(serialized)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def contains(self, platform: str, event_id: str | int) -> bool:
        key = self._make_key(platform, event_id)
        return key in self._entries

    def mark_processed(
        self,
        platform: str,
        event_id: str | int,
        *,
        now_ts: int | None = None,
    ) -> bool:
        """标记事件已处理；若为首次记录返回 True 并原子落盘，已存在返回 False。"""
        key = self._make_key(platform, event_id)
        if key in self._entries:
            return False
        self._entries[key] = int(now_ts if now_ts is not None else time.time())
        self._persist()
        return True

    def count(self, platform: str | None = None) -> int:
        if not platform:
            return len(self._entries)
        prefix = f"{platform.strip().lower()}:"
        return sum(1 for k in self._entries if k.startswith(prefix))
