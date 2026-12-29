"""Windows Task Scheduler 注册与生命周期管理脚本（复用 muai_launcher.py）。

职责：
- 提供参数数组化的 `schtasks` 命令构造器（`install` / `uninstall` / `status` / `start` / `stop`），严禁 `shell=True`。
- 复用 `tools/muai_launcher.py` 的解释器解析、IPC 探活与 `shutdown` 优雅收口逻辑（单一事实来源）。
- 所有副作用子命令均支持 `--dry-run` 预览；`stop` 始终优先走 IPC 优雅收口，仅在显式 `--force-end` 且 IPC 失败时回退 `schtasks /End`。

不负责：
- 不直接拉起 `src/main.py` 或修改 `src/core/**` 与生产数据库。
- 不在离线单测中调用真实 `schtasks`（通过可注入 `command_runner` 隔离系统调用）。

对外入口：
- Python API：`validate_task_name`、`build_launcher_task_command`、`build_install_command`、
  `build_uninstall_command`、`build_query_command`、`build_run_command`、`build_end_command`、
  `install_task`、`uninstall_task`、`query_task_status`、`start_task`、`stop_task`
- CLI：`python tools/muai_task_scheduler.py {install|uninstall|status|start|stop} ...`
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from tools.muai_launcher import (  # noqa: E402
    DEFAULT_PROJECT_ROOT,
    DEFAULT_STOP_TIMEOUT_SECONDS,
    default_discovery_path,
    probe_supervisor,
    resolve_python_executable,
    stop_supervisor,
)

DEFAULT_TASK_NAME = "MUAI-Local-Alpha-Supervisor"
CommandRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class TaskActionResult:
    ok: bool
    action: str
    task_name: str
    dry_run: bool = False
    command: list[str] | None = None
    task_installed: bool | None = None
    task_state: str | None = None
    already_running: bool = False
    already_absent: bool = False
    ipc_running: bool | None = None
    ipc_pid: int | None = None
    ipc_status: dict[str, Any] | None = None
    used_force_end: bool = False
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def validate_task_name(task_name: str) -> str:
    if not task_name or not task_name.strip():
        raise ValueError("task_name 不能为空")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in task_name):
        raise ValueError("task_name 不能包含控制字符或换行符")
    return task_name


def build_launcher_task_command(
    project_root: Path,
    *,
    auto_start: bool = True,
    python_executable: Path | None = None,
    platform: str | None = None,
) -> list[str]:
    root = Path(project_root).resolve()
    py_exe = (
        Path(python_executable)
        if python_executable is not None
        else resolve_python_executable(prefer_windowless=True, platform=platform)
    )
    cmd = [
        str(py_exe),
        str(root / "tools" / "muai_launcher.py"),
        "start",
        "--project-root",
        str(root),
    ]
    if not auto_start:
        cmd.append("--no-auto-start")
    return cmd


def build_install_command(task_name: str, task_run: str) -> list[str]:
    validate_task_name(task_name)
    return ["schtasks", "/Create", "/TN", task_name, "/SC", "ONLOGON", "/TR", task_run, "/F"]


def build_uninstall_command(task_name: str) -> list[str]:
    validate_task_name(task_name)
    return ["schtasks", "/Delete", "/TN", task_name, "/F"]


def build_query_command(task_name: str) -> list[str]:
    validate_task_name(task_name)
    return ["schtasks", "/Query", "/TN", task_name, "/FO", "LIST", "/V"]


def build_run_command(task_name: str) -> list[str]:
    validate_task_name(task_name)
    return ["schtasks", "/Run", "/TN", task_name]


def build_end_command(task_name: str) -> list[str]:
    validate_task_name(task_name)
    return ["schtasks", "/End", "/TN", task_name]


def _default_command_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=False, capture_output=True, text=True)


def _run_schtasks(
    cmd: list[str],
    command_runner: CommandRunner | None,
    platform: str | None = None,
) -> tuple[subprocess.CompletedProcess[str] | None, str | None]:
    target_platform = sys.platform if platform is None else platform
    if command_runner is None and target_platform != "win32":
        return (
            None,
            "Windows Task Scheduler（schtasks）仅支持在 Windows 上执行；非 Windows 请使用 --dry-run 预览",
        )
    runner = command_runner or _default_command_runner
    try:
        return runner(cmd), None
    except OSError as exc:
        return None, f"执行 schtasks 失败：{type(exc).__name__}: {exc}"


def _parse_task_state(stdout: str) -> str | None:
    for line in stdout.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        normalized = key.strip().lower()
        if normalized in {"status", "状态"}:
            return value.strip() or None
    return None


def _summarize_failure(completed: subprocess.CompletedProcess[str], prefix: str) -> str:
    detail = (completed.stderr or completed.stdout or "").strip()
    if detail:
        return f"{prefix}（exit={completed.returncode}）：{detail.splitlines()[-1]}"
    return f"{prefix}（exit={completed.returncode}）"


def install_task(
    project_root: Path,
    *,
    task_name: str = DEFAULT_TASK_NAME,
    auto_start: bool = True,
    dry_run: bool = False,
    python_executable: Path | None = None,
    command_runner: CommandRunner | None = None,
    platform: str | None = None,
) -> TaskActionResult:
    validate_task_name(task_name)
    launcher_cmd = build_launcher_task_command(
        project_root,
        auto_start=auto_start,
        python_executable=python_executable,
        platform=platform,
    )
    cmd = build_install_command(task_name, subprocess.list2cmdline(launcher_cmd))
    if dry_run:
        return TaskActionResult(
            ok=True,
            action="install",
            task_name=task_name,
            dry_run=True,
            command=cmd,
            message="dry-run: 预览注册登录后自启计划任务命令",
        )
    completed, err = _run_schtasks(cmd, command_runner, platform=platform)
    if completed is None:
        return TaskActionResult(
            ok=False, action="install", task_name=task_name, command=cmd, message=err or ""
        )
    ok = completed.returncode == 0
    return TaskActionResult(
        ok=ok,
        action="install",
        task_name=task_name,
        command=cmd,
        task_installed=ok,
        message=(
            f"计划任务 {task_name} 已注册（ONLOGON）"
            if ok
            else _summarize_failure(completed, "注册计划任务失败")
        ),
    )


def uninstall_task(
    *,
    task_name: str = DEFAULT_TASK_NAME,
    dry_run: bool = False,
    command_runner: CommandRunner | None = None,
    platform: str | None = None,
) -> TaskActionResult:
    validate_task_name(task_name)
    cmd = build_uninstall_command(task_name)
    if dry_run:
        return TaskActionResult(
            ok=True,
            action="uninstall",
            task_name=task_name,
            dry_run=True,
            command=cmd,
            message="dry-run: 预览移除计划任务命令",
        )
    query_completed, err = _run_schtasks(
        build_query_command(task_name), command_runner, platform=platform
    )
    if query_completed is None:
        return TaskActionResult(
            ok=False, action="uninstall", task_name=task_name, command=cmd, message=err or ""
        )
    if query_completed.returncode != 0:
        return TaskActionResult(
            ok=True,
            action="uninstall",
            task_name=task_name,
            command=cmd,
            task_installed=False,
            already_absent=True,
            message=f"计划任务 {task_name} 不存在，无需移除",
        )
    completed, err = _run_schtasks(cmd, command_runner, platform=platform)
    if completed is None:
        return TaskActionResult(
            ok=False, action="uninstall", task_name=task_name, command=cmd, message=err or ""
        )
    ok = completed.returncode == 0
    return TaskActionResult(
        ok=ok,
        action="uninstall",
        task_name=task_name,
        command=cmd,
        task_installed=not ok,
        message=(
            f"计划任务 {task_name} 已移除"
            if ok
            else _summarize_failure(completed, "移除计划任务失败")
        ),
    )


def query_task_status(
    project_root: Path,
    *,
    task_name: str = DEFAULT_TASK_NAME,
    command_runner: CommandRunner | None = None,
    platform: str | None = None,
) -> TaskActionResult:
    validate_task_name(task_name)
    cmd = build_query_command(task_name)
    probe = probe_supervisor(default_discovery_path(project_root))
    completed, err = _run_schtasks(cmd, command_runner, platform=platform)
    if completed is None:
        return TaskActionResult(
            ok=False,
            action="status",
            task_name=task_name,
            command=cmd,
            ipc_running=probe.running,
            ipc_pid=probe.pid,
            ipc_status=probe.status,
            message=err or "",
        )
    installed = completed.returncode == 0
    state = _parse_task_state(completed.stdout) if installed else None
    msg = (
        f"task={task_name} installed={installed} task_state={state or 'unknown'} "
        f"ipc_running={probe.running} ipc_pid={probe.pid}"
    )
    return TaskActionResult(
        ok=True,
        action="status",
        task_name=task_name,
        command=cmd,
        task_installed=installed,
        task_state=state,
        ipc_running=probe.running,
        ipc_pid=probe.pid,
        ipc_status=probe.status,
        message=msg,
    )


def start_task(
    project_root: Path,
    *,
    task_name: str = DEFAULT_TASK_NAME,
    dry_run: bool = False,
    command_runner: CommandRunner | None = None,
    platform: str | None = None,
) -> TaskActionResult:
    validate_task_name(task_name)
    cmd = build_run_command(task_name)
    probe = probe_supervisor(default_discovery_path(project_root))
    if probe.running:
        return TaskActionResult(
            ok=True,
            action="start",
            task_name=task_name,
            dry_run=dry_run,
            command=cmd,
            already_running=True,
            ipc_running=True,
            ipc_pid=probe.pid,
            ipc_status=probe.status,
            message=f"Supervisor 已在运行（PID={probe.pid}），跳过重复触发计划任务",
        )
    if dry_run:
        return TaskActionResult(
            ok=True,
            action="start",
            task_name=task_name,
            dry_run=True,
            command=cmd,
            ipc_running=False,
            message="dry-run: 预览触发计划任务命令",
        )
    completed, err = _run_schtasks(cmd, command_runner, platform=platform)
    if completed is None:
        return TaskActionResult(
            ok=False,
            action="start",
            task_name=task_name,
            command=cmd,
            ipc_running=False,
            message=err or "",
        )
    ok = completed.returncode == 0
    return TaskActionResult(
        ok=ok,
        action="start",
        task_name=task_name,
        command=cmd,
        ipc_running=False,
        message=(
            f"已触发计划任务 {task_name}"
            if ok
            else _summarize_failure(completed, "触发计划任务失败")
        ),
    )


def stop_task(
    project_root: Path,
    *,
    task_name: str = DEFAULT_TASK_NAME,
    timeout_seconds: float = DEFAULT_STOP_TIMEOUT_SECONDS,
    force_end: bool = False,
    dry_run: bool = False,
    command_runner: CommandRunner | None = None,
    platform: str | None = None,
) -> TaskActionResult:
    validate_task_name(task_name)
    end_cmd = build_end_command(task_name)
    if dry_run:
        suffix = "；若失败则回退 schtasks /End" if force_end else "；不调用 schtasks /End"
        return TaskActionResult(
            ok=True,
            action="stop",
            task_name=task_name,
            dry_run=True,
            command=end_cmd if force_end else None,
            message=f"dry-run: 优先通过 runtime/supervisor_ipc.json 优雅停止（10s 宽限期）{suffix}",
        )
    stopped = stop_supervisor(project_root, timeout_seconds=timeout_seconds)
    if stopped.ok:
        return TaskActionResult(
            ok=True,
            action="stop",
            task_name=task_name,
            ipc_running=stopped.running,
            ipc_pid=stopped.pid,
            ipc_status=stopped.status,
            used_force_end=False,
            message=stopped.message,
        )
    if not force_end:
        return TaskActionResult(
            ok=False,
            action="stop",
            task_name=task_name,
            ipc_running=stopped.running,
            ipc_pid=stopped.pid,
            ipc_status=stopped.status,
            used_force_end=False,
            message=f"{stopped.message}（未启用 --force-end，未调用 schtasks /End）",
        )
    completed, err = _run_schtasks(end_cmd, command_runner, platform=platform)
    if completed is None:
        return TaskActionResult(
            ok=False,
            action="stop",
            task_name=task_name,
            command=end_cmd,
            ipc_running=stopped.running,
            ipc_pid=stopped.pid,
            used_force_end=True,
            message=err or "",
        )
    ok = completed.returncode == 0
    return TaskActionResult(
        ok=ok,
        action="stop",
        task_name=task_name,
        command=end_cmd,
        ipc_running=stopped.running,
        ipc_pid=stopped.pid,
        used_force_end=True,
        message=(
            f"IPC 优雅停止失败，已回退执行 schtasks /End 结束任务 {task_name}"
            if ok
            else _summarize_failure(completed, "回退执行 schtasks /End 失败")
        ),
    )


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--project-root", type=Path, default=DEFAULT_PROJECT_ROOT, help="项目根目录"
    )
    parser.add_argument("--task-name", default=DEFAULT_TASK_NAME, help="Windows 计划任务名")
    parser.add_argument(
        "--dry-run", action="store_true", default=False, help="仅预览命令，不执行系统副作用"
    )
    parser.add_argument("--json", action="store_true", default=False, help="以 JSON 输出结构化结果")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MUAI Alpha Windows Task Scheduler 管理脚本")
    sub = parser.add_subparsers(dest="command", required=True)

    install_p = sub.add_parser("install", help="注册当前用户登录后自动启动任务")
    _add_common_args(install_p)
    install_p.add_argument(
        "--no-auto-start", action="store_true", default=False, help="不自动拉起 MUAI"
    )

    uninstall_p = sub.add_parser("uninstall", help="移除已注册的计划任务（幂等）")
    _add_common_args(uninstall_p)

    status_p = sub.add_parser("status", help="查询计划任务注册状态与本机 IPC 状态")
    _add_common_args(status_p)

    start_p = sub.add_parser("start", help="触发计划任务启动（已运行时幂等跳过）")
    _add_common_args(start_p)

    stop_p = sub.add_parser("stop", help="优先通过 IPC 优雅停止 Supervisor")
    _add_common_args(stop_p)
    stop_p.add_argument(
        "--timeout-seconds",
        type=float,
        default=DEFAULT_STOP_TIMEOUT_SECONDS,
        help="等待 IPC 优雅停止的超时秒数",
    )
    stop_p.add_argument(
        "--force-end",
        action="store_true",
        default=False,
        help="仅在 IPC 优雅停止失败后显式回退调用 schtasks /End",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "install":
            result = install_task(
                args.project_root,
                task_name=args.task_name,
                auto_start=not args.no_auto_start,
                dry_run=args.dry_run,
            )
        elif args.command == "uninstall":
            result = uninstall_task(task_name=args.task_name, dry_run=args.dry_run)
        elif args.command == "status":
            result = query_task_status(args.project_root, task_name=args.task_name)
        elif args.command == "start":
            result = start_task(args.project_root, task_name=args.task_name, dry_run=args.dry_run)
        else:
            result = stop_task(
                args.project_root,
                task_name=args.task_name,
                timeout_seconds=args.timeout_seconds,
                force_end=args.force_end,
                dry_run=args.dry_run,
            )
    except ValueError as exc:
        result = TaskActionResult(
            ok=False, action=args.command, task_name=args.task_name, message=str(exc)
        )

    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False))
    else:
        print(result.message)
        if result.dry_run and result.command:
            print(subprocess.list2cmdline(result.command))
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
