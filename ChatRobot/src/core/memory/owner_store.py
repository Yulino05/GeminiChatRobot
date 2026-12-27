"""主人全局深层记忆子仓库 (OwnerMemoryRepository)。"""

from __future__ import annotations

import time
from collections.abc import Sequence

from core.identifiers import SessionId, UserId
from core.memory.database import BaseRepository
from core.memory.models import (
    MAX_OWNER_MEM_CATEGORY_CHARS,
    MAX_OWNER_MEM_CONTENT_CHARS,
    MAX_OWNER_MEM_MMDD_CHARS,
    OwnerMemory,
    resolve_session_key,
    resolve_user_key,
)


class OwnerMemoryRepository(BaseRepository):
    """负责主人专属全局深层记忆胶囊（含私聊同步水位线、隐私分级过滤与时效淘汰）。"""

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
        if not unique_ids:
            return []
        now = int(now_ts if now_ts is not None else time.time())
        placeholders = ",".join("?" for _ in unique_ids)
        group_clause = "AND share_in_group = 1" if for_group else ""
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM owner_memories
                WHERE owner_id IN ({placeholders})
                  {group_clause}
                  AND (expires_at IS NULL OR expires_at > ?)
                ORDER BY
                    CASE WHEN category = '纪念日' THEN 0 ELSE 1 END ASC,
                    updated_at DESC
                LIMIT ?
                """,
                (*unique_ids, now, limit),
            ).fetchall()
        return [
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
            for r in rows
        ]

    def delete_owner_memory(self, owner_ids: Sequence[UserId | int], id_or_keyword: str) -> int:
        unique_ids = sorted({resolve_user_key(uid) for uid in owner_ids if str(uid).strip()})
        query = (id_or_keyword or "").strip().lstrip("#")
        if not unique_ids or not query:
            return 0
        placeholders = ",".join("?" for _ in unique_ids)
        with self._lock, self._conn:
            if query.isdigit():
                cursor = self._conn.execute(
                    f"DELETE FROM owner_memories WHERE owner_id IN ({placeholders}) AND id = ?",
                    (*unique_ids, int(query)),
                )
                return int(cursor.rowcount)
            cursor = self._conn.execute(
                f"DELETE FROM owner_memories WHERE owner_id IN ({placeholders}) AND lower(content) LIKE lower(?)",
                (*unique_ids, f"%{query}%"),
            )
            return int(cursor.rowcount)

    def count_owner_memories(
        self,
        owner_ids: Sequence[UserId | int],
        now_ts: int | None = None,
    ) -> int:
        unique_ids = sorted({resolve_user_key(uid) for uid in owner_ids if str(uid).strip()})
        if not unique_ids:
            return 0
        now = int(now_ts if now_ts is not None else time.time())
        placeholders = ",".join("?" for _ in unique_ids)
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT COUNT(*) AS cnt FROM owner_memories
                WHERE owner_id IN ({placeholders})
                  AND (expires_at IS NULL OR expires_at > ?)
                """,
                (*unique_ids, now),
            ).fetchone()
        return int(row["cnt"]) if row else 0
