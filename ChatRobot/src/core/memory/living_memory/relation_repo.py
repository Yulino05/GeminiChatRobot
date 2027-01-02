"""确定性数值关系子仓库（RelationRepo，0 LLM，公域物理禁写）。"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence

from core.identifiers import SessionId, UserId, normalize_session_id, normalize_user_id
from core.memory.living_memory.models import (
    FRICTION_HALF_LIFE_DAYS,
    RelationState,
    _clamp,
    is_writable_private_session,
)
from core.memory.living_memory.tx import LivingMemoryTxContext


class RelationRepo:
    """管理 `relation_state` 表的确定性数值关系读写与半衰期衰减。"""

    def __init__(self, tx: LivingMemoryTxContext) -> None:
        self._tx = tx

    @staticmethod
    def row_to_relation(row: sqlite3.Row) -> RelationState:
        return RelationState(
            session_id=str(row["session_id"]),
            user_id=str(row["user_id"]),
            familiarity=float(row["familiarity"]),
            affinity=float(row["affinity"]),
            recent_friction=float(row["recent_friction"]),
            interaction_count=int(row["interaction_count"]),
            last_interacted_at=int(row["last_interacted_at"]),
            updated_at=int(row["updated_at"]),
        )

    def record_relation_interaction(
        self,
        session_id: SessionId,
        user_id: UserId,
        *,
        affinity_delta: float = 0.0,
        friction_delta: float = 0.0,
        now_ts: int | None = None,
    ) -> RelationState | None:
        sid = self._tx.resolve_private_sid(session_id, action="record_relation_interaction")
        if sid is None:
            return None
        uid = normalize_user_id(user_id)
        if not uid:
            raise ValueError("user_id 不能为空")
        ts = self._tx.resolve_ts(now_ts)
        clamped_aff_delta = _clamp(float(affinity_delta), -0.15, 0.15)
        clamped_fric_delta = _clamp(float(friction_delta), 0.0, 0.35)

        with self._tx.immediate_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM relation_state WHERE session_id = ? AND user_id = ?",
                (sid, uid),
            ).fetchone()
            if row is None:
                prev_fam = 0.0
                prev_aff = 0.0
                prev_fric = 0.0
                prev_cnt = 0
                prev_last_ts = 0
            else:
                prev_fam = float(row["familiarity"])
                prev_aff = float(row["affinity"])
                prev_fric = float(row["recent_friction"])
                prev_cnt = int(row["interaction_count"])
                prev_last_ts = int(row["last_interacted_at"])

            if prev_last_ts > 0 and ts > prev_last_ts:
                elapsed_days = (ts - prev_last_ts) / 86400.0
                decay = 0.5 ** (elapsed_days / FRICTION_HALF_LIFE_DAYS)
            else:
                decay = 1.0

            new_cnt = prev_cnt + 1
            new_fam = _clamp(prev_fam + 0.03 * (1.0 - prev_fam), 0.0, 1.0)
            new_aff = _clamp(prev_aff + clamped_aff_delta, -1.0, 1.0)
            new_fric = _clamp(prev_fric * decay + clamped_fric_delta, 0.0, 1.0)
            new_last_ts = max(prev_last_ts, ts) if prev_last_ts > 0 else ts

            conn.execute(
                """
                INSERT INTO relation_state (
                    session_id, user_id, familiarity, affinity,
                    recent_friction, interaction_count, last_interacted_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, user_id) DO UPDATE SET
                    familiarity = excluded.familiarity,
                    affinity = excluded.affinity,
                    recent_friction = excluded.recent_friction,
                    interaction_count = excluded.interaction_count,
                    last_interacted_at = excluded.last_interacted_at,
                    updated_at = excluded.updated_at
                """,
                (sid, uid, new_fam, new_aff, new_fric, new_cnt, new_last_ts, ts),
            )

        return RelationState(
            session_id=sid,
            user_id=uid,
            familiarity=new_fam,
            affinity=new_aff,
            recent_friction=new_fric,
            interaction_count=new_cnt,
            last_interacted_at=new_last_ts,
            updated_at=ts,
        )

    def get_relation_state(
        self,
        session_id: SessionId,
        user_id: UserId,
    ) -> RelationState | None:
        if not is_writable_private_session(session_id):
            return None
        sid = normalize_session_id(session_id)
        uid = normalize_user_id(user_id)
        if not uid:
            return None
        with self._tx.lock:
            row = self._tx.conn.execute(
                "SELECT * FROM relation_state WHERE session_id = ? AND user_id = ?",
                (sid, uid),
            ).fetchone()
        return self.row_to_relation(row) if row is not None else None

    def get_relation_states_for_users(
        self,
        session_id: SessionId,
        user_ids: Sequence[UserId],
    ) -> list[RelationState]:
        if not is_writable_private_session(session_id):
            return []
        sid = normalize_session_id(session_id)
        norm_uids = list(
            dict.fromkeys(normalize_user_id(u) for u in user_ids if str(u or "").strip())
        )
        if not norm_uids:
            return []
        placeholders = ", ".join("?" for _ in norm_uids)
        with self._tx.lock:
            rows = self._tx.conn.execute(
                f"""
                SELECT * FROM relation_state
                WHERE session_id = ? AND user_id IN ({placeholders})
                ORDER BY updated_at DESC, user_id ASC
                """,
                [sid, *norm_uids],
            ).fetchall()
        return [self.row_to_relation(r) for r in rows]
