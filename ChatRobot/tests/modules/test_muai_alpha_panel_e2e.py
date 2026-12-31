"""MUAI Local Alpha 控制面板与临时 Supervisor 的 100% 离线跨模块串联及断连保活测试。"""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import unittest
from contextlib import suppress
from pathlib import Path
from typing import Any

from tools.alpha_panel.server import AlphaPanelServer
from tools.alpha_panel.ui import (
    PANEL_CSRF_HEADER,
    PANEL_CSRF_VALUE,
    PANEL_SECTIONS,
    SENSITIVE_MASK_PLACEHOLDER,
)
from tools.muai_supervisor import Supervisor, SupervisorState

_FAKE_MUAI_CHILD = (
    "import json, sys\n"
    "for line in sys.stdin:\n"
    "    try:\n"
    "        if json.loads(line).get('op') == 'shutdown':\n"
    "            break\n"
    "    except Exception:\n"
    "        pass\n"
)


def _close_panel_server(server: AlphaPanelServer | None) -> None:
    """确定性关闭本机 AlphaPanel HTTP 测试服：shutdown -> server_close -> thread.join。"""
    if server is None:
        return
    try:
        server.close()
    finally:
        thread = getattr(server, "_thread", None)
        httpd = getattr(server, "_httpd", None)
        if httpd is not None:
            if isinstance(thread, threading.Thread) and thread.is_alive():
                with suppress(OSError):
                    httpd.shutdown()
            with suppress(OSError):
                httpd.server_close()
        if isinstance(thread, threading.Thread) and thread.is_alive():
            thread.join(timeout=3.0)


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


