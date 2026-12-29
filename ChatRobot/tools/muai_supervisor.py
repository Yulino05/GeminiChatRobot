"""宿主无关的 MUAI Alpha Supervisor 与本机 RPC 控制层。"""

from __future__ import annotations

import argparse
import hmac
import http.client
import http.server
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(DEFAULT_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(DEFAULT_PROJECT_ROOT))

from tools.muai_config_editor import ConfigEditor, ConfigValidationError  # noqa: E402

MAX_BODY_BYTES = 64 * 1024
REQUEST_TIMEOUT_SECONDS = 5.0
DISCOVERY_PROBE_TIMEOUT_SECONDS = 0.5
STOP_GRACE_SECONDS = 10.0
TASKKILL_TIMEOUT_SECONDS = 2.0
CRASH_WINDOW_SECONDS = 600.0
CRASH_LIMIT = 5
STABLE_RESET_SECONDS = 60.0
_MUAI_INFO_LINE_RE = re.compile(r"^\d{2}:\d{2}:\d{2}\s+[\w.-]+:")


def _infer_stream_level(default_level: str, message: str) -> str:
    """根据子进程日志前缀还原真实日志级别，避免 Python StreamHandler(stderr) 误标为 ERROR。"""
    if "[CRITICAL]" in message or "[ERROR]" in message:
        return "ERROR"
    if "[WARNING]" in message or "[WARN]" in message:
        return "WARNING"
    if default_level == "ERROR" and _MUAI_INFO_LINE_RE.match(message):
        return "INFO"
    return default_level


BACKOFF_SECONDS = (2.0, 4.0, 8.0, 16.0, 30.0)


class SupervisorState(StrEnum):
    STOPPED = "STOPPED"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"
    CRASHED = "CRASHED"
    RESTART_BACKOFF = "RESTART_BACKOFF"
    FAILED = "FAILED"


@dataclass
class _Runtime:
    process: subprocess.Popen[str] | None = None
    started_at: float | None = None
    crash_times: list[float] = field(default_factory=list)
    pending_restart: bool = False
    intentional_stop: bool = False


class _RpcHandler(http.server.BaseHTTPRequestHandler):
    server: _RpcServer

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(REQUEST_TIMEOUT_SECONDS)

    def log_message(self, fmt: str, *args: Any) -> None:
        del fmt, args
        return

    def do_POST(self) -> None:  # noqa: N802
        self.server.owner._begin_rpc()
        try:
            if self.path != "/rpc":
                self._send_json(404, {"ok": False, "error": {"code": "not_found"}})
                return
            length_raw = self.headers.get("Content-Length", "")
            try:
                length = int(length_raw)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY_BYTES:
                self._send_json(413, {"ok": False, "error": {"code": "body_too_large"}})
                return
            body = self.rfile.read(length)
            if not hmac.compare_digest(
                self.headers.get("Authorization", ""),
                "Bearer " + self.server.owner.token,
            ):
                self._send_json(401, {"ok": False, "error": {"code": "unauthorized"}})
                return
            try:
                payload = json.loads(body.decode("utf-8"))
                result = self.server.owner.dispatch(payload)
                self._send_json(200, {"ok": True, "result": result})
            except ConfigValidationError as exc:
                self._send_json(
                    400, {"ok": False, "error": {"code": "invalid_config", "message": str(exc)}}
                )
            except ValueError as exc:
                self._send_json(
                    400, {"ok": False, "error": {"code": "invalid_request", "message": str(exc)}}
                )
            except Exception as exc:
                self.server.owner._append_log("ERROR", f"rpc failure: {type(exc).__name__}")
                self._send_json(500, {"ok": False, "error": {"code": "internal_error"}})
        finally:
            self.server.owner._end_rpc()

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


class _RpcServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, owner: Supervisor) -> None:
        self.owner = owner
        super().__init__(("127.0.0.1", 0), _RpcHandler)


