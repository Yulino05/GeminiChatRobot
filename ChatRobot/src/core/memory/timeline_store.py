"""自我时间线子仓库：持久化脱敏后的第一人称近期经历、日记与主动分享记录。"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Sequence

from core.memory.database import BaseRepository
from core.memory.living_memory_store import compute_content_hash
from core.memory.models import (
    MAX_TIMELINE_SUMMARY_CHARS,
    MAX_TIMELINE_TAG_CHARS,
    TimelineEvent,
)


class TimelineRepository(BaseRepository):
    """负责 `self_timeline` 表的读写、墓碑过滤与未分享素材筛选（严禁写入隐私原话）。"""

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
            WHERE target_table = 'self_timeline' OR content_hash != ''
            """
        ).fetchall()
        target_ids: set[str] = set()
        content_hashes: set[str] = set()
        for r in rows:
            if str(r["target_table"] or "") == "self_timeline":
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
        summary = str(row["first_person_summary"] or "").strip()
        if not summary:
            return False
        return compute_content_hash(summary) in content_hashes

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> TimelineEvent:
        return TimelineEvent(
            id=int(row["id"]),
            timestamp=int(row["timestamp"]),
            sanitized_source_platform=str(row["sanitized_source_platform"] or ""),
            event_type=str(row["event_type"]),
            first_person_summary=str(row["first_person_summary"]),
            source_ref_id=str(row["source_ref_id"] or ""),
            mood_tag=str(row["mood_tag"] or ""),
            shared_at=int(row["shared_at"] or 0),
            created_at=int(row["created_at"] or 0),
        )

    def add_event(
        self,
        *,
        event_type: str,
        first_person_summary: str,
        sanitized_source_platform: str = "",
        source_ref_id: str = "",
        mood_tag: str = "",
        timestamp: int | None = None,
    ) -> int:
        now = int(time.time())
        ts = int(timestamp) if timestamp is not None else now
        etype = (event_type or "").strip()[:MAX_TIMELINE_TAG_CHARS]
        summary = (first_person_summary or "").strip()[:MAX_TIMELINE_SUMMARY_CHARS]
        if not etype:
            raise ValueError("event_type 不能为空")
        if not summary:
            raise ValueError("first_person_summary 不能为空")

        platform = (sanitized_source_platform or "").strip().lower()[:MAX_TIMELINE_TAG_CHARS]
        ref_id = (source_ref_id or "").strip()[:120]
        mtag = (mood_tag or "").strip()[:MAX_TIMELINE_TAG_CHARS]

        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO self_timeline (
                    timestamp, sanitized_source_platform, event_type,
                    first_person_summary, source_ref_id, mood_tag, shared_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (ts, platform, etype, summary, ref_id, mtag, now),
            )
            if cur.lastrowid is None:
                raise RuntimeError("写入时间线事件后未返回 rowid")
            return int(cur.lastrowid)

    def get_recent_events(
        self,
        limit: int = 10,
        *,
        event_types: Sequence[str] | None = None,
        since_ts: int | None = None,
        exclude_platforms: Sequence[str] | None = None,
    ) -> list[TimelineEvent]:
        clauses: list[str] = []
        params: list[object] = []

        if since_ts is not None:
            clauses.append("timestamp >= ?")
            params.append(int(since_ts))
        if event_types:
            types_clean = [t.strip() for t in event_types if t.strip()]
            if types_clean:
                placeholders = ",".join("?" for _ in types_clean)
                clauses.append(f"event_type IN ({placeholders})")
                params.extend(types_clean)
        if exclude_platforms:
            excl_clean = [p.strip().lower() for p in exclude_platforms if p.strip()]
            if excl_clean:
                placeholders = ",".join("?" for _ in excl_clean)
                clauses.append(f"sanitized_source_platform NOT IN ({placeholders})")
                params.extend(excl_clean)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        eff_limit = max(1, int(limit))

        with self._lock:
            tomb_ids, tomb_hashes = self._load_tombstone_index_unlocked()
            cursor = self._conn.execute(
                f"""
                SELECT * FROM self_timeline
                {where_sql}
                ORDER BY timestamp DESC, id DESC
                """,
                params,
            )
            results: list[TimelineEvent] = []
            for row in cursor:
                if self._is_row_tombstoned(row, tomb_ids, tomb_hashes):
                    continue
                results.append(self._row_to_event(row))
                if len(results) >= eff_limit:
                    break
        return results

    def get_events_between(
        self,
        start_ts: int,
        end_ts: int,
        *,
        event_types: Sequence[str] | None = None,
        limit: int = 100,
    ) -> list[TimelineEvent]:
        clauses = ["timestamp >= ?", "timestamp <= ?"]
        params: list[object] = [int(start_ts), int(end_ts)]
        if event_types:
            types_clean = [t.strip() for t in event_types if t.strip()]
            if types_clean:
                placeholders = ",".join("?" for _ in types_clean)
                clauses.append(f"event_type IN ({placeholders})")
                params.extend(types_clean)
        eff_limit = max(1, int(limit))

        with self._lock:
            tomb_ids, tomb_hashes = self._load_tombstone_index_unlocked()
            cursor = self._conn.execute(
                f"""
                SELECT * FROM self_timeline
                WHERE {" AND ".join(clauses)}
                ORDER BY timestamp ASC, id ASC
                """,
                params,
            )
            results: list[TimelineEvent] = []
            for row in cursor:
                if self._is_row_tombstoned(row, tomb_ids, tomb_hashes):
                    continue
                results.append(self._row_to_event(row))
                if len(results) >= eff_limit:
                    break
        return results

    def get_unshared_events(
        self,
        limit: int = 10,
        *,
        event_types: Sequence[str] | None = None,
        since_ts: int | None = None,
    ) -> list[TimelineEvent]:
        clauses = ["shared_at = 0"]
        params: list[object] = []
        if since_ts is not None:
            clauses.append("timestamp >= ?")
            params.append(int(since_ts))
        if event_types:
            types_clean = [t.strip() for t in event_types if t.strip()]
            if types_clean:
                placeholders = ",".join("?" for _ in types_clean)
                clauses.append(f"event_type IN ({placeholders})")
                params.extend(types_clean)
        eff_limit = max(1, int(limit))

        with self._lock:
            tomb_ids, tomb_hashes = self._load_tombstone_index_unlocked()
            cursor = self._conn.execute(
                f"""
                SELECT * FROM self_timeline
                WHERE {" AND ".join(clauses)}
                ORDER BY timestamp DESC, id DESC
                """,
                params,
            )
            results: list[TimelineEvent] = []
            for row in cursor:
                if self._is_row_tombstoned(row, tomb_ids, tomb_hashes):
                    continue
                results.append(self._row_to_event(row))
                if len(results) >= eff_limit:
                    break
        return results

    def revoke_timeline_event(
        self,
        event_id: int,
        *,
        deleted_by: str = "manual_revoke",
        reason: str = "revoked",
        now_ts: int | None = None,
    ) -> bool:
        """为指定时间线事件写入 `self_timeline` 墓碑（含非空 `content_hash`），防下游召回回流。"""
        ts = self._resolve_ts(now_ts)
        eid = int(event_id)
        with self._lock:
            self._begin_tx()
            try:
                row = self._conn.execute(
                    "SELECT id, first_person_summary FROM self_timeline WHERE id = ?",
                    (eid,),
                ).fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    return False
                summary = str(row["first_person_summary"] or "").strip()
                c_hash = compute_content_hash(summary) if summary else ""
                existing = self._conn.execute(
                    """
                    SELECT 1 FROM memory_tombstones
                    WHERE target_table = 'self_timeline'
                      AND target_id = ?
                      AND content_hash = ?
                    LIMIT 1
                    """,
                    (str(eid), c_hash),
                ).fetchone()
                if existing is not None:
                    self._conn.execute("COMMIT")
                    return False
                self._conn.execute(
                    """
                    INSERT INTO memory_tombstones (
                        target_table, target_id, content_hash, reason, deleted_by, created_at
                    ) VALUES ('self_timeline', ?, ?, ?, ?, ?)
                    """,
                    (
                        str(eid),
                        c_hash,
                        str(reason or "").strip(),
                        str(deleted_by or "").strip(),
                        ts,
                    ),
                )
                self._conn.execute("COMMIT")
                return True
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def mark_shared(self, event_id: int, shared_at: int | None = None) -> bool:
        ts = int(shared_at) if shared_at is not None else int(time.time())
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE self_timeline SET shared_at = ? WHERE id = ?",
                (ts, int(event_id)),
            )
            return cur.rowcount > 0

    def count_events(
        self,
        *,
        since_ts: int | None = None,
        event_types: Sequence[str] | None = None,
    ) -> int:
        clauses: list[str] = []
        params: list[object] = []
        if since_ts is not None:
            clauses.append("timestamp >= ?")
            params.append(int(since_ts))
        if event_types:
            types_clean = [t.strip() for t in event_types if t.strip()]
            if types_clean:
                placeholders = ",".join("?" for _ in types_clean)
                clauses.append(f"event_type IN ({placeholders})")
                params.extend(types_clean)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            tomb_ids, tomb_hashes = self._load_tombstone_index_unlocked()
            if not tomb_ids and not tomb_hashes:
                row = self._conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM self_timeline {where_sql}",
                    params,
                ).fetchone()
                return int(row["cnt"]) if row else 0
            cursor = self._conn.execute(
                f"SELECT id, first_person_summary FROM self_timeline {where_sql}",
                params,
            )
            return sum(
                1 for row in cursor if not self._is_row_tombstoned(row, tomb_ids, tomb_hashes)
            )
