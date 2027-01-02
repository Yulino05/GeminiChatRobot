"""LLM 报错诊断分类、密钥脱敏、logs 文件夹归档与主人 QQ 私聊告警单元测试。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

import httpx
import websockets

import tests  # noqa: F401
from adapters.qq import build_qq_adapter
from core.brain import BotBrain
from core.config import Settings
from core.llm import ModelGateway
from core.llm_error_reporter import (
    LLMErrorEvent,
    LLMErrorReporter,
    classify_llm_error,
    sanitize_error_text,
)
from core.llm_providers import (
    EmbeddingResponse,
    LLMRequest,
    LLMResponse,
    ModelSlot,
    ProviderAttempt,
    ProviderCapabilities,
    ProviderCapability,
    ProviderError,
    ProviderRouter,
    RoutedProviderError,
)
from core.memory import MemoryStore
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    seal_fixture_instance,
)


class TestLLMErrorReporter(unittest.IsolatedAsyncioTestCase):
    def test_error_classification_and_secret_redaction(self) -> None:
        cat_429, _ = classify_llm_error(RuntimeError("429 RESOURCE_EXHAUSTED: Quota exceeded"))
        self.assertIn("429", cat_429)

        cat_401, _ = classify_llm_error(RuntimeError("400 API_KEY_INVALID: API key not valid"))
        self.assertIn("API Key", cat_401)

        cat_timeout, _ = classify_llm_error(TimeoutError("Request timed out"))
        self.assertIn("超时", cat_timeout)

        cat_503, _ = classify_llm_error(RuntimeError("503 UNAVAILABLE: model overloaded"))
        self.assertIn("5xx", cat_503)

        cat_unknown, advice_unknown = classify_llm_error(
            ProviderError("unknown_error", "Gemini 调用发生未分类异常")
        )
        self.assertEqual(cat_unknown, "模型调用发生未分类异常")
        self.assertIn("脱敏根因摘要", advice_unknown)

        secret = "MyCustomSecretKey_99887766"
        google_key = "AIzaSyD1234567890abcdefghijklmnop"
        dirty = f"Error calling https://example.com?key={secret} with {google_key} and {secret}"
        cleaned = sanitize_error_text(dirty, api_key=secret)
        self.assertNotIn(secret, cleaned)
        self.assertNotIn(google_key, cleaned)
        self.assertIn("REDACTED", cleaned)

    async def test_log_archiving_and_cooldown_merging(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            logs_dir = Path(tmpdir) / "logs"
            notified_events: list[LLMErrorEvent] = []
            cooldown_box = [10.0]

            async def _on_notify(ev: LLMErrorEvent) -> bool:
                notified_events.append(ev)
                return True

            reporter = LLMErrorReporter(
                logs_dir=logs_dir,
                get_api_key=lambda: "AIzaSyTestSecretKey1234567890",
                is_notify_enabled=lambda: True,
                get_notify_cooldown=lambda: cooldown_box[0],
                notify_callback=_on_notify,
            )

            # 连续 3 次同类 429 报错：日志必须全量记录 3 条，但私聊仅推送第 1 条
            for i in range(3):
                try:
                    raise RuntimeError(
                        f"429 RESOURCE_EXHAUSTED #{i + 1} key=AIzaSyTestSecretKey1234567890"
                    )
                except RuntimeError as exc:
                    reporter.report_error(
                        operation="对话回复",
                        model="gemini-3.5-flash-lite",
                        exc=exc,
                        session_id="qq:group:100001",
                    )

            await reporter.flush_pending_notifications()
            self.assertEqual(reporter.total_errors, 3)
            self.assertEqual(len(notified_events), 1)
            self.assertEqual(notified_events[0].suppressed_since_last, 0)

            # 不同分类报错（超时）不受 429 冷却阻塞，应立即推送
            try:
                raise TimeoutError("ReadTimeout via proxy")
            except TimeoutError as exc:
                reporter.report_error(
                    operation="对话回复",
                    model="gemini-3.5-flash-lite",
                    exc=exc,
                    session_id="qq:group:100001",
                )
            await reporter.flush_pending_notifications()
            self.assertEqual(len(notified_events), 2)

            # 冷却结束后再次触发 429，应推送并携带之前折叠的 2 次计数
            cooldown_box[0] = 0.0
            try:
                raise RuntimeError("429 RESOURCE_EXHAUSTED #4")
            except RuntimeError as exc:
                reporter.report_error(
                    operation="对话回复",
                    model="gemini-3.5-flash-lite",
                    exc=exc,
                    session_id="qq:group:100001",
                )
            await reporter.flush_pending_notifications()
            self.assertEqual(len(notified_events), 3)
            self.assertEqual(notified_events[-1].suppressed_since_last, 2)
            dm_text = reporter.format_owner_dm(notified_events[-1])
            self.assertIn("另有 2 次同类报错已合并", dm_text)

            # 校验 logs/ 下的两个归档文件均已生成且无明文密钥
            self.assertTrue(reporter.error_log_path.is_file())
            self.assertTrue(reporter.error_jsonl_path.is_file())
            log_text = reporter.error_log_path.read_text(encoding="utf-8")
            self.assertNotIn("AIzaSyTestSecretKey1234567890", log_text)
            self.assertIn("堆栈详情:", log_text)

            jsonl_lines = reporter.error_jsonl_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(jsonl_lines), 5)
            parsed_first = json.loads(jsonl_lines[0])
            self.assertEqual(parsed_first["session_id"], "qq:group:100001")
            self.assertIn("429", parsed_first["category"])

    async def test_end_to_end_qq_private_owner_alert_when_llm_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            group_id = 888001
            owner_qq = 10000001
            self_qq = 999999
            fake_secret = "AIzaSySuperSecretOwnerTestKey987654321"

            prompts_dir = tmp / "prompts"
            prompts_dir.mkdir()
            (prompts_dir / "persona.md").write_text("你是极其猫。", encoding="utf-8")
            (prompts_dir / "summary_prompt.md").write_text("请总结。", encoding="utf-8")
            (prompts_dir / "changelog.md").write_text(
                "## v0.2.1 | 2026-12-24 | 测试\n- 测试\n", encoding="utf-8"
            )
            (tmp / "stickers").mkdir()
            (tmp / "knowledge").mkdir()
            logs_dir = tmp / "logs"

            recorded_actions: list[dict[str, Any]] = []
            server_ready = asyncio.Event()
            active_ws: list[Any] = []
            seq = 3000

            async def mock_ws(ws: Any) -> None:
                active_ws.append(ws)
                await ws.send(
                    json.dumps(
                        {
                            "time": int(time.time()),
                            "self_id": self_qq,
                            "post_type": "meta_event",
                            "meta_event_type": "lifecycle",
                            "sub_type": "connect",
                        }
                    )
                )
                server_ready.set()
                try:
                    async for raw in ws:
                        nonlocal seq
                        req = json.loads(raw)
                        seq += 1
                        await ws.send(
                            json.dumps(
                                {
                                    "status": "ok",
                                    "retcode": 0,
                                    "data": {"message_id": seq},
                                    "echo": req.get("echo"),
                                }
                            )
                        )
                        recorded_actions.append(req)
                except websockets.exceptions.ConnectionClosed:
                    pass

            async with websockets.serve(mock_ws, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                env_file = tmp / ".env"
                env_file.write_text(
                    "\n".join(
                        [
                            f"NAPCAT_WS_URL=ws://127.0.0.1:{port}",
                            f"GEMINI_API_KEY={fake_secret}",
                            "BOT_NAME=极其猫",
                            "COMMAND_PREFIX=暮暮",
                            f"ALLOWED_GROUPS={group_id}",
                            f"ALLOWED_PRIVATE_USERS={owner_qq}",
                            f"OWNER_QQ={owner_qq}",
                            "REPLY_DELAY_SECONDS=0-0",
                            "MESSAGE_DEBOUNCE_SECONDS=0.05",
                            "STICKER_REPLY_PROBABILITY=0.0",
                            "ENABLE_AI_ACTION_TOOLS=false",
                            "KB_AUTO_SEARCH=false",
                            "LLM_ERROR_NOTIFY_OWNER=true",
                            "LLM_ERROR_NOTIFY_COOLDOWN_SECONDS=60",
                        ]
                    ),
                    encoding="utf-8",
                )
                instances_dir = tmp / "instances"
                brain: BotBrain | None = None
                adapter: Any = None
                runner: asyncio.Task[Any] | None = None

                try:
                    seal_fixture_instance(instances_dir)
                    cfg = Settings(
                        env_path=env_file,
                        knowledge_db_path=tmp / "knowledge.db",
                        personas_dir=FIXTURE_PERSONAS_DIR,
                        instances_dir=instances_dir,
                        active_instance_id=FIXTURE_INSTANCE_ID,
                        summary_prompt_path=prompts_dir / "summary_prompt.md",
                        changelog_path=prompts_dir / "changelog.md",
                        stickers_dir=tmp / "stickers",
                        knowledge_dir=tmp / "knowledge",
                        logs_dir=logs_dir,
                    )
                    brain = BotBrain(cfg)

                    # 模拟底层 Gemini 客户端抛出 429 异常（含密钥串以验证脱敏）
                    def _failing_client():
                        raise RuntimeError(f"429 RESOURCE_EXHAUSTED for key {fake_secret}")

                    object.__setattr__(brain.llm, "_get_client", _failing_client)
                    adapter = build_qq_adapter(cfg, brain)
                    runner = asyncio.create_task(adapter.run_forever())

                    await asyncio.wait_for(server_ready.wait(), timeout=5.0)
                    event = {
                        "time": int(time.time()),
                        "self_id": self_qq,
                        "post_type": "message",
                        "message_type": "group",
                        "sub_type": "normal",
                        "message_id": 501,
                        "group_id": group_id,
                        "user_id": 200001,
                        "sender": {"user_id": 200001, "nickname": "群友甲"},
                        "message": [
                            {"type": "at", "data": {"qq": str(self_qq)}},
                            {"type": "text", "data": {"text": " 在吗"}},
                        ],
                        "raw_message": "在吗",
                    }
                    await active_ws[0].send(json.dumps(event, ensure_ascii=False))

                    # 应收到 2 条动作：1 条私聊给主人告警 (send_private_msg) + 1 条群内兜底安抚 (send_group_msg)
                    deadline = time.monotonic() + 5.0
                    while len(recorded_actions) < 2 and time.monotonic() < deadline:
                        await asyncio.sleep(0.04)

                    self.assertGreaterEqual(len(recorded_actions), 2)
                    priv_msgs = [
                        a for a in recorded_actions if a.get("action") == "send_private_msg"
                    ]
                    grp_msgs = [a for a in recorded_actions if a.get("action") == "send_group_msg"]
                    self.assertEqual(len(priv_msgs), 1)
                    self.assertEqual(len(grp_msgs), 1)

                    priv_params = priv_msgs[0]["params"]
                    self.assertEqual(priv_params["user_id"], owner_qq)
                    dm_body = "".join(
                        s["data"]["text"] for s in priv_params["message"] if s["type"] == "text"
                    )
                    self.assertIn("LLM 报错告警", dm_body)
                    self.assertIn("429", dm_body)
                    self.assertIn("qq:group:888001", dm_body)
                    self.assertNotIn(fake_secret, dm_body)

                    self.assertTrue((logs_dir / "llm_errors.log").is_file())
                    self.assertTrue((logs_dir / "llm_errors.jsonl").is_file())
                finally:
                    if runner is not None:
                        runner.cancel()
                        try:
                            await runner
                        except asyncio.CancelledError:
                            pass
                    if adapter is not None:
                        await adapter.close()
                    if brain is not None:
                        await brain.shutdown()
                    clear_readonly_tree(tmp)

    async def test_dedup_key_isolates_provider_and_capability(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            logs_dir = Path(td) / "logs"
            notified: list[LLMErrorEvent] = []

            async def _on_notify(ev: LLMErrorEvent) -> bool:
                notified.append(ev)
                return True

            reporter = LLMErrorReporter(
                logs_dir=logs_dir,
                is_notify_enabled=lambda: True,
                get_notify_cooldown=lambda: 120.0,
                notify_callback=_on_notify,
            )

            err1 = ProviderError(
                "server_error", "upstream down", provider="gemini", capability="chat"
            )
            err2 = ProviderError(
                "server_error", "upstream down", provider="gemini", capability="chat"
            )
            err_other_provider = ProviderError(
                "server_error", "upstream down", provider="openai_compat", capability="chat"
            )
            err_other_cap = ProviderError(
                "server_error", "upstream down", provider="gemini", capability="embedding"
            )

            reporter.report_error(operation="对话回复", model="gemini-m", exc=err1)
            # 相同 (provider, capability, operation, category) 在冷却期内合并抑制
            reporter.report_error(operation="对话回复", model="gemini-m", exc=err2)
            # 不同 provider 独立桶 -> 立即告警
            reporter.report_error(operation="对话回复", model="compat-m", exc=err_other_provider)
            # 不同 capability 独立桶 -> 立即告警
            reporter.report_error(operation="对话回复", model="gemini-emb", exc=err_other_cap)

            await reporter.flush_pending_notifications()
            self.assertEqual(len(notified), 3)
            self.assertEqual(
                [(ev.provider, ev.capability) for ev in notified],
                [
                    ("gemini", "chat"),
                    ("openai_compat", "chat"),
                    ("gemini", "embedding"),
                ],
            )

    async def test_failover_success_suppresses_owner_dm_and_total_failure_emits_single_sanitized_alert(
        self,
    ) -> None:
        class _SwitchProvider:
            def __init__(
                self,
                name: str,
                *,
                model: str,
                fail_exc: BaseException | None = None,
                reply: str = "ok",
            ) -> None:
                self._name = name
                self._model = model
                self._fail_exc = fail_exc
                self._reply = reply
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
                del slot
                return explicit_model or self._model

            async def generate(self, request: LLMRequest) -> LLMResponse:
                del request
                if self._fail_exc is not None:
                    raise self._fail_exc
                return LLMResponse(
                    text=self._reply,
                    usage={"prompt_token_count": 10, "candidates_token_count": 5},
                    provider=self._name,
                    model=self._model,
                )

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
                raise NotImplementedError

            async def aclose(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            logs_dir = root / "logs"
            env = root / ".env"
            env.write_text(
                "GEMINI_API_KEY=AIzaSyPrimarySecretKey1234567890\n"
                "OPENAI_COMPAT_API_KEY=sk-FallbackSecretKey9876543210\n",
                encoding="utf-8",
            )
            settings = Settings(env_path=env, logs_dir=logs_dir)
            store = MemoryStore(root / "budget.db")
            try:
                notified: list[LLMErrorEvent] = []

                async def _on_notify(ev: LLMErrorEvent) -> bool:
                    notified.append(ev)
                    return True

                reporter = LLMErrorReporter(
                    logs_dir=logs_dir,
                    get_api_key=lambda: settings.gemini_api_key,
                    get_extra_secrets=lambda: (settings.openai_compat_api_key,),
                    is_notify_enabled=lambda: True,
                    get_notify_cooldown=lambda: 60.0,
                    notify_callback=_on_notify,
                )

                # 1) 直接调用 report_error(..., failover_succeeded=True) 绝不发主人私聊告警
                reporter.report_error(
                    operation="对话回复",
                    model="gemini-chat",
                    exc=ProviderError(
                        "server_error",
                        "primary 503",
                        provider="gemini",
                        capability=ProviderCapability.CHAT,
                    ),
                    failover_succeeded=True,
                )
                await reporter.flush_pending_notifications()
                self.assertEqual(len(notified), 0)

                # 2) 主败备成经 ModelGateway -> 正常返回备用回复，0 告警通知
                failover_ok_router = ProviderRouter(
                    primary=_SwitchProvider(
                        "gemini",
                        model="gemini-chat",
                        fail_exc=ProviderError(
                            "server_error",
                            "Gemini 503",
                            provider="gemini",
                            model="gemini-chat",
                            capability=ProviderCapability.CHAT,
                        ),
                    ),
                    fallback=_SwitchProvider(
                        "openai_compat",
                        model="compat-chat",
                        reply="备用接管成功",
                    ),
                )
                llm_ok = ModelGateway(
                    settings,
                    error_reporter=reporter,
                    budget_store=store.token_budget,
                    router=failover_ok_router,
                )
                reply_ok = await llm_ok.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="群友甲",
                    current_content="你好",
                )
                await reporter.flush_pending_notifications()
                self.assertEqual(reply_ok.text, "备用接管成功")
                self.assertEqual(len(notified), 0)

                # 3) 主备全失败 -> 仅发 ONE 条脱敏合并告警，零密钥/Cookie/提示词泄漏
                total_fail_router = ProviderRouter(
                    primary=_SwitchProvider(
                        "gemini",
                        model="gemini-chat",
                        fail_exc=ProviderError(
                            "server_error",
                            "primary fail AIzaSyPrimarySecretKey1234567890 cookie=SESSDATA=bad",
                            provider="gemini",
                            model="gemini-chat",
                            capability=ProviderCapability.CHAT,
                        ),
                    ),
                    fallback=_SwitchProvider(
                        "openai_compat",
                        model="compat-chat",
                        fail_exc=ProviderError(
                            "timeout",
                            "fallback timeout Bearer sk-FallbackSecretKey9876543210",
                            provider="openai_compat",
                            model="compat-chat",
                            capability=ProviderCapability.CHAT,
                        ),
                    ),
                )
                llm_fail = ModelGateway(
                    settings,
                    error_reporter=reporter,
                    budget_store=store.token_budget,
                    router=total_fail_router,
                )
                await llm_fail.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="群友甲",
                    current_content="绝密用户提问内容PROMPT_SECRET_DO_NOT_LEAK",
                    session_id="qq:group:100001",
                )
                await reporter.flush_pending_notifications()
                self.assertEqual(len(notified), 1)
                ev = notified[0]
                self.assertEqual(ev.provider, "gemini+openai_compat")
                self.assertEqual(ev.capability, "chat")
                self.assertIn("gemini", ev.summary)
                self.assertIn("openai_compat", ev.summary)
                dm_text = reporter.format_owner_dm(ev)
                log_text = reporter.error_log_path.read_text(encoding="utf-8")
                jsonl_text = reporter.error_jsonl_path.read_text(encoding="utf-8")
                combined = "\n".join([dm_text, log_text, jsonl_text])
                for secret in (
                    "AIzaSyPrimarySecretKey1234567890",
                    "sk-FallbackSecretKey9876543210",
                    "SESSDATA=bad",
                    "PROMPT_SECRET_DO_NOT_LEAK",
                ):
                    self.assertNotIn(secret, combined)
            finally:
                store.close()

    async def test_provider_error_logs_sanitized_cause_triple_without_raw_traceback_or_paths(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            logs_dir = Path(td) / "logs"
            secret = "AIzaSyCauseTripleSecretKey987654321"
            reporter = LLMErrorReporter(
                logs_dir=logs_dir,
                get_api_key=lambda: secret,
                is_notify_enabled=lambda: False,
            )

            def _raise_nested_provider_error() -> RoutedProviderError:
                def _inner_transport_failure() -> None:
                    raw_msg = (
                        f"Server disconnected at https://generativelanguage.googleapis.com/v1/models"
                        f"?key={secret}&token=raw_query_secret_xyz&alt=sse\n"
                        f"local path D:\\Desktop\\secret_user\\GeminiChatRobot\\file.py "
                        f"and /Users/alice/private/key.pem\n"
                        f"RAW_UPSTREAM_BODY_MARKER_" + ("X" * 240)
                    )
                    raise httpx.RemoteProtocolError(raw_msg)

                try:
                    _inner_transport_failure()
                except httpx.RemoteProtocolError as raw_exc:
                    try:
                        raise ProviderError(
                            "unknown_error",
                            "Gemini 调用发生未分类异常",
                            provider="gemini",
                            capability=ProviderCapability.CHAT,
                            model="gemini-m",
                        ) from raw_exc
                    except ProviderError as provider_err:
                        return RoutedProviderError(
                            provider_err,
                            attempts=(
                                ProviderAttempt(
                                    provider="gemini",
                                    model="gemini-m",
                                    capability="chat",
                                    succeeded=False,
                                    error_category="unknown_error",
                                    safe_message=provider_err.safe_message,
                                ),
                            ),
                        )
                raise AssertionError("unreachable")

            routed_err = _raise_nested_provider_error()
            ev = reporter.report_error(
                operation="对话回复",
                model="gemini-m",
                exc=routed_err,
            )

            self.assertEqual(ev.cause_type, "RemoteProtocolError")
            self.assertIn(":_inner_transport_failure:", ev.cause_site)
            self.assertNotIn(":\\", ev.cause_site)
            self.assertNotIn("/", ev.cause_site)
            self.assertNotIn("Desktop", ev.cause_site)
            self.assertLessEqual(len(ev.cause_summary), 120)
            self.assertNotIn("\n", ev.cause_summary)
            self.assertNotIn("\r", ev.cause_summary)
            self.assertNotIn(secret, ev.cause_summary)
            self.assertNotIn("raw_query_secret_xyz", ev.cause_summary)
            self.assertNotIn("?key=", ev.cause_summary)
            self.assertNotIn("alt=sse", ev.cause_summary)
            self.assertNotIn("D:\\Desktop", ev.cause_summary)
            self.assertNotIn("/Users/alice", ev.cause_summary)
            self.assertNotIn("RAW_UPSTREAM_BODY_MARKER_", ev.cause_summary)

            log_text = reporter.error_log_path.read_text(encoding="utf-8")
            jsonl_text = reporter.error_jsonl_path.read_text(encoding="utf-8")
            self.assertIn("cause_type=RemoteProtocolError", log_text)
            self.assertIn("cause_site=", log_text)
            self.assertIn("cause_summary=", log_text)
            self.assertNotIn("Traceback (most recent call last):", log_text)
            self.assertNotIn('File "', log_text)
            for forbidden in (
                secret,
                "raw_query_secret_xyz",
                "alt=sse",
                "D:\\Desktop",
                "/Users/alice",
                "RAW_UPSTREAM_BODY_MARKER_",
            ):
                self.assertNotIn(forbidden, log_text)
                self.assertNotIn(forbidden, jsonl_text)

            parsed = json.loads(jsonl_text.strip().splitlines()[-1])
            self.assertEqual(parsed["cause_type"], "RemoteProtocolError")
            self.assertEqual(parsed["cause_site"], ev.cause_site)
            self.assertEqual(parsed["cause_summary"], ev.cause_summary)

    async def test_notify_failure_or_exception_logs_warning_and_rolls_back_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            logs_dir = Path(td) / "logs"
            mode = ["return_false"]
            attempts: list[str] = []

            async def _notify(ev: LLMErrorEvent) -> bool:
                attempts.append(ev.error_id)
                if mode[0] == "return_false":
                    return False
                if mode[0] == "raise":
                    raise RuntimeError("qq offline")
                return True

            reporter = LLMErrorReporter(
                logs_dir=logs_dir,
                is_notify_enabled=lambda: True,
                get_notify_cooldown=lambda: 120.0,
                notify_callback=_notify,
            )

            # 1) 回调返回 False -> 记 WARNING 并回滚冷却，紧接着第 2 次报错可立即再次推送
            with self.assertLogs("core.llm_error_reporter", level="WARNING") as warn_false:
                reporter.report_error(
                    operation="对话回复",
                    model="gemini-m",
                    exc=ProviderError("timeout", "timed out", provider="gemini", capability="chat"),
                )
                await reporter.flush_pending_notifications()
            self.assertTrue(any("未送达" in line for line in warn_false.output))

            # 2) 回调抛异常 -> 记 WARNING 并回滚冷却，第 3 次报错可立即再次推送
            mode[0] = "raise"
            with self.assertLogs("core.llm_error_reporter", level="WARNING") as warn_exc:
                reporter.report_error(
                    operation="对话回复",
                    model="gemini-m",
                    exc=ProviderError("timeout", "timed out", provider="gemini", capability="chat"),
                )
                await reporter.flush_pending_notifications()
            self.assertTrue(any("失败" in line for line in warn_exc.output))

            # 3) 第 3 次发送成功 -> 正常占据冷却槽，第 4 次在冷却期内被抑制
            mode[0] = "ok"
            reporter.report_error(
                operation="对话回复",
                model="gemini-m",
                exc=ProviderError("timeout", "timed out", provider="gemini", capability="chat"),
            )
            await reporter.flush_pending_notifications()
            reporter.report_error(
                operation="对话回复",
                model="gemini-m",
                exc=ProviderError("timeout", "timed out", provider="gemini", capability="chat"),
            )
            await reporter.flush_pending_notifications()

            self.assertEqual(len(attempts), 3)

    async def test_concurrent_late_notify_failure_does_not_clobber_newer_cooldown_slot(
        self,
    ) -> None:
        async def _run_case(late_mode: str) -> None:
            with tempfile.TemporaryDirectory() as td:
                logs_dir = Path(td) / "logs"
                cooldown_box = [60.0]
                first_entered = asyncio.Event()
                release_first = asyncio.Event()
                calls: list[str] = []

                async def _notify(ev: LLMErrorEvent) -> bool:
                    calls.append(ev.error_id)
                    if len(calls) == 1:
                        first_entered.set()
                        await release_first.wait()
                        if late_mode == "raise":
                            raise RuntimeError("late network failure")
                        return False
                    return True

                reporter = LLMErrorReporter(
                    logs_dir=logs_dir,
                    is_notify_enabled=lambda: True,
                    get_notify_cooldown=lambda: cooldown_box[0],
                    notify_callback=_notify,
                )

                # 事件 1 占位并挂起在慢回调中
                ev1 = reporter.report_error(
                    operation="对话回复",
                    model="gemini-m",
                    exc=ProviderError("server_error", "err1", provider="gemini", capability="chat"),
                )
                await asyncio.wait_for(first_entered.wait(), timeout=2.0)

                # 冷却到期后事件 2 到达，接管冷却槽并成功发送
                cooldown_box[0] = 0.0
                ev2 = reporter.report_error(
                    operation="对话回复",
                    model="gemini-m",
                    exc=ProviderError("server_error", "err2", provider="gemini", capability="chat"),
                )
                # 等待事件 2 回调完成（事件 1 仍在挂起）
                for _ in range(50):
                    if len(calls) >= 2:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(calls, [ev1.error_id, ev2.error_id])

                # 恢复长冷却窗口，再放行事件 1 延迟失败：CAS 校验应跳过回滚，不覆盖事件 2 的槽位
                cooldown_box[0] = 120.0
                with self.assertLogs("core.llm_error_reporter", level="WARNING") as warn_logs:
                    release_first.set()
                    await reporter.flush_pending_notifications()
                self.assertTrue(any("跳过回滚" in line for line in warn_logs.output))

                # 事件 3 立即到达，应仍受事件 2 的冷却保护而被合并抑制，不重复触发回调
                reporter.report_error(
                    operation="对话回复",
                    model="gemini-m",
                    exc=ProviderError("server_error", "err3", provider="gemini", capability="chat"),
                )
                await reporter.flush_pending_notifications()
                self.assertEqual(calls, [ev1.error_id, ev2.error_id])

        for mode in ("return_false", "raise"):
            with self.subTest(late_mode=mode):
                await _run_case(mode)


if __name__ == "__main__":
    unittest.main()
