"""独立本地 Token 预算领域模型（TokenBudget）单元测试。"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

import tests  # noqa: F401
from core.config_values import TokenBudgetConfig
from core.memory import TokenBudgetClaimStatus
from core.token_budget import (
    BudgetPriority,
    BudgetRequest,
    BudgetUsage,
    TokenBudget,
    TokenBudgetExceeded,
)
from tests.support import make_test_env


class TestTokenBudgetUnit(unittest.TestCase):
    def test_priority_degradation_background_group_owner_dm(self) -> None:
        tz_bj = timezone(timedelta(hours=8))
        now = datetime(2026, 12, 31, 14, 0, 0, tzinfo=tz_bj)
        cfg = TokenBudgetConfig(
            daily_limit=1000,
            owner_reserve=300,
            input_reserve=100,
            max_call_reservation=500,
            config_valid=True,
        )
        with make_test_env() as env:
            budget = TokenBudget(env.store.token_budget, cfg, clock=lambda: now)

            # 1) 初始消耗 500（剩余总额 500，非主人可用上限 700 - 500 = 200）
            seed = budget.reserve(
                BudgetRequest(
                    claim_id="seed.call.1",
                    task_type="chat",
                    priority=BudgetPriority.GROUP,
                    is_owner_dm=False,
                    reserved_tokens=500,
                )
            )
            self.assertTrue(seed.allowed)
            budget.settle(seed.claim_id, BudgetUsage(input_tokens=300, output_tokens=200))

            # 2) 重型后台任务预留 250 > 非主人可用 200 -> 后台先停
            bg_decision = budget.reserve(
                BudgetRequest(
                    claim_id="bg.reflection.1",
                    task_type="reflection",
                    priority=BudgetPriority.BACKGROUND,
                    is_owner_dm=False,
                    reserved_tokens=250,
                )
            )
            self.assertFalse(bg_decision.allowed)
            self.assertEqual(bg_decision.reason, "budget_blocked_background")
            self.assertEqual(bg_decision.remaining_tokens, 200)

            # 3) 轻量群聊预留 200 <= 非主人可用 200 -> 仍可放行并消耗完非主人额度
            grp_ok = budget.reserve(
                BudgetRequest(
                    claim_id="grp.chat.1",
                    task_type="chat",
                    priority=BudgetPriority.GROUP,
                    is_owner_dm=False,
                    reserved_tokens=200,
                )
            )
            self.assertTrue(grp_ok.allowed)
            budget.settle(grp_ok.claim_id, BudgetUsage(input_tokens=150, output_tokens=50))

            # 4) 后续群聊请求不可侵占 owner_reserve -> 群聊随后停
            grp_blocked = budget.reserve(
                BudgetRequest(
                    claim_id="grp.chat.2",
                    task_type="chat",
                    priority=BudgetPriority.GROUP,
                    is_owner_dm=False,
                    reserved_tokens=50,
                )
            )
            self.assertFalse(grp_blocked.allowed)
            self.assertEqual(grp_blocked.reason, "budget_blocked_group")
            self.assertEqual(grp_blocked.remaining_tokens, 0)

            # 5) 主人私聊可消耗 owner_reserve 直至硬上限 1000
            owner_ok = budget.reserve(
                BudgetRequest(
                    claim_id="owner.dm.1",
                    task_type="chat",
                    priority=BudgetPriority.OWNER_DM,
                    is_owner_dm=True,
                    reserved_tokens=300,
                )
            )
            self.assertTrue(owner_ok.allowed)
            self.assertEqual(owner_ok.remaining_tokens, 0)
            budget.settle(owner_ok.claim_id, BudgetUsage(input_tokens=200, output_tokens=100))

            # 6) 硬上限耗尽后主人私聊才停（budget_exhausted）
            owner_exhausted = budget.reserve(
                BudgetRequest(
                    claim_id="owner.dm.2",
                    task_type="chat",
                    priority=BudgetPriority.OWNER_DM,
                    is_owner_dm=True,
                    reserved_tokens=10,
                )
            )
            self.assertFalse(owner_exhausted.allowed)
            self.assertEqual(owner_exhausted.reason, "budget_exhausted")
            self.assertEqual(owner_exhausted.remaining_tokens, 0)

    def test_midnight_rollover_creates_fresh_local_day_bucket(self) -> None:
        tz_bj = timezone(timedelta(hours=8))
        clock_box = [datetime(2026, 12, 31, 23, 59, 50, tzinfo=tz_bj)]
        cfg = TokenBudgetConfig(
            daily_limit=500,
            owner_reserve=100,
            input_reserve=100,
            max_call_reservation=400,
        )
        with make_test_env() as env:
            budget = TokenBudget(env.store.token_budget, cfg, clock=lambda: clock_box[0])

            first = budget.reserve(
                BudgetRequest(
                    claim_id="day1.call.1",
                    task_type="chat",
                    priority=BudgetPriority.OWNER_DM,
                    is_owner_dm=True,
                    reserved_tokens=500,
                )
            )
            self.assertTrue(first.allowed)
            self.assertEqual(first.local_date, "2026-12-31")
            budget.settle(first.claim_id, BudgetUsage(input_tokens=400, output_tokens=100))

            blocked_day1 = budget.reserve(
                BudgetRequest(
                    claim_id="day1.call.2",
                    task_type="chat",
                    priority=BudgetPriority.OWNER_DM,
                    is_owner_dm=True,
                    reserved_tokens=10,
                )
            )
            self.assertFalse(blocked_day1.allowed)
            self.assertEqual(blocked_day1.reason, "budget_exhausted")

            # 跨过本地零点进入 2027-01-01，旧日消耗不影响新日预算
            clock_box[0] = datetime(2027, 1, 1, 0, 0, 5, tzinfo=tz_bj)
            next_day = budget.reserve(
                BudgetRequest(
                    claim_id="day2.call.1",
                    task_type="chat",
                    priority=BudgetPriority.GROUP,
                    is_owner_dm=False,
                    reserved_tokens=300,
                )
            )
            self.assertTrue(next_day.allowed)
            self.assertEqual(next_day.local_date, "2027-01-01")
            self.assertEqual(next_day.remaining_tokens, 100)

            day1_usage = budget.get_daily_usage("2026-12-31")
            day2_usage = budget.get_daily_usage("2027-01-01")
            assert day1_usage is not None and day2_usage is not None
            self.assertEqual(day1_usage.used_tokens, 500)
            self.assertEqual(day2_usage.reserved_tokens, 300)
            self.assertEqual(day2_usage.used_tokens, 0)

    def test_claim_idempotency_conflict_and_cached_tokens_not_double_counted(self) -> None:
        cfg = TokenBudgetConfig(
            daily_limit=1000,
            owner_reserve=200,
            input_reserve=100,
            max_call_reservation=500,
        )
        with make_test_env() as env:
            budget = TokenBudget(env.store.token_budget, cfg)
            req = BudgetRequest(
                claim_id="idem.claim.1",
                task_type="chat",
                priority=BudgetPriority.GROUP,
                is_owner_dm=False,
                reserved_tokens=300,
            )
            d1 = budget.reserve(req)
            d2 = budget.reserve(req)
            self.assertTrue(d1.allowed)
            self.assertTrue(d2.allowed)
            self.assertTrue(d2.idempotent)

            daily = budget.get_daily_usage()
            assert daily is not None
            self.assertEqual(daily.reserved_tokens, 300)

            # 同 claim_id 但参数冲突 -> fail-closed budget_unavailable
            conflict = budget.reserve(
                BudgetRequest(
                    claim_id="idem.claim.1",
                    task_type="summary",
                    priority=BudgetPriority.GROUP,
                    is_owner_dm=False,
                    reserved_tokens=300,
                )
            )
            self.assertFalse(conflict.allowed)
            self.assertEqual(conflict.reason, "budget_unavailable")

            # 结算：input(120) + output(80) = 200，cached(90) 严禁重复相加
            usage = BudgetUsage(input_tokens=120, output_tokens=80, cached_tokens=90)
            self.assertEqual(usage.billable_tokens, 200)
            settled = budget.settle(req.claim_id, usage)
            self.assertEqual(settled.settled_tokens, 200)
            self.assertFalse(settled.usage_missing)

            daily_after = budget.get_daily_usage()
            assert daily_after is not None
            self.assertEqual(daily_after.used_tokens, 200)
            self.assertEqual(daily_after.reserved_tokens, 0)

            # 已终态 claim 再次预留 -> fail-closed budget_unavailable
            replay_after_settle = budget.reserve(req)
            self.assertFalse(replay_after_settle.allowed)
            self.assertEqual(replay_after_settle.reason, "budget_unavailable")

    def test_missing_usage_settles_at_reserved_ceiling_and_release_recovers_reservation(
        self,
    ) -> None:
        cfg = TokenBudgetConfig(
            daily_limit=1000,
            owner_reserve=200,
            input_reserve=100,
            max_call_reservation=500,
        )
        with make_test_env() as env:
            budget = TokenBudget(env.store.token_budget, cfg)

            # 1) 缺失 usage 时按预留上限结算并记录 usage_missing
            dec_missing = budget.reserve(
                BudgetRequest(
                    claim_id="missing.usage.1",
                    task_type="summary",
                    priority=BudgetPriority.GROUP,
                    is_owner_dm=False,
                    reserved_tokens=260,
                )
            )
            self.assertTrue(dec_missing.allowed)
            settlement = budget.settle(dec_missing.claim_id, BudgetUsage(usage_missing=True))
            self.assertTrue(settlement.usage_missing)
            self.assertEqual(settlement.settled_tokens, 260)
            self.assertEqual(budget.usage_missing_count, 1)

            # 2) 失败调用释放预留且不增加 used_tokens
            dec_fail = budget.reserve(
                BudgetRequest(
                    claim_id="failed.call.1",
                    task_type="reflection",
                    priority=BudgetPriority.BACKGROUND,
                    is_owner_dm=False,
                    reserved_tokens=200,
                )
            )
            self.assertTrue(dec_fail.allowed)
            self.assertTrue(budget.release(dec_fail.claim_id))
            daily = budget.get_daily_usage()
            assert daily is not None
            self.assertEqual(daily.used_tokens, 260)
            self.assertEqual(daily.reserved_tokens, 0)

            # 3) 启动恢复遗留 reserved claim -> aborted
            dec_stale = budget.reserve(
                BudgetRequest(
                    claim_id="stale.crash.1",
                    task_type="chat",
                    priority=BudgetPriority.GROUP,
                    is_owner_dm=False,
                    reserved_tokens=150,
                )
            )
            self.assertTrue(dec_stale.allowed)
            recovered = budget.recover_stale_claims()
            self.assertEqual(recovered, 1)
            claim = env.store.token_budget.get_claim("stale.crash.1")
            assert claim is not None
            self.assertEqual(claim.status, TokenBudgetClaimStatus.ABORTED)
            daily_recovered = budget.get_daily_usage()
            assert daily_recovered is not None
            self.assertEqual(daily_recovered.reserved_tokens, 0)

    def test_fail_closed_when_repo_missing_config_invalid_or_db_closed(self) -> None:
        valid_cfg = TokenBudgetConfig(
            daily_limit=1000,
            owner_reserve=200,
            input_reserve=100,
            max_call_reservation=500,
        )
        # 1) repo=None -> 所有优先级一律 budget_unavailable
        no_repo_budget = TokenBudget(None, valid_cfg)
        for prio in (BudgetPriority.BACKGROUND, BudgetPriority.GROUP, BudgetPriority.OWNER_DM):
            dec = no_repo_budget.reserve(
                BudgetRequest(
                    claim_id=f"norepo.{prio.value}",
                    task_type="chat",
                    priority=prio,
                    is_owner_dm=(prio is BudgetPriority.OWNER_DM),
                    reserved_tokens=10,
                )
            )
            self.assertFalse(dec.allowed)
            self.assertEqual(dec.reason, "budget_unavailable")
            exc = TokenBudgetExceeded(dec)
            self.assertTrue(exc.is_unavailable)

        # 2) 配置非法（daily_limit < owner_reserve 或 config_valid=False）-> fail-closed
        invalid_cfg = TokenBudgetConfig(
            daily_limit=100,
            owner_reserve=200,
            input_reserve=50,
            max_call_reservation=100,
            config_valid=False,
        )
        with make_test_env() as env:
            bad_cfg_budget = TokenBudget(env.store.token_budget, invalid_cfg)
            dec_owner = bad_cfg_budget.reserve(
                BudgetRequest(
                    claim_id="badcfg.owner",
                    task_type="chat",
                    priority=BudgetPriority.OWNER_DM,
                    is_owner_dm=True,
                    reserved_tokens=10,
                )
            )
            self.assertFalse(dec_owner.allowed)
            self.assertEqual(dec_owner.reason, "budget_unavailable")

            # 3) 数据库连接异常（已关闭）-> fail-closed budget_unavailable
            budget = TokenBudget(env.store.token_budget, valid_cfg)
            env.store.close()
            dec_closed = budget.reserve(
                BudgetRequest(
                    claim_id="closed.owner",
                    task_type="chat",
                    priority=BudgetPriority.OWNER_DM,
                    is_owner_dm=True,
                    reserved_tokens=10,
                )
            )
            self.assertFalse(dec_closed.allowed)
            self.assertEqual(dec_closed.reason, "budget_unavailable")

            with self.assertRaises(TokenBudgetExceeded) as settle_ctx:
                budget.settle("closed.owner", BudgetUsage(input_tokens=10, output_tokens=5))
            self.assertEqual(settle_ctx.exception.reason, "budget_unavailable")


if __name__ == "__main__":
    unittest.main()