class Supervisor:
    def __init__(
        self,
        project_root: Path | None = None,
        command: list[str] | None = None,
        env_path: Path | None = None,
        discovery_path: Path | None = None,
        auto_restart: bool = True,
    ) -> None:
        self.project_root = (
            Path(project_root).resolve() if project_root is not None else DEFAULT_PROJECT_ROOT
        )
        self.command = command or [
            sys.executable,
            str(self.project_root / "src" / "main.py"),
            "--control-stdio",
        ]
        self.env_path = env_path or self.project_root / ".env"
        self.discovery_path = (
            discovery_path or self.project_root / "runtime" / "supervisor_ipc.json"
        )
        self.config_editor = ConfigEditor(self.env_path)
        self.auto_restart = auto_restart
        self.token = secrets.token_hex(32)
        self._lock = threading.RLock()
        self._runtime = _Runtime()
        self._state = SupervisorState.STOPPED
        self._logs: list[dict[str, str]] = []
        self._rpc_server = _RpcServer(self)
        self._rpc_thread = threading.Thread(
            target=self._rpc_server.serve_forever, name="muai-rpc", daemon=True
        )
        self._monitor_thread: threading.Thread | None = None
        self._closed = False
        self._shutdown_event = threading.Event()
        self._rpc_cond = threading.Condition()
        self._active_rpcs = 0
        self._rpc_started = False

    def _begin_rpc(self) -> None:
        with self._rpc_cond:
            self._active_rpcs += 1

    def _end_rpc(self) -> None:
        with self._rpc_cond:
            self._active_rpcs = max(0, self._active_rpcs - 1)
            if self._active_rpcs == 0:
                self._rpc_cond.notify_all()

    @property
    def state(self) -> SupervisorState:
        with self._lock:
            return self._state

    @property
    def address(self) -> tuple[str, int]:
        address = self._rpc_server.server_address
        return str(address[0]), int(address[1])

    def wait_for_shutdown(self, timeout: float | None = None) -> bool:
        return self._shutdown_event.wait(timeout)

    def start_service(self) -> None:
        self._rpc_started = True
        self._rpc_thread.start()
        self._write_discovery()

    def shutdown(self) -> dict[str, Any]:
        with self._lock:
            self._closed = True
        status = self.stop()
        self._shutdown_event.set()
        return {"shutting_down": True, "status": status}

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._shutdown_event.set()
        self.stop()
        if self._rpc_started:
            self._rpc_server.shutdown()
            deadline = time.monotonic() + 1.0
            with self._rpc_cond:
                while self._active_rpcs > 0:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._rpc_cond.wait(timeout=remaining)
        self._rpc_server.server_close()
        self._remove_discovery_if_owner()

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                raise RuntimeError("Supervisor 正在关闭，无法启动子进程")
            if self._runtime.process is not None and self._runtime.process.poll() is None:
                return self.status()
            if self._state == SupervisorState.FAILED:
                raise RuntimeError("Supervisor 已进入 FAILED，请先人工确认后再启动")
            self._state = SupervisorState.STARTING
            self._runtime.intentional_stop = False
            creationflags = 0
            kwargs: dict[str, Any] = {}
            if sys.platform == "win32":
                creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
                kwargs["creationflags"] = creationflags
            else:
                kwargs["start_new_session"] = True
            process_env = os.environ.copy()
            process_env["MUAI_SUPERVISOR_MANAGED"] = "1"
            process = subprocess.Popen(
                self.command,
                cwd=self.project_root,
                env=process_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                **kwargs,
            )
            self._runtime.process = process
            self._runtime.started_at = time.monotonic()
            self._state = SupervisorState.RUNNING
            self._append_log("INFO", f"MUAI started pid={process.pid}")
            for stream, level in ((process.stdout, "INFO"), (process.stderr, "ERROR")):
                threading.Thread(
                    target=self._read_stream, args=(stream, level), daemon=True
                ).start()
            self._monitor_thread = threading.Thread(
                target=self._monitor, args=(process,), name="muai-monitor", daemon=True
            )
            self._monitor_thread.start()
            return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            process = self._runtime.process
            monitor = self._monitor_thread
            if process is None or process.poll() is not None:
                self._state = SupervisorState.STOPPED
                return self.status()
            self._state = SupervisorState.STOPPING
            self._runtime.intentional_stop = True
            try:
                if process.stdin is not None:
                    process.stdin.write(json.dumps({"op": "shutdown"}) + "\n")
                    process.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
        try:
            process.wait(timeout=STOP_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            self._terminate_process_tree(process)
            process.wait(timeout=2)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        if monitor is not None and monitor is not threading.current_thread():
            monitor.join(timeout=2.0)
        with self._lock:
            if self._runtime.process is process:
                self._runtime.process = None
            if self._monitor_thread is monitor:
                self._monitor_thread = None
            self._state = SupervisorState.STOPPED
        return self.status()

    def restart(self) -> dict[str, Any]:
        self.stop()
        result = self.start()
        with self._lock:
            self._runtime.pending_restart = False
        result["pending_restart"] = False
        return result

    def status(self) -> dict[str, Any]:
        with self._lock:
            process = self._runtime.process
            return {
                "state": self._state.value,
                "pid": os.getpid(),
                "child_pid": process.pid
                if process is not None and process.poll() is None
                else None,
                "started_at": self._runtime.started_at,
                "pending_restart": self._runtime.pending_restart,
                "crash_count": len(self._runtime.crash_times),
            }

    def dispatch(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("请求必须是 JSON 对象")
        for required_field in ("protocol_version", "request_id", "method", "params"):
            if required_field not in payload:
                raise ValueError(f"缺少字段：{required_field}")
        if payload["protocol_version"] != 1:
            raise ValueError("不支持的 protocol_version")
        method = payload["method"]
        params = payload["params"]
        if not isinstance(params, dict):
            raise ValueError("params 必须是对象")
        if method == "status":
            return self.status()
        if method == "start":
            return self.start()
        if method == "stop":
            return self.stop()
        if method == "restart":
            return self.restart()
        if method == "shutdown":
            return self.shutdown()
        if method == "logs":
            return {"items": self._logs[-100:]}
        if method == "config.get":
            return {"schema": self.config_editor.schema(), "values": self.config_editor.get()}
        if method == "config.update":
            values = params.get("values", {})
            if not isinstance(values, dict):
                raise ValueError("config.update 的 values 必须是对象")
            result = self.config_editor.update(values)
            with self._lock:
                self._runtime.pending_restart = bool(result["restart_required"])
            return {**result, "pending_restart": self._runtime.pending_restart}
        if method == "health_check":
            return {"status": self.status(), "config": "ok"}
        raise ValueError(f"未知 method：{method}")

    def _monitor(self, process: subprocess.Popen[str] | None = None) -> None:
        if process is None:
            process = self._runtime.process
        if process is None:
            return
        code = process.wait()
        self._close_process_streams(process)
        with self._lock:
            if self._runtime.process is not process:
                return
            intentional = self._runtime.intentional_stop or self._closed
            if (
                self._runtime.started_at
                and time.monotonic() - self._runtime.started_at >= STABLE_RESET_SECONDS
            ):
                self._runtime.crash_times.clear()
            if intentional:
                return
            now = time.monotonic()
            self._runtime.crash_times = [
                t for t in self._runtime.crash_times if now - t <= CRASH_WINDOW_SECONDS
            ]
            self._runtime.crash_times.append(now)
            if not self.auto_restart or len(self._runtime.crash_times) >= CRASH_LIMIT:
                self._state = SupervisorState.FAILED
                self._append_log("ERROR", f"MUAI exited code={code}; restart limit reached")
                return
            delay = BACKOFF_SECONDS[
                min(len(self._runtime.crash_times) - 1, len(BACKOFF_SECONDS) - 1)
            ]
            self._state = SupervisorState.RESTART_BACKOFF
        time.sleep(delay)
        with self._lock:
            if self._closed or self._state != SupervisorState.RESTART_BACKOFF:
                return
        self.start()

    def _read_stream(self, stream: Any, level: str) -> None:
        if stream is None:
            return
        for line in stream:
            text = line.rstrip()
            self._append_log(_infer_stream_level(level, text), text)

    def _append_log(self, level: str, message: str) -> None:
        safe = message.replace(self.token, "<redacted>")
        with self._lock:
            self._logs.append({"level": level, "message": safe[:4000]})
            del self._logs[:-500:]

    def _write_discovery(self) -> None:
        self._probe_existing_discovery()
        payload = {
            "pid": os.getpid(),
            "host": self.address[0],
            "port": self.address[1],
            "token": self.token,
            "protocol_version": 1,
        }
        self.discovery_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=".supervisor_ipc.", suffix=".tmp", dir=self.discovery_path.parent
        )
        try:
            if os.name != "nt":
                os.chmod(temp_name, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(payload, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.discovery_path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    def _probe_existing_discovery(self) -> None:
        if not self.discovery_path.is_file():
            return
        connection: http.client.HTTPConnection | None = None
        try:
            payload = json.loads(self.discovery_path.read_text(encoding="utf-8"))
            host = str(payload["host"])
            port = int(payload["port"])
            token = str(payload["token"])
            expected_pid = int(payload["pid"])
            connection = http.client.HTTPConnection(
                host, port, timeout=DISCOVERY_PROBE_TIMEOUT_SECONDS
            )
            body = json.dumps(
                {"protocol_version": 1, "request_id": "probe", "method": "status", "params": {}}
            )
            connection.request(
                "POST",
                "/rpc",
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                },
            )
            response = connection.getresponse()
            result = json.loads(response.read().decode("utf-8"))
            if (
                response.status == 200
                and result.get("ok")
                and result.get("result", {}).get("pid") == expected_pid
            ):
                raise RuntimeError(f"已存在运行中的 Supervisor（PID={expected_pid}）")
        except RuntimeError:
            raise
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            return
        finally:
            if connection is not None:
                connection.close()

    def _remove_discovery_if_owner(self) -> None:
        try:
            payload = json.loads(self.discovery_path.read_text(encoding="utf-8"))
            if payload.get("pid") == os.getpid() and hmac.compare_digest(
                str(payload.get("token", "")), self.token
            ):
                for attempt in range(5):
                    try:
                        self.discovery_path.unlink(missing_ok=True)
                        return
                    except PermissionError:
                        if attempt == 4:
                            return
                        time.sleep(0.02)
        except (OSError, ValueError, TypeError):
            return

    @staticmethod
    def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
        if sys.platform == "win32":
            try:
                completed = subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    check=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=TASKKILL_TIMEOUT_SECONDS,
                )
            except (subprocess.TimeoutExpired, OSError):
                completed = None
            if (completed is None or completed.returncode != 0) and process.poll() is None:
                try:
                    process.kill()
                except OSError:
                    pass
        else:
            try:
                process.kill()
            except OSError:
                pass

    @staticmethod
    def _close_process_streams(process: subprocess.Popen[str]) -> None:
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MUAI Alpha 宿主无关 Supervisor 控制进程")
    parser.add_argument(
        "--project-root",
        type=Path,
        default=DEFAULT_PROJECT_ROOT,
        help="MUAI 项目根目录（默认基于脚本位置自动定位 ChatRobot/）",
    )
    parser.add_argument(
        "--auto-start",
        action="store_true",
        default=False,
        help="启动 RPC 服务并写入发现文件后自动拉起 MUAI 子进程",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    supervisor = Supervisor(args.project_root)
    supervisor.start_service()
    try:
        if args.auto_start:
            supervisor.start()
        while not supervisor.wait_for_shutdown(timeout=0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        supervisor.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
