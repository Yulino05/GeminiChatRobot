"""Offline Prompt inspection command tests."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout

from tools.dev_cli import _inspect_prompt_report, run_inspect_prompt

import tests  # noqa: F401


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
        public_report, _ = _inspect_prompt_report("public_bili")
        self.assertEqual(public_report["privacy_check"]["violations"], [])

    def test_command_returns_success_for_public_scenario(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            result = run_inspect_prompt(["--scenario", "public_bili"])
        self.assertEqual(result, 0)
        self.assertIn("纯文本字符数", output.getvalue())
        self.assertIn("隐私边界自检：通过", output.getvalue())
