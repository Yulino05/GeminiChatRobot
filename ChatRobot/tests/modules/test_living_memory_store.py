"""v0.6.4 Phase 2 活体记忆、前瞻小纸条、确定性关系与墓碑子仓库离线单元测试。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import tests  # noqa: F401
from core.memory import (
    MAX_PAYLOAD_JSON_BYTES,
    DeepMemory,
    LivingMemoryRepository,
    MemoryCandidate,
    MemoryStore,
    MemoryTombstone,
    ProspectiveNote,
    RelationState,
    compute_content_hash,
)
from core.memory.living_memory_store import (
    CANDIDATE_META_STATE_KEY,
    CANDIDATE_SOURCE_CONFIDENCE_CAPS,
    MAX_NEEDS_APPROVAL_CANDIDATES,
    NEEDS_APPROVAL_TTL_SECONDS,
    CandidateConflictStatus,
    CandidateMeta,
    CandidateSourceKind,
    make_candidate_meta,
)

DAY_SEC = 86400


class TestLivingMemoryStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_living_memory.db"
        self.store = MemoryStore(self.db_path)
        self.living = self.store.living

    def tearDown(self) -> None:
        self.store.close()
        self._tmpdir.cleanup()

    def _table_count(self, table: str) -> int:
        row = self.store.db.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        return int(row[0]) if row is not None else 0

    def test_store_facade_mounts_living_repository_and_exports_dtos(self) -> None:
        self.assertIsInstance(self.living, LivingMemoryRepository)
        tomb_dto = MemoryTombstone(
            id=1,
            target_table="deep_memories",
            target_id="1",
            content_hash=compute_content_hash("test"),
            reason="owner_revoke",
            deleted_by="qq:user:10001",
            created_at=100,
        )
        self.assertEqual(tomb_dto.target_table, "deep_memories")
        self.assertEqual(
            compute_content_hash("  Alice   Likes\n\tCoffee  "),
            compute_content_hash("alice likes coffee"),
        )

    def test_public_and_non_private_sessions_are_blocked_from_all_writes(self) -> None:
        forbidden_sessions = (
            "bilibili:thread:t_opaque_01",
            "bilibili:feed:auto_browse",
            "bilibili:group:987654",
            "bilibili:dm:123456",
            "qq:feed:daily_digest",
            "qq:thread:topic_abc",
        )
        now_ts = 1_770_000_000

        for sid in forbidden_sessions:
            self.assertIsNone(
                self.living.record_relation_interaction(
                    sid,
                    "bilibili:user:20001",
                    affinity_delta=0.1,
                    friction_delta=0.1,
                    now_ts=now_ts,
                )
            )
            self.assertIsNone(
                self.living.add_prospective_note(
                    sid,
                    "下次提醒对方看视频",
                    target_user_id="bilibili:user:20001",
                    now_ts=now_ts,
                )
            )
            self.assertIsNone(
                self.living.upsert_memory_candidate(
                    sid,
                    "用户喜欢独立游戏",
                    subject_user_id="bilibili:user:20001",
                    now_ts=now_ts,
                )
            )
            self.assertEqual(self.living.get_active_deep_memories(sid, now_ts=now_ts), [])
            self.assertEqual(self.living.get_active_prospective_notes(sid, now_ts=now_ts), [])
            self.assertIsNone(self.living.get_relation_state(sid, "bilibili:user:20001"))
            self.assertEqual(
                self.living.get_relation_states_for_users(sid, ["bilibili:user:20001"]),
                [],
            )

        self.assertEqual(self._table_count("relation_state"), 0)
        self.assertEqual(self._table_count("prospective_notes"), 0)
        self.assertEqual(self._table_count("memory_candidates"), 0)
        self.assertEqual(self._table_count("deep_memories"), 0)

    def test_relation_state_deterministic_update_clamping_and_3day_half_life_decay(self) -> None:
        grp_a = "qq:group:100001"
        dm_owner = "qq:dm:10001"
        u1 = "qq:user:20001"
        u2 = "qq:user:20002"
        t0 = 1_770_000_000

        # 首次互动：familiarity=0.03，单步 affinity 钳制 +0.15，单步 friction 钳制 +0.35
        st1 = self.living.record_relation_interaction(
            grp_a,
            u1,
            affinity_delta=0.80,
            friction_delta=0.90,
            now_ts=t0,
        )
        self.assertIsInstance(st1, RelationState)
        assert st1 is not None
        self.assertEqual(st1.interaction_count, 1)
        self.assertAlmostEqual(st1.familiarity, 0.03, places=6)
        self.assertAlmostEqual(st1.affinity, 0.15, places=6)
        self.assertAlmostEqual(st1.recent_friction, 0.35, places=6)
        self.assertEqual(st1.last_interacted_at, t0)

        # 经过整 3 天（1 个半衰期）：recent_friction 衰减至 0.35 * 0.5 = 0.175；负 friction_delta 钳制为 0
        st2 = self.living.record_relation_interaction(
            grp_a,
            u1,
            affinity_delta=-0.80,
            friction_delta=-0.20,
            now_ts=t0 + 3 * DAY_SEC,
        )
        assert st2 is not None
        self.assertEqual(st2.interaction_count, 2)
        self.assertAlmostEqual(st2.familiarity, 0.03 + 0.03 * 0.97, places=6)
        self.assertAlmostEqual(st2.affinity, 0.0, places=6)
        self.assertAlmostEqual(st2.recent_friction, 0.175, places=6)

        # 再过 6 天（2 个半衰期）：recent_friction 衰减至 0.175 * 0.25 = 0.04375
        st3 = self.living.record_relation_interaction(
            grp_a,
            u1,
            affinity_delta=0.05,
            friction_delta=0.0,
            now_ts=t0 + 9 * DAY_SEC,
        )
        assert st3 is not None
        self.assertAlmostEqual(st3.recent_friction, 0.04375, places=6)

        # 连续正负激励校验总区间钳制：affinity in [-1, 1], recent_friction in [0, 1], familiarity in [0, 1]
        ts_cursor = t0 + 10 * DAY_SEC
        for _ in range(10):
            ts_cursor += 10
            st_hi = self.living.record_relation_interaction(
                grp_a,
                u1,
                affinity_delta=0.15,
                friction_delta=0.35,
                now_ts=ts_cursor,
            )
        assert st_hi is not None
        self.assertLessEqual(st_hi.affinity, 1.0)
        self.assertAlmostEqual(st_hi.affinity, 1.0, places=6)
        self.assertLessEqual(st_hi.recent_friction, 1.0)
        self.assertAlmostEqual(st_hi.recent_friction, 1.0, places=5)
        self.assertLessEqual(st_hi.familiarity, 1.0)

        for _ in range(20):
            ts_cursor += 10
            st_lo = self.living.record_relation_interaction(
                grp_a,
                u1,
                affinity_delta=-0.15,
                friction_delta=0.0,
                now_ts=ts_cursor,
            )
        assert st_lo is not None
        self.assertAlmostEqual(st_lo.affinity, -1.0, places=6)

        # 同群另一用户与跨会话（私聊）严格隔离
        self.living.record_relation_interaction(
            grp_a, u2, affinity_delta=0.10, now_ts=ts_cursor + 5
        )
        self.living.record_relation_interaction(
            dm_owner, u1, affinity_delta=0.12, now_ts=ts_cursor + 6
        )

        grp_states = self.living.get_relation_states_for_users(grp_a, [u1, u2, "qq:user:99999"])
        self.assertEqual({s.user_id for s in grp_states}, {u1, u2})
        dm_state = self.living.get_relation_state(dm_owner, u1)
        assert dm_state is not None
        self.assertEqual(dm_state.interaction_count, 1)
        self.assertAlmostEqual(dm_state.affinity, 0.12, places=6)

    def test_prospective_notes_ttl_clamping_cap_of_five_done_and_session_isolation(self) -> None:
        grp_a = "qq:group:100001"
        grp_b = "qq:group:200002"
        t0 = 1_770_100_000

        # 1) TTL 钳制于 [3d, 7d]
        short_id = self.living.add_prospective_note(
            grp_a,
            "过短 TTL 小纸条",
            target_user_id="qq:user:20001",
            topic_hint="考试",
            ttl_seconds=60,
            now_ts=t0,
        )
        long_id = self.living.add_prospective_note(
            grp_a,
            "过长 TTL 小纸条",
            ttl_seconds=30 * DAY_SEC,
            now_ts=t0 + 1,
        )
        self.assertIsNotNone(short_id)
        self.assertIsNotNone(long_id)
        notes_initial = {
            n.id: n for n in self.living.get_active_prospective_notes(grp_a, now_ts=t0 + 2)
        }
        assert short_id is not None and long_id is not None
        self.assertIsInstance(notes_initial[short_id], ProspectiveNote)
        self.assertEqual(notes_initial[short_id].expires_at, t0 + 3 * DAY_SEC)
        self.assertEqual(notes_initial[long_id].expires_at, (t0 + 1) + 7 * DAY_SEC)

        # 2) 另一会话写入小纸条：互不挤占配额、互不串扰召回
        b_note_id = self.living.add_prospective_note(
            grp_b,
            "乙群专属提醒事项",
            now_ts=t0 + 2,
        )
        self.assertIsNotNone(b_note_id)

        # 3) 在甲群继续写入 5 条（总计 7 条），验证最旧的 2 条被自动置为 expired，仅保留最新 5 条活跃
        added_ids: list[int] = [short_id, long_id]
        for idx in range(3, 8):
            nid = self.living.add_prospective_note(
                grp_a,
                f"甲群小纸条 #{idx}",
                now_ts=t0 + idx,
            )
            assert nid is not None
            added_ids.append(nid)

        active_a = self.living.get_active_prospective_notes(grp_a, limit=10, now_ts=t0 + 10)
        self.assertEqual(len(active_a), 5)
        self.assertEqual({n.id for n in active_a}, set(added_ids[-5:]))

        evicted_statuses = [
            str(r["status"])
            for r in self.store.db.conn.execute(
                "SELECT status FROM prospective_notes WHERE id IN (?, ?) ORDER BY id ASC",
                (added_ids[0], added_ids[1]),
            ).fetchall()
        ]
        self.assertEqual(evicted_statuses, ["expired", "expired"])

        # 乙群小纸条完好无损且不包含甲群内容
        active_b = self.living.get_active_prospective_notes(grp_b, now_ts=t0 + 10)
        self.assertEqual([n.content for n in active_b], ["乙群专属提醒事项"])

        # 4) mark_prospective_note_done 原子归档为 done，随后不再被活跃查询返回
        target_done_id = added_ids[2]
        self.assertTrue(self.living.mark_prospective_note_done(target_done_id, now_ts=t0 + 20))
        self.assertFalse(self.living.mark_prospective_note_done(target_done_id, now_ts=t0 + 21))
        remaining_a = self.living.get_active_prospective_notes(grp_a, now_ts=t0 + 25)
        self.assertEqual(len(remaining_a), 4)
        self.assertNotIn(target_done_id, {n.id for n in remaining_a})

        # 5) 超过 TTL 后自动在活跃查询中过滤
        expired_view = self.living.get_active_prospective_notes(
            grp_a,
            now_ts=t0 + 8 * DAY_SEC,
        )
        self.assertEqual(expired_view, [])

    def test_candidates_promotion_atomic_revocation_and_tombstone_anti_resurrection(self) -> None:
        sid = "qq:group:100001"
        other_sid = "qq:group:200002"
        uid = "qq:user:20001"
        t0 = 1_770_200_000

        # 1) 同一候选合并递增 evidence_count、合并消息 ID、更新 last_seen_at 与 confidence
        c1_id = self.living.upsert_memory_candidate(
            sid,
            "卡丘喜欢喝冰美式",
            subject_user_id=uid,
            category="preference",
            source_message_ids=[101],
            confidence=0.65,
            affect_intensity=0.2,
            now_ts=t0,
        )
        c1_again = self.living.upsert_memory_candidate(
            sid,
            "卡丘喜欢喝冰美式",
            subject_user_id=uid,
            category="preference",
            source_message_ids=[101, 205],
            confidence=0.88,
            affect_intensity=0.4,
            now_ts=t0 + DAY_SEC + 10,
        )
        self.assertIsNotNone(c1_id)
        self.assertEqual(c1_id, c1_again)
        assert c1_id is not None

        pending = self.living.list_pending_candidates(limit=10, now_ts=t0 + DAY_SEC + 20)
        self.assertEqual(len(pending), 1)
        self.assertIsInstance(pending[0], MemoryCandidate)
        self.assertEqual(pending[0].evidence_count, 2)
        self.assertEqual(pending[0].first_seen_at, t0)
        self.assertEqual(pending[0].last_seen_at, t0 + DAY_SEC + 10)
        self.assertAlmostEqual(pending[0].confidence, 0.88, places=6)
        self.assertEqual(pending[0].source_message_ids, (101, 205))

        # 2) 单事务晋升为 deep_memories，候选标记为 promoted，重复晋升幂等返回 None
        dm1_id = self.living.promote_candidate_to_deep_memory(c1_id, now_ts=t0 + 2 * DAY_SEC)
        self.assertIsNotNone(dm1_id)
        assert dm1_id is not None
        self.assertIsNone(
            self.living.promote_candidate_to_deep_memory(c1_id, now_ts=t0 + 2 * DAY_SEC + 1)
        )
        self.assertEqual(self.living.list_pending_candidates(now_ts=t0 + 2 * DAY_SEC), [])

        self.assertTrue(self.living.record_deep_memory_recall(dm1_id, now_ts=t0 + 2 * DAY_SEC + 60))
        active_mems = self.living.get_active_deep_memories(sid, now_ts=t0 + 2 * DAY_SEC + 60)
        self.assertEqual(len(active_mems), 1)
        self.assertIsInstance(active_mems[0], DeepMemory)
        self.assertEqual(active_mems[0].id, dm1_id)
        self.assertEqual(active_mems[0].recall_count, 1)
        self.assertEqual(active_mems[0].subject_user_id, uid)
        # 跨会话零泄漏
        self.assertEqual(
            self.living.get_active_deep_memories(other_sid, now_ts=t0 + 2 * DAY_SEC + 60),
            [],
        )

        # 3) revoke_deep_memory 在同一事务中将 deep_memories 置为 revoked 并写入墓碑
        self.assertTrue(
            self.living.revoke_deep_memory(
                dm1_id,
                reason="用户要求忘掉该偏好",
                deleted_by="qq:user:10001",
                now_ts=t0 + 3 * DAY_SEC,
            )
        )
        self.assertTrue(
            self.living.is_tombstoned(target_table="deep_memories", target_id=str(dm1_id))
        )
        self.assertTrue(
            self.living.is_tombstoned(
                content_hash=compute_content_hash("  卡丘喜欢喝冰美式  "),
            )
        )
        self.assertEqual(self.living.get_active_deep_memories(sid, now_ts=t0 + 3 * DAY_SEC), [])

        # 4) 已入墓碑的内容再次通过 upsert_memory_candidate 入队（即使空白差异）直接被拒绝，防复活
        resurrect_id = self.living.upsert_memory_candidate(
            sid,
            "  卡丘喜欢喝冰美式\n",
            subject_user_id=uid,
            category="preference",
            now_ts=t0 + 4 * DAY_SEC,
        )
        self.assertIsNone(resurrect_id)
        self.assertEqual(self.living.list_pending_candidates(now_ts=t0 + 4 * DAY_SEC), [])

        # 5) 候选入队后、晋升前若外部写入墓碑，promote_candidate_to_deep_memory 拒绝晋升并置为 rejected
        c2_id = self.living.upsert_memory_candidate(
            sid,
            "周末去参加漫展",
            subject_user_id=uid,
            now_ts=t0 + 5 * DAY_SEC,
        )
        assert c2_id is not None
        self.living.add_tombstone(
            "manual_block",
            "block-1",
            content_hash=compute_content_hash("周末去参加漫展"),
            reason="用户撤回",
            now_ts=t0 + 5 * DAY_SEC + 10,
        )
        self.assertIsNone(
            self.living.promote_candidate_to_deep_memory(c2_id, now_ts=t0 + 5 * DAY_SEC + 20)
        )
        c2_status = self.store.db.conn.execute(
            "SELECT status FROM memory_candidates WHERE id = ?",
            (c2_id,),
        ).fetchone()
        assert c2_status is not None
        self.assertEqual(str(c2_status["status"]), "rejected")

        # 6) 活跃深层记忆与小纸条若在未改 status 时命中墓碑（按 target 或按 content_hash），查询自动过滤
        c3_id = self.living.upsert_memory_candidate(sid, "保留记忆条目A", now_ts=t0 + 6 * DAY_SEC)
        c4_id = self.living.upsert_memory_candidate(
            sid, "将被墓碑过滤条目B", now_ts=t0 + 6 * DAY_SEC
        )
        assert c3_id is not None and c4_id is not None
        dm3_id = self.living.promote_candidate_to_deep_memory(c3_id, now_ts=t0 + 6 * DAY_SEC + 1)
        dm4_id = self.living.promote_candidate_to_deep_memory(c4_id, now_ts=t0 + 6 * DAY_SEC + 2)
        assert dm3_id is not None and dm4_id is not None
        self.living.add_tombstone(
            "external_revoke",
            "ext-1",
            content_hash=compute_content_hash("将被墓碑过滤条目B"),
            now_ts=t0 + 6 * DAY_SEC + 3,
        )
        visible_mems = self.living.get_active_deep_memories(
            sid,
            limit=1,
            now_ts=t0 + 6 * DAY_SEC + 5,
        )
        self.assertEqual([m.id for m in visible_mems], [dm3_id])

        note_keep = self.living.add_prospective_note(sid, "正常小纸条", now_ts=t0 + 6 * DAY_SEC)
        note_tomb = self.living.add_prospective_note(sid, "墓碑拦截小纸条", now_ts=t0 + 6 * DAY_SEC)
        assert note_keep is not None and note_tomb is not None
        self.living.add_tombstone(
            "prospective_notes",
            str(note_tomb),
            now_ts=t0 + 6 * DAY_SEC + 3,
        )
        visible_notes = self.living.get_active_prospective_notes(sid, now_ts=t0 + 6 * DAY_SEC + 5)
        self.assertEqual([n.id for n in visible_notes], [note_keep])

    def test_status_transitions_and_batch_cursors(self) -> None:
        sid = "qq:group:100001"
        t0 = 1_770_300_000
        cid = self.living.upsert_memory_candidate(sid, "候选状态流转测试", now_ts=t0)
        assert cid is not None
        self.assertTrue(self.living.update_candidate_status(cid, "needs_approval", now_ts=t0 + 1))
        with self.assertRaises(ValueError):
            self.living.update_candidate_status(cid, "invalid_state", now_ts=t0 + 2)

        dm_id = self.living.promote_candidate_to_deep_memory(cid, now_ts=t0 + 3)
        assert dm_id is not None
        dm_batch = self.living.list_active_deep_memories_batch(after_id=0, limit=10)
        self.assertEqual([m.id for m in dm_batch], [dm_id])
        self.assertTrue(
            self.living.update_deep_memory_state(
                dm_id,
                retention_weight=0.42,
                status="active",
                now_ts=t0 + 4,
            )
        )
        updated_dm = self.living.get_active_deep_memories(sid, now_ts=t0 + 5)
        self.assertAlmostEqual(updated_dm[0].retention_weight, 0.42, places=6)
        with self.assertRaises(ValueError):
            self.living.update_deep_memory_state(dm_id, status="bad_status", now_ts=t0 + 6)

        nid = self.living.add_prospective_note(sid, "分批扫描小纸条", now_ts=t0)
        assert nid is not None
        note_batch = self.living.list_active_prospective_notes_batch(after_id=0, limit=10)
        self.assertEqual([n.id for n in note_batch], [nid])
        self.assertTrue(self.living.update_prospective_note_status(nid, "expired", now_ts=t0 + 7))
        with self.assertRaises(ValueError):
            self.living.update_prospective_note_status(nid, "bad_status", now_ts=t0 + 8)

    def test_frozen_constants_enums_and_candidate_meta_validation(self) -> None:
        self.assertEqual(MAX_NEEDS_APPROVAL_CANDIDATES, 20)
        self.assertEqual(NEEDS_APPROVAL_TTL_SECONDS, 7 * DAY_SEC)
        self.assertEqual(CANDIDATE_META_STATE_KEY, "cognitive:memory_candidate_meta")
        self.assertAlmostEqual(
            CANDIDATE_SOURCE_CONFIDENCE_CAPS[CandidateSourceKind.USER_EXPLICIT], 0.85, places=6
        )
        self.assertAlmostEqual(
            CANDIDATE_SOURCE_CONFIDENCE_CAPS[CandidateSourceKind.INFERRED], 0.72, places=6
        )
        self.assertAlmostEqual(
            CANDIDATE_SOURCE_CONFIDENCE_CAPS[CandidateSourceKind.SUMMARY], 0.70, places=6
        )
        self.assertAlmostEqual(
            CANDIDATE_SOURCE_CONFIDENCE_CAPS[CandidateSourceKind.EXTERNAL_MEDIA], 0.55, places=6
        )

        clamped = CandidateMeta(
            source_kind=CandidateSourceKind.EXTERNAL_MEDIA,
            confidence_cap=0.99,
            conflict_status=CandidateConflictStatus.POTENTIAL_CONFLICT,
            conflict_target_ids=(12, 12, -1, 0, 34),
        )
        self.assertAlmostEqual(clamped.confidence_cap, 0.55, places=6)
        self.assertEqual(clamped.conflict_target_ids, (12, 34))

        explicit_meta = make_candidate_meta(CandidateSourceKind.USER_EXPLICIT)
        self.assertEqual(explicit_meta.source_kind, CandidateSourceKind.USER_EXPLICIT)
        self.assertAlmostEqual(explicit_meta.confidence_cap, 0.85, places=6)

        with self.assertRaises(ValueError):
            CandidateMeta(confidence_cap=float("nan"))

    def test_bounded_needs_approval_queue_non_extending_ttl_and_lazy_expiry(self) -> None:
        t0 = 1_770_400_000
        dm_sid = "qq:dm:10001"
        grp_sid = "qq:group:100001"

        # 1) 不延长已有更早过期时间，且将更晚过期时间收敛至 7 天
        c_early = self.living.upsert_memory_candidate(
            dm_sid,
            "提前过期的待审候选",
            expires_at=t0 + 2 * DAY_SEC,
            now_ts=t0,
        )
        c_late = self.living.upsert_memory_candidate(
            grp_sid,
            "超长过期收敛为七天的待审候选",
            expires_at=t0 + 30 * DAY_SEC,
            now_ts=t0,
        )
        c_none = self.living.upsert_memory_candidate(
            dm_sid,
            "无默认过期时间的待审候选",
            expires_at=None,
            now_ts=t0,
        )
        assert c_early and c_late and c_none

        self.assertEqual(self.living.mark_candidate_needs_approval(c_early, now_ts=t0), "moved")
        self.assertEqual(self.living.mark_candidate_needs_approval(c_late, now_ts=t0), "moved")
        self.assertEqual(self.living.mark_candidate_needs_approval(c_none, now_ts=t0), "moved")

        early_row = self.living.get_candidate(c_early)
        late_row = self.living.get_candidate(c_late)
        none_row = self.living.get_candidate(c_none)
        assert early_row and late_row and none_row
        self.assertEqual(early_row.expires_at, t0 + 2 * DAY_SEC)
        self.assertEqual(late_row.expires_at, t0 + NEEDS_APPROVAL_TTL_SECONDS)
        self.assertEqual(none_row.expires_at, t0 + NEEDS_APPROVAL_TTL_SECONDS)

        # 2) 填满全局上限 20 条（跨多个私域会话共享上限）
        for idx in range(17):
            sid = dm_sid if idx % 2 == 0 else grp_sid
            cid = self.living.upsert_memory_candidate(sid, f"待审占槽候选-{idx}", now_ts=t0 + idx)
            assert cid is not None
            self.assertEqual(
                self.living.mark_candidate_needs_approval(cid, now_ts=t0 + 100),
                "moved",
            )

        self.assertEqual(
            len(self.living.list_needs_approval_candidates(limit=30, now_ts=t0 + 100)),
            MAX_NEEDS_APPROVAL_CANDIDATES,
        )

        # 3) 第 21 条满额拦截：保持 pending 且不改写 evidence_count / first_seen_at / last_seen_at
        c_overflow = self.living.upsert_memory_candidate(
            dm_sid,
            "满额滞留候选",
            source_message_ids=[1],
            now_ts=t0,
        )
        assert c_overflow is not None
        self.living.upsert_memory_candidate(
            dm_sid,
            "满额滞留候选",
            source_message_ids=[2],
            now_ts=t0 + DAY_SEC,
        )
        before_overflow = self.living.get_candidate(c_overflow)
        assert before_overflow is not None
        self.assertEqual(
            self.living.mark_candidate_needs_approval(c_overflow, now_ts=t0 + DAY_SEC + 10),
            "cap_reached",
        )
        after_overflow = self.living.get_candidate(c_overflow)
        assert after_overflow is not None
        self.assertEqual(after_overflow.status, "pending")
        self.assertEqual(after_overflow.evidence_count, before_overflow.evidence_count)
        self.assertEqual(after_overflow.first_seen_at, before_overflow.first_seen_at)
        self.assertEqual(after_overflow.last_seen_at, before_overflow.last_seen_at)
        self.assertEqual(after_overflow.updated_at, before_overflow.updated_at)

        # 4) c_early 到期后，mark_candidate_needs_approval 惰性清理并释放名额给 c_overflow
        self.living.save_candidate_meta(
            c_early,
            make_candidate_meta(CandidateSourceKind.USER_EXPLICIT),
            now_ts=t0 + 100,
        )
        self.assertEqual(
            self.living.mark_candidate_needs_approval(c_overflow, now_ts=t0 + 2 * DAY_SEC + 1),
            "moved",
        )
        early_expired = self.living.get_candidate(c_early)
        assert early_expired is not None
        self.assertEqual(early_expired.status, "expired")
        self.assertNotIn(c_early, self.living.get_candidate_meta_map())

        # 5) 边界返回：已转待审/不存在返回 not_eligible，过期返回 expired，墓碑返回 rejected
        self.assertEqual(
            self.living.mark_candidate_needs_approval(c_overflow, now_ts=t0 + 2 * DAY_SEC + 2),
            "not_eligible",
        )
        self.assertEqual(
            self.living.mark_candidate_needs_approval(999999, now_ts=t0 + 2 * DAY_SEC + 2),
            "not_eligible",
        )
        c_exp = self.living.upsert_memory_candidate(
            dm_sid,
            "已超时候选",
            expires_at=t0 + 2 * DAY_SEC,
            now_ts=t0,
        )
        assert c_exp is not None
        self.assertEqual(
            self.living.mark_candidate_needs_approval(c_exp, now_ts=t0 + 2 * DAY_SEC + 5),
            "expired",
        )
        c_tomb = self.living.upsert_memory_candidate(dm_sid, "墓碑拦截候选", now_ts=t0)
        assert c_tomb is not None
        self.living.add_tombstone(
            "memory_candidates",
            str(c_tomb),
            content_hash=compute_content_hash("墓碑拦截候选"),
            now_ts=t0 + 10,
        )
        self.assertEqual(
            self.living.mark_candidate_needs_approval(c_tomb, now_ts=t0 + 2 * DAY_SEC + 5),
            "rejected",
        )

    def test_reject_candidate_promote_needs_approval_and_list_ordering(self) -> None:
        sid = "qq:dm:10001"
        t0 = 1_770_500_000

        c_pend = self.living.upsert_memory_candidate(sid, "普通待巩固候选", now_ts=t0)
        c_appr = self.living.upsert_memory_candidate(sid, "即将审批通过候选", now_ts=t0 + 1)
        c_rej = self.living.upsert_memory_candidate(sid, "即将审批拒绝候选", now_ts=t0 + 2)
        assert c_pend and c_appr and c_rej

        self.living.save_candidate_meta(
            c_appr,
            make_candidate_meta(
                CandidateSourceKind.USER_EXPLICIT,
                conflict_status=CandidateConflictStatus.POTENTIAL_CONFLICT,
                conflict_target_ids=(7,),
            ),
            now_ts=t0 + 5,
        )
        self.living.save_candidate_meta(
            c_rej,
            make_candidate_meta(CandidateSourceKind.INFERRED),
            now_ts=t0 + 5,
        )
        self.assertEqual(self.living.mark_candidate_needs_approval(c_appr, now_ts=t0 + 10), "moved")
        self.assertEqual(self.living.mark_candidate_needs_approval(c_rej, now_ts=t0 + 10), "moved")

        # list_pending_candidates 保持只返回 pending，list_consolidation_candidates 先审后待
        self.assertEqual([c.id for c in self.living.list_pending_candidates(limit=10)], [c_pend])
        self.assertEqual(
            [c.id for c in self.living.list_consolidation_candidates(limit=10)],
            [c_appr, c_rej, c_pend],
        )

        # reject_candidate 同事务写墓碑 + 回收元数据 + 幂等防复活
        self.assertEqual(
            self.living.reject_candidate(
                c_rej,
                write_tombstone=True,
                deleted_by="owner_command",
                reason="owner_rejected",
                now_ts=t0 + 20,
            ),
            "rejected",
        )
        self.assertEqual(
            self.living.reject_candidate(c_rej, now_ts=t0 + 21),
            "already_rejected",
        )
        self.assertEqual(self.living.reject_candidate(888888, now_ts=t0 + 21), "not_found")
        self.assertNotIn(c_rej, self.living.get_candidate_meta_map())
        self.assertTrue(
            self.living.is_tombstoned(
                target_table="memory_candidates",
                target_id=str(c_rej),
                content_hash=compute_content_hash("即将审批拒绝候选"),
            )
        )
        # 墓碑条数仅 1 条（重复拒绝不重复写墓碑）
        tomb_cnt = int(
            self.store.db.conn.execute(
                "SELECT COUNT(*) FROM memory_tombstones WHERE target_table = 'memory_candidates' AND target_id = ?",
                (str(c_rej),),
            ).fetchone()[0]
        )
        self.assertEqual(tomb_cnt, 1)
        # 同内容再次入队被墓碑拦截
        self.assertIsNone(
            self.living.upsert_memory_candidate(sid, "即将审批拒绝候选", now_ts=t0 + 30)
        )

        # promote_candidate_to_deep_memory 从 needs_approval 晋升时，deep_memory.expires_at 为 None 且回收元数据
        deep_id = self.living.promote_candidate_to_deep_memory(c_appr, now_ts=t0 + 25)
        self.assertIsNotNone(deep_id)
        self.assertEqual(self.living.reject_candidate(c_appr, now_ts=t0 + 26), "already_promoted")
        self.assertNotIn(c_appr, self.living.get_candidate_meta_map())
        active_deep = self.living.get_active_deep_memories(sid, now_ts=t0 + 30 * DAY_SEC)
        self.assertEqual(len(active_deep), 1)
        self.assertEqual(active_deep[0].id, deep_id)
        self.assertIsNone(active_deep[0].expires_at)

    def test_candidate_meta_redaction_budget_eviction_and_graceful_fallback(self) -> None:
        sid = "qq:dm:10001"
        t0 = 1_770_600_000

        # 缺失键安全回退默认枚举，standalone LivingMemoryRepository(db) 同样可用
        standalone = LivingMemoryRepository(self.store.db)
        fallback = standalone.get_candidate_meta(12345)
        self.assertEqual(fallback.source_kind, CandidateSourceKind.INFERRED)
        self.assertAlmostEqual(fallback.confidence_cap, 0.72, places=6)
        self.assertEqual(fallback.conflict_status, CandidateConflictStatus.NONE)
        self.assertEqual(fallback.conflict_target_ids, ())

        # 构造 5 条 needs_approval + 120 条 pending 候选并全部写入元数据，触发 <=8192 字节裁剪
        approval_ids: list[int] = []
        for idx in range(5):
            cid = self.living.upsert_memory_candidate(
                sid,
                f"秘密正文_绝不写入元数据_审批_{idx}_qq:user:99999",
                now_ts=t0 + idx,
            )
            assert cid is not None
            self.assertEqual(
                self.living.mark_candidate_needs_approval(cid, now_ts=t0 + 10), "moved"
            )
            self.assertTrue(
                self.living.save_candidate_meta(
                    cid,
                    make_candidate_meta(
                        CandidateSourceKind.USER_EXPLICIT,
                        conflict_status=CandidateConflictStatus.POTENTIAL_CONFLICT,
                        conflict_target_ids=(1, 2, 3, 4),
                    ),
                    now_ts=t0 + 10,
                )
            )
            approval_ids.append(cid)

        for idx in range(120):
            cid = self.living.upsert_memory_candidate(
                sid,
                f"秘密正文_绝不写入元数据_待定_{idx}_qq:user:88888",
                now_ts=t0 + 20 + idx,
            )
            assert cid is not None
            self.assertTrue(
                self.living.save_candidate_meta(
                    cid,
                    make_candidate_meta(
                        CandidateSourceKind.INFERRED,
                        conflict_status=CandidateConflictStatus.POTENTIAL_CONFLICT,
                        conflict_target_ids=(10, 20, 30, 40, 50),
                    ),
                    now_ts=t0 + 20 + idx,
                )
            )

        record = self.store.scheduler_state.get_state(CANDIDATE_META_STATE_KEY)
        self.assertIsNotNone(record)
        assert record is not None
        raw_json = json.dumps(record.payload, ensure_ascii=False, separators=(",", ":"))
        self.assertLessEqual(len(raw_json.encode("utf-8")), MAX_PAYLOAD_JSON_BYTES)
        # 严禁泄漏正文或用户 ID
        self.assertNotIn("秘密正文", raw_json)
        self.assertNotIn("99999", raw_json)
        self.assertNotIn("88888", raw_json)
        # 优先保留全部 needs_approval 条目，驱逐最旧 pending 条目
        stored_map = self.living.get_candidate_meta_map()
        for aid in approval_ids:
            self.assertIn(aid, stored_map)
        self.assertLess(len(stored_map), 125)

        # 写/读失败静默降级不阻断主流程
        class _BrokenSchedulerState:
            def get_payload(self, _key: str) -> dict[str, Any] | None:
                raise RuntimeError("synthetic read failure")

            def save_state(self, _key: str, _payload: Any, *, now_ts: int | None = None) -> Any:
                del now_ts
                raise RuntimeError("synthetic write failure")

        degraded_repo = LivingMemoryRepository(
            self.store.db,
            scheduler_state=cast(Any, _BrokenSchedulerState()),
        )
        self.assertFalse(
            degraded_repo.save_candidate_meta(
                approval_ids[0],
                make_candidate_meta(CandidateSourceKind.USER_EXPLICIT),
                now_ts=t0 + 500,
            )
        )
        self.assertEqual(
            degraded_repo.get_candidate_meta(approval_ids[0]).source_kind,
            CandidateSourceKind.INFERRED,
        )
        self.assertEqual(degraded_repo.prune_candidate_meta([approval_ids[0]], now_ts=t0 + 500), 0)

    def test_empty_content_hash_tombstone_never_matches_unrelated_rows(self) -> None:
        t0 = 1_770_700_000
        self.living.add_tombstone(
            "prospective_notes",
            "404",
            content_hash="",
            reason="id_only_tombstone",
            now_ts=t0,
        )
        self.assertFalse(self.living.is_tombstoned(content_hash=""))
        self.assertFalse(self.living.is_tombstoned(content_hash="   "))
        self.assertFalse(
            self.living.is_tombstoned(
                target_table="memory_candidates",
                target_id="404",
                content_hash="",
            )
        )
        self.assertTrue(
            self.living.is_tombstoned(target_table="prospective_notes", target_id="404")
        )

    def test_promote_needs_approval_expiry_preservation_and_expired_rejection(self) -> None:
        sid = "qq:dm:10001"
        t0 = 1_770_800_000
        shorter_exp = t0 + 2 * DAY_SEC

        c_short = self.living.upsert_memory_candidate(
            sid,
            "带显式较短过期时间的待审候选",
            expires_at=shorter_exp,
            now_ts=t0,
        )
        c_queue_ttl = self.living.upsert_memory_candidate(
            sid,
            "仅带队列七天过期时间的待审候选",
            expires_at=None,
            now_ts=t0,
        )
        c_expired = self.living.upsert_memory_candidate(
            sid,
            "晋升时已过期的待审候选",
            expires_at=t0 + DAY_SEC,
            now_ts=t0,
        )
        assert c_short and c_queue_ttl and c_expired

        for cid in (c_short, c_queue_ttl, c_expired):
            self.living.save_candidate_meta(
                cid,
                make_candidate_meta(CandidateSourceKind.USER_EXPLICIT),
                now_ts=t0,
            )
            self.assertEqual(self.living.mark_candidate_needs_approval(cid, now_ts=t0), "moved")

        # 1) 显式较短过期时间在晋升为深层记忆时被保留
        dm_short = self.living.promote_candidate_to_deep_memory(c_short, now_ts=t0 + 100)
        self.assertIsNotNone(dm_short)
        # 2) 仅由队列写入的 7 天 TTL 在晋升时清空为 None，交由遗忘曲线代谢
        dm_queue = self.living.promote_candidate_to_deep_memory(c_queue_ttl, now_ts=t0 + 100)
        self.assertIsNotNone(dm_queue)

        active = {
            m.id: m for m in self.living.get_active_deep_memories(sid, limit=10, now_ts=t0 + 200)
        }
        assert dm_short is not None and dm_queue is not None
        self.assertEqual(active[dm_short].expires_at, shorter_exp)
        self.assertIsNone(active[dm_queue].expires_at)

        # 3) 晋升已过期 needs_approval 候选：返回 None、置为 expired、0 新增 deep_memories、回收元数据
        deep_count_before = self._table_count("deep_memories")
        self.assertIsNone(
            self.living.promote_candidate_to_deep_memory(c_expired, now_ts=t0 + DAY_SEC + 1)
        )
        self.assertEqual(self._table_count("deep_memories"), deep_count_before)
        expired_row = self.living.get_candidate(c_expired)
        assert expired_row is not None
        self.assertEqual(expired_row.status, "expired")
        self.assertNotIn(c_expired, self.living.get_candidate_meta_map())

    def test_list_needs_approval_filters_non_private_and_tombstoned_source_ids(self) -> None:
        sid = "qq:dm:10001"
        t0 = 1_770_900_000

        c_ok = self.living.upsert_memory_candidate(sid, "正常可见待审候选", now_ts=t0)
        c_src_tomb = self.living.upsert_memory_candidate(
            sid,
            "源记忆已入墓碑的待审候选",
            source_memory_ids=[555],
            now_ts=t0,
        )
        assert c_ok and c_src_tomb
        self.assertEqual(self.living.mark_candidate_needs_approval(c_ok, now_ts=t0), "moved")
        self.assertEqual(self.living.mark_candidate_needs_approval(c_src_tomb, now_ts=t0), "moved")

        # 注入 1 条非法公域会话的 needs_approval 脏行，并给 source_memory_id=555 写入墓碑
        with self.store.db.lock, self.store.db.conn:
            self.store.db.conn.execute(
                """
                INSERT INTO memory_candidates (
                    session_id, subject_user_id, category, content,
                    source_message_ids, source_memory_ids, evidence_count,
                    first_seen_at, last_seen_at, confidence, affect_intensity,
                    status, expires_at, created_at, updated_at
                ) VALUES (
                    'bilibili:thread:t_dirty_list', '', 'fact', '公域非法待审行',
                    '[]', '[]', 2, ?, ?, 0.9, 0.0,
                    'needs_approval', ?, ?, ?
                )
                """,
                (t0, t0, t0 + NEEDS_APPROVAL_TTL_SECONDS, t0, t0),
            )
        self.living.add_tombstone("owner_memories", "555", now_ts=t0 + 10)

        for lazy_flag in (True, False):
            visible = self.living.list_needs_approval_candidates(
                limit=20,
                now_ts=t0 + 20,
                lazy_expire=lazy_flag,
            )
            self.assertEqual([c.id for c in visible], [c_ok])

    def test_revoke_deep_memory_single_tx_four_step_cascade_and_summaries_independence(
        self,
    ) -> None:
        sid = "qq:group:100001"
        other_sid = "qq:dm:10001"
        t0 = 1_771_100_000
        secret_text = "卡丘最喜欢喝低温手冲耶加雪菲"

        # 写入同文本 /总结，验证活体撤回绝不触碰 summaries
        self.store.save_summary(sid, t0 - 60, t0, secret_text)

        # 步骤 1 主深层记忆
        c_primary = self.living.upsert_memory_candidate(sid, secret_text, now_ts=t0)
        assert c_primary is not None
        dm_primary = self.living.promote_candidate_to_deep_memory(c_primary, now_ts=t0 + 1)
        assert dm_primary is not None

        # 步骤 2 依赖深层记忆：按 source_memory_ids、传递链、以及跨会话同 content_hash
        c_dep_src = self.living.upsert_memory_candidate(
            sid,
            "由主记忆衍生的咖啡偏好结论",
            source_memory_ids=[dm_primary],
            now_ts=t0 + 2,
        )
        c_dep_hash = self.living.upsert_memory_candidate(
            other_sid,
            f"  {secret_text}  ",
            now_ts=t0 + 2,
        )
        c_unrelated = self.living.upsert_memory_candidate(
            sid,
            "完全无关的保留记忆条目",
            now_ts=t0 + 2,
        )
        assert c_dep_src and c_dep_hash and c_unrelated
        dm_dep_src = self.living.promote_candidate_to_deep_memory(c_dep_src, now_ts=t0 + 3)
        dm_dep_hash = self.living.promote_candidate_to_deep_memory(c_dep_hash, now_ts=t0 + 3)
        dm_unrelated = self.living.promote_candidate_to_deep_memory(c_unrelated, now_ts=t0 + 3)
        assert dm_dep_src and dm_dep_hash and dm_unrelated

        # 传递依赖深层记忆（source_memory_ids 指向 dm_dep_src）
        c_dep_chain = self.living.upsert_memory_candidate(
            sid,
            "二级传递衍生记忆",
            source_memory_ids=[dm_dep_src],
            now_ts=t0 + 4,
        )
        assert c_dep_chain is not None
        dm_dep_chain = self.living.promote_candidate_to_deep_memory(c_dep_chain, now_ts=t0 + 5)
        assert dm_dep_chain is not None

        # 步骤 3 关联 pending 与 needs_approval 候选（分别命中 source_memory_ids 与 content_hash）+ 元数据
        cand_pending = self.living.upsert_memory_candidate(
            sid,
            "关联 pending 候选",
            source_memory_ids=[dm_primary],
            now_ts=t0 + 6,
        )
        cand_approval = self.living.upsert_memory_candidate(
            other_sid,
            secret_text,
            now_ts=t0 + 6,
        )
        cand_keep = self.living.upsert_memory_candidate(
            sid,
            "无关保留 pending 候选",
            now_ts=t0 + 6,
        )
        assert cand_pending and cand_approval and cand_keep
        self.assertEqual(
            self.living.mark_candidate_needs_approval(cand_approval, now_ts=t0 + 7), "moved"
        )
        for cid in (cand_pending, cand_approval, cand_keep):
            self.living.save_candidate_meta(
                cid,
                make_candidate_meta(CandidateSourceKind.USER_EXPLICIT),
                now_ts=t0 + 7,
            )

        # 步骤 4 关联活跃小纸条（分别命中主哈希与衍生哈希）+ 无关小纸条
        note_hit_primary = self.living.add_prospective_note(sid, secret_text, now_ts=t0 + 8)
        note_hit_derived = self.living.add_prospective_note(
            sid, "由主记忆衍生的咖啡偏好结论", now_ts=t0 + 8
        )
        note_keep = self.living.add_prospective_note(sid, "无关保留小纸条", now_ts=t0 + 8)
        assert note_hit_primary and note_hit_derived and note_keep

        # 执行单事务 4 步级联撤回
        self.assertTrue(
            self.living.revoke_deep_memory(
                dm_primary,
                reason="cascade_test",
                deleted_by="qq:user:10001",
                now_ts=t0 + 20,
            )
        )

        # 校验步骤 1 & 2：主记忆及 3 条依赖深层记忆全置 revoked + 写非空 content_hash 墓碑，无关项完好
        for revoked_id in (dm_primary, dm_dep_src, dm_dep_hash, dm_dep_chain):
            row = self.store.db.conn.execute(
                "SELECT status FROM deep_memories WHERE id = ?", (revoked_id,)
            ).fetchone()
            assert row is not None
            self.assertEqual(str(row["status"]), "revoked")
            self.assertTrue(
                self.living.is_tombstoned(target_table="deep_memories", target_id=str(revoked_id))
            )
        self.assertEqual(
            [m.id for m in self.living.get_active_deep_memories(sid, now_ts=t0 + 25)],
            [dm_unrelated],
        )
        self.assertEqual(self.living.get_active_deep_memories(other_sid, now_ts=t0 + 25), [])

        # 校验步骤 3：关联 pending / needs_approval 候选置 rejected 且元数据已回收，无关候选完好
        for rej_cid in (cand_pending, cand_approval):
            cand = self.living.get_candidate(rej_cid)
            assert cand is not None
            self.assertEqual(cand.status, "rejected")
            self.assertNotIn(rej_cid, self.living.get_candidate_meta_map())
        kept_cand = self.living.get_candidate(cand_keep)
        assert kept_cand is not None
        self.assertEqual(kept_cand.status, "pending")
        self.assertIn(cand_keep, self.living.get_candidate_meta_map())

        # 校验步骤 4：关联小纸条置 revoked，无关小纸条完好
        for rev_nid in (note_hit_primary, note_hit_derived):
            nrow = self.store.db.conn.execute(
                "SELECT status FROM prospective_notes WHERE id = ?", (rev_nid,)
            ).fetchone()
            assert nrow is not None
            self.assertEqual(str(nrow["status"]), "revoked")
        self.assertEqual(
            [n.id for n in self.living.get_active_prospective_notes(sid, now_ts=t0 + 25)],
            [note_keep],
        )

        # 校验 summaries 零触碰、零摘要墓碑
        self.assertEqual(
            self.store.get_recent_group_summaries_since(since_ts=t0 - 120, limit=10),
            [secret_text],
        )
        sum_tombs = int(
            self.store.db.conn.execute(
                "SELECT COUNT(*) FROM memory_tombstones WHERE target_table = 'summaries'"
            ).fetchone()[0]
        )
        self.assertEqual(sum_tombs, 0)

    def test_delete_owner_memory_single_tx_four_step_cascade_atomicity_and_summaries_independence(
        self,
    ) -> None:
        owner_uid = "qq:user:10001"
        dm_sid = "qq:dm:10001"
        grp_sid = "qq:group:100001"
        t0 = 1_771_200_000
        owner_text = "主人每周三固定去打羽毛球"

        om_id = self.store.upsert_owner_memory(
            owner_id=owner_uid,
            category="偏好",
            content=owner_text,
            share_in_group=True,
        )
        om_keep_id = self.store.upsert_owner_memory(
            owner_id=owner_uid,
            category="偏好",
            content="主人保留的吉他习惯",
            share_in_group=True,
        )
        self.store.save_summary(grp_sid, t0 - 60, t0, owner_text)

        # 依赖深层记忆（分别命中 owner_memories.id 与 content_hash）
        c_dm_src = self.living.upsert_memory_candidate(
            dm_sid,
            "记住周三别打扰主人打球",
            source_memory_ids=[om_id],
            now_ts=t0,
        )
        c_dm_hash = self.living.upsert_memory_candidate(grp_sid, owner_text, now_ts=t0)
        assert c_dm_src and c_dm_hash
        dm_src = self.living.promote_candidate_to_deep_memory(c_dm_src, now_ts=t0 + 1)
        dm_hash = self.living.promote_candidate_to_deep_memory(c_dm_hash, now_ts=t0 + 1)
        assert dm_src and dm_hash

        # 关联 pending 与 needs_approval 候选 + 元数据
        c_pend = self.living.upsert_memory_candidate(
            dm_sid,
            "衍生候选羽毛球装备",
            source_memory_ids=[om_id],
            now_ts=t0 + 2,
        )
        c_appr = self.living.upsert_memory_candidate(dm_sid, owner_text, now_ts=t0 + 2)
        assert c_pend and c_appr
        self.assertEqual(self.living.mark_candidate_needs_approval(c_appr, now_ts=t0 + 3), "moved")
        self.living.save_candidate_meta(
            c_pend, make_candidate_meta(CandidateSourceKind.USER_EXPLICIT), now_ts=t0 + 3
        )
        self.living.save_candidate_meta(
            c_appr, make_candidate_meta(CandidateSourceKind.USER_EXPLICIT), now_ts=t0 + 3
        )

        # 关联小纸条
        note_hit = self.living.add_prospective_note(dm_sid, owner_text, now_ts=t0 + 4)
        note_keep = self.living.add_prospective_note(dm_sid, "问主人吉他弦换了没", now_ts=t0 + 4)
        assert note_hit and note_keep

        # 1) 验证单事务原子回滚：若步骤 2~4 抛错，步骤 1 删除与主墓碑必须整体回滚
        with (
            patch.object(
                self.living,
                "_cascade_revoke_unlocked",
                side_effect=RuntimeError("synthetic cascade failure"),
            ),
            self.assertRaises(RuntimeError),
        ):
            self.store.delete_owner_memory([owner_uid], "羽毛球", now_ts=t0 + 10)
        self.assertEqual(self.store.count_owner_memories([owner_uid], now_ts=t0 + 10), 2)
        self.assertFalse(
            self.living.is_tombstoned(target_table="owner_memories", target_id=str(om_id))
        )

        # 2) 正常执行单事务 4 步级联删除
        deleted = self.store.delete_owner_memory([owner_uid], "羽毛球", now_ts=t0 + 20)
        self.assertEqual(deleted, 1)
        self.assertEqual(
            [m.id for m in self.store.get_owner_memories([owner_uid], now_ts=t0 + 25)],
            [om_keep_id],
        )
        self.assertTrue(
            self.living.is_tombstoned(
                target_table="owner_memories",
                target_id=str(om_id),
                content_hash=compute_content_hash(owner_text),
            )
        )
        self.assertEqual(self.living.get_active_deep_memories(dm_sid, now_ts=t0 + 25), [])
        self.assertEqual(self.living.get_active_deep_memories(grp_sid, now_ts=t0 + 25), [])
        for cid in (c_pend, c_appr):
            cand = self.living.get_candidate(cid)
            assert cand is not None
            self.assertEqual(cand.status, "rejected")
            self.assertNotIn(cid, self.living.get_candidate_meta_map())
        self.assertEqual(
            [n.id for n in self.living.get_active_prospective_notes(dm_sid, now_ts=t0 + 25)],
            [note_keep],
        )
        # summaries 零触碰
        self.assertEqual(
            self.store.get_recent_group_summaries_since(since_ts=t0 - 120, limit=10),
            [owner_text],
        )

        # 3) 直接调用 OwnerMemoryRepository.delete_owner_memory 同样写主墓碑并执行 4 步级联
        c_guitar = self.living.upsert_memory_candidate(dm_sid, "主人保留的吉他习惯", now_ts=t0 + 30)
        assert c_guitar is not None
        dm_guitar = self.living.promote_candidate_to_deep_memory(c_guitar, now_ts=t0 + 31)
        assert dm_guitar is not None
        self.assertEqual(
            self.store.owners.delete_owner_memory([owner_uid], str(om_keep_id), now_ts=t0 + 35),
            1,
        )
        self.assertTrue(
            self.living.is_tombstoned(target_table="owner_memories", target_id=str(om_keep_id))
        )
        self.assertEqual(self.living.get_active_deep_memories(dm_sid, now_ts=t0 + 40), [])

    def test_backup_restore_zero_resurrection_across_all_six_memory_assets(self) -> None:
        owner_uid = "qq:user:10001"
        dm_sid = "qq:dm:10001"
        grp_sid = "qq:group:100001"
        t0 = 1_771_300_000

        # 1) deep_memories + 2) memory_candidates + 4) prospective_notes
        c_deep = self.living.upsert_memory_candidate(grp_sid, "备份前撤回深层记忆", now_ts=t0)
        assert c_deep is not None
        dm_id = self.living.promote_candidate_to_deep_memory(c_deep, now_ts=t0 + 1)
        assert dm_id is not None
        c_rej = self.living.upsert_memory_candidate(dm_sid, "备份前拒绝候选记忆", now_ts=t0 + 2)
        assert c_rej is not None
        note_id = self.living.add_prospective_note(grp_sid, "备份前撤回深层记忆", now_ts=t0 + 3)
        assert note_id is not None
        # 3) owner_memories
        om_id = self.store.upsert_owner_memory(
            owner_id=owner_uid,
            category="近况",
            content="备份前删除主人记忆",
            share_in_group=True,
        )
        # 5) self_timeline
        tl_id = self.store.timeline.add_event(
            event_type="watched_video",
            first_person_summary="备份前撤回时间线事件",
            sanitized_source_platform="public",
            timestamp=t0 + 4,
        )
        # 6) knowledge_notes (auto_learned)
        kn_id = "shared_events_backup001"
        kn_content = "备份前屏蔽的知识笔记正文"

        # 执行全部 6 类记忆资产的删除/撤回/落墓碑
        self.assertTrue(self.living.revoke_deep_memory(dm_id, reason="revoke", now_ts=t0 + 10))
        self.assertEqual(
            self.living.reject_candidate(c_rej, write_tombstone=True, now_ts=t0 + 11),
            "rejected",
        )
        self.assertEqual(
            self.store.delete_owner_memory([owner_uid], str(om_id), now_ts=t0 + 12),
            1,
        )
        self.assertTrue(self.store.revoke_timeline_event(tl_id, now_ts=t0 + 13))
        self.living.revoke_knowledge_note(kn_id, kn_content, now_ts=t0 + 14)

        # 使用 sqlite3.Connection.backup() 备份至全新 DB 文件并重启全新 MemoryStore
        restored_path = Path(self._tmpdir.name) / "restored_from_backup.db"
        dst_conn = sqlite3.connect(str(restored_path))
        try:
            self.store.db.conn.backup(dst_conn)
        finally:
            dst_conn.close()

        restored = MemoryStore(restored_path)
        try:
            # 6 类资产全部零召回、零复活
            self.assertEqual(restored.living.get_active_deep_memories(grp_sid, now_ts=t0 + 20), [])
            self.assertEqual(restored.living.list_pending_candidates(now_ts=t0 + 20), [])
            self.assertEqual(restored.living.list_needs_approval_candidates(now_ts=t0 + 20), [])
            self.assertEqual(restored.get_owner_memories([owner_uid], now_ts=t0 + 20), [])
            self.assertEqual(
                restored.living.get_active_prospective_notes(grp_sid, now_ts=t0 + 20), []
            )
            self.assertEqual(restored.timeline.get_recent_events(limit=10), [])
            self.assertTrue(restored.living.is_knowledge_note_tombstoned(kn_id, kn_content))

            # 尝试重新写入同内容候选与小纸条仍被恢复后的墓碑阻断
            self.assertIsNone(
                restored.living.upsert_memory_candidate(
                    grp_sid, "备份前撤回深层记忆", now_ts=t0 + 30
                )
            )
            self.assertIsNone(
                restored.living.upsert_memory_candidate(
                    dm_sid, "备份前拒绝候选记忆", now_ts=t0 + 30
                )
            )
            self.assertIsNone(
                restored.living.upsert_memory_candidate(
                    dm_sid, "备份前删除主人记忆", now_ts=t0 + 30
                )
            )
            self.assertIsNone(
                restored.living.add_prospective_note(grp_sid, "备份前撤回深层记忆", now_ts=t0 + 30)
            )
        finally:
            restored.close()

    def test_p7_sub_repositories_share_tx_context_and_compat_shell_identity(self) -> None:
        from core.memory import LATEST_SCHEMA_VERSION, get_schema_version
        from core.memory import living_memory as lm_pkg
        from core.memory import living_memory_store as lm_shell

        self.assertIs(lm_shell.LivingMemoryRepository, lm_pkg.LivingMemoryRepository)
        self.assertIs(lm_shell.CandidateRepo, lm_pkg.CandidateRepo)
        self.assertIs(lm_shell.DeepMemoryRepo, lm_pkg.DeepMemoryRepo)
        self.assertIs(lm_shell.ProspectiveNoteRepo, lm_pkg.ProspectiveNoteRepo)
        self.assertIs(lm_shell.RelationRepo, lm_pkg.RelationRepo)
        self.assertIs(lm_shell.TombstoneRepo, lm_pkg.TombstoneRepo)

        self.assertIsInstance(self.living.candidates, lm_pkg.CandidateRepo)
        self.assertIsInstance(self.living.deep_memories, lm_pkg.DeepMemoryRepo)
        self.assertIsInstance(self.living.prospective_notes, lm_pkg.ProspectiveNoteRepo)
        self.assertIsInstance(self.living.relations, lm_pkg.RelationRepo)
        self.assertIsInstance(self.living.tombstones, lm_pkg.TombstoneRepo)

        # Five sub-repositories share the exact same LivingMemoryTxContext and SQLiteDatabase
        tx = self.living._tx
        for sub in (
            self.living.candidates,
            self.living.deep_memories,
            self.living.prospective_notes,
            self.living.relations,
            self.living.tombstones,
        ):
            self.assertIs(sub._tx, tx)
            self.assertIs(sub._tx.db, self.store.db)

        self.assertEqual(LATEST_SCHEMA_VERSION, 10)
        self.assertEqual(get_schema_version(self.store.db.conn), 10)


if __name__ == "__main__":
    unittest.main()
