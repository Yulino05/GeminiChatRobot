"""独立本地 Token 预算领域模型（TokenBudget）单元测试。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import tests  # noqa: F401
from core.config import Settings
from core.config_values import TokenBudgetConfig
from core.llm import ModelGateway
from core.llm_error_reporter import LLMErrorReporter
from core.llm_providers import (
    EmbeddingResponse,
    LLMRequest,
    LLMResponse,
    ModelSlot,
    ProviderCapabilities,
    ProviderCapability,
    ProviderError,
    ProviderRouter,
)
from core.memory import MemoryStore, TokenBudgetClaimStatus
from core.token_budget import (
    BudgetPriority,
    BudgetRequest,
    BudgetUsage,
    TokenBudget,
    TokenBudgetExceeded,
)
from core.token_ledger import TokenLedger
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

    def test_can_afford_readonly_precheck_without_writing_claims(self) -> None:
        cfg = TokenBudgetConfig(
            daily_limit=1000,
            owner_reserve=200,
            input_reserve=100,
            max_call_reservation=500,
        )
        with make_test_env() as env:
            budget = TokenBudget(env.store.token_budget, cfg)
            ok = budget.can_afford(priority=BudgetPriority.BACKGROUND, max_output_tokens=200)
            self.assertTrue(ok.allowed)
            self.assertEqual(ok.reason, "ok")
            self.assertEqual(ok.remaining_tokens, 800)
            self.assertEqual(ok.reserved_tokens, 300)
            # 纯只读预检不得写入任何 daily 行或 claim
            self.assertIsNone(budget.get_daily_usage())
            self.assertEqual(env.store.token_budget.list_claims(), [])

            # 消耗 700 后，background/group 剩余 100，不足 300 预留，owner_dm 仍可放行
            dec = budget.reserve(
                BudgetRequest(
                    claim_id="precheck.consume.1",
                    task_type="chat",
                    priority=BudgetPriority.GROUP,
                    is_owner_dm=False,
                    reserved_tokens=700,
                )
            )
            self.assertTrue(dec.allowed)
            budget.settle(dec.claim_id, BudgetUsage(input_tokens=600, output_tokens=100))

            bg_check = budget.can_afford(priority=BudgetPriority.BACKGROUND, max_output_tokens=200)
            self.assertFalse(bg_check.allowed)
            self.assertEqual(bg_check.reason, "budget_blocked_background")
            self.assertEqual(bg_check.remaining_tokens, 100)

            grp_check = budget.can_afford(priority=BudgetPriority.GROUP, max_output_tokens=200)
            self.assertFalse(grp_check.allowed)
            self.assertEqual(grp_check.reason, "budget_blocked_group")

            owner_check = budget.can_afford(priority=BudgetPriority.OWNER_DM, max_output_tokens=200)
            self.assertTrue(owner_check.allowed)
            self.assertEqual(owner_check.remaining_tokens, 300)

            # 仍只有 1 条真实 claim
            self.assertEqual(len(env.store.token_budget.list_claims()), 1)

        # repo=None 时 fail-closed 返回 budget_unavailable
        no_repo = TokenBudget(None, cfg)
        unavail = no_repo.can_afford(priority=BudgetPriority.BACKGROUND, max_output_tokens=100)
        self.assertFalse(unavail.allowed)
        self.assertEqual(unavail.reason, "budget_unavailable")


class _BudgetStubProvider:
    def __init__(
        self,
        name: str,
        *,
        model: str,
        embed_model: str = "",
        gen_outcomes: list[Any] | None = None,
        embed_outcomes: list[Any] | None = None,
    ) -> None:
        self._name = name
        self._model = model
        self._embed_model = embed_model or f"{name}-embed"
        self._gen = list(gen_outcomes or [])
        self._emb = list(embed_outcomes or [])
        self._caps = ProviderCapabilities(
            supports_chat=True,
            supports_web_search=True,
            supports_vision=True,
            supports_structured_schema=True,
            supports_tools=True,
            supports_embeddings=True,
            supports_thinking=True,
            supports_prefix_cache=True,
        )

    @property
    def name(self) -> str:
        return self._name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._caps

    def resolve_model(
        self, slot: ModelSlot | str = ModelSlot.CHAT, *, explicit_model: str = ""
    ) -> str:
        if explicit_model:
            return explicit_model
        return self._embed_model if str(slot) == ModelSlot.EMBEDDING.value else self._model

    async def generate(self, request: LLMRequest) -> LLMResponse:
        del request
        outcome = self._gen.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def embed(
        self,
        texts: Any,
        *,
        model: str = "",
        output_dim: int = 768,
        task_type: str = "RETRIEVAL_DOCUMENT",
        model_slot: ModelSlot | str = ModelSlot.EMBEDDING,
    ) -> EmbeddingResponse:
        del texts, model, output_dim, task_type, model_slot
        outcome = self._emb.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def aclose(self) -> None:
        return None


class TestSingleClaimFailoverBudgetSemantics(unittest.IsolatedAsyncioTestCase):
    """验证单次逻辑请求严格单 claim 预算契约：主成、主败备成、全败三种路径。"""

    def _make_env(self, root: Path) -> tuple[Settings, MemoryStore, TokenLedger, Path]:
        env_path = root / ".env"
        env_path.write_text(
            "GEMINI_API_KEY=test-key\n"
            "TOKEN_BUDGET_DAILY_LIMIT=5000\n"
            "TOKEN_BUDGET_OWNER_RESERVE=500\n"
            "TOKEN_BUDGET_INPUT_RESERVE=200\n"
            "TOKEN_BUDGET_MAX_CALL_RESERVATION=1000\n",
            encoding="utf-8",
        )
        settings = Settings(env_path=env_path, logs_dir=root / "logs")
        store = MemoryStore(root / "budget.db")
        ledger_path = root / "ledger.jsonl"
        ledger = TokenLedger(path=ledger_path, enabled=True)
        return settings, store, ledger, ledger_path

    async def test_path1_primary_succeeds_single_claim_settled_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            settings, store, ledger, ledger_path = self._make_env(root)
            try:
                primary = _BudgetStubProvider(
                    "gemini",
                    model="gemini-chat",
                    gen_outcomes=[
                        LLMResponse(
                            text="主通道成功",
                            usage={
                                "prompt_token_count": 120,
                                "cached_content_token_count": 50,
                                "candidates_token_count": 30,
                            },
                            provider="gemini",
                            model="gemini-chat",
                        )
                    ],
                )
                fallback = _BudgetStubProvider("openai_compat", model="compat-chat")
                router = ProviderRouter(primary=primary, fallback=fallback)
                llm = ModelGateway(
                    settings,
                    token_ledger=ledger,
                    budget_store=store.token_budget,
                    router=router,
                )

                res = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="群友甲",
                    current_content="你好",
                )
                self.assertEqual(res.text, "主通道成功")

                claims = store.token_budget.list_claims()
                self.assertEqual(len(claims), 1)
                self.assertEqual(claims[0].status, TokenBudgetClaimStatus.SETTLED)
                self.assertEqual(claims[0].actual_tokens, 150)

                daily = llm.token_budget.get_daily_usage()
                assert daily is not None
                self.assertEqual(daily.used_tokens, 150)
                self.assertEqual(daily.reserved_tokens, 0)

                ledger_rows = [
                    json.loads(line)
                    for line in ledger_path.read_text(encoding="utf-8").splitlines()
                ]
                self.assertEqual(len(ledger_rows), 1)
                self.assertEqual(ledger_rows[0]["provider"], "gemini")
                self.assertTrue(ledger_rows[0]["ok"])
            finally:
                store.close()

    async def test_path2_primary_fails_fallback_succeeds_single_claim_and_two_ledger_rows(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            settings, store, ledger, ledger_path = self._make_env(root)
            try:
                reporter = LLMErrorReporter(logs_dir=root / "logs", is_notify_enabled=lambda: True)
                primary = _BudgetStubProvider(
                    "gemini",
                    model="gemini-chat",
                    gen_outcomes=[
                        ProviderError(
                            "server_error",
                            "primary 503",
                            provider="gemini",
                            model="gemini-chat",
                            capability=ProviderCapability.CHAT,
                        )
                    ],
                    embed_outcomes=[
                        ProviderError(
                            "timeout",
                            "primary embed timeout",
                            provider="gemini",
                            model="gemini-embed",
                            capability=ProviderCapability.EMBEDDING,
                        )
                    ],
                )
                fallback = _BudgetStubProvider(
                    "openai_compat",
                    model="compat-chat",
                    embed_model="compat-embed",
                    gen_outcomes=[
                        LLMResponse(
                            text="备用通道接管成功",
                            usage={
                                "prompt_token_count": 80,
                                "cached_content_token_count": 40,
                                "candidates_token_count": 20,
                            },
                            provider="openai_compat",
                            model="compat-chat",
                        )
                    ],
                    embed_outcomes=[
                        EmbeddingResponse(
                            vectors=((0.2, 0.8),),
                            usage={"prompt_token_count": 15},
                            provider="openai_compat",
                            model="compat-embed",
                        )
                    ],
                )
                router = ProviderRouter(primary=primary, fallback=fallback)
                llm = ModelGateway(
                    settings,
                    error_reporter=reporter,
                    token_ledger=ledger,
                    budget_store=store.token_budget,
                    router=router,
                )

                res = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="群友甲",
                    current_content="测试主败备成",
                )
                self.assertEqual(res.text, "备用通道接管成功")

                # 严格单 claim：只创建 1 条 claim、仅按备用最终实际用量 100 结算一次（零双扣）
                claims = store.token_budget.list_claims()
                self.assertEqual(len(claims), 1)
                self.assertEqual(claims[0].status, TokenBudgetClaimStatus.SETTLED)
                self.assertEqual(claims[0].actual_tokens, 100)
                daily = llm.token_budget.get_daily_usage()
                assert daily is not None
                self.assertEqual(daily.used_tokens, 100)
                self.assertEqual(daily.reserved_tokens, 0)

                # TokenLedger 忠实记录 2 条真实尝试（各自带真实 provider 与 model）
                ledger_rows = [
                    json.loads(line)
                    for line in ledger_path.read_text(encoding="utf-8").splitlines()
                ]
                self.assertEqual(len(ledger_rows), 2)
                self.assertEqual(
                    (ledger_rows[0]["provider"], ledger_rows[0]["model"], ledger_rows[0]["ok"]),
                    ("gemini", "gemini-chat", False),
                )
                self.assertEqual(
                    (ledger_rows[1]["provider"], ledger_rows[1]["model"], ledger_rows[1]["ok"]),
                    ("openai_compat", "compat-chat", True),
                )
                # 主败备成绝不触发主人报错告警
                self.assertEqual(reporter.total_errors, 0)

                # Embedding 同样满足单 claim + 双尝试记账
                vecs = await llm.embed_texts(["hi"], output_dim=2)
                self.assertEqual(vecs, [[0.2, 0.8]])
                claims_after_embed = store.token_budget.list_claims()
                self.assertEqual(len(claims_after_embed), 2)
                self.assertEqual(claims_after_embed[1].actual_tokens, 15)
                daily2 = llm.token_budget.get_daily_usage()
                assert daily2 is not None
                self.assertEqual(daily2.used_tokens, 115)
                self.assertEqual(daily2.reserved_tokens, 0)
            finally:
                store.close()

    async def test_path3_total_failure_releases_single_claim_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            settings, store, ledger, ledger_path = self._make_env(root)
            try:
                # 3a) 主备全部失败 -> 单 claim RELEASED，零幽灵预占，账本记两条失败尝试
                primary = _BudgetStubProvider(
                    "gemini",
                    model="gemini-chat",
                    gen_outcomes=[
                        ProviderError(
                            "server_error",
                            "primary 503",
                            provider="gemini",
                            model="gemini-chat",
                            capability=ProviderCapability.CHAT,
                        )
                    ],
                )
                fallback = _BudgetStubProvider(
                    "openai_compat",
                    model="compat-chat",
                    gen_outcomes=[
                        ProviderError(
                            "timeout",
                            "fallback timeout",
                            provider="openai_compat",
                            model="compat-chat",
                            capability=ProviderCapability.CHAT,
                        )
                    ],
                )
                router_dual = ProviderRouter(primary=primary, fallback=fallback)
                llm_dual = ModelGateway(
                    settings,
                    token_ledger=ledger,
                    budget_store=store.token_budget,
                    router=router_dual,
                )
                await llm_dual.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="群友甲",
                    current_content="全败测试",
                )

                # 3b) 无备用且主失败 -> 单 claim RELEASED，零幽灵预占，账本记一条失败尝试
                primary_only = _BudgetStubProvider(
                    "gemini",
                    model="gemini-chat",
                    gen_outcomes=[
                        ProviderError(
                            "rate_limit",
                            "primary 429",
                            provider="gemini",
                            model="gemini-chat",
                            capability=ProviderCapability.CHAT,
                        )
                    ],
                )
                router_single = ProviderRouter(primary=primary_only, fallback=None)
                llm_single = ModelGateway(
                    settings,
                    token_ledger=ledger,
                    budget_store=store.token_budget,
                    router=router_single,
                )
                await llm_single.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="群友甲",
                    current_content="单主失败测试",
                )

                claims = store.token_budget.list_claims()
                self.assertEqual(len(claims), 2)
                self.assertTrue(all(c.status is TokenBudgetClaimStatus.RELEASED for c in claims))
                daily = llm_dual.token_budget.get_daily_usage()
                assert daily is not None
                self.assertEqual(daily.used_tokens, 0)
                self.assertEqual(daily.reserved_tokens, 0)

                ledger_rows = [
                    json.loads(line)
                    for line in ledger_path.read_text(encoding="utf-8").splitlines()
                ]
                self.assertEqual(len(ledger_rows), 3)
                self.assertTrue(all(row["ok"] is False for row in ledger_rows))
                self.assertEqual(
                    [row["provider"] for row in ledger_rows],
                    ["gemini", "openai_compat", "gemini"],
                )
            finally:
                store.close()

    async def test_cancelled_error_during_generate_and_embed_releases_claim_cleanly(self) -> None:
        """asyncio.CancelledError (BaseException) 中断 route_generate / route_embed 时不泄漏预占 claim。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            settings, store, ledger, _ledger_path = self._make_env(root)
            try:
                cancelling_provider = _BudgetStubProvider(
                    "gemini",
                    model="gemini-chat",
                    embed_model="gemini-embed",
                    gen_outcomes=[asyncio.CancelledError()],
                    embed_outcomes=[asyncio.CancelledError()],
                )
                router = ProviderRouter(primary=cancelling_provider, fallback=None)
                llm = ModelGateway(
                    settings,
                    token_ledger=ledger,
                    budget_store=store.token_budget,
                    router=router,
                )

                with self.assertRaises(asyncio.CancelledError):
                    await llm.chat_reply_with_tools(
                        recent_messages=[],
                        current_sender="群友甲",
                        current_content="生成途中被取消",
                    )

                with self.assertRaises(asyncio.CancelledError):
                    await llm.embed_texts(["向量化途中被取消"], output_dim=2)

                claims = store.token_budget.list_claims()
                self.assertEqual(len(claims), 2)
                self.assertTrue(all(c.status is TokenBudgetClaimStatus.RELEASED for c in claims))
                daily = llm.token_budget.get_daily_usage()
                assert daily is not None
                self.assertEqual(daily.reserved_tokens, 0)
                self.assertEqual(daily.used_tokens, 0)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
