"""LLM 报错诊断分类、密钥脱敏、logs 文件夹归档与主人 QQ 私聊告警单元测试。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

import websockets

import tests  # noqa: F401
from adapters.qq import build_qq_adapter
from core.brain import BotBrain
from core.config import Settings
from core.llm_error_reporter import (
    LLMErrorEvent,
    LLMErrorReporter,
    classify_llm_error,
    sanitize_error_text,
)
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


if __name__ == "__main__":
    unittest.main()
