from __future__ import annotations

import http.server
import json
import os
import tempfile
import threading
import unittest
from collections.abc import Callable
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tools.muai_ipc_client import (
    DiscoveryInfo,
    IpcError,
    IpcErrorCode,
    IpcResponse,
    MuaiIpcClient,
    redact_token,
)

HandlerFn = Callable[[str, dict[str, str], bytes], tuple[int, bytes]]


class _FakeRpcServer:
    """仅用于离线单测的本地回环假 RPC 服务器。"""

    def __init__(self, handler: HandlerFn) -> None:
        self._handler = handler
        self.received_requests: list[dict[str, Any]] = []
        owner = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length)
                headers = {k.lower(): v for k, v in self.headers.items()}
                owner.received_requests.append(
                    {"path": self.path, "headers": headers, "raw_body": raw_body}
                )
                status, response_bytes = owner._handler(self.path, headers, raw_body)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response_bytes)))
                self.end_headers()
                try:
                    self.wfile.write(response_bytes)
                except OSError:
                    pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._started = False

    @property
    def address(self) -> tuple[str, int]:
        address = self._server.server_address
        return str(address[0]), int(address[1])

    def start(self) -> None:
        self._started = True
        self._thread.start()

    def close(self) -> None:
        if self._started:
            self._server.shutdown()
            self._thread.join(timeout=2.0)
            self._started = False
        self._server.server_close()


