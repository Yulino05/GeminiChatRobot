"""B 站公开评论线程归属存储。

该模块只保存 B 站线程 DTO，不写入核心记忆或消息表。公开消息只携带
``public_token``，适配器在内部使用此存储恢复评论区父子关系。
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import tempfile
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger("muai.bili.thread_store")

_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class BiliThreadRef:
    """机器人在 B 站评论区登记的一条线程引用。"""

    oid: int
    bot_rpid: int
    root_rpid: int
    parent_rpid: int
    cache_key: str
    public_token: str
    created_at: int


class ThreadSnapshot(dict[str, Any]):
    """Serializable mapping snapshot with a small compatibility view for old callers."""

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            refs = self.get("_refs", ())
            return refs[key]
        return super().__getitem__(key)

    def __len__(self) -> int:
        return len(self.get("_refs", ()))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, tuple):
            return tuple(self.get("_refs", ())) == other
        return super().__eq__(other)


class BiliThreadStore:
    """以原子 JSON 文件保存有限数量的机器人评论线程。"""

    def __init__(self, path: Path, *, max_history: int = 200) -> None:
        self.path = Path(path)
        self.max_history = max(1, int(max_history))
        self._threads: list[BiliThreadRef] = []
        self.safe_mode = False
        self.restore()

    def _coerce_ref(self, raw: Any) -> BiliThreadRef | None:
        if not isinstance(raw, dict):
            return None
        try:
            ref = BiliThreadRef(
                oid=int(raw["oid"]),
                bot_rpid=int(raw.get("bot_rpid", raw.get("rpid")) or 0),
                root_rpid=int(raw["root_rpid"]),
                parent_rpid=int(raw["parent_rpid"]),
                cache_key=str(raw["cache_key"]).strip(),
                public_token=str(raw["public_token"]).strip(),
                created_at=int(raw.get("created_at", 0)),
            )
        except (KeyError, TypeError, ValueError):
            return None
        if (
            ref.oid <= 0
            or ref.bot_rpid <= 0
            or ref.root_rpid <= 0
            or ref.parent_rpid <= 0
            or not ref.cache_key
            or not ref.public_token
        ):
            return None
        return ref

    def restore(self, snapshot: Mapping[str, Any] | None = None) -> int:
        """恢复线程快照，或在未传入快照时从磁盘读取。"""

        self._threads = []
        self.safe_mode = False
        if snapshot is not None:
            try:
                payload = dict(snapshot)
                raw_threads = payload.get("threads", [])
                if not isinstance(raw_threads, list):
                    raise ValueError("invalid thread list")
                restored = [ref for raw in raw_threads if (ref := self._coerce_ref(raw)) is not None]
                if len(restored) != len(raw_threads):
                    raise ValueError("invalid thread record")
                self._threads = restored[-self.max_history :]
                return len(self._threads)
            except (ValueError, TypeError):
                self.safe_mode = True
                return 0
        if not self.path.exists():
            return 0
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or int(payload.get("schema_version", -1)) != _SCHEMA_VERSION:
                raise ValueError("unknown thread store schema")
            raw_threads = payload.get("threads", [])
            if not isinstance(raw_threads, list):
                raise ValueError("invalid thread list")
            restored = [ref for raw in raw_threads if (ref := self._coerce_ref(raw)) is not None]
            if len(restored) != len(raw_threads):
                raise ValueError("invalid thread record")
            self._threads = restored[-self.max_history :]
            self.safe_mode = False
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            self.safe_mode = True
            logger.warning("B 站线程存储读取失败，进入只读安全模式: %s", type(exc).__name__)
        return len(self._threads)

    def snapshot(self) -> Mapping[str, Any]:
        refs = tuple(self._threads)
        return ThreadSnapshot(
            {
                "schema_version": _SCHEMA_VERSION,
                "threads": [asdict(ref) for ref in refs],
                "_refs": refs,
            }
        )

    def _atomic_write(self) -> bool:
        if self.safe_mode:
            return False
        parent = self.path.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "schema_version": _SCHEMA_VERSION,
                "threads": [asdict(ref) for ref in self._threads[-self.max_history :]],
            }
            fd, temp_name = tempfile.mkstemp(
                prefix=f".{self.path.name}.", suffix=".tmp", dir=str(parent)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_name, self.path)
            finally:
                if os.path.exists(temp_name):
                    os.unlink(temp_name)
            return True
        except OSError as exc:
            self.safe_mode = True
            logger.warning("B 站线程存储原子写入失败，进入只读安全模式: %s", type(exc).__name__)
            return False

    def register(
        self,
        *,
        oid: int,
        bot_rpid: int,
        root_rpid: int,
        parent_rpid: int,
        cache_key: str,
        public_token: str | None = None,
        created_at: int | None = None,
    ) -> BiliThreadRef | None:
        """登记机器人评论线程，写入失败时返回 ``None`` 且不暴露线程。"""

        if self.safe_mode:
            return None
        clean_cache_key = str(cache_key or "").strip()
        if not clean_cache_key:
            return None
        token = str(public_token or "").strip() or f"bili-thread-{secrets.token_urlsafe(18)}"
        ref = self._coerce_ref(
            {
                "oid": oid,
                "bot_rpid": bot_rpid,
                "root_rpid": root_rpid,
                "parent_rpid": parent_rpid,
                "cache_key": clean_cache_key,
                "public_token": token,
                "created_at": int(created_at if created_at is not None else time.time()),
            }
        )
        if ref is None:
            return None
        previous = self.snapshot()
        self._threads = [item for item in self._threads if item.public_token != ref.public_token]
        self._threads.append(ref)
        self._threads = self._threads[-self.max_history :]
        if not self._atomic_write():
            self.restore(previous)
            if self.safe_mode:
                logger.error("B 站线程存储写入失败后无法回滚，保持安全模式。")
            return None
        return ref

    def get(self, bot_rpid: int) -> BiliThreadRef | None:
        value = int(bot_rpid)
        return next((ref for ref in reversed(self._threads) if ref.bot_rpid == value), None)

    def resolve_public_token(self, public_token: str) -> BiliThreadRef | None:
        token = str(public_token or "").strip()
        return next((ref for ref in reversed(self._threads) if ref.public_token == token), None)

    def owns(self, oid: int, root_rpid: int, parent_rpid: int) -> BiliThreadRef | None:
        """判断通知是否属于已登记机器人线程，并返回对应引用。"""

        oid_value = int(oid)
        root_value = int(root_rpid)
        parent_value = int(parent_rpid)
        for ref in reversed(self._threads):
            if ref.oid != oid_value:
                continue
            if ref.bot_rpid in {root_value, parent_value} or ref.root_rpid in {root_value, parent_value}:
                return ref
        return None

    def close(self) -> None:
        """保持与其他运行期存储一致的幂等关闭接口。"""

        return None
