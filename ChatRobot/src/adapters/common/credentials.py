"""跨平台通用凭证存储：原子读写本地 JSON 凭证文件与过期检测（100% 平台无关）。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any


class JsonCredentialStore:
    """将平台凭证以 JSON 原子写入 `runtime/<platform>_credentials.json`。"""

    def __init__(
        self,
        path: Path | str,
        *,
        expiry_field: str = "expires_at",
    ) -> None:
        self.path = Path(path)
        self.expiry_field = expiry_field

    def exists(self) -> bool:
        return self.path.is_file()

    def load(self) -> dict[str, Any] | None:
        if not self.path.is_file():
            return None
        try:
            raw = self.path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except (OSError, json.JSONDecodeError):
            return None

    def save(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            raise TypeError("凭证数据必须为 dict")
        payload = dict(data)
        payload.setdefault("updated_at", int(time.time()))

        self.path.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(payload, ensure_ascii=False, indent=2)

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

    def clear(self) -> bool:
        if not self.path.is_file():
            return False
        try:
            self.path.unlink()
            return True
        except OSError:
            return False

    def is_expired(
        self,
        data: dict[str, Any] | None = None,
        *,
        now_ts: float | None = None,
        leeway_seconds: float = 0.0,
    ) -> bool:
        payload = data if data is not None else self.load()
        if not payload:
            return True
        raw_exp = payload.get(self.expiry_field)
        if raw_exp is None:
            return False
        try:
            exp_val = float(raw_exp)
        except (TypeError, ValueError):
            return False
        if exp_val <= 0:
            return False
        now = float(now_ts if now_ts is not None else time.time())
        return (now + max(0.0, float(leeway_seconds))) >= exp_val
