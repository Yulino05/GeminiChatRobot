"""端到端本地联调测试：模拟 OneBot v11 WebSocket <-> NapCatAdapter <-> BotBrain 全链路。

使用临时目录、随机回环端口与确定性 Stub LLM，不触碰生产数据库、不消耗 API 额度。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any

import websockets
from PIL import Image

import tests  # noqa: F401
from actions import AI_ACTION_TOOL_NAME
from adapters.qq import build_qq_adapter
from core.brain import BotBrain
from core.config import Settings
from core.llm import ChatReplyResult, ToolCallRequest
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    seal_fixture_instance,
)


class TestEndToEndWebSocket(unittest.IsolatedAsyncioTestCase):
    async def test_full_napcat_websocket_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            group_id = 888001
            owner_id = 10000001
            user_a = 200001
            user_b = 200002
            self_id = 999999

            # 构建完全自包含的临时测试资产，避免依赖外部运行时状态
            stickers_dir = tmp / "stickers"
            stickers_dir.mkdir()
            Image.new("RGB", (48, 48), (255, 210, 80)).save(
                stickers_dir / "01_元气招手_😄.png", format="PNG"
            )
            Image.new("RGB", (48, 48), (255, 70, 70)).save(
                stickers_dir / "24_气到消音_🤬.png", format="PNG"
            )

            prompts_dir = tmp / "prompts"
            prompts_dir.mkdir()
            (prompts_dir / "persona.md").write_text("你是极其猫。", encoding="utf-8")
            (prompts_dir / "summary_prompt.md").write_text("请总结聊天。", encoding="utf-8")
            (prompts_dir / "catchphrases.txt").write_text("喵呜~\n", encoding="utf-8")
            (prompts_dir / "memes.txt").write_text("30k | 断线报错 | 静默\n", encoding="utf-8")
            (prompts_dir / "attention_keywords.txt").write_text(
                "星际公民 | 0.4\n", encoding="utf-8"
            )
            (prompts_dir / "changelog.md").write_text(
                "## v0.2.1 | 2026-12-24 | 测试版本\n- 模块化测试套件拆分\n",
                encoding="utf-8",
            )
            (prompts_dir / "keyword_stickers.txt").write_text(
                "攻击 | 24 | 当群友让你攻击某位群友时调用\n",
                encoding="utf-8",
            )
            kb_dir = tmp / "knowledge"
            kb_dir.mkdir()

            recorded_actions: list[dict[str, Any]] = []
            server_ws_ready = asyncio.Event()
            active_ws: list[Any] = []
            reply_seq = 5000

            async def mock_handler(ws: Any) -> None:
                active_ws.append(ws)
                await ws.send(
                    json.dumps(
                        {
                            "time": int(time.time()),
                            "self_id": self_id,
                            "post_type": "meta_event",
                            "meta_event_type": "lifecycle",
                            "sub_type": "connect",
                        }
                    )
                )
                server_ws_ready.set()
                try:
                    async for raw in ws:
                        nonlocal reply_seq
                        req = json.loads(raw)
                        recorded_actions.append(req)
                        reply_seq += 1
                        await ws.send(
                            json.dumps(
                                {
                                    "status": "ok",
                                    "retcode": 0,
                                    "data": {"message_id": reply_seq},
                                    "echo": req.get("echo"),
                                }
                            )
                        )
                except websockets.exceptions.ConnectionClosed:
                    pass

            async with websockets.serve(mock_handler, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                env_file = tmp / ".env"
                env_file.write_text(
                    "\n".join(
                        [
                            f"NAPCAT_WS_URL=ws://127.0.0.1:{port}",
                            "GEMINI_API_KEY=local-stub-key",
                            "BOT_NAME=极其猫",
                            "BOT_ALIASES=极其猫,暮暮",
                            "COMMAND_PREFIX=暮暮",
                            f"ALLOWED_GROUPS={group_id}",
                            f"ALLOWED_PRIVATE_USERS={owner_id}",
                            f"OWNER_QQ={owner_id}",
                            f"ADMIN_USERS={owner_id}",
                            "GROUP_COOLDOWN_SECONDS=0",
                            "DIRECT_COOLDOWN_SECONDS=0",
                            "REPLY_DELAY_SECONDS=0-0",
                            "FOLLOWUP_DELAY_SECONDS=0-0",
                            "MESSAGE_DEBOUNCE_SECONDS=0.08",
                            "FOLLOWUP_DEBOUNCE_SECONDS=0.05",
                            "RANDOM_REPLY_PROBABILITY=0.0",
                            "REPEAT_PLUS_ONE_PROBABILITY=1.0",
                            "STICKER_REPLY_PROBABILITY=1.0",
                            "SPLIT_REPLY_BUBBLES=true",
                            "MAX_REPLY_BUBBLES=3",
                            "ALLOW_AMBIENT_PASS=true",
                            "ENABLE_AI_ACTION_TOOLS=true",
                            "KB_AUTO_SEARCH=false",
                            "AUTO_PROFILE_GROWTH=false",
                            "ENABLE_OWNER_MEMORY=true",
                        ]
                    ),
                    encoding="utf-8",
                )

                instances_dir = tmp / "instances"
                brain: BotBrain | None = None
                adapter: Any = None
                runner_task: asyncio.Task[Any] | None = None

                try:
                    seal_fixture_instance(instances_dir)
                    cfg = Settings(
                        env_path=env_file,
                        knowledge_db_path=tmp / "knowledge_e2e.db",
                        personas_dir=FIXTURE_PERSONAS_DIR,
                        instances_dir=instances_dir,
                        active_instance_id=FIXTURE_INSTANCE_ID,
                        summary_prompt_path=prompts_dir / "summary_prompt.md",
                        catchphrases_path=prompts_dir / "catchphrases.txt",
                        memes_path=prompts_dir / "memes.txt",
                        attention_keywords_path=prompts_dir / "attention_keywords.txt",
                        changelog_path=prompts_dir / "changelog.md",
                        keyword_stickers_path=prompts_dir / "keyword_stickers.txt",
                        stickers_dir=stickers_dir,
                        knowledge_dir=kb_dir,
                    )

                    brain = BotBrain(cfg)
                    # 消除测试对本地挂钟休眠时段 [1, 8) 的时间依赖，确保 24 小时稳定可复现
                    brain.state_engine.knobs = replace(brain.state_engine.knobs, sleep_hours=(0, 0))
                    llm_calls: list[dict[str, Any]] = []
                    next_reply_queue: list[ChatReplyResult] = []

                    async def stub_chat_reply(**kwargs: Any) -> ChatReplyResult:
                        llm_calls.append(kwargs)
                        if next_reply_queue:
                            return next_reply_queue.pop(0)
                        return ChatReplyResult(text="默认测试回复喵~")

                    object.__setattr__(brain.llm, "chat_reply_with_tools", stub_chat_reply)
                    adapter = build_qq_adapter(cfg, brain)
                    runner_task = asyncio.create_task(adapter.run_forever())

                    async def wait_actions(expected_min: int, timeout: float = 4.0) -> None:
                        deadline = time.monotonic() + timeout
                        while len(recorded_actions) < expected_min:
                            if time.monotonic() > deadline:
                                self.fail(
                                    f"等待动作超时: 期望 >= {expected_min}, 实际 {len(recorded_actions)}"
                                )
                            await asyncio.sleep(0.03)

                    def action_text(act: dict[str, Any]) -> str:
                        segs = (act.get("params") or {}).get("message") or []
                        return "".join(
                            str(s.get("data", {}).get("text", ""))
                            for s in segs
                            if isinstance(s, dict) and s.get("type") == "text"
                        )

                    def action_has_image(act: dict[str, Any]) -> bool:
                        segs = (act.get("params") or {}).get("message") or []
                        return any(isinstance(s, dict) and s.get("type") == "image" for s in segs)

                    def action_at_qqs(act: dict[str, Any]) -> list[str]:
                        segs = (act.get("params") or {}).get("message") or []
                        return [
                            str(s.get("data", {}).get("qq", ""))
                            for s in segs
                            if isinstance(s, dict) and s.get("type") == "at"
                        ]

                    msg_id_counter = 100

                    async def send_group(
                        uid: int,
                        nick: str,
                        text: str,
                        at_bot: bool = False,
                        msg_id: int | None = None,
                    ) -> int:
                        nonlocal msg_id_counter
                        if msg_id is None:
                            msg_id_counter += 1
                            msg_id = msg_id_counter
                        segs: list[dict[str, Any]] = []
                        if at_bot:
                            segs.append({"type": "at", "data": {"qq": str(self_id)}})
                            segs.append({"type": "text", "data": {"text": f" {text}"}})
                        else:
                            segs.append({"type": "text", "data": {"text": text}})
                        event = {
                            "time": int(time.time()),
                            "self_id": self_id,
                            "post_type": "message",
                            "message_type": "group",
                            "sub_type": "normal",
                            "message_id": msg_id,
                            "group_id": group_id,
                            "user_id": uid,
                            "sender": {"user_id": uid, "nickname": nick, "card": nick},
                            "message": segs,
                            "raw_message": text,
                        }
                        await active_ws[0].send(json.dumps(event, ensure_ascii=False))
                        return msg_id

                    async def send_private(uid: int, nick: str, text: str) -> int:
                        nonlocal msg_id_counter
                        msg_id_counter += 1
                        event = {
                            "time": int(time.time()),
                            "self_id": self_id,
                            "post_type": "message",
                            "message_type": "private",
                            "sub_type": "friend",
                            "message_id": msg_id_counter,
                            "user_id": uid,
                            "sender": {"user_id": uid, "nickname": nick, "remark": nick},
                            "message": [{"type": "text", "data": {"text": text}}],
                            "raw_message": text,
                        }
                        await active_ws[0].send(json.dumps(event, ensure_ascii=False))
                        return msg_id_counter

                    await asyncio.wait_for(server_ws_ready.wait(), timeout=5.0)

                    # 1) 0 Token 斜杠指令路由
                    for cmd, expected_substr in [
                        ("暮暮 /帮助", "/总结"),
                        ("暮暮 /状态", "状态"),
                        ("暮暮 /更新日志", "v0.2.1"),
                        ("暮暮 /梗 学 测试热梗 本地联调用词 触发", "测试热梗"),
                        ("暮暮 /梗", "测试热梗"),
                        ("暮暮 /记住 喜欢开秃鹫号", "喜欢开秃鹫号"),
                        ("暮暮 /档案", "喜欢开秃鹫号"),
                    ]:
                        before = len(recorded_actions)
                        await send_group(owner_id, "主人", cmd)
                        await wait_actions(before + 1)
                        self.assertIn(expected_substr, action_text(recorded_actions[-1]))
                    self.assertEqual(len(llm_calls), 0)

                    # 2) 多气泡分段 + 表情包发送
                    before = len(recorded_actions)
                    next_reply_queue.append(
                        ChatReplyResult(text="第一条气泡来啦。\n第二条气泡接上~ [表情:元气招手]")
                    )
                    await send_group(user_a, "小明", "今天天气真好", at_bot=True)
                    await wait_actions(before + 3, timeout=6.0)
                    batch = recorded_actions[before:]
                    self.assertEqual(action_text(batch[0]), "第一条气泡来啦")
                    self.assertEqual(action_text(batch[1]), "第二条气泡接上~")
                    self.assertTrue(action_has_image(batch[2]))

                    # 3) 自然语言 Function Calling 互动表情包
                    brain.memory.upsert_user_profile(group_id, user_b, "小红", None)
                    before = len(recorded_actions)
                    next_reply_queue.append(
                        ChatReplyResult(
                            text="",
                            tool_calls=[
                                ToolCallRequest(
                                    name=AI_ACTION_TOOL_NAME,
                                    args={
                                        "action_name": "攻击",
                                        "target_qq": "小红",
                                        "comment": "接招吧喵~",
                                    },
                                )
                            ],
                        )
                    )
                    await send_group(user_a, "小明", "帮我教训一下小红", at_bot=True)
                    await wait_actions(before + 2, timeout=5.0)
                    tool_batch = recorded_actions[before:]
                    self.assertEqual(action_text(tool_batch[0]), "接招吧喵~")
                    self.assertTrue(action_has_image(tool_batch[1]))
                    self.assertIn(str(user_b), action_at_qqs(tool_batch[1]))

                    # 等待上一轮工具调用协程收尾释放会话锁
                    await asyncio.sleep(0.08)

                    # 4) +1 复读队形（0 Token，极小基础概率确保开启群插话开关但不误触发随机插嘴入队）
                    cfg.random_reply_probability = 1e-6
                    cfg.enable_attention_activation = False
                    before = len(recorded_actions)
                    llm_before = len(llm_calls)
                    await send_group(user_a, "小明", "好耶")
                    await asyncio.sleep(0.06)
                    await send_group(user_b, "小红", "好耶")
                    await wait_actions(before + 1, timeout=4.0)
                    self.assertEqual(action_text(recorded_actions[-1]), "好耶")
                    self.assertEqual(len(llm_calls), llm_before)
                    cfg.random_reply_probability = 0.0
                    cfg.enable_attention_activation = True

                    # 5) 静音/恢复 & 重复 message_id 去重
                    before = len(recorded_actions)
                    await send_group(owner_id, "主人", "暮暮 /静音")
                    await wait_actions(before + 1)
                    llm_before = len(llm_calls)
                    await send_group(user_a, "小明", "静音期间喊你", at_bot=True)
                    await asyncio.sleep(0.25)
                    self.assertEqual(len(llm_calls), llm_before)

                    before = len(recorded_actions)
                    await send_group(owner_id, "主人", "暮暮 /恢复")
                    await wait_actions(before + 1)

                    before = len(recorded_actions)
                    await send_group(owner_id, "主人", "暮暮 /帮助", msg_id=77777)
                    await wait_actions(before + 1)
                    await send_group(owner_id, "主人", "暮暮 /帮助", msg_id=77777)
                    await asyncio.sleep(0.2)
                    self.assertEqual(len(recorded_actions), before + 1)

                    # 6) 随机插话 [PASS] 静默跳过
                    cfg.random_reply_probability = 1.0
                    cfg.idle_reply_multiplier = 1.0
                    cfg.enable_attention_activation = False
                    before = len(recorded_actions)
                    llm_before = len(llm_calls)
                    next_reply_queue.append(ChatReplyResult(text="[PASS]"))
                    await send_group(user_a, "小明", "今天天气其实也就那样吧")
                    deadline = time.monotonic() + 3.0
                    while len(llm_calls) == llm_before and time.monotonic() < deadline:
                        await asyncio.sleep(0.05)
                    await asyncio.sleep(0.15)
                    self.assertEqual(len(llm_calls), llm_before + 1)
                    self.assertEqual(len(recorded_actions), before)
                    cfg.random_reply_probability = 0.0
                    cfg.enable_attention_activation = True

                    # 7) 主人深层记忆私聊写入 + 群内隐私过滤
                    before = len(recorded_actions)
                    await send_private(owner_id, "主人", "/主人记忆 记 私密 主人私下藏了小零食")
                    await wait_actions(before + 1)
                    before = len(recorded_actions)
                    await send_private(owner_id, "主人", "/主人记忆 记 12月24日是本地测试纪念日")
                    await wait_actions(before + 1)

                    before = len(recorded_actions)
                    await send_group(owner_id, "主人", "暮暮 /主人记忆")
                    await wait_actions(before + 1)
                    grp_mem_txt = action_text(recorded_actions[-1])
                    self.assertIn("本地测试纪念日", grp_mem_txt)
                    self.assertNotIn("小零食", grp_mem_txt)

                    before = len(recorded_actions)
                    await send_private(owner_id, "主人", "/主人记忆")
                    await wait_actions(before + 1)
                    priv_mem_txt = action_text(recorded_actions[-1])
                    self.assertIn("本地测试纪念日", priv_mem_txt)
                    self.assertIn("小零食", priv_mem_txt)
                finally:
                    if runner_task is not None:
                        runner_task.cancel()
                        try:
                            await runner_task
                        except asyncio.CancelledError:
                            pass
                    if adapter is not None:
                        await adapter.close()
                    if brain is not None:
                        await brain.shutdown()
                    clear_readonly_tree(tmp)


if __name__ == "__main__":
    unittest.main()
