from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import suppress
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from tools.muai_supervisor import (
    DEFAULT_PROJECT_ROOT,
    Supervisor,
    SupervisorState,
    _parse_args,
    main,
)

_CHILD = (
    "import json,sys,time\n"
    "for line in sys.stdin:\n"
    "    try:\n"
    "        if json.loads(line).get('op') == 'shutdown': break\n"
    "    except Exception: pass\n"
)

_UNRESPONSIVE_CHILD = "import sys,time\nwhile True:\n    time.sleep(0.2)\n"


def _close_supervisor(supervisor: Supervisor | None) -> None:
    """确定性关闭 Supervisor 本机 RPC HTTP 测试服：shutdown -> server_close -> thread.join。"""
    if supervisor is None:
        return
    try:
        supervisor.close()
    finally:
        rpc_thread = getattr(supervisor, "_rpc_thread", None)
        rpc_server = getattr(supervisor, "_rpc_server", None)
        rpc_started = bool(getattr(supervisor, "_rpc_started", False))
        if rpc_server is not None:
            if rpc_started and isinstance(rpc_thread, threading.Thread) and rpc_thread.is_alive():
                with suppress(OSError):
                    rpc_server.shutdown()
            with suppress(OSError):
                rpc_server.server_close()
        if isinstance(rpc_thread, threading.Thread) and rpc_thread.is_alive():
            rpc_thread.join(timeout=3.0)
        monitor_thread = getattr(supervisor, "_monitor_thread", None)
        if isinstance(monitor_thread, threading.Thread) and monitor_thread.is_alive():
            monitor_thread.join(timeout=2.0)


def _post_rpc(
    host: str,
    port: int,
    *,
    body: str | bytes | None,
    headers: dict[str, str],
    timeout: float = 2.0,
) -> tuple[int, dict[str, Any]]:
    req_headers = {"Connection": "close", **headers}
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("POST", "/rpc", body=body, headers=req_headers)
        response = conn.getresponse()
        raw = response.read()
        return response.status, json.loads(raw.decode("utf-8"))
    finally:
        conn.close()


