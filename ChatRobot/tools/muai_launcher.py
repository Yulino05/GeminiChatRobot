"""MUAI Alpha 独立无控制台常驻启动器（CLI + 可复用辅助函数）。

职责：
- 提供 Python 解释器解析（Windows 优先 pythonw.exe）、Supervisor 参数数组构造与跨平台脱离参数。
- 提供 `start` / `stop` / `status` / `restart` 子命令与同名 Python API，供人工与计划任务复用。
- 通过 `runtime/supervisor_ipc.json` 执行 500ms 短超时探活防双开、残留恢复与 `shutdown` RPC 优雅收口。
- 将启动期 stdout/stderr 与启动异常落盘至 `logs/supervisor_boot.log`，失败时返回脱敏有界尾行。

不负责：
- 不直接拉起 `src/main.py` 业务进程，不触碰 `src/core/**` 状态机或生产数据库。
- 不注册或修改 Windows 计划任务（由 `tools/muai_task_scheduler.py` 负责）。

对外入口：
- Python API：`resolve_python_executable`、`build_supervisor_command`、`build_detached_popen_kwargs`、
  `probe_supervisor`、`start_supervisor`、`stop_supervisor`、`restart_supervisor`
- CLI：`python tools/muai_launcher.py {start|stop|status|restart} ...`
"""

from __future__ import annotations

import argparse
import ctypes
import datetime
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DISCOVERY_RELPATH = Path("runtime") / "supervisor_ipc.json"
DEFAULT_BOOT_LOG_RELPATH = Path("logs") / "supervisor_boot.log"
DEFAULT_PROBE_TIMEOUT_SECONDS = 0.5
DEFAULT_WAIT_SECONDS = 5.0
DEFAULT_STOP_TIMEOUT_SECONDS = 12.0
BOOT_LOG_TAIL_LINES = 20
BOOT_LOG_TAIL_MAX_CHARS = 2000
_BOOT_LOG_READ_BYTES = 16 * 1024
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/-]+")
_LAUNCHED_LOCK = threading.Lock()
_LAUNCHED_PROCESSES: dict[int, subprocess.Popen[Any]] = {}


@dataclass(frozen=True)
class ProbeResult:
    running: bool
    pid: int | None = None
    status: dict[str, Any] | None = None
    stale: bool = False
    reason: str = ""
    discovery_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LaunchResult:
    ok: bool
    action: str
    running: bool
    pid: int | None = None
    already_running: bool = False
    already_stopped: bool = False
    status: dict[str, Any] | None = None
    boot_log_path: str | None = None
    boot_log_tail: str | None = None
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def default_discovery_path(project_root: Path) -> Path:
    return Path(project_root).resolve() / DEFAULT_DISCOVERY_RELPATH


def default_boot_log_path(project_root: Path) -> Path:
    return Path(project_root).resolve() / DEFAULT_BOOT_LOG_RELPATH


def resolve_python_executable(
    prefer_windowless: bool = True,
    base_executable: str | Path | None = None,
    platform: str | None = None,
) -> Path:
    target_platform = sys.platform if platform is None else platform
    base = Path(sys.executable if base_executable is None else base_executable)
    if target_platform == "win32" and prefer_windowless:
        candidate = base.with_name("pythonw.exe")
        if candidate.is_file():
            return candidate
    return base


def build_supervisor_command(
    project_root: Path,
    *,
    auto_start: bool = True,
    python_executable: Path | None = None,
    prefer_windowless: bool = True,
    supervisor_script: Path | None = None,
) -> list[str]:
    root = Path(project_root).resolve()
    py_exe = (
        Path(python_executable)
        if python_executable is not None
        else resolve_python_executable(prefer_windowless=prefer_windowless)
    )
    script = (
        Path(supervisor_script).resolve()
        if supervisor_script is not None
        else root / "tools" / "muai_supervisor.py"
    )
    cmd = [str(py_exe), str(script), "--project-root", str(root)]
    if auto_start:
        cmd.append("--auto-start")
    return cmd


def build_detached_popen_kwargs(platform: str | None = None) -> dict[str, Any]:
    if (sys.platform if platform is None else platform) == "win32":
        flags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        return {"creationflags": flags}
    return {"start_new_session": True}


