from __future__ import annotations

import io
import json
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

from tools.muai_ctl import (
    ERROR_EXIT_CODES,
    exit_code_for_error,
    parse_config_update_values,
    run_cli,
)
from tools.muai_ipc_client import IpcError, IpcErrorCode, IpcResponse


class _StubIpcClient:
    """记录调用并返回可配置 IpcResponse 的离线桩客户端。"""

    def __init__(self, responses: dict[str, IpcResponse] | None = None) -> None:
        self.responses = responses or {}
        self.calls: list[tuple[str, Any]] = []

    def _reply(self, method: str, default_result: dict[str, Any]) -> IpcResponse:
        if method in self.responses:
            return self.responses[method]
        return IpcResponse(ok=True, method=method, request_id="req-1", result=default_result)

    def status(self) -> IpcResponse:
        self.calls.append(("status", None))
        return self._reply(
            "status",
            {
                "state": "RUNNING",
                "pid": 1001,
                "child_pid": 2002,
                "pending_restart": False,
                "crash_count": 0,
            },
        )

    def start(self) -> IpcResponse:
        self.calls.append(("start", None))
        return self._reply("start", {"state": "RUNNING", "pid": 1001, "child_pid": 2002})

    def stop(self) -> IpcResponse:
        self.calls.append(("stop", None))
        return self._reply("stop", {"state": "STOPPED", "pid": 1001, "child_pid": None})

    def restart(self) -> IpcResponse:
        self.calls.append(("restart", None))
        return self._reply(
            "restart",
            {"state": "RUNNING", "pid": 1001, "child_pid": 2003, "pending_restart": False},
        )

    def logs(self) -> IpcResponse:
        self.calls.append(("logs", None))
        return self._reply(
            "logs",
            {
                "items": [
                    {"level": "INFO", "message": "line-1"},
                    {"level": "INFO", "message": "line-2"},
                    {"level": "ERROR", "message": "line-3"},
                ]
            },
        )

    def config_get(self) -> IpcResponse:
        self.calls.append(("config.get", None))
        return self._reply(
            "config.get",
            {
                "schema": {"GEMINI_MODEL": {"type": "str"}},
                "values": {"GEMINI_MODEL": "gemini-test", "GROUP_COOLDOWN_SECONDS": "10"},
            },
        )

    def config_update(self, values: dict[str, Any]) -> IpcResponse:
        self.calls.append(("config.update", values))
        return self._reply(
            "config.update",
            {"updated": sorted(values.keys()), "restart_required": True, "pending_restart": True},
        )

    def health_check(self) -> IpcResponse:
        self.calls.append(("health_check", None))
        return self._reply(
            "health_check",
            {
                "config": "ok",
                "status": {"state": "RUNNING", "pid": 1001, "child_pid": 2002},
            },
        )


