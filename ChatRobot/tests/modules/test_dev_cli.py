"""Offline Prompt inspection command tests."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from tools.dev_cli import _inspect_prompt_report, run_inspect_prompt

import tests  # noqa: F401
from core.cognition.expression import MAX_DYNAMIC_TAIL_CHARS
from core.context_dedup import DEDUP_SOURCE_PRIORITY

_BASELINE_FIXED_PREFIX_SHA256 = "662f619605f5819a3dddfd790d00c54e3f1cabc97903779499058b6545a600aa"


class TestInspectPrompt(unittest.TestCase):
    def test_synthetic_scenarios_are_offline_and_privacy_checked(self) -> None:
        for scenario in ("owner_dm_low_battery", "group_normal", "public_bili"):
            report, privacy_ok = _inspect_prompt_report(scenario)
            self.assertTrue(privacy_ok)
            self.assertGreater(report["segments"]["fixed_prefix"]["chars"], 0)
            self.assertGreater(report["segments"]["history"]["chars"], 0)
            self.assertGreater(report["segments"]["dynamic_tail"]["chars"], 0)
            self.assertAlmostEqual(
                sum(segment["ratio"] for segment in report["segments"].values()),
                1.0,
            )
            self.assertGreater(report["wire_json_chars"], report["text_chars"])
            self.assertEqual(report["fixed_prefix_sha256"], _BASELINE_FIXED_PREFIX_SHA256)
            self.assertEqual(
                report["dynamic_tail_chars"],
                report["segments"]["dynamic_tail"]["chars"],
            )
            self.assertLessEqual(report["dynamic_tail_chars"], MAX_DYNAMIC_TAIL_CHARS)
            self.assertTrue(report["dynamic_tail_within_cap"])

            dedup_summary = report["dedup_summary"]
            self.assertEqual(
                set(dedup_summary.keys()),
                {"kept_counts", "dropped_count", "dropped_reasons"},
            )
            self.assertEqual(
                tuple(dedup_summary["kept_counts"].keys()),
                DEDUP_SOURCE_PRIORITY,
            )
            self.assertNotIn("summaries", dedup_summary["kept_counts"])

            dedup_json = json.dumps(dedup_summary, ensure_ascii=False)
            for forbidden in (
                "synthetic-private-sentinel",
                "[合成主人私密记忆]",
                "synthetic-private-deep-memory",
                "合成用户",
                "冰美式",
                "乌龙茶",
                "独立游戏",
            ):
                self.assertNotIn(forbidden, dedup_json)

            if scenario == "public_bili":
                self.assertEqual(dedup_summary["kept_counts"]["deep_memories"], 0)
                self.assertEqual(dedup_summary["kept_counts"]["self_knowledge_notes"], 0)
                self.assertEqual(dedup_summary["dropped_count"], 0)
                self.assertEqual(dedup_summary["dropped_reasons"], {})
            else:
                self.assertGreaterEqual(dedup_summary["dropped_count"], 1)
                self.assertGreaterEqual(dedup_summary["kept_counts"]["deep_memories"], 1)

        public_report, _ = _inspect_prompt_report("public_bili")
        self.assertEqual(public_report["privacy_check"]["violations"], [])

    def test_public_scenario_skips_context_dedup_just_like_reply_pipeline(self) -> None:
        with patch("core.context_dedup.deduplicate_context") as mock_dedup:
            report, privacy_ok = _inspect_prompt_report("public_bili")
        self.assertTrue(privacy_ok)
        self.assertEqual(mock_dedup.call_count, 0)
        self.assertEqual(report["dedup_summary"]["dropped_count"], 0)
        self.assertEqual(report["dedup_summary"]["kept_counts"]["deep_memories"], 0)

    def test_command_returns_success_for_all_three_scenarios(self) -> None:
        for scenario in ("group_normal", "owner_dm_low_battery", "public_bili"):
            output = io.StringIO()
            with redirect_stdout(output):
                result = run_inspect_prompt(["--scenario", scenario])
            self.assertEqual(result, 0)
            stdout_text = output.getvalue()
            self.assertIn("固定前缀 SHA-256：", stdout_text)
            self.assertIn("纯文本字符数", stdout_text)
            self.assertIn("隐私边界自检：通过", stdout_text)
            json_start = stdout_text.index("{")
            payload = json.loads(stdout_text[json_start:])
            self.assertEqual(payload["scenario"], scenario)
            self.assertEqual(payload["fixed_prefix_sha256"], _BASELINE_FIXED_PREFIX_SHA256)
            self.assertTrue(payload["dynamic_tail_within_cap"])
            self.assertTrue(payload["privacy_check"]["ok"])
