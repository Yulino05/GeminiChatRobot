"""v0.6.2 Phase 3 确定性公域 provocation 下限滤镜（fail-closed）与热重载配置单元测试。"""

from __future__ import annotations

import ast
import os
import re
import tempfile
import time
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
from core.config import BASE_DIR, PROVOCATION_RULES_PATH, Settings
from core.protocol import (
    AdapterCapabilities,
    ChannelProfile,
    InteractionMode,
    SessionScope,
    derive_channel_profile,
)
from core.simulation import (
    DEFAULT_PROVOCATION_THRESHOLD,
    ProvocationFilter,
    ProvocationResult,
    evaluate_provocation,
)

_PROVOCATION_PY = BASE_DIR / "src" / "core" / "simulation" / "provocation.py"
_ENV_EXAMPLE_PATH = BASE_DIR / ".env.example"
_FORBIDDEN_BILI_FIELD_RE = re.compile(r"\b(?:aid|cid|oid|rpid|root_rpid|parent_rpid)\b")


def _make_profile(
    *,
    platform: str,
    session_id: str,
    is_private: bool = False,
    is_public: bool = False,
    is_passive_consume: bool = False,
) -> ChannelProfile:
    caps = AdapterCapabilities(
        supports_proactive=not is_public,
        is_public_channel=is_public,
    )
    scope = SessionScope(
        platform=platform,
        session_id=session_id,
        target_id="target",
        is_private=is_private,
        is_public_channel=is_public,
    )
    return derive_channel_profile(
        caps,
        scope,
        is_passive_consume=is_passive_consume,
        max_thread_turns=2 if is_public and not is_passive_consume else None,
    )


