"""防复活墓碑子仓库（TombstoneRepo）。"""

from __future__ import annotations

from collections.abc import Sequence

from core.memory.living_memory.models import (
    _SOURCE_MEMORY_TOMBSTONE_TABLES,
    compute_content_hash,
)
from core.memory.living_memory.tx import LivingMemoryTxContext


class TombstoneRepo:
    """管理 `memory_tombstones` 的写入、幂等插入与防复活查询。"""

    def __init__(self, tx: LivingMemoryTxContext) -> None:
        self._tx = tx

    def is_tombstoned_unlocked(
        self,
        *,
        target_table: str | None = None,
        target_id: str | None = None,
        content_hash: str | None = None,
    ) -> bool:
        clauses: list[str] = []
        params: list[object] = []
        if target_table is not None or target_id is not None:
            clean_table = str(target_table or "").strip()
            clean_id = str(target_id or "").strip()
            if not clean_table or not clean_id:
                raise ValueError("按目标查询墓碑必须同时提供非空 target_table 与 target_id")
            clauses.append("(target_table = ? AND target_id = ?)")
            params.extend((clean_table, clean_id))
        clean_hash = str(content_hash or "").strip().lower()
        if clean_hash:
            clauses.append("(content_hash != '' AND content_hash = ?)")
            params.append(clean_hash)
        if not clauses:
            return False
        row = self._tx.conn.execute(
            f"SELECT 1 FROM memory_tombstones WHERE {' OR '.join(clauses)} LIMIT 1",
            params,
        ).fetchone()
        return row is not None

    def has_tombstoned_source_ids_unlocked(self, source_memory_ids: Sequence[int]) -> bool:
        for src_id in source_memory_ids:
            src_key = str(src_id)
            for tbl in _SOURCE_MEMORY_TOMBSTONE_TABLES:
                if self.is_tombstoned_unlocked(target_table=tbl, target_id=src_key):
                    return True
        return False

    def insert_tombstone_if_absent_unlocked(
        self,
        *,
        target_table: str,
        target_id: str,
        content_hash: str,
        reason: str,
        deleted_by: str,
        ts: int,
    ) -> bool:
        existing = self._tx.conn.execute(
            """
            SELECT 1 FROM memory_tombstones
            WHERE target_table = ? AND target_id = ? AND content_hash = ?
            LIMIT 1
            """,
            (target_table, target_id, content_hash),
        ).fetchone()
        if existing is not None:
            return False
        self._tx.conn.execute(
            """
            INSERT INTO memory_tombstones (
                target_table, target_id, content_hash, reason, deleted_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (target_table, target_id, content_hash, reason, deleted_by, ts),
        )
        return True

    def add_tombstone(
        self,
        target_table: str,
        target_id: str,
        *,
        content_hash: str = "",
        reason: str = "",
        deleted_by: str = "",
        now_ts: int | None = None,
    ) -> int:
        clean_table = str(target_table or "").strip()
        clean_id = str(target_id or "").strip()
        if not clean_table or not clean_id:
            raise ValueError("add_tombstone 必须提供非空 target_table 与 target_id")
        clean_hash = str(content_hash or "").strip().lower()
        ts = self._tx.resolve_ts(now_ts)
        with self._tx.lock, self._tx.conn:
            cursor = self._tx.conn.execute(
                """
                INSERT INTO memory_tombstones (
                    target_table, target_id, content_hash, reason, deleted_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (clean_table, clean_id, clean_hash, reason.strip(), deleted_by.strip(), ts),
            )
            return int(cursor.lastrowid or 0)

    def is_tombstoned(
        self,
        *,
        target_table: str | None = None,
        target_id: str | None = None,
        content_hash: str | None = None,
    ) -> bool:
        with self._tx.lock:
            return self.is_tombstoned_unlocked(
                target_table=target_table,
                target_id=target_id,
                content_hash=content_hash,
            )

    def is_knowledge_note_tombstoned(
        self,
        note_id: str,
        content: str = "",
        *,
        title: str = "",
    ) -> bool:
        """判定自我知识库笔记（`knowledge/auto_learned`）是否命中 `memory_tombstones`。"""
        clean_id = str(note_id or "").strip()
        clean_content = str(content or "").strip()
        clean_title = str(title or "").strip()
        with self._tx.lock:
            if clean_id and self.is_tombstoned_unlocked(
                target_table="knowledge_notes",
                target_id=clean_id,
            ):
                return True
            if clean_content and self.is_tombstoned_unlocked(
                content_hash=compute_content_hash(clean_content),
            ):
                return True
            if clean_title and clean_content:
                combined_hash = compute_content_hash(f"{clean_title}\n{clean_content}")
                if self.is_tombstoned_unlocked(content_hash=combined_hash):
                    return True
        return False

    def revoke_knowledge_note(
        self,
        note_id: str,
        content: str = "",
        *,
        deleted_by: str = "manual_revoke",
        reason: str = "revoked",
        now_ts: int | None = None,
    ) -> int:
        """为自我知识库笔记写入 `knowledge_notes` 墓碑（不物理删除磁盘文件）。"""
        clean_id = str(note_id or "").strip()
        if not clean_id:
            raise ValueError("revoke_knowledge_note 必须提供非空 note_id")
        clean_content = str(content or "").strip()
        c_hash = compute_content_hash(clean_content) if clean_content else ""
        return self.add_tombstone(
            "knowledge_notes",
            clean_id,
            content_hash=c_hash,
            reason=reason,
            deleted_by=deleted_by,
            now_ts=now_ts,
        )
