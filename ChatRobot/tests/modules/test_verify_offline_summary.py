"""Tests for the v0.7.0 machine-readable offline validation summary."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tools import verify_offline

import tests  # noqa: F401


class TestVerifyOfflineSummary(unittest.TestCase):
    def _run_with_results(
        self,
        *,
        changed: list[Path],
        command_result: verify_offline.CheckResult,
        installed: bool = True,
    ) -> tuple[int, str]:
        output = io.StringIO()
        with (
            patch.object(verify_offline, "_changed_python_files", return_value=changed),
            patch.object(verify_offline, "_module_is_installed", return_value=installed),
            patch.object(verify_offline, "_run_command", return_value=command_result),
            redirect_stdout(output),
        ):
            code = verify_offline.run_validation()
        return code, output.getvalue()

    def test_passed_summary_and_exit_code(self) -> None:
        code, output = self._run_with_results(
            changed=[],
            command_result=verify_offline.CheckResult("offline unittest", "PASS"),
        )
        self.assertEqual(code, 0)
        self.assertIn(
            "[SUMMARY] PASS=1 FAIL=0 SKIPPED=1 NOT_INSTALLED=0 RESULT=PASSED",
            output,
        )

    def test_failed_summary_keeps_failure_exit_code(self) -> None:
        code, output = self._run_with_results(
            changed=[],
            command_result=verify_offline.CheckResult("offline unittest", "FAIL", returncode=7),
        )
        self.assertEqual(code, 7)
        self.assertIn(
            "[SUMMARY] PASS=0 FAIL=1 SKIPPED=1 NOT_INSTALLED=0 RESULT=FAILED",
            output,
        )

    def test_not_installed_summary_is_incomplete_and_nonzero(self) -> None:
        changed = [verify_offline.CHATROBOT_ROOT / "tools" / "example.py"]
        code, output = self._run_with_results(
            changed=changed,
            command_result=verify_offline.CheckResult("offline unittest", "PASS"),
            installed=False,
        )
        self.assertEqual(code, 2)
        self.assertIn(
            "[SUMMARY] PASS=1 FAIL=0 SKIPPED=0 NOT_INSTALLED=2 RESULT=INCOMPLETE",
            output,
        )


if __name__ == "__main__":
    unittest.main()
