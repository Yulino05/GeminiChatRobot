"""主人全局深层记忆子仓库 (OwnerMemoryRepository)。"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Sequence

from core.identifiers import SessionId, UserId
from core.memory.database import BaseRepository, SQLiteDatabase
from core.memory.living_memory_store import LivingMemoryRepository, compute_content_hash
from core.memory.models import (
    MAX_OWNER_MEM_CATEGORY_CHARS,
    MAX_OWNER_MEM_CONTENT_CHARS,
    MAX_OWNER_MEM_MMDD_CHARS,
    OwnerMemory,
    resolve_session_key,
    resolve_user_key,
)


class OwnerMemoryRepository(BaseRepository):
    """负责主人专属全局深层记忆胶囊（含私聊同步水位线、隐私分级过滤、墓碑隔离与时效淘汰）。"""

    def __init__(
        self,
        db: SQLiteDatabase,
        *,
        living: LivingMemoryRepository | None = None,
    ) -> None:
        super().__init__(db)
        self._living: LivingMemoryRepository = (
            living if living is not None else LivingMemoryRepository(db)
        )

    @staticmethod
    def _resolve_ts(now_ts: int | None) -> int:
        if now_ts is None:
            return int(time.time())
        if isinstance(now_ts, bool) or not isinstance(now_ts, int):
            raise TypeError("now_ts 必须为整数")
        return now_ts

    def _begin_tx(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("COMMIT")
        self._conn.execute("BEGIN IMMEDIATE")

    def _load_tombstone_index_unlocked(self) -> tuple[set[str], set[str]]:
        rows = self._conn.execute(
            """
            SELECT target_table, target_id, content_hash
            FROM memory_tombstones
            WHERE target_table = 'owner_memories' OR content_hash != ''
            """
        ).fetchall()
        target_ids: set[str] = set()
        content_hashes: set[str] = set()
        for r in rows:
            if str(r["target_table"] or "") == "owner_memories":
                tid = str(r["target_id"] or "").strip()
                if tid:
                    target_ids.add(tid)
            ch = str(r["content_hash"] or "").strip().lower()
            if ch:
                content_hashes.add(ch)
        return target_ids, content_hashes

    @staticmethod
    def _is_row_tombstoned(
        row: sqlite3.Row,
        target_ids: set[str],
        content_hashes: set[str],
    ) -> bool:
        if str(int(row["id"])) in target_ids:
            return True
        if not content_hashes:
            return False
        content = str(row["content"] or "").strip()
        if not content:
            return False
        return compute_content_hash(content) in content_hashes

    def get_last_owner_mem_msg_id(self, session_id: SessionId | int) -> int:
        sid = resolve_session_key(session_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT last_owner_mem_msg_id FROM session_meta WHERE session_id = ?",
                (sid,),
            ).fetchone()
        return int(row["last_owner_mem_msg_id"]) if row else 0

    def set_last_owner_mem_msg_id(self, session_id: SessionId | int, msg_row_id: int) -> None:
        sid = resolve_session_key(session_id)
        ts = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO session_meta (session_id, last_growth_msg_id, last_owner_mem_msg_id, updated_at)
                VALUES (?, 0, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    last_owner_mem_msg_id = MAX(last_owner_mem_msg_id, excluded.last_owner_mem_msg_id),
                    updated_at = excluded.updated_at
                """,
                (sid, int(msg_row_id), ts),
            )

    def upsert_owner_memory(
        self,
        *,
        owner_id: UserId | int,
        category: str,
        content: str,
        share_in_group: bool = True,
        event_mmdd: str = "",
        expires_at: int | None = None,
    ) -> int:
        oid = resolve_user_key(owner_id)
        clean_cat = (category or "偏好").strip()[:MAX_OWNER_MEM_CATEGORY_CHARS] or "偏好"
        clean_content = (content or "").strip()[:MAX_OWNER_MEM_CONTENT_CHARS]
        clean_mmdd = (event_mmdd or "").strip()[:MAX_OWNER_MEM_MMDD_CHARS]
        if not clean_content:
            return 0

        ts = int(time.time())
        with self._lock, self._conn:
            existing = self._conn.execute(
                """
                SELECT id FROM owner_memories
                WHERE owner_id = ? AND lower(content) = lower(?)
                LIMIT 1
                """,
                (oid, clean_content),
            ).fetchone()
            if existing is None and clean_mmdd and clean_cat == "纪念日":
                existing = self._conn.execute(
                    """
                    SELECT id FROM owner_memories
                    WHERE owner_id = ? AND category = '纪念日' AND event_mmdd = ?
                    LIMIT 1
                    """,
                    (oid, clean_mmdd),
                ).fetchone()

            if existing is not None:
                mem_id = int(existing["id"])
                self._conn.execute(
                    """
                    UPDATE owner_memories
                    SET category = ?, content = ?, share_in_group = ?, event_mmdd = ?, expires_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        clean_cat,
                        clean_content,
                        1 if share_in_group else 0,
                        clean_mmdd,
                        expires_at,
                        ts,
                        mem_id,
                    ),
                )
                return mem_id

            cursor = self._conn.execute(
                """
                INSERT INTO owner_memories (
                    owner_id, category, content, share_in_group, event_mmdd, expires_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    oid,
                    clean_cat,
                    clean_content,
                    1 if share_in_group else 0,
                    clean_mmdd,
                    expires_at,
                    ts,
                    ts,
                ),
            )
            if cursor.lastrowid is None:
                raise RuntimeError("写入主人记忆后未返回 rowid")
            return int(cursor.lastrowid)

    def get_owner_memories(
        self,
        owner_ids: Sequence[UserId | int],
        *,
        for_group: bool = False,
        limit: int = 15,
        now_ts: int | None = None,
    ) -> list[OwnerMemory]:
        unique_ids = sorted({resolve_user_key(uid) for uid in owner_ids if str(uid).strip()})
        if not unique_ids or int(limit) <= 0:
            return []
        eff_limit = int(limit)
        now = self._resolve_ts(now_ts)
        placeholders = ",".join("?" for _ in unique_ids)
        group_clause = "AND share_in_group = 1" if for_group else ""
        with self._lock:
            tomb_ids, tomb_hashes = self._load_tombstone_index_unlocked()
            cursor = self._conn.execute(
                f"""
                SELECT * FROM owner_memories
                WHERE owner_id IN ({placeholders})
                  {group_clause}
                  AND (expires_at IS NULL OR expires_at > ?)
                ORDER BY
                    CASE WHEN category = '纪念日' THEN 0 ELSE 1 END ASC,
                    updated_at DESC
                """,
                (*unique_ids, now),
            )
            results: list[OwnerMemory] = []
            for r in cursor:
                if self._is_row_tombstoned(r, tomb_ids, tomb_hashes):
                    continue
                results.append(
                    OwnerMemory(
                        id=int(r["id"]),
                        owner_id=str(r["owner_id"]),
                        category=str(r["category"]),
                        content=str(r["content"]),
                        share_in_group=bool(r["share_in_group"]),
                        event_mmdd=str(r["event_mmdd"] or ""),
                        expires_at=(int(r["expires_at"]) if r["expires_at"] is not None else None),
                        created_at=int(r["created_at"]),
                        updated_at=int(r["updated_at"]),
                    )
                )
                if len(results) >= eff_limit:
                    break
        return results

    def delete_owner_memory(
        self,
        owner_ids: Sequence[UserId | int],
        id_or_keyword: str,
        *,
        deleted_by: str = "owner_delete",
        reason: str = "owner_deleted",
        now_ts: int | None = None,
    ) -> int:
        """单事务 4 步删除主人记忆并级联撤回/拒绝活体关联记录（严格零触碰 `summaries`）。"""
        unique_ids = sorted({resolve_user_key(uid) for uid in owner_ids if str(uid).strip()})
        query = (id_or_keyword or "").strip().lstrip("#")
        if not unique_ids or not query:
            return 0
        ts = self._resolve_ts(now_ts)
        clean_reason = str(reason or "").strip()
        clean_deleted_by = str(deleted_by or "").strip()
        placeholders = ",".join("?" for _ in unique_ids)
        rejected_candidate_ids: list[int] = []
        deleted_count = 0

        with self._lock:
            self._begin_tx()
            try:
                if query.isdigit():
                    matched = self._conn.execute(
                        f"SELECT id, content FROM owner_memories WHERE owner_id IN ({placeholders}) AND id = ?",
                        (*unique_ids, int(query)),
                    ).fetchall()
                else:
                    matched = self._conn.execute(
                        f"SELECT id, content FROM owner_memories WHERE owner_id IN ({placeholders}) AND lower(content) LIKE lower(?)",
                        (*unique_ids, f"%{query}%"),
                    ).fetchall()

                if not matched:
                    self._conn.execute("COMMIT")
                    return 0

                matched_ids = [int(r["id"]) for r in matched]
                del_placeholders = ",".join("?" for _ in matched_ids)
                # 步骤 1：删除匹配主记录并写入主墓碑（target_table='owner_memories' + 非空 content_hash）
                cursor = self._conn.execute(
                    f"DELETE FROM owner_memories WHERE id IN ({del_placeholders})",
                    matched_ids,
                )
                deleted_count = int(cursor.rowcount)
                primary_ids: set[int] = set()
                primary_hashes: set[str] = set()
                for r in matched:
                    row_id = int(r["id"])
                    clean_content = str(r["content"] or "").strip()
                    c_hash = compute_content_hash(clean_content) if clean_content else ""
                    self._living._insert_tombstone_if_absent_unlocked(
                        target_table="owner_memories",
                        target_id=str(row_id),
                        content_hash=c_hash,
                        reason=clean_reason,
                        deleted_by=clean_deleted_by,
                        ts=ts,
                    )
                    primary_ids.add(row_id)
                    if c_hash:
                        primary_hashes.add(c_hash)

                # 步骤 2~4：同事务级联撤回依赖深层记忆、拒绝关联候选、撤回关联小纸条
                rejected_candidate_ids = self._living._cascade_revoke_unlocked(
                    primary_ids=primary_ids,
                    primary_hashes=primary_hashes,
                    reason=clean_reason,
                    deleted_by=clean_deleted_by,
                    ts=ts,
                )
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        if rejected_candidate_ids:
            self._living.prune_candidate_meta(rejected_candidate_ids, now_ts=ts)
        return deleted_count

    def count_owner_memories(
        self,
        owner_ids: Sequence[UserId | int],
        now_ts: int | None = None,
    ) -> int:
        unique_ids = sorted({resolve_user_key(uid) for uid in owner_ids if str(uid).strip()})
        if not unique_ids:
            return 0
        now = self._resolve_ts(now_ts)
        placeholders = ",".join("?" for _ in unique_ids)
        with self._lock:
            tomb_ids, tomb_hashes = self._load_tombstone_index_unlocked()
            if not tomb_ids and not tomb_hashes:
                row = self._conn.execute(
                    f"""
                    SELECT COUNT(*) AS cnt FROM owner_memories
                    WHERE owner_id IN ({placeholders})
                      AND (expires_at IS NULL OR expires_at > ?)
                    """,
                    (*unique_ids, now),
                ).fetchone()
                return int(row["cnt"]) if row else 0
            cursor = self._conn.execute(
                f"""
                SELECT id, content FROM owner_memories
                WHERE owner_id IN ({placeholders})
                  AND (expires_at IS NULL OR expires_at > ?)
                """,
                (*unique_ids, now),
            )
            return sum(
                1 for row in cursor if not self._is_row_tombstoned(row, tomb_ids, tomb_hashes)
            )
