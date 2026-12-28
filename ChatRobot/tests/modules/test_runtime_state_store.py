"""schema v6 运行态与实弹出站幂等意图仓库（RuntimeStateRepository）单元测试。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

import tests  # noqa: F401
from core.memory import (
    MAX_TRIP_REASON_CHARS,
    MemoryStore,
    OutboundIntentStatus,
    RuntimeStateRepository,
    ScopeRuntimeState,
    make_risk_global_session_id,
)


class TestRuntimeStateStore(unittest.TestCase):
    def test_memory_store_mounts_runtime_state_repository_and_global_key_helper(self) -> None:
        self.assertEqual(make_risk_global_session_id("bilibili"), "bilibili:feed:risk_global")
        self.assertEqual(make_risk_global_session_id("QQ"), "qq:feed:risk_global")

        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory.db")
            try:
                self.assertIsInstance(store.runtime_state, RuntimeStateRepository)
            finally:
                store.close()

    def test_scope_runtime_state_immutability_validation_and_redaction(self) -> None:
        long_reason = "http_412 Cookie=abc123secret SESSDATA=sensitive_val " + ("x" * 160)
        state = ScopeRuntimeState(
            session_id="bilibili:feed:risk_global",
            cooldown_until_ts=1_700_000_045,
            breaker_open_until_ts=1_700_021_600,
            consecutive_failures=2,
            last_trip_reason=long_reason,
            daily_quota_date="2026-12-28",
            daily_quota_used=3,
            thread_turns_used=0,
            updated_at=1_700_000_000,
        )
        self.assertLessEqual(len(state.last_trip_reason), MAX_TRIP_REASON_CHARS)
        self.assertNotIn("abc123secret", state.last_trip_reason)
        self.assertNotIn("sensitive_val", state.last_trip_reason)

        with self.assertRaises(FrozenInstanceError):
            state.daily_quota_used = 4  # type: ignore[misc]

        # 拒绝非三段式裸 ID、布尔、负整数与非 YYYY-MM-DD 日期
        with self.assertRaises(ValueError):
            ScopeRuntimeState(session_id="123456")
        with self.assertRaises(TypeError):
            ScopeRuntimeState(session_id="bilibili:feed:risk_global", cooldown_until_ts=True)
        with self.assertRaises(ValueError):
            ScopeRuntimeState(session_id="bilibili:feed:risk_global", daily_quota_used=-1)
        with self.assertRaises(ValueError):
            ScopeRuntimeState(
                session_id="bilibili:feed:risk_global",
                daily_quota_date="1700000000",
            )
        with self.assertRaises(ValueError):
            ScopeRuntimeState(
                session_id="bilibili:feed:risk_global",
                daily_quota_date="2026-02-30",
            )

    def test_save_risk_states_atomic_dual_row_write_and_reconnect_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "runtime_state.db"
            global_sid = make_risk_global_session_id("bilibili")
            thread_sid = "bilibili:thread:bili-msg-001"

            store1 = MemoryStore(db_path)
            try:
                # 未落盘时 get_state 为 None，get_or_default 返回零值快照且不落空行
                self.assertIsNone(store1.runtime_state.get_state(global_sid))
                default_global = store1.runtime_state.get_or_default(global_sid)
                self.assertEqual(default_global.daily_quota_used, 0)
                self.assertEqual(default_global.daily_quota_date, "")
                self.assertIsNone(store1.runtime_state.get_state(global_sid))

                g_state = ScopeRuntimeState(
                    session_id=global_sid,
                    cooldown_until_ts=1_700_000_145,
                    breaker_open_until_ts=0,
                    consecutive_failures=0,
                    last_trip_reason="",
                    daily_quota_date="2026-12-28",
                    daily_quota_used=1,
                    thread_turns_used=0,
                    updated_at=1_700_000_100,
                )
                t_state = ScopeRuntimeState(
                    session_id=thread_sid,
                    thread_turns_used=2,
                    updated_at=1_700_000_100,
                )
                saved_g, saved_t = store1.runtime_state.save_risk_states(g_state, t_state)
                self.assertEqual(saved_g, g_state)
                self.assertEqual(saved_t, t_state)
            finally:
                store1.close()

            # 重连验证跨重启持久性
            store2 = MemoryStore(db_path)
            try:
                loaded_g, loaded_t = store2.runtime_state.get_risk_states(global_sid, thread_sid)
                self.assertEqual(loaded_g.cooldown_until_ts, 1_700_000_145)
                self.assertEqual(loaded_g.daily_quota_date, "2026-12-28")
                self.assertEqual(loaded_g.daily_quota_used, 1)
                self.assertIsNotNone(loaded_t)
                assert loaded_t is not None
                self.assertEqual(loaded_t.thread_turns_used, 2)
                self.assertEqual(loaded_t.updated_at, 1_700_000_100)

                # 禁止将相同 session_id 同时作为 global_state 与 thread_state 传入
                with self.assertRaises(ValueError):
                    store2.runtime_state.save_risk_states(loaded_g, loaded_g)

                # 验证单事务原子回滚：注入第 2 行写入触发器异常，第 1 行全局态修改必须整事务回滚
                store2.db.conn.execute(
                    """
                    CREATE TEMP TRIGGER trg_abort_second_row
                    BEFORE INSERT ON scope_runtime_state
                    WHEN NEW.session_id = 'bilibili:thread:trigger-rollback'
                    BEGIN
                        SELECT RAISE(ABORT, 'injected_thread_row_failure');
                    END
                    """
                )
                mutated_global = ScopeRuntimeState(
                    session_id=global_sid,
                    cooldown_until_ts=1_700_000_999,
                    breaker_open_until_ts=1_700_021_600,
                    consecutive_failures=2,
                    last_trip_reason="http_412",
                    daily_quota_date="2026-12-28",
                    daily_quota_used=9,
                    updated_at=1_700_000_900,
                )
                failing_thread = ScopeRuntimeState(
                    session_id="bilibili:thread:trigger-rollback",
                    thread_turns_used=1,
                    updated_at=1_700_000_900,
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    store2.runtime_state.save_risk_states(mutated_global, failing_thread)

                # 全局行必须保持原值 1（绝不出现半写状态），失败的线程行也不存在
                after_rollback = store2.runtime_state.get_state(global_sid)
                self.assertIsNotNone(after_rollback)
                assert after_rollback is not None
                self.assertEqual(after_rollback.daily_quota_used, 1)
                self.assertEqual(after_rollback.breaker_open_until_ts, 0)
                self.assertIsNone(
                    store2.runtime_state.get_state("bilibili:thread:trigger-rollback")
                )
            finally:
                store2.close()

    def test_outbound_intents_idempotent_claim_rejects_all_existing_statuses(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "intents.db")
            repo = store.runtime_state
            sid = "bilibili:thread:bili-msg-101"
            try:
                # 1) 首次预占成功 -> pending
                first = repo.claim_outbound_intent(
                    intent_key="bili_approval:apr-001",
                    platform="bilibili",
                    session_id=sid,
                    now_ts=1_700_001_000,
                )
                self.assertTrue(first.claimed)
                self.assertEqual(first.intent.status, OutboundIntentStatus.PENDING)
                self.assertEqual(first.intent.created_at, 1_700_001_000)

                # 现存状态为 pending 时重复预占 -> 拒绝
                dup_pending = repo.claim_outbound_intent(
                    intent_key="bili_approval:apr-001",
                    platform="bilibili",
                    session_id=sid,
                    now_ts=1_700_001_010,
                )
                self.assertFalse(dup_pending.claimed)
                self.assertEqual(dup_pending.intent.status, OutboundIntentStatus.PENDING)
                self.assertEqual(dup_pending.intent.created_at, 1_700_001_000)

                # 2) 标记为 sent 后再次预占 -> 拒绝且保留原 external_ref
                sent = repo.mark_outbound_sent(
                    "bili_approval:apr-001",
                    external_ref=88990011,
                    now_ts=1_700_001_020,
                )
                self.assertEqual(sent.status, OutboundIntentStatus.SENT)
                self.assertEqual(sent.external_ref, "88990011")

                dup_sent = repo.claim_outbound_intent(
                    intent_key="bili_approval:apr-001",
                    platform="bilibili",
                    session_id=sid,
                    now_ts=1_700_001_030,
                )
                self.assertFalse(dup_sent.claimed)
                self.assertEqual(dup_sent.intent.status, OutboundIntentStatus.SENT)
                self.assertEqual(dup_sent.intent.external_ref, "88990011")

                # 终态记录禁止被二次改写状态
                with self.assertRaises(ValueError):
                    repo.mark_outbound_failed(
                        "bili_approval:apr-001",
                        error_category="network_error",
                    )

                # 3) 现存状态为 failed 时重复预占 -> 拒绝
                c_fail = repo.claim_outbound_intent(
                    intent_key="bili_approval:apr-002",
                    platform="bilibili",
                    session_id=sid,
                    now_ts=1_700_002_000,
                )
                self.assertTrue(c_fail.claimed)
                repo.mark_outbound_failed(
                    "bili_approval:apr-002",
                    error_category="http_412",
                    now_ts=1_700_002_005,
                )
                dup_failed = repo.claim_outbound_intent(
                    intent_key="bili_approval:apr-002",
                    platform="bilibili",
                    session_id=sid,
                    now_ts=1_700_002_010,
                )
                self.assertFalse(dup_failed.claimed)
                self.assertEqual(dup_failed.intent.status, OutboundIntentStatus.FAILED)
                self.assertEqual(dup_failed.intent.error_category, "http_412")

                # 4) 现存状态为 aborted 时重复预占 -> 拒绝
                c_abort = repo.claim_outbound_intent(
                    intent_key="bili_approval:apr-003",
                    platform="bilibili",
                    session_id=sid,
                    now_ts=1_700_003_000,
                )
                self.assertTrue(c_abort.claimed)
                repo.mark_outbound_aborted(
                    "bili_approval:apr-003",
                    error_category="crash_uncertain",
                    now_ts=1_700_003_005,
                )
                dup_aborted = repo.claim_outbound_intent(
                    intent_key="bili_approval:apr-003",
                    platform="bilibili",
                    session_id=sid,
                    now_ts=1_700_003_010,
                )
                self.assertFalse(dup_aborted.claimed)
                self.assertEqual(dup_aborted.intent.status, OutboundIntentStatus.ABORTED)
                self.assertEqual(dup_aborted.intent.error_category, "crash_uncertain")
            finally:
                store.close()

    def test_restart_recovery_aborts_lingering_pending_intents_and_blocks_reclaim(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "crash_recovery.db"

            # 模拟崩溃前：2 条 bilibili pending、1 条 bilibili sent、1 条其他平台 pending
            store_before = MemoryStore(db_path)
            try:
                repo1 = store_before.runtime_state
                repo1.claim_outbound_intent(
                    intent_key="bili_approval:crash-1",
                    platform="bilibili",
                    session_id="bilibili:thread:t-1",
                    now_ts=1_700_010_001,
                )
                repo1.claim_outbound_intent(
                    intent_key="bili_approval:crash-2",
                    platform="bilibili",
                    session_id="bilibili:thread:t-2",
                    now_ts=1_700_010_002,
                )
                repo1.claim_outbound_intent(
                    intent_key="bili_approval:already-sent",
                    platform="bilibili",
                    session_id="bilibili:thread:t-3",
                    now_ts=1_700_010_003,
                )
                repo1.mark_outbound_sent(
                    "bili_approval:already-sent",
                    external_ref="ext-3",
                    now_ts=1_700_010_004,
                )
                repo1.claim_outbound_intent(
                    intent_key="qq_outbound:keep-pending",
                    platform="qq",
                    session_id="qq:group:100001",
                    now_ts=1_700_010_005,
                )
            finally:
                store_before.close()

            # 模拟进程重启恢复：批量将 bilibili 遗留 pending 置为 aborted
            store_after = MemoryStore(db_path)
            try:
                repo2 = store_after.runtime_state
                aborted_items = repo2.abort_pending_intents(
                    platform="bilibili",
                    error_category="crash_uncertain",
                    now_ts=1_700_010_500,
                )
                self.assertEqual(
                    [item.intent_key for item in aborted_items],
                    ["bili_approval:crash-1", "bili_approval:crash-2"],
                )
                for item in aborted_items:
                    self.assertEqual(item.status, OutboundIntentStatus.ABORTED)
                    self.assertEqual(item.error_category, "crash_uncertain")
                    self.assertEqual(item.updated_at, 1_700_010_500)

                # 重启恢复后再次尝试预占同一幂等键，必须一律拦截（0 次重发）
                retry1 = repo2.claim_outbound_intent(
                    intent_key="bili_approval:crash-1",
                    platform="bilibili",
                    session_id="bilibili:thread:t-1",
                    now_ts=1_700_010_600,
                )
                self.assertFalse(retry1.claimed)
                self.assertEqual(retry1.intent.status, OutboundIntentStatus.ABORTED)

                # 已发送的记录与另一平台的 pending 记录不受影响
                kept_sent = repo2.get_outbound_intent("bili_approval:already-sent")
                self.assertIsNotNone(kept_sent)
                assert kept_sent is not None
                self.assertEqual(kept_sent.status, OutboundIntentStatus.SENT)

                other_pending = repo2.get_outbound_intent("qq_outbound:keep-pending")
                self.assertIsNotNone(other_pending)
                assert other_pending is not None
                self.assertEqual(other_pending.status, OutboundIntentStatus.PENDING)
            finally:
                store_after.close()


if __name__ == "__main__":
    unittest.main()
