from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tools.muai_launcher import (
    _LAUNCHED_PROCESSES,
    BOOT_LOG_TAIL_MAX_CHARS,
    DEFAULT_PROJECT_ROOT,
    LaunchResult,
    ProbeResult,
    _is_pid_alive,
    _posix_proc_state,
    _register_launched_process,
    build_detached_popen_kwargs,
    build_supervisor_command,
    default_boot_log_path,
    default_discovery_path,
    main,
    probe_supervisor,
    resolve_python_executable,
    restart_supervisor,
    start_supervisor,
    stop_supervisor,
)


class TestMuaiLauncher(unittest.TestCase):
    def test_resolve_python_executable_prefers_pythonw_on_windows_with_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bin_dir = Path(tmpdir)
            py = bin_dir / "python.exe"
            pyw = bin_dir / "pythonw.exe"
            py.write_text("", encoding="utf-8")

            # pythonw.exe 不存在时回退到 python.exe
            self.assertEqual(
                resolve_python_executable(
                    prefer_windowless=True, base_executable=py, platform="win32"
                ),
                py,
            )

            # pythonw.exe 存在时优先选择
            pyw.write_text("", encoding="utf-8")
            self.assertEqual(
                resolve_python_executable(
                    prefer_windowless=True, base_executable=py, platform="win32"
                ),
                pyw,
            )
            # prefer_windowless=False 或非 Windows 时不切换
            self.assertEqual(
                resolve_python_executable(
                    prefer_windowless=False, base_executable=py, platform="win32"
                ),
                py,
            )
            self.assertEqual(
                resolve_python_executable(
                    prefer_windowless=True, base_executable=py, platform="linux"
                ),
                py,
            )

    def test_build_supervisor_command_auto_start_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            py = Path(sys.executable)

            cmd_auto = build_supervisor_command(root, auto_start=True, python_executable=py)
            self.assertEqual(
                cmd_auto,
                [
                    str(py),
                    str(root / "tools" / "muai_supervisor.py"),
                    "--project-root",
                    str(root),
                    "--auto-start",
                ],
            )

            cmd_no_auto = build_supervisor_command(root, auto_start=False, python_executable=py)
            self.assertEqual(
                cmd_no_auto,
                [
                    str(py),
                    str(root / "tools" / "muai_supervisor.py"),
                    "--project-root",
                    str(root),
                ],
            )

    def test_build_detached_popen_kwargs_cross_platform(self) -> None:
        with (
            patch("tools.muai_launcher.subprocess.CREATE_NO_WINDOW", 0x08000000, create=True),
            patch("tools.muai_launcher.subprocess.DETACHED_PROCESS", 0x00000008, create=True),
            patch(
                "tools.muai_launcher.subprocess.CREATE_NEW_PROCESS_GROUP",
                0x00000200,
                create=True,
            ),
        ):
            win_kwargs = build_detached_popen_kwargs(platform="win32")
        self.assertEqual(win_kwargs, {"creationflags": 0x08000000 | 0x00000008 | 0x00000200})
        self.assertNotIn("shell", win_kwargs)
        self.assertNotIn("start_new_session", win_kwargs)

        posix_kwargs = build_detached_popen_kwargs(platform="linux")
        self.assertEqual(posix_kwargs, {"start_new_session": True})
        self.assertNotIn("creationflags", posix_kwargs)
        self.assertNotIn("shell", posix_kwargs)

    def test_posix_is_pid_alive_treats_zombie_and_reaped_child_as_exited(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            proc_root = Path(tmpdir)
            (proc_root / "4242").mkdir()
            # 含空格与右括号的 comm 字段，验证使用 rfind(')') 正确解析状态位
            (proc_root / "4242" / "stat").write_text(
                "4242 (python (3.13)) Z 1 4242 4242 0 -1 0\n", encoding="utf-8"
            )
            (proc_root / "4243").mkdir()
            (proc_root / "4243" / "stat").write_text(
                "4243 (python3) S 1 4243 4243 0 -1 0\n", encoding="utf-8"
            )

            self.assertEqual(_posix_proc_state(4242, proc_root=proc_root), "Z")
            self.assertEqual(_posix_proc_state(4243, proc_root=proc_root), "S")
            self.assertEqual(_posix_proc_state(9999, proc_root=proc_root), "")
            self.assertIsNone(_posix_proc_state(4242, proc_root=proc_root / "missing_proc"))

            with (
                patch("tools.muai_launcher.sys.platform", "linux"),
                patch("tools.muai_launcher.os.kill", return_value=None),
                patch(
                    "tools.muai_launcher._posix_proc_state",
                    side_effect=lambda pid: _posix_proc_state(pid, proc_root=proc_root),
                ),
            ):
                self.assertFalse(_is_pid_alive(4242))
                self.assertTrue(_is_pid_alive(4243))
                self.assertFalse(_is_pid_alive(9999))

            # 验证 start_supervisor 登记的 Popen 退出后会被回收并从追踪表移除
            class _FakeProc:
                def __init__(self, pid: int) -> None:
                    self.pid = pid
                    self._code: int | None = None

                def poll(self) -> int | None:
                    return self._code

            fake_proc = _FakeProc(55123)
            _register_launched_process(fake_proc)  # type: ignore[arg-type]
            self.assertIn(55123, _LAUNCHED_PROCESSES)
            try:
                fake_proc._code = 0
                self.assertFalse(_is_pid_alive(55123))
                self.assertNotIn(55123, _LAUNCHED_PROCESSES)
            finally:
                _LAUNCHED_PROCESSES.pop(55123, None)

    def test_probe_supervisor_handles_missing_corrupt_and_unreachable_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            disc = Path(tmpdir) / "runtime" / "supervisor_ipc.json"

            missing = probe_supervisor(disc)
            self.assertFalse(missing.running)
            self.assertFalse(missing.stale)
            self.assertEqual(missing.reason, "discovery_missing")

            disc.parent.mkdir(parents=True, exist_ok=True)
            disc.write_text("{corrupt-json", encoding="utf-8")
            corrupt = probe_supervisor(disc)
            self.assertFalse(corrupt.running)
            self.assertTrue(corrupt.stale)
            self.assertEqual(corrupt.reason, "discovery_corrupt")

            disc.write_text(
                json.dumps(
                    {
                        "pid": 999999,
                        "host": "127.0.0.1",
                        "port": 1,
                        "token": "secret-token-never-leak",
                        "protocol_version": 1,
                    }
                ),
                encoding="utf-8",
            )
            unreachable = probe_supervisor(disc, timeout=0.2)
            self.assertFalse(unreachable.running)
            self.assertTrue(unreachable.stale)
            self.assertEqual(unreachable.reason, "rpc_unreachable")
            self.assertNotIn("secret-token-never-leak", json.dumps(unreachable.to_dict()))

    def test_start_supervisor_prevents_duplicate_launch(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            fake_probe = ProbeResult(
                running=True,
                pid=12345,
                status={"state": "RUNNING", "pid": 12345},
                stale=False,
                reason="ok",
                discovery_path=str(default_discovery_path(root)),
            )
            with (
                patch("tools.muai_launcher.probe_supervisor", return_value=fake_probe),
                patch("tools.muai_launcher.subprocess.Popen") as popen_mock,
            ):
                result = start_supervisor(root)

            self.assertTrue(result.ok)
            self.assertTrue(result.running)
            self.assertTrue(result.already_running)
            self.assertEqual(result.pid, 12345)
            popen_mock.assert_not_called()

    def test_start_supervisor_captures_stderr_redacts_token_and_bounds_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            failing_script = root / "fail_supervisor.py"
            failing_script.write_text(
                "import sys\n"
                "sys.stderr.write('noise ' * 600 + '\\n')\n"
                "sys.stderr.write('Authorization: Bearer super_secret_token_999\\n')\n"
                "sys.stderr.write('boom: failed to bind\\n')\n"
                "raise SystemExit(2)\n",
                encoding="utf-8",
            )
            boot_log = default_boot_log_path(root)
            result = start_supervisor(
                root,
                auto_start=False,
                boot_log_path=boot_log,
                wait_seconds=2.0,
                python_executable=Path(sys.executable),
                prefer_windowless=False,
                supervisor_script=failing_script,
            )
            self.assertFalse(result.ok)
            self.assertFalse(result.running)
            self.assertTrue(boot_log.is_file())
            self.assertIsNotNone(result.boot_log_tail)
            tail = result.boot_log_tail or ""
            self.assertLessEqual(len(tail), BOOT_LOG_TAIL_MAX_CHARS)
            self.assertIn("boom: failed to bind", tail)
            self.assertIn("Bearer <redacted>", tail)
            self.assertNotIn("super_secret_token_999", tail)

    def test_start_supervisor_records_popen_oserror_in_boot_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            boot_log = default_boot_log_path(root)
            with patch(
                "tools.muai_launcher.subprocess.Popen",
                side_effect=OSError("spawn permission denied"),
            ):
                result = start_supervisor(root, boot_log_path=boot_log)

            self.assertFalse(result.ok)
            self.assertFalse(result.running)
            self.assertTrue(boot_log.is_file())
            self.assertIn("spawn permission denied", result.boot_log_tail or "")

    def test_stop_supervisor_idempotent_when_stopped_and_falls_back_on_unknown_shutdown(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            disc = default_discovery_path(root)

            # 1. 未运行时幂等返回
            idle_res = stop_supervisor(root, discovery_path=disc)
            self.assertTrue(idle_res.ok)
            self.assertFalse(idle_res.running)
            self.assertTrue(idle_res.already_stopped)

            # 2. 旧版 Supervisor 不支持 shutdown RPC 时回退到 stop RPC
            disc.parent.mkdir(parents=True, exist_ok=True)
            disc.write_text(
                json.dumps(
                    {
                        "pid": 24680,
                        "host": "127.0.0.1",
                        "port": 54321,
                        "token": "legacy-token",
                        "protocol_version": 1,
                    }
                ),
                encoding="utf-8",
            )
            running_probe = ProbeResult(
                running=True, pid=24680, status={"state": "RUNNING", "pid": 24680}
            )
            rpc_calls: list[str] = []

            def _fake_rpc(
                _host: str,
                _port: int,
                _token: str,
                method: str,
                *,
                params: dict[str, object] | None = None,
                timeout: float = 0.5,
            ) -> tuple[int, dict[str, object]]:
                rpc_calls.append(method)
                if method == "shutdown":
                    return (
                        400,
                        {
                            "ok": False,
                            "error": {
                                "code": "invalid_request",
                                "message": "未知 method：shutdown",
                            },
                        },
                    )
                return 200, {"ok": True, "result": {"state": "STOPPED", "pid": 24680}}

            with (
                patch("tools.muai_launcher.probe_supervisor", return_value=running_probe),
                patch("tools.muai_launcher._call_rpc", side_effect=_fake_rpc),
            ):
                fallback_res = stop_supervisor(root, discovery_path=disc, timeout_seconds=1.0)

            self.assertTrue(fallback_res.ok)
            self.assertEqual(rpc_calls, ["shutdown", "stop"])
            self.assertIn("回退", fallback_res.message)

    def test_cli_status_and_restart_json_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = main(["status", "--project-root", str(root), "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(buf.getvalue())
            self.assertFalse(payload["running"])
            self.assertEqual(payload["reason"], "discovery_missing")

            fake_start = LaunchResult(
                ok=True,
                action="start",
                running=True,
                pid=7777,
                status={"state": "STOPPED"},
                boot_log_path=str(default_boot_log_path(root)),
                message="ok",
            )
            with patch("tools.muai_launcher.start_supervisor", return_value=fake_start):
                res = restart_supervisor(root, auto_start=False)
            self.assertTrue(res.ok)
            self.assertEqual(res.action, "restart")
            self.assertEqual(res.pid, 7777)

    def test_end_to_end_real_supervisor_detached_start_status_idempotent_and_stop(self) -> None:
        real_script = DEFAULT_PROJECT_ROOT / "tools" / "muai_supervisor.py"
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            disc = default_discovery_path(root)
            boot_log = default_boot_log_path(root)

            # 写入一个损坏的残留发现文件，验证启动器可自动恢复
            disc.parent.mkdir(parents=True, exist_ok=True)
            disc.write_text("{stale-corrupt", encoding="utf-8")

            started = start_supervisor(
                root,
                auto_start=False,
                boot_log_path=boot_log,
                discovery_path=disc,
                wait_seconds=8.0,
                python_executable=Path(sys.executable),
                prefer_windowless=False,
                supervisor_script=real_script,
            )
            try:
                self.assertTrue(started.ok, msg=f"{started.message}\n{started.boot_log_tail}")
                self.assertTrue(started.running)
                self.assertFalse(started.already_running)
                self.assertIsNotNone(started.pid)
                self.assertTrue(boot_log.is_file())
                self.assertTrue(disc.is_file())

                probed = probe_supervisor(disc)
                self.assertTrue(probed.running)
                self.assertEqual(probed.pid, started.pid)
                self.assertIsNotNone(probed.status)
                self.assertEqual((probed.status or {}).get("state"), "STOPPED")

                # 防双开：再次 start 幂等返回同一 PID
                duplicate = start_supervisor(
                    root,
                    auto_start=False,
                    boot_log_path=boot_log,
                    discovery_path=disc,
                    wait_seconds=2.0,
                    python_executable=Path(sys.executable),
                    prefer_windowless=False,
                    supervisor_script=real_script,
                )
                self.assertTrue(duplicate.ok)
                self.assertTrue(duplicate.already_running)
                self.assertEqual(duplicate.pid, started.pid)

                # 优雅停止：通过 shutdown RPC 退出并清理发现文件
                stopped = stop_supervisor(root, discovery_path=disc, timeout_seconds=8.0)
                self.assertTrue(stopped.ok, msg=stopped.message)
                self.assertFalse(stopped.running)
                self.assertFalse(disc.exists())
                self.assertFalse(probe_supervisor(disc).running)

                # 再次 stop 幂等返回
                stopped_again = stop_supervisor(root, discovery_path=disc, timeout_seconds=2.0)
                self.assertTrue(stopped_again.ok)
                self.assertTrue(stopped_again.already_stopped)
            finally:
                if probe_supervisor(disc).running:
                    stop_supervisor(root, discovery_path=disc, timeout_seconds=5.0)
