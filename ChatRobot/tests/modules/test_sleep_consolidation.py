"""v0.6.4 Phase 4 P1 休眠期分批记忆巩固与动态遗忘纯确定性单元测试。"""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

import tests  # noqa: F401
from core.memory import MemoryStore, compute_content_hash
from core.memory.living_memory_store import (
    MAX_NEEDS_APPROVAL_CANDIDATES,
    NEEDS_APPROVAL_TTL_SECONDS,
    CandidateSourceKind,
    make_candidate_meta,
)
from core.simulation import (
    AFFECT_GAMMA,
    EXPIRE_WEIGHT_THRESHOLD,
    H0_DAYS,
    RECALL_BETA,
    ConsolidationReport,
    compute_retention_weight,
    run_sleep_consolidation_batch,
)

DAY_SEC = 86400


class TestSleepConsolidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_sleep_consolidation.db"
        self.store = MemoryStore(self.db_path)
        self.living = self.store.living
        self.t0 = 1_775_000_000

    def tearDown(self) -> None:
        self.store.close()
        self._tmpdir.cleanup()

    def _add_multi_evidence_candidate(
        self,
        session_id: str,
        content: str,
        *,
        category: str = "preference",
        confidence: float = 0.90,
        affect_intensity: float = 0.3,
        span_seconds: int = DAY_SEC + 60,
        source_memory_ids: list[int] | None = None,
        expires_at: int | None = None,
        base_ts: int | None = None,
    ) -> int:
        ts0 = self.t0 if base_ts is None else base_ts
        cand_id = self.living.upsert_memory_candidate(
            session_id,
            content,
            subject_user_id="qq:user:20001",
            category=category,
            source_message_ids=[10],
            source_memory_ids=source_memory_ids or [],
            confidence=confidence,
            affect_intensity=affect_intensity,
            expires_at=expires_at,
            now_ts=ts0,
        )
        assert cand_id is not None
        again_id = self.living.upsert_memory_candidate(
            session_id,
            content,
            subject_user_id="qq:user:20001",
            category=category,
            source_message_ids=[20],
            source_memory_ids=source_memory_ids or [],
            confidence=confidence,
            affect_intensity=affect_intensity,
            expires_at=expires_at,
            now_ts=ts0 + span_seconds,
        )
        self.assertEqual(cand_id, again_id)
        return cand_id

    def test_compute_retention_weight_formula_and_boundaries(self) -> None:
        self.assertAlmostEqual(compute_retention_weight(0.0, 0, 0.0), 1.0, places=9)
        self.assertAlmostEqual(compute_retention_weight(-5.0, 2, 0.4), 1.0, places=9)

        # 对照公式精确值
        delta_days = 21.0
        recalls = 3
        affect = 0.5
        expected_denom = (
            H0_DAYS * (1.0 + RECALL_BETA * math.log(1.0 + recalls)) * (1.0 + AFFECT_GAMMA * affect)
        )
        expected = math.exp(-delta_days / expected_denom)
        self.assertAlmostEqual(
            compute_retention_weight(delta_days, recalls, affect),
            expected,
            places=9,
        )

        # 召回次数与情感强度均能显著延缓遗忘
        w_base = compute_retention_weight(28.0, 0, 0.0)
        w_recalled = compute_retention_weight(28.0, 5, 0.0)
        w_affective = compute_retention_weight(28.0, 0, 0.9)
        self.assertGreater(w_recalled, w_base)
        self.assertGreater(w_affective, w_base)

        # 极端天数衰减低于 EXPIRE_WEIGHT_THRESHOLD，且始终在 [0.0, 1.0] 内
        w_ancient = compute_retention_weight(90.0, 0, 0.0)
        self.assertGreaterEqual(w_ancient, 0.0)
        self.assertLess(w_ancient, EXPIRE_WEIGHT_THRESHOLD)

    def test_single_joke_blocked_cross_day_promoted_and_needs_approval_outside_tx(self) -> None:
        sid = "qq:group:100001"
        run_ts = self.t0 + 3 * DAY_SEC

        # 1) 单条玩笑（evidence_count == 1）：即使置信度 0.95 也不得晋升
        joke_id = self.living.upsert_memory_candidate(
            sid,
            "单次随口开玩笑说要买战列巡洋舰",
            confidence=0.95,
            now_ts=self.t0,
        )
        # 2) 同日连发多证据（span < 86400）：不满足跨日门控，保持 pending
        same_day_id = self._add_multi_evidence_candidate(
            sid,
            "同一天内连续提了两次想喝奶茶",
            confidence=0.92,
            span_seconds=3600,
        )
        # 3) 跨日多证据但低置信度（confidence < 0.75）：保持 pending
        low_conf_id = self._add_multi_evidence_candidate(
            sid,
            "不太确定的模糊猜测",
            confidence=0.68,
        )
        # 4) 跨日多证据高置信度普通事实（confidence >= 0.75）：v0.7.3 单轨化进入 needs_approval，绝不自动晋升
        promote_cand_id = self._add_multi_evidence_candidate(
            sid,
            "卡丘每周五晚上固定打捞团建",
            confidence=0.91,
        )
        # 5) 敏感分类（category == 'owner_sensitive'）：标记 needs_approval，事务外返回
        sensitive_id = self._add_multi_evidence_candidate(
            sid,
            "主人敏感行程备忘",
            category="owner_sensitive",
            confidence=0.95,
        )
        # 6) 中等置信度（0.75 <= confidence < 0.85）：同样标记 needs_approval
        mid_conf_id = self._add_multi_evidence_candidate(
            sid,
            "小明可能准备换机械键盘",
            confidence=0.80,
        )
        # 7) 已过期候选：标记 expired
        expired_cand_id = self.living.upsert_memory_candidate(
            sid,
            "已过期的临时候选",
            confidence=0.92,
            expires_at=run_ts - 10,
            now_ts=self.t0,
        )
        assert joke_id and expired_cand_id

        report = run_sleep_consolidation_batch(self.living, now_ts=run_ts, batch_size=20)
        self.assertIsInstance(report, ConsolidationReport)
        # 确认返回时底层连接不在未提交事务中（needs_approval 已在独立小事务外返回）
        self.assertFalse(self.store.db.conn.in_transaction)

        self.assertEqual(report.promoted_ids, ())
        self.assertEqual(
            report.approval_required_ids,
            (promote_cand_id, sensitive_id, mid_conf_id),
        )
        self.assertEqual(report.candidates_expired, 1)
        self.assertEqual(report.candidates_rejected, 0)
        self.assertEqual(report.approval_deferred_by_cap, 0)
        self.assertEqual(self.living.get_active_deep_memories(sid, now_ts=run_ts), [])

        statuses = {
            int(r["id"]): str(r["status"])
            for r in self.store.db.conn.execute(
                "SELECT id, status FROM memory_candidates"
            ).fetchall()
        }
        self.assertEqual(statuses[joke_id], "pending")
        self.assertEqual(statuses[same_day_id], "pending")
        self.assertEqual(statuses[low_conf_id], "pending")
        self.assertEqual(statuses[promote_cand_id], "needs_approval")
        self.assertEqual(statuses[sensitive_id], "needs_approval")
        self.assertEqual(statuses[mid_conf_id], "needs_approval")
        self.assertEqual(statuses[expired_cand_id], "expired")

        # 显式经由仓储原子晋升接口模拟主人私聊审批通过，确认晋升链路完好
        promoted_deep_id = self.living.promote_candidate_to_deep_memory(
            promote_cand_id,
            now_ts=run_ts,
        )
        self.assertIsNotNone(promoted_deep_id)
        active_mems = self.living.get_active_deep_memories(sid, now_ts=run_ts)
        self.assertEqual([m.content for m in active_mems], ["卡丘每周五晚上固定打捞团建"])
        self.assertEqual(active_mems[0].id, promoted_deep_id)
        self.assertEqual(active_mems[0].source_candidate_id, promote_cand_id)

    def test_batch_truncation_resume_without_starvation_and_same_timestamp_idempotency(
        self,
    ) -> None:
        sid = "qq:group:100001"
        run_ts = self.t0 + 2 * DAY_SEC

        # 先插入 4 条尚不满足晋升条件的单条玩笑（位于队列头部），再插入 5 条满足跨日待审条件的候选
        for idx in range(4):
            self.living.upsert_memory_candidate(
                sid,
                f"头部单次玩笑 #{idx}",
                confidence=0.90,
                now_ts=self.t0 + idx,
            )
        for idx in range(5):
            self._add_multi_evidence_candidate(
                sid,
                f"可晋升长期偏好 #{idx}",
                confidence=0.90,
                base_ts=self.t0 + 10 + idx,
            )

        # batch_size=2：第 1 批不被头部单次玩笑饿死，精确转入 needs_approval 2 条且绝不自动晋升
        r1 = run_sleep_consolidation_batch(self.living, now_ts=run_ts, batch_size=2)
        self.assertEqual(r1.promoted_ids, ())
        self.assertEqual(len(r1.approval_required_ids), 2)

        # 第 2 批续跑：再转入 2 条
        r2 = run_sleep_consolidation_batch(self.living, now_ts=run_ts, batch_size=2)
        self.assertEqual(r2.promoted_ids, ())
        self.assertEqual(len(r2.approval_required_ids), 2)
        self.assertEqual(r2.memories_decayed, 0)

        # 第 3 批续跑：转入最后 1 条
        r3 = run_sleep_consolidation_batch(self.living, now_ts=run_ts, batch_size=2)
        self.assertEqual(r3.promoted_ids, ())
        self.assertEqual(len(r3.approval_required_ids), 1)

        # 第 4 批同时间戳重复运行：严格幂等（0 晋升、0 待审新增、0 衰减、0 过期）
        r4 = run_sleep_consolidation_batch(self.living, now_ts=run_ts, batch_size=2)
        self.assertEqual(r4.promoted_ids, ())
        self.assertEqual(r4.approval_required_ids, ())
        self.assertEqual(r4.memories_decayed, 0)
        self.assertEqual(r4.memories_expired, 0)
        self.assertEqual(r4.notes_expired, 0)

        # 显式经由审批接口将 5 条 needs_approval 候选晋升为深层记忆，验证后续分批衰减与幂等
        approved_cids = (
            *r1.approval_required_ids,
            *r2.approval_required_ids,
            *r3.approval_required_ids,
        )
        self.assertEqual(len(approved_cids), 5)
        for cid in approved_cids:
            self.assertIsNotNone(self.living.promote_candidate_to_deep_memory(cid, now_ts=run_ts))

        # 同时间戳下刚晋升记忆 0 重复写入
        r_post_approve = run_sleep_consolidation_batch(self.living, now_ts=run_ts, batch_size=2)
        self.assertEqual(r_post_approve.promoted_ids, ())
        self.assertEqual(r_post_approve.memories_decayed, 0)

        all_active = self.living.get_active_deep_memories(sid, limit=10, now_ts=run_ts)
        self.assertEqual(len(all_active), 5)

        # 推进 7 天后对 5 条深层记忆按 batch_size=2 分批衰减续跑
        decay_ts = run_ts + 7 * DAY_SEC
        d1 = run_sleep_consolidation_batch(self.living, now_ts=decay_ts, batch_size=2)
        d2 = run_sleep_consolidation_batch(self.living, now_ts=decay_ts, batch_size=2)
        d3 = run_sleep_consolidation_batch(self.living, now_ts=decay_ts, batch_size=2)
        d4 = run_sleep_consolidation_batch(self.living, now_ts=decay_ts, batch_size=2)
        self.assertEqual(d1.memories_decayed, 2)
        self.assertEqual(d2.memories_decayed, 2)
        self.assertEqual(d3.memories_decayed, 1)
        self.assertEqual(d4.memories_decayed, 0)

    def test_memory_decay_expiration_note_cleanup_and_tombstone_cascade(self) -> None:
        sid = "qq:group:100001"
        promote_ts = self.t0 + 2 * DAY_SEC

        # 记忆 1：0 情感、0 召回，长期未提及将衰减至 < 0.05 自动过期
        c_fragile = self._add_multi_evidence_candidate(
            sid,
            "零召回低情感易遗忘琐事",
            affect_intensity=0.0,
        )
        # 记忆 2：高情感 + 多次召回，同时间跨度下仍保持活跃
        c_strong = self._add_multi_evidence_candidate(
            sid,
            "高情感高频召回核心记忆",
            affect_intensity=1.0,
        )
        # 记忆 3：命中 content_hash 墓碑联级撤销
        c_hash_tomb = self._add_multi_evidence_candidate(
            sid,
            "即将按内容哈希墓碑联级失效的记忆",
        )
        # 记忆 4：命中 source_memory_ids 墓碑联级撤销
        c_src_tomb = self._add_multi_evidence_candidate(
            sid,
            "引用了已删除源记忆条目的派生记忆",
            source_memory_ids=[777],
        )
        # 候选 5：尚未晋升即命中墓碑，巩固时直接置为 rejected
        c_pending_tomb = self.living.upsert_memory_candidate(
            sid,
            "尚未晋升但已被墓碑拉黑的候选",
            confidence=0.90,
            now_ts=self.t0,
        )
        assert c_pending_tomb is not None

        first_batch = run_sleep_consolidation_batch(self.living, now_ts=promote_ts, batch_size=20)
        self.assertEqual(first_batch.promoted_ids, ())
        self.assertEqual(
            first_batch.approval_required_ids,
            (c_fragile, c_strong, c_hash_tomb, c_src_tomb),
        )
        for cid in first_batch.approval_required_ids:
            self.assertIsNotNone(
                self.living.promote_candidate_to_deep_memory(cid, now_ts=promote_ts)
            )

        mems_by_text = {
            m.content: m
            for m in self.living.get_active_deep_memories(sid, limit=10, now_ts=promote_ts)
        }
        strong_id = mems_by_text["高情感高频召回核心记忆"].id
        for step in range(8):
            self.living.record_deep_memory_recall(strong_id, now_ts=promote_ts + step + 1)

        # 写入小纸条（TTL 3 天，将在 +65 天时过期）
        note_id = self.living.add_prospective_note(
            sid,
            "三天内提醒事项",
            ttl_seconds=3 * DAY_SEC,
            now_ts=promote_ts,
        )
        assert note_id is not None

        # 写入墓碑：分别命中 content_hash、source_memory_ids=777 与 pending 候选
        self.living.add_tombstone(
            "manual_revoke",
            "rev-1",
            content_hash=compute_content_hash("即将按内容哈希墓碑联级失效的记忆"),
            now_ts=promote_ts + 100,
        )
        self.living.add_tombstone(
            "owner_memories",
            "777",
            now_ts=promote_ts + 101,
        )
        self.living.add_tombstone(
            "manual_revoke",
            "rev-2",
            content_hash=compute_content_hash("尚未晋升但已被墓碑拉黑的候选"),
            now_ts=promote_ts + 102,
        )

        # 推进 65 天运行休眠巩固：
        # - fragile: exp(-65 / 14) = 0.0096 < 0.05 -> expired
        # - strong: exp(-65 / (14 * (1+0.5*ln(9)) * 1.6)) = 0.245 >= 0.05 -> active (decayed)
        # - hash_tomb & src_tomb -> revoked
        # - pending_tomb -> rejected
        # - note -> expired
        later_ts = promote_ts + 65 * DAY_SEC
        later_report = run_sleep_consolidation_batch(self.living, now_ts=later_ts, batch_size=20)
        self.assertEqual(later_report.candidates_rejected, 1)
        self.assertEqual(later_report.memories_revoked_by_tombstone, 2)
        self.assertEqual(later_report.memories_expired, 1)
        self.assertEqual(later_report.memories_decayed, 1)
        self.assertEqual(later_report.notes_expired, 1)

        surviving = self.living.get_active_deep_memories(sid, limit=10, now_ts=later_ts)
        self.assertEqual([m.content for m in surviving], ["高情感高频召回核心记忆"])
        self.assertGreaterEqual(surviving[0].retention_weight, EXPIRE_WEIGHT_THRESHOLD)
        self.assertLess(surviving[0].retention_weight, 1.0)

        note_row = self.store.db.conn.execute(
            "SELECT status FROM prospective_notes WHERE id = ?",
            (note_id,),
        ).fetchone()
        assert note_row is not None
        self.assertEqual(str(note_row["status"]), "expired")

    def test_cap_reached_defers_pending_without_losing_evidence_and_frees_on_approval(
        self,
    ) -> None:
        dm_sid = "qq:dm:10001"
        grp_sid = "qq:group:100001"
        run_ts = self.t0 + 2 * DAY_SEC

        cand_ids: list[int] = []
        for idx in range(MAX_NEEDS_APPROVAL_CANDIDATES + 2):
            sid = dm_sid if idx % 2 == 0 else grp_sid
            cid = self._add_multi_evidence_candidate(
                sid,
                f"跨日达标候选-{idx}",
                confidence=0.92,
                base_ts=self.t0 + idx,
            )
            cand_ids.append(cid)

        report = run_sleep_consolidation_batch(self.living, now_ts=run_ts, batch_size=30)
        self.assertEqual(report.promoted_ids, ())
        self.assertEqual(len(report.approval_required_ids), MAX_NEEDS_APPROVAL_CANDIDATES)
        self.assertEqual(report.approval_deferred_by_cap, 2)

        deferred_ids = cand_ids[-2:]
        for did in deferred_ids:
            row = self.living.get_candidate(did)
            assert row is not None
            self.assertEqual(row.status, "pending")
            self.assertEqual(row.evidence_count, 2)
            self.assertGreaterEqual(row.last_seen_at - row.first_seen_at, DAY_SEC)

        # 主人审批通过 1 条后，下一轮巩固自动补位 1 条，仍严格不超过 20 且绝不自动晋升
        self.assertIsNotNone(
            self.living.promote_candidate_to_deep_memory(
                report.approval_required_ids[0],
                now_ts=run_ts + 5,
            )
        )
        next_report = run_sleep_consolidation_batch(
            self.living,
            now_ts=run_ts + 10,
            batch_size=30,
        )
        self.assertEqual(next_report.promoted_ids, ())
        self.assertEqual(next_report.approval_required_ids, (deferred_ids[0],))
        self.assertEqual(next_report.approval_deferred_by_cap, 1)
        self.assertEqual(
            len(self.living.list_needs_approval_candidates(limit=30, now_ts=run_ts + 10)),
            MAX_NEEDS_APPROVAL_CANDIDATES,
        )

    def test_consolidation_cleans_needs_approval_and_blocks_external_media(self) -> None:
        sid = "qq:group:100001"
        move_ts = self.t0 + 2 * DAY_SEC

        c_valid = self._add_multi_evidence_candidate(sid, "正常等待审批候选", confidence=0.90)
        c_exp = self._add_multi_evidence_candidate(
            sid,
            "待审期间到期候选",
            confidence=0.90,
            expires_at=move_ts + 2 * DAY_SEC,
        )
        c_tomb = self._add_multi_evidence_candidate(sid, "待审期间被墓碑撤销候选", confidence=0.90)
        c_ext = self._add_multi_evidence_candidate(
            sid,
            "外部媒体来源候选不得单独进待审",
            confidence=0.90,
        )
        self.living.save_candidate_meta(
            c_valid,
            make_candidate_meta(CandidateSourceKind.USER_EXPLICIT),
            now_ts=self.t0,
        )
        self.living.save_candidate_meta(
            c_exp,
            make_candidate_meta(CandidateSourceKind.USER_EXPLICIT),
            now_ts=self.t0,
        )
        self.living.save_candidate_meta(
            c_tomb,
            make_candidate_meta(CandidateSourceKind.USER_EXPLICIT),
            now_ts=self.t0,
        )
        self.living.save_candidate_meta(
            c_ext,
            make_candidate_meta(CandidateSourceKind.EXTERNAL_MEDIA),
            now_ts=self.t0,
        )

        # 首轮巩固：c_valid/c_exp/c_tomb 进入 needs_approval；external_media 保持 pending
        r1 = run_sleep_consolidation_batch(self.living, now_ts=move_ts, batch_size=20)
        self.assertEqual(r1.promoted_ids, ())
        self.assertEqual(r1.approval_required_ids, (c_valid, c_exp, c_tomb))
        ext_row = self.living.get_candidate(c_ext)
        assert ext_row is not None
        self.assertEqual(ext_row.status, "pending")
        exp_row = self.living.get_candidate(c_exp)
        valid_row = self.living.get_candidate(c_valid)
        assert exp_row and valid_row
        self.assertEqual(exp_row.expires_at, move_ts + 2 * DAY_SEC)
        self.assertEqual(valid_row.expires_at, move_ts + NEEDS_APPROVAL_TTL_SECONDS)

        # 注入 1 条非法公域会话的 needs_approval 脏行，并给 c_tomb 写墓碑
        with self.store.db.lock, self.store.db.conn:
            cursor = self.store.db.conn.execute(
                """
                INSERT INTO memory_candidates (
                    session_id, subject_user_id, category, content,
                    source_message_ids, source_memory_ids, evidence_count,
                    first_seen_at, last_seen_at, confidence, affect_intensity,
                    status, expires_at, created_at, updated_at
                ) VALUES (
                    'bilibili:thread:t_dirty_1', '', 'fact', '公域脏待审行',
                    '[]', '[]', 2, ?, ?, 0.9, 0.0,
                    'needs_approval', ?, ?, ?
                )
                """,
                (self.t0, move_ts, move_ts + NEEDS_APPROVAL_TTL_SECONDS, move_ts, move_ts),
            )
            c_dirty_public = int(cursor.lastrowid or 0)
        self.living.save_candidate_meta(
            c_dirty_public,
            make_candidate_meta(CandidateSourceKind.USER_EXPLICIT),
            now_ts=move_ts,
        )
        self.living.add_tombstone(
            "manual_revoke",
            "tomb-approval-1",
            content_hash=compute_content_hash("待审期间被墓碑撤销候选"),
            now_ts=move_ts + 100,
        )

        # 推进 3 天运行巩固：c_exp 过期、c_tomb 与 c_dirty_public 被拒绝、c_valid 仍留在 needs_approval（绝不自动晋升）
        cleanup_ts = move_ts + 3 * DAY_SEC
        r2 = run_sleep_consolidation_batch(self.living, now_ts=cleanup_ts, batch_size=20)
        self.assertEqual(r2.promoted_ids, ())
        self.assertEqual(r2.candidates_expired, 1)
        self.assertEqual(r2.candidates_rejected, 2)

        valid_after = self.living.get_candidate(c_valid)
        exp_after = self.living.get_candidate(c_exp)
        tomb_after = self.living.get_candidate(c_tomb)
        dirty_after = self.living.get_candidate(c_dirty_public)
        assert valid_after and exp_after and tomb_after and dirty_after
        self.assertEqual(valid_after.status, "needs_approval")
        self.assertEqual(exp_after.status, "expired")
        self.assertEqual(tomb_after.status, "rejected")
        self.assertEqual(dirty_after.status, "rejected")

        # 终态元数据已回收，仅活跃候选元数据保留
        meta_map = self.living.get_candidate_meta_map()
        self.assertIn(c_valid, meta_map)
        self.assertIn(c_ext, meta_map)
        self.assertNotIn(c_exp, meta_map)
        self.assertNotIn(c_tomb, meta_map)
        self.assertNotIn(c_dirty_public, meta_map)

    def test_cap_full_small_batch_size_bounds_deferred_work(self) -> None:
        sid = "qq:dm:10001"
        run_ts = self.t0 + 2 * DAY_SEC

        # 先填满 20 条活跃 needs_approval
        for idx in range(MAX_NEEDS_APPROVAL_CANDIDATES):
            cid = self._add_multi_evidence_candidate(
                sid,
                f"已满额待审-{idx}",
                confidence=0.90,
                base_ts=self.t0 + idx,
            )
            self.assertEqual(self.living.mark_candidate_needs_approval(cid, now_ts=run_ts), "moved")

        # 再插入 10 条达标 pending 候选
        pending_ids = [
            self._add_multi_evidence_candidate(
                sid,
                f"满额排队候选-{idx}",
                confidence=0.90,
                base_ts=self.t0 + 100 + idx,
            )
            for idx in range(10)
        ]

        mark_calls = 0
        original_mark = self.living.mark_candidate_needs_approval

        def counting_mark(
            candidate_id: int,
            *,
            max_pending_approvals: int = MAX_NEEDS_APPROVAL_CANDIDATES,
            approval_ttl_seconds: int = NEEDS_APPROVAL_TTL_SECONDS,
            now_ts: int | None = None,
        ) -> str:
            nonlocal mark_calls
            mark_calls += 1
            return original_mark(
                candidate_id,
                max_pending_approvals=max_pending_approvals,
                approval_ttl_seconds=approval_ttl_seconds,
                now_ts=now_ts,
            )

        self.living.mark_candidate_needs_approval = counting_mark
        try:
            report = run_sleep_consolidation_batch(self.living, now_ts=run_ts, batch_size=3)
        finally:
            self.living.mark_candidate_needs_approval = original_mark

        self.assertEqual(report.promoted_ids, ())
        self.assertEqual(report.approval_required_ids, ())
        self.assertEqual(report.approval_deferred_by_cap, 3)
        self.assertEqual(mark_calls, 3)
        for pid in pending_ids:
            row = self.living.get_candidate(pid)
            assert row is not None
            self.assertEqual(row.status, "pending")
            self.assertEqual(row.evidence_count, 2)


if __name__ == "__main__":
    unittest.main()