def _redact_text(text: str, secret_tokens: tuple[str, ...] = ()) -> str:
    redacted = _BEARER_RE.sub(r"\1<redacted>", text)
    for token in secret_tokens:
        if token:
            redacted = redacted.replace(token, "<redacted>")
    return redacted


def _read_boot_log_tail(
    boot_log_path: Path,
    *,
    max_lines: int = BOOT_LOG_TAIL_LINES,
    max_chars: int = BOOT_LOG_TAIL_MAX_CHARS,
    secret_tokens: tuple[str, ...] = (),
) -> str:
    if not boot_log_path.is_file():
        return ""
    try:
        with boot_log_path.open("rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - _BOOT_LOG_READ_BYTES))
            raw = handle.read()
    except OSError:
        return ""
    lines = raw.decode("utf-8", errors="replace").splitlines()[-max_lines:]
    return _redact_text("\n".join(lines)[-max_chars:], secret_tokens=secret_tokens)


def _register_launched_process(process: subprocess.Popen[Any]) -> None:
    """登记本进程拉起的子进程句柄，以便停止或探活时及时回收，避免 POSIX 僵尸进程与句柄泄漏。"""
    pid = getattr(process, "pid", None)
    poll = getattr(process, "poll", None)
    if not isinstance(pid, int) or pid <= 0 or not callable(poll):
        return
    with _LAUNCHED_LOCK:
        finished = [p for p, proc in _LAUNCHED_PROCESSES.items() if proc.poll() is not None]
        for finished_pid in finished:
            _LAUNCHED_PROCESSES.pop(finished_pid, None)
        if poll() is None:
            _LAUNCHED_PROCESSES[pid] = process


def _reap_launched_process(pid: int) -> bool:
    """仅回收由本进程 start_supervisor 启动且已退出的子进程，不干扰其他模块的 Popen。"""
    with _LAUNCHED_LOCK:
        proc = _LAUNCHED_PROCESSES.get(pid)
    if proc is None:
        return False
    if proc.poll() is not None:
        with _LAUNCHED_LOCK:
            if _LAUNCHED_PROCESSES.get(pid) is proc:
                _LAUNCHED_PROCESSES.pop(pid, None)
        return True
    return False


def _posix_proc_state(pid: int, proc_root: Path = Path("/proc")) -> str | None:
    """读取 procfs 中 /proc/<pid>/stat 的状态单字符；无 procfs 或不可读时返回 None。"""
    if not proc_root.is_dir():
        return None
    try:
        raw = (proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""
    except OSError:
        return None
    rparen = raw.rfind(")")
    if rparen < 0:
        return None
    tail = raw[rparen + 1 :].lstrip()
    return tail[:1] if tail else None


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if _reap_launched_process(pid):
        return False
    if sys.platform == "win32":
        windll = getattr(ctypes, "windll", None)
        get_last_error = getattr(ctypes, "GetLastError", None)
        if windll is None:
            return False
        kernel32 = windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return bool(get_last_error is not None and get_last_error() == 5)
        try:
            exit_code = ctypes.c_ulong(0)
            return bool(
                kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                and exit_code.value == 259
            )
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    state = _posix_proc_state(pid)
    if state is not None and (state == "" or state in {"Z", "X", "x"}):
        return False
    return True


def _read_discovery(discovery_path: Path) -> tuple[dict[str, Any] | None, bool, str]:
    if not discovery_path.is_file():
        return None, False, "discovery_missing"
    try:
        payload = json.loads(discovery_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None, True, "discovery_corrupt"
    if not isinstance(payload, dict):
        return None, True, "discovery_invalid"
    try:
        host, port = str(payload["host"]), int(payload["port"])
        token, pid = str(payload["token"]), int(payload["pid"])
    except (KeyError, ValueError, TypeError):
        return None, True, "discovery_invalid"
    if not host or not token or not (1 <= port <= 65535) or pid <= 0:
        return None, True, "discovery_invalid"
    return {"host": host, "port": port, "token": token, "pid": pid}, True, "ok"


def _call_rpc(
    host: str,
    port: int,
    token: str,
    method: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
) -> tuple[int, dict[str, Any]]:
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        body = json.dumps(
            {
                "protocol_version": 1,
                "request_id": f"launcher-{method}",
                "method": method,
                "params": params or {},
            }
        )
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        connection.request("POST", "/rpc", body=body, headers=headers)
        response = connection.getresponse()
        parsed = json.loads(response.read().decode("utf-8", errors="replace"))
        if not isinstance(parsed, dict):
            raise ValueError("RPC 响应不是 JSON 对象")
        return response.status, parsed
    finally:
        connection.close()


def probe_supervisor(
    discovery_path: Path, timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS
) -> ProbeResult:
    path = Path(discovery_path)
    record, existed, reason = _read_discovery(path)
    if record is None:
        return ProbeResult(running=False, stale=existed, reason=reason, discovery_path=str(path))
    try:
        status_code, payload = _call_rpc(
            record["host"], record["port"], record["token"], "status", timeout=timeout
        )
    except (OSError, http.client.HTTPException, ValueError, TypeError):
        return ProbeResult(
            running=False, stale=True, reason="rpc_unreachable", discovery_path=str(path)
        )
    result = payload.get("result")
    if (
        status_code == 200
        and payload.get("ok") is True
        and isinstance(result, dict)
        and result.get("pid") == record["pid"]
    ):
        return ProbeResult(
            running=True, pid=record["pid"], status=result, reason="ok", discovery_path=str(path)
        )
    return ProbeResult(
        running=False, stale=True, reason="pid_mismatch_or_rejected", discovery_path=str(path)
    )


def start_supervisor(
    project_root: Path,
    *,
    auto_start: bool = True,
    boot_log_path: Path | None = None,
    discovery_path: Path | None = None,
    wait_seconds: float = DEFAULT_WAIT_SECONDS,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    python_executable: Path | None = None,
    prefer_windowless: bool = True,
    supervisor_script: Path | None = None,
) -> LaunchResult:
    root = Path(project_root).resolve()
    disc = Path(discovery_path) if discovery_path is not None else default_discovery_path(root)
    boot_log = Path(boot_log_path) if boot_log_path is not None else default_boot_log_path(root)

    def _res(ok: bool, running: bool, message: str, **kw: Any) -> LaunchResult:
        return LaunchResult(
            ok=ok,
            action="start",
            running=running,
            boot_log_path=str(boot_log),
            message=message,
            **kw,
        )

    existing = probe_supervisor(disc, timeout=probe_timeout)
    if existing.running:
        return _res(
            True,
            True,
            f"Supervisor 已在运行（PID={existing.pid}）",
            pid=existing.pid,
            already_running=True,
            status=existing.status,
        )

    cmd = build_supervisor_command(
        root,
        auto_start=auto_start,
        python_executable=python_executable,
        prefer_windowless=prefer_windowless,
        supervisor_script=supervisor_script,
    )
    boot_log.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        log_handle = boot_log.open("a", encoding="utf-8", newline="\n")
    except OSError as exc:
        return _res(False, False, f"无法打开启动日志 {boot_log}：{type(exc).__name__}: {exc}")

    try:
        log_handle.write(f"[{stamp}] launcher start: {' '.join(cmd)}\n")
        log_handle.flush()
        process = subprocess.Popen(
            cmd,
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=log_handle,
            **build_detached_popen_kwargs(),
        )
    except OSError as exc:
        log_handle.write(f"[{stamp}] launcher error: {type(exc).__name__}: {exc}\n")
        log_handle.flush()
        log_handle.close()
        return _res(
            False,
            False,
            f"启动 Supervisor 进程失败：{type(exc).__name__}: {exc}",
            boot_log_tail=_read_boot_log_tail(boot_log),
        )
    finally:
        if not log_handle.closed:
            log_handle.close()

    deadline = time.monotonic() + max(0.0, wait_seconds)
    early_exit_code: int | None = None
    while True:
        probe = probe_supervisor(disc, timeout=probe_timeout)
        if probe.running:
            _register_launched_process(process)
            return _res(
                True,
                True,
                f"Supervisor 启动成功（PID={probe.pid}）",
                pid=probe.pid,
                status=probe.status,
            )
        exit_code = process.poll()
        if exit_code is not None:
            early_exit_code = exit_code
            final_probe = probe_supervisor(disc, timeout=probe_timeout)
            if final_probe.running:
                return _res(
                    True,
                    True,
                    f"Supervisor 启动成功（PID={final_probe.pid}）",
                    pid=final_probe.pid,
                    status=final_probe.status,
                )
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.05, remaining))

    if early_exit_code is None:
        _register_launched_process(process)

    msg = (
        f"Supervisor 启动后提前退出（exit_code={early_exit_code}），请查看 {boot_log}"
        if early_exit_code is not None
        else f"等待 Supervisor 就绪超时（{wait_seconds:.1f}s），请查看 {boot_log}"
    )
    return _res(False, False, msg, boot_log_tail=_read_boot_log_tail(boot_log))


def stop_supervisor(
    project_root: Path,
    *,
    discovery_path: Path | None = None,
    timeout_seconds: float = DEFAULT_STOP_TIMEOUT_SECONDS,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
) -> LaunchResult:
    root = Path(project_root).resolve()
    disc = Path(discovery_path) if discovery_path is not None else default_discovery_path(root)

    def _res(ok: bool, running: bool, message: str, **kw: Any) -> LaunchResult:
        return LaunchResult(ok=ok, action="stop", running=running, message=message, **kw)

    if not probe_supervisor(disc, timeout=probe_timeout).running:
        return _res(True, False, "Supervisor 未在运行", already_stopped=True)
    record, _, _ = _read_discovery(disc)
    if record is None:
        return _res(True, False, "Supervisor 已退出", already_stopped=True)

    rpc_timeout = max(probe_timeout, timeout_seconds)
    shutdown_status: dict[str, Any] | None = None
    try:
        code, payload = _call_rpc(
            record["host"], record["port"], record["token"], "shutdown", timeout=rpc_timeout
        )
        if code == 200 and payload.get("ok") is True:
            result = payload.get("result")
            if isinstance(result, dict) and isinstance(result.get("status"), dict):
                shutdown_status = result["status"]
        elif code == 400 and _is_unknown_method_error(payload):
            fb_code, fb_payload = _call_rpc(
                record["host"], record["port"], record["token"], "stop", timeout=rpc_timeout
            )
            fb_ok = fb_code == 200 and fb_payload.get("ok") is True
            fb_raw = fb_payload.get("result")
            msg = (
                "目标 Supervisor 不支持 shutdown RPC，已回退调用 stop RPC 停止 MUAI"
                if fb_ok
                else "回退调用 stop RPC 失败"
            )
            return _res(
                fb_ok,
                True,
                msg,
                pid=record["pid"],
                status=fb_raw if isinstance(fb_raw, dict) else None,
            )
        else:
            return _res(False, True, f"shutdown RPC 返回异常状态（HTTP {code}）", pid=record["pid"])
    except (OSError, http.client.HTTPException, ValueError, TypeError):
        pass

    deadline = time.monotonic() + max(0.0, timeout_seconds)
    exited_at: float | None = None
    while True:
        current = probe_supervisor(disc, timeout=probe_timeout)
        if not current.running or current.pid != record["pid"]:
            stale_rec, _, _ = _read_discovery(disc)
            discovery_cleared = stale_rec is None or stale_rec["pid"] != record["pid"]
            alive = _is_pid_alive(record["pid"])
            if not alive and discovery_cleared:
                return _res(
                    True,
                    False,
                    f"Supervisor 已优雅停止（PID={record['pid']}）",
                    pid=record["pid"],
                    status=shutdown_status,
                )
            if not alive:
                if exited_at is None:
                    exited_at = time.monotonic()
                elif time.monotonic() - exited_at >= 0.3:
                    if (
                        stale_rec is not None
                        and stale_rec["pid"] == record["pid"]
                        and (stale_rec["token"] == record["token"])
                    ):
                        try:
                            disc.unlink(missing_ok=True)
                        except OSError:
                            pass
                    return _res(
                        True,
                        False,
                        f"Supervisor 已停止（PID={record['pid']}）",
                        pid=record["pid"],
                        status=shutdown_status,
                    )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.05, remaining))

    return _res(
        False,
        True,
        f"等待 Supervisor（PID={record['pid']}）停止超时（{timeout_seconds:.1f}s）",
        pid=record["pid"],
        status=shutdown_status,
    )


