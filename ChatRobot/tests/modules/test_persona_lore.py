import tempfile
import time
import unittest
from pathlib import Path

from core.content_assets import PersonaLoreManager, in_time_window, match_persona_lore


class PersonaLoreTests(unittest.TestCase):
    def test_parse_and_hot_reload(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "persona_lore.txt"
            path.write_text(
                "# comment\nGPT,Claude | 姐妹梗\n[TIME:23-05],好困 | 深夜催睡\n非法行\n",
                encoding="utf-8",
            )
            manager = PersonaLoreManager(path)
            entries = manager.load_entries()
            self.assertEqual(len(entries), 2)
            self.assertEqual(entries[1].time_window, (23, 5))
            self.assertTrue(in_time_window(1, (23, 5)))
            self.assertFalse(in_time_window(16, (23, 5)))
            time.sleep(0.002)
            path.write_text("猫 | 新词条\n", encoding="utf-8")
            self.assertEqual(manager.load_entries()[0].content, "新词条")

    def test_unrelated_is_zero_injection(self):
        entries = [
            # 该词条与普通输入法抱怨无关
            type(
                "Entry", (), {"keywords": ("小鱼干",), "time_window": None, "content": "投喂设定"}
            )()
        ]
        self.assertEqual(match_persona_lore("这个输入法要干嘛", [], entries, 12), [])

    def test_priority_and_limit(self):
        entries = [
            type("Entry", (), {"keywords": ("grok",), "time_window": None, "content": "当前"})(),
            type("Entry", (), {"keywords": ("grok",), "time_window": None, "content": "历史1"})(),
            type("Entry", (), {"keywords": ("grok",), "time_window": None, "content": "历史2"})(),
        ]
        self.assertEqual(match_persona_lore("Grok", ["Grok"], entries, 12, 2), ["当前", "历史1"])

    def test_time_gate_and_self_trigger_guard(self):
        entries = [
            type(
                "Entry", (), {"keywords": ("好困",), "time_window": (23, 5), "content": "睡觉啦"}
            )(),
            type("Entry", (), {"keywords": ("grok",), "time_window": None, "content": "宿敌"})(),
        ]
        self.assertEqual(match_persona_lore("好困", [], entries, 16), [])
        self.assertEqual(match_persona_lore("好困", [], entries, 1), ["睡觉啦"])
        # 调用方先过滤 role=assistant，这里传入的历史人类消息不含机器人自提的 Grok
        self.assertEqual(match_persona_lore("日常", [], entries, 12), [])

    def test_match_with_embeddings_exact_first_semantic_supplement_and_time_window(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "persona_lore.txt"
            path.write_text(
                "咖啡 | 喜欢手冲咖啡的设定\n"
                "星空 | 夜晚仰望星空的回忆\n"
                "[TIME:23-05],失眠 | 深夜失眠催睡设定\n"
                "打捞 | 开着小飞船去废墟拾荒\n",
                encoding="utf-8",
            )
            manager = PersonaLoreManager(path)

            # 1. Exact keyword match ALWAYS comes first even if another entry has higher cosine score
            entry_vecs = [
                (0.0, 1.0, 0.0),  # 咖啡 (exact hit)
                (0.95, 0.0, 0.31),  # 星空 (semantic candidate, valid all day)
                (1.0, 0.0, 0.0),  # 失眠 (outside daytime time_window=14!)
                (0.85, 0.0, 0.52),  # 打捞 (semantic candidate, lower than 星空)
            ]
            query_vec = (1.0, 0.0, 0.0)

            hits_day = manager.match_with_embeddings(
                "来一杯咖啡",
                [],
                now_hour=14,
                max_items=2,
                query_embedding=query_vec,
                entry_embeddings=entry_vecs,
                min_score=0.72,
            )
            self.assertEqual(hits_day, ["喜欢手冲咖啡的设定", "夜晚仰望星空的回忆"])

            # 2. Inside night time_window (hour=1), 深夜失眠 entry becomes eligible and wins slot #2
            hits_night = manager.match_with_embeddings(
                "来一杯咖啡",
                [],
                now_hour=1,
                max_items=2,
                query_embedding=query_vec,
                entry_embeddings=entry_vecs,
                min_score=0.72,
            )
            self.assertEqual(hits_night, ["喜欢手冲咖啡的设定", "深夜失眠催睡设定"])

            # 3. Mapping-keyed entry_embeddings + min_score threshold + deduplication
            hits_map = manager.match_with_embeddings(
                "完全不命中关键词",
                [],
                now_hour=14,
                max_items=2,
                query_embedding=query_vec,
                entry_embeddings={
                    "喜欢手冲咖啡的设定": (0.2, 0.98, 0.0),  # below min_score
                    "夜晚仰望星空的回忆": (0.95, 0.0, 0.31),
                    "深夜失眠催睡设定": (1.0, 0.0, 0.0),  # filtered by time_window
                    "开着小飞船去废墟拾荒": (0.60, 0.80, 0.0),  # below min_score=0.72
                },
                min_score=0.72,
            )
            self.assertEqual(hits_map, ["夜晚仰望星空的回忆"])

            # 4. Graceful fallback when query_embedding or entry_embeddings is None (matches exact match())
            self.assertEqual(
                manager.match_with_embeddings(
                    "来一杯咖啡",
                    [],
                    now_hour=14,
                    max_items=2,
                    query_embedding=None,
                    entry_embeddings=entry_vecs,
                ),
                manager.match("来一杯咖啡", [], now_hour=14, max_items=2),
            )
            self.assertEqual(
                manager.match_with_embeddings(
                    "来一杯咖啡",
                    [],
                    now_hour=14,
                    max_items=2,
                    query_embedding=query_vec,
                    entry_embeddings=None,
                ),
                manager.match("来一杯咖啡", [], now_hour=14, max_items=2),
            )


if __name__ == "__main__":
    unittest.main()
