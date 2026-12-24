"""版本更新日志热读取、版本自动递增、全项目动态版本号同步与意图识别单元测试。"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

import tests  # noqa: F401
import core
from core.changelog_tool import ChangelogManager, bump_patch_version, get_current_version


class TestChangelogTool(unittest.TestCase):
    def test_bump_version_and_dynamic_project_version(self) -> None:
        self.assertEqual(bump_patch_version("v0.1.6"), "v0.1.7")
        self.assertEqual(bump_patch_version(""), "v0.1.1")

        live_ver = get_current_version()
        self.assertNotEqual(live_ver, "0.0.0")
        self.assertEqual(core.__version__, live_ver)

    def test_append_hot_read_and_update_query_detection(self) -> None:
        with tempfile.TemporaryDirectory() as cl_tmp:
            cl_file = Path(cl_tmp) / "changelog.md"
            cl_mgr = ChangelogManager(cl_file)
            self.assertEqual(cl_mgr.get_current_version(), "0.0.0")

            e1 = cl_mgr.append_entry(
                title="主人深层记忆",
                items=["支持从私聊提炼生日并跨群同步"],
                version="v0.1.5",
                date_str="2026-12-23",
            )
            self.assertEqual(e1.version, "v0.1.5")
            self.assertEqual(cl_mgr.get_current_version(), "0.1.5")
            self.assertEqual(cl_mgr.get_current_version(strip_v=False), "v0.1.5")

            e2 = cl_mgr.append_entry(
                title="版本更新感知工具",
                items=["自然语言问更新内容自动回答", "新增 /更新日志 与 /记更新"],
                date_str="2026-12-23",
            )
            self.assertEqual(e2.version, "v0.1.6")
            self.assertEqual(cl_mgr.get_current_version(), "0.1.6")
            self.assertEqual(get_current_version(cl_file), "0.1.6")
            self.assertEqual(get_current_version(cl_file, strip_v=False), "v0.1.6")

            loaded = cl_mgr.load_entries()
            self.assertEqual(len(loaded), 2)
            self.assertEqual((loaded[0].version, loaded[1].version), ("v0.1.6", "v0.1.5"))
            self.assertIn("v0.1.6", cl_mgr.get_current_version_label())

            self.assertTrue(cl_mgr.is_update_query("暮暮你最近更新了什么呀？"))
            self.assertTrue(cl_mgr.is_update_query("这次升级多了啥新功能"))
            self.assertTrue(cl_mgr.is_update_query("你现在是什么版本"))
            self.assertFalse(cl_mgr.is_update_query("晚上吃什么火锅"))
            self.assertFalse(cl_mgr.is_update_query("秃鹫号打捞怎么卖货"))

            prompt_block = cl_mgr.format_for_prompt(limit=2)
            self.assertIn("★最新", prompt_block)
            self.assertIn("版本更新感知工具", prompt_block)

            cmd_block = cl_mgr.format_for_command(limit=2)
            self.assertIn("v0.1.6", cmd_block)
            self.assertIn("v0.1.5", cmd_block)


if __name__ == "__main__":
    unittest.main()