def _http_request(
    server: AlphaPanelServer,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    include_csrf: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    headers: dict[str, str] = {"Connection": "close"}
    if include_csrf:
        headers[PANEL_CSRF_HEADER] = PANEL_CSRF_VALUE
    raw_body: bytes | None = None
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    conn = http.client.HTTPConnection(server.host, server.port, timeout=5.0)
    try:
        conn.request(method, path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, resp.read()
    finally:
        conn.close()


def _http_json(
    server: AlphaPanelServer,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    include_csrf: bool = True,
) -> tuple[int, dict[str, Any], str]:
    status, _, raw = _http_request(server, method, path, body=body, include_csrf=include_csrf)
    text = raw.decode("utf-8")
    return status, json.loads(text), text


class TestMuaiAlphaPanelE2E(unittest.TestCase):
    def test_panel_full_lifecycle_config_restart_and_persistence_after_panel_close(self) -> None:
        fake_secret = "fake-secret-key-for-e2e-test"
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            env_path = root / ".env"
            env_path.write_text(
                f"NAPCAT_WS_URL=ws://127.0.0.1:3001\n"
                f"GEMINI_API_KEY={fake_secret}\n"
                f"GEMINI_MODEL=initial-model\n",
                encoding="utf-8",
            )
            discovery_path = root / "runtime" / "supervisor_ipc.json"

            supervisor = Supervisor(
                root,
                command=[sys.executable, "-c", _FAKE_MUAI_CHILD],
                env_path=env_path,
                discovery_path=discovery_path,
                auto_restart=False,
            )
            panel1: AlphaPanelServer | None = None
            panel2: AlphaPanelServer | None = None
            supervisor.start_service()
            try:
                panel1 = AlphaPanelServer(
                    project_root=root,
                    discovery_path=discovery_path,
                    port=0,
                )
                panel1.start()

                # 1. GET / -> 200 HTML with all 5 sections and zero external URLs
                html_status, html_headers, html_raw = _http_request(
                    panel1, "GET", "/", include_csrf=False
                )
                self.assertEqual(html_status, 200)
                self.assertEqual(html_headers.get("content-type"), "text/html; charset=utf-8")
                html_text = html_raw.decode("utf-8")
                for section_id, _ in PANEL_SECTIONS:
                    self.assertIn(f'id="section-{section_id}"', html_text)
                self.assertNotIn("http://", html_text)
                self.assertNotIn("https://", html_text)
                self.assertNotIn("//cdn", html_text)

                # 2. POST /api/start -> RUNNING + child_pid
                start_status, start_payload, _ = _http_json(panel1, "POST", "/api/start", body={})
                self.assertEqual(start_status, 200)
                self.assertTrue(start_payload["ok"])
                self.assertEqual(start_payload["result"]["state"], SupervisorState.RUNNING.value)
                first_pid = start_payload["result"]["child_pid"]
                self.assertIsInstance(first_pid, int)

                # 3. GET /api/status, /api/logs, /api/health, /api/timeline-summary
                st_code, st_payload, st_text = _http_json(panel1, "GET", "/api/status")
                self.assertEqual(st_code, 200)
                self.assertEqual(st_payload["result"]["state"], SupervisorState.RUNNING.value)
                self.assertEqual(st_payload["result"]["child_pid"], first_pid)
                self.assertNotIn(supervisor.token, st_text)

                logs_code, logs_payload, logs_text = _http_json(panel1, "GET", "/api/logs")
                self.assertEqual(logs_code, 200)
                log_messages = [item["message"] for item in logs_payload["result"]["items"]]
                self.assertTrue(any("MUAI started" in msg for msg in log_messages))
                self.assertNotIn(supervisor.token, logs_text)

                health_code, health_payload, health_text = _http_json(panel1, "GET", "/api/health")
                self.assertEqual(health_code, 200)
                self.assertEqual(health_payload["result"]["config"], "ok")
                self.assertEqual(
                    health_payload["result"]["status"]["state"], SupervisorState.RUNNING.value
                )
                self.assertNotIn(supervisor.token, health_text)

                tl_code, tl_payload, tl_text = _http_json(panel1, "GET", "/api/timeline-summary")
                self.assertEqual(tl_code, 200)
                self.assertTrue(tl_payload["ok"])
                self.assertFalse(tl_payload["result"]["business_timeline_implemented"])
                self.assertEqual(tl_payload["result"]["health"]["config"], "ok")
                self.assertEqual(
                    tl_payload["result"]["status"]["state"], SupervisorState.RUNNING.value
                )
                self.assertTrue(
                    any(
                        "MUAI started" in ev["message"]
                        for ev in tl_payload["result"]["recent_events"]
                    )
                )
                self.assertNotIn(supervisor.token, tl_text)

                # 4. GET /api/memory-approvals -> 200 implemented == False
                mem_code, mem_payload, _ = _http_json(panel1, "GET", "/api/memory-approvals")
                self.assertEqual(mem_code, 200)
                self.assertTrue(mem_payload["ok"])
                self.assertFalse(mem_payload["implemented"])
                self.assertEqual(mem_payload["items"], [])

                # 5. GET /api/config -> GEMINI_API_KEY masked, secret never leaked
                cfg_code, cfg_payload, cfg_text = _http_json(panel1, "GET", "/api/config")
                self.assertEqual(cfg_code, 200)
                self.assertNotIn(fake_secret, cfg_text)
                self.assertNotIn(supervisor.token, cfg_text)
                api_key_entry = cfg_payload["result"]["values"]["GEMINI_API_KEY"]
                self.assertTrue(api_key_entry["has_value"])
                self.assertEqual(api_key_entry["masked"], SENSITIVE_MASK_PLACEHOLDER)

                # 6. POST /api/config with mask placeholder -> 400 & .env untouched
                mask_code, mask_payload, _ = _http_json(
                    panel1,
                    "POST",
                    "/api/config",
                    body={"values": {"GEMINI_API_KEY": SENSITIVE_MASK_PLACEHOLDER}},
                )
                self.assertEqual(mask_code, 400)
                self.assertFalse(mask_payload["ok"])
                self.assertEqual(mask_payload["error"]["code"], "invalid_config")
                env_after_mask = env_path.read_text(encoding="utf-8")
                self.assertIn(f"GEMINI_API_KEY={fake_secret}", env_after_mask)
                self.assertNotIn(SENSITIVE_MASK_PLACEHOLDER, env_after_mask)

                # 7. POST /api/config with GEMINI_MODEL -> 200, pending_restart == True
                upd_code, upd_payload, _ = _http_json(
                    panel1,
                    "POST",
                    "/api/config",
                    body={"values": {"GEMINI_MODEL": "updated-model"}},
                )
                self.assertEqual(upd_code, 200)
                self.assertTrue(upd_payload["ok"])
                self.assertTrue(upd_payload["result"]["pending_restart"])
                self.assertIn("GEMINI_MODEL=updated-model", env_path.read_text(encoding="utf-8"))

                # 8. POST /api/restart -> 200, pending_restart == False, new child_pid
                rst_code, rst_payload, _ = _http_json(panel1, "POST", "/api/restart", body={})
                self.assertEqual(rst_code, 200)
                self.assertTrue(rst_payload["ok"])
                self.assertEqual(rst_payload["result"]["state"], SupervisorState.RUNNING.value)
                self.assertFalse(rst_payload["result"]["pending_restart"])
                second_pid = rst_payload["result"]["child_pid"]
                self.assertIsInstance(second_pid, int)
                self.assertNotEqual(second_pid, first_pid)

                # 9. Close panel1 -> Supervisor & child stay RUNNING with exact same PID
                _close_panel_server(panel1)
                panel1 = None
                self.assertEqual(supervisor.state, SupervisorState.RUNNING)
                self.assertEqual(supervisor.status()["child_pid"], second_pid)

                # 10. Start fresh panel2 -> reads RUNNING with exact same child_pid
                panel2 = AlphaPanelServer(
                    project_root=root,
                    discovery_path=discovery_path,
                    port=0,
                )
                panel2.start()
                reconn_code, reconn_payload, _ = _http_json(panel2, "GET", "/api/status")
                self.assertEqual(reconn_code, 200)
                self.assertEqual(reconn_payload["result"]["state"], SupervisorState.RUNNING.value)
                self.assertEqual(reconn_payload["result"]["child_pid"], second_pid)

                # 11. POST /api/stop via panel2 -> 200, STOPPED, child_pid is None
                stop_code, stop_payload, _ = _http_json(panel2, "POST", "/api/stop", body={})
                self.assertEqual(stop_code, 200)
                self.assertTrue(stop_payload["ok"])
                self.assertEqual(stop_payload["result"]["state"], SupervisorState.STOPPED.value)
                self.assertIsNone(stop_payload["result"]["child_pid"])
            finally:
                _close_panel_server(panel1)
                _close_panel_server(panel2)
                _close_supervisor(supervisor)

    def test_panel_graceful_error_propagation_when_supervisor_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            discovery_path = root / "runtime" / "supervisor_ipc.json"
            panel = AlphaPanelServer(
                project_root=root,
                discovery_path=discovery_path,
                port=0,
            )
            panel.start()
            try:
                for _ in range(2):
                    code, payload, _ = _http_json(panel, "GET", "/api/status")
                    self.assertEqual(code, 503)
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["error"]["code"], "discovery_missing")
            finally:
                _close_panel_server(panel)


if __name__ == "__main__":
    unittest.main()
