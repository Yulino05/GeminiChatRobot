import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import eval_replay


class EvalReplayTests(unittest.TestCase):
    def test_matrix_uses_current_switch_names_and_six_groups(self):
        data = eval_replay.load_cases()
        matrix = eval_replay.experiment_matrix(data, eval_replay.read_env())
        self.assertEqual(len(matrix), 6)
        self.assertEqual(matrix[0]["switches"]["CONTEXT_MODE"], "legacy_split")
        self.assertNotIn("PROFILE_INJECTION_MODE", json.dumps(data))
        self.assertEqual(matrix[4]["switches"]["INJECT_PROFILES_MODE"], "off")

    def test_payload_is_real_request_shape_and_checks_conflicts(self):
        data = eval_replay.load_cases()
        case = data["cases"][0]
        switches = eval_replay.experiment_matrix(data, eval_replay.read_env())[0]["switches"]
        payload = eval_replay.build_payload(case, switches)
        self.assertIn("systemInstruction", payload)
        self.assertIn("contents", payload)
        self.assertEqual(eval_replay.validate_payload(payload), [])

    def test_native_payload_uses_production_builder_and_tools_are_declared(self):
        data = eval_replay.load_cases()
        exp = eval_replay.experiment_matrix(data, eval_replay.read_env())[3]
        direct_case = next(case for case in data["cases"] if case["trigger_mode"] == "direct_mention")
        payload = eval_replay.build_payload(direct_case, exp["switches"])
        self.assertGreaterEqual(len(payload["contents"]), 1)
        self.assertIn("tools", eval_replay.build_payload(
            direct_case,
            eval_replay.experiment_matrix(data, eval_replay.read_env())[4]["switches"],
        ))
        self.assertGreater(
            len(payload["contents"][-1]["parts"][0]["text"]),
            len(direct_case["trigger_message"]["content"]),
        )

    def test_metrics_separate_text_and_wire_json(self):
        data = eval_replay.load_cases()
        switches = eval_replay.experiment_matrix(data, eval_replay.read_env())[4]["switches"]
        payload = eval_replay.build_payload(data["cases"][2], switches)
        metrics = eval_replay._metrics(data["cases"][2]["case_id"], payload)
        self.assertGreater(metrics.tools_text_chars, 0)
        self.assertGreater(metrics.json_chars, metrics.contents_text_chars)

    def test_dry_run_writes_markdown_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(eval_replay, "ENV_EXAMPLE", Path(eval_replay.ENV_EXAMPLE)):
                report = eval_replay.run(report_dir=Path(tmp))
            text = report.read_text(encoding="utf-8")
            self.assertTrue(report.exists())
            self.assertIn("MUAI Eval Replay Report", text)
            self.assertIn("Exp-0", text)
            self.assertIn("system text", text)
            self.assertIn("contents text", text)
            self.assertIn("tools text", text)
            self.assertIn("Single-case comparison", text)
            self.assertNotIn("Estimated tokens", text)


if __name__ == "__main__":
    unittest.main()
