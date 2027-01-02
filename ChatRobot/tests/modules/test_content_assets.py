"""表情包扫描与标签解析、二次元口癖池与热梗词典按需匹配单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image

import tests  # noqa: F401
from core.content_assets import CatchphraseManager, MemeManager, StickerManager, extract_sticker_tag


class TestContentAssets(unittest.TestCase):
    def test_sticker_manager_and_tag_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            s_dir = Path(tmpdir) / "stickers"
            (s_dir / "开心").mkdir(parents=True)
            (s_dir / "空目录").mkdir(parents=True)
            img_a = s_dir / "开心" / "happy1.png"
            img_b = s_dir / "开心" / "happy2.png"
            img_flat = s_dir / "26_软萌委屈_🥺.png"
            img_24 = s_dir / "24_气到消音_🤬.png"
            Image.new("RGB", (64, 64), (255, 200, 0)).save(img_a, format="PNG")
            Image.new("RGB", (64, 64), (0, 200, 255)).save(img_b, format="PNG")
            Image.new("RGB", (64, 64), (255, 180, 200)).save(img_flat, format="PNG")
            Image.new("RGB", (64, 64), (255, 80, 80)).save(img_24, format="PNG")

            mgr = StickerManager(s_dir)
            cats = mgr.list_available_categories()
            self.assertEqual(set(cats), {"开心", "软萌委屈", "气到消音"})
            self.assertEqual(mgr.pick_sticker("24"), img_24)
            self.assertEqual(mgr.pick_sticker("26"), img_flat)

            clean, chosen = extract_sticker_tag(
                "好耶一起去玩喵！ [表情:开心]", cats, sticker_manager=mgr
            )
            self.assertEqual((clean, chosen), ("好耶一起去玩喵！", "开心"))

            clean_only, chosen_only = extract_sticker_tag("[表情:开心]", cats, sticker_manager=mgr)
            self.assertEqual((clean_only, chosen_only), ("", "开心"))

            clean_flat, chosen_flat = extract_sticker_tag(
                "呜呜 [表情:26_软萌委屈_🥺]", cats, sticker_manager=mgr
            )
            self.assertEqual((clean_flat, chosen_flat), ("呜呜", "软萌委屈"))
            self.assertEqual(mgr.pick_sticker("软萌委屈"), img_flat)

            clean_mimic, chosen_mimic = extract_sticker_tag(
                "哼才不是呢 [发了表情包:软萌委屈]", cats, sticker_manager=mgr
            )
            self.assertEqual((clean_mimic, chosen_mimic), ("哼才不是呢", "软萌委屈"))

            clean_bare, chosen_bare = extract_sticker_tag(
                "看我卖萌 [表情包] ✨", [], sticker_manager=mgr
            )
            self.assertEqual((clean_bare, chosen_bare), ("看我卖萌  ✨", None))

            clean_bad, chosen_bad = extract_sticker_tag(
                "哼哼 [表情:不存在的情绪]", cats, sticker_manager=mgr
            )
            self.assertEqual((clean_bad, chosen_bad), ("哼哼", None))

            clean_backtick, chosen_backtick = extract_sticker_tag(
                "主公又在调教设定捏 `[sticker:开心]`", cats, sticker_manager=mgr
            )
            self.assertEqual((clean_backtick, chosen_backtick), ("主公又在调教设定捏", "开心"))

            first_pick = mgr.pick_sticker("开心")
            second_pick = mgr.pick_sticker("开心")
            self.assertIsNotNone(first_pick)
            self.assertIsNotNone(second_pick)
            self.assertNotEqual(first_pick, second_pick)

            # 会话级冷却隔离
            mgr.mark_used(100001, "软萌委屈")
            self.assertEqual(set(mgr.get_shuffled_candidates(100001)), {"开心", "气到消音"})
            self.assertEqual(
                set(mgr.get_shuffled_candidates(100002)), {"开心", "软萌委屈", "气到消音"}
            )

    def test_catchphrase_and_meme_managers(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cp_file = Path(tmpdir) / "catchphrases.txt"
            cp_file.write_text("# 注释\n星光收到~ | 答应帮忙时\n双子雷达滴滴响\n", encoding="utf-8")
            cp_mgr = CatchphraseManager(cp_file, recent_cooldown=1)
            self.assertEqual(len(cp_mgr.load_entries()), 2)
            self.assertIsNone(cp_mgr.roll_catchphrase(100001, 0.0))
            c1 = cp_mgr.roll_catchphrase(100001, 1.0)
            c2 = cp_mgr.roll_catchphrase(100001, 1.0)
            self.assertIsNotNone(c1)
            self.assertIsNotNone(c2)
            assert c1 is not None and c2 is not None
            self.assertNotEqual(c1.phrase, c2.phrase)

            meme_file = Path(tmpdir) / "memes.txt"
            meme_file.write_text(
                "及其及其,及其米 | 指的是 Google Gemini 谐音梗 | 触发\n"
                "30k | 星际公民经典断线报错 | 静默\n",
                encoding="utf-8",
            )
            meme_mgr = MemeManager(meme_file)
            hits1, trig1 = meme_mgr.match_text("今天这个及其及其太强了")
            self.assertTrue(trig1)
            self.assertEqual(len(hits1), 1)
            self.assertIn("Gemini", hits1[0].meaning)

            hits2, trig2 = meme_mgr.match_text("刚刚又遇到 30K 断线了")
            self.assertFalse(trig2)
            self.assertEqual(len(hits2), 1)
            self.assertEqual(hits2[0].matched_keyword, "30k")

            hits3, trig3 = meme_mgr.match_text("今晚吃火锅吗")
            self.assertFalse(trig3)
            self.assertEqual(hits3, [])

    def test_meme_matching_uses_boundaries_and_rejects_short_words(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            meme_file = Path(tmpdir) / "memes.txt"
            meme_file.write_text(
                "30k | 断线梗 | 静默\n大熊座呱呱坠地 | 剖腹产梗 | 静默\n猫 | 单字不应误撞 | 静默\n",
                encoding="utf-8",
            )
            mgr = MemeManager(meme_file)

            hits, _ = mgr.match_text("刚刚又遇到 30K 断线了")
            self.assertEqual([item.matched_keyword for item in hits], ["30k"])

            hits, _ = mgr.match_text("今天是 130k 不是 30kkitty")
            self.assertEqual(hits, [])

            hits, _ = mgr.match_text("大熊座呱呱坠地")
            self.assertEqual([item.matched_keyword for item in hits], ["大熊座呱呱坠地"])

            hits, _ = mgr.match_text("日常聊点猫粮和天气")
            self.assertEqual(hits, [])

    def test_compat_shell_reexports_identical_symbols_from_core_assets(self) -> None:
        import core.assets as assets_pkg
        import core.assets.catchphrases as catchphrases_mod
        import core.assets.foods as foods_mod
        import core.assets.lore as lore_mod
        import core.assets.memes as memes_mod
        import core.assets.sticker_ocr as sticker_ocr_mod
        import core.assets.stickers as stickers_mod
        import core.content_assets as compat_mod

        for name in assets_pkg.__all__:
            self.assertTrue(hasattr(compat_mod, name), f"compat shell missing {name}")
            self.assertIs(getattr(compat_mod, name), getattr(assets_pkg, name))
        self.assertIs(compat_mod.PersonaLoreManager, lore_mod.PersonaLoreManager)
        self.assertIs(compat_mod.StickerManager, stickers_mod.StickerManager)
        self.assertIs(compat_mod.StickerOcrCache, sticker_ocr_mod.StickerOcrCache)
        self.assertIs(compat_mod.CatchphraseManager, catchphrases_mod.CatchphraseManager)
        self.assertIs(compat_mod.MemeManager, memes_mod.MemeManager)
        self.assertIs(compat_mod.FoodLexiconManager, foods_mod.FoodLexiconManager)


if __name__ == "__main__":
    unittest.main()
