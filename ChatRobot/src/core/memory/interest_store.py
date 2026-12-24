"""可培养兴趣子仓库：持久化兴趣主题、权重、来源与第一人称看法，支持衰减与白盒管理。"""

from __future__ import annotations

import sqlite3
import time

from core.memory.database import BaseRepository
from core.memory.models import (
    MAX_INTEREST_ORIGIN_NOTE_CHARS,
    MAX_INTEREST_STANCE_NOTE_CHARS,
    MAX_INTEREST_TOPIC_CHARS,
    InterestItem,
)

VALID_ORIGIN_TYPES: frozenset[str] = frozenset(
    {"owner_shared", "group_chat", "independent_explore"}
)


def _clamp_score(value: float) -> float:
    return max(0.0, min(100.0, float(value)))


class InterestRepository(BaseRepository):
    """负责 `interests` 表的读写、遗忘衰减、白盒增删改与 0 Token 唤醒词导出。"""

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> InterestItem:
        return InterestItem(
            topic=str(row["topic"]),
            score=float(row["score"]),
            origin_type=str(row["origin_type"] or "group_chat"),
            origin_note=str(row["origin_note"] or ""),
            stance_note=str(row["stance_note"] or ""),
            last_mentioned_ts=int(row["last_mentioned_ts"] or 0),
            updated_at=int(row["updated_at"] or 0),
        )

    def get_interest(self, topic: str) -> InterestItem | None:
        key = (topic or "").strip()[:MAX_INTEREST_TOPIC_CHARS]
        if not key:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM interests WHERE topic = ?",
                (key,),
            ).fetchone()
        return self._row_to_item(row) if row else None

    def find_by_normalized_topic(self, topic: str) -> InterestItem | None:
        """忽略大小写与前后空白查找既有兴趣条目，避免同义重复建条。"""
        target = "".join((topic or "").strip().lower().split())
        if not target:
            return None
        for item in self.list_interests(limit=500):
            if "".join(item.topic.strip().lower().split()) == target:
                return item
        return None

    def upsert_interest(
        self,
        *,
        topic: str,
        score: float,
        origin_type: str = "group_chat",
        origin_note: str = "",
        stance_note: str = "",
        last_mentioned_ts: int | None = None,
        updated_at: int | None = None,
    ) -> InterestItem:
        clean_topic = (topic or "").strip()[:MAX_INTEREST_TOPIC_CHARS]
        if not clean_topic:
            raise ValueError("topic 不能为空")
        clean_origin = (origin_type or "group_chat").strip()
        if clean_origin not in VALID_ORIGIN_TYPES:
            clean_origin = "group_chat"
        clean_origin_note = (origin_note or "").strip()[:MAX_INTEREST_ORIGIN_NOTE_CHARS]
        clean_stance = (stance_note or "").strip()[:MAX_INTEREST_STANCE_NOTE_CHARS]
        now = int(updated_at if updated_at is not None else time.time())
        mentioned = int(last_mentioned_ts if last_mentioned_ts is not None else now)
        clamped_score = _clamp_score(score)

        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT origin_type, origin_note FROM interests WHERE topic = ?",
                (clean_topic,),
            ).fetchone()
            final_origin = str(existing["origin_type"]) if existing else clean_origin
            final_origin_note = (
                str(existing["origin_note"])
                if existing and not clean_origin_note
                else clean_origin_note
            )
            self._conn.execute(
                """
                INSERT INTO interests (
                    topic, score, origin_type, origin_note,
                    stance_note, last_mentioned_ts, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(topic) DO UPDATE SET
                    score = excluded.score,
                    origin_type = excluded.origin_type,
                    origin_note = excluded.origin_note,
                    stance_note = excluded.stance_note,
                    last_mentioned_ts = excluded.last_mentioned_ts,
                    updated_at = excluded.updated_at
                """,
                (
                    clean_topic,
                    clamped_score,
                    final_origin,
                    final_origin_note,
                    clean_stance,
                    mentioned,
                    now,
                ),
            )
        return InterestItem(
            topic=clean_topic,
            score=clamped_score,
            origin_type=final_origin,
            origin_note=final_origin_note,
            stance_note=clean_stance,
            last_mentioned_ts=mentioned,
            updated_at=now,
        )

    def edit_interest(
        self,
        topic: str,
        *,
        score: float | None = None,
        stance_note: str | None = None,
        origin_note: str | None = None,
        now_ts: int | None = None,
    ) -> bool:
        """白盒手动编辑单条兴趣（保留未修改字段）。"""
        existing = self.get_interest(topic)
        if existing is None:
            return False
        ts = int(now_ts if now_ts is not None else time.time())
        new_score = _clamp_score(score) if score is not None else existing.score
        new_stance = (
            stance_note.strip()[:MAX_INTEREST_STANCE_NOTE_CHARS]
            if stance_note is not None
            else existing.stance_note
        )
        new_origin_note = (
            origin_note.strip()[:MAX_INTEREST_ORIGIN_NOTE_CHARS]
            if origin_note is not None
            else existing.origin_note
        )
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE interests
                SET score = ?, stance_note = ?, origin_note = ?, updated_at = ?
                WHERE topic = ?
                """,
                (new_score, new_stance, new_origin_note, ts, existing.topic),
            )
            return cur.rowcount > 0

    def delete_interest(self, topic: str) -> bool:
        """白盒手动删除单条兴趣。"""
        key = (topic or "").strip()
        if not key:
            return False
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM interests WHERE topic = ?", (key,))
            return cur.rowcount > 0

    def list_interests(
        self,
        limit: int = 100,
        *,
        min_score: float = 0.0,
    ) -> list[InterestItem]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM interests
                WHERE score >= ?
                ORDER BY score DESC, updated_at DESC
                LIMIT ?
                """,
                (float(min_score), max(1, int(limit))),
            ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def apply_decay(
        self,
        now_ts: int,
        *,
        inactive_days: int = 7,
        decay_points: float = 5.0,
    ) -> int:
        """超过 `inactive_days` 天未提及的兴趣缓慢扣分（下限 0），返回受影响条数。"""
        cutoff = int(now_ts) - max(1, int(inactive_days)) * 86400
        step = max(0.0, float(decay_points))
        if step <= 0.0:
            return 0
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE interests
                SET score = MAX(0.0, score - ?), updated_at = ?
                WHERE last_mentioned_ts > 0 AND last_mentioned_ts < ? AND score > 0.0
                """,
                (step, int(now_ts), cutoff),
            )
            return int(cur.rowcount)

    def get_active_wakeup_keywords(self, min_score: float = 60.0) -> list[tuple[str, float]]:
        """导出高分活跃兴趣作为 0 Token 唤醒词及归一化权重（0.6~1.0）。"""
        items = self.list_interests(limit=100, min_score=min_score)
        result: list[tuple[str, float]] = []
        for item in items:
            # 将 [min_score, 100] 线性映射到 [0.65, 1.0]
            span = max(1.0, 100.0 - float(min_score))
            norm = max(0.0, min(1.0, (item.score - float(min_score)) / span))
            weight = round(0.65 + 0.35 * norm, 3)
            result.append((item.topic, weight))
        return result
