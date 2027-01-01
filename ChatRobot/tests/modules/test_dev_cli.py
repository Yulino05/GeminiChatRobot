"""Offline Prompt inspection command tests."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tools.dev_cli import _inspect_prompt_report, run_inspect_prompt, run_verify_models

import tests  # noqa: F401
from core.cognition.expression import MAX_DYNAMIC_TAIL_CHARS
from core.context_dedup import DEDUP_SOURCE_PRIORITY
from core.doctor import assert_no_sensitive_leaks
from core.perception.manifest import PLUGIN_EMBEDDING, PLUGIN_OCR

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
            expected_thinking = "medium" if scenario == "owner_dm_low_battery" else "low"
            self.assertEqual(report["thinking_level"], expected_thinking)
            self.assertIsInstance(report["affect_cue_chars"], int)
            self.assertGreaterEqual(report["affect_cue_chars"], 0)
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
            self.assertIn("思考档位：", stdout_text)
            self.assertIn("情绪味道字符数：", stdout_text)
            self.assertIn("纯文本字符数", stdout_text)
            self.assertIn("隐私边界自检：通过", stdout_text)
            json_start = stdout_text.index("{")
            payload = json.loads(stdout_text[json_start:])
            self.assertEqual(payload["scenario"], scenario)
            self.assertEqual(payload["fixed_prefix_sha256"], _BASELINE_FIXED_PREFIX_SHA256)
            self.assertEqual(
                payload["thinking_level"],
                "medium" if scenario == "owner_dm_low_battery" else "low",
            )
            self.assertIsInstance(payload["affect_cue_chars"], int)
            self.assertTrue(payload["dynamic_tail_within_cap"])
            self.assertTrue(payload["privacy_check"]["ok"])


class TestVerifyModelsCli(unittest.TestCase):
    @staticmethod
    def _write_plugin(
        models_dir: Path,
        plugin_id: str,
        *,
        dim: int | None = None,
        tamper: bool = False,
    ) -> None:
        plugin_dir = models_dir / plugin_id
        plugin_dir.mkdir(parents=True, exist_ok=True)
        payload = f"model-bytes-{plugin_id}".encode()
        weight_path = plugin_dir / "model.onnx"
        weight_path.write_bytes(payload)
        manifest: dict[str, object] = {
            "schema_version": 1,
            "plugin_id": plugin_id,
            "model_version": f"{plugin_id}-v1-int8",
            "files": [
                {
                    "role": "model",
                    "path": "model.onnx",
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "size_bytes": len(payload),
                }
            ],
        }
        if dim is not None:
            manifest["dim"] = dim
        (plugin_dir / "meta.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if tamper:
            weight_path.write_bytes(b"corrupted" + payload[9:])

    def test_verify_models_returns_0_on_valid_manifests_with_zero_path_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            models_dir = Path(tmpdir).resolve() / "models"
            self._write_plugin(models_dir, PLUGIN_EMBEDDING, dim=512)
            self._write_plugin(models_dir, PLUGIN_OCR)

            json_out = io.StringIO()
            with redirect_stdout(json_out):
                code_json = run_verify_models(["--models-dir", str(models_dir), "--json"])
            self.assertEqual(code_json, 0)
            raw_json = json_out.getvalue()
            assert_no_sensitive_leaks(raw_json, secrets=[str(models_dir), tmpdir])
            payload = json.loads(raw_json)
            self.assertTrue(payload["overall_ok"])
            by_plugin = {item["plugin_id"]: item for item in payload["plugins"]}
            self.assertEqual(by_plugin[PLUGIN_EMBEDDING]["status"], "ok")
            self.assertEqual(by_plugin[PLUGIN_EMBEDDING]["dim"], 512)
            self.assertEqual(by_plugin[PLUGIN_EMBEDDING]["file_count"], 1)
            self.assertEqual(by_plugin[PLUGIN_EMBEDDING]["error_category"], "")
            self.assertEqual(by_plugin[PLUGIN_OCR]["status"], "ok")

            text_out = io.StringIO()
            with redirect_stdout(text_out):
                code_text = run_verify_models(["--models-dir", str(models_dir)])
            self.assertEqual(code_text, 0)
            raw_text = text_out.getvalue()
            assert_no_sensitive_leaks(raw_text, secrets=[str(models_dir), tmpdir])
            self.assertIn("overall_ok=true", raw_text)

    def test_verify_models_returns_1_on_missing_or_tampered_with_zero_path_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_dir = Path(tmpdir).resolve() / "nonexistent_models"
            out_missing = io.StringIO()
            with redirect_stdout(out_missing):
                code_missing = run_verify_models(["--models-dir", str(missing_dir), "--json"])
            self.assertEqual(code_missing, 1)
            raw_missing = out_missing.getvalue()
            assert_no_sensitive_leaks(raw_missing, secrets=[str(missing_dir), tmpdir])
            payload_missing = json.loads(raw_missing)
            self.assertFalse(payload_missing["overall_ok"])
            self.assertTrue(all(item["status"] == "missing" for item in payload_missing["plugins"]))

            tampered_dir = Path(tmpdir).resolve() / "tampered_models"
            self._write_plugin(tampered_dir, PLUGIN_EMBEDDING, dim=512, tamper=True)
            self._write_plugin(tampered_dir, PLUGIN_OCR)
            out_tampered = io.StringIO()
            with redirect_stdout(out_tampered):
                code_tampered = run_verify_models(["--models-dir", str(tampered_dir), "--json"])
            self.assertEqual(code_tampered, 1)
            raw_tampered = out_tampered.getvalue()
            assert_no_sensitive_leaks(raw_tampered, secrets=[str(tampered_dir), tmpdir])
            payload_tampered = json.loads(raw_tampered)
            self.assertFalse(payload_tampered["overall_ok"])
            by_plugin = {item["plugin_id"]: item for item in payload_tampered["plugins"]}
            self.assertEqual(by_plugin[PLUGIN_EMBEDDING]["status"], "invalid")
            self.assertEqual(by_plugin[PLUGIN_EMBEDDING]["error_category"], "sha256_mismatch")
            self.assertEqual(by_plugin[PLUGIN_OCR]["status"], "ok")

    def test_verify_models_returns_2_on_cli_argument_errors(self) -> None:
        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            self.assertEqual(run_verify_models(["--unknown-flag"]), 2)
            self.assertEqual(run_verify_models(["--models-dir", "   "]), 2)
