"""MUAI Phase 2 单元测试：可培养兴趣演化、同义合并、畸形丢弃、遗忘衰减、唤醒词与正则扫描。"""

from __future__ import annotations

import asyncio
import re
import tempfile
import unittest
from pathlib import Path

from core.config import INTEREST_PROMPT_PATH
from core.context_attention import AttentionKeywordRule
from core.memory import MemoryStore
from core.persona import INTEREST_RESPONSE_SCHEMA, InterestService
from tests.support import preview_fixture_persona

_FORBIDDEN_PSYCH_RE = re.compile(r"本我|自我|超我|\b(?:Id|Ego|Superego)\b")
_FORBIDDEN_SLASH_COMMENT_RE = re.compile(r"(?m)(?:^|\s)//")
_FORBIDDEN_JSON_BLOCK_RE = re.compile(r"```\s*json\b", re.IGNORECASE)
_FORBIDDEN_HARDCODED_NAMES_RE = re.compile(r"极其猫|及其猫|暮暮|糖猫")


class TestInterests(unittest.TestCase):
    def _make_service(
        self, td: str, mock_result: object = None
    ) -> tuple[MemoryStore, InterestService]:
        preset = preview_fixture_persona(Path(td) / "instances")
        store = MemoryStore(Path(td) / "memory.db")
        try:

            async def _fake_llm(prompt: str, schema: dict) -> object:
                self.assertEqual(schema, INTEREST_RESPONSE_SCHEMA)
                self.assertIn(preset.display_name, prompt)
                return mock_result

            svc = InterestService(
                store.interests,
                preset,
                INTEREST_PROMPT_PATH,
                llm_caller=_fake_llm,
            )
            return store, svc
        except Exception:
            store.close()
            raise

    def test_synonym_merge_empty_array_and_malformed_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, svc = self._make_service(td)
            try:
                base_ts = 1_700_000_000
                # 空数组不写库
                res_empty = svc.apply_llm_updates([], now_ts=base_ts)
                self.assertEqual(res_empty, [])
                self.assertEqual(store.interests.list_interests(), [])

                # 畸形、布尔 delta、非枚举 delta 与非法 origin_type 均安全丢弃
                malformed = [
                    "not-a-dict",
                    {
                        "topic": "无效分值",
                        "delta": 7,
                        "origin_type": "group_chat",
                        "stance_note": "嗯",
                    },
                    {
                        "topic": "布尔分值",
                        "delta": True,
                        "origin_type": "group_chat",
                        "stance_note": "嗯",
                    },
                    {
                        "topic": "非法来源",
                        "delta": 10,
                        "origin_type": "hacker",
                        "stance_note": "嗯",
                    },
                    {
                        "topic": "机械键盘",
                        "delta": 10,
                        "origin_type": "owner_shared",
                        "origin_note": "一起聊轴体",
                        "stance_note": "听着脆脆的挺上头",
                    },
                ]
                saved = svc.apply_llm_updates(malformed, now_ts=base_ts)
                self.assertEqual(len(saved), 1)
                self.assertEqual(saved[0].topic, "机械键盘")
                self.assertAlmostEqual(saved[0].score, 60.0)

                # 同义/大小写空白变体合并更新旧条目，不重复建条
                merged = svc.apply_llm_updates(
                    [
                        {
                            "topic": " 机械 键盘 ",
                            "delta": 10,
                            "origin_type": "group_chat",
                            "origin_note": None,
                            "stance_note": "麻将音确实有点上瘾",
                        }
                    ],
                    now_ts=base_ts + 600,
                )
                self.assertEqual(len(merged), 1)
                all_items = store.interests.list_interests()
                self.assertEqual(len(all_items), 1)
                self.assertEqual(all_items[0].topic, "机械键盘")
                self.assertAlmostEqual(all_items[0].score, 70.0)
                self.assertEqual(all_items[0].origin_type, "owner_shared")
            finally:
                store.close()

    def test_decay_removes_from_wakeup_pool_and_whitebox_edit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, svc = self._make_service(td)
            try:
                t0 = 1_700_000_000
                store.interests.upsert_interest(
                    topic="星际公民",
                    score=62.0,
                    origin_type="owner_shared",
                    stance_note="开船挖矿挺有意思",
                    last_mentioned_ts=t0,
                    updated_at=t0,
                )
                self.assertIn(
                    "星际公民", [k for k, _ in svc.get_active_wakeup_keywords(min_score=60.0)]
                )

                # 10 天未提及触发衰减（62 -> 57），移出 >=60 唤醒池
                affected = svc.decay_stale_interests(
                    t0 + 10 * 86400, inactive_days=7, decay_points=5.0
                )
                self.assertEqual(affected, 1)
                self.assertEqual(svc.get_active_wakeup_keywords(min_score=60.0), [])

                # 白盒编辑与删除
                self.assertTrue(
                    store.interests.edit_interest(
                        "星际公民", score=75.0, stance_note="依然想买大船"
                    )
                )
                edited = store.interests.get_interest("星际公民")
                self.assertIsNotNone(edited)
                self.assertAlmostEqual(edited.score, 75.0)

                merged_rules = svc.merge_with_attention_rules(
                    [AttentionKeywordRule(keywords=["吃饭"], weight=0.35)],
                    min_score=60.0,
                )
                kw_names = {kw for r in merged_rules for kw in r.keywords}
                self.assertIn("吃饭", kw_names)
                self.assertIn("星际公民", kw_names)

                self.assertTrue(store.interests.delete_interest("星际公民"))
                self.assertIsNone(store.interests.get_interest("星际公民"))
            finally:
                store.close()

    def test_async_evaluate_explore_quota_and_prompt_lint(self) -> None:
        raw_tpl = INTEREST_PROMPT_PATH.read_text(encoding="utf-8")
        self.assertIsNone(_FORBIDDEN_PSYCH_RE.search(raw_tpl))
        self.assertIsNone(_FORBIDDEN_SLASH_COMMENT_RE.search(raw_tpl))
        self.assertIsNone(_FORBIDDEN_JSON_BLOCK_RE.search(raw_tpl))
        self.assertIsNone(_FORBIDDEN_HARDCODED_NAMES_RE.search(raw_tpl))

        with tempfile.TemporaryDirectory() as td:
            mock_payload = [
                {
                    "topic": "手冲咖啡",
                    "delta": 5,
                    "origin_type": "independent_explore",
                    "origin_note": "刷到烘焙记录",
                    "stance_note": "浅烘果酸味有点好奇",
                }
            ]
            store, svc = self._make_service(td, mock_result=mock_payload)
            try:
                updated = asyncio.run(
                    svc.evaluate_and_update("最近聊了手冲咖啡和豆子", now_ts=1_700_000_000)
                )
                self.assertEqual(len(updated), 1)
                self.assertEqual(updated[0].topic, "手冲咖啡")
                # synthetic_companion curiosity_ratio=0.45 -> 10 slots -> ~4 or 5
                quota = svc.compute_independent_explore_quota(total_slots=10)
                self.assertGreaterEqual(quota, 4)
                self.assertLessEqual(quota, 5)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
