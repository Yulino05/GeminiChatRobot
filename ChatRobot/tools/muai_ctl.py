"""MUAI 统一命令行控制工具（薄客户端，纯标准库）。

职责：
- 解析命令行参数并将全部 8 个控制操作转发给 `tools.muai_ipc_client.MuaiIpcClient`（单一事实来源）。
- 支持人类可读输出与 `--json` 结构化输出，统一返回确定性退出码（成功 0，失败非零）。
- 对 `config update` 的 `--set KEY=VALUE` / `--json-values` 与 `logs --tail` 做纯客户端参数校验，输出脱敏后的结构化错误码。

明确不负责：
- 不复制任何 HTTP 传输或 `runtime/supervisor_ipc.json` 发现文件解析逻辑。
- 不直接读写 `ChatRobot/.env`、SQLite 或导入 `src/core/*`。
- 不托管 Supervisor 或 MUAI 子进程生命周期。

对外入口：
- `ERROR_EXIT_CODES`、`exit_code_for_error`、`parse_config_update_values`、`run_cli`、`main`
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TextIO

_SCRIPT_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_SCRIPT_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_PROJECT_ROOT))

from tools.muai_ipc_client import (  # noqa: E402
    DEFAULT_PROJECT_ROOT,
    DEFAULT_TIMEOUT_SECONDS,
    IpcError,
    IpcErrorCode,
    IpcResponse,
    MuaiIpcClient,
)

ERROR_EXIT_CODES: dict[IpcErrorCode, int] = {
    IpcErrorCode.SUPERVISOR_ERROR: 1,
    IpcErrorCode.PROTOCOL_ERROR: 1,
    IpcErrorCode.INVALID_REQUEST: 2,
    IpcErrorCode.INVALID_CONFIG: 2,
    IpcErrorCode.DISCOVERY_MISSING: 3,
    IpcErrorCode.DISCOVERY_INVALID: 3,
    IpcErrorCode.DISCOVERY_STALE: 3,
    IpcErrorCode.UNAUTHORIZED: 4,
    IpcErrorCode.TIMEOUT: 5,
    IpcErrorCode.CHILD_CRASHED: 6,
}


def exit_code_for_error(code: IpcErrorCode | None) -> int:
    """将结构化 IPC 错误码映射为确定性非零进程退出码。"""
    if code is None:
        return 1
    return ERROR_EXIT_CODES.get(code, 1)


def parse_config_update_values(
    set_items: Sequence[str] | None = None,
    json_values_raw: str | None = None,
) -> dict[str, Any]:
    """解析并校验 `config update` 的 `--json-values` 与 `--set KEY=VALUE` 参数。"""
    merged: dict[str, Any] = {}

    if json_values_raw is not None:
        try:
            parsed = json.loads(json_values_raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"--json-values 不是合法 JSON：{exc.msg}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("--json-values 必须是 JSON 对象")
        for key, value in parsed.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("--json-values 中的键必须是非空字符串")
            merged[key.strip()] = value

    for item in set_items or ():
        if "=" not in item:
            raise ValueError(f"--set 参数缺少 '=' 分隔符：{item}")
        key, value = item.split("=", 1)
        clean_key = key.strip()
        if not clean_key:
            raise ValueError(f"--set 参数的键不能为空：{item}")
        merged[clean_key] = value

    if not merged:
        raise ValueError("请至少提供一个 --set KEY=VALUE 或 --json-values 参数")
    return merged


def _build_parser() -> argparse.ArgumentParser:
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument(
        "--project-root",
        type=Path,
        default=argparse.SUPPRESS,
        help="MUAI 项目根目录（默认自动定位 ChatRobot/）",
    )
    sub_common.add_argument(
        "--discovery-path",
        type=Path,
        default=argparse.SUPPRESS,
        help="Supervisor 发现文件路径（默认 <project-root>/runtime/supervisor_ipc.json）",
    )
    sub_common.add_argument(
        "--timeout",
        type=float,
        default=argparse.SUPPRESS,
        help=f"单次 RPC 超时秒数（默认 {DEFAULT_TIMEOUT_SECONDS}）",
    )
    sub_common.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="以结构化 JSON 格式输出结果",
    )

    parser = argparse.ArgumentParser(
        prog="muai_ctl",
        description="MUAI Supervisor 统一命令行控制工具",
    )
    parser.add_argument(
        "--project-root",
        type=Path,
        default=DEFAULT_PROJECT_ROOT,
        help="MUAI 项目根目录（默认自动定位 ChatRobot/）",
    )
    parser.add_argument(
        "--discovery-path",
        type=Path,
        default=None,
        help="Supervisor 发现文件路径（默认 <project-root>/runtime/supervisor_ipc.json）",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"单次 RPC 超时秒数（默认 {DEFAULT_TIMEOUT_SECONDS}）",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=False,
        help="以结构化 JSON 格式输出结果",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("status", parents=[sub_common], help="查询 Supervisor 与 MUAI 状态")
    subparsers.add_parser("start", parents=[sub_common], help="启动 MUAI 子进程")
    subparsers.add_parser("stop", parents=[sub_common], help="优雅停止 MUAI 子进程")
    subparsers.add_parser("restart", parents=[sub_common], help="重启 MUAI 子进程")

    logs_parser = subparsers.add_parser(
        "logs", parents=[sub_common], help="查看 Supervisor 缓冲日志"
    )
    logs_parser.add_argument(
        "--tail",
        type=int,
        default=None,
        help="仅展示最后 N 条日志（正整数）",
    )

    config_parser = subparsers.add_parser("config", parents=[sub_common], help="读取或更新运行配置")
    config_sub = config_parser.add_subparsers(dest="config_action", required=True)
    config_sub.add_parser("get", parents=[sub_common], help="读取白名单配置项与 schema")
    config_update_parser = config_sub.add_parser(
        "update", parents=[sub_common], help="通过 Supervisor 校验并更新配置项"
    )
    config_update_parser.add_argument(
        "--set",
        dest="set_items",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="设置单个配置项（可重复传入）",
    )
    config_update_parser.add_argument(
        "--json-values",
        dest="json_values",
        default=None,
        metavar="JSON",
        help="以 JSON 对象批量传入配置项",
    )

    subparsers.add_parser(
        "health-check",
        aliases=["health"],
        parents=[sub_common],
        help="执行 Supervisor 与配置健康检查",
    )
    return parser


def _local_error_response(method: str, message: str) -> IpcResponse:
    return IpcResponse(
        ok=False,
        method=method,
        request_id=uuid.uuid4().hex,
        error=IpcError(code=IpcErrorCode.INVALID_REQUEST, message=message),
    )


def _apply_logs_tail(response: IpcResponse, tail: int | None) -> IpcResponse:
    if tail is None or not response.ok or response.result is None:
        return response
    items = response.result.get("items")
    if not isinstance(items, list):
        return response
    sliced = items[-tail:]
    new_result = {**response.result, "items": sliced}
    return IpcResponse(
        ok=response.ok,
        method=response.method,
        request_id=response.request_id,
        result=new_result,
        error=response.error,
    )


def _format_human_success(response: IpcResponse) -> str:
    result = response.result or {}
    method = response.method

    if method in {"status", "start", "stop", "restart"}:
        lines = [
            f"state: {result.get('state', 'UNKNOWN')}",
            f"pid: {result.get('pid')}",
            f"child_pid: {result.get('child_pid')}",
            f"pending_restart: {result.get('pending_restart', False)}",
            f"crash_count: {result.get('crash_count', 0)}",
        ]
        return "\n".join(lines)

    if method == "logs":
        items = result.get("items")
        if not isinstance(items, list) or not items:
            return "(no logs)"
        lines = []
        for entry in items:
            if isinstance(entry, dict):
                level = entry.get("level", "INFO")
                message = entry.get("message", "")
                lines.append(f"[{level}] {message}")
            else:
                lines.append(str(entry))
        return "\n".join(lines)

    if method == "config.get":
        values = result.get("values")
        if isinstance(values, dict) and values:
            return "\n".join(f"{k}={values[k]}" for k in sorted(values))
        return "(no config values)"

    if method == "config.update":
        updated = result.get("updated") or result.get("changed") or result.get("keys")
        pending_restart = result.get("pending_restart", False)
        restart_required = result.get("restart_required", pending_restart)
        lines = [
            f"updated: {updated if updated is not None else 'ok'}",
            f"restart_required: {restart_required}",
            f"pending_restart: {pending_restart}",
        ]
        return "\n".join(lines)

    if method == "health_check":
        status_obj = result.get("status")
        state = status_obj.get("state", "UNKNOWN") if isinstance(status_obj, dict) else "UNKNOWN"
        pid = status_obj.get("pid") if isinstance(status_obj, dict) else None
        child_pid = status_obj.get("child_pid") if isinstance(status_obj, dict) else None
        lines = [
            f"config: {result.get('config', 'unknown')}",
            f"state: {state}",
            f"pid: {pid}",
            f"child_pid: {child_pid}",
        ]
        return "\n".join(lines)

    return json.dumps(result, ensure_ascii=False, indent=2)


def _format_human_error(response: IpcResponse) -> str:
    error = response.error
    if error is None:
        return "[supervisor_error] 未知错误"
    parts = [f"[{error.code.value}] {error.message}"]
    if error.http_status is not None:
        parts.append(f"(http_status={error.http_status})")
    if error.details:
        parts.append(f"details={json.dumps(error.details, ensure_ascii=False)}")
    return " ".join(parts)


def _emit_response(
    response: IpcResponse,
    *,
    json_output: bool,
    stdout: TextIO,
    stderr: TextIO,
) -> int:
    if json_output:
        stdout.write(json.dumps(response.to_dict(), ensure_ascii=False, indent=2) + "\n")
    elif response.ok:
        stdout.write(_format_human_success(response) + "\n")
    else:
        stderr.write(_format_human_error(response) + "\n")

    if response.ok:
        return 0
    return exit_code_for_error(response.error.code if response.error else None)


def _dispatch_command(args: argparse.Namespace, client: MuaiIpcClient) -> IpcResponse:
    command = args.command
    if command == "status":
        return client.status()
    if command == "start":
        return client.start()
    if command == "stop":
        return client.stop()
    if command == "restart":
        return client.restart()
    if command == "logs":
        tail = args.tail
        if tail is not None and tail <= 0:
            return _local_error_response("logs", "--tail 必须是正整数")
        return _apply_logs_tail(client.logs(), tail)
    if command == "config":
        if args.config_action == "get":
            return client.config_get()
        if args.config_action == "update":
            try:
                values = parse_config_update_values(args.set_items, args.json_values)
            except ValueError as exc:
                return _local_error_response("config.update", str(exc))
            return client.config_update(values)
        return _local_error_response("config", f"未知 config 子命令：{args.config_action}")
    if command in {"health-check", "health"}:
        return client.health_check()
    return _local_error_response(str(command), f"未知子命令：{command}")


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    client: MuaiIpcClient | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """执行一次 CLI 调度并返回进程退出码，便于单测注入 client 与流对象。"""
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2

    if client is None:
        try:
            client = MuaiIpcClient(
                project_root=args.project_root,
                discovery_path=args.discovery_path,
                timeout_seconds=args.timeout,
            )
        except ValueError as exc:
            resp = _local_error_response(str(args.command), str(exc))
            return _emit_response(resp, json_output=bool(args.json_output), stdout=out, stderr=err)

    response = _dispatch_command(args, client)
    return _emit_response(response, json_output=bool(args.json_output), stdout=out, stderr=err)


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(argv)


if __name__ == "__main__":
    raise SystemExit(main())
