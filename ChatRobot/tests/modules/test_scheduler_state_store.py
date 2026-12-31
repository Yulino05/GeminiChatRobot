"""schema v9 通用窄 JSON 调度仓储与独立 Token 预算仓储单元测试（100% 离线，复用 tests.support）。"""

from __future__ import annotations

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import tests  # noqa: F401
from core.memory import (
    MAX_CLAIM_ID_CHARS,
    MAX_PAYLOAD_JSON_BYTES,
    MAX_STATE_KEY_CHARS,
    MAX_TASK_TYPE_CHARS,
    MemoryStore,
    SchedulerStateRepository,
    TokenBudgetClaimStatus,
    TokenBudgetPriority,
    TokenBudgetRepository,
)
from tests.support.env_factory import make_test_env


class TestSchedulerStateStore(unittest.TestCase):
    def test_single_key_crud_prefix_listing_and_restart_persistence(self) -> None:
        with make_test_env() as env:
            repo = env.store.scheduler_state
            self.assertIsInstance(repo, SchedulerStateRepository)
            self.assertIsNone(repo.get_state("scheduler:proactive"))
            self.assertIsNone(repo.get_payload("scheduler:proactive"))
            self.assertFalse(repo.delete_state("scheduler:proactive"))

            rec1 = repo.save_state(
                "scheduler:proactive",
                {
                    "proactive_schedule_last_run_ts": 1_767_000_100,
                    "proactive_error_until_ts": 1_767_000_700,
                },
                now_ts=1_767_000_100,
            )
            rec2 = repo.save_state(
                "scheduler:bili_browse",
                {
                    "bili_last_browse_ts": 1_767_000_200,
                    "bili_next_browse_interval_sec": 1800,
                    "bili_browse_failure_until_ts": 0,
                    "bili_empty_backoff_until_ts": 0,
                    "bili_interest_cursor": 3,
                },
                now_ts=1_767_000_200,
            )
            # 预留 cognitive:* 命名空间可正常存取，不附带任何业务逻辑
            rec3 = repo.save_state(
                "cognitive:buffer_meta",
                {"cursor": 1, "last_tick_ts": 1_767_000_300},
                now_ts=1_767_000_300,
            )

            self.assertEqual(rec1.updated_at, 1_767_000_100)
            self.assertEqual(rec2.payload["bili_interest_cursor"], 3)
            self.assertEqual(rec3.state_key, "cognitive:buffer_meta")
            self.assertEqual(
                repo.list_keys(),
                ["cognitive:buffer_meta", "scheduler:bili_browse", "scheduler:proactive"],
            )
            self.assertEqual(
                repo.list_keys("scheduler:"),
                ["scheduler:bili_browse", "scheduler:proactive"],
            )
            # 下划线字面量按 ESCAPE 处理，不充当 SQL 通配符
            self.assertEqual(repo.list_keys("scheduler:bili_"), ["scheduler:bili_browse"])
            self.assertEqual(repo.list_keys("cognitive:"), ["cognitive:buffer_meta"])

            # 同库重开后数据完整保留
            reopened = MemoryStore(env.root / "memory.db")
            try:
                loaded = reopened.scheduler_state.get_state("scheduler:bili_browse")
                self.assertIsNotNone(loaded)
                assert loaded is not None
                self.assertEqual(loaded.payload["bili_next_browse_interval_sec"], 1800)
                self.assertEqual(loaded.updated_at, 1_767_000_200)
                self.assertTrue(reopened.scheduler_state.delete_state("cognitive:buffer_meta"))
                self.assertIsNone(reopened.scheduler_state.get_state("cognitive:buffer_meta"))
            finally:
                reopened.close()

    def test_state_key_namespace_charset_and_length_validation(self) -> None:
        with make_test_env() as env:
            repo = env.store.scheduler_state
            invalid_keys = (
                "",
                "proactive",
                "other:proactive",
                "scheduler:",
                "cognitive:",
                "scheduler::proactive",
                "scheduler:proactive:",
                "scheduler:proactive\n",
                "scheduler:pro active",
                "scheduler:中文",
                "scheduler:" + ("a" * MAX_STATE_KEY_CHARS),
                "scheduler:api_key",
                "scheduler:monotonic_clock",
            )
            for bad_key in invalid_keys:
                with self.subTest(bad_key=bad_key):
                    with self.assertRaises(ValueError):
                        repo.save_state(bad_key, {"last_run_ts": 1})

            exact_max_key = "scheduler:" + ("a" * (MAX_STATE_KEY_CHARS - len("scheduler:")))
            saved = repo.save_state(exact_max_key, {"ok": True}, now_ts=10)
            self.assertEqual(saved.state_key, exact_max_key)

    def test_payload_size_cap_sensitive_keys_and_monotonic_rejection(self) -> None:
        with make_test_env() as env:
            repo = env.store.scheduler_state

            # 非 JSON 对象一律拒收
            bad_payloads: tuple[Any, ...] = (["a"], "text", 123, None)
            for bad_payload in bad_payloads:
                with self.subTest(bad_payload=bad_payload):
                    with self.assertRaises(TypeError):
                        repo.save_state("scheduler:proactive", bad_payload)

            # UTF-8 8192 字节硬上限（含多字节字符按字节计）
            wrapper_overhead = len(b'{"v":""}')
            exact_ascii = {"v": "x" * (MAX_PAYLOAD_JSON_BYTES - wrapper_overhead)}
            repo.save_state("scheduler:proactive", exact_ascii, now_ts=1)

            over_ascii = {"v": "x" * (MAX_PAYLOAD_JSON_BYTES - wrapper_overhead + 1)}
            with self.assertRaisesRegex(ValueError, "UTF-8 体积超限"):
                repo.save_state("scheduler:proactive", over_ascii, now_ts=2)

            # 3000 个汉字 = 9000 UTF-8 字节（字符数 < 8192 但字节数超限）
            with self.assertRaisesRegex(ValueError, "UTF-8 体积超限"):
                repo.save_state("scheduler:proactive", {"v": "暮" * 3000}, now_ts=3)

            # NaN / Infinity 拒收
            with self.assertRaises(ValueError):
                repo.save_state("scheduler:proactive", {"ratio": float("nan")}, now_ts=4)
            with self.assertRaises(ValueError):
                repo.save_state("scheduler:proactive", {"ratio": float("inf")}, now_ts=4)

            # 禁止敏感字段、身份/正文字段、monotonic 绝对值字段（含嵌套）
            forbidden_keys = (
                "cookie",
                "sessdata",
                "bili_jct",
                "api_key",
                "refresh_token",
                "password",
                "secret",
                "token",
                "prompt",
                "message",
                "content",
                "nickname",
                "user_id",
                "qq",
                "group_id",
                "uid",
                "last_run_monotonic",
                "monotonic_ts",
            )
            for key in forbidden_keys:
                with self.subTest(forbidden_key=key):
                    with self.assertRaises(ValueError):
                        repo.save_state("scheduler:proactive", {key: 1})
                    with self.assertRaises(ValueError):
                        repo.save_state("scheduler:proactive", {"nested": {key: "val"}})

            # 值中混入凭证键值同样拒收
            with self.assertRaises(ValueError):
                repo.save_state("scheduler:proactive", {"note": "SESSDATA=fake_val_123"})
            with self.assertRaises(ValueError):
                repo.save_state("scheduler:proactive", {"note": "api_key=fake_key_123"})

    def test_concurrent_distinct_key_updates_do_not_overwrite_each_other(self) -> None:
        with make_test_env() as env:
            repo = env.store.scheduler_state
            keys = [f"scheduler:worker_{idx}" for idx in range(6)]
            barrier = threading.Barrier(len(keys))

            def _writer(idx: int) -> None:
                key = keys[idx]
                barrier.wait()
                for step in range(1, 21):
                    repo.save_state(
                        key,
                        {"worker": idx, "seq": step, "last_ts": 1_767_000_000 + step},
                        now_ts=1_767_000_000 + step,
                    )

            with ThreadPoolExecutor(max_workers=len(keys)) as pool:
                futures = [pool.submit(_writer, i) for i in range(len(keys))]
                for fut in futures:
                    fut.result()

            self.assertEqual(repo.list_keys("scheduler:"), sorted(keys))
            for idx, key in enumerate(keys):
                rec = repo.get_state(key)
                self.assertIsNotNone(rec)
                assert rec is not None
                self.assertEqual(rec.payload["worker"], idx)
                self.assertEqual(rec.payload["seq"], 20)


