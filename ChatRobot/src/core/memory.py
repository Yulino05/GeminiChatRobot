"""基于 SQLite (Memory.db) 的群聊短期上下文、长期群友印象与聊天总结存储。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

# === 数据库字段长度上限常数 ===
# 单条群友关系描述的最大存储字符数
_MAX_RELATION_CHARS: int = 40
# 本会话热梗关键词的最大存储字符数
_MAX_MEME_KEYWORD_CHARS: int = 40
# 本会话热梗含义说明的最大存储字符数
_MAX_MEME_MEANING_CHARS: int = 160
# 主人深层记忆分类标签的最大存储字符数
_MAX_OWNER_MEM_CATEGORY_CHARS: int = 12
# 主人深层记忆正文的最大存储字符数
_MAX_OWNER_MEM_CONTENT_CHARS: int = 160
# 主人纪念日月日字段（MM-DD）的固定最大长度
_MAX_OWNER_MEM_MMDD_CHARS: int = 5


@dataclass
class StoredMessage:
    id: int
    group_id: int
    message_id: int | None
    user_id: int
    nickname: str
    role: str
    content: str
    image_urls: list[str]
    image_caption: str
    created_at: int


@dataclass
class UserProfile:
    group_id: int
    user_id: int
    nickname: str
    memo: str
    updated_at: int
    traits: str = ""


@dataclass
class UserRelation:
    group_id: int
    user_a: int
    user_b: int
    nick_a: str
    nick_b: str
    relation: str
    updated_at: int


@dataclass
class StoredMeme:
    group_id: int
    keyword: str
    meaning: str
    auto_trigger: bool
    updated_at: int


@dataclass
class OwnerMemory:
    id: int
    owner_id: int
    category: str
    content: str
    share_in_group: bool
    event_mmdd: str
    expires_at: int | None
    created_at: int
    updated_at: int


class MemoryStore:
    """轻量 SQLite 记忆层（普通群友表按 group_id 严格隔离；owner_memories 为主人专属全局深层记忆）。"""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=15.0,
        )
        self._conn.row_factory = sqlite3.Row
        self.init_db()

    def init_db(self) -> None:
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")

            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id INTEGER NOT NULL,
                    message_id INTEGER,
                    user_id INTEGER NOT NULL,
                    nickname TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    image_urls TEXT NOT NULL DEFAULT '[]',
                    image_caption TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_messages_group_time
                    ON messages (group_id, created_at DESC);

                CREATE INDEX IF NOT EXISTS idx_messages_group_id
                    ON messages (group_id, id DESC);

                CREATE INDEX IF NOT EXISTS idx_messages_group_msgid
                    ON messages (group_id, message_id);

                CREATE TABLE IF NOT EXISTS session_meta (
                    group_id INTEGER PRIMARY KEY,
                    last_growth_msg_id INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS user_profiles (
                    group_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    nickname TEXT NOT NULL,
                    memo TEXT NOT NULL DEFAULT '',
                    traits TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (group_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS user_relations (
                    group_id INTEGER NOT NULL,
                    user_a INTEGER NOT NULL,
                    user_b INTEGER NOT NULL,
                    relation TEXT NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (group_id, user_a, user_b)
                );

                CREATE INDEX IF NOT EXISTS idx_relations_group
                    ON user_relations (group_id, updated_at DESC);

                CREATE TABLE IF NOT EXISTS summaries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id INTEGER NOT NULL,
                    start_time INTEGER NOT NULL,
                    end_time INTEGER NOT NULL,
                    summary_text TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_summaries_group_time
                    ON summaries (group_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS image_cache (
                    sha256 TEXT PRIMARY KEY,
                    caption TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS session_memes (
                    group_id INTEGER NOT NULL,
                    keyword TEXT NOT NULL,
                    meaning TEXT NOT NULL,
                    auto_trigger INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (group_id, keyword)
                );

                CREATE TABLE IF NOT EXISTS owner_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id INTEGER NOT NULL,
                    category TEXT NOT NULL DEFAULT '偏好',
                    content TEXT NOT NULL,
                    share_in_group INTEGER NOT NULL DEFAULT 1,
                    event_mmdd TEXT NOT NULL DEFAULT '',
                    expires_at INTEGER,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_owner_memories_lookup
                    ON owner_memories (owner_id, share_in_group, updated_at DESC);
                """
            )
            # 兼容旧版 Memory.db：自动补齐新增列
            cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(user_profiles)").fetchall()
            }
            if "traits" not in cols:
                self._conn.execute(
                    "ALTER TABLE user_profiles ADD COLUMN traits TEXT NOT NULL DEFAULT ''"
                )
            meta_cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(session_meta)").fetchall()
            }
            if "last_owner_mem_msg_id" not in meta_cols:
                self._conn.execute(
                    "ALTER TABLE session_meta ADD COLUMN last_owner_mem_msg_id INTEGER NOT NULL DEFAULT 0"
                )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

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
            group_id=int(row["group_id"]),
            message_id=int(row["message_id"]) if row["message_id"] is not None else None,
            user_id=int(row["user_id"]),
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
        group_id: int,
        user_id: int,
        nickname: str,
        role: str,
        content: str,
        message_id: int | None = None,
        image_urls: list[str] | None = None,
        image_caption: str = "",
        created_at: int | None = None,
    ) -> int:
        ts = created_at if created_at is not None else int(time.time())
        urls_json = json.dumps(image_urls or [], ensure_ascii=False)
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                INSERT INTO messages (
                    group_id, message_id, user_id, nickname, role,
                    content, image_urls, image_caption, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    message_id,
                    user_id,
                    nickname,
                    role,
                    content,
                    urls_json,
                    image_caption,
                    ts,
                ),
            )
            return int(cursor.lastrowid)

    def update_image_caption(self, row_id: int, caption: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE messages SET image_caption = ? WHERE id = ?",
                (caption.strip(), row_id),
            )

    def get_recent_messages(
        self,
        group_id: int,
        limit: int = 25,
        max_age_seconds: int | None = None,
    ) -> list[StoredMessage]:
        with self._lock:
            if max_age_seconds is not None and max_age_seconds > 0:
                cutoff = int(time.time()) - int(max_age_seconds)
                rows = self._conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE group_id = ? AND created_at >= ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (group_id, cutoff, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE group_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (group_id, limit),
                ).fetchall()
        # 翻转为按时间正序，方便拼接对话上下文
        return [self._row_to_message(row) for row in reversed(rows)]

    def get_messages_after_id(
        self,
        group_id: int,
        after_id: int,
        limit: int = 120,
    ) -> list[StoredMessage]:
        """按自增 ID 水位线获取尚未提炼过的新消息（按时间正序）。"""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM messages
                WHERE group_id = ? AND id > ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (group_id, after_id, limit),
            ).fetchall()
        return [self._row_to_message(row) for row in rows]

    def count_user_messages_after(self, group_id: int, after_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM messages
                WHERE group_id = ? AND id > ? AND role = 'user'
                """,
                (group_id, after_id),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def get_last_growth_msg_id(self, group_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT last_growth_msg_id FROM session_meta WHERE group_id = ?",
                (group_id,),
            ).fetchone()
        return int(row["last_growth_msg_id"]) if row else 0

    def set_last_growth_msg_id(self, group_id: int, msg_row_id: int) -> None:
        ts = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO session_meta (group_id, last_growth_msg_id, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    last_growth_msg_id = excluded.last_growth_msg_id,
                    updated_at = excluded.updated_at
                """,
                (group_id, int(msg_row_id), ts),
            )

    def get_messages_since(
        self,
        group_id: int,
        since_ts: int,
        limit: int = 300,
    ) -> list[StoredMessage]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM messages
                WHERE group_id = ? AND created_at >= ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (group_id, since_ts, limit),
            ).fetchall()
        return [self._row_to_message(row) for row in reversed(rows)]

    def get_message_by_onebot_id(
        self,
        group_id: int,
        message_id: int,
    ) -> StoredMessage | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM messages
                WHERE group_id = ? AND message_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (group_id, message_id),
            ).fetchone()
        return self._row_to_message(row) if row else None

    @staticmethod
    def _row_to_profile(row: sqlite3.Row) -> UserProfile:
        return UserProfile(
            group_id=int(row["group_id"]),
            user_id=int(row["user_id"]),
            nickname=str(row["nickname"]),
            memo=str(row["memo"] or ""),
            traits=str(row["traits"] or ""),
            updated_at=int(row["updated_at"]),
        )

    def upsert_user_profile(
        self,
        group_id: int,
        user_id: int,
        nickname: str,
        memo: str | None = None,
        traits: str | None = None,
    ) -> None:
        clean_nick = nickname.strip() or str(user_id)
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT nickname, memo, traits FROM user_profiles WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            ).fetchone()
            # 仅同步昵称且昵称未变时跳过写盘，避免每次发言无意义刷新 updated_at
            if existing and memo is None and traits is None and str(existing["nickname"]) == clean_nick:
                return
            ts = int(time.time())
            final_memo = existing["memo"] if (memo is None and existing) else (memo or "")
            final_traits = existing["traits"] if (traits is None and existing) else (traits or "")
            self._conn.execute(
                """
                INSERT INTO user_profiles (group_id, user_id, nickname, memo, traits, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id, user_id) DO UPDATE SET
                    nickname = excluded.nickname,
                    memo = excluded.memo,
                    traits = excluded.traits,
                    updated_at = excluded.updated_at
                """,
                (
                    group_id,
                    user_id,
                    clean_nick,
                    final_memo.strip()[:120],
                    final_traits.strip()[:80],
                    ts,
                ),
            )

    def update_user_traits(
        self,
        group_id: int,
        user_id: int,
        traits: str,
        nickname: str | None = None,
    ) -> None:
        """更新自动成长的性格/喜好标签（不覆盖手动 /记住 写的 memo）。"""
        clean_traits = traits.strip()[:80]
        if not clean_traits:
            return
        ts = int(time.time())
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT nickname, memo FROM user_profiles WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            ).fetchone()
            final_nick = nickname or (str(existing["nickname"]) if existing else str(user_id))
            final_memo = str(existing["memo"]) if existing else ""
            self._conn.execute(
                """
                INSERT INTO user_profiles (group_id, user_id, nickname, memo, traits, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id, user_id) DO UPDATE SET
                    nickname = excluded.nickname,
                    traits = excluded.traits,
                    updated_at = excluded.updated_at
                """,
                (group_id, user_id, final_nick, final_memo, clean_traits, ts),
            )

    def get_group_profiles(self, group_id: int, limit: int = 20) -> list[UserProfile]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM user_profiles
                WHERE group_id = ? AND (memo != '' OR traits != '')
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (group_id, limit),
            ).fetchall()
        return [self._row_to_profile(row) for row in rows]

    def get_profiles_for_users(
        self,
        group_id: int,
        user_ids: Sequence[int],
    ) -> list[UserProfile]:
        """仅查询当前在场成员的性格与备注，节省上下文 Token。"""
        unique_ids = sorted({int(uid) for uid in user_ids})
        if not unique_ids:
            return []
        placeholders = ",".join("?" for _ in unique_ids)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM user_profiles
                WHERE group_id = ? AND user_id IN ({placeholders})
                  AND (memo != '' OR traits != '')
                ORDER BY updated_at DESC
                """,
                (group_id, *unique_ids),
            ).fetchall()
        return [self._row_to_profile(row) for row in rows]

    def get_user_profile(self, group_id: int, user_id: int) -> UserProfile | None:
        """查询当前会话中指定 QQ 的档案。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM user_profiles WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            ).fetchone()
        return self._row_to_profile(row) if row else None

    def upsert_relation(
        self,
        group_id: int,
        user_1: int,
        user_2: int,
        relation: str,
    ) -> None:
        """记录本群内两位成员之间的轻量关系（自动排序防重复，严格按群隔离）。"""
        clean = relation.strip()[:_MAX_RELATION_CHARS]
        if not clean or user_1 == user_2:
            return
        ua, ub = (user_1, user_2) if user_1 < user_2 else (user_2, user_1)
        ts = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO user_relations (group_id, user_a, user_b, relation, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(group_id, user_a, user_b) DO UPDATE SET
                    relation = excluded.relation,
                    updated_at = excluded.updated_at
                """,
                (group_id, ua, ub, clean, ts),
            )

    def delete_relation(self, group_id: int, user_1: int, user_2: int) -> bool:
        ua, ub = (user_1, user_2) if user_1 < user_2 else (user_2, user_1)
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "DELETE FROM user_relations WHERE group_id = ? AND user_a = ? AND user_b = ?",
                (group_id, ua, ub),
            )
            return cursor.rowcount > 0

    def _hydrate_relations(self, group_id: int, rows: Sequence[sqlite3.Row]) -> list[UserRelation]:
        if not rows:
            return []
        uids = {int(r["user_a"]) for r in rows} | {int(r["user_b"]) for r in rows}
        nicks = self.get_known_nicknames(group_id, list(uids))
        return [
            UserRelation(
                group_id=int(r["group_id"]),
                user_a=int(r["user_a"]),
                user_b=int(r["user_b"]),
                nick_a=nicks.get(int(r["user_a"]), str(r["user_a"])),
                nick_b=nicks.get(int(r["user_b"]), str(r["user_b"])),
                relation=str(r["relation"]),
                updated_at=int(r["updated_at"]),
            )
            for r in rows
        ]

    def get_group_relations(self, group_id: int, limit: int = 20) -> list[UserRelation]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM user_relations
                WHERE group_id = ?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (group_id, limit),
            ).fetchall()
        return self._hydrate_relations(group_id, rows)

    def get_relations_for_users(
        self,
        group_id: int,
        user_ids: Sequence[int],
        limit: int = 12,
    ) -> list[UserRelation]:
        """仅查询涉及当前在场成员的关系（省 Token 且精准）。"""
        unique_ids = sorted({int(uid) for uid in user_ids})
        if not unique_ids:
            return []
        placeholders = ",".join("?" for _ in unique_ids)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM user_relations
                WHERE group_id = ?
                  AND (user_a IN ({placeholders}) OR user_b IN ({placeholders}))
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (group_id, *unique_ids, *unique_ids, limit),
            ).fetchall()
        return self._hydrate_relations(group_id, rows)

    def get_known_nicknames(self, group_id: int, user_ids: Sequence[int]) -> dict[int, str]:
        """批量查询当前会话内已知成员的昵称，用于将 @QQ号 翻译为 @昵称。"""
        unique_ids = sorted({int(uid) for uid in user_ids})
        if not unique_ids:
            return {}
        placeholders = ",".join("?" for _ in unique_ids)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT user_id, nickname FROM user_profiles WHERE group_id = ? AND user_id IN ({placeholders})",
                (group_id, *unique_ids),
            ).fetchall()
        return {int(row["user_id"]): str(row["nickname"]) for row in rows if row["nickname"]}

    def find_user_id_by_nickname(self, group_id: int, name_query: str) -> int | None:
        """在当前会话内按昵称或备注模糊查找成员 QQ 号。"""
        query = (name_query or "").strip()
        if not query:
            return None
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT user_id, nickname, memo FROM user_profiles
                WHERE group_id = ?
                ORDER BY updated_at DESC
                LIMIT 200
                """,
                (group_id,),
            ).fetchall()
        q_lower = query.lower()
        # 优先精确匹配昵称
        for row in rows:
            nick = str(row["nickname"] or "").strip()
            if nick and nick.lower() == q_lower:
                return int(row["user_id"])
        # 其次子串匹配昵称或备注
        for row in rows:
            nick = str(row["nickname"] or "").strip().lower()
            memo = str(row["memo"] or "").strip().lower()
            if (nick and (q_lower in nick or nick in q_lower)) or (memo and q_lower in memo):
                return int(row["user_id"])
        return None

    def save_summary(
        self,
        group_id: int,
        start_time: int,
        end_time: int,
        summary_text: str,
    ) -> int:
        ts = int(time.time())
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                INSERT INTO summaries (group_id, start_time, end_time, summary_text, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (group_id, start_time, end_time, summary_text, ts),
            )
            return int(cursor.lastrowid)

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

    def delete_user_profile_memo(self, group_id: int, user_id: int) -> bool:
        """清除指定成员的长期印象备注与自动提炼性格，返回是否原本存在有效档案。"""
        ts = int(time.time())
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT memo, traits FROM user_profiles WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            ).fetchone()
            if not existing or (
                not str(existing["memo"] or "").strip()
                and not str(existing["traits"] or "").strip()
            ):
                return False
            self._conn.execute(
                "UPDATE user_profiles SET memo = '', traits = '', updated_at = ? WHERE group_id = ? AND user_id = ?",
                (ts, group_id, user_id),
            )
            return True

    def clear_session_messages(self, group_id: int) -> int:
        """清空指定会话的聊天流水并重置成长水位线（保留群友长期印象与图片缓存）。"""
        ts = int(time.time())
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "DELETE FROM messages WHERE group_id = ?",
                (group_id,),
            )
            self._conn.execute(
                """
                INSERT INTO session_meta (group_id, last_growth_msg_id, updated_at)
                VALUES (?, 0, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    last_growth_msg_id = 0,
                    updated_at = excluded.updated_at
                """,
                (group_id, ts),
            )
            return int(cursor.rowcount)

    def count_session_messages(self, group_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM messages WHERE group_id = ?",
                (group_id,),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def upsert_meme(
        self,
        group_id: int,
        keyword: str,
        meaning: str,
        auto_trigger: bool = False,
    ) -> None:
        clean_kw = keyword.strip()[:_MAX_MEME_KEYWORD_CHARS]
        clean_meaning = meaning.strip()[:_MAX_MEME_MEANING_CHARS]
        if not clean_kw or not clean_meaning:
            return
        ts = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO session_memes (group_id, keyword, meaning, auto_trigger, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(group_id, keyword) DO UPDATE SET
                    meaning = excluded.meaning,
                    auto_trigger = excluded.auto_trigger,
                    updated_at = excluded.updated_at
                """,
                (group_id, clean_kw, clean_meaning, 1 if auto_trigger else 0, ts),
            )

    def delete_meme(self, group_id: int, keyword: str) -> bool:
        clean_kw = keyword.strip()
        if not clean_kw:
            return False
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "DELETE FROM session_memes WHERE group_id = ? AND lower(keyword) = lower(?)",
                (group_id, clean_kw),
            )
            return cursor.rowcount > 0

    def get_session_memes(self, group_id: int, limit: int = 100) -> list[StoredMeme]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM session_memes
                WHERE group_id = ?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (group_id, limit),
            ).fetchall()
        return [
            StoredMeme(
                group_id=int(r["group_id"]),
                keyword=str(r["keyword"]),
                meaning=str(r["meaning"]),
                auto_trigger=bool(r["auto_trigger"]),
                updated_at=int(r["updated_at"]),
            )
            for r in rows
        ]

    # === 主人全局深层记忆（仅针对 OWNER_QQ，可按 share_in_group 安全跨群共享） ===

    def get_last_owner_mem_msg_id(self, session_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT last_owner_mem_msg_id FROM session_meta WHERE group_id = ?",
                (session_id,),
            ).fetchone()
        return int(row["last_owner_mem_msg_id"]) if row else 0

    def set_last_owner_mem_msg_id(self, session_id: int, msg_row_id: int) -> None:
        ts = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO session_meta (group_id, last_growth_msg_id, last_owner_mem_msg_id, updated_at)
                VALUES (?, 0, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    last_owner_mem_msg_id = MAX(last_owner_mem_msg_id, excluded.last_owner_mem_msg_id),
                    updated_at = excluded.updated_at
                """,
                (session_id, msg_row_id, ts),
            )

    def upsert_owner_memory(
        self,
        *,
        owner_id: int,
        category: str,
        content: str,
        share_in_group: bool = True,
        event_mmdd: str = "",
        expires_at: int | None = None,
    ) -> int:
        """写入或更新一条主人深层记忆（同内容或同纪念日日期自动合并去重）。"""
        clean_cat = (category or "偏好").strip()[:_MAX_OWNER_MEM_CATEGORY_CHARS] or "偏好"
        clean_content = (content or "").strip()[:_MAX_OWNER_MEM_CONTENT_CHARS]
        clean_mmdd = (event_mmdd or "").strip()[:_MAX_OWNER_MEM_MMDD_CHARS]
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
                (owner_id, clean_content),
            ).fetchone()
            if existing is None and clean_mmdd and clean_cat == "纪念日":
                existing = self._conn.execute(
                    """
                    SELECT id FROM owner_memories
                    WHERE owner_id = ? AND category = '纪念日' AND event_mmdd = ?
                    LIMIT 1
                    """,
                    (owner_id, clean_mmdd),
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
                    owner_id,
                    clean_cat,
                    clean_content,
                    1 if share_in_group else 0,
                    clean_mmdd,
                    expires_at,
                    ts,
                    ts,
                ),
            )
            return int(cursor.lastrowid)

    def get_owner_memories(
        self,
        owner_ids: Sequence[int],
        *,
        for_group: bool = False,
        limit: int = 15,
        now_ts: int | None = None,
    ) -> list[OwnerMemory]:
        """读取有效（未过期）的主人深层记忆；群聊场景自动过滤私密条目。"""
        unique_ids = sorted({int(uid) for uid in owner_ids})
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
                owner_id=int(r["owner_id"]),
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

    def delete_owner_memory(self, owner_ids: Sequence[int], id_or_keyword: str) -> int:
        """按记忆编号 (#ID) 或关键词子串删除主人深层记忆，返回删除条数。"""
        unique_ids = sorted({int(uid) for uid in owner_ids})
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

    def count_owner_memories(self, owner_ids: Sequence[int], now_ts: int | None = None) -> int:
        unique_ids = sorted({int(uid) for uid in owner_ids})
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
