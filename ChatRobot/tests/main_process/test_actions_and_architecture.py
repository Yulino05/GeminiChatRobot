"""BotBrain 装配与自定义字符串平台 ID 的主进程隔离测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

import tests  # noqa: F401
from adapters import IncomingMessage, PlatformAdapter
from core.brain import BotBrain
from core.config import Settings
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    seal_fixture_instance,
)


class TestCoreBrainAndCustomStringIdAdapter(unittest.IsolatedAsyncioTestCase):
    async def test_core_brain_and_custom_string_id_adapter_decoupling(self) -> None:
        with tempfile.TemporaryDirectory() as ad_tmp:
            ad_root = Path(ad_tmp)
            ad_env = ad_root / ".env"
            ad_env.write_text(
                "BOT_NAME=极其猫\nCOMMAND_PREFIX=暮暮\nALLOWED_GROUPS=bilibili:group:room_90001\n",
                encoding="utf-8",
            )
            ad_cl = ad_root / "changelog.md"
            ad_cl.write_text(
                "## v0.2.0 | 2026-12-24 | 大脑与外设解耦\n- 支持多平台外设接入\n",
                encoding="utf-8",
            )
            ad_instances = ad_root / "instances"
            brain: BotBrain | None = None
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
                seal_fixture_instance(ad_instances)
                ad_cfg = Settings(
                    env_path=ad_env,
                    knowledge_db_path=ad_root / "knowledge.db",
                    changelog_path=ad_cl,
                    personas_dir=FIXTURE_PERSONAS_DIR,
                    instances_dir=ad_instances,
                    active_instance_id=FIXTURE_INSTANCE_ID,
                )
                brain = BotBrain(ad_cfg)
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
                if brain is not None:
                    await brain.shutdown()
                clear_readonly_tree(ad_root)


if __name__ == "__main__":
    unittest.main()