class TestTokenBudgetStore(unittest.TestCase):
    def test_priority_math_reserve_settle_release_and_rollover(self) -> None:
        with make_test_env() as env:
            repo = env.store.token_budget
            self.assertIsInstance(repo, TokenBudgetRepository)
            day1 = "2026-12-30"
            day2 = "2026-12-31"

            self.assertIsNone(repo.get_daily_usage(day1))
            self.assertEqual(repo.get_daily_usage_or_default(day1).committed_tokens, 0)

            # daily_limit=1000, owner_reserve=300 -> background/group 可用上限 700, owner_dm 上限 1000
            r_bg = repo.reserve(
                claim_id="claim_bg_1",
                local_date=day1,
                priority=TokenBudgetPriority.BACKGROUND,
                task_type="daily_reflection",
                reserved_tokens=500,
                daily_limit=1000,
                owner_reserve=300,
                now_ts=1_767_000_100,
            )
            self.assertTrue(r_bg.allowed)
            self.assertEqual(r_bg.reason, "allowed")
            self.assertFalse(r_bg.idempotent)
            self.assertEqual(r_bg.remaining_tokens, 200)
            self.assertEqual(r_bg.daily_usage.reserved_tokens, 500)

            # 再请求 250 的 background 与 group 均会侵占 owner_reserve -> 被拒且不写 claim
            r_bg_blocked = repo.reserve(
                claim_id="claim_bg_2",
                local_date=day1,
                priority="background",
                task_type="interest_decay",
                reserved_tokens=250,
                daily_limit=1000,
                owner_reserve=300,
                now_ts=1_767_000_105,
            )
            self.assertFalse(r_bg_blocked.allowed)
            self.assertEqual(r_bg_blocked.reason, "budget_blocked_background")
            self.assertIsNone(r_bg_blocked.claim)
            self.assertIsNone(repo.get_claim("claim_bg_2"))

            r_grp_blocked = repo.reserve(
                claim_id="claim_grp_1",
                local_date=day1,
                priority="group",
                task_type="group_chat",
                reserved_tokens=250,
                daily_limit=1000,
                owner_reserve=300,
                now_ts=1_767_000_110,
            )
            self.assertFalse(r_grp_blocked.allowed)
            self.assertEqual(r_grp_blocked.reason, "budget_blocked_group")

            # owner_dm 可消耗保留额直至 daily_limit
            r_dm = repo.reserve(
                claim_id="claim_dm_1",
                local_date=day1,
                priority="owner_dm",
                task_type="owner_reply",
                reserved_tokens=500,
                daily_limit=1000,
                owner_reserve=300,
                now_ts=1_767_000_120,
            )
            self.assertTrue(r_dm.allowed)
            self.assertEqual(r_dm.remaining_tokens, 0)
            self.assertEqual(r_dm.daily_usage.reserved_tokens, 1000)

            r_dm_exhausted = repo.reserve(
                claim_id="claim_dm_2",
                local_date=day1,
                priority="owner_dm",
                task_type="owner_reply",
                reserved_tokens=1,
                daily_limit=1000,
                owner_reserve=300,
                now_ts=1_767_000_125,
            )
            self.assertFalse(r_dm_exhausted.allowed)
            self.assertEqual(r_dm_exhausted.reason, "budget_exhausted")

            # settle 结算：实际使用 320，归还 500 预留
            settled = repo.settle("claim_bg_1", 320, now_ts=1_767_000_130)
            self.assertEqual(settled.status, TokenBudgetClaimStatus.SETTLED)
            self.assertEqual(settled.actual_tokens, 320)
            # 相同 actual_tokens 重复 settle 幂等，不重复累加 used_tokens
            settled_again = repo.settle("claim_bg_1", 320, now_ts=1_767_000_131)
            self.assertEqual(settled_again, settled)
            with self.assertRaises(ValueError):
                repo.settle("claim_bg_1", 400, now_ts=1_767_000_132)
            with self.assertRaises(ValueError):
                repo.release("claim_bg_1", now_ts=1_767_000_133)

            # release 释放：归还 500 预留且不增加 used_tokens
            released = repo.release("claim_dm_1", now_ts=1_767_000_140)
            self.assertEqual(released.status, TokenBudgetClaimStatus.RELEASED)
            self.assertEqual(repo.release("claim_dm_1", now_ts=1_767_000_141), released)
            with self.assertRaises(ValueError):
                repo.settle("claim_dm_1", 10, now_ts=1_767_000_142)

            usage_day1 = repo.get_daily_usage(day1)
            self.assertIsNotNone(usage_day1)
            assert usage_day1 is not None
            self.assertEqual(usage_day1.used_tokens, 320)
            self.assertEqual(usage_day1.reserved_tokens, 0)

            # 跨本地零点惰性建新日计数，互不影响旧日
            r_day2 = repo.reserve(
                claim_id="claim_day2_1",
                local_date=day2,
                priority="group",
                task_type="group_chat",
                reserved_tokens=700,
                daily_limit=1000,
                owner_reserve=300,
                now_ts=1_767_086_400,
            )
            self.assertTrue(r_day2.allowed)
            self.assertEqual(r_day2.daily_usage.used_tokens, 0)
            self.assertEqual(r_day2.daily_usage.reserved_tokens, 700)
            day1_after = repo.get_daily_usage(day1)
            assert day1_after is not None
            self.assertEqual(day1_after.used_tokens, 320)

    def test_idempotent_claim_id_and_conflict_handling(self) -> None:
        with make_test_env() as env:
            repo = env.store.token_budget
            day = "2026-12-31"

            first = repo.reserve(
                claim_id="idem_claim.001",
                local_date=day,
                priority="group",
                task_type="chat_reply",
                reserved_tokens=400,
                daily_limit=1000,
                owner_reserve=200,
                now_ts=100,
            )
            self.assertTrue(first.allowed)
            self.assertFalse(first.idempotent)

            # 重复相同 claim_id 与参数 -> 幂等放行，不重复扣减 reserved_tokens
            replay = repo.reserve(
                claim_id="idem_claim.001",
                local_date=day,
                priority="group",
                task_type="chat_reply",
                reserved_tokens=400,
                daily_limit=1000,
                owner_reserve=200,
                now_ts=101,
            )
            self.assertTrue(replay.allowed)
            self.assertTrue(replay.idempotent)
            self.assertEqual(replay.reason, "idempotent_replay")
            self.assertEqual(replay.daily_usage.reserved_tokens, 400)

            # 同 claim_id 不同预留量 -> claim_conflict，不扣减
            conflict = repo.reserve(
                claim_id="idem_claim.001",
                local_date=day,
                priority="group",
                task_type="chat_reply",
                reserved_tokens=500,
                daily_limit=1000,
                owner_reserve=200,
                now_ts=102,
            )
            self.assertFalse(conflict.allowed)
            self.assertTrue(conflict.idempotent)
            self.assertEqual(conflict.reason, "claim_conflict")
            self.assertEqual(conflict.daily_usage.reserved_tokens, 400)

            # 结算后重放同一 claim_id -> claim_already_finalized
            repo.settle("idem_claim.001", 250, now_ts=110)
            after_settle = repo.reserve(
                claim_id="idem_claim.001",
                local_date=day,
                priority="group",
                task_type="chat_reply",
                reserved_tokens=400,
                daily_limit=1000,
                owner_reserve=200,
                now_ts=111,
            )
            self.assertFalse(after_settle.allowed)
            self.assertTrue(after_settle.idempotent)
            self.assertEqual(after_settle.reason, "claim_already_finalized")

    def test_recover_stale_claims_across_dates_and_restart(self) -> None:
        with make_test_env() as env:
            repo = env.store.token_budget
            repo.reserve(
                claim_id="stale_d1_a",
                local_date="2026-12-30",
                priority="group",
                task_type="chat_reply",
                reserved_tokens=300,
                daily_limit=2000,
                owner_reserve=200,
                now_ts=10,
            )
            repo.reserve(
                claim_id="settled_d1",
                local_date="2026-12-30",
                priority="group",
                task_type="chat_reply",
                reserved_tokens=200,
                daily_limit=2000,
                owner_reserve=200,
                now_ts=11,
            )
            repo.settle("settled_d1", 150, now_ts=12)
            repo.reserve(
                claim_id="stale_d2_b",
                local_date="2026-12-31",
                priority="owner_dm",
                task_type="owner_reply",
                reserved_tokens=450,
                daily_limit=2000,
                owner_reserve=200,
                now_ts=20,
            )

            # 模拟进程重启后恢复遗留 reserved claims
            reopened = MemoryStore(env.root / "memory.db")
            try:
                recovered = reopened.token_budget.recover_stale_claims(now_ts=100)
                self.assertEqual(recovered, 2)
                # 重复调用幂等返回 0
                self.assertEqual(reopened.token_budget.recover_stale_claims(now_ts=101), 0)

                c1 = reopened.token_budget.get_claim("stale_d1_a")
                c2 = reopened.token_budget.get_claim("stale_d2_b")
                c_settled = reopened.token_budget.get_claim("settled_d1")
                assert c1 is not None and c2 is not None and c_settled is not None
                self.assertEqual(c1.status, TokenBudgetClaimStatus.ABORTED)
                self.assertEqual(c2.status, TokenBudgetClaimStatus.ABORTED)
                self.assertEqual(c_settled.status, TokenBudgetClaimStatus.SETTLED)

                d1 = reopened.token_budget.get_daily_usage("2026-12-30")
                d2 = reopened.token_budget.get_daily_usage("2026-12-31")
                assert d1 is not None and d2 is not None
                self.assertEqual(d1.used_tokens, 150)
                self.assertEqual(d1.reserved_tokens, 0)
                self.assertEqual(d2.used_tokens, 0)
                self.assertEqual(d2.reserved_tokens, 0)

                # aborted claim 不可再 settle 或 release
                with self.assertRaises(ValueError):
                    reopened.token_budget.settle("stale_d1_a", 50, now_ts=102)
                with self.assertRaises(ValueError):
                    reopened.token_budget.release("stale_d1_a", now_ts=103)
            finally:
                reopened.close()

    def test_input_validation_and_missing_claim_errors(self) -> None:
        with make_test_env() as env:
            repo = env.store.token_budget

            for bad_date in ("", "2026/12/31", "2026-02-30", "2026-12-31\n"):
                with self.subTest(bad_date=bad_date):
                    with self.assertRaises(ValueError):
                        repo.get_daily_usage(bad_date)

            for bad_claim_id in (
                "",
                "has space",
                "line\nbreak",
                "a" * (MAX_CLAIM_ID_CHARS + 1),
                "api_key=secret123",
                "claim_sessdata_1",
                "claim_cookie_val",
                "用户说了一段聊天正文",
            ):
                with self.subTest(bad_claim_id=bad_claim_id):
                    with self.assertRaises(ValueError):
                        repo.reserve(
                            claim_id=bad_claim_id,
                            local_date="2026-12-31",
                            priority="group",
                            task_type="chat_reply",
                            reserved_tokens=10,
                            daily_limit=100,
                        )

            for bad_task_type in (
                "",
                "chat reply",
                "chat\nreply",
                "t" * (MAX_TASK_TYPE_CHARS + 1),
                "refresh_token_job",
            ):
                with self.subTest(bad_task_type=bad_task_type):
                    with self.assertRaises(ValueError):
                        repo.reserve(
                            claim_id="valid_claim_1",
                            local_date="2026-12-31",
                            priority="group",
                            task_type=bad_task_type,
                            reserved_tokens=10,
                            daily_limit=100,
                        )

            with self.assertRaises(ValueError):
                repo.reserve(
                    claim_id="valid_claim_1",
                    local_date="2026-12-31",
                    priority="vip",
                    task_type="chat_reply",
                    reserved_tokens=10,
                    daily_limit=100,
                )
            with self.assertRaises(ValueError):
                repo.reserve(
                    claim_id="valid_claim_1",
                    local_date="2026-12-31",
                    priority="group",
                    task_type="chat_reply",
                    reserved_tokens=10,
                    daily_limit=100,
                    owner_reserve=200,
                )
            bad_bool_tokens: Any = True
            with self.assertRaises(TypeError):
                repo.reserve(
                    claim_id="valid_claim_1",
                    local_date="2026-12-31",
                    priority="group",
                    task_type="chat_reply",
                    reserved_tokens=bad_bool_tokens,
                    daily_limit=100,
                )
            with self.assertRaises(LookupError):
                repo.settle("nonexistent_claim", 10)
            with self.assertRaises(LookupError):
                repo.release("nonexistent_claim")

    def test_settle_overage_records_full_actual_usage_and_reduces_remaining_budget(self) -> None:
        with make_test_env() as env:
            repo = env.store.token_budget
            day = "2026-12-31"

            # 预留 300，但模型后验实际消耗 850（超出预留与非主人配额上限 700）
            reserved = repo.reserve(
                claim_id="overage_claim_1",
                local_date=day,
                priority="group",
                task_type="chat_reply",
                reserved_tokens=300,
                daily_limit=1000,
                owner_reserve=300,
                now_ts=100,
            )
            self.assertTrue(reserved.allowed)

            settled = repo.settle("overage_claim_1", 850, now_ts=110)
            self.assertEqual(settled.status, TokenBudgetClaimStatus.SETTLED)
            self.assertEqual(settled.actual_tokens, 850)

            usage = repo.get_daily_usage(day)
            assert usage is not None
            self.assertEqual(usage.used_tokens, 850)
            self.assertEqual(usage.reserved_tokens, 0)

            # 非主人上限 700 已被真实用量 850 超出 -> 后续 group 预留被拒且 remaining_tokens 钳制为 0
            blocked_grp = repo.reserve(
                claim_id="overage_grp_next",
                local_date=day,
                priority="group",
                task_type="chat_reply",
                reserved_tokens=1,
                daily_limit=1000,
                owner_reserve=300,
                now_ts=120,
            )
            self.assertFalse(blocked_grp.allowed)
            self.assertEqual(blocked_grp.reason, "budget_blocked_group")
            self.assertEqual(blocked_grp.remaining_tokens, 0)

            # 主人私聊剩余 1000 - 850 = 150：请求 200 被拒，请求 150 放行
            blocked_dm = repo.reserve(
                claim_id="overage_dm_too_big",
                local_date=day,
                priority="owner_dm",
                task_type="owner_reply",
                reserved_tokens=200,
                daily_limit=1000,
                owner_reserve=300,
                now_ts=125,
            )
            self.assertFalse(blocked_dm.allowed)
            self.assertEqual(blocked_dm.reason, "budget_exhausted")
            self.assertEqual(blocked_dm.remaining_tokens, 150)

            ok_dm = repo.reserve(
                claim_id="overage_dm_exact",
                local_date=day,
                priority="owner_dm",
                task_type="owner_reply",
                reserved_tokens=150,
                daily_limit=1000,
                owner_reserve=300,
                now_ts=130,
            )
            self.assertTrue(ok_dm.allowed)
            self.assertEqual(ok_dm.remaining_tokens, 0)

    def test_recover_stale_claims_older_than_ts_preserves_inflight_claims(self) -> None:
        with make_test_env() as env:
            repo = env.store.token_budget
            day = "2026-12-31"
            repo.reserve(
                claim_id="old_claim_1",
                local_date=day,
                priority="group",
                task_type="chat_reply",
                reserved_tokens=200,
                daily_limit=2000,
                owner_reserve=200,
                now_ts=100,
            )
            repo.reserve(
                claim_id="boundary_claim_2",
                local_date=day,
                priority="group",
                task_type="chat_reply",
                reserved_tokens=150,
                daily_limit=2000,
                owner_reserve=200,
                now_ts=200,
            )
            repo.reserve(
                claim_id="inflight_claim_3",
                local_date=day,
                priority="owner_dm",
                task_type="owner_reply",
                reserved_tokens=300,
                daily_limit=2000,
                owner_reserve=200,
                now_ts=250,
            )

            recovered = repo.recover_stale_claims(older_than_ts=200, now_ts=500)
            self.assertEqual(recovered, 2)

            c1 = repo.get_claim("old_claim_1")
            c2 = repo.get_claim("boundary_claim_2")
            c3 = repo.get_claim("inflight_claim_3")
            assert c1 is not None and c2 is not None and c3 is not None
            self.assertEqual(c1.status, TokenBudgetClaimStatus.ABORTED)
            self.assertEqual(c2.status, TokenBudgetClaimStatus.ABORTED)
            self.assertEqual(c3.status, TokenBudgetClaimStatus.RESERVED)

            usage = repo.get_daily_usage(day)
            assert usage is not None
            self.assertEqual(usage.reserved_tokens, 300)
            self.assertEqual(usage.used_tokens, 0)

            # 在途 claim 仍可正常结算
            repo.settle("inflight_claim_3", 280, now_ts=510)
            usage_after = repo.get_daily_usage(day)
            assert usage_after is not None
            self.assertEqual(usage_after.used_tokens, 280)
            self.assertEqual(usage_after.reserved_tokens, 0)

            # 非法 older_than_ts 拒收
            with self.assertRaises(ValueError):
                repo.recover_stale_claims(older_than_ts=-1)
            bad_bool_cutoff: Any = True
            with self.assertRaises(TypeError):
                repo.recover_stale_claims(older_than_ts=bad_bool_cutoff)

    def test_concurrent_reserves_never_overshoot_daily_limit(self) -> None:
        with make_test_env() as env:
            repo = env.store.token_budget
            day = "2026-12-31"
            workers = 12
            barrier = threading.Barrier(workers)

            def _try_reserve(idx: int) -> bool:
                barrier.wait()
                res = repo.reserve(
                    claim_id=f"conc_claim_{idx}",
                    local_date=day,
                    priority="owner_dm",
                    task_type="owner_reply",
                    reserved_tokens=100,
                    daily_limit=500,
                    owner_reserve=100,
                    now_ts=1_767_000_000 + idx,
                )
                return res.allowed

            with ThreadPoolExecutor(max_workers=workers) as pool:
                outcomes = list(pool.map(_try_reserve, range(workers)))

            self.assertEqual(sum(outcomes), 5)
            usage = repo.get_daily_usage(day)
            assert usage is not None
            self.assertEqual(usage.reserved_tokens, 500)
            self.assertEqual(len(repo.list_claims(local_date=day, status="reserved")), 5)


if __name__ == "__main__":
    unittest.main()
