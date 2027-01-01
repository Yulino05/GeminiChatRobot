"""MUAI Local Alpha & DesktopBridge 离线演练套件（tools/muai_alpha_drill.py）单元测试。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from tools.muai_alpha_drill import (
    _FAKE_GEMINI_API_KEY,
    _FAKE_NAPCAT_TOKEN,
    _pid_alive,
    main,
    run_alpha_drill,
)

EXPECTED_SCENARIOS = (
    "detached_persistence_and_dedup",
    "client_reconnect_consistency",
    "config_save_backup_restart_and_rollback",
    "crash_limit_failed_and_manual_recovery",
    "desktop_bridge_loopback_auth_and_endpoints",
)


class MuaiAlphaDrillTest(unittest.TestCase):
    def test_run_alpha_drill_all_five_scenarios_pass_and_clean(self) -> None:
        report = run_alpha_drill(soak_seconds=0.1)

        self.assertTrue(report.ok, msg=json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        self.assertTrue(report.zero_leak_verified)
        self.assertEqual(tuple(sc.name for sc in report.scenarios), EXPECTED_SCENARIOS)

        for sc in report.scenarios:
            self.assertTrue(sc.ok, msg=f"scenario failed: {sc.name} -> {sc.checks}")
            self.assertTrue(all(sc.checks.values()), msg=f"checks failed: {sc.name} -> {sc.checks}")

        # 验证 DesktopBridge 回环鉴权与端点场景覆盖所有关键断言
        bridge_sc = report.scenarios[-1]
        self.assertEqual(bridge_sc.name, "desktop_bridge_loopback_auth_and_endpoints")
        for expected_check in (
            "discovery_file_written",
            "unauthorized_rejected_401",
            "wrong_bearer_rejected_401",
            "query_token_rejected_401",
            "health_ok",
            "state_ok",
            "memory_pending_ok",
            "responses_zero_secret_leak",
            "evidence_zero_secret_leak",
            "shutdown_disc_removed",
        ):
            self.assertTrue(
                bridge_sc.checks.get(expected_check),
                msg=f"missing or failed DesktopBridge check: {expected_check}",
            )

        # 确认所有演练过程中拉起的子进程与脱离态 Supervisor 均已退出（零孤儿进程）
        for sc in report.scenarios:
            for key, pid in sc.pids.items():
                if key in {"supervisor_pid", "recovered_supervisor_pid"}:
                    continue
                self.assertFalse(
                    _pid_alive(pid),
                    msg=f"orphan process detected for {sc.name}.{key}={pid}",
                )

        md = report.render_markdown()
        raw_json = json.dumps(report.to_dict(), ensure_ascii=False)
        home_str = str(Path.home())
        home_posix = Path.home().as_posix()
        for blob in (md, raw_json):
            self.assertNotIn(_FAKE_GEMINI_API_KEY, blob)
            self.assertNotIn(_FAKE_NAPCAT_TOKEN, blob)
            self.assertNotIn("drill-wrong-bearer-token", blob)
            self.assertNotIn("Authorization", blob)
            self.assertNotIn(home_str, blob)
            self.assertNotIn(home_posix, blob)
        self.assertIn("PASS", md)
        for name in EXPECTED_SCENARIOS:
            self.assertIn(name, md)

    def test_cli_output_markdown_and_json_summary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="muai_drill_cli_") as tmpdir:
            out_md = Path(tmpdir) / "reports" / "alpha_desktop_drill.md"
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                code = main(["--soak-seconds", "0.05", "--output", str(out_md), "--json"])

            self.assertEqual(code, 0, msg=stderr_buf.getvalue())
            parsed = json.loads(stdout_buf.getvalue())
            self.assertTrue(parsed["ok"])
            self.assertTrue(parsed["zero_leak_verified"])
            self.assertEqual(len(parsed["scenarios"]), 5)

            self.assertTrue(out_md.is_file())
            md_text = out_md.read_text(encoding="utf-8")
            self.assertIn("MUAI Local Alpha & DesktopBridge", md_text)
            self.assertNotIn(_FAKE_GEMINI_API_KEY, md_text)
            self.assertNotIn(_FAKE_NAPCAT_TOKEN, md_text)
            self.assertNotIn(str(Path.home()), md_text)

    def test_cli_rejects_negative_soak_seconds(self) -> None:
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
            code = main(["--soak-seconds", "-1"])

        self.assertEqual(code, 2)
        self.assertEqual(stdout_buf.getvalue(), "")
        self.assertIn("--soak-seconds", stderr_buf.getvalue())

    def test_api_rejects_negative_soak_seconds(self) -> None:
        with self.assertRaises(ValueError):
            run_alpha_drill(soak_seconds=-0.5)


if __name__ == "__main__":
    unittest.main()
