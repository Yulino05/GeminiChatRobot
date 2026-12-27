import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import eval_replay

from core.llm_providers import LLMResponse, ToolCall


class FakeProvider:
    def __init__(self):
        self.requests = []

    async def generate(self, request):
        self.requests.append(request)
        text = request.messages[-1].parts[0].text if request.messages else ""
        calls = (ToolCall(name="memory_recall"),) if "整理计划" in text else ()
        return LLMResponse(
            text="可以，我先按当前对话梳理重点。",
            tool_calls=calls,
            usage={"input_tokens": 12, "cached_tokens": 4, "output_tokens": 8},
            provider="fake",
        )

    async def aclose(self):
        return None


class EvalReplayTests(unittest.TestCase):
    def test_golden_dataset_is_six_scene_desensitized_chronological(self):
        data = eval_replay.load_golden_dataset()
        self.assertEqual(data["context_mode"], "chronological")
        self.assertEqual(len(data["cases"]), 6)
        self.assertTrue(all("desensitized" in case["desensitized_tags"] for case in data["cases"]))
        self.assertEqual(
            {case["scene_id"] for case in data["cases"]},
            {
                "daily_chat",
                "sleep_boundary",
                "question_mode",
                "anti_repeat",
                "tool_boundary",
                "public_privacy",
            },
        )

    def test_golden_public_payload_disables_tools_and_private_context(self):
        data = eval_replay.load_golden_dataset()
        case = next(item for item in data["cases"] if item["scene_id"] == "public_privacy")
        switches = eval_replay._golden_switches(eval_replay.read_env())
        payload = eval_replay.build_payload(case, switches)
        self.assertNotIn("tools", payload)
        self.assertNotIn("主人记忆", json.dumps(payload, ensure_ascii=False))

    def test_live_mock_writes_schema_and_token_metrics(self):
        provider = FakeProvider()
        with tempfile.TemporaryDirectory() as tmp:
            report_json = Path(tmp) / "live.json"
            eval_replay.run(
                live=True,
                dataset_path=eval_replay.GOLDEN_DATASET_PATH,
                report_dir=Path(tmp),
                report_json=report_json,
                provider=provider,
                token_ledger=eval_replay.TokenLedger(path=Path(tmp) / "tokens.jsonl"),
            )
            report = json.loads(report_json.read_text(encoding="utf-8"))
            self.assertEqual(report["schema_version"], 1)
            self.assertEqual(report["mode"], "live")
            self.assertEqual(report["metrics"]["input_tokens"], 72)
            self.assertEqual(report["metrics"]["cached_tokens"], 24)
            self.assertEqual(report["metrics"]["public_privacy_violations"], 0)
            self.assertEqual(len(report["cases"]), 6)
            self.assertEqual(len(provider.requests), 6)

    def test_dry_run_golden_report_has_wire_metrics_and_prefix_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            report_json = Path(tmp) / "dry.json"
            eval_replay.run(
                dataset_path=eval_replay.GOLDEN_DATASET_PATH,
                report_dir=Path(tmp),
                report_json=report_json,
            )
            report = json.loads(report_json.read_text(encoding="utf-8"))
            self.assertEqual(report["context_mode"], "chronological")
            self.assertGreater(
                report["metrics"]["wire_json_chars"], report["metrics"]["contents_text_chars"]
            )
            self.assertEqual(len(report["prefix_digests"]), 1)
            self.assertEqual(len(report["cases"]), 6)

    def test_compare_reports_flags_threshold_regression(self):
        base = {
            "schema_version": 1,
            "metrics": {
                "forbidden_hits": 0,
                "public_privacy_violations": 0,
                "tool_trigger_accuracy": 1.0,
                "length_compliance": 1.0,
                "opener_repeat_rate": 0.0,
            },
        }
        candidate = {
            "schema_version": 1,
            "metrics": {
                "forbidden_hits": 1,
                "public_privacy_violations": 0,
                "tool_trigger_accuracy": 0.8,
                "length_compliance": 1.0,
                "opener_repeat_rate": 0.0,
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            base_path = Path(tmp) / "base.json"
            candidate_path = Path(tmp) / "candidate.json"
            base_path.write_text(json.dumps(base), encoding="utf-8")
            candidate_path.write_text(json.dumps(candidate), encoding="utf-8")
            comparison = eval_replay.compare_reports(base_path, candidate_path)
            self.assertFalse(comparison["passed"])
            self.assertIn("forbidden_hits", comparison["regressions"])
            self.assertIn("tool_trigger_accuracy", comparison["regressions"])

    def test_matrix_uses_current_switch_names_and_six_groups(self):
        data = eval_replay.load_cases()
        matrix = eval_replay.experiment_matrix(data, eval_replay.read_env())
        self.assertEqual(len(matrix), 6)
        self.assertEqual(matrix[0]["switches"]["CONTEXT_MODE"], "chronological")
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
        direct_case = next(
            case for case in data["cases"] if case["trigger_mode"] == "direct_mention"
        )
        payload = eval_replay.build_payload(direct_case, exp["switches"])
        self.assertGreaterEqual(len(payload["contents"]), 1)
        self.assertIn(
            "tools",
            eval_replay.build_payload(
                direct_case,
                eval_replay.experiment_matrix(data, eval_replay.read_env())[4]["switches"],
            ),
        )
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
