"""四段认知管线、主备 Provider 故障切换、双道公域门禁与后台 fail-closed 端到端集成测试。

全程复用 `tests.support.make_test_env` / `StubChannelAdapter` 与真实临时 SQLite，
注入可控单调时钟、零 `sleep`、100% 离线执行。
"""

from __future__ import annotations

import asyncio
import json
import unittest
from collections.abc import Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import tests  # noqa: F401
from core.brain import BotBrain
from core.cognition import (
    PUBLIC_CHANNEL_GUIDANCE_HINT,
    CognitionSnapshot,
    ExecutionGuardResult,
    ExpressionPlan,
    PerceptionFrame,
)
from core.config import Settings
from core.llm_providers import (
    EmbeddingResponse,
    LLMRequest,
    LLMResponse,
    ModelSlot,
    ProviderCapabilities,
    ProviderError,
    ProviderRouter,
)
from core.memory import TokenBudgetClaimStatus
from core.protocol import AdapterCapabilities, IncomingMessage
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    StubChannelAdapter,
    TestEnv,
    make_test_env,
    seal_fixture_instance,
)

_E2E_BASE_ENV: tuple[str, ...] = (
    "BOT_NAME=极其猫",
    "COMMAND_PREFIX=暮暮",
    "ALLOWED_GROUPS=100001",
    "ALLOWED_PRIVATE_USERS=10001",
    "OWNER_QQ=10001",
    "ADMIN_USERS=10001",
    "REPLY_DELAY_SECONDS=0-0",
    "FOLLOWUP_DELAY_SECONDS=0-0",
    "GROUP_COOLDOWN_SECONDS=0",
    "DIRECT_COOLDOWN_SECONDS=0",
    "MESSAGE_DEBOUNCE_SECONDS=0",
    "FOLLOWUP_DEBOUNCE_SECONDS=0",
    "SPLIT_REPLY_BUBBLES=false",
    "KB_AUTO_SEARCH=false",
    "AUTO_PROFILE_GROWTH=false",
    "ENABLE_TOKEN_LEDGER=true",
    "LLM_ERROR_NOTIFY_OWNER=true",
    "LLM_ERROR_NOTIFY_COOLDOWN_SECONDS=600",
    "TOKEN_BUDGET_DAILY_LIMIT=50000",
    "TOKEN_BUDGET_OWNER_RESERVE=10000",
    "TOKEN_BUDGET_INPUT_RESERVE=500",
    "TOKEN_BUDGET_MAX_CALL_RESERVATION=1000",
)


class _ScriptedNeutralProvider:
    """最小中性 `LLMProvider` 测试替身：支持脚本化成功/异常与幂等关闭计数。"""

    def __init__(
        self,
        *,
        name: str,
        model_id: str,
        outcomes: Sequence[LLMResponse | BaseException],
        capabilities: ProviderCapabilities | None = None,
    ) -> None:
        self.name = name
        self._model_id = model_id
        self._outcomes = list(outcomes)
        self.capabilities = capabilities or ProviderCapabilities(
            supports_chat=True,
            supports_structured_schema=True,
            supports_vision=True,
            supports_tools=True,
            supports_embeddings=True,
            supports_web_search=(name == "gemini"),
            supports_thinking=(name == "gemini"),
            supports_prefix_cache=(name == "gemini"),
        )
        self.requests: list[LLMRequest] = []
        self.aclose_count = 0

    def resolve_model(self, slot: ModelSlot | str, *, explicit_model: str = "") -> str:
        del slot
        return explicit_model or self._model_id

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if not self._outcomes:
            raise AssertionError(f"provider {self.name} received unexpected extra call")
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def embed(
        self,
        texts: Sequence[str],
        *,
        model: str = "",
        output_dim: int = 768,
        task_type: str = "RETRIEVAL_DOCUMENT",
        model_slot: ModelSlot | str = ModelSlot.EMBEDDING,
    ) -> EmbeddingResponse:
        del texts, model, output_dim, task_type, model_slot
        return EmbeddingResponse(vectors=(), provider=self.name, model=self._model_id)

    async def aclose(self) -> None:
        self.aclose_count += 1


