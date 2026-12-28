"""v0.6.4 Phase 2 活体记忆、前瞻小纸条、确定性关系与墓碑子仓库离线单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import tests  # noqa: F401
from core.memory import (
    DeepMemory,
    LivingMemoryRepository,
    MemoryCandidate,
    MemoryStore,
    MemoryTombstone,
    ProspectiveNote,
    RelationState,
    compute_content_hash,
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


if __name__ == "__main__":
    unittest.main()