class TestMuaiSupervisor(unittest.TestCase):
    def test_lifecycle_and_discovery_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            env = root / ".env"
            env.write_text("NAPCAT_WS_URL=ws://127.0.0.1:3001\n", encoding="utf-8")
            discovery = root / "runtime" / "supervisor_ipc.json"
            supervisor = Supervisor(
                root,
                command=[sys.executable, "-c", _CHILD],
                env_path=env,
                discovery_path=discovery,
                auto_restart=False,
            )
            supervisor.start_service()
            try:
                self.assertTrue(discovery.is_file())
                self.assertEqual(supervisor.start()["state"], SupervisorState.RUNNING.value)
                self.assertEqual(supervisor.start()["state"], SupervisorState.RUNNING.value)
                self.assertEqual(supervisor.stop()["state"], SupervisorState.STOPPED.value)
            finally:
                _close_supervisor(supervisor)
            self.assertFalse(discovery.exists())

    def test_rpc_auth_and_structured_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            supervisor = Supervisor(
                root, command=[sys.executable, "-c", _CHILD], auto_restart=False
            )
            supervisor.start_service()
            try:
                host, port = supervisor.address
                body = json.dumps(
                    {"protocol_version": 1, "request_id": "1", "method": "status", "params": {}}
                )
                unauth_status, unauth_payload = _post_rpc(
                    host,
                    port,
                    body=body,
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(unauth_status, 401)
                self.assertFalse(unauth_payload["ok"])

                ok_status, payload = _post_rpc(
                    host,
                    port,
                    body=body,
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {supervisor.token}",
                    },
                )
                self.assertEqual(ok_status, 200)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["result"]["state"], SupervisorState.STOPPED.value)

                wrong_token_status, wrong_token_payload = _post_rpc(
                    host,
                    port,
                    body=body,
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": "Bearer wrong-token",
                    },
                )
                self.assertEqual(wrong_token_status, 401)
                self.assertFalse(wrong_token_payload["ok"])
                self.assertEqual(wrong_token_payload["error"]["code"], "unauthorized")

                invalid_json_status, invalid_json_payload = _post_rpc(
                    host,
                    port,
                    body="{not-valid-json",
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {supervisor.token}",
                    },
                )
                self.assertEqual(invalid_json_status, 400)
                self.assertFalse(invalid_json_payload["ok"])
                self.assertEqual(invalid_json_payload["error"]["code"], "invalid_request")

                oversized_status, oversized_payload = _post_rpc(
                    host,
                    port,
                    body=None,
                    headers={
                        "Content-Type": "application/json",
                        "Content-Length": str(64 * 1024 + 1),
                        "Authorization": f"Bearer {supervisor.token}",
                    },
                )
                self.assertEqual(oversized_status, 413)
                self.assertFalse(oversized_payload["ok"])
                self.assertEqual(oversized_payload["error"]["code"], "body_too_large")
            finally:
                _close_supervisor(supervisor)

    def test_running_discovery_rejects_duplicate_supervisor(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            discovery = root / "runtime" / "supervisor_ipc.json"
            first = Supervisor(
                root, command=[sys.executable, "-c", _CHILD], discovery_path=discovery
            )
            first.start_service()
            second = Supervisor(
                root, command=[sys.executable, "-c", _CHILD], discovery_path=discovery
            )
            try:
                with self.assertRaises(RuntimeError):
                    second.start_service()
            finally:
                _close_supervisor(second)
                _close_supervisor(first)

    def test_crash_limit_enters_failed_without_infinite_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            crash_command = [sys.executable, "-c", "raise SystemExit(7)"]
            supervisor = Supervisor(root, command=crash_command, auto_restart=True)
            with (
                patch("tools.muai_supervisor.CRASH_LIMIT", 2),
                patch("tools.muai_supervisor.BACKOFF_SECONDS", (0.0,)),
            ):
                supervisor.start_service()
                try:
                    supervisor.start()
                    deadline = time.monotonic() + 2
                    while (
                        supervisor.state != SupervisorState.FAILED and time.monotonic() < deadline
                    ):
                        time.sleep(0.02)
                    self.assertEqual(supervisor.state, SupervisorState.FAILED)
                finally:
                    _close_supervisor(supervisor)

    def test_config_update_sets_pending_restart_and_restart_clears(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            env = root / ".env"
            env.write_text("GEMINI_MODEL=old\nGROUP_COOLDOWN_SECONDS=5\n", encoding="utf-8")
            supervisor = Supervisor(
                root, command=[sys.executable, "-c", _CHILD], env_path=env, auto_restart=False
            )
            supervisor.start_service()
            try:
                result = supervisor.dispatch(
                    {
                        "protocol_version": 1,
                        "request_id": "1",
                        "method": "config.update",
                        "params": {"values": {"GEMINI_MODEL": "new"}},
                    }
                )
                self.assertTrue(result["restart_required"])
                self.assertTrue(result["pending_restart"])
                self.assertTrue(supervisor.status()["pending_restart"])
                self.assertFalse(supervisor.restart()["pending_restart"])
            finally:
                _close_supervisor(supervisor)

    def test_stop_force_kills_unresponsive_child_after_grace_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            supervisor = Supervisor(
                root, command=[sys.executable, "-c", _UNRESPONSIVE_CHILD], auto_restart=False
            )
            with (
                patch("tools.muai_supervisor.STOP_GRACE_SECONDS", 0.15),
                patch.object(
                    Supervisor,
                    "_terminate_process_tree",
                    wraps=Supervisor._terminate_process_tree,
                ) as kill_spy,
            ):
                supervisor.start_service()
                try:
                    started = supervisor.start()
                    self.assertEqual(started["state"], SupervisorState.RUNNING.value)
                    stopped = supervisor.stop()
                    self.assertEqual(stopped["state"], SupervisorState.STOPPED.value)
                    self.assertIsNone(stopped["child_pid"])
                    kill_spy.assert_called_once()
                finally:
                    _close_supervisor(supervisor)

    def test_start_sets_platform_specific_process_group_kwargs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            for platform_name, expected_key in (
                ("win32", "creationflags"),
                ("linux", "start_new_session"),
            ):
                fake_proc = MagicMock()
                fake_proc.pid = 43210
                fake_proc.poll.return_value = None
                fake_proc.wait.return_value = 0
                fake_proc.stdin = MagicMock()
                fake_proc.stdout = None
                fake_proc.stderr = None
                supervisor = Supervisor(root, command=[sys.executable, "-c", _CHILD])
                try:
                    with (
                        patch("tools.muai_supervisor.sys.platform", platform_name),
                        patch(
                            "tools.muai_supervisor.subprocess.CREATE_NEW_PROCESS_GROUP",
                            0x200,
                            create=True,
                        ),
                        patch(
                            "tools.muai_supervisor.subprocess.Popen", return_value=fake_proc
                        ) as popen_mock,
                        patch("tools.muai_supervisor.threading.Thread"),
                    ):
                        supervisor.start()
                    _, kwargs = popen_mock.call_args
                    if expected_key == "creationflags":
                        self.assertEqual(kwargs.get("creationflags"), 0x200)
                        self.assertNotIn("start_new_session", kwargs)
                    else:
                        self.assertTrue(kwargs.get("start_new_session"))
                        self.assertNotIn("creationflags", kwargs)
                finally:
                    supervisor._rpc_server.server_close()

    def test_corrupt_and_stale_discovery_overwritten_and_owner_check_protects_foreign_file(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            discovery = root / "runtime" / "supervisor_ipc.json"
            discovery.parent.mkdir(parents=True, exist_ok=True)

            # 1. 损坏的发现文件应被新 Supervisor 安全覆写
            discovery.write_text("{corrupt-json", encoding="utf-8")
            first = Supervisor(
                root, command=[sys.executable, "-c", _CHILD], discovery_path=discovery
            )
            first.start_service()
            try:
                written = json.loads(discovery.read_text(encoding="utf-8"))
                self.assertEqual(written["pid"], os.getpid())
                self.assertEqual(written["token"], first.token)
            finally:
                _close_supervisor(first)
            self.assertFalse(discovery.exists())

            # 2. 指向不可达端口的旧发现文件应探活失败并被覆写
            discovery.write_text(
                json.dumps(
                    {
                        "pid": 999999,
                        "host": "127.0.0.1",
                        "port": 1,
                        "token": "stale-token",
                        "protocol_version": 1,
                    }
                ),
                encoding="utf-8",
            )
            second = Supervisor(
                root, command=[sys.executable, "-c", _CHILD], discovery_path=discovery
            )
            second.start_service()
            try:
                # 3. 退出清理前若发现文件已被他人（不同 pid 或 token）覆写，不得误删
                foreign = {
                    "pid": os.getpid() + 1,
                    "host": "127.0.0.1",
                    "port": 65530,
                    "token": "foreign-token",
                    "protocol_version": 1,
                }
                discovery.write_text(json.dumps(foreign), encoding="utf-8")
            finally:
                _close_supervisor(second)
            self.assertTrue(discovery.is_file())
            self.assertEqual(json.loads(discovery.read_text(encoding="utf-8")), foreign)

    def test_supervisor_resolves_paths_independent_of_cwd(self) -> None:
        script_path = DEFAULT_PROJECT_ROOT / "tools" / "muai_supervisor.py"
        probe_code = (
            "import json, runpy; "
            f"ns = runpy.run_path({str(script_path)!r}); "
            "sup = ns['Supervisor'](); "
            "sup._rpc_server.server_close(); "
            "print(json.dumps({"
            "'root': str(sup.project_root), "
            "'env': str(sup.env_path), "
            "'main': sup.command[1]"
            "}))"
        )
        with tempfile.TemporaryDirectory() as external_cwd:
            help_run = subprocess.run(
                [sys.executable, str(script_path), "--help"],
                cwd=external_cwd,
                capture_output=True,
                text=True,
                check=False,
            )
            completed = subprocess.run(
                [sys.executable, "-c", probe_code],
                cwd=external_cwd,
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(help_run.returncode, 0, msg=help_run.stderr)
        self.assertIn("--project-root", help_run.stdout)
        self.assertEqual(completed.returncode, 0, msg=completed.stderr)
        data = json.loads(completed.stdout.strip())
        self.assertEqual(Path(data["root"]), DEFAULT_PROJECT_ROOT)
        self.assertEqual(Path(data["env"]), DEFAULT_PROJECT_ROOT / ".env")
        self.assertEqual(Path(data["main"]), DEFAULT_PROJECT_ROOT / "src" / "main.py")

    def test_parse_args_auto_start_flag_defaults_false(self) -> None:
        default_args = _parse_args([])
        self.assertFalse(default_args.auto_start)
        self.assertEqual(default_args.project_root, DEFAULT_PROJECT_ROOT)

        enabled_args = _parse_args(["--auto-start"])
        self.assertTrue(enabled_args.auto_start)

    def test_main_auto_start_behavior_and_clean_exit(self) -> None:
        for argv, expect_start in (([], False), (["--auto-start"], True)):
            call_order: list[str] = []
            fake_sup = MagicMock()
            fake_sup.start_service.side_effect = lambda order=call_order: order.append(
                "start_service"
            )
            fake_sup.start.side_effect = lambda order=call_order: order.append("start")
            fake_sup.wait_for_shutdown.return_value = True
            fake_sup.close.side_effect = lambda order=call_order: order.append("close")

            with patch("tools.muai_supervisor.Supervisor", return_value=fake_sup):
                exit_code = main(argv)

            self.assertEqual(exit_code, 0)
            if expect_start:
                self.assertEqual(call_order, ["start_service", "start", "close"])
            else:
                self.assertEqual(call_order, ["start_service", "close"])
                fake_sup.start.assert_not_called()

    def test_shutdown_rpc_gracefully_stops_child_exits_main_and_cleans_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            discovery = root / "runtime" / "supervisor_ipc.json"
            real_supervisor = Supervisor(
                root,
                command=[sys.executable, "-c", _CHILD],
                discovery_path=discovery,
                auto_restart=False,
            )
            result_box: dict[str, int] = {}

            def _run_main() -> None:
                result_box["code"] = main(["--project-root", str(root), "--auto-start"])

            with patch("tools.muai_supervisor.Supervisor", return_value=real_supervisor):
                thread = threading.Thread(target=_run_main, daemon=True)
                thread.start()
                try:
                    deadline = time.monotonic() + 5.0
                    while not discovery.is_file() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(discovery.is_file())

                    while (
                        real_supervisor.state != SupervisorState.RUNNING
                        and time.monotonic() < deadline
                    ):
                        time.sleep(0.02)
                    self.assertEqual(real_supervisor.state, SupervisorState.RUNNING)

                    info = json.loads(discovery.read_text(encoding="utf-8"))
                    status_code, payload = _post_rpc(
                        info["host"],
                        int(info["port"]),
                        body=json.dumps(
                            {
                                "protocol_version": 1,
                                "request_id": "shutdown-1",
                                "method": "shutdown",
                                "params": {},
                            }
                        ),
                        headers={
                            "Content-Type": "application/json",
                            "Authorization": f"Bearer {info['token']}",
                        },
                        timeout=5.0,
                    )
                    self.assertEqual(status_code, 200)

                    self.assertTrue(payload["ok"])
                    self.assertTrue(payload["result"]["shutting_down"])
                    self.assertEqual(
                        payload["result"]["status"]["state"], SupervisorState.STOPPED.value
                    )
                    self.assertIsNone(payload["result"]["status"]["child_pid"])

                    thread.join(timeout=5.0)
                    self.assertFalse(thread.is_alive(), msg="main() 未在 shutdown RPC 后按期退出")
                    self.assertEqual(result_box.get("code"), 0)
                    self.assertFalse(discovery.exists())

                    with self.assertRaises(OSError):
                        probe = http.client.HTTPConnection(
                            info["host"], int(info["port"]), timeout=1
                        )
                        try:
                            probe.connect()
                        finally:
                            probe.close()
                finally:
                    _close_supervisor(real_supervisor)
                    if thread.is_alive():
                        thread.join(timeout=3.0)

    def test_shutdown_dispatch_when_stopped_signals_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            supervisor = Supervisor(
                root, command=[sys.executable, "-c", _CHILD], auto_restart=False
            )
            supervisor.start_service()
            try:
                self.assertFalse(supervisor.wait_for_shutdown(timeout=0.0))
                result = supervisor.dispatch(
                    {
                        "protocol_version": 1,
                        "request_id": "shutdown-idle",
                        "method": "shutdown",
                        "params": {},
                    }
                )
                self.assertTrue(result["shutting_down"])
                self.assertEqual(result["status"]["state"], SupervisorState.STOPPED.value)
                self.assertTrue(supervisor.wait_for_shutdown(timeout=0.0))
            finally:
                _close_supervisor(supervisor)

    def test_restart_while_running_does_not_race_into_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            supervisor = Supervisor(
                root, command=[sys.executable, "-c", _CHILD], auto_restart=False
            )
            supervisor.start_service()
            try:
                first = supervisor.start()
                self.assertEqual(first["state"], SupervisorState.RUNNING.value)
                first_pid = first["child_pid"]
                self.assertIsNotNone(first_pid)

                restarted = supervisor.restart()
                self.assertEqual(restarted["state"], SupervisorState.RUNNING.value)
                self.assertIsNotNone(restarted["child_pid"])
                self.assertNotEqual(restarted["child_pid"], first_pid)
                self.assertFalse(restarted["pending_restart"])

                time.sleep(0.1)
                self.assertEqual(supervisor.state, SupervisorState.RUNNING)
                self.assertEqual(supervisor.status()["crash_count"], 0)
            finally:
                _close_supervisor(supervisor)
