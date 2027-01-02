"""前瞻小纸条子仓库（ProspectiveNoteRepo）。"""

from __future__ import annotations

import sqlite3

from core.identifiers import SessionId, UserId, normalize_session_id, normalize_user_id
from core.memory.living_memory.models import (
    _NOTE_STATUSES,
    DEFAULT_PROSPECTIVE_NOTE_TTL_SECONDS,
    MAX_ACTIVE_PROSPECTIVE_NOTES,
    MAX_PROSPECTIVE_NOTE_TTL_SECONDS,
    MIN_PROSPECTIVE_NOTE_TTL_SECONDS,
    ProspectiveNote,
    compute_content_hash,
    is_writable_private_session,
)
from core.memory.living_memory.tombstone_repo import TombstoneRepo
from core.memory.living_memory.tx import LivingMemoryTxContext


class ProspectiveNoteRepo:
    """管理 `prospective_notes` 的单域有界写入（<=5 条、TTL 3~7 天）、查询与状态核销。"""

    def __init__(self, tx: LivingMemoryTxContext, *, tombstones: TombstoneRepo) -> None:
        self._tx = tx
        self._tombstones = tombstones

    @staticmethod
    def row_to_note(row: sqlite3.Row) -> ProspectiveNote:
        return ProspectiveNote(
            id=int(row["id"]),
            session_id=str(row["session_id"]),
            target_user_id=str(row["target_user_id"] or ""),
            topic_hint=str(row["topic_hint"] or ""),
            content=str(row["content"]),
            source_message_id=(
                int(row["source_message_id"]) if row["source_message_id"] is not None else None
            ),
            status=str(row["status"]),
            expires_at=int(row["expires_at"]),
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
        )

    def add_prospective_note(
        self,
        session_id: SessionId,
        content: str,
        *,
        target_user_id: UserId = "",
        topic_hint: str = "",
        source_message_id: int | None = None,
        ttl_seconds: int = DEFAULT_PROSPECTIVE_NOTE_TTL_SECONDS,
        now_ts: int | None = None,
    ) -> int | None:
        sid = self._tx.resolve_private_sid(session_id, action="add_prospective_note")
        if sid is None:
            return None
        clean_content = str(content or "").strip()
        if not clean_content:
            return None
        norm_target = normalize_user_id(target_user_id) if str(target_user_id or "").strip() else ""
        clean_topic = str(topic_hint or "").strip()
        clamped_ttl = max(
            MIN_PROSPECTIVE_NOTE_TTL_SECONDS,
            min(MAX_PROSPECTIVE_NOTE_TTL_SECONDS, int(ttl_seconds)),
        )
        ts = self._tx.resolve_ts(now_ts)
        expires_at = ts + clamped_ttl
        c_hash = compute_content_hash(clean_content)

        with self._tx.immediate_transaction() as conn:
            if self._tombstones.is_tombstoned_unlocked(content_hash=c_hash):
                return None
            conn.execute(
                """
                UPDATE prospective_notes
                SET status = 'expired', updated_at = ?
                WHERE session_id = ? AND status = 'active' AND expires_at <= ?
                """,
                (ts, sid, ts),
            )
            active_rows = list(
                conn.execute(
                    """
                    SELECT id FROM prospective_notes
                    WHERE session_id = ? AND status = 'active' AND expires_at > ?
                    ORDER BY created_at ASC, id ASC
                    """,
                    (sid, ts),
                ).fetchall()
            )
            while len(active_rows) >= MAX_ACTIVE_PROSPECTIVE_NOTES:
                oldest = active_rows.pop(0)
                conn.execute(
                    "UPDATE prospective_notes SET status = 'expired', updated_at = ? WHERE id = ?",
                    (ts, int(oldest["id"])),
                )
            cursor = conn.execute(
                """
                INSERT INTO prospective_notes (
                    session_id, target_user_id, topic_hint, content,
                    source_message_id, status, expires_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?)
                """,
                (
                    sid,
                    norm_target,
                    clean_topic,
                    clean_content,
                    int(source_message_id) if source_message_id is not None else None,
                    expires_at,
                    ts,
                    ts,
                ),
            )
            return int(cursor.lastrowid or 0)

    def get_active_prospective_notes(
        self,
        session_id: SessionId,
        *,
        limit: int = MAX_ACTIVE_PROSPECTIVE_NOTES,
        now_ts: int | None = None,
    ) -> list[ProspectiveNote]:
        if not is_writable_private_session(session_id):
            return []
        sid = normalize_session_id(session_id)
        ts = self._tx.resolve_ts(now_ts)
        eff_limit = max(1, int(limit))
        with self._tx.lock:
            rows = self._tx.conn.execute(
                """
                SELECT * FROM prospective_notes
                WHERE session_id = ?
                  AND status = 'active'
                  AND expires_at > ?
                ORDER BY expires_at ASC, id ASC
                """,
                (sid, ts),
            ).fetchall()
            results: list[ProspectiveNote] = []
            for row in rows:
                c_hash = compute_content_hash(str(row["content"]))
                if self._tombstones.is_tombstoned_unlocked(
                    target_table="prospective_notes",
                    target_id=str(row["id"]),
                    content_hash=c_hash,
                ):
                    continue
                results.append(self.row_to_note(row))
                if len(results) >= eff_limit:
                    break
        return results

    def list_active_prospective_notes_batch(
        self,
        *,
        after_id: int = 0,
        limit: int = 20,
    ) -> list[ProspectiveNote]:
        eff_limit = max(1, int(limit))
        with self._tx.lock:
            rows = self._tx.conn.execute(
                """
                SELECT * FROM prospective_notes
                WHERE status = 'active' AND id > ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (int(after_id), eff_limit),
            ).fetchall()
        return [self.row_to_note(r) for r in rows]

    def update_prospective_note_status(
        self,
        note_id: int,
        status: str,
        *,
        now_ts: int | None = None,
    ) -> bool:
        clean_status = str(status or "").strip()
        if clean_status not in _NOTE_STATUSES:
            raise ValueError(f"非法的 prospective_notes.status: {status!r}")
        ts = self._tx.resolve_ts(now_ts)
        with self._tx.lock, self._tx.conn:
            cursor = self._tx.conn.execute(
                "UPDATE prospective_notes SET status = ?, updated_at = ? WHERE id = ?",
                (clean_status, ts, int(note_id)),
            )
            return int(cursor.rowcount) > 0

    def mark_prospective_note_done(
        self,
        note_id: int,
        *,
        now_ts: int | None = None,
    ) -> bool:
        ts = self._tx.resolve_ts(now_ts)
        with self._tx.lock, self._tx.conn:
            cursor = self._tx.conn.execute(
                """
                UPDATE prospective_notes
                SET status = 'done', updated_at = ?
                WHERE id = ? AND status = 'active'
                """,
                (ts, int(note_id)),
            )
            return int(cursor.rowcount) > 0

    def revoke_matching_notes_unlocked(
        self,
        affected_hashes: set[str],
        *,
        ts: int,
    ) -> None:
        """级联撤销第 4 步：在调用方事务内按非空 content_hash 撤回关联活跃前瞻小纸条。"""
        if not affected_hashes:
            return
        note_rows = self._tx.conn.execute(
            "SELECT id, content FROM prospective_notes WHERE status = 'active'"
        ).fetchall()
        for nrow in note_rows:
            nid = int(nrow["id"])
            n_content = str(nrow["content"] or "").strip()
            n_hash = compute_content_hash(n_content) if n_content else ""
            if n_hash and n_hash in affected_hashes:
                self._tx.conn.execute(
                    "UPDATE prospective_notes SET status = 'revoked', updated_at = ? WHERE id = ?",
                    (ts, nid),
                )
