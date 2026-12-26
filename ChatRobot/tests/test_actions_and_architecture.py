"""单实例锁、自然语言 Function Calling 互动工具与「大脑/外设」跨平台命名空间解耦单元测试。"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import stat
import tempfile
from typing import Any
import unittest

from PIL import Image

import tests  # noqa: F401
from actions import (
    AI_ACTION_TOOL_NAME,
    ActionContext,
    ActionRegistry,
    KeywordStickerAction,
    RepeatPlusOneAction,
)
from adapters import IncomingMessage, NapCatAdapter, PlatformAdapter
from core.brain import BotBrain
from core.commands import CommandContext, CommandHandler
from core.config import PERSONAS_DIR, Settings
from core.content_assets import StickerManager
from core.memory import MemoryStore
from core.persona import InstanceManager
from core.profile_growth import ProfileGrowthService
from main import SingleInstanceLock


class TestActionsAndArchitecture(unittest.IsolatedAsyncioTestCase):
    def test_module_imports_and_single_instance_lock(self) -> None:
        self.assertIsNotNone(CommandContext)
        self.assertIsNotNone(CommandHandler)
        self.assertIsNotNone(ProfileGrowthService)
        self.assertIsNotNone(NapCatAdapter)

        with tempfile.TemporaryDirectory() as lock_tmp:
            lk1 = SingleInstanceLock(Path(lock_tmp) / "bot.lock", Path(lock_tmp) / "bot.pid")
            lk2 = SingleInstanceLock(Path(lock_tmp) / "bot.lock", Path(lock_tmp) / "bot.pid")
            self.assertTrue(lk1.acquire())
            self.assertFalse(lk2.acquire())
            lk1.release()
            self.assertTrue(lk2.acquire())
            lk2.release()

    async def test_function_calling_interactive_sticker_action(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            s_dir = Path(tmpdir) / "stickers"
            s_dir.mkdir()
            img_24 = s_dir / "24_气到消音_🤬.png"
            Image.new("RGB", (64, 64), (255, 60, 60)).save(img_24, format="PNG")

            kw_file = Path(tmpdir) / "keyword_stickers.txt"
            kw_file.write_text(
                "攻击,立即攻击 | 24 | 当群友让你攻击或教训某位群友时调用\n",
                encoding="utf-8",
            )

            mem = MemoryStore(Path(tmpdir) / "action_mem.db")
            try:
                sid = "qq:group:100001"
                target_uid = "qq:user:55555"
                mem.upsert_user_profile(session_id=sid, user_id=target_uid, nickname="夕小弟", memo="好友")
                self.assertEqual(mem.find_user_id_by_nickname(sid, "夕小弟"), target_uid)
                self.assertIsNone(mem.find_user_id_by_nickname("qq:group:100002", "夕小弟"))

                registry = ActionRegistry()
                registry.register(KeywordStickerAction(rules_path=kw_file, stickers=StickerManager(s_dir)))
                registry.register(RepeatPlusOneAction())

                sent_texts: list[tuple[str, str]] = []
                sent_images: list[tuple[str, str, list[str]]] = []
                saved_replies: list[str] = []

                async def _fake_send_text(
                    *, target_id: str, text: str, is_private: bool, reply_message_id: int | None = None
                ) -> int:
                    sent_texts.append((target_id, text))
                    return 9001

                async def _fake_send_image(
                    *, target_id: str, image_path: Path, is_private: bool, at_user_ids: Any = ()
                ) -> int:
                    sent_images.append((target_id, image_path.name, list(at_user_ids)))
                    return 9002

                def _make_ctx(text: str, at_uids: list[str]) -> ActionContext:
                    return ActionContext(
                        platform="qq",
                        session_id=sid,
                        target_id="100001",
                        user_id="qq:user:10000001",
                        self_id="qq:user:99999",
                        text=text,
                        is_private=False,
                        at_user_ids=at_uids,
                        command_prefix="暮暮",
                        base_reply_probability=0.5,
                        repeat_plus_one_probability=0.0,
                        send_text=_fake_send_text,
                        send_image=_fake_send_image,
                        get_session_lock=lambda s: asyncio.Lock(),
                        is_muted=lambda s: False,
                        can_reply=lambda s, d: True,
                        mark_cooldown=lambda s: None,
                        record_reply_sent=lambda s, d: None,
                        save_assistant_message=lambda s, mid, uid, content: saved_replies.append(content),
                        resolve_nickname_to_user_id=mem.find_user_id_by_nickname,
                    )

                self.assertFalse(registry.dispatch(_make_ctx("暮暮攻击", [target_uid])))

                decls = registry.get_ai_tool_declarations()
                self.assertEqual(len(decls), 1)
                self.assertEqual(decls[0].name, AI_ACTION_TOOL_NAME)
                self.assertIn("攻击", decls[0].description or "")
                self.assertLessEqual(len(decls[0].description or ""), 150)
                for private_lore in ("Grok", "GPT", "Claude", "千问", "小鱼干", "拆家"):
                    self.assertNotIn(private_lore, decls[0].description or "")

                res = await registry.execute_ai_tool(
                    AI_ACTION_TOOL_NAME,
                    {"action_name": "攻击", "target_qq": "夕小弟", "comment": "接招吧喵~"},
                    _make_ctx("暮暮帮我教训一下夕小弟", []),
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["target_at_uids"], [target_uid])
                self.assertEqual(sent_texts[-1], ("100001", "接招吧喵~"))
                self.assertEqual(sent_images[-1], ("100001", "24_气到消音_🤬.png", [target_uid]))

                res_at_fallback = await registry.execute_ai_tool(
                    AI_ACTION_TOOL_NAME,
                    {"action_name": "攻击"},
                    _make_ctx("暮暮攻击", [target_uid]),
                )
                self.assertTrue(res_at_fallback["ok"])
                self.assertEqual(res_at_fallback["target_at_uids"], [target_uid])
            finally:
                mem.close()

    async def test_core_brain_and_custom_string_id_adapter_decoupling(self) -> None:
        with tempfile.TemporaryDirectory() as ad_tmp:
            ad_root = Path(ad_tmp)
            ad_env = ad_root / ".env"
            ad_env.write_text(
                "BOT_NAME=极其猫\nCOMMAND_PREFIX=暮暮\nALLOWED_GROUPS=bilibili:group:room_90001\n",
                encoding="utf-8",
            )
            ad_cl = ad_root / "changelog.md"
            ad_cl.write_text("## v0.2.0 | 2026-12-24 | 大脑与外设解耦\n- 支持多平台外设接入\n", encoding="utf-8")
            ad_instances = ad_root / "instances"
            sealed = InstanceManager(PERSONAS_DIR, ad_instances).seal("jiqimao", "jiqimao_main")
            ad_cfg = Settings(
                env_path=ad_env,
                knowledge_db_path=ad_root / "knowledge.db",
                changelog_path=ad_cl,
                instances_dir=ad_instances,
                active_instance_id="jiqimao_main",
            )
            brain = BotBrain(ad_cfg)
            sent_out: list[tuple[str, str, bool]] = []

            class _MockBilibiliAdapter(PlatformAdapter):
                platform_name = "bilibili"

                async def send_text(
                    self,
                    *,
                    target_id: str,
                    text: str,
                    is_private: bool,
                    reply_message_id: int | None = None,
                ) -> int | None:
                    sent_out.append((target_id, text, is_private))
                    return 777

                async def send_image(
                    self,
                    *,
                    target_id: str,
                    image_path: Path,
                    is_private: bool,
                    at_user_ids: Any = (),
                ) -> int | None:
                    return 778

                async def run_forever(self) -> None:
                    return None

            try:
                self.assertEqual(brain.http_client.headers.get("User-Agent"), "JiqimaoBot/0.2.0")
                adapter = _MockBilibiliAdapter()

                # 1) 未在白名单中的非 QQ 群聊与私聊必须默认拒绝
                unlisted_group = IncomingMessage(
                    platform="bilibili",
                    session_id="bilibili:group:room_unlisted",
                    target_id="room_unlisted",
                    user_id="bilibili:user:uid_50001",
                    self_id="bilibili:user:bot_99999",
                    message_id=1000,
                    nickname="未授权观众",
                    text="暮暮 /更新日志",
                    display_content="暮暮 /更新日志",
                    is_private=False,
                    is_at_bot=True,
                )
                unlisted_dm = IncomingMessage(
                    platform="bilibili",
                    session_id="bilibili:dm:uid_50001",
                    target_id="uid_50001",
                    user_id="bilibili:user:uid_50001",
                    self_id="bilibili:user:bot_99999",
                    message_id=1002,
                    nickname="未授权私聊",
                    text="/更新日志",
                    display_content="/更新日志",
                    is_private=True,
                    is_at_bot=True,
                )
                await brain.handle_incoming(unlisted_group, adapter)
                await brain.handle_incoming(unlisted_dm, adapter)
                self.assertEqual(sent_out, [])

                # 2) 已加入白名单的非 QQ 群聊正常放行
                msg = IncomingMessage(
                    platform="bilibili",
                    session_id="bilibili:group:room_90001",
                    target_id="room_90001",
                    user_id="bilibili:user:uid_50001",
                    self_id="bilibili:user:bot_99999",
                    message_id=1001,
                    nickname="B站观众",
                    text="暮暮 /更新日志",
                    display_content="暮暮 /更新日志",
                    is_private=False,
                    is_at_bot=True,
                )
                await brain.handle_incoming(msg, adapter)
                self.assertEqual(len(sent_out), 1)
                self.assertEqual(sent_out[0][0], "room_90001")
                self.assertIn("v0.2.0", sent_out[0][1])
            finally:
                await brain.shutdown()
                os.chmod(sealed.snapshot_path, stat.S_IWRITE | stat.S_IREAD)


if __name__ == "__main__":
    unittest.main()
