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

    def test_base_ref_discovers_committed_and_working_tree_python_files(self) -> None:
        committed_py = verify_offline.CHATROBOT_ROOT / "tools" / "verify_offline.py"
        dirty_py = verify_offline.CHATROBOT_ROOT / "tools" / "doctor.py"
        non_py = verify_offline.REPOSITORY_ROOT / "README.md"
        seen_commands: list[tuple[str, ...]] = []

        def fake_git_paths(command: tuple[str, ...]) -> list[Path]:
            seen_commands.append(tuple(command))
            if "HEAD" in command:
                return [dirty_py]
            if "--others" in command:
                return []
            if "abc1234...HEAD" in command:
                return [committed_py, non_py]
            return []

        with patch.object(verify_offline, "_git_paths", side_effect=fake_git_paths):
            discovered = verify_offline._changed_python_files(None, base_ref="abc1234")

        self.assertEqual(discovered, sorted([committed_py.resolve(), dirty_py.resolve()]))
        self.assertTrue(any("abc1234...HEAD" in cmd for cmd in seen_commands))

    def test_explicit_empty_changed_list_does_not_fallback_to_git_scan(self) -> None:
        with patch.object(verify_offline, "_git_paths") as mock_git_paths:
            discovered = verify_offline._changed_python_files([])
        self.assertEqual(discovered, [])
        mock_git_paths.assert_not_called()

    def test_invalid_base_ref_fails_closed_without_running_tests(self) -> None:
        output = io.StringIO()
        with (
            patch.object(verify_offline, "_resolve_git_commit", return_value=None),
            patch.object(verify_offline, "_run_command") as mock_run,
            redirect_stdout(output),
        ):
            code = verify_offline.run_validation(base_ref="origin/nonexistent")

        self.assertEqual(code, 2)
        mock_run.assert_not_called()
        text = output.getvalue()
        self.assertIn("[FAIL] git base ref", text)
        self.assertIn(
            "[SUMMARY] PASS=0 FAIL=1 SKIPPED=0 NOT_INSTALLED=0 RESULT=FAILED",
            text,
        )

    def test_main_rejects_mutually_exclusive_base_and_changed(self) -> None:
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            with self.assertRaises(SystemExit) as ctx:
                verify_offline.main(["--base", "origin/main", "--changed", "tools/doctor.py"])
        self.assertEqual(ctx.exception.code, 2)

    def test_skip_tests_marks_unittest_skipped_and_enforces_static_gates(self) -> None:
        changed = [verify_offline.CHATROBOT_ROOT / "tools" / "verify_offline.py"]
        seen_names: list[str] = []

        def fake_run(name: str, _cmd: object, **_kwargs: object) -> verify_offline.CheckResult:
            seen_names.append(name)
            return verify_offline.CheckResult(name, "PASS")

        output = io.StringIO()
        with (
            patch.object(verify_offline, "_changed_python_files", return_value=changed),
            patch.object(verify_offline, "_module_is_installed", return_value=True),
            patch.object(verify_offline, "_run_command", side_effect=fake_run),
            redirect_stdout(output),
        ):
            code = verify_offline.run_validation(skip_tests=True)

        self.assertEqual(code, 0)
        self.assertEqual(seen_names, ["ruff", "ruff format", "mypy"])
        text = output.getvalue()
        self.assertIn("[SKIPPED] offline unittest", text)
        self.assertIn(
            "[SUMMARY] PASS=3 FAIL=0 SKIPPED=1 NOT_INSTALLED=0 RESULT=PASSED",
            text,
        )

        # Static failure still returns non-zero even when tests are skipped
        output_fail = io.StringIO()
        with (
            patch.object(verify_offline, "_changed_python_files", return_value=changed),
            patch.object(verify_offline, "_module_is_installed", return_value=True),
            patch.object(
                verify_offline,
                "_run_command",
                return_value=verify_offline.CheckResult("mypy", "FAIL", returncode=1),
            ),
            redirect_stdout(output_fail),
        ):
            fail_code = verify_offline.run_validation(skip_tests=True)

        self.assertEqual(fail_code, 1)
        self.assertIn("RESULT=FAILED", output_fail.getvalue())

    def test_main_forwards_lint_only_and_skip_tests_flags(self) -> None:
        for flag in ("--lint-only", "--skip-tests"):
            with patch.object(verify_offline, "run_validation", return_value=0) as mock_run:
                code = verify_offline.main(["--base", "main", flag])
            self.assertEqual(code, 0)
            mock_run.assert_called_once_with(None, base_ref="main", skip_tests=True)


if __name__ == "__main__":
    unittest.main()
