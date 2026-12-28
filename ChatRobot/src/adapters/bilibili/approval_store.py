"""B 站真实发评人工审批队列持久化存储（`runtime/bili_approval_queue.json`）。

职责与边界：
- 保存 `BILI_DRY_RUN=false` 时待主人人工审批的评论回复与自主主评论草稿；
- B 站专属线程参数（`oid`、`root`、`parent`、`sender_mid`）仅保存在此适配器侧 JSON 中，
  绝不写入核心 SQLite 表，本模块也不依赖 `core`；
- 待审（`pending`）容量上限固定为 `MAX_PENDING_APPROVALS = 20`，超出时拒绝新草稿入队；
- 读取、入队、审批或重启恢复时按 `expires_at` 惰性标记过期条目为 `expired`，原子落盘。
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger("muai.bili.approval_store")

_SCHEMA_VERSION = 1
_APPROVAL_ID_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_APPROVAL_ID_LENGTH = 6

MAX_PENDING_APPROVALS: int = 20
DEFAULT_APPROVAL_TTL_SECONDS: int = 21600

ApprovalKind = Literal["reply", "main_comment"]
ApprovalStatus = Literal["pending", "sent", "rejected", "expired", "failed"]

_VALID_KINDS: frozenset[str] = frozenset({"reply", "main_comment"})
_VALID_STATUSES: frozenset[str] = frozenset({"pending", "sent", "rejected", "expired", "failed"})
_PUBLIC_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@dataclass(frozen=True)
class BiliApprovalItem:
    """单条 B 站人工审批草稿记录。"""

    approval_id: str
    kind: ApprovalKind
    oid: int
    root: int
    parent: int
    sender_mid: str
    text: str
    cache_key: str
    target_hint: str
    created_at: int
    expires_at: int
    status: ApprovalStatus = "pending"
    updated_at: int = 0
    sent_rpid: int = 0
    failure_reason: str = ""
    public_token: str = ""


class BiliApprovalStore:
    """以原子 JSON 文件管理 B 站待审评论队列。"""

    def __init__(
        self,
        path: Path,
        *,
        max_pending: int = MAX_PENDING_APPROVALS,
        max_history: int = 200,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.path = Path(path)
        self.max_pending = max(1, int(max_pending))
        self.max_history = max(self.max_pending, int(max_history))
        self._clock = clock or time.time
        self._items: list[BiliApprovalItem] = []
        self.safe_mode = False
        self.restore()

    def _now(self, now_ts: int | None = None) -> int:
        return int(now_ts if now_ts is not None else self._clock())

    @staticmethod
    def _normalize_id(approval_id: str) -> str:
        return str(approval_id or "").strip().upper()

    def _new_approval_id(self) -> str:
        existing = {item.approval_id for item in self._items}
        for _ in range(64):
            candidate = "".join(
                secrets.choice(_APPROVAL_ID_ALPHABET) for _ in range(_APPROVAL_ID_LENGTH)
            )
            if candidate not in existing:
                return candidate
        return secrets.token_hex(4).upper()

    def _coerce_item(self, raw: Any) -> BiliApprovalItem | None:
        if not isinstance(raw, dict):
            return None
        try:
            approval_id = self._normalize_id(str(raw["approval_id"]))
            kind_raw = str(raw["kind"]).strip()
            status_raw = str(raw.get("status", "pending")).strip()
            oid = int(raw["oid"])
            root = int(raw.get("root", 0) or 0)
            parent = int(raw.get("parent", 0) or 0)
            sender_mid = str(raw.get("sender_mid", "") or "").strip()
            text = str(raw["text"]).strip()
            cache_key = str(raw.get("cache_key", "") or "").strip()
            target_hint = str(raw.get("target_hint", "") or "").strip()
            created_at = int(raw["created_at"])
            expires_at = int(raw["expires_at"])
            updated_at = int(raw.get("updated_at", created_at) or created_at)
            sent_rpid = int(raw.get("sent_rpid", 0) or 0)
            failure_reason = str(raw.get("failure_reason", "") or "").strip()
            raw_pub_tok = raw.get("public_token", "")
            public_token = "" if raw_pub_tok is None else str(raw_pub_tok).strip()
        except (KeyError, TypeError, ValueError):
            return None

        if (
            not approval_id
            or kind_raw not in _VALID_KINDS
            or status_raw not in _VALID_STATUSES
            or oid <= 0
            or root < 0
            or parent < 0
            or not text
            or created_at <= 0
            or expires_at <= 0
            or (public_token and not _PUBLIC_TOKEN_RE.fullmatch(public_token))
        ):
            return None

        kind: ApprovalKind = "main_comment" if kind_raw == "main_comment" else "reply"
        status: ApprovalStatus = status_raw  # type: ignore[assignment]
        return BiliApprovalItem(
            approval_id=approval_id,
            kind=kind,
            oid=oid,
            root=root,
            parent=parent,
            sender_mid=sender_mid,
            text=text,
            cache_key=cache_key,
            target_hint=target_hint,
            created_at=created_at,
            expires_at=expires_at,
            status=status,
            updated_at=updated_at,
            sent_rpid=sent_rpid,
            failure_reason=failure_reason,
            public_token=public_token,
        )

    def _trim_history(self) -> None:
        if len(self._items) <= self.max_history:
            return
        pending = [item for item in self._items if item.status == "pending"]
        terminal = [item for item in self._items if item.status != "pending"]
        keep_terminal_count = max(0, self.max_history - len(pending))
        kept_terminal_ids = (
            {item.approval_id for item in terminal[-keep_terminal_count:]}
            if keep_terminal_count > 0
            else set()
        )
        self._items = [
            item
            for item in self._items
            if item.status == "pending" or item.approval_id in kept_terminal_ids
        ]

    def snapshot(self) -> Mapping[str, Any]:
        return {
            "schema_version": _SCHEMA_VERSION,
            "items": [asdict(item) for item in self._items],
        }

    def _atomic_write(self) -> bool:
        if self.safe_mode:
            return False
        parent = self.path.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
            self._trim_history()
            payload = {
                "schema_version": _SCHEMA_VERSION,
                "items": [asdict(item) for item in self._items],
            }
            fd, temp_name = tempfile.mkstemp(
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                dir=str(parent),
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
            logger.warning("B 站审批队列原子写入失败，进入安全拒绝模式: %s", type(exc).__name__)
            return False

    def restore(
        self,
        snapshot: Mapping[str, Any] | None = None,
        *,
        now_ts: int | None = None,
    ) -> int:
        """从内存快照或磁盘 JSON 恢复审批队列，并惰性标记已过期条目。"""
        self._items = []
        self.safe_mode = False
        if snapshot is not None:
            try:
                payload = dict(snapshot)
                raw_items = payload.get("items", [])
                if not isinstance(raw_items, list):
                    raise ValueError("invalid approval item list")
                restored = [
                    item for raw in raw_items if (item := self._coerce_item(raw)) is not None
                ]
                if len(restored) != len(raw_items):
                    raise ValueError("invalid approval item record")
                self._items = restored
                self._trim_history()
                return len(self._items)
            except (TypeError, ValueError):
                self.safe_mode = True
                return 0

        if not self.path.exists():
            return 0
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if (
                not isinstance(payload, dict)
                or int(payload.get("schema_version", -1)) != _SCHEMA_VERSION
            ):
                raise ValueError("unknown approval store schema")
            raw_items = payload.get("items", [])
            if not isinstance(raw_items, list):
                raise ValueError("invalid approval item list")
            restored = [item for raw in raw_items if (item := self._coerce_item(raw)) is not None]
            if len(restored) != len(raw_items):
                raise ValueError("invalid approval item record")
            self._items = restored
            self.safe_mode = False
            self.expire_stale(now_ts=now_ts)
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            self.safe_mode = True
            logger.warning("B 站审批队列读取失败，进入安全拒绝模式: %s", type(exc).__name__)
        return len(self._items)

    def expire_stale(self, *, now_ts: int | None = None) -> int:
        """将所有 `now_ts >= expires_at` 的待审条目惰性标记为 `expired` 并落盘。"""
        if self.safe_mode:
            return 0
        ts = self._now(now_ts)
        changed = 0
        updated_list: list[BiliApprovalItem] = []
        for item in self._items:
            if item.status == "pending" and ts >= item.expires_at:
                updated_list.append(replace(item, status="expired", updated_at=ts))
                changed += 1
            else:
                updated_list.append(item)
        if changed > 0:
            previous = self.snapshot()
            self._items = updated_list
            if not self._atomic_write():
                self.restore(previous)
                return 0
        return changed

    def list_pending(self, *, now_ts: int | None = None) -> list[BiliApprovalItem]:
        """先惰性清理过期项，再按创建时间升序返回全部 `pending` 条目。"""
        self.expire_stale(now_ts=now_ts)
        return [item for item in self._items if item.status == "pending"]

    def get(self, approval_id: str, *, now_ts: int | None = None) -> BiliApprovalItem | None:
        """先惰性更新过期状态，再按大小写无关 ID 查询记录。"""
        self.expire_stale(now_ts=now_ts)
        target_id = self._normalize_id(approval_id)
        if not target_id:
            return None
        return next((item for item in self._items if item.approval_id == target_id), None)

    def enqueue(
        self,
        *,
        kind: ApprovalKind,
        oid: int,
        root: int,
        parent: int,
        sender_mid: str,
        text: str,
        cache_key: str,
        target_hint: str = "",
        public_token: str = "",
        ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS,
        now_ts: int | None = None,
    ) -> BiliApprovalItem | None:
        """入队一条待审草稿；超出 `max_pending`（20 条）或写入失败时拒绝并返回 `None`。"""
        if self.safe_mode:
            logger.warning("B 站审批队列处于安全模式，拒绝入队 (oid=%s)。", oid)
            return None
        ts = self._now(now_ts)
        self.expire_stale(now_ts=ts)

        pending_count = sum(1 for item in self._items if item.status == "pending")
        if pending_count >= self.max_pending:
            logger.warning(
                "B 站待审评论队列已满 (%d/%d)，拒绝新草稿入队 (oid=%d)。",
                pending_count,
                self.max_pending,
                int(oid),
            )
            return None

        eff_ttl = max(1, int(ttl_seconds))
        item = self._coerce_item(
            {
                "approval_id": self._new_approval_id(),
                "kind": kind,
                "oid": oid,
                "root": root,
                "parent": parent,
                "sender_mid": sender_mid,
                "text": text,
                "cache_key": cache_key,
                "target_hint": target_hint,
                "created_at": ts,
                "expires_at": ts + eff_ttl,
                "status": "pending",
                "updated_at": ts,
                "public_token": public_token,
            }
        )
        if item is None:
            return None

        previous = self.snapshot()
        self._items.append(item)
        if not self._atomic_write():
            self.restore(previous)
            return None
        return item

    def _transition(
        self,
        approval_id: str,
        *,
        new_status: ApprovalStatus,
        now_ts: int | None = None,
        sent_rpid: int = 0,
        failure_reason: str = "",
    ) -> BiliApprovalItem | None:
        if self.safe_mode:
            return None
        ts = self._now(now_ts)
        self.expire_stale(now_ts=ts)
        target_id = self._normalize_id(approval_id)
        if not target_id:
            return None

        updated_item: BiliApprovalItem | None = None
        new_items: list[BiliApprovalItem] = []
        for item in self._items:
            if item.approval_id == target_id and item.status == "pending":
                updated_item = replace(
                    item,
                    status=new_status,
                    updated_at=ts,
                    sent_rpid=int(sent_rpid or 0),
                    failure_reason=str(failure_reason or "").strip()[:160],
                )
                new_items.append(updated_item)
            else:
                new_items.append(item)

        if updated_item is None:
            return None

        previous = self.snapshot()
        self._items = new_items
        if not self._atomic_write():
            self.restore(previous)
            return None
        return updated_item

    def reject(self, approval_id: str, *, now_ts: int | None = None) -> BiliApprovalItem | None:
        """将待审条目状态置为 `rejected`。"""
        return self._transition(approval_id, new_status="rejected", now_ts=now_ts)

    def mark_sent(
        self,
        approval_id: str,
        *,
        sent_rpid: int,
        now_ts: int | None = None,
    ) -> BiliApprovalItem | None:
        """发评成功后将待审条目状态置为 `sent`。"""
        return self._transition(
            approval_id,
            new_status="sent",
            now_ts=now_ts,
            sent_rpid=sent_rpid,
        )

    def mark_failed(
        self,
        approval_id: str,
        *,
        reason: str = "",
        now_ts: int | None = None,
    ) -> BiliApprovalItem | None:
        """发评接口调用失败后将待审条目状态置为 `failed`。"""
        return self._transition(
            approval_id,
            new_status="failed",
            now_ts=now_ts,
            failure_reason=reason,
        )

    def close(self) -> None:
        """与其他运行期存储保持一致的幂等关闭接口。"""
        return None
