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
            type("Entry", (), {"keywords": ("小鱼干",), "time_window": None, "content": "投喂设定"})()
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
            type("Entry", (), {"keywords": ("好困",), "time_window": (23, 5), "content": "睡觉啦"})(),
            type("Entry", (), {"keywords": ("grok",), "time_window": None, "content": "宿敌"})(),
        ]
        self.assertEqual(match_persona_lore("好困", [], entries, 16), [])
        self.assertEqual(match_persona_lore("好困", [], entries, 1), ["睡觉啦"])
        # 调用方先过滤 role=assistant，这里传入的历史人类消息不含机器人自提的 Grok
        self.assertEqual(match_persona_lore("日常", [], entries, 12), [])


if __name__ == "__main__":
    unittest.main()