class TestMuaiCtl(unittest.TestCase):
    def test_all_subcommands_human_and_json_output(self) -> None:
        cases: list[tuple[list[str], str, str]] = [
            (["status"], "status", "state: RUNNING"),
            (["start"], "start", "child_pid: 2002"),
            (["stop"], "stop", "state: STOPPED"),
            (["restart"], "restart", "child_pid: 2003"),
            (["logs"], "logs", "[ERROR] line-3"),
            (["config", "get"], "config.get", "GEMINI_MODEL=gemini-test"),
            (
                ["config", "update", "--set", "GEMINI_MODEL=new-model"],
                "config.update",
                "pending_restart: True",
            ),
            (["health-check"], "health_check", "config: ok"),
            (["health"], "health_check", "state: RUNNING"),
        ]

        for argv, expected_method, expected_snippet in cases:
            stub = _StubIpcClient()
            out, err = io.StringIO(), io.StringIO()
            code = run_cli(argv, client=cast(Any, stub), stdout=out, stderr=err)
            self.assertEqual(code, 0, msg=f"argv={argv} stderr={err.getvalue()}")
            self.assertEqual(err.getvalue(), "")
            self.assertIn(expected_snippet, out.getvalue(), msg=f"argv={argv}")
            self.assertEqual(stub.calls[0][0], expected_method)

            # 验证 --json 无论放在子命令前还是后都输出合法结构化 JSON
            for json_argv in (["--json", *argv], [*argv, "--json"]):
                stub_json = _StubIpcClient()
                out_j, err_j = io.StringIO(), io.StringIO()
                code_j = run_cli(
                    json_argv,
                    client=cast(Any, stub_json),
                    stdout=out_j,
                    stderr=err_j,
                )
                self.assertEqual(code_j, 0, msg=f"json_argv={json_argv}")
                self.assertEqual(err_j.getvalue(), "")
                payload = json.loads(out_j.getvalue())
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["method"], expected_method)

    def test_logs_tail_slices_locally_and_validates_positive(self) -> None:
        stub = _StubIpcClient()
        out, err = io.StringIO(), io.StringIO()
        code = run_cli(
            ["logs", "--tail", "2", "--json"],
            client=cast(Any, stub),
            stdout=out,
            stderr=err,
        )
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(
            [item["message"] for item in payload["result"]["items"]], ["line-2", "line-3"]
        )

        stub_bad = _StubIpcClient()
        out_b, err_b = io.StringIO(), io.StringIO()
        code_b = run_cli(
            ["logs", "--tail", "0", "--json"],
            client=cast(Any, stub_bad),
            stdout=out_b,
            stderr=err_b,
        )
        self.assertEqual(code_b, ERROR_EXIT_CODES[IpcErrorCode.INVALID_REQUEST])
        self.assertEqual(stub_bad.calls, [])
        payload_b = json.loads(out_b.getvalue())
        self.assertFalse(payload_b["ok"])
        self.assertEqual(payload_b["error"]["code"], IpcErrorCode.INVALID_REQUEST.value)

    def test_config_update_parsing_and_validation_errors(self) -> None:
        merged = parse_config_update_values(
            set_items=["A=override", "B=2=3"],
            json_values_raw='{"A": "base", "C": 10}',
        )
        self.assertEqual(merged, {"A": "override", "B": "2=3", "C": 10})

        invalid_argvs: list[list[str]] = [
            ["config", "update", "--json"],
            ["config", "update", "--set", "MISSING_EQUALS", "--json"],
            ["config", "update", "--set", "=empty-key", "--json"],
            ["config", "update", "--json-values", "{bad-json", "--json"],
            ["config", "update", "--json-values", "[1, 2]", "--json"],
            ["config", "update", "--json-values", '{"  ": "v"}', "--json"],
        ]
        for argv in invalid_argvs:
            stub = _StubIpcClient()
            out, err = io.StringIO(), io.StringIO()
            code = run_cli(argv, client=cast(Any, stub), stdout=out, stderr=err)
            self.assertEqual(code, ERROR_EXIT_CODES[IpcErrorCode.INVALID_REQUEST], msg=str(argv))
            self.assertEqual(stub.calls, [], msg=f"invalid input should not call IPC: {argv}")
            payload = json.loads(out.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"]["code"], IpcErrorCode.INVALID_REQUEST.value)

    def test_error_exit_codes_and_streams(self) -> None:
        error_cases = [
            (IpcErrorCode.DISCOVERY_MISSING, None),
            (IpcErrorCode.UNAUTHORIZED, 401),
            (IpcErrorCode.INVALID_CONFIG, 400),
            (IpcErrorCode.TIMEOUT, None),
            (IpcErrorCode.CHILD_CRASHED, 500),
            (IpcErrorCode.SUPERVISOR_ERROR, 500),
        ]
        for err_code, http_status in error_cases:
            resp = IpcResponse(
                ok=False,
                method="status",
                request_id="req-err",
                error=IpcError(
                    code=err_code,
                    message=f"failed with {err_code.value}",
                    http_status=http_status,
                ),
            )
            stub = _StubIpcClient(responses={"status": resp})
            out, err = io.StringIO(), io.StringIO()
            code = run_cli(["status"], client=cast(Any, stub), stdout=out, stderr=err)
            self.assertEqual(code, exit_code_for_error(err_code))
            self.assertNotEqual(code, 0)
            self.assertEqual(out.getvalue(), "")
            self.assertIn(f"[{err_code.value}]", err.getvalue())

            out_j, err_j = io.StringIO(), io.StringIO()
            code_j = run_cli(
                ["status", "--json"],
                client=cast(Any, stub),
                stdout=out_j,
                stderr=err_j,
            )
            self.assertEqual(code_j, exit_code_for_error(err_code))
            self.assertEqual(err_j.getvalue(), "")
            payload = json.loads(out_j.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"]["code"], err_code.value)

    def test_reuses_muai_ipc_client_with_cli_options(self) -> None:
        fake_instance = MagicMock()
        fake_instance.status.return_value = IpcResponse(
            ok=True,
            method="status",
            request_id="req-real",
            result={"state": "STOPPED", "pid": 42, "child_pid": None},
        )
        with patch("tools.muai_ctl.MuaiIpcClient", return_value=fake_instance) as mock_cls:
            out, err = io.StringIO(), io.StringIO()
            code = run_cli(
                [
                    "--project-root",
                    "custom_root",
                    "--discovery-path",
                    "custom_disc.json",
                    "--timeout",
                    "3.5",
                    "status",
                    "--json",
                ],
                stdout=out,
                stderr=err,
            )
        self.assertEqual(code, 0)
        mock_cls.assert_called_once_with(
            project_root=Path("custom_root"),
            discovery_path=Path("custom_disc.json"),
            timeout_seconds=3.5,
        )
        fake_instance.status.assert_called_once_with()

    def test_invalid_timeout_option_returns_structured_error(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        code = run_cli(["--timeout", "0", "status", "--json"], stdout=out, stderr=err)
        self.assertEqual(code, ERROR_EXIT_CODES[IpcErrorCode.INVALID_REQUEST])
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], IpcErrorCode.INVALID_REQUEST.value)


if __name__ == "__main__":
    unittest.main()
