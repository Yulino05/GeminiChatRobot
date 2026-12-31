from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import suppress
from pathlib import Path
from typing import Any

from tools.muai_ctl import run_cli
from tools.muai_ipc_client import IpcErrorCode, MuaiIpcClient
from tools.muai_mcp_bridge import MuaiMcpBridge
from tools.muai_supervisor import DEFAULT_PROJECT_ROOT, Supervisor, SupervisorState

_FAKE_MUAI = (
    "import json,sys\n"
    "print('fake-muai-ready', flush=True)\n"
    "for line in sys.stdin:\n"
    "    try:\n"
    "        if json.loads(line).get('op') == 'shutdown':\n"
    "            break\n"
    "    except Exception:\n"
    "        pass\n"
)

_CRASHING_MUAI = "import sys; sys.exit(2)"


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


def _run_mcp_messages(
    bridge: MuaiMcpBridge,
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    stdin = io.StringIO("\n".join(json.dumps(msg) for msg in messages) + "\n")
    stdout = io.StringIO()
    exit_code = bridge.serve_streams(stdin, stdout)
    assert exit_code == 0
    return [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]


class TestMuaiThinClientsE2E(unittest.TestCase):
    def test_cross_module_linkage_and_reconnect_after_client_and_mcp_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            env = root / ".env"
            env.write_text(
                "NAPCAT_WS_URL=ws://127.0.0.1:3001\nGEMINI_MODEL=test-model\n",
                encoding="utf-8",
            )
            discovery = root / "runtime" / "supervisor_ipc.json"
            supervisor = Supervisor(
                root,
                command=[sys.executable, "-c", _FAKE_MUAI],
                env_path=env,
                discovery_path=discovery,
                auto_restart=False,
            )
            supervisor.start_service()
            try:
                client1 = MuaiIpcClient(project_root=root, timeout_seconds=3.0)
                started = client1.start()
                self.assertTrue(started.ok)
                assert started.result is not None
                self.assertEqual(started.result["state"], SupervisorState.RUNNING.value)
                child_pid = started.result["child_pid"]
                self.assertIsInstance(child_pid, int)

                # CLI 读取同一 Supervisor 状态
                out, err = io.StringIO(), io.StringIO()
                ctl_code = run_cli(
                    ["--project-root", str(root), "--json", "status"],
                    stdout=out,
                    stderr=err,
                )
                self.assertEqual(ctl_code, 0, msg=err.getvalue())
                ctl_payload = json.loads(out.getvalue())
                self.assertTrue(ctl_payload["ok"])
                self.assertEqual(ctl_payload["result"]["state"], SupervisorState.RUNNING.value)
                self.assertEqual(ctl_payload["result"]["child_pid"], child_pid)

                # 独立 MCP 桥接子进程连接查询后经 stdin EOF 退出
                bridge_script = DEFAULT_PROJECT_ROOT / "tools" / "muai_mcp_bridge.py"
                mcp_input = (
                    "\n".join(
                        json.dumps(msg)
                        for msg in (
                            {
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "initialize",
                                "params": {"protocolVersion": "2024-11-05"},
                            },
                            {"jsonrpc": "2.0", "method": "notifications/initialized"},
                            {
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "tools/call",
                                "params": {"name": "muai_status", "arguments": {}},
                            },
                        )
                    )
                    + "\n"
                )
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(bridge_script),
                        "--project-root",
                        str(root),
                        "--timeout",
                        "3.0",
                    ],
                    input=mcp_input,
                    text=True,
                    capture_output=True,
                    timeout=15,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                mcp_lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
                self.assertEqual(len(mcp_lines), 2)
                tool_result = mcp_lines[1]["result"]
                self.assertFalse(tool_result["isError"])
                self.assertEqual(
                    tool_result["structuredContent"]["result"]["state"],
                    SupervisorState.RUNNING.value,
                )
                self.assertEqual(
                    tool_result["structuredContent"]["result"]["child_pid"],
                    child_pid,
                )

                # 丢弃原客户端对象后，Supervisor 与假 MUAI 仍保持运行且 PID 不变
                del client1
                self.assertEqual(supervisor.state, SupervisorState.RUNNING)

                client2 = MuaiIpcClient(project_root=root, timeout_seconds=3.0)
                reconnected_status = client2.status()
                self.assertTrue(reconnected_status.ok)
                assert reconnected_status.result is not None
                self.assertEqual(reconnected_status.result["state"], SupervisorState.RUNNING.value)
                self.assertEqual(reconnected_status.result["child_pid"], child_pid)

                out2, err2 = io.StringIO(), io.StringIO()
                ctl_code2 = run_cli(
                    ["--project-root", str(root), "--json", "status"],
                    stdout=out2,
                    stderr=err2,
                )
                self.assertEqual(ctl_code2, 0)
                self.assertEqual(json.loads(out2.getvalue())["result"]["child_pid"], child_pid)

                bridge2 = MuaiMcpBridge(MuaiIpcClient(project_root=root, timeout_seconds=3.0))
                bridge2_out = _run_mcp_messages(
                    bridge2,
                    [
                        {
                            "jsonrpc": "2.0",
                            "id": 10,
                            "method": "tools/call",
                            "params": {"name": "muai_status", "arguments": {}},
                        }
                    ],
                )
                self.assertEqual(
                    bridge2_out[0]["result"]["structuredContent"]["result"]["child_pid"],
                    child_pid,
                )
            finally:
                _close_supervisor(supervisor)

    def test_config_update_pending_restart_logs_health_and_graceful_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            env = root / ".env"
            secret_api_key = "fake-secret-api-key-987654"
            env.write_text(
                f"GEMINI_API_KEY={secret_api_key}\n"
                "GEMINI_MODEL=old-model\n"
                "GROUP_COOLDOWN_SECONDS=5.0\n",
                encoding="utf-8",
            )
            discovery = root / "runtime" / "supervisor_ipc.json"
            supervisor = Supervisor(
                root,
                command=[sys.executable, "-c", _FAKE_MUAI],
                env_path=env,
                discovery_path=discovery,
                auto_restart=False,
            )
            supervisor.start_service()
            try:
                client = MuaiIpcClient(project_root=root, timeout_seconds=3.0)
                bridge = MuaiMcpBridge(client)

                # 通过 MCP 读取配置，验证敏感键脱敏
                cfg_get_res = _run_mcp_messages(
                    bridge,
                    [
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {"name": "muai_config_get", "arguments": {}},
                        }
                    ],
                )
                cfg_structured = cfg_get_res[0]["result"]["structuredContent"]
                self.assertTrue(cfg_structured["ok"])
                api_key_entry = cfg_structured["result"]["values"]["GEMINI_API_KEY"]
                self.assertTrue(api_key_entry["is_sensitive"])
                self.assertTrue(api_key_entry["has_value"])
                self.assertEqual(api_key_entry["masked"], "********")
                self.assertNotIn(secret_api_key, json.dumps(cfg_get_res))

                # 通过 CLI 更新需重启生效的配置项，验证 pending_restart=True
                out_upd, err_upd = io.StringIO(), io.StringIO()
                self.assertEqual(
                    run_cli(
                        [
                            "--project-root",
                            str(root),
                            "config",
                            "update",
                            "--set",
                            "GEMINI_MODEL=new-model",
                            "--json",
                        ],
                        stdout=out_upd,
                        stderr=err_upd,
                    ),
                    0,
                )
                upd_payload = json.loads(out_upd.getvalue())
                self.assertTrue(upd_payload["ok"])
                self.assertTrue(upd_payload["result"]["pending_restart"])

                status_before = client.status()
                self.assertTrue(status_before.ok)
                assert status_before.result is not None
                self.assertTrue(status_before.result["pending_restart"])

                # 通过 MCP 执行 restart，验证 pending_restart 清零并启动假 MUAI
                restart_res = _run_mcp_messages(
                    bridge,
                    [
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {"name": "muai_restart", "arguments": {}},
                        }
                    ],
                )
                restart_payload = restart_res[0]["result"]["structuredContent"]
                self.assertTrue(restart_payload["ok"])
                self.assertFalse(restart_payload["result"]["pending_restart"])
                self.assertEqual(restart_payload["result"]["state"], SupervisorState.RUNNING.value)
                self.assertIsInstance(restart_payload["result"]["child_pid"], int)

                # 验证 logs 与 health_check
                out_logs, err_logs = io.StringIO(), io.StringIO()
                self.assertEqual(
                    run_cli(
                        ["--project-root", str(root), "logs", "--json"],
                        stdout=out_logs,
                        stderr=err_logs,
                    ),
                    0,
                )
                log_items = json.loads(out_logs.getvalue())["result"]["items"]
                self.assertTrue(any("MUAI started" in item["message"] for item in log_items))

                health_res = _run_mcp_messages(
                    bridge,
                    [
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {"name": "muai_health_check", "arguments": {}},
                        }
                    ],
                )
                health_payload = health_res[0]["result"]["structuredContent"]
                self.assertTrue(health_payload["ok"])
                self.assertEqual(health_payload["result"]["config"], "ok")
                self.assertEqual(
                    health_payload["result"]["status"]["state"], SupervisorState.RUNNING.value
                )

                # 优雅停止
                out_stop, err_stop = io.StringIO(), io.StringIO()
                self.assertEqual(
                    run_cli(
                        ["--project-root", str(root), "stop", "--json"],
                        stdout=out_stop,
                        stderr=err_stop,
                    ),
                    0,
                )
                stop_payload = json.loads(out_stop.getvalue())
                self.assertTrue(stop_payload["ok"])
                self.assertEqual(stop_payload["result"]["state"], SupervisorState.STOPPED.value)
                self.assertIsNone(stop_payload["result"]["child_pid"])
            finally:
                _close_supervisor(supervisor)

    def test_deterministic_errors_on_missing_stale_and_failed_child(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            # 1) 发现文件缺失 -> discovery_missing
            missing_client = MuaiIpcClient(project_root=root, timeout_seconds=1.0)
            missing_resp = missing_client.status()
            self.assertFalse(missing_resp.ok)
            assert missing_resp.error is not None
            self.assertEqual(missing_resp.error.code, IpcErrorCode.DISCOVERY_MISSING)

            out_m, err_m = io.StringIO(), io.StringIO()
            code_m = run_cli(
                ["--project-root", str(root), "status", "--json"],
                stdout=out_m,
                stderr=err_m,
            )
            self.assertNotEqual(code_m, 0)
            self.assertEqual(
                json.loads(out_m.getvalue())["error"]["code"],
                IpcErrorCode.DISCOVERY_MISSING.value,
            )

            missing_mcp = _run_mcp_messages(
                MuaiMcpBridge(missing_client),
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "muai_status", "arguments": {}},
                    }
                ],
            )
            self.assertTrue(missing_mcp[0]["result"]["isError"])
            self.assertEqual(
                missing_mcp[0]["result"]["structuredContent"]["error"]["code"],
                IpcErrorCode.DISCOVERY_MISSING.value,
            )

            # 2) 真实关闭后的过期发现文件 -> discovery_stale（无 Token 泄露）
            stale_copy = root / "runtime" / "stale_ipc.json"
            discovery = root / "runtime" / "supervisor_ipc.json"
            temp_sup = Supervisor(
                root,
                command=[sys.executable, "-c", _FAKE_MUAI],
                discovery_path=discovery,
                auto_restart=False,
            )
            temp_sup.start_service()
            try:
                stale_token = temp_sup.token
                stale_copy.write_text(discovery.read_text(encoding="utf-8"), encoding="utf-8")
            finally:
                _close_supervisor(temp_sup)

            stale_client = MuaiIpcClient(discovery_path=stale_copy, timeout_seconds=4.0)
            stale_resp = stale_client.status()
            self.assertFalse(stale_resp.ok)
            assert stale_resp.error is not None
            self.assertEqual(stale_resp.error.code, IpcErrorCode.DISCOVERY_STALE)
            self.assertNotIn(stale_token, json.dumps(stale_resp.to_dict()))

            # 3) 假 MUAI 崩溃进入 FAILED -> status 返回 FAILED，再次 start 返回 child_crashed
            crash_sup = Supervisor(
                root,
                command=[sys.executable, "-c", _CRASHING_MUAI],
                discovery_path=discovery,
                auto_restart=False,
            )
            crash_sup.start_service()
            try:
                crash_token = crash_sup.token
                crash_client = MuaiIpcClient(project_root=root, timeout_seconds=3.0)
                crash_client.start()

                deadline = time.monotonic() + 5.0
                while crash_sup.state != SupervisorState.FAILED and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(crash_sup.state, SupervisorState.FAILED)

                failed_status = crash_client.status()
                self.assertTrue(failed_status.ok)
                assert failed_status.result is not None
                self.assertEqual(failed_status.result["state"], SupervisorState.FAILED.value)

                out_c, err_c = io.StringIO(), io.StringIO()
                code_c = run_cli(
                    ["--project-root", str(root), "start", "--json"],
                    stdout=out_c,
                    stderr=err_c,
                )
                self.assertNotEqual(code_c, 0)
                cli_err_payload = json.loads(out_c.getvalue())
                self.assertFalse(cli_err_payload["ok"])
                self.assertEqual(cli_err_payload["error"]["code"], IpcErrorCode.CHILD_CRASHED.value)
                self.assertNotIn(crash_token, out_c.getvalue())

                mcp_c = _run_mcp_messages(
                    MuaiMcpBridge(crash_client),
                    [
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {"name": "muai_start", "arguments": {}},
                        }
                    ],
                )
                self.assertTrue(mcp_c[0]["result"]["isError"])
                self.assertEqual(
                    mcp_c[0]["result"]["structuredContent"]["error"]["code"],
                    IpcErrorCode.CHILD_CRASHED.value,
                )
                self.assertNotIn(crash_token, json.dumps(mcp_c))
            finally:
                _close_supervisor(crash_sup)


if __name__ == "__main__":
    unittest.main()
