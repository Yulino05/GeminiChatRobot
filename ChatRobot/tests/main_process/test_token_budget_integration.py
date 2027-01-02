"""TokenBudget 与 ModelGateway 真实临时 SQLite 端到端集成测试。"""

from __future__ import annotations

import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx

import tests  # noqa: F401
from core.config import Settings
from core.llm import ModelGateway, ToolCallRequest
from core.llm_error_reporter import LLMErrorReporter
from core.llm_providers import OpenAICompatProvider
from core.memory import MemoryStore, TokenBudgetClaimStatus
from core.owner_memory import OwnerMemoryService
from core.token_budget import BudgetPriority, BudgetRequest, TokenBudget, TokenBudgetExceeded


def _native_response(
    text: str,
    *,
    prompt_tokens: int | None = 120,
    output_tokens: int | None = 80,
    cached_tokens: int | None = 60,
    function_call: tuple[str, dict[str, Any]] | None = None,
) -> Any:
    if function_call is not None:
        part: Any = SimpleNamespace(
            text="",
            thought=False,
            function_call=SimpleNamespace(name=function_call[0], args=function_call[1]),
        )
    else:
        part = SimpleNamespace(text=text, thought=False, function_call=None)

    usage: Any = None
    if prompt_tokens is not None or output_tokens is not None:
        usage = SimpleNamespace(
            prompt_token_count=prompt_tokens,
            candidates_token_count=output_tokens,
            cached_content_token_count=cached_tokens,
        )
    return SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(parts=[part]),
                finish_reason="STOP",
            )
        ],
        text=text,
        usage_metadata=usage,
    )


class _ScriptedModels:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.call_count = 0
        self.calls: list[dict[str, Any]] = []

    async def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
        self.call_count += 1
        self.calls.append({"model": model, "contents": contents, "config": config})
        outcome = self.outcomes.pop(0) if self.outcomes else _native_response("默认回复")
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class _FakeClient:
    def __init__(self, models: _ScriptedModels) -> None:
        self.aio = SimpleNamespace(models=models)


class TestTokenBudgetIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_reserve_before_call_priority_degradation_ledger_disabled_and_no_error_reporter(
        self,
    ) -> None:
        """真实临时 SQLite + MemoryStore + ModelGateway：验证小预算确定性降级、账本关闭仍生效且不惊动 LLMErrorReporter。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            logs_dir = root / "logs"
            env_path = root / ".env"
            env_path.write_text(
                "GEMINI_API_KEY=test-key\n"
                "GEMINI_MODEL=test-chat-model\n"
                "GEMINI_BG_MODEL=test-bg-model\n"
                "ENABLE_TOKEN_LEDGER=false\n"
                "TOKEN_BUDGET_DAILY_LIMIT=1000\n"
                "TOKEN_BUDGET_OWNER_RESERVE=300\n"
                "TOKEN_BUDGET_INPUT_RESERVE=100\n"
                "TOKEN_BUDGET_MAX_CALL_RESERVATION=300\n",
                encoding="utf-8",
            )
            settings = Settings(env_path=env_path, logs_dir=logs_dir)
            store = MemoryStore(root / "memory.db")
            try:
                reporter = LLMErrorReporter(logs_dir=logs_dir, get_api_key=lambda: "test-key")
                models = _ScriptedModels(
                    [
                        # 1) 群聊先消耗 500（input=350, output=150, cached=200 不重复计入）
                        _native_response(
                            "群聊正常回复", prompt_tokens=350, output_tokens=150, cached_tokens=200
                        ),
                        # 2) 主人私聊消耗 300（消耗保留额，累计达到 800）
                        _native_response(
                            "主人私聊回复", prompt_tokens=200, output_tokens=100, cached_tokens=50
                        ),
                    ]
                )
                llm = ModelGateway(
                    settings,
                    error_reporter=reporter,
                    budget_store=store.token_budget,
                )
                llm._get_client = lambda: _FakeClient(models)  # type: ignore[method-assign]

                # 1) 群聊请求成功（预留 300 <= 700，实际结算 500）
                group_ok = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="群友甲",
                    current_content="你好",
                    is_private=False,
                    current_sender_is_owner=False,
                )
                self.assertEqual(group_ok.text, "群聊正常回复")
                self.assertEqual(group_ok.budget_blocked_reason, "")
                self.assertEqual(models.call_count, 1)

                # 2) 此时已用 500，非主人上限 700，仅剩 200；后台任务预留 300 -> 先被拦下且不调 Provider
                bg_blocked = await llm.generate_structured_json(
                    prompt="整理今日兴趣",
                    response_schema={"type": "OBJECT", "properties": {"ok": {"type": "BOOLEAN"}}},
                    operation="兴趣演化",
                )
                self.assertIsNone(bg_blocked)
                self.assertEqual(models.call_count, 1)
                assert llm.last_budget_decision is not None
                self.assertEqual(llm.last_budget_decision.reason, "budget_blocked_background")

                # 3) 群聊预留 300 也超过非主人剩余 200 -> 群聊被拦下且不调 Provider
                group_blocked = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="群友乙",
                    current_content="在吗",
                    is_private=False,
                    current_sender_is_owner=False,
                )
                self.assertEqual(group_blocked.text, "")
                self.assertEqual(group_blocked.budget_blocked_reason, "budget_blocked_group")
                self.assertEqual(models.call_count, 1)

                # 4) 主人私聊允许动用 owner_reserve（已用 500 + 预留 300 <= 1000）-> 放行并结算 300（累计 800）
                owner_ok = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="主人",
                    current_content="汇报状态",
                    is_private=True,
                    current_sender_is_owner=True,
                )
                self.assertEqual(owner_ok.text, "主人私聊回复")
                self.assertEqual(models.call_count, 2)

                # 5) 再次主人私聊（已用 800 + 预留 300 = 1100 > 1000）-> budget_exhausted 且不调 Provider
                owner_blocked = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="主人",
                    current_content="再来一条",
                    is_private=True,
                    current_sender_is_owner=True,
                )
                self.assertEqual(owner_blocked.text, "")
                self.assertEqual(owner_blocked.budget_blocked_reason, "budget_exhausted")
                self.assertEqual(models.call_count, 2)

                # 验证：ENABLE_TOKEN_LEDGER=false 未产生任何账本文件，但 SQLite 预算精确为 800
                daily = llm.token_budget.get_daily_usage()
                assert daily is not None
                self.assertEqual(daily.used_tokens, 800)
                self.assertEqual(daily.reserved_tokens, 0)
                ledger_files = (
                    list(logs_dir.glob("token_usage_*.jsonl")) if logs_dir.exists() else []
                )
                self.assertEqual(ledger_files, [])

                # 验证：所有预算拦截均未送入 LLMErrorReporter
                err_log = logs_dir / "llm_errors.jsonl"
                self.assertFalse(err_log.exists())
            finally:
                store.close()

    async def test_missing_usage_provider_failure_release_and_tool_round_budget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            logs_dir = root / "logs"
            env_path = root / ".env"
            env_path.write_text(
                "GEMINI_API_KEY=test-key\n"
                "GEMINI_MODEL=test-model\n"
                "ENABLE_TOKEN_LEDGER=false\n"
                "TOKEN_BUDGET_DAILY_LIMIT=700\n"
                "TOKEN_BUDGET_OWNER_RESERVE=100\n"
                "TOKEN_BUDGET_INPUT_RESERVE=100\n"
                "TOKEN_BUDGET_MAX_CALL_RESERVATION=300\n",
                encoding="utf-8",
            )
            settings = Settings(env_path=env_path, logs_dir=logs_dir)
            store = MemoryStore(root / "memory.db")
            try:
                reporter = LLMErrorReporter(logs_dir=logs_dir, get_api_key=lambda: "test-key")
                models = _ScriptedModels(
                    [
                        # 1) Provider 异常 -> 必须释放预留且不增加 used_tokens
                        RuntimeError("network_glitch"),
                        # 2) 无 usage 成功响应 -> 按预留上限 300 结算并记 usage_missing
                        _native_response("无用量回复", prompt_tokens=None, output_tokens=None),
                        # 3) 工具回合第 1 轮返回工具调用（消耗 100，累计 400）；第 2 轮预留 300 > 非主人上限 600 -> 被拦
                        _native_response(
                            "",
                            prompt_tokens=60,
                            output_tokens=40,
                            function_call=("search_memory", {"query": "雨声"}),
                        ),
                    ]
                )
                llm = ModelGateway(
                    settings,
                    error_reporter=reporter,
                    budget_store=store.token_budget,
                )
                llm._get_client = lambda: _FakeClient(models)  # type: ignore[method-assign]

                # 1) Provider 失败释放预留
                with self.assertRaises(RuntimeError):
                    await llm._generate_content(
                        model="test-model",
                        contents="hi",
                        config=None,
                        task_type="chat",
                        priority=BudgetPriority.GROUP,
                    )
                daily1 = llm.token_budget.get_daily_usage()
                assert daily1 is not None
                self.assertEqual(daily1.used_tokens, 0)
                self.assertEqual(daily1.reserved_tokens, 0)
                released_claims = store.token_budget.list_claims(
                    status=TokenBudgetClaimStatus.RELEASED
                )
                self.assertEqual(len(released_claims), 1)

                # 2) 缺失 usage 按预留上限 300 结算
                res_missing = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="甲",
                    current_content="说句话",
                )
                self.assertEqual(res_missing.text, "无用量回复")
                self.assertEqual(llm.token_budget.usage_missing_count, 1)
                daily2 = llm.token_budget.get_daily_usage()
                assert daily2 is not None
                self.assertEqual(daily2.used_tokens, 300)
                self.assertEqual(daily2.reserved_tokens, 0)

                # 3) 工具回合：第 1 轮放行并结算 100（累计 400），第 2 轮预留 300 超出 600 上限被拦且不调 Provider
                executed_tools: list[ToolCallRequest] = []

                async def _exec_tool(call: ToolCallRequest) -> dict[str, Any]:
                    executed_tools.append(call)
                    return {"ok": True, "items": ["记忆片段"]}

                tool_res = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="甲",
                    current_content="查一下记忆",
                    tool_executor=_exec_tool,
                    max_tool_rounds=2,
                )
                self.assertEqual(len(executed_tools), 1)
                self.assertEqual(models.call_count, 3)  # 第 2 轮未触达 Provider
                self.assertEqual(tool_res.budget_blocked_reason, "budget_blocked_group")
                self.assertEqual(tool_res.tool_calls, [])
                daily3 = llm.token_budget.get_daily_usage()
                assert daily3 is not None
                self.assertEqual(daily3.used_tokens, 400)
                self.assertEqual(daily3.reserved_tokens, 0)
            finally:
                store.close()

    async def test_openai_compat_missing_usage_and_cached_tokens_budget_accounting(self) -> None:
        """OpenAI-compatible 通道缺失 usage 时不伪装零消耗，有 cached_tokens 时不重复计数。"""
        responses = [
            {
                "choices": [{"message": {"content": "无用量兼容回复"}, "finish_reason": "stop"}],
            },
            {
                "choices": [{"message": {"content": "带缓存兼容回复"}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 90,
                    "completion_tokens": 30,
                    "prompt_tokens_details": {"cached_tokens": 70},
                },
            },
        ]

        async def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=responses.pop(0))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "LLM_PROVIDER=openai_compat\n"
                "OPENAI_COMPAT_BASE_URL=http://mock\n"
                "OPENAI_COMPAT_MODEL=compat-chat\n"
                "ENABLE_TOKEN_LEDGER=false\n"
                "TOKEN_BUDGET_DAILY_LIMIT=2000\n"
                "TOKEN_BUDGET_OWNER_RESERVE=200\n"
                "TOKEN_BUDGET_INPUT_RESERVE=100\n"
                "TOKEN_BUDGET_MAX_CALL_RESERVATION=250\n",
                encoding="utf-8",
            )
            settings = Settings(env_path=env_path, logs_dir=root / "logs")
            store = MemoryStore(root / "memory.db")
            try:
                llm = ModelGateway(settings, budget_store=store.token_budget)
                cast(OpenAICompatProvider, llm.provider)._transport = httpx.MockTransport(handler)

                r1 = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="甲",
                    current_content="一",
                )
                self.assertEqual(r1.text, "无用量兼容回复")
                self.assertEqual(llm.token_budget.usage_missing_count, 1)

                r2 = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="甲",
                    current_content="二",
                )
                self.assertEqual(r2.text, "带缓存兼容回复")

                daily = llm.token_budget.get_daily_usage()
                assert daily is not None
                # 250 (missing usage ceiling) + (90 + 30) = 370，不含 cached_tokens=70
                self.assertEqual(daily.used_tokens, 370)
                self.assertEqual(daily.reserved_tokens, 0)
                await llm.aclose()
            finally:
                store.close()

    async def test_fail_closed_without_store_invalid_config_recovery_and_restart_stale_claims(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            logs_dir = root / "logs"
            env_path = root / ".env"
            env_path.write_text(
                "GEMINI_API_KEY=test-key\n"
                "GEMINI_MODEL=test-model\n"
                "ENABLE_TOKEN_LEDGER=false\n"
                "TOKEN_BUDGET_DAILY_LIMIT=500\n"
                "TOKEN_BUDGET_OWNER_RESERVE=100\n"
                "TOKEN_BUDGET_INPUT_RESERVE=50\n"
                "TOKEN_BUDGET_MAX_CALL_RESERVATION=200\n",
                encoding="utf-8",
            )
            settings = Settings(env_path=env_path, logs_dir=logs_dir)
            reporter = LLMErrorReporter(logs_dir=logs_dir, get_api_key=lambda: "test-key")

            # 1) 未注入 budget_store / token_budget -> 默认 fail-closed，绝不调用 Provider
            models_no_store = _ScriptedModels([_native_response("不应被调用")])
            llm_no_store = ModelGateway(settings, error_reporter=reporter)
            llm_no_store._get_client = lambda: _FakeClient(models_no_store)  # type: ignore[method-assign]
            res_no_store = await llm_no_store.chat_reply_with_tools(
                recent_messages=[],
                current_sender="主人",
                current_content="你好",
                is_private=True,
                current_sender_is_owner=True,
            )
            self.assertEqual(res_no_store.budget_blocked_reason, "budget_unavailable")
            self.assertEqual(models_no_store.call_count, 0)
            self.assertFalse((logs_dir / "llm_errors.jsonl").exists())

            # 2) 重启恢复遗留 reserved claim
            store = MemoryStore(root / "memory.db")
            try:
                old_budget = TokenBudget(store.token_budget, settings)
                leaked = old_budget.reserve(
                    BudgetRequest(
                        claim_id="crash.leaked.1",
                        task_type="chat",
                        priority=BudgetPriority.GROUP,
                        is_owner_dm=False,
                        reserved_tokens=200,
                    )
                )
                self.assertTrue(leaked.allowed)

                # 新建 ModelGateway(budget_store=...) 启动时自动归还遗留 claim
                models = _ScriptedModels(
                    [_native_response("恢复后回复", prompt_tokens=60, output_tokens=40)]
                )
                llm = ModelGateway(
                    settings,
                    error_reporter=reporter,
                    budget_store=store.token_budget,
                )
                llm._get_client = lambda: _FakeClient(models)  # type: ignore[method-assign]
                reclaimed = store.token_budget.get_claim("crash.leaked.1")
                assert reclaimed is not None
                self.assertEqual(reclaimed.status, TokenBudgetClaimStatus.ABORTED)

                # 3) 热重载非法配置（daily_limit < owner_reserve）-> 所有优先级 fail-closed
                time.sleep(0.03)
                env_path.write_text(
                    "GEMINI_API_KEY=test-key\n"
                    "GEMINI_MODEL=test-model\n"
                    "TOKEN_BUDGET_DAILY_LIMIT=100\n"
                    "TOKEN_BUDGET_OWNER_RESERVE=300\n"
                    "TOKEN_BUDGET_INPUT_RESERVE=50\n"
                    "TOKEN_BUDGET_MAX_CALL_RESERVATION=200\n",
                    encoding="utf-8",
                )
                self.assertTrue(settings.reload_if_changed())
                self.assertFalse(settings.token_budget_config_valid)

                blocked_invalid = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="主人",
                    current_content="测试非法配置",
                    is_private=True,
                    current_sender_is_owner=True,
                )
                self.assertEqual(blocked_invalid.budget_blocked_reason, "budget_unavailable")
                self.assertEqual(models.call_count, 0)

                # 验证后台业务状态不被推进（OwnerMemoryService 水位保持 0）
                owner_service = OwnerMemoryService(
                    cfg=settings,
                    memory=store,
                    llm=llm,
                    spawn_task=lambda coro: coro.close(),
                )
                owner_sid = "qq:dm:10001"
                store.save_message(
                    session_id=owner_sid,
                    message_id=101,
                    user_id="qq:user:10001",
                    nickname="主人",
                    role="user",
                    content="预算拒绝时不应推进记忆水位",
                )
                saved, scanned = await owner_service.sync_from_private(owner_sid, "qq:user:10001")
                self.assertEqual((saved, scanned), (0, 0))
                self.assertEqual(store.get_last_owner_mem_msg_id(owner_sid), 0)
                self.assertEqual(models.call_count, 0)

                # 4) 热重载修复配置后恢复正常调用
                time.sleep(0.03)
                env_path.write_text(
                    "GEMINI_API_KEY=test-key\n"
                    "GEMINI_MODEL=test-model\n"
                    "TOKEN_BUDGET_DAILY_LIMIT=500\n"
                    "TOKEN_BUDGET_OWNER_RESERVE=100\n"
                    "TOKEN_BUDGET_INPUT_RESERVE=50\n"
                    "TOKEN_BUDGET_MAX_CALL_RESERVATION=200\n",
                    encoding="utf-8",
                )
                self.assertTrue(settings.reload_if_changed())
                self.assertTrue(settings.token_budget_config_valid)
                ok_res = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="主人",
                    current_content="配置已修好",
                    is_private=True,
                    current_sender_is_owner=True,
                )
                self.assertEqual(ok_res.text, "恢复后回复")
                self.assertEqual(models.call_count, 1)
            finally:
                store.close()

    async def test_midnight_rollover_resets_llm_budget_end_to_end(self) -> None:
        tz_bj = timezone(timedelta(hours=8))
        clock_box = [datetime(2026, 12, 31, 23, 59, 55, tzinfo=tz_bj)]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "GEMINI_API_KEY=test-key\n"
                "GEMINI_MODEL=test-model\n"
                "ENABLE_TOKEN_LEDGER=false\n"
                "TOKEN_BUDGET_DAILY_LIMIT=400\n"
                "TOKEN_BUDGET_OWNER_RESERVE=100\n"
                "TOKEN_BUDGET_INPUT_RESERVE=50\n"
                "TOKEN_BUDGET_MAX_CALL_RESERVATION=200\n",
                encoding="utf-8",
            )
            settings = Settings(env_path=env_path, logs_dir=root / "logs")
            store = MemoryStore(root / "memory.db")
            try:
                budget = TokenBudget(
                    store.token_budget,
                    settings,
                    clock=lambda: clock_box[0],
                )
                models = _ScriptedModels(
                    [
                        _native_response("跨年前回复", prompt_tokens=250, output_tokens=150),
                        _native_response("新年第一句", prompt_tokens=80, output_tokens=40),
                    ]
                )
                llm = ModelGateway(settings, token_budget=budget)
                llm._get_client = lambda: _FakeClient(models)  # type: ignore[method-assign]

                r1 = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="主人",
                    current_content="跨年前",
                    is_private=True,
                    current_sender_is_owner=True,
                )
                self.assertEqual(r1.text, "跨年前回复")

                blocked = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="主人",
                    current_content="跨年前第二句",
                    is_private=True,
                    current_sender_is_owner=True,
                )
                self.assertEqual(blocked.budget_blocked_reason, "budget_exhausted")

                # 跨本地零点后立即恢复可用
                clock_box[0] = datetime(2027, 1, 1, 0, 0, 5, tzinfo=tz_bj)
                r2 = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="群友",
                    current_content="新年好",
                    is_private=False,
                    current_sender_is_owner=False,
                )
                self.assertEqual(r2.text, "新年第一句")
                self.assertEqual(models.call_count, 2)

                day1 = store.token_budget.get_daily_usage("2026-12-31")
                day2 = store.token_budget.get_daily_usage("2027-01-01")
                assert day1 is not None and day2 is not None
                self.assertEqual(day1.used_tokens, 400)
                self.assertEqual(day2.used_tokens, 120)

                # 确认 _generate_content 直调也会抛出 TokenBudgetExceeded
                with self.assertRaises(TokenBudgetExceeded):
                    await llm._generate_content(
                        model="test-model",
                        contents="test",
                        config=None,
                        task_type="chat",
                        priority=BudgetPriority.GROUP,
                        max_output_tokens=200,
                    )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
