"""主人全局深层记忆提炼、命名空间 ID 隐私隔离、过期过滤与跨群纪念日高亮单元测试。"""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
import tempfile
from typing import Any
import unittest

import tests  # noqa: F401
from core.config import Settings
from core.memory import MemoryStore
from core.owner_memory import (
    OwnerMemoryService,
    extract_mmdd_from_text,
    infer_owner_memory_category,
)


class TestOwnerMemory(unittest.IsolatedAsyncioTestCase):
    def test_mmdd_extraction_and_category_inference(self) -> None:
        bday_ts = int(datetime(2026, 12, 23, 12, 0, 0).timestamp())
        normal_ts = int(datetime(2026, 12, 25, 12, 0, 0).timestamp())
        self.assertEqual(extract_mmdd_from_text("今天是我生日", now_ts=bday_ts), "12-23")
        self.assertEqual(extract_mmdd_from_text("12月23日是我的生日", now_ts=normal_ts), "12-23")
        self.assertEqual(extract_mmdd_from_text("明天是纪念日", now_ts=bday_ts), "12-24")
        self.assertEqual(infer_owner_memory_category("今天是我生日", event_mmdd="12-23"), "纪念日")

    async def test_private_sync_privacy_isolation_and_birthday_highlight(self) -> None:
        bday_ts = int(datetime(2026, 12, 23, 12, 0, 0).timestamp())
        normal_ts = int(datetime(2026, 12, 25, 12, 0, 0).timestamp())
        owner_uid = "qq:user:10000001"
        priv_sid = "qq:dm:10000001"

        with tempfile.TemporaryDirectory() as om_tmp:
            om_db = Path(om_tmp) / "owner_mem.db"
            om_env = Path(om_tmp) / ".env"
            om_env.write_text(
                "OWNER_QQ=10000001\nENABLE_OWNER_MEMORY=true\nOWNER_MEMORY_SYNC_INTERVAL=4\n",
                encoding="utf-8",
            )
            om_cfg = Settings(env_path=om_env)
            om_store = MemoryStore(om_db)

            class _StubLLM:
                async def extract_owner_memories(self, **kwargs: Any) -> list[dict[str, Any]]:
                    return [
                        {
                            "category": "纪念日",
                            "content": "12月23日是主人的生日",
                            "share_in_group": True,
                            "event_mmdd": "12-23",
                            "ttl_days": None,
                        },
                        {
                            "category": "近况",
                            "content": "主人私下吐槽今天加班很累",
                            "share_in_group": False,
                            "event_mmdd": "",
                            "ttl_days": 5,
                        },
                    ]

            om_svc = OwnerMemoryService(
                cfg=om_cfg,
                memory=om_store,
                llm=_StubLLM(),  # type: ignore[arg-type]
                spawn_task=lambda coro: asyncio.create_task(coro),
            )
            try:
                r1 = om_store.save_message(
                    session_id=priv_sid,
                    message_id=801,
                    user_id=owner_uid,
                    nickname="测试主人",
                    role="user",
                    content="今天是我生日，另外今天加班有点累",
                )
                saved, scanned = await om_svc.sync_from_private(priv_sid, owner_uid, manual=False)
                self.assertEqual((saved, scanned), (2, 1))
                self.assertEqual(om_store.get_last_owner_mem_msg_id(priv_sid), r1)

                expired_id = om_store.upsert_owner_memory(
                    owner_id=owner_uid,
                    category="近况",
                    content="上周感冒了",
                    share_in_group=True,
                    expires_at=bday_ts - 3600,
                )
                self.assertGreater(expired_id, 0)
                group_mems = om_store.get_owner_memories([owner_uid], for_group=True, now_ts=bday_ts)
                priv_mems = om_store.get_owner_memories([owner_uid], for_group=False, now_ts=bday_ts)
                self.assertEqual(len(group_mems), 1)
                self.assertIn("生日", group_mems[0].content)
                self.assertEqual(len(priv_mems), 2)

                ctx_bday = om_svc.build_prompt_context(
                    [owner_uid],
                    is_private=False,
                    owner_present=False,
                    current_text="大家早上好",
                    now_ts=bday_ts,
                )
                self.assertIn("★今天正好是这一天！", ctx_bday)
                self.assertNotIn("加班很累", ctx_bday)

                ctx_unrelated = om_svc.build_prompt_context(
                    [owner_uid],
                    is_private=False,
                    owner_present=False,
                    current_text="今晚去派罗拉货吗",
                    owner_nicknames=["测试主人"],
                    now_ts=normal_ts,
                )
                self.assertEqual(ctx_unrelated, "")

                ctx_owner_in_group = om_svc.build_prompt_context(
                    [owner_uid],
                    is_private=False,
                    owner_present=True,
                    current_text="我上线了",
                    now_ts=normal_ts,
                )
                self.assertIn("12月23日是主人的生日", ctx_owner_in_group)
                self.assertNotIn("加班很累", ctx_owner_in_group)

                ctx_three_days_later = om_svc.build_prompt_context(
                    [owner_uid],
                    is_private=False,
                    owner_present=True,
                    current_text="我上线了",
                    now_ts=int(datetime(2026, 12, 26, 12, 0, 0).timestamp()),
                )
                self.assertEqual(ctx_three_days_later, "")

                ctx_private = om_svc.build_prompt_context(
                    [owner_uid],
                    is_private=True,
                    owner_present=True,
                    current_text="在干嘛",
                    now_ts=normal_ts,
                )
                self.assertIn("加班很累", ctx_private)
                self.assertIn("仅私聊/勿外传", ctx_private)

                self.assertEqual(om_store.delete_owner_memory([owner_uid], "加班"), 1)
                self.assertEqual(om_store.count_owner_memories([owner_uid], now_ts=bday_ts), 1)
            finally:
                om_store.close()

    async def test_default_private_and_batch_secret_cue_guard(self) -> None:
        owner_uid = "qq:user:10000001"
        priv_sid = "qq:dm:10000001"

        with tempfile.TemporaryDirectory() as om_tmp:
            om_db = Path(om_tmp) / "owner_privacy.db"
            om_env = Path(om_tmp) / ".env"
            om_env.write_text("OWNER_QQ=10000001\nENABLE_OWNER_MEMORY=true\n", encoding="utf-8")
            om_cfg = Settings(env_path=om_env)
            om_store = MemoryStore(om_db)

            stub_batches: list[list[dict[str, Any]]] = [
                # 批次 1：模型漏填 share_in_group 字段 -> 必须默认私密 (False)
                [
                    {
                        "category": "偏好",
                        "content": "主人最近迷上了深夜听雨声",
                        "event_mmdd": "",
                        "ttl_days": None,
                    }
                ],
                # 批次 2：主人原话带保密词，即使模型错误输出 share_in_group=True 且摘要不含保密二字 -> 整批强制私密
                [
                    {
                        "category": "近况",
                        "content": "主人明天下午要去参加重要面试",
                        "share_in_group": True,
                        "event_mmdd": "",
                        "ttl_days": 3,
                    }
                ],
            ]

            class _StubLLM:
                async def extract_owner_memories(self, **kwargs: Any) -> list[dict[str, Any]]:
                    return stub_batches.pop(0)

            om_svc = OwnerMemoryService(
                cfg=om_cfg,
                memory=om_store,
                llm=_StubLLM(),  # type: ignore[arg-type]
                spawn_task=lambda coro: asyncio.create_task(coro),
            )
            try:
                # 1) 验证缺省 share_in_group 默认私密
                om_store.save_message(
                    session_id=priv_sid,
                    message_id=901,
                    user_id=owner_uid,
                    nickname="测试主人",
                    role="user",
                    content="最近喜欢晚上听雨声",
                )
                saved1, _ = await om_svc.sync_from_private(priv_sid, owner_uid, manual=False)
                self.assertEqual(saved1, 1)
                self.assertEqual(om_store.get_owner_memories([owner_uid], for_group=True), [])
                self.assertEqual(len(om_store.get_owner_memories([owner_uid], for_group=False)), 1)

                # 2) 验证本批出现保密词时整批强制私密（即使模型误标 True 且摘要不含“保密”）
                om_store.save_message(
                    session_id=priv_sid,
                    message_id=902,
                    user_id=owner_uid,
                    nickname="测试主人",
                    role="user",
                    content="保密，千万别在群里说我明天下午要面试",
                )
                saved2, _ = await om_svc.sync_from_private(priv_sid, owner_uid, manual=False)
                self.assertEqual(saved2, 1)
                self.assertEqual(om_store.get_owner_memories([owner_uid], for_group=True), [])
                all_priv = om_store.get_owner_memories([owner_uid], for_group=False)
                self.assertEqual(len(all_priv), 2)
                self.assertTrue(all(not m.share_in_group for m in all_priv))
            finally:
                om_store.close()


if __name__ == "__main__":
    unittest.main()