async def _drain_debouncer(brain: BotBrain) -> None:
    """零 sleep 等待所有已触发的防抖刷新任务执行完毕。"""
    while brain.debouncer._flush_tasks:
        pending = list(brain.debouncer._flush_tasks)
        await asyncio.gather(*pending)


def _read_token_ledger_rows(logs_dir: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in sorted(logs_dir.glob("token_usage_*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def _flatten_request_text(req: LLMRequest) -> str:
    chunks: list[str] = [req.system_instruction]
    for msg in req.messages:
        for part in msg.parts:
            if part.text:
                chunks.append(part.text)
    return "\n".join(chunks)


@asynccontextmanager
async def _brain_in_test_env(
    extra_env: tuple[str, ...] = (),
) -> Any:
    """基于 `tests.support.make_test_env` 构建绑定真实临时 SQLite 的 `BotBrain`。"""
    with make_test_env() as env:
        env_file = env.root / ".env"
        env_file.write_text("\n".join((*_E2E_BASE_ENV, *extra_env)) + "\n", encoding="utf-8")
        instances_dir = env.root / "instances"
        seal_fixture_instance(instances_dir)
        cfg = Settings(
            env_path=env_file,
            personas_dir=FIXTURE_PERSONAS_DIR,
            instances_dir=instances_dir,
            active_instance_id=FIXTURE_INSTANCE_ID,
            knowledge_db_path=env.root / "knowledge.db",
            logs_dir=env.root / "logs",
        )
        brain = BotBrain(cfg)
        brain.register_adapter(env.adapter)
        try:
            yield env, brain
        finally:
            await brain.shutdown()


class TestCognitivePipelineAndFailoverE2E(unittest.IsolatedAsyncioTestCase):
    async def test_happy_failover_e2e_single_claim_dual_ledger_suppressed_alert_and_idempotent_shutdown(
        self,
    ) -> None:
        """端到端主备故障切换：四段认知 DTO、单 claim 预算结算、双尝试账本、告警抑制、落库与幂等 shutdown。"""
        now_clock = [100.0]

        def _clock() -> float:
            now_clock[0] += 0.05
            return now_clock[0]

        primary = _ScriptedNeutralProvider(
            name="gemini",
            model_id="primary-chat-m",
            outcomes=[
                ProviderError(
                    "rate_limit",
                    "upstream 429 rate limited",
                    provider="gemini",
                    model="primary-chat-m",
                )
            ],
        )
        fallback = _ScriptedNeutralProvider(
            name="openai_compat",
            model_id="fallback-chat-m",
            outcomes=[
                LLMResponse(
                    text="备用通道稳稳接住啦",
                    finish_reason="STOP",
                    usage={
                        "prompt_token_count": 140,
                        "candidates_token_count": 60,
                        "cached_content_token_count": 30,
                    },
                    provider="openai_compat",
                    model="fallback-chat-m",
                )
            ],
        )

        async with _brain_in_test_env() as (env, brain):
            assert isinstance(env, TestEnv)
            assert isinstance(brain, BotBrain)
            brain.llm.router = ProviderRouter(
                primary=primary,
                fallback=fallback,
                failure_threshold=2,
                cooldown_seconds=60.0,
                clock=_clock,
            )

            captured_frames: list[PerceptionFrame] = []
            captured_cognitions: list[CognitionSnapshot] = []
            captured_plans: list[ExpressionPlan] = []
            captured_guards: list[ExecutionGuardResult] = []

            orig_perceive = brain._reply_pipeline._perceive_burst
            orig_evolve = brain._reply_pipeline._evolve_cognition
            orig_plan = brain._reply_pipeline._plan_expression
            orig_execute = brain._reply_pipeline._execute_expression_plan

            async def _spy_perceive(*args: Any, **kwargs: Any) -> PerceptionFrame:
                frame = await orig_perceive(*args, **kwargs)
                captured_frames.append(frame)
                return frame

            async def _spy_evolve(*args: Any, **kwargs: Any) -> CognitionSnapshot:
                cognition = await orig_evolve(*args, **kwargs)
                captured_cognitions.append(cognition)
                return cognition

            def _spy_plan(*args: Any, **kwargs: Any) -> ExpressionPlan:
                plan = orig_plan(*args, **kwargs)
                captured_plans.append(plan)
                return plan

            async def _spy_execute(*args: Any, **kwargs: Any) -> ExecutionGuardResult:
                guard = await orig_execute(*args, **kwargs)
                captured_guards.append(guard)
                return guard

            with (
                patch.object(brain._reply_pipeline, "_perceive_burst", side_effect=_spy_perceive),
                patch.object(brain._reply_pipeline, "_evolve_cognition", side_effect=_spy_evolve),
                patch.object(brain._reply_pipeline, "_plan_expression", side_effect=_spy_plan),
                patch.object(
                    brain._reply_pipeline, "_execute_expression_plan", side_effect=_spy_execute
                ),
            ):
                await brain.handle_incoming(
                    IncomingMessage(
                        platform="qq",
                        session_id="qq:dm:10001",
                        target_id="10001",
                        user_id="qq:user:10001",
                        self_id="qq:user:999999",
                        message_id="msg-happy-1",
                        nickname="主人",
                        text="今天运行得顺畅吗",
                        display_content="今天运行得顺畅吗",
                        is_private=True,
                    ),
                    env.adapter,
                )
                await _drain_debouncer(brain)
                await brain.llm.error_reporter.flush_pending_notifications()

            # 1) 四段认知管线依次产出不可变交接 DTO，且纯函数 ExpressionPlanner 确定性一致
            self.assertEqual(len(captured_frames), 1)
            self.assertEqual(len(captured_cognitions), 1)
            self.assertEqual(len(captured_plans), 1)
            self.assertEqual(len(captured_guards), 1)
            frame = captured_frames[0]
            cognition = captured_cognitions[0]
            self.assertEqual(frame.scope.session_id, "qq:dm:10001")
            self.assertTrue(frame.is_owner_dm)
            self.assertFalse(frame.is_public_channel)
            self.assertFalse(captured_guards[0].violated)
            self.assertEqual(
                brain.expression_planner.plan(frame, cognition, rendered_base_tail="状态稳定"),
                brain.expression_planner.plan(frame, cognition, rendered_base_tail="状态稳定"),
            )

            # 2) 主通道失败自动切备用，经 PublishGate 正常发回并落盘 temp SQLite
            self.assertEqual(len(primary.requests), 1)
            self.assertEqual(len(fallback.requests), 1)
            self.assertEqual(env.adapter.sent_messages, [("10001", "备用通道稳稳接住啦", True)])
            stored = brain.memory.get_recent_messages("qq:dm:10001", limit=10)
            self.assertEqual(
                [(m.role, m.content) for m in stored],
                [("user", "今天运行得顺畅吗"), ("assistant", "备用通道稳稳接住啦")],
            )

            # 3) 单 claim TokenBudget 仅结算一次最终成功用量（input + output，不重复计 cached）
            claims = brain.memory.token_budget.list_claims()
            self.assertEqual(len(claims), 1)
            self.assertEqual(claims[0].status, TokenBudgetClaimStatus.SETTLED)
            self.assertEqual(claims[0].actual_tokens, 200)
            daily = brain.memory.token_budget.get_daily_usage(claims[0].local_date)
            assert daily is not None
            self.assertEqual(daily.used_tokens, 200)
            self.assertEqual(daily.reserved_tokens, 0)

            # 4) TokenLedger 记录主备双尝试（2 行，各自带真实 provider 与解析后模型名）
            ledger_rows = _read_token_ledger_rows(brain.cfg.logs_dir)
            self.assertEqual(len(ledger_rows), 2)
            self.assertEqual(ledger_rows[0]["provider"], "gemini")
            self.assertEqual(ledger_rows[0]["model"], "primary-chat-m")
            self.assertFalse(ledger_rows[0]["ok"])
            self.assertEqual(ledger_rows[0]["error_category"], "rate_limit")
            self.assertEqual(ledger_rows[1]["provider"], "openai_compat")
            self.assertEqual(ledger_rows[1]["model"], "fallback-chat-m")
            self.assertTrue(ledger_rows[1]["ok"])
            self.assertEqual(ledger_rows[1]["input_tokens"], 140)
            self.assertEqual(ledger_rows[1]["output_tokens"], 60)
            self.assertEqual(ledger_rows[1]["cached_tokens"], 30)

            # 5) 主败备成抑制 LLMErrorReporter，零主人私聊报错告警
            self.assertEqual(brain.llm.error_reporter.total_errors, 0)

            # 6) 幂等 shutdown() 连续调用两次均安全无错，Provider aclose 仅执行一次
            await brain.shutdown()
            await brain.shutdown()
            self.assertEqual(primary.aclose_count, 1)
            self.assertEqual(fallback.aclose_count, 1)

    async def test_public_channel_dual_gate_privacy_membrane_and_total_failure_dedup(self) -> None:
        """公域双道门禁 + 隐私膜零查询 + 主备全败单 claim 释放、双失败账本与去重脱敏告警。"""
        now_clock = [200.0]

        def _clock() -> float:
            now_clock[0] += 0.05
            return now_clock[0]

        fake_google_secret = "AIzaFakeSecretKey9876543210"
        fake_openai_secret = "sk-fake-secret-9999999999"
        private_memo_secret = "群友私密备注绝不进公域"
        owner_secret = "主人私密银行口令绝不进公域"
        bypass_affect_secret = "主人专属委屈私密情绪正文"
        bypass_thought_secret = "主人专属内心念头私密正文"

        primary = _ScriptedNeutralProvider(
            name="gemini",
            model_id="primary-pub-m",
            outcomes=[
                RuntimeError(f"upstream 503 failed with api_key={fake_google_secret}"),
                RuntimeError(f"upstream 503 failed with api_key={fake_google_secret}"),
            ],
        )
        fallback = _ScriptedNeutralProvider(
            name="openai_compat",
            model_id="fallback-pub-m",
            outcomes=[
                RuntimeError(f"proxy 502 error Authorization: Bearer {fake_openai_secret}"),
                RuntimeError(f"proxy 502 error Authorization: Bearer {fake_openai_secret}"),
            ],
        )

        async with _brain_in_test_env() as (env, brain):
            assert isinstance(env, TestEnv)
            assert isinstance(brain, BotBrain)
            brain.llm.router = ProviderRouter(
                primary=primary,
                fallback=fallback,
                failure_threshold=5,
                cooldown_seconds=60.0,
                clock=_clock,
            )

            public_adapter = StubChannelAdapter(
                AdapterCapabilities(
                    supports_proactive=False,
                    supports_markdown=False,
                    is_public_channel=True,
                ),
                platform_name="bilibili",
            )
            brain.register_adapter(public_adapter)

            # 预埋私域敏感数据，验证公域零查询、零注入
            pub_session = "bilibili:thread:opaque_e2e_01"
            brain.memory.upsert_user_profile(
                pub_session,
                "bilibili:user:20001",
                "路人甲",
                memo=private_memo_secret,
            )
            brain.memory.upsert_owner_memory(
                owner_id="qq:user:10001",
                category="偏好",
                content=owner_secret,
                share_in_group=False,
            )

            orig_plan = brain._reply_pipeline._plan_expression
            gate1_checked: list[ExpressionPlan] = []

            def _bypassing_plan(
                frame: PerceptionFrame,
                cognition: CognitionSnapshot,
            ) -> ExpressionPlan:
                # 验证 Gate 1（正常规划器在公域自动清空私域槽）
                normal_plan = brain.expression_planner.plan(
                    frame,
                    cognition,
                    affect_cue=bypass_affect_secret,
                    inner_thought_hint=bypass_thought_secret,
                )
                gate1_checked.append(normal_plan)
                base_plan = orig_plan(frame, cognition)
                # 刻意构造绕过 Gate 1 的违规 ExpressionPlan，验证 Execution Gate 2 强剥离并记脱敏告警
                return ExpressionPlan(
                    dynamic_tail_cue=base_plan.dynamic_tail_cue,
                    somatic_cue=base_plan.somatic_cue,
                    reply_length_profile=base_plan.reply_length_profile,
                    is_question_mode=base_plan.is_question_mode,
                    allow_pass=base_plan.allow_pass,
                    available_stickers=("开心",),
                    catchphrase_hint=base_plan.catchphrase_hint,
                    effective_skill_guidance=base_plan.effective_skill_guidance,
                    affect_cue=bypass_affect_secret,
                    inner_thought_hint=bypass_thought_secret,
                    is_owner_dm=True,
                    is_public_channel=False,
                )

            def _forbid_private_query(*args: Any, **kwargs: Any) -> Any:
                del args, kwargs
                raise AssertionError("public channel must never query private memory tables")

            with (
                patch.object(
                    brain.memory, "get_profiles_for_users", side_effect=_forbid_private_query
                ),
                patch.object(
                    brain.memory, "get_relations_for_users", side_effect=_forbid_private_query
                ),
                patch.object(brain.memory, "get_owner_memories", side_effect=_forbid_private_query),
                patch.object(
                    brain.memory.living,
                    "record_relation_interaction",
                    side_effect=_forbid_private_query,
                ),
                patch.object(
                    brain._reply_pipeline, "_plan_expression", side_effect=_bypassing_plan
                ),
                self.assertLogs("jiqimao.brain", level="WARNING") as captured_logs,
            ):
                # 第 1 条公域入站：触发 Gate 1 + Gate 2 + 主备全败
                await brain.handle_incoming(
                    IncomingMessage(
                        platform="bilibili",
                        session_id=pub_session,
                        target_id="opaque_e2e_01",
                        user_id="bilibili:user:20001",
                        self_id="bilibili:user:999999",
                        message_id="bili-msg-1",
                        nickname="路人甲",
                        text="你好呀，这期视频讲得挺清楚",
                        display_content="你好呀，这期视频讲得挺清楚",
                        is_private=False,
                        is_at_bot=True,
                    ),
                    public_adapter,
                )
                await _drain_debouncer(brain)
                await brain.llm.error_reporter.flush_pending_notifications()

                # 验证第 1 次全败后的预算、账本与告警
                claims_after_first = brain.memory.token_budget.list_claims()
                self.assertEqual(len(claims_after_first), 1)
                self.assertEqual(claims_after_first[0].status, TokenBudgetClaimStatus.RELEASED)
                daily = brain.memory.token_budget.get_daily_usage(claims_after_first[0].local_date)
                assert daily is not None
                self.assertEqual(daily.reserved_tokens, 0)
                self.assertEqual(daily.used_tokens, 0)

                ledger_after_first = _read_token_ledger_rows(brain.cfg.logs_dir)
                self.assertEqual(len(ledger_after_first), 2)
                self.assertEqual(
                    [(r["provider"], r["model"], r["ok"]) for r in ledger_after_first],
                    [
                        ("gemini", "primary-pub-m", False),
                        ("openai_compat", "fallback-pub-m", False),
                    ],
                )

                # 第 2 条公域入站（冷却期内同类全败）：验证 LLMErrorReporter 告警去重
                await brain.handle_incoming(
                    IncomingMessage(
                        platform="bilibili",
                        session_id=pub_session,
                        target_id="opaque_e2e_01",
                        user_id="bilibili:user:20001",
                        self_id="bilibili:user:999999",
                        message_id="bili-msg-2",
                        nickname="路人甲",
                        text="再问一个公开问题",
                        display_content="再问一个公开问题",
                        is_private=False,
                        is_at_bot=True,
                    ),
                    public_adapter,
                )
                await _drain_debouncer(brain)
                await brain.llm.error_reporter.flush_pending_notifications()

            # 1) Gate 1 清空公域私域槽
            self.assertEqual(len(gate1_checked), 2)
            for p in gate1_checked:
                self.assertEqual(p.affect_cue, "")
                self.assertIsNone(p.inner_thought_hint)
                self.assertEqual(p.available_stickers, ())

            # 2) Gate 2 剥离绕过规划器的私域槽并输出脱敏告警（严禁包含私域原文）
            gate2_warnings = [ln for ln in captured_logs.output if "[cognition.gate2]" in ln]
            self.assertEqual(len(gate2_warnings), 2)
            for warn in gate2_warnings:
                self.assertIn("affect_cue,inner_thought_hint,available_stickers", warn)
                self.assertIn("reason=public_channel_private_cue", warn)
                self.assertNotIn(bypass_affect_secret, warn)
                self.assertNotIn(bypass_thought_secret, warn)

            # 3) 送入主备 Provider 的请求完全不含任何私域表或绕过提示正文，且附带公域引导
            self.assertEqual(len(primary.requests), 2)
            self.assertEqual(len(fallback.requests), 2)
            for req in (*primary.requests, *fallback.requests):
                payload_text = _flatten_request_text(req)
                self.assertNotIn(private_memo_secret, payload_text)
                self.assertNotIn(owner_secret, payload_text)
                self.assertNotIn(bypass_affect_secret, payload_text)
                self.assertNotIn(bypass_thought_secret, payload_text)
                self.assertIn(PUBLIC_CHANNEL_GUIDANCE_HINT, payload_text)

            # 4) TokenBudget 两次全败均释放单个 claim，零幽灵预留
            claims_final = brain.memory.token_budget.list_claims()
            self.assertEqual(len(claims_final), 2)
            self.assertTrue(all(c.status == TokenBudgetClaimStatus.RELEASED for c in claims_final))
            daily_final = brain.memory.token_budget.get_daily_usage(claims_final[0].local_date)
            assert daily_final is not None
            self.assertEqual(daily_final.reserved_tokens, 0)
            self.assertEqual(daily_final.used_tokens, 0)

            # 5) TokenLedger 记录全部 4 次失败尝试（每轮主备各 1 条）
            ledger_final = _read_token_ledger_rows(brain.cfg.logs_dir)
            self.assertEqual(len(ledger_final), 4)
            self.assertTrue(all(row["ok"] is False for row in ledger_final))

            # 6) LLMErrorReporter 仅向主人发送 1 条合并脱敏告警（第 2 次在冷却期内去重），且零密钥泄露
            self.assertEqual(brain.llm.error_reporter.total_errors, 2)
            owner_alerts = [
                text
                for target, text, is_priv in env.adapter.sent_messages
                if is_priv and target == "10001"
            ]
            self.assertEqual(len(owner_alerts), 1)
            alert_text = owner_alerts[0]
            self.assertIn("LLM 报错告警", alert_text)
            self.assertIn("primary-pub-m+fallback-pub-m", alert_text)
            self.assertNotIn(fake_google_secret, alert_text)
            self.assertNotIn(fake_openai_secret, alert_text)

            error_log_text = brain.llm.error_reporter.error_log_path.read_text(encoding="utf-8")
            error_jsonl_text = brain.llm.error_reporter.error_jsonl_path.read_text(encoding="utf-8")
            for blob in (error_log_text, error_jsonl_text):
                self.assertNotIn(fake_google_secret, blob)
                self.assertNotIn(fake_openai_secret, blob)
                self.assertNotIn(bypass_affect_secret, blob)
                self.assertNotIn(bypass_thought_secret, blob)

    async def test_background_structured_output_fail_closed_zero_dirty_writes(self) -> None:
        """后台结构化任务返回非法 JSON 或违反 Schema 时 fail-closed 返回 None，且对 SQLite 零脏写。"""
        now_clock = [300.0]

        def _clock() -> float:
            now_clock[0] += 0.05
            return now_clock[0]

        primary = _ScriptedNeutralProvider(
            name="gemini",
            model_id="bg-primary-m",
            outcomes=[
                # 1) 群友档案提炼：主通道 invalid_json_response -> 切备用返回自由文本（非 JSON）
                ProviderError(
                    "invalid_json_response",
                    "upstream returned malformed json",
                    provider="gemini",
                    model="bg-primary-m",
                ),
                # 2) 主人深层记忆提炼：返回结构合法但违反 schema（缺 memories 数组）的 JSON
                LLMResponse(
                    text='{"unexpected": ["not_memories"]}',
                    raw_json={"unexpected": ["not_memories"]},
                    finish_reason="STOP",
                    usage={"prompt_token_count": 45, "candidates_token_count": 15},
                    provider="gemini",
                    model="bg-primary-m",
                ),
                # 3) 直接调用 generate_structured_json：返回自由文本非 JSON
                LLMResponse(
                    text="这是一段自由文本回复，不是结构化 JSON",
                    finish_reason="STOP",
                    usage={"prompt_token_count": 30, "candidates_token_count": 10},
                    provider="gemini",
                    model="bg-primary-m",
                ),
            ],
        )
        fallback = _ScriptedNeutralProvider(
            name="openai_compat",
            model_id="bg-fallback-m",
            outcomes=[
                # 对应场景 1 的备用通道：仍返回非 JSON 自由文本，严禁降级为自由文本解析
                LLMResponse(
                    text="群友甲很健谈，和群友乙关系很好",
                    finish_reason="STOP",
                    usage={"prompt_token_count": 50, "candidates_token_count": 20},
                    provider="openai_compat",
                    model="bg-fallback-m",
                ),
            ],
        )

        async with _brain_in_test_env(extra_env=("LLM_ERROR_NOTIFY_OWNER=false",)) as (env, brain):
            assert isinstance(env, TestEnv)
            assert isinstance(brain, BotBrain)
            brain.llm.router = ProviderRouter(
                primary=primary,
                fallback=fallback,
                failure_threshold=5,
                cooldown_seconds=60.0,
                clock=_clock,
            )

            # 预埋群聊与主人私聊基线数据
            group_sid = "qq:group:100001"
            brain.memory.upsert_user_profile(
                group_sid, "qq:user:20001", "群友甲", traits="基线冷静", memo="基线备注"
            )
            brain.memory.upsert_relation(group_sid, "qq:user:20001", "qq:user:20002", "基线搭档")
            for idx in range(4):
                brain.memory.save_message(
                    session_id=group_sid,
                    message_id=f"g-msg-{idx}",
                    user_id="qq:user:20001" if idx % 2 == 0 else "qq:user:20002",
                    nickname="群友甲" if idx % 2 == 0 else "群友乙",
                    role="user",
                    content=f"群里讨论今天的游戏版本内容 {idx}",
                )

            dm_sid = "qq:dm:10001"
            brain.memory.upsert_owner_memory(
                owner_id="qq:user:10001",
                category="偏好",
                content="基线喜欢黑咖啡",
                share_in_group=False,
            )
            for idx in range(3):
                brain.memory.save_message(
                    session_id=dm_sid,
                    message_id=f"dm-msg-{idx}",
                    user_id="qq:user:10001",
                    nickname="主人",
                    role="user",
                    content=f"我今天去喝了新口味咖啡 {idx}",
                )

            baseline_growth_watermark = brain.memory.get_last_growth_msg_id(group_sid)
            baseline_owner_watermark = brain.memory.get_last_owner_mem_msg_id(dm_sid)

            # 1) 群友档案与关系提炼：主 invalid_json + 备自由文本 -> fail-closed，零脏写
            growth_result = await brain.growth.grow_session(group_sid, manual=True)
            self.assertEqual(growth_result, (0, 0, 0))

            profile_after = brain.memory.get_user_profile(group_sid, "qq:user:20001")
            assert profile_after is not None
            self.assertEqual(profile_after.traits, "基线冷静")
            self.assertEqual(profile_after.memo, "基线备注")
            relations_after = brain.memory.get_relations_for_users(
                group_sid, ["qq:user:20001", "qq:user:20002"]
            )
            self.assertEqual(len(relations_after), 1)
            self.assertEqual(relations_after[0].relation, "基线搭档")
            self.assertEqual(
                brain.memory.get_last_growth_msg_id(group_sid),
                baseline_growth_watermark,
            )

            # 2) 主人深层记忆提炼：Schema 违反 -> fail-closed，零脏写
            owner_sync_result = await brain.owner_memory.sync_from_private(
                dm_sid, "qq:user:10001", manual=True
            )
            self.assertEqual(owner_sync_result, (0, 0))
            owner_mems_after = brain.memory.get_owner_memories(
                ["qq:user:10001"], for_group=False, limit=20
            )
            self.assertEqual([m.content for m in owner_mems_after], ["基线喜欢黑咖啡"])
            self.assertEqual(
                brain.memory.get_last_owner_mem_msg_id(dm_sid),
                baseline_owner_watermark,
            )

            # 3) 通用 generate_structured_json 遇到自由文本 -> 返回 None（绝不自由文本兜底）
            direct_res = await brain.llm.generate_structured_json(
                prompt="返回结构化摘要",
                response_schema={"type": "OBJECT", "properties": {"summary": {"type": "STRING"}}},
                operation="后台结构化校验",
            )
            self.assertIsNone(direct_res)

            # 4) TokenBudget 无残留 reserved_tokens
            claims = brain.memory.token_budget.list_claims()
            self.assertEqual(len(claims), 3)
            daily = brain.memory.token_budget.get_daily_usage(claims[0].local_date)
            assert daily is not None
            self.assertEqual(daily.reserved_tokens, 0)


if __name__ == "__main__":
    unittest.main()
