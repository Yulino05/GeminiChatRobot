"""成员性格备注档案与成员关系图谱子仓库 (ProfileRepository，按会话严格隔离)。"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Sequence

from core.identifiers import SessionId, UserId
from core.memory.database import BaseRepository
from core.memory.models import (
    MAX_PROFILE_MEMO_CHARS,
    MAX_PROFILE_TRAITS_CHARS,
    MAX_RELATION_CHARS,
    UserProfile,
    UserRelation,
    resolve_session_key,
    resolve_user_key,
)


class ProfileRepository(BaseRepository):
    """负责单会话内的成员性格/备注档案、双向关系以及昵称到用户 ID 的查找。"""

    @staticmethod
    def _row_to_profile(row: sqlite3.Row) -> UserProfile:
        return UserProfile(
            session_id=str(row["session_id"]),
            user_id=str(row["user_id"]),
            nickname=str(row["nickname"]),
            memo=str(row["memo"] or ""),
            traits=str(row["traits"] or ""),
            updated_at=int(row["updated_at"]),
        )

    def upsert_user_profile(
        self,
        session_id: SessionId | int | None = None,
        user_id: UserId | int = "",
        nickname: str = "",
        memo: str | None = None,
        traits: str | None = None,
        *,
        group_id: SessionId | int | None = None,
    ) -> None:
        sid = resolve_session_key(session_id, group_id)
        uid = resolve_user_key(user_id)
        clean_nick = nickname.strip() or uid
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT nickname, memo, traits FROM user_profiles WHERE session_id = ? AND user_id = ?",
                (sid, uid),
            ).fetchone()
            if existing and memo is None and traits is None and str(existing["nickname"]) == clean_nick:
                return
            ts = int(time.time())
            final_memo = existing["memo"] if (memo is None and existing) else (memo or "")
            final_traits = existing["traits"] if (traits is None and existing) else (traits or "")
            self._conn.execute(
                """
                INSERT INTO user_profiles (session_id, user_id, nickname, memo, traits, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, user_id) DO UPDATE SET
                    nickname = excluded.nickname,
                    memo = excluded.memo,
                    traits = excluded.traits,
                    updated_at = excluded.updated_at
                """,
                (
                    sid,
                    uid,
                    clean_nick,
                    str(final_memo).strip()[:MAX_PROFILE_MEMO_CHARS],
                    str(final_traits).strip()[:MAX_PROFILE_TRAITS_CHARS],
                    ts,
                ),
            )

    def update_user_traits(
        self,
        session_id: SessionId | int | None = None,
        user_id: UserId | int = "",
        traits: str = "",
        nickname: str | None = None,
        *,
        group_id: SessionId | int | None = None,
    ) -> None:
        sid = resolve_session_key(session_id, group_id)
        uid = resolve_user_key(user_id)
        clean_traits = traits.strip()[:MAX_PROFILE_TRAITS_CHARS]
        if not clean_traits:
            return
        ts = int(time.time())
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT nickname, memo FROM user_profiles WHERE session_id = ? AND user_id = ?",
                (sid, uid),
            ).fetchone()
            final_nick = nickname or (str(existing["nickname"]) if existing else uid)
            final_memo = str(existing["memo"]) if existing else ""
            self._conn.execute(
                """
                INSERT INTO user_profiles (session_id, user_id, nickname, memo, traits, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, user_id) DO UPDATE SET
                    nickname = excluded.nickname,
                    traits = excluded.traits,
                    updated_at = excluded.updated_at
                """,
                (sid, uid, final_nick, final_memo, clean_traits, ts),
            )

    def get_session_profiles(self, session_id: SessionId | int, limit: int = 20) -> list[UserProfile]:
        sid = resolve_session_key(session_id)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM user_profiles
                WHERE session_id = ? AND (memo != '' OR traits != '')
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (sid, limit),
            ).fetchall()
        return [self._row_to_profile(row) for row in rows]

    def get_profiles_for_users(
        self,
        session_id: SessionId | int,
        user_ids: Sequence[UserId | int],
    ) -> list[UserProfile]:
        sid = resolve_session_key(session_id)
        unique_ids = sorted({resolve_user_key(uid) for uid in user_ids if str(uid).strip()})
        if not unique_ids:
            return []
        placeholders = ",".join("?" for _ in unique_ids)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM user_profiles
                WHERE session_id = ? AND user_id IN ({placeholders})
                  AND (memo != '' OR traits != '')
                ORDER BY updated_at DESC
                """,
                (sid, *unique_ids),
            ).fetchall()
        return [self._row_to_profile(row) for row in rows]

    def get_user_profile(
        self,
        session_id: SessionId | int,
        user_id: UserId | int,
    ) -> UserProfile | None:
        sid = resolve_session_key(session_id)
        uid = resolve_user_key(user_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM user_profiles WHERE session_id = ? AND user_id = ?",
                (sid, uid),
            ).fetchone()
        return self._row_to_profile(row) if row else None

    def delete_user_profile_memo(
        self,
        session_id: SessionId | int,
        user_id: UserId | int,
    ) -> bool:
        sid = resolve_session_key(session_id)
        uid = resolve_user_key(user_id)
        ts = int(time.time())
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT memo, traits FROM user_profiles WHERE session_id = ? AND user_id = ?",
                (sid, uid),
            ).fetchone()
            if not existing or (
                not str(existing["memo"] or "").strip()
                and not str(existing["traits"] or "").strip()
            ):
                return False
            self._conn.execute(
                "UPDATE user_profiles SET memo = '', traits = '', updated_at = ? WHERE session_id = ? AND user_id = ?",
                (ts, sid, uid),
            )
            return True

    def upsert_relation(
        self,
        session_id: SessionId | int,
        user_1: UserId | int,
        user_2: UserId | int,
        relation: str,
    ) -> None:
        sid = resolve_session_key(session_id)
        u1 = resolve_user_key(user_1)
        u2 = resolve_user_key(user_2)
        clean = relation.strip()[:MAX_RELATION_CHARS]
        if not clean or u1 == u2:
            return
        ua, ub = (u1, u2) if u1 < u2 else (u2, u1)
        ts = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO user_relations (session_id, user_a, user_b, relation, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(session_id, user_a, user_b) DO UPDATE SET
                    relation = excluded.relation,
                    updated_at = excluded.updated_at
                """,
                (sid, ua, ub, clean, ts),
            )

    def delete_relation(
        self,
        session_id: SessionId | int,
        user_1: UserId | int,
        user_2: UserId | int,
    ) -> bool:
        sid = resolve_session_key(session_id)
        u1 = resolve_user_key(user_1)
        u2 = resolve_user_key(user_2)
        ua, ub = (u1, u2) if u1 < u2 else (u2, u1)
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "DELETE FROM user_relations WHERE session_id = ? AND user_a = ? AND user_b = ?",
                (sid, ua, ub),
            )
            return cursor.rowcount > 0

    def _hydrate_relations(self, sid: SessionId, rows: Sequence[sqlite3.Row]) -> list[UserRelation]:
        if not rows:
            return []
        uids = {str(r["user_a"]) for r in rows} | {str(r["user_b"]) for r in rows}
        nicks = self.get_known_nicknames(sid, list(uids))
        return [
            UserRelation(
                session_id=str(r["session_id"]),
                user_a=str(r["user_a"]),
                user_b=str(r["user_b"]),
                nick_a=nicks.get(str(r["user_a"]), str(r["user_a"])),
                nick_b=nicks.get(str(r["user_b"]), str(r["user_b"])),
                relation=str(r["relation"]),
                updated_at=int(r["updated_at"]),
            )
            for r in rows
        ]

    def get_session_relations(self, session_id: SessionId | int, limit: int = 20) -> list[UserRelation]:
        sid = resolve_session_key(session_id)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM user_relations
                WHERE session_id = ?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (sid, limit),
            ).fetchall()
        return self._hydrate_relations(sid, rows)

    def get_relations_for_users(
        self,
        session_id: SessionId | int,
        user_ids: Sequence[UserId | int],
        limit: int = 12,
    ) -> list[UserRelation]:
        sid = resolve_session_key(session_id)
        unique_ids = sorted({resolve_user_key(uid) for uid in user_ids if str(uid).strip()})
        if not unique_ids:
            return []
        placeholders = ",".join("?" for _ in unique_ids)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM user_relations
                WHERE session_id = ?
                  AND (user_a IN ({placeholders}) OR user_b IN ({placeholders}))
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (sid, *unique_ids, *unique_ids, limit),
            ).fetchall()
        return self._hydrate_relations(sid, rows)

    def get_known_nicknames(
        self,
        session_id: SessionId | int,
        user_ids: Sequence[UserId | int],
    ) -> dict[UserId, str]:
        sid = resolve_session_key(session_id)
        unique_ids = sorted({resolve_user_key(uid) for uid in user_ids if str(uid).strip()})
        if not unique_ids:
            return {}
        placeholders = ",".join("?" for _ in unique_ids)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT user_id, nickname FROM user_profiles WHERE session_id = ? AND user_id IN ({placeholders})",
                (sid, *unique_ids),
            ).fetchall()
        return {str(row["user_id"]): str(row["nickname"]) for row in rows if row["nickname"]}

    def find_user_id_by_nickname(
        self,
        session_id: SessionId | int,
        name_query: str,
    ) -> UserId | None:
        sid = resolve_session_key(session_id)
        query = (name_query or "").strip()
        if not query:
            return None
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT user_id, nickname, memo FROM user_profiles
                WHERE session_id = ?
                ORDER BY updated_at DESC
                LIMIT 200
                """,
                (sid,),
            ).fetchall()
        q_lower = query.lower()
        for row in rows:
            nick = str(row["nickname"] or "").strip()
            if nick and nick.lower() == q_lower:
                return str(row["user_id"])
        for row in rows:
            nick = str(row["nickname"] or "").strip().lower()
            memo = str(row["memo"] or "").strip().lower()
            if (nick and (q_lower in nick or nick in q_lower)) or (memo and q_lower in memo):
                return str(row["user_id"])
        return None
