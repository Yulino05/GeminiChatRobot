"""聊天消息流水、总结历史与成长水位线子仓库 (MessageRepository)。"""

from __future__ import annotations

import json
import sqlite3
import time

from core.identifiers import (
    ExternalMessageIdInput,
    SessionId,
    SessionKind,
    UserId,
    extract_platform,
    get_session_kind,
    normalize_external_message_id,
)
from core.memory.database import BaseRepository
from core.memory.models import StoredMessage, resolve_session_key, resolve_user_key
from platform_constants import BILI_PLATFORM_NAME


def _is_non_public_group_session(raw_session_id: str) -> bool:
    """判定是否为非公域群聊会话（仅 SessionKind.GROUP 且排除历史公域 `bilibili:group:*`）。"""
    cleaned = (raw_session_id or "").strip()
    if not cleaned:
        return False
    try:
        if get_session_kind(cleaned) is not SessionKind.GROUP:
            return False
    except (TypeError, ValueError):
        return False
    return extract_platform(cleaned) != BILI_PLATFORM_NAME


class MessageRepository(BaseRepository):
    """负责会话聊天流水、识图描述回填、聊天总结与消息水位线读写。"""

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> StoredMessage:
        try:
            urls = json.loads(row["image_urls"]) if row["image_urls"] else []
            if not isinstance(urls, list):
                urls = []
        except json.JSONDecodeError:
            urls = []
        return StoredMessage(
            id=int(row["id"]),
            session_id=str(row["session_id"]),
            message_id=normalize_external_message_id(row["message_id"]),
            user_id=str(row["user_id"]),
            nickname=str(row["nickname"]),
            role=str(row["role"]),
            content=str(row["content"]),
            image_urls=[str(u) for u in urls],
            image_caption=str(row["image_caption"] or ""),
            created_at=int(row["created_at"]),
        )

    def save_message(
        self,
        *,
        session_id: SessionId | int | None = None,
        group_id: SessionId | int | None = None,
        user_id: UserId | int,
        nickname: str,
        role: str,
        content: str,
        message_id: ExternalMessageIdInput = None,
        image_urls: list[str] | None = None,
        image_caption: str = "",
        created_at: int | None = None,
    ) -> int:
        sid = resolve_session_key(session_id, group_id)
        uid = resolve_user_key(user_id)
        ts = created_at if created_at is not None else int(time.time())
        urls_json = json.dumps(image_urls or [], ensure_ascii=False)
        normalized_message_id = normalize_external_message_id(message_id)
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                INSERT INTO messages (
                    session_id, message_id, user_id, nickname, role,
                    content, image_urls, image_caption, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid,
                    normalized_message_id,
                    uid,
                    nickname,
                    role,
                    content,
                    urls_json,
                    image_caption,
                    ts,
                ),
            )
            return int(cursor.lastrowid or 0)

    def update_image_caption(self, row_id: int, caption: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE messages SET image_caption = ? WHERE id = ?",
                (caption.strip(), row_id),
            )

    def get_recent_messages(
        self,
        session_id: SessionId | int,
        limit: int = 25,
        max_age_seconds: int | None = None,
    ) -> list[StoredMessage]:
        sid = resolve_session_key(session_id)
        with self._lock:
            if max_age_seconds is not None and max_age_seconds > 0:
                cutoff = int(time.time()) - int(max_age_seconds)
                rows = self._conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE session_id = ? AND created_at >= ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (sid, cutoff, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE session_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (sid, limit),
                ).fetchall()
        return [self._row_to_message(row) for row in reversed(rows)]

    def get_messages_after_id(
        self,
        session_id: SessionId | int,
        after_id: int,
        limit: int = 120,
    ) -> list[StoredMessage]:
        sid = resolve_session_key(session_id)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM messages
                WHERE session_id = ? AND id > ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (sid, after_id, limit),
            ).fetchall()
        return [self._row_to_message(row) for row in rows]

    def count_user_messages_after(
        self,
        session_id: SessionId | int,
        after_id: int,
        *,
        exclude_empty_media: bool = False,
    ) -> int:
        sid = resolve_session_key(session_id)
        extra_clause = (
            " AND (TRIM(image_caption) != '' OR TRIM(content) NOT IN "
            "('', '[图片/表情包]', '[大表情]', '[QQ小黄脸]', '（发了一张表情包）', '[非文本消息]'))"
            if exclude_empty_media
            else ""
        )
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT COUNT(*) AS cnt FROM messages
                WHERE session_id = ? AND id > ? AND role = 'user'{extra_clause}
                """,
                (sid, after_id),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def get_last_growth_msg_id(self, session_id: SessionId | int) -> int:
        sid = resolve_session_key(session_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT last_growth_msg_id FROM session_meta WHERE session_id = ?",
                (sid,),
            ).fetchone()
        return int(row["last_growth_msg_id"]) if row else 0

    def set_last_growth_msg_id(self, session_id: SessionId | int, msg_row_id: int) -> None:
        sid = resolve_session_key(session_id)
        ts = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO session_meta (session_id, last_growth_msg_id, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    last_growth_msg_id = excluded.last_growth_msg_id,
                    updated_at = excluded.updated_at
                """,
                (sid, int(msg_row_id), ts),
            )

    def get_messages_since(
        self,
        session_id: SessionId | int,
        since_ts: int,
        limit: int = 300,
    ) -> list[StoredMessage]:
        sid = resolve_session_key(session_id)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM messages
                WHERE session_id = ? AND created_at >= ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (sid, since_ts, limit),
            ).fetchall()
        return [self._row_to_message(row) for row in reversed(rows)]

    def get_message_by_platform_id(
        self,
        session_id: SessionId | int,
        message_id: ExternalMessageIdInput,
    ) -> StoredMessage | None:
        sid = resolve_session_key(session_id)
        normalized_message_id = normalize_external_message_id(message_id)
        if normalized_message_id is None:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM messages
                WHERE session_id = ? AND message_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (sid, normalized_message_id),
            ).fetchone()
        return self._row_to_message(row) if row else None

    def save_summary(
        self,
        session_id: SessionId | int | None = None,
        start_time: int = 0,
        end_time: int = 0,
        summary_text: str = "",
        *,
        group_id: SessionId | int | None = None,
        covered_start_id: int | None = None,
        covered_end_id: int | None = None,
    ) -> int:
        sid = resolve_session_key(session_id, group_id)
        ts = int(time.time())
        start_id = int(covered_start_id) if covered_start_id is not None else None
        end_id = int(covered_end_id) if covered_end_id is not None else None
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                INSERT INTO summaries (
                    session_id, start_time, end_time, summary_text, created_at,
                    covered_start_id, covered_end_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (sid, start_time, end_time, summary_text, ts, start_id, end_id),
            )
            return int(cursor.lastrowid or 0)

    def clear_session_messages(self, session_id: SessionId | int) -> int:
        """清空指定会话的聊天流水、该会话旧总结并重置成长水位线（保留成员长期印象与图片缓存）。"""
        sid = resolve_session_key(session_id)
        ts = int(time.time())
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "DELETE FROM messages WHERE session_id = ?",
                (sid,),
            )
            self._conn.execute(
                "DELETE FROM summaries WHERE session_id = ?",
                (sid,),
            )
            self._conn.execute(
                """
                INSERT INTO session_meta (session_id, last_growth_msg_id, updated_at)
                VALUES (?, 0, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    last_growth_msg_id = 0,
                    updated_at = excluded.updated_at
                """,
                (sid, ts),
            )
            return int(cursor.rowcount)

    def count_session_messages(self, session_id: SessionId | int) -> int:
        sid = resolve_session_key(session_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM messages WHERE session_id = ?",
                (sid,),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def get_recent_group_messages_since(
        self,
        since_ts: int,
        limit: int = 80,
    ) -> list[StoredMessage]:
        """仅查询近期非公域群聊消息（严格排除私聊、feed、公域 thread 及历史 `bilibili:group:*`）。"""
        eff_limit = max(1, int(limit))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM messages
                WHERE created_at >= ?
                  AND session_id LIKE '%:group:%'
                ORDER BY id DESC
                """,
                (int(since_ts),),
            ).fetchall()
        matched: list[StoredMessage] = []
        for row in rows:
            if _is_non_public_group_session(str(row["session_id"] or "")):
                matched.append(self._row_to_message(row))
                if len(matched) >= eff_limit:
                    break
        matched.reverse()
        return matched

    def get_recent_group_summaries_since(
        self,
        since_ts: int,
        limit: int = 10,
    ) -> list[str]:
        """仅查询近期非公域群聊总结文本（排除非 SessionKind.GROUP 及历史 `bilibili:group:*`），供夜间反思安全引用。"""
        eff_limit = max(1, int(limit))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT session_id, summary_text FROM summaries
                WHERE created_at >= ?
                ORDER BY created_at DESC, id DESC
                """,
                (int(since_ts),),
            ).fetchall()
        results: list[str] = []
        for row in rows:
            if not _is_non_public_group_session(str(row["session_id"] or "")):
                continue
            summary_text = str(row["summary_text"] or "").strip()
            if summary_text:
                results.append(summary_text)
                if len(results) >= eff_limit:
                    break
        return results