class TestProvocationFilter(unittest.TestCase):
    def setUp(self) -> None:
        self.public_profile = _make_profile(
            platform="bilibili",
            session_id="bilibili:thread:bili-msg-001",
            is_public=True,
        )
        self.assertIs(self.public_profile.interaction_mode, InteractionMode.PUBLIC_COMMENT)

    def test_friendly_and_rational_comments_pass_without_false_positives(self) -> None:
        friendly_samples = (
            "UP主讲得太清楚了，学到了很多喵~",
            "这段配乐和剪辑绝了，三连支持一下！",
            "哈哈哈这段操作太有节目效果了，我也经常在这里翻车",
            "个人觉得第二种方案在低配设备上帧率更稳一点，供参考~",
            "不同意楼上关于续航的说法，实测开省电模式能撑八小时",
            "这个 Boss 初见确实难打，多练两次弹反就好啦",
            "",
        )
        lexicon_filter = ProvocationFilter(PROVOCATION_RULES_PATH)
        builtin_filter = ProvocationFilter(None)
        missing_file_filter = ProvocationFilter(
            BASE_DIR / "prompts" / "lexicon" / "_nonexistent_.txt"
        )

        for flt in (lexicon_filter, builtin_filter, missing_file_filter):
            for sample in friendly_samples:
                res = flt.evaluate(sample, profile=self.public_profile)
                self.assertFalse(res.blocked, f"友善/理性评论不应被误拦: {sample!r} -> {res}")
                self.assertEqual(res.source, "rules")
                self.assertLess(res.score, DEFAULT_PROVOCATION_THRESHOLD)

        empty_seq_res = lexicon_filter.evaluate((None, "   ", ""), profile=self.public_profile)
        self.assertFalse(empty_seq_res.blocked)
        self.assertEqual(empty_seq_res.score, 0.0)
        self.assertEqual(empty_seq_res.source, "rules")

    def test_personal_attacks_flame_bait_obfuscation_and_tuple_context_are_blocked(self) -> None:
        flt = ProvocationFilter(PROVOCATION_RULES_PATH)

        attack_cases: tuple[tuple[str, str], ...] = (
            ("你真是个脑残废物，赶紧闭嘴", "direct_insult"),
            ("傻 逼 玩意搁这叫什么", "direct_insult"),
            ("不服出来对线，洗地狗收了多少狗粮", "flame_bait"),
            ("出\u200b来\u200b对\u200b线啊水军闭嘴", "flame_bait"),
            ("玩这游戏的玩家全是脑残", "identity_attack"),
            ("早点暴毙，小心把你开盒挂你全家", "harassment_curse"),
        )
        for text, expected_tag in attack_cases:
            res = flt.evaluate(text, profile=self.public_profile)
            self.assertTrue(res.blocked, f"引战攻击文本必须拦截: {text!r} -> {res}")
            self.assertEqual(res.source, "rules")
            self.assertGreaterEqual(res.score, DEFAULT_PROVOCATION_THRESHOLD)
            self.assertIn(expected_tag, res.matched_tags)

        # 结果对象不可变
        sample_res = flt.evaluate("来对线", profile=self.public_profile)
        with self.assertRaises(FrozenInstanceError):
            sample_res.blocked = False  # type: ignore[misc]

        # 入站多段元组 (content, parent_content, root_content)：父评论或根评论含引战同样拦截
        inbound_tuple_res = flt.evaluate(
            ("@暮暮 你怎么看", "楼上那群孝子赶紧滚", "正常主楼讨论"),
            profile=self.public_profile,
        )
        self.assertTrue(inbound_tuple_res.blocked)
        self.assertEqual(inbound_tuple_res.source, "rules")
        self.assertIn("flame_bait", inbound_tuple_res.matched_tags)

        # 微信号叠加机制：单条 0.35 不误拦，两条敌意信号叠加 0.70 >= 0.60 拦截
        mild_once = flt.evaluate("不会真有人信吧", profile=self.public_profile)
        self.assertFalse(mild_once.blocked)
        self.assertAlmostEqual(mild_once.score, 0.35, places=2)

        # 调低阈值至 0.30 后单条微信号亦会被拦截
        mild_strict = flt.evaluate("不会真有人信吧", profile=self.public_profile, threshold=0.30)
        self.assertTrue(mild_strict.blocked)

        combo_res = flt.evaluate(
            "不会真有人信吧，少在这装懂哥",
            profile=self.public_profile,
        )
        self.assertTrue(combo_res.blocked)
        self.assertAlmostEqual(combo_res.score, 0.70, places=2)
        self.assertIn("sarcastic_mockery", combo_res.matched_tags)
        self.assertIn("hostile_dismissal", combo_res.matched_tags)

    def test_corrupted_empty_invalid_regex_or_runtime_exception_is_strictly_fail_closed(
        self,
    ) -> None:
        bad_rule_contents = (
            "",
            "# 只有注释没有有效规则\n   \n",
            "// 禁止的双斜杠注释\ndirect_insult | keywords | 0.9 | 蠢货\n",
            "缺少管道分隔的损坏行\n",
            "BAD-TAG! | keywords | 0.8 | 蠢货\n",
            "direct_insult | unknown_mode | 0.8 | 蠢货\n",
            "direct_insult | keywords | not_a_float | 蠢货\n",
            "direct_insult | keywords | 0.0 | 蠢货\n",
            "direct_insult | keywords | 1.5 | 蠢货\n",
            "direct_insult | keywords | 0.8 | 蠢货,,脑残\n",
            "direct_insult | regex | 0.8 | [unclosed_group\n",
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for idx, bad_content in enumerate(bad_rule_contents):
                rule_file = root / f"bad_{idx}.txt"
                rule_file.write_text(bad_content, encoding="utf-8")
                res = evaluate_provocation(
                    "非常友善的普通评论",
                    profile=self.public_profile,
                    rules_path=rule_file,
                )
                self.assertTrue(res.blocked, f"损坏规则 #{idx} 必须 fail-closed")
                self.assertEqual(res.score, 1.0)
                self.assertEqual(res.source, "error")
                self.assertEqual(res.matched_tags, ("filter_error",))

            # 非法 UTF-8 字节读取异常 -> fail-closed
            bad_utf8 = root / "bad_utf8.txt"
            bad_utf8.write_bytes(b"\xff\xfe\xfa\x00invalid")
            res_utf8 = ProvocationFilter(bad_utf8).evaluate("普通评论", profile=self.public_profile)
            self.assertEqual(
                res_utf8,
                ProvocationResult(
                    score=1.0,
                    blocked=True,
                    matched_tags=("filter_error",),
                    source="error",
                ),
            )

            # 传入目录而非文件 -> fail-closed
            res_dir = ProvocationFilter(root).evaluate("普通评论", profile=self.public_profile)
            self.assertTrue(res_dir.blocked)
            self.assertEqual(res_dir.source, "error")

            # 热重载闭环：正常词表 -> 热改损坏触发 fail-closed -> 热修复后恢复正常放行
            hot_file = root / "hot_rules.txt"
            hot_file.write_text("flame_bait | keywords | 0.85 | 来对线\n", encoding="utf-8")
            hot_flt = ProvocationFilter(hot_file)
            self.assertFalse(hot_flt.evaluate("感谢UP主分享", profile=self.public_profile).blocked)

            hot_file.write_text("flame_bait | regex | 0.85 | (unclosed\n", encoding="utf-8")
            os.utime(hot_file, (time.time() + 5, time.time() + 5))
            broken_res = hot_flt.evaluate("感谢UP主分享", profile=self.public_profile)
            self.assertTrue(broken_res.blocked)
            self.assertEqual(broken_res.source, "error")

            hot_file.write_text("flame_bait | keywords | 0.85 | 来对线\n", encoding="utf-8")
            os.utime(hot_file, (time.time() + 10, time.time() + 10))
            recovered_res = hot_flt.evaluate("感谢UP主分享", profile=self.public_profile)
            self.assertFalse(recovered_res.blocked)
            self.assertEqual(recovered_res.source, "rules")

        # 非法阈值、非法输入类型或评估内部抛异常 -> 100% fail-closed
        valid_flt = ProvocationFilter(PROVOCATION_RULES_PATH)
        for bad_thresh in (0.05, 1.2, float("nan"), True):
            res_t = valid_flt.evaluate(
                "普通评论",
                profile=self.public_profile,
                threshold=bad_thresh,
            )
            self.assertTrue(res_t.blocked)
            self.assertEqual(res_t.source, "error")

        res_bad_texts = valid_flt.evaluate(12345, profile=self.public_profile)  # type: ignore[arg-type]
        self.assertTrue(res_bad_texts.blocked)
        self.assertEqual(res_bad_texts.source, "error")

        with mock.patch(
            "core.simulation.provocation._normalize_for_match",
            side_effect=RuntimeError("synthetic match explosion"),
        ):
            res_exc = valid_flt.evaluate("普通评论", profile=self.public_profile)
            self.assertTrue(res_exc.blocked)
            self.assertEqual(res_exc.score, 1.0)
            self.assertEqual(res_exc.source, "error")
            self.assertEqual(res_exc.matched_tags, ("filter_error",))

    def test_non_public_comment_modes_do_not_trigger_public_hard_block(self) -> None:
        qq_group = _make_profile(
            platform="qq",
            session_id="qq:group:100001",
            is_private=False,
            is_public=False,
        )
        qq_dm = _make_profile(
            platform="qq",
            session_id="qq:dm:10001",
            is_private=True,
            is_public=False,
        )
        passive_feed = _make_profile(
            platform="bilibili",
            session_id="bilibili:feed:auto_browse",
            is_public=True,
            is_passive_consume=True,
        )
        self.assertIs(qq_group.interaction_mode, InteractionMode.REALTIME_GROUP)
        self.assertIs(qq_dm.interaction_mode, InteractionMode.PRIVATE_IM)
        self.assertIs(passive_feed.interaction_mode, InteractionMode.PASSIVE_CONSUME)

        flt = ProvocationFilter(PROVOCATION_RULES_PATH)
        for non_public_profile in (qq_group, qq_dm, passive_feed):
            res = flt.evaluate("出来对线啊蠢货", profile=non_public_profile)
            self.assertFalse(res.blocked)
            self.assertEqual(res.score, 0.0)
            self.assertEqual(res.source, "rules")

    def test_bili_provocation_threshold_config_clamping_hot_reload_and_env_example(self) -> None:
        env_example_text = _ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
        self.assertIn("BILI_PROVOCATION_THRESHOLD=0.6", env_example_text)

        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / ".env"
            env_file.write_text("", encoding="utf-8")
            cfg = Settings(env_path=env_file)
            self.assertAlmostEqual(cfg.bili_provocation_threshold, 0.6)
            self.assertAlmostEqual(cfg.platform_config.bili_provocation_threshold, 0.6)
            self.assertEqual(cfg.provocation_rules_path, PROVOCATION_RULES_PATH)

            # 热重载为合法值 0.75
            env_file.write_text("BILI_PROVOCATION_THRESHOLD=0.75\n", encoding="utf-8")
            os.utime(env_file, (time.time() + 2, time.time() + 2))
            self.assertTrue(cfg.reload_if_changed())
            self.assertAlmostEqual(cfg.bili_provocation_threshold, 0.75)
            self.assertAlmostEqual(cfg.platform_config.bili_provocation_threshold, 0.75)

            # 下界钳制 < 0.1 -> 0.1
            env_file.write_text("BILI_PROVOCATION_THRESHOLD=0.01\n", encoding="utf-8")
            os.utime(env_file, (time.time() + 4, time.time() + 4))
            cfg.reload_if_changed()
            self.assertAlmostEqual(cfg.bili_provocation_threshold, 0.1)

            # 上界钳制 > 1.0 -> 1.0
            env_file.write_text("BILI_PROVOCATION_THRESHOLD=2.5\n", encoding="utf-8")
            os.utime(env_file, (time.time() + 6, time.time() + 6))
            cfg.reload_if_changed()
            self.assertAlmostEqual(cfg.bili_provocation_threshold, 1.0)

            # 非法文本保留当前有效值
            env_file.write_text("BILI_PROVOCATION_THRESHOLD=not_float\n", encoding="utf-8")
            os.utime(env_file, (time.time() + 8, time.time() + 8))
            cfg.reload_if_changed()
            self.assertAlmostEqual(cfg.bili_provocation_threshold, 1.0)

    def test_provocation_module_respects_simulation_layer_boundaries(self) -> None:
        source = _PROVOCATION_PY.read_text(encoding="utf-8")
        self.assertIsNone(_FORBIDDEN_BILI_FIELD_RE.search(source))
        tree = ast.parse(source, filename=str(_PROVOCATION_PY))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                targets = [node.module or ""]
            else:
                continue
            for mod in targets:
                self.assertFalse(mod == "adapters" or mod.startswith("adapters."))
                self.assertFalse(mod == "integrations" or mod.startswith("integrations."))


if __name__ == "__main__":
    unittest.main()