def restart_supervisor(
    project_root: Path,
    *,
    auto_start: bool = True,
    boot_log_path: Path | None = None,
    discovery_path: Path | None = None,
    wait_seconds: float = DEFAULT_WAIT_SECONDS,
    stop_timeout_seconds: float = DEFAULT_STOP_TIMEOUT_SECONDS,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    python_executable: Path | None = None,
    prefer_windowless: bool = True,
    supervisor_script: Path | None = None,
) -> LaunchResult:
    stopped = stop_supervisor(
        project_root,
        discovery_path=discovery_path,
        timeout_seconds=stop_timeout_seconds,
        probe_timeout=probe_timeout,
    )
    if not stopped.ok:
        return replace(stopped, action="restart")
    started = start_supervisor(
        project_root,
        auto_start=auto_start,
        boot_log_path=boot_log_path,
        discovery_path=discovery_path,
        wait_seconds=wait_seconds,
        probe_timeout=probe_timeout,
        python_executable=python_executable,
        prefer_windowless=prefer_windowless,
        supervisor_script=supervisor_script,
    )
    return replace(started, action="restart")


def _is_unknown_method_error(payload: dict[str, Any]) -> bool:
    error = payload.get("error")
    if not isinstance(error, dict):
        return False
    msg = str(error.get("message", "")).lower()
    return error.get("code") == "invalid_request" and (
        "未知 method" in msg or "unknown method" in msg
    )


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--project-root", type=Path, default=DEFAULT_PROJECT_ROOT, help="项目根目录"
    )
    parser.add_argument("--json", action="store_true", default=False, help="以 JSON 输出结果")


