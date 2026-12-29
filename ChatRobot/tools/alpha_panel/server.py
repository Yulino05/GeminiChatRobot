"""MUAI Local Alpha 本机控制面板 HTTP 服务端与宿主无关 MCP 配置导出入口（纯标准库）。

职责：
- 使用纯标准库 `ThreadingHTTPServer` 仅监听 `127.0.0.1` 回环地址，对外提供 5 页面离线控制面板与 `/api/*` 薄代理接口。
- 强制校验自定义 CSRF 请求头（`X-MUAI-Panel: 1`）、有界请求体（64 KiB）与敏感字段掩码占位符拦截。
- 所有业务控制与查询严格复用 `tools.muai_ipc_client.MuaiIpcClient`；提供宿主无关的 `--print-mcp-config` 配置导出。

明确不负责：
- 不直接读写 `ChatRobot/.env`、任何 SQLite 数据库或导入 `src/core/*`。
- 关闭面板服务端时仅停止面板自身 HTTP 服务，绝不停止 Supervisor 或 MUAI 子进程。

对外入口：
- `DEFAULT_HOST`、`MAX_BODY_BYTES`、`MEMORY_APPROVALS_MESSAGE`、`AlphaPanelServer`、`build_mcp_server_config`、`build_arg_parser`、`main`
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from collections.abc import Callable, Sequence
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

if __package__ in {None, ""}:
    _PROJECT_ROOT = str(Path(__file__).resolve().parents[2])
    if _PROJECT_ROOT not in sys.path:
        sys.path.insert(0, _PROJECT_ROOT)

from tools.alpha_panel.ui import (
    PANEL_CSRF_HEADER,
    PANEL_CSRF_VALUE,
    SENSITIVE_MASK_PLACEHOLDER,
    render_alpha_panel_html,
)
from tools.muai_ipc_client import (
    DEFAULT_PROJECT_ROOT,
    DEFAULT_TIMEOUT_SECONDS,
    IpcErrorCode,
    IpcResponse,
    MuaiIpcClient,
)

DEFAULT_HOST = "127.0.0.1"
MAX_BODY_BYTES = 64 * 1024
PANEL_ASSETS_DIR = Path(__file__).resolve().parent / "assets"
_PANEL_ASSET_ALLOWLIST: dict[str, tuple[str, str]] = {
    "/assets/hero.png": ("hero_banner.png", "image/png"),
    "/assets/avatar.png": ("avatar_portrait.png", "image/png"),
}
MEMORY_APPROVALS_MESSAGE = (
    "当前版本未实现：Alpha Supervisor IPC 尚未暴露记忆审批能力，面板严禁直连业务 SQLite。"
)
TIMELINE_SUMMARY_NOTE = (
    "仅汇总 Supervisor 健康自检与脱敏生命周期日志，业务时间线未接入，面板严禁直连 SQLite。"
)

_IPC_ERROR_HTTP_STATUS: dict[IpcErrorCode, int] = {
    IpcErrorCode.INVALID_REQUEST: HTTPStatus.BAD_REQUEST,
    IpcErrorCode.INVALID_CONFIG: HTTPStatus.BAD_REQUEST,
    IpcErrorCode.UNAUTHORIZED: HTTPStatus.UNAUTHORIZED,
    IpcErrorCode.DISCOVERY_MISSING: HTTPStatus.SERVICE_UNAVAILABLE,
    IpcErrorCode.DISCOVERY_INVALID: HTTPStatus.SERVICE_UNAVAILABLE,
    IpcErrorCode.DISCOVERY_STALE: HTTPStatus.SERVICE_UNAVAILABLE,
    IpcErrorCode.TIMEOUT: HTTPStatus.GATEWAY_TIMEOUT,
    IpcErrorCode.CHILD_CRASHED: HTTPStatus.BAD_GATEWAY,
    IpcErrorCode.SUPERVISOR_ERROR: HTTPStatus.BAD_GATEWAY,
    IpcErrorCode.PROTOCOL_ERROR: HTTPStatus.BAD_GATEWAY,
}

_GET_IPC_ROUTES: dict[str, Callable[[_IpcClientProtocol], IpcResponse]] = {
    "/api/status": lambda c: c.status(),
    "/api/logs": lambda c: c.logs(),
    "/api/config": lambda c: c.config_get(),
    "/api/health": lambda c: c.health_check(),
}
_POST_IPC_ROUTES: dict[str, Callable[[_IpcClientProtocol], IpcResponse]] = {
    "/api/start": lambda c: c.start(),
    "/api/stop": lambda c: c.stop(),
    "/api/restart": lambda c: c.restart(),
}
_GET_ONLY_API = frozenset({*_GET_IPC_ROUTES, "/api/memory-approvals", "/api/timeline-summary"})
_POST_ONLY_API = frozenset({*_POST_IPC_ROUTES, "/api/config"})
_ALL_API_PATHS = _GET_ONLY_API | _POST_ONLY_API


class _IpcClientProtocol(Protocol):
    def status(self) -> IpcResponse: ...
    def start(self) -> IpcResponse: ...
    def stop(self) -> IpcResponse: ...
    def restart(self) -> IpcResponse: ...
    def logs(self) -> IpcResponse: ...
    def config_get(self) -> IpcResponse: ...
    def config_update(self, values: dict[str, Any]) -> IpcResponse: ...
    def health_check(self) -> IpcResponse: ...


def _ipc_response_http_status(response: IpcResponse) -> int:
    if response.ok:
        return int(HTTPStatus.OK)
    if response.error is None:
        return int(HTTPStatus.BAD_GATEWAY)
    return int(_IPC_ERROR_HTTP_STATUS.get(response.error.code, HTTPStatus.BAD_GATEWAY))


def _extract_sensitive_keys(config_result: dict[str, Any]) -> set[str]:
    sensitive: set[str] = set()
    raw_schema = config_result.get("schema")
    if isinstance(raw_schema, list):
        for item in raw_schema:
            if isinstance(item, dict) and isinstance(item.get("key"), str):
                if item.get("sensitive") or item.get("secret"):
                    sensitive.add(item["key"])
    raw_values = config_result.get("values")
    if isinstance(raw_values, dict):
        for key, entry in raw_values.items():
            if isinstance(entry, dict) and entry.get("is_sensitive"):
                sensitive.add(str(key))
    return sensitive


class _RequestBodyError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class _PanelHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        addr: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        client: _IpcClientProtocol,
        title: str,
    ) -> None:
        self.ipc_client, self.panel_title = client, title
        super().__init__(addr, handler)


class _PanelRequestHandler(BaseHTTPRequestHandler):
    server: _PanelHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def _dispatch(self, method: str) -> None:
        path = urlsplit(self.path).path
        if path == "/":
            if method != "GET":
                self._send_error_json(405, "method_not_allowed", f"根路径不支持 {method}")
                return
            html_bytes = render_alpha_panel_html(self.server.panel_title).encode("utf-8")
            self._send_bytes(200, "text/html; charset=utf-8", html_bytes)
            return

        if path in _PANEL_ASSET_ALLOWLIST:
            if method != "GET":
                self._send_error_json(405, "method_not_allowed", f"静态资源不支持 {method}")
                return
            filename, content_type = _PANEL_ASSET_ALLOWLIST[path]
            asset_path = PANEL_ASSETS_DIR / filename
            if not asset_path.is_file():
                self._send_error_json(404, "not_found", f"未找到资源：{path}")
                return
            self._send_bytes(200, content_type, asset_path.read_bytes())
            return

        if not path.startswith("/api/"):
            self._send_error_json(404, "not_found", f"未找到路径：{path}")
            return
        if self.headers.get(PANEL_CSRF_HEADER) != PANEL_CSRF_VALUE:
            self._send_error_json(403, "csrf_rejected", f"缺少或非法的 {PANEL_CSRF_HEADER} 请求头")
            return
        if path not in _ALL_API_PATHS:
            self._send_error_json(404, "not_found", f"未知 API 路径：{path}")
            return
        if (
            (method == "GET" and path not in _GET_ONLY_API)
            or (method == "POST" and path not in _POST_ONLY_API)
            or method not in {"GET", "POST"}
        ):
            self._send_error_json(405, "method_not_allowed", f"{path} 不支持 {method} 方法")
            return

        self._handle_api(method, path)

    def _handle_api(self, method: str, path: str) -> None:
        client = self.server.ipc_client
        if method == "GET":
            if path in _GET_IPC_ROUTES:
                self._send_ipc_response(_GET_IPC_ROUTES[path](client))
                return
            if path == "/api/memory-approvals":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "implemented": False,
                        "items": [],
                        "message": MEMORY_APPROVALS_MESSAGE,
                    },
                )
                return
            if path == "/api/timeline-summary":
                self._handle_timeline_summary()
                return

        try:
            body = self._read_json_dict(allow_empty=(path != "/api/config"))
        except _RequestBodyError as exc:
            self._send_error_json(exc.status, exc.code, exc.message)
            return

        if path in _POST_IPC_ROUTES:
            self._send_ipc_response(_POST_IPC_ROUTES[path](client))
            return
        if path == "/api/config":
            self._handle_config_update(body)

    def _handle_timeline_summary(self) -> None:
        client = self.server.ipc_client
        health_resp = client.health_check()
        if not health_resp.ok:
            self._send_ipc_response(health_resp)
            return
        logs_resp = client.logs()
        if not logs_resp.ok:
            self._send_ipc_response(logs_resp)
            return

        health = health_resp.result if isinstance(health_resp.result, dict) else {}
        status_summary = health.get("status") if isinstance(health.get("status"), dict) else {}
        logs_res = logs_resp.result if isinstance(logs_resp.result, dict) else {}
        events = logs_res.get("items") if isinstance(logs_res.get("items"), list) else []
        self._send_json(
            200,
            {
                "ok": True,
                "result": {
                    "health": health,
                    "status": status_summary,
                    "recent_events": events,
                    "events": events,
                    "business_timeline_implemented": False,
                    "note": TIMELINE_SUMMARY_NOTE,
                },
            },
        )

    def _handle_config_update(self, body: dict[str, Any]) -> None:
        raw_values = body.get("values")
        if not isinstance(raw_values, dict):
            self._send_error_json(
                400, "invalid_request", "POST /api/config 必须包含对象类型的 values"
            )
            return

        has_empty_string = False
        for key, value in raw_values.items():
            if not isinstance(key, str) or not key.strip():
                self._send_error_json(400, "invalid_request", "配置键必须是非空字符串")
                return
            if isinstance(value, str):
                stripped = value.strip()
                if stripped == SENSITIVE_MASK_PLACEHOLDER:
                    self._send_error_json(
                        400,
                        "invalid_config",
                        f"禁止回写敏感字段掩码占位符（{SENSITIVE_MASK_PLACEHOLDER}）：{key}",
                    )
                    return
                if not stripped:
                    has_empty_string = True

        sensitive_keys: set[str] = set()
        if has_empty_string:
            cfg_resp = self.server.ipc_client.config_get()
            if not cfg_resp.ok:
                self._send_ipc_response(cfg_resp)
                return
            if isinstance(cfg_resp.result, dict):
                sensitive_keys = _extract_sensitive_keys(cfg_resp.result)

        filtered = {
            k: v
            for k, v in raw_values.items()
            if not (k in sensitive_keys and isinstance(v, str) and not v.strip())
        }
        if not filtered:
            self._send_error_json(400, "invalid_request", "未提供任何可提交的有效配置变更")
            return

        self._send_ipc_response(self.server.ipc_client.config_update(filtered))

    def _read_json_dict(self, *, allow_empty: bool) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            if allow_empty:
                return {}
            raise _RequestBodyError(400, "invalid_request", "缺少 Content-Length 请求头")

        try:
            content_length = int(raw_length)
        except ValueError as exc:
            raise _RequestBodyError(
                400, "invalid_request", "Content-Length 必须是非负整数"
            ) from exc

        if content_length < 0:
            raise _RequestBodyError(400, "invalid_request", "Content-Length 不能为负数")
        if content_length > MAX_BODY_BYTES:
            raise _RequestBodyError(
                413, "body_too_large", f"请求体超过上限（{MAX_BODY_BYTES} 字节）"
            )
        if content_length == 0:
            if allow_empty:
                return {}
            raise _RequestBodyError(400, "invalid_request", "请求体不能为空")

        raw_body = self.rfile.read(content_length)
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _RequestBodyError(
                400, "invalid_request", f"请求体不是合法的 UTF-8 JSON：{exc}"
            ) from exc

        if not isinstance(parsed, dict):
            raise _RequestBodyError(400, "invalid_request", "JSON 请求体根节点必须是对象")
        return parsed

    def _send_ipc_response(self, response: IpcResponse) -> None:
        self._send_json(_ipc_response_http_status(response), response.to_dict())

    def _send_error_json(self, status: int, code: str, message: str) -> None:
        self._send_json(status, {"ok": False, "error": {"code": code, "message": message}})

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body)

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


class AlphaPanelServer:
    """仅绑定 127.0.0.1 的 MUAI Local Alpha 控制面板 HTTP 服务端。"""

    def __init__(
        self,
        *,
        client: _IpcClientProtocol | None = None,
        project_root: Path | None = None,
        discovery_path: Path | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        host: str = DEFAULT_HOST,
        port: int = 0,
        title: str = "MUAI Local Alpha 控制面板",
    ) -> None:
        if host != DEFAULT_HOST:
            raise ValueError(f"AlphaPanelServer 仅允许绑定 {DEFAULT_HOST}，拒绝 host={host!r}")
        if not isinstance(port, int) or isinstance(port, bool) or not (0 <= port <= 65535):
            raise ValueError(f"port 必须是 0-65535 范围内的整数，收到 {port!r}")

        self._client: _IpcClientProtocol = (
            client
            if client is not None
            else MuaiIpcClient(
                project_root=project_root,
                discovery_path=discovery_path,
                timeout_seconds=timeout_seconds,
            )
        )
        self._httpd = _PanelHTTPServer((host, port), _PanelRequestHandler, self._client, title)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._started = self._closed = False

    @property
    def host(self) -> str:
        return str(self._httpd.server_address[0])

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("AlphaPanelServer 已关闭，无法重新启动")
            if self._started:
                return
            thread = threading.Thread(
                target=self._httpd.serve_forever,
                kwargs={"poll_interval": 0.1},
                name="muai-alpha-panel",
                daemon=True,
            )
            self._thread = thread
            self._started = True
            thread.start()

    def close(self) -> None:
        """仅关闭面板自身 HTTP 服务，绝不停止 Supervisor 或 MUAI 子进程。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            was_started = self._started
            thread = self._thread

        if was_started:
            self._httpd.shutdown()
        self._httpd.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)

    def __enter__(self) -> AlphaPanelServer:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def build_mcp_server_config(
    project_root: Path | None = None,
    *,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """生成宿主无关的标准 MCP 服务器配置 JSON，指向 muai_mcp_bridge.py。"""
    root = Path(project_root).resolve() if project_root is not None else DEFAULT_PROJECT_ROOT
    bridge = root / "tools" / "muai_mcp_bridge.py"
    return {
        "mcpServers": {
            "muai-supervisor": {
                "command": python_executable or sys.executable,
                "args": [str(bridge), "--project-root", str(root)],
            }
        }
    }


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="muai_alpha_panel", description="MUAI Alpha HTTP panel.")
    p.add_argument("--project-root", type=Path, default=None, help="ChatRobot project root.")
    p.add_argument("--discovery-path", type=Path, default=None, help="supervisor_ipc.json path.")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS, help="IPC timeout.")
    p.add_argument("--port", type=int, default=0, help="Loopback port on 127.0.0.1 (0=random).")
    p.add_argument("--print-mcp-config", action="store_true", help="Print MCP config JSON.")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.print_mcp_config:
        print(json.dumps(build_mcp_server_config(args.project_root), ensure_ascii=False, indent=2))
        return 0
    if args.timeout <= 0:
        parser.error("--timeout must be greater than 0")
    if not (0 <= args.port <= 65535):
        parser.error("--port must be between 0 and 65535")

    server = AlphaPanelServer(
        project_root=args.project_root,
        discovery_path=args.discovery_path,
        timeout_seconds=args.timeout,
        port=args.port,
    )
    server.start()
    print(f"MUAI Alpha Panel listening on {server.url}", flush=True)
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        return 0
    finally:
        server.close()


if __name__ == "__main__":
    raise SystemExit(main())
