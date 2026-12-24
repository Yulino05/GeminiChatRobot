"""图片 SHA256 识图哈希缓存与会话专属热梗词典子仓库 (AssetRepository)。"""

from __future__ import annotations

import json
import time
from typing import Any

from core.identifiers import SessionId
from core.memory.database import BaseRepository
from core.memory.models import (
    MAX_MEME_KEYWORD_CHARS,
    MAX_MEME_MEANING_CHARS,
    StoredMeme,
    resolve_session_key,
)


class AssetRepository(BaseRepository):
    """负责跨会话共用的图片识图 SHA256 缓存，以及按会话隔离的自学热梗词典。"""

    def get_image_caption_cache(self, sha256: str) -> str | None:
        if not sha256:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT caption FROM image_cache WHERE sha256 = ?",
                (sha256,),
            ).fetchone()
        return str(row["caption"]) if row and row["caption"] else None

    def save_image_caption_cache(self, sha256: str, caption: str) -> None:
        clean = caption.strip()
        if not sha256 or not clean:
            return
        ts = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO image_cache (sha256, caption, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(sha256) DO UPDATE SET
                    caption = excluded.caption,
                    created_at = excluded.created_at
                """,
                (sha256, clean, ts),
            )

    def count_image_cache(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM image_cache").fetchone()
        return int(row["cnt"]) if row else 0

    def upsert_meme(
        self,
        session_id: SessionId | int,
        keyword: str,
        meaning: str,
        auto_trigger: bool = False,
    ) -> None:
        sid = resolve_session_key(session_id)
        clean_kw = keyword.strip()[:MAX_MEME_KEYWORD_CHARS]
        clean_meaning = meaning.strip()[:MAX_MEME_MEANING_CHARS]
        if not clean_kw or not clean_meaning:
            return
        ts = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO session_memes (session_id, keyword, meaning, auto_trigger, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(session_id, keyword) DO UPDATE SET
                    meaning = excluded.meaning,
                    auto_trigger = excluded.auto_trigger,
                    updated_at = excluded.updated_at
                """,
                (sid, clean_kw, clean_meaning, 1 if auto_trigger else 0, ts),
            )

    def delete_meme(self, session_id: SessionId | int, keyword: str) -> bool:
        sid = resolve_session_key(session_id)
        clean_kw = keyword.strip()
        if not clean_kw:
            return False
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "DELETE FROM session_memes WHERE session_id = ? AND lower(keyword) = lower(?)",
                (sid, clean_kw),
            )
            return cursor.rowcount > 0

    def get_session_memes(self, session_id: SessionId | int, limit: int = 100) -> list[StoredMeme]:
        sid = resolve_session_key(session_id)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM session_memes
                WHERE session_id = ?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (sid, limit),
            ).fetchall()
        return [
            StoredMeme(
                session_id=str(r["session_id"]),
                keyword=str(r["keyword"]),
                meaning=str(r["meaning"]),
                auto_trigger=bool(r["auto_trigger"]),
                updated_at=int(r["updated_at"]),
            )
            for r in rows
        ]

    def get_media_cache(self, cache_key: str) -> dict[str, Any] | None:
        """读取通用媒体缓存（如 `video:bili:<bvid>`，对应 Phase 6 预留契约）。"""
        key = (cache_key or "").strip()
        if not key:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM media_cache WHERE cache_key = ?",
                (key,),
            ).fetchone()
        if row is None or not row["payload_json"]:
            return None
        try:
            parsed = json.loads(str(row["payload_json"]))
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None

    def save_media_cache(self, cache_key: str, payload: dict[str, Any]) -> None:
        """写入通用媒体 JSON 缓存。"""
        key = (cache_key or "").strip()
        if not key or not isinstance(payload, dict):
            return
        ts = int(time.time())
        serialized = json.dumps(payload, ensure_ascii=False)
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO media_cache (cache_key, payload_json, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    created_at = excluded.created_at
                """,
                (key, serialized, ts),
            )
