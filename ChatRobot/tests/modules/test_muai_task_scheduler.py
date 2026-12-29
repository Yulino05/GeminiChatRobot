from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from tools.muai_launcher import LaunchResult, ProbeResult
from tools.muai_task_scheduler import (
    DEFAULT_TASK_NAME,
    build_end_command,
    build_install_command,
    build_launcher_task_command,
    build_query_command,
    build_run_command,
    build_uninstall_command,
    install_task,
    main,
    query_task_status,
    start_task,
    stop_task,
    uninstall_task,
    validate_task_name,
)


def _completed(
    cmd: list[str], returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=cmd, returncode=returncode, stdout=stdout, stderr=stderr
    )


class TestMuaiTaskScheduler(unittest.TestCase):
    def test_validate_task_name_rejects_empty_and_control_chars(self) -> None:
        self.assertEqual(validate_task_name(DEFAULT_TASK_NAME), DEFAULT_TASK_NAME)
        for bad in ("", "   ", "MUAI\nTask", "MUAI\rTask", "MUAI\x00Task"):
            with self.assertRaises(ValueError):
                validate_task_name(bad)

    def test_command_builders_use_parameter_arrays_and_quote_paths(self) -> None:
        with tempfile.TemporaryDirectory(prefix="muai space ") as tmpdir:
            root = Path(tmpdir).resolve()
            py = root / "pythonw.exe"

            launcher_cmd = build_launcher_task_command(
                root, auto_start=True, python_executable=py, platform="win32"
            )
            self.assertEqual(
                launcher_cmd,
                [
                    str(py),
                    str(root / "tools" / "muai_launcher.py"),
                    "start",
                    "--project-root",
                    str(root),
                ],
            )

            no_auto_cmd = build_launcher_task_command(
                root, auto_start=False, python_executable=py, platform="win32"
            )
            self.assertEqual(no_auto_cmd[-1], "--no-auto-start")

            task_run = subprocess.list2cmdline(launcher_cmd)
            self.assertIn(f'"{py}"', task_run)

            install_cmd = build_install_command(DEFAULT_TASK_NAME, task_run)
            self.assertEqual(
                install_cmd,
                [
                    "schtasks",
                    "/Create",
                    "/TN",
                    DEFAULT_TASK_NAME,
                    "/SC",
                    "ONLOGON",
                    "/TR",
                    task_run,
                    "/F",
                ],
            )
            self.assertEqual(
                build_uninstall_command(DEFAULT_TASK_NAME),
                ["schtasks", "/Delete", "/TN", DEFAULT_TASK_NAME, "/F"],
            )
            self.assertEqual(
                build_query_command(DEFAULT_TASK_NAME),
                ["schtasks", "/Query", "/TN", DEFAULT_TASK_NAME, "/FO", "LIST", "/V"],
            )
            self.assertEqual(
                build_run_command(DEFAULT_TASK_NAME),
                ["schtasks", "/Run", "/TN", DEFAULT_TASK_NAME],
            )
            self.assertEqual(
                build_end_command(DEFAULT_TASK_NAME),
                ["schtasks", "/End", "/TN", DEFAULT_TASK_NAME],
            )

    def test_dry_run_previews_without_executing_schtasks_or_ipc_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            runner = MagicMock()

            ins = install_task(root, dry_run=True, command_runner=runner)
            self.assertTrue(ins.ok)
            self.assertTrue(ins.dry_run)
            self.assertIsNotNone(ins.command)
            self.assertEqual((ins.command or [])[:2], ["schtasks", "/Create"])

            unins = uninstall_task(dry_run=True, command_runner=runner)
            self.assertTrue(unins.ok)
            self.assertTrue(unins.dry_run)
            self.assertEqual((unins.command or [])[:2], ["schtasks", "/Delete"])

            with patch(
                "tools.muai_task_scheduler.probe_supervisor",
                return_value=ProbeResult(running=False, reason="discovery_missing"),
            ):
                started = start_task(root, dry_run=True, command_runner=runner)
            self.assertTrue(started.ok)
            self.assertTrue(started.dry_run)
            self.assertEqual((started.command or [])[:2], ["schtasks", "/Run"])

            with patch("tools.muai_task_scheduler.stop_supervisor") as stop_mock:
                stopped = stop_task(root, dry_run=True, command_runner=runner)
                stopped_force = stop_task(root, dry_run=True, force_end=True, command_runner=runner)
            self.assertTrue(stopped.ok)
            self.assertTrue(stopped.dry_run)
            self.assertIsNone(stopped.command)
            self.assertTrue(stopped_force.ok)
            self.assertEqual((stopped_force.command or [])[:2], ["schtasks", "/End"])
            stop_mock.assert_not_called()
            runner.assert_not_called()

    def test_install_and_idempotent_uninstall_with_mock_runner(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            calls: list[list[str]] = []

            def _install_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                calls.append(cmd)
                return _completed(cmd, returncode=0, stdout="SUCCESS")

            ins = install_task(root, command_runner=_install_runner, platform="win32")
            self.assertTrue(ins.ok)
            self.assertTrue(ins.task_installed)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][:2], ["schtasks", "/Create"])

            # 移除不存在的任务 -> 幂等返回 already_absent=True，不调用 /Delete
            absent_calls: list[list[str]] = []

            def _absent_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                absent_calls.append(cmd)
                return _completed(
                    cmd, returncode=1, stderr="ERROR: The system cannot find the file"
                )

            absent = uninstall_task(command_runner=_absent_runner, platform="win32")
            self.assertTrue(absent.ok)
            self.assertTrue(absent.already_absent)
            self.assertFalse(absent.task_installed)
            self.assertEqual(len(absent_calls), 1)
            self.assertEqual(absent_calls[0][:2], ["schtasks", "/Query"])

            # 移除已存在的任务 -> 先 /Query 再 /Delete
            present_calls: list[list[str]] = []

            def _present_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                present_calls.append(cmd)
                return _completed(cmd, returncode=0, stdout="Status: Ready\n")

            removed = uninstall_task(command_runner=_present_runner, platform="win32")
            self.assertTrue(removed.ok)
            self.assertFalse(removed.already_absent)
            self.assertFalse(removed.task_installed)
            self.assertEqual([c[1] for c in present_calls], ["/Query", "/Delete"])

    def test_status_combines_task_query_and_ipc_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            live_probe = ProbeResult(running=True, pid=5150, status={"state": "RUNNING"})
            with patch("tools.muai_task_scheduler.probe_supervisor", return_value=live_probe):
                res = query_task_status(
                    root,
                    command_runner=lambda cmd: _completed(
                        cmd, returncode=0, stdout="TaskName: MUAI\n状态: 准备就绪\n"
                    ),
                    platform="win32",
                )
            self.assertTrue(res.ok)
            self.assertTrue(res.task_installed)
            self.assertEqual(res.task_state, "准备就绪")
            self.assertTrue(res.ipc_running)
            self.assertEqual(res.ipc_pid, 5150)

            idle_probe = ProbeResult(running=False, reason="discovery_missing")
            with patch("tools.muai_task_scheduler.probe_supervisor", return_value=idle_probe):
                missing = query_task_status(
                    root,
                    command_runner=lambda cmd: _completed(cmd, returncode=1, stderr="Not found"),
                    platform="win32",
                )
            self.assertTrue(missing.ok)
            self.assertFalse(missing.task_installed)
            self.assertIsNone(missing.task_state)
            self.assertFalse(missing.ipc_running)

    def test_start_skips_schtasks_run_when_supervisor_already_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            runner = MagicMock()
            with patch(
                "tools.muai_task_scheduler.probe_supervisor",
                return_value=ProbeResult(running=True, pid=9001, status={"state": "RUNNING"}),
            ):
                res = start_task(root, command_runner=runner, platform="win32")
            self.assertTrue(res.ok)
            self.assertTrue(res.already_running)
            self.assertEqual(res.ipc_pid, 9001)
            runner.assert_not_called()

            with patch(
                "tools.muai_task_scheduler.probe_supervisor",
                return_value=ProbeResult(running=False, reason="discovery_missing"),
            ):
                ran = start_task(
                    root,
                    command_runner=lambda cmd: _completed(cmd, returncode=0, stdout="SUCCESS"),
                    platform="win32",
                )
            self.assertTrue(ran.ok)
            self.assertFalse(ran.already_running)
            self.assertEqual((ran.command or [])[:2], ["schtasks", "/Run"])

    def test_stop_prefers_ipc_and_only_uses_force_end_when_explicitly_requested(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            runner = MagicMock()

            # 1. IPC 优雅停止成功 -> 不调用 schtasks /End
            with patch(
                "tools.muai_task_scheduler.stop_supervisor",
                return_value=LaunchResult(
                    ok=True, action="stop", running=False, pid=3333, message="优雅停止成功"
                ),
            ):
                ok_res = stop_task(root, command_runner=runner, platform="win32")
            self.assertTrue(ok_res.ok)
            self.assertFalse(ok_res.used_force_end)
            runner.assert_not_called()

            # 2. IPC 停止失败且未指定 --force-end -> 仍不调用 schtasks /End
            with patch(
                "tools.muai_task_scheduler.stop_supervisor",
                return_value=LaunchResult(
                    ok=False, action="stop", running=True, pid=3333, message="停止超时"
                ),
            ):
                no_force = stop_task(root, force_end=False, command_runner=runner, platform="win32")
            self.assertFalse(no_force.ok)
            self.assertFalse(no_force.used_force_end)
            runner.assert_not_called()

            # 3. IPC 停止失败且显式 --force-end -> 回退调用 schtasks /End
            end_calls: list[list[str]] = []

            def _end_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                end_calls.append(cmd)
                return _completed(cmd, returncode=0, stdout="SUCCESS")

            with patch(
                "tools.muai_task_scheduler.stop_supervisor",
                return_value=LaunchResult(
                    ok=False, action="stop", running=True, pid=3333, message="停止超时"
                ),
            ):
                forced = stop_task(
                    root, force_end=True, command_runner=_end_runner, platform="win32"
                )
            self.assertTrue(forced.ok)
            self.assertTrue(forced.used_force_end)
            self.assertEqual(len(end_calls), 1)
            self.assertEqual(end_calls[0][:2], ["schtasks", "/End"])

    def test_non_windows_guard_returns_structured_error_without_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            with patch("tools.muai_task_scheduler.subprocess.run") as run_mock:
                res = install_task(root, dry_run=False, command_runner=None, platform="linux")
            self.assertFalse(res.ok)
            self.assertIn("--dry-run", res.message)
            run_mock.assert_not_called()

    def test_cli_dry_run_json_and_invalid_task_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = main(["install", "--project-root", str(root), "--dry-run", "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["dry_run"])
            self.assertEqual(payload["task_name"], DEFAULT_TASK_NAME)

            err_buf = io.StringIO()
            with redirect_stdout(err_buf):
                bad_code = main(
                    ["install", "--project-root", str(root), "--task-name", "bad\nname", "--json"]
                )
            self.assertEqual(bad_code, 1)
            bad_payload = json.loads(err_buf.getvalue())
            self.assertFalse(bad_payload["ok"])
