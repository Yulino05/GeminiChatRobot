"""MUAI Local Alpha 控制面板本机服务端与 MCP 配置导出的 100% 离线单元测试。"""

from __future__ import annotations

import http.client
import io
import json
import threading
import unittest
from contextlib import redirect_stdout, suppress
from pathlib import Path
from typing import Any

from tools.alpha_panel.server import (
    MAX_BODY_BYTES,
    MEMORY_APPROVALS_MESSAGE,
    AlphaPanelServer,
    build_mcp_server_config,
    main,
)
from tools.alpha_panel.ui import (
    PANEL_CSRF_HEADER,
    PANEL_CSRF_VALUE,
    SENSITIVE_MASK_PLACEHOLDER,
)
from tools.muai_ipc_client import IpcError, IpcErrorCode, IpcResponse


class FakeIpcClient:
    """完全离线的内存态 MuaiIpcClient 替身，记录所有调用并可注入响应。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.responses: dict[str, IpcResponse] = {
            "status": IpcResponse(
                ok=True,
                method="status",
                request_id="req-status",
                result={
                    "state": "RUNNING",
                    "pid": 1001,
                    "child_pid": 2002,
                    "crash_count": 0,
                    "pending_restart": False,
                },
            ),
            "start": IpcResponse(
                ok=True,
                method="start",
                request_id="req-start",
                result={"state": "RUNNING", "pid": 1001, "child_pid": 2002},
            ),
            "stop": IpcResponse(
                ok=True,
                method="stop",
                request_id="req-stop",
                result={"state": "STOPPED", "pid": 1001, "child_pid": None},
            ),
            "restart": IpcResponse(
                ok=True,
                method="restart",
                request_id="req-restart",
                result={"state": "RUNNING", "pid": 1001, "child_pid": 2003},
            ),
            "logs": IpcResponse(
                ok=True,
                method="logs",
                request_id="req-logs",
                result={
                    "items": [
                        {"level": "INFO", "message": "supervisor started"},
                        {"level": "WARNING", "message": "child restarted"},
                    ]
                },
            ),
            "config.get": IpcResponse(
                ok=True,
                method="config.get",
                request_id="req-cfg-get",
                result={
                    "schema": [
                        {
                            "key": "GEMINI_MODEL",
                            "value_type": "string",
                            "default": "gemini-2.5-flash",
                            "restart_required": False,
                            "sensitive": False,
                        },
                        {
                            "key": "GEMINI_API_KEY",
                            "value_type": "string",
                            "default": "",
                            "restart_required": True,
                            "sensitive": True,
                        },
                    ],
                    "values": {
                        "GEMINI_MODEL": {"value": "gemini-2.5-flash", "is_sensitive": False},
                        "GEMINI_API_KEY": {
                            "has_value": True,
                            "masked": SENSITIVE_MASK_PLACEHOLDER,
                            "is_sensitive": True,
                        },
                    },
                },
            ),
            "config.update": IpcResponse(
                ok=True,
                method="config.update",
                request_id="req-cfg-upd",
                result={"updated": ["GEMINI_MODEL"], "restart_required": False},
            ),
            "health_check": IpcResponse(
                ok=True,
                method="health_check",
                request_id="req-health",
                result={
                    "config": "ok",
                    "status": {
                        "state": "RUNNING",
                        "pid": 1001,
                        "child_pid": 2002,
                        "pending_restart": False,
                    },
                },
            ),
        }

    def status(self) -> IpcResponse:
        self.calls.append(("status", None))
        return self.responses["status"]

    def start(self) -> IpcResponse:
        self.calls.append(("start", None))
        return self.responses["start"]

    def stop(self) -> IpcResponse:
        self.calls.append(("stop", None))
        return self.responses["stop"]

    def restart(self) -> IpcResponse:
        self.calls.append(("restart", None))
        return self.responses["restart"]

    def logs(self) -> IpcResponse:
        self.calls.append(("logs", None))
        return self.responses["logs"]

    def config_get(self) -> IpcResponse:
        self.calls.append(("config.get", None))
        return self.responses["config.get"]

    def config_update(self, values: dict[str, Any]) -> IpcResponse:
        self.calls.append(("config.update", dict(values)))
        return self.responses["config.update"]

    def health_check(self) -> IpcResponse:
        self.calls.append(("health_check", None))
        return self.responses["health_check"]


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


class TestMuaiAlphaPanel(unittest.TestCase):
    def setUp(self) -> None:
        self.fake_client = FakeIpcClient()
        self.server = AlphaPanelServer(client=self.fake_client, port=0)
        self.server.start()

    def tearDown(self) -> None:
        _close_panel_server(self.server)

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        include_csrf: bool = True,
    ) -> tuple[int, dict[str, str], bytes]:
        req_headers: dict[str, str] = {"Connection": "close"}
        if include_csrf:
            req_headers[PANEL_CSRF_HEADER] = PANEL_CSRF_VALUE
        if headers:
            req_headers.update(headers)

        raw_body: bytes | None
        if isinstance(body, dict):
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        else:
            raw_body = body

        conn = http.client.HTTPConnection(self.server.host, self.server.port, timeout=3.0)
        try:
            conn.request(method, path, body=raw_body, headers=req_headers)
            resp = conn.getresponse()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, resp.read()
        finally:
            conn.close()

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: bytes | dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        include_csrf: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        status, _, raw = self._request(
            method,
            path,
            body=body,
            headers=headers,
            include_csrf=include_csrf,
        )
        return status, json.loads(raw.decode("utf-8"))

    def test_get_root_returns_offline_html(self) -> None:
        status, headers, raw = self._request("GET", "/", include_csrf=False)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "text/html; charset=utf-8")
        html_text = raw.decode("utf-8")
        self.assertIn("<!DOCTYPE html>", html_text)
        self.assertIn(PANEL_CSRF_HEADER, html_text)
        self.assertIn("section-overview", html_text)
        self.assertIn("section-timeline-health", html_text)

    def test_non_loopback_host_rejected(self) -> None:
        for bad_host in ("0.0.0.0", "localhost", "192.168.1.10"):
            with self.subTest(host=bad_host):
                with self.assertRaises(ValueError):
                    AlphaPanelServer(client=self.fake_client, host=bad_host)

    def test_server_binds_loopback_and_url_property(self) -> None:
        self.assertEqual(self.server.host, "127.0.0.1")
        self.assertGreater(self.server.port, 0)
        self.assertEqual(self.server.url, f"http://127.0.0.1:{self.server.port}")

    def test_api_routes_forward_to_ipc_client(self) -> None:
        cases: list[tuple[str, str, dict[str, Any] | None, str]] = [
            ("GET", "/api/status", None, "status"),
            ("POST", "/api/start", {}, "start"),
            ("POST", "/api/stop", {}, "stop"),
            ("POST", "/api/restart", {}, "restart"),
            ("GET", "/api/logs", None, "logs"),
            ("GET", "/api/config", None, "config.get"),
            ("GET", "/api/health", None, "health_check"),
        ]
        for method, path, body, expected_call in cases:
            with self.subTest(method=method, path=path):
                status, payload = self._request_json(method, path, body=body)
                self.assertEqual(status, 200)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["method"], expected_call)
                self.assertIn("result", payload)

        recorded_methods = [name for name, _ in self.fake_client.calls]
        self.assertEqual(
            recorded_methods,
            ["status", "start", "stop", "restart", "logs", "config.get", "health_check"],
        )

    def test_memory_approvals_returns_explicit_not_implemented_contract(self) -> None:
        status, payload = self._request_json("GET", "/api/memory-approvals")
        self.assertEqual(status, 200)
        self.assertEqual(
            payload,
            {
                "ok": True,
                "implemented": False,
                "items": [],
                "message": MEMORY_APPROVALS_MESSAGE,
            },
        )
        self.assertEqual(self.fake_client.calls, [])

    def test_timeline_summary_combines_health_and_logs(self) -> None:
        status, payload = self._request_json("GET", "/api/timeline-summary")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        result = payload["result"]
        self.assertEqual(result["health"]["config"], "ok")
        self.assertEqual(result["status"]["state"], "RUNNING")
        self.assertEqual(len(result["recent_events"]), 2)
        self.assertEqual(result["events"], result["recent_events"])
        self.assertFalse(result["business_timeline_implemented"])
        self.assertIn("SQLite", result["note"])
        self.assertEqual([c[0] for c in self.fake_client.calls], ["health_check", "logs"])

    def test_timeline_summary_propagates_ipc_error(self) -> None:
        self.fake_client.responses["logs"] = IpcResponse(
            ok=False,
            method="logs",
            request_id="req-logs-err",
            error=IpcError(
                code=IpcErrorCode.DISCOVERY_STALE,
                message="Supervisor 未运行",
            ),
        )
        status, payload = self._request_json("GET", "/api/timeline-summary")
        self.assertEqual(status, 503)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "discovery_stale")

    def test_config_post_updates_and_filters_empty_sensitive_fields(self) -> None:
        status, payload = self._request_json(
            "POST",
            "/api/config",
            body={
                "values": {
                    "GEMINI_MODEL": "gemini-2.5-pro",
                    "GEMINI_API_KEY": "",
                }
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(
            self.fake_client.calls,
            [
                ("config.get", None),
                ("config.update", {"GEMINI_MODEL": "gemini-2.5-pro"}),
            ],
        )

    def test_config_post_rejects_sensitive_mask_placeholder(self) -> None:
        status, payload = self._request_json(
            "POST",
            "/api/config",
            body={"values": {"GEMINI_API_KEY": SENSITIVE_MASK_PLACEHOLDER}},
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "invalid_config")
        self.assertEqual(self.fake_client.calls, [])

    def test_config_post_rejects_when_empty_after_filtering_sensitive_keys(self) -> None:
        status, payload = self._request_json(
            "POST",
            "/api/config",
            body={"values": {"GEMINI_API_KEY": "   "}},
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "invalid_request")
        self.assertEqual(self.fake_client.calls, [("config.get", None)])

    def test_csrf_header_required_on_all_api_routes(self) -> None:
        status_missing, payload_missing = self._request_json(
            "GET",
            "/api/status",
            include_csrf=False,
        )
        self.assertEqual(status_missing, 403)
        self.assertFalse(payload_missing["ok"])
        self.assertEqual(payload_missing["error"]["code"], "csrf_rejected")

        status_wrong, payload_wrong = self._request_json(
            "POST",
            "/api/start",
            body={},
            headers={PANEL_CSRF_HEADER: "wrong"},
            include_csrf=False,
        )
        self.assertEqual(status_wrong, 403)
        self.assertFalse(payload_wrong["ok"])
        self.assertEqual(payload_wrong["error"]["code"], "csrf_rejected")
        self.assertEqual(self.fake_client.calls, [])

    def test_oversized_body_returns_413(self) -> None:
        status, payload = self._request_json(
            "POST",
            "/api/config",
            body=None,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(MAX_BODY_BYTES + 1),
            },
        )
        self.assertEqual(status, 413)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "body_too_large")
        self.assertEqual(self.fake_client.calls, [])

    def test_malformed_and_non_dict_json_return_400(self) -> None:
        status_bad, payload_bad = self._request_json(
            "POST",
            "/api/config",
            body=b"{not-json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status_bad, 400)
        self.assertEqual(payload_bad["error"]["code"], "invalid_request")

        status_list, payload_list = self._request_json(
            "POST",
            "/api/config",
            body=b'["not", "a", "dict"]',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status_list, 400)
        self.assertEqual(payload_list["error"]["code"], "invalid_request")
        self.assertEqual(self.fake_client.calls, [])

    def test_method_not_allowed_and_not_found(self) -> None:
        status_405, payload_405 = self._request_json("GET", "/api/start")
        self.assertEqual(status_405, 405)
        self.assertEqual(payload_405["error"]["code"], "method_not_allowed")

        status_root_405, _ = self._request_json("POST", "/", body={}, include_csrf=False)
        self.assertEqual(status_root_405, 405)

        status_404, payload_404 = self._request_json("GET", "/api/does-not-exist")
        self.assertEqual(status_404, 404)
        self.assertEqual(payload_404["error"]["code"], "not_found")

    def test_panel_static_assets_allowlist_and_method_guard(self) -> None:
        for asset_path in ("/assets/hero.png", "/assets/avatar.png"):
            with self.subTest(path=asset_path):
                status, headers, raw = self._request("GET", asset_path, include_csrf=False)
                self.assertEqual(status, 200)
                self.assertEqual(headers.get("content-type"), "image/png")
                self.assertTrue(raw.startswith(b"\x89PNG"))
                post_status, post_payload = self._request_json(
                    "POST", asset_path, body={}, include_csrf=False
                )
                self.assertEqual(post_status, 405)
                self.assertEqual(post_payload["error"]["code"], "method_not_allowed")

        bad_status, bad_payload = self._request_json("GET", "/assets/../.env", include_csrf=False)
        self.assertEqual(bad_status, 404)
        self.assertEqual(bad_payload["error"]["code"], "not_found")

    def test_ipc_error_codes_propagated_with_appropriate_http_status(self) -> None:
        error_cases: list[tuple[IpcErrorCode, int]] = [
            (IpcErrorCode.DISCOVERY_MISSING, 503),
            (IpcErrorCode.UNAUTHORIZED, 401),
            (IpcErrorCode.TIMEOUT, 504),
            (IpcErrorCode.INVALID_CONFIG, 400),
            (IpcErrorCode.CHILD_CRASHED, 502),
        ]
        for err_code, expected_http in error_cases:
            with self.subTest(code=err_code.value):
                self.fake_client.responses["status"] = IpcResponse(
                    ok=False,
                    method="status",
                    request_id=f"req-{err_code.value}",
                    error=IpcError(code=err_code, message=f"err:{err_code.value}"),
                )
                status, payload = self._request_json("GET", "/api/status")
                self.assertEqual(status, expected_http)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error"]["code"], err_code.value)
                self.assertEqual(payload["error"]["message"], f"err:{err_code.value}")

    def test_print_mcp_config_and_helper_output_valid_json(self) -> None:
        fake_root = Path(__file__).resolve().parents[2]
        cfg = build_mcp_server_config(fake_root, python_executable="/usr/bin/python3")
        server_cfg = cfg["mcpServers"]["muai-supervisor"]
        self.assertEqual(server_cfg["command"], "/usr/bin/python3")
        self.assertEqual(
            server_cfg["args"],
            [
                str(fake_root.resolve() / "tools" / "muai_mcp_bridge.py"),
                "--project-root",
                str(fake_root.resolve()),
            ],
        )

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["--project-root", str(fake_root), "--print-mcp-config"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertIn("mcpServers", parsed)
        self.assertIn("muai-supervisor", parsed["mcpServers"])
        self.assertTrue(
            parsed["mcpServers"]["muai-supervisor"]["args"][0].endswith("muai_mcp_bridge.py")
        )

    def test_close_does_not_stop_supervisor_and_handles_unstarted_server(self) -> None:
        unstarted = AlphaPanelServer(client=self.fake_client, port=0)
        try:
            unstarted.close()
            unstarted.close()
            self.assertEqual(self.fake_client.calls, [])
        finally:
            _close_panel_server(unstarted)

        _close_panel_server(self.server)
        _close_panel_server(self.server)
        self.assertNotIn("stop", [name for name, _ in self.fake_client.calls])


if __name__ == "__main__":
    unittest.main()