def _add_start_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--no-auto-start", action="store_true", default=False, help="不自动拉起 MUAI"
    )
    parser.add_argument("--boot-log", type=Path, default=None, help="启动日志路径")
    parser.add_argument(
        "--wait-seconds", type=float, default=DEFAULT_WAIT_SECONDS, help="就绪超时秒数"
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MUAI Alpha 独立无控制台常驻启动器")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text, has_start, has_stop in (
        ("start", "启动 Supervisor（幂等防双开）", True, False),
        ("stop", "通过本机 IPC 优雅停止 Supervisor", False, True),
        ("status", "探活并查询 Supervisor 状态", False, False),
        ("restart", "优雅停止后重新启动 Supervisor", True, True),
    ):
        sub_p = sub.add_parser(name, help=help_text)
        _add_common_args(sub_p)
        if has_start:
            _add_start_args(sub_p)
        if has_stop:
            sub_p.add_argument(
                "--timeout-seconds",
                type=float,
                default=DEFAULT_STOP_TIMEOUT_SECONDS,
                help="等待优雅停止超时秒数",
            )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "status":
        probe = probe_supervisor(default_discovery_path(args.project_root))
        if args.json:
            print(json.dumps(probe.to_dict(), ensure_ascii=False))
        else:
            state = probe.status.get("state") if isinstance(probe.status, dict) else "STOPPED"
            print(f"running={probe.running} pid={probe.pid} state={state} reason={probe.reason}")
        return 0
    if args.command == "start":
        result = start_supervisor(
            args.project_root,
            auto_start=not args.no_auto_start,
            boot_log_path=args.boot_log,
            wait_seconds=args.wait_seconds,
        )
    elif args.command == "stop":
        result = stop_supervisor(args.project_root, timeout_seconds=args.timeout_seconds)
    else:
        result = restart_supervisor(
            args.project_root,
            auto_start=not args.no_auto_start,
            boot_log_path=args.boot_log,
            wait_seconds=args.wait_seconds,
            stop_timeout_seconds=args.timeout_seconds,
        )
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False))
    else:
        print(result.message)
        if not result.ok and result.boot_log_tail:
            print(result.boot_log_tail, file=sys.stderr)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