def _write_discovery(
    path: Path,
    host: str,
    port: int,
    token: str,
    *,
    pid: int | None = None,
    protocol_version: int = 1,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "pid": pid if pid is not None else os.getpid(),
        "host": host,
        "port": port,
        "token": token,
        "protocol_version": protocol_version,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


class TestMuaiIpcClient(unittest.TestCase):
    def test_dto_immutability_and_token_hidden_in_repr(self) -> None:
        secret = "super-secret-token-xyz-999"
        info = DiscoveryInfo(
            pid=1234,
            host="127.0.0.1",
            port=50000,
            token=secret,
            protocol_version=1,
        )
        self.assertNotIn(secret, repr(info))
        self.assertEqual(info.token, secret)
        with self.assertRaises(FrozenInstanceError):
            info.port = 50001  # type: ignore[misc]

        err = IpcError(code=IpcErrorCode.UNAUTHORIZED, message="denied", http_status=401)
        resp = IpcResponse(ok=False, method="status", request_id="abc", error=err)
        self.assertEqual(
            resp.to_dict(),
            {
                "ok": False,
                "method": "status",
                "request_id": "abc",
                "error": {"code": "unauthorized", "message": "denied", "http_status": 401},
            },
        )
        self.assertEqual(
            redact_token(f"bad token={secret} again={secret}", secret),
            "bad token=<redacted> again=<redacted>",
        )
        self.assertEqual(redact_token("plain text", ""), "plain text")

    def test_invalid_timeout_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            MuaiIpcClient(timeout_seconds=0)
        with self.assertRaises(ValueError):
            MuaiIpcClient(timeout_seconds=-1.5)

    def test_all_eight_methods_dispatch_and_auth_header(self) -> None:
        token = "tok-all-eight-methods-0123456789"

        def handler(_path: str, headers: dict[str, str], raw_body: bytes) -> tuple[int, bytes]:
            if headers.get("authorization") != f"Bearer {token}":
                return 401, json.dumps({"ok": False, "error": {"code": "unauthorized"}}).encode()
            body = json.loads(raw_body.decode("utf-8"))
            method = body["method"]
            params = body["params"]
            return (
                200,
                json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "echo_method": method,
                            "echo_params": params,
                            "protocol_version": body["protocol_version"],
                        },
                    }
                ).encode("utf-8"),
            )

        server = _FakeRpcServer(handler)
        server.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                discovery = root / "runtime" / "supervisor_ipc.json"
                host, port = server.address
                _write_discovery(discovery, host, port, token)
                client = MuaiIpcClient(project_root=root, timeout_seconds=2.0)

                calls: list[tuple[IpcResponse, str, dict[str, Any]]] = [
                    (client.status(), "status", {}),
                    (client.start(), "start", {}),
                    (client.stop(), "stop", {}),
                    (client.restart(), "restart", {}),
                    (client.logs(), "logs", {}),
                    (client.config_get(), "config.get", {}),
                    (
                        client.config_update({"GROUP_COOLDOWN_SECONDS": "10"}),
                        "config.update",
                        {"values": {"GROUP_COOLDOWN_SECONDS": "10"}},
                    ),
                    (client.health_check(), "health_check", {}),
                ]

                request_ids: set[str] = set()
                for resp, expected_method, expected_params in calls:
                    self.assertTrue(resp.ok)
                    self.assertIsNone(resp.error)
                    self.assertEqual(resp.method, expected_method)
                    self.assertTrue(resp.request_id)
                    request_ids.add(resp.request_id)
                    assert resp.result is not None
                    self.assertEqual(resp.result["echo_method"], expected_method)
                    self.assertEqual(resp.result["echo_params"], expected_params)
                    self.assertEqual(resp.result["protocol_version"], 1)
                self.assertEqual(len(request_ids), 8)
        finally:
            server.close()

    def test_discovery_missing_and_invalid_variants(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            discovery = root / "runtime" / "supervisor_ipc.json"
            client = MuaiIpcClient(project_root=root, timeout_seconds=1.0)

            missing = client.status()
            self.assertFalse(missing.ok)
            assert missing.error is not None
            self.assertEqual(missing.error.code, IpcErrorCode.DISCOVERY_MISSING)

            invalid_cases: list[str] = [
                "{not-json",
                json.dumps(["not", "a", "dict"]),
                json.dumps({"pid": 1, "host": "127.0.0.1"}),
                json.dumps(
                    {
                        "pid": 0,
                        "host": "127.0.0.1",
                        "port": 1234,
                        "token": "t",
                        "protocol_version": 1,
                    }
                ),
                json.dumps(
                    {
                        "pid": True,
                        "host": "127.0.0.1",
                        "port": 1234,
                        "token": "t",
                        "protocol_version": 1,
                    }
                ),
                json.dumps(
                    {"pid": 1, "host": "  ", "port": 1234, "token": "t", "protocol_version": 1}
                ),
                json.dumps(
                    {
                        "pid": 1,
                        "host": "127.0.0.1",
                        "port": 70000,
                        "token": "t",
                        "protocol_version": 1,
                    }
                ),
                json.dumps(
                    {
                        "pid": 1,
                        "host": "127.0.0.1",
                        "port": 1234,
                        "token": "",
                        "protocol_version": 1,
                    }
                ),
                json.dumps(
                    {
                        "pid": 1,
                        "host": "127.0.0.1",
                        "port": 1234,
                        "token": "t",
                        "protocol_version": 2,
                    }
                ),
            ]
            discovery.parent.mkdir(parents=True, exist_ok=True)
            for raw in invalid_cases:
                discovery.write_text(raw, encoding="utf-8")
                resp = client.status()
                self.assertFalse(resp.ok, msg=f"case should fail: {raw}")
                assert resp.error is not None
                self.assertEqual(resp.error.code, IpcErrorCode.DISCOVERY_INVALID, msg=raw)

    def test_discovery_stale_when_connection_refused_or_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            discovery = Path(tmpdir) / "supervisor_ipc.json"
            _write_discovery(discovery, "127.0.0.1", 59999, "tok-stale")
            client = MuaiIpcClient(discovery_path=discovery, timeout_seconds=1.0)

            with patch(
                "http.client.HTTPConnection.request",
                side_effect=ConnectionRefusedError("connection refused tok-stale"),
            ):
                resp = client.status()
            self.assertFalse(resp.ok)
            assert resp.error is not None
            self.assertEqual(resp.error.code, IpcErrorCode.DISCOVERY_STALE)
            self.assertNotIn("tok-stale", json.dumps(resp.to_dict()))
            self.assertIn("<redacted>", resp.error.message)

            with patch(
                "http.client.HTTPConnection.request",
                side_effect=ConnectionResetError("connection reset"),
            ):
                resp_reset = client.status()
            self.assertFalse(resp_reset.ok)
            assert resp_reset.error is not None
            self.assertEqual(resp_reset.error.code, IpcErrorCode.DISCOVERY_STALE)

    def test_timeout_maps_to_timeout_error(self) -> None:
        release = threading.Event()

        def slow_handler(
            _path: str, _headers: dict[str, str], _raw_body: bytes
        ) -> tuple[int, bytes]:
            release.wait(timeout=2.0)
            return 200, json.dumps({"ok": True, "result": {}}).encode("utf-8")

        server = _FakeRpcServer(slow_handler)
        server.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                discovery = Path(tmpdir) / "supervisor_ipc.json"
                host, port = server.address
                _write_discovery(discovery, host, port, "tok-timeout")
                client = MuaiIpcClient(discovery_path=discovery, timeout_seconds=0.15)

                resp = client.status()
                self.assertFalse(resp.ok)
                assert resp.error is not None
                self.assertEqual(resp.error.code, IpcErrorCode.TIMEOUT)
        finally:
            release.set()
            server.close()

    def test_http_error_code_mappings_and_token_redaction(self) -> None:
        token = "secret-bearer-token-redact-me"
        mode: dict[str, str] = {"current": "unauthorized"}

        def handler(_path: str, _headers: dict[str, str], raw_body: bytes) -> tuple[int, bytes]:
            body = json.loads(raw_body.decode("utf-8"))
            current = mode["current"]
            if current == "unauthorized":
                return (
                    401,
                    json.dumps(
                        {
                            "ok": False,
                            "error": {
                                "code": "unauthorized",
                                "message": f"bad token {token}",
                                "details": {"seen": token},
                            },
                        }
                    ).encode("utf-8"),
                )
            if current == "invalid_config":
                return (
                    400,
                    json.dumps(
                        {
                            "ok": False,
                            "error": {"code": "invalid_config", "message": "端口格式错误"},
                        }
                    ).encode("utf-8"),
                )
            if current == "invalid_request":
                return (
                    400,
                    json.dumps(
                        {
                            "ok": False,
                            "error": {"code": "invalid_request", "message": "未知 method"},
                        }
                    ).encode("utf-8"),
                )
            if current == "supervisor_error":
                return (
                    500,
                    json.dumps(
                        {
                            "ok": False,
                            "error": {"code": "internal_error", "message": f"boom {token}"},
                        }
                    ).encode("utf-8"),
                )
            if current == "start_failed_state":
                if body["method"] == "start":
                    return (
                        500,
                        json.dumps({"ok": False, "error": {"code": "internal_error"}}).encode(
                            "utf-8"
                        ),
                    )
                if body["method"] == "status":
                    return (
                        200,
                        json.dumps(
                            {"ok": True, "result": {"state": "FAILED", "crash_count": 5}}
                        ).encode("utf-8"),
                    )
            if current == "bad_json":
                return 200, b"{not-json"
            if current == "bad_schema":
                return 200, json.dumps({"ok": True, "result": "should-be-dict"}).encode("utf-8")
            return 200, json.dumps({"ok": True, "result": {}}).encode("utf-8")

        server = _FakeRpcServer(handler)
        server.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                discovery = Path(tmpdir) / "supervisor_ipc.json"
                host, port = server.address
                _write_discovery(discovery, host, port, token)
                client = MuaiIpcClient(discovery_path=discovery, timeout_seconds=2.0)

                mode["current"] = "unauthorized"
                unauth = client.status()
                self.assertFalse(unauth.ok)
                assert unauth.error is not None
                self.assertEqual(unauth.error.code, IpcErrorCode.UNAUTHORIZED)
                self.assertEqual(unauth.error.http_status, 401)
                self.assertNotIn(token, unauth.error.message)
                self.assertNotIn(token, json.dumps(unauth.to_dict()))
                self.assertIn("<redacted>", unauth.error.message)

                mode["current"] = "invalid_config"
                bad_cfg = client.config_update({"BAD": "1"})
                self.assertFalse(bad_cfg.ok)
                assert bad_cfg.error is not None
                self.assertEqual(bad_cfg.error.code, IpcErrorCode.INVALID_CONFIG)
                self.assertEqual(bad_cfg.error.http_status, 400)

                mode["current"] = "invalid_request"
                bad_req = client.call("unknown_method")
                self.assertFalse(bad_req.ok)
                assert bad_req.error is not None
                self.assertEqual(bad_req.error.code, IpcErrorCode.INVALID_REQUEST)

                mode["current"] = "supervisor_error"
                sup_err = client.logs()
                self.assertFalse(sup_err.ok)
                assert sup_err.error is not None
                self.assertEqual(sup_err.error.code, IpcErrorCode.SUPERVISOR_ERROR)
                self.assertEqual(sup_err.error.http_status, 500)
                self.assertNotIn(token, sup_err.error.message)

                mode["current"] = "start_failed_state"
                crashed = client.start()
                self.assertFalse(crashed.ok)
                assert crashed.error is not None
                self.assertEqual(crashed.error.code, IpcErrorCode.CHILD_CRASHED)
                self.assertEqual(crashed.error.http_status, 500)
                assert crashed.error.details is not None
                self.assertEqual(crashed.error.details["state"], "FAILED")
                self.assertEqual(crashed.error.details["crash_count"], 5)

                mode["current"] = "bad_json"
                bad_json = client.status()
                self.assertFalse(bad_json.ok)
                assert bad_json.error is not None
                self.assertEqual(bad_json.error.code, IpcErrorCode.PROTOCOL_ERROR)

                mode["current"] = "bad_schema"
                bad_schema = client.status()
                self.assertFalse(bad_schema.ok)
                assert bad_schema.error is not None
                self.assertEqual(bad_schema.error.code, IpcErrorCode.PROTOCOL_ERROR)
        finally:
            server.close()

    def test_client_side_invalid_inputs_do_not_raise(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            discovery = Path(tmpdir) / "supervisor_ipc.json"
            _write_discovery(discovery, "127.0.0.1", 65000, "tok-input")
            client = MuaiIpcClient(discovery_path=discovery, timeout_seconds=1.0)

            empty_method = client.call("   ")
            self.assertFalse(empty_method.ok)
            assert empty_method.error is not None
            self.assertEqual(empty_method.error.code, IpcErrorCode.INVALID_REQUEST)

            bad_params = client.call("status", params=["not-a-dict"])  # type: ignore[arg-type]
            self.assertFalse(bad_params.ok)
            assert bad_params.error is not None
            self.assertEqual(bad_params.error.code, IpcErrorCode.INVALID_REQUEST)

            bad_values = client.config_update(["not-a-dict"])  # type: ignore[arg-type]
            self.assertFalse(bad_values.ok)
            assert bad_values.error is not None
            self.assertEqual(bad_values.error.code, IpcErrorCode.INVALID_REQUEST)

            non_json = client.call("status", params={"bad": object()})
            self.assertFalse(non_json.ok)
            assert non_json.error is not None
            self.assertEqual(non_json.error.code, IpcErrorCode.INVALID_REQUEST)

    def test_reconnect_automatically_after_discovery_rotation(self) -> None:
        token_a = "token-instance-A"
        token_b = "token-instance-B"

        def make_handler(expected_token: str, instance_name: str) -> HandlerFn:
            def _handle(_path: str, headers: dict[str, str], _raw_body: bytes) -> tuple[int, bytes]:
                if headers.get("authorization") != f"Bearer {expected_token}":
                    return 401, json.dumps(
                        {"ok": False, "error": {"code": "unauthorized"}}
                    ).encode()
                return (
                    200,
                    json.dumps({"ok": True, "result": {"instance": instance_name}}).encode("utf-8"),
                )

            return _handle

        server_a = _FakeRpcServer(make_handler(token_a, "A"))
        server_b = _FakeRpcServer(make_handler(token_b, "B"))
        server_a.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                discovery = Path(tmpdir) / "supervisor_ipc.json"
                host_a, port_a = server_a.address
                _write_discovery(discovery, host_a, port_a, token_a, pid=1001)
                client = MuaiIpcClient(discovery_path=discovery, timeout_seconds=2.0)

                resp_a = client.status()
                self.assertTrue(resp_a.ok)
                assert resp_a.result is not None
                self.assertEqual(resp_a.result["instance"], "A")

                # 模拟 Supervisor 关闭后重启并轮换端口与 Token
                server_a.close()
                server_b.start()
                host_b, port_b = server_b.address
                _write_discovery(discovery, host_b, port_b, token_b, pid=2002)

                resp_b = client.status()
                self.assertTrue(resp_b.ok)
                assert resp_b.result is not None
                self.assertEqual(resp_b.result["instance"], "B")
        finally:
            server_a.close()
            server_b.close()


if __name__ == "__main__":
    unittest.main()
