"""MUAI Local Alpha Phase 5 离线长期运行与故障演练套件（纯标准库）。

职责：
- 在隔离临时目录串联真实临时 Supervisor、假 MUAI、launcher、IPC、CLI、MCP 与 AlphaPanel，
  100% 离线演练 Phase 5 全部 4 大场景，并在 `try/finally` 中彻底收口所有进程。
- 输出严格脱敏（零 Token、零假密钥、零用户主目录路径）的结构化证据与 Markdown 报告。

明确不负责：
- 不触发真实外网、LLM、WebSocket、`schtasks` 或 `.exe`，不触碰生产 `.env` / SQLite / `src/core/*`。

对外入口：
- `ScenarioEvidence`、`DrillReport`、`run_alpha_drill`、`build_arg_parser`、`main`
"""

from __future__ import annotations

import argparse
import datetime
import http.client
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(DEFAULT_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(DEFAULT_PROJECT_ROOT))

from tools import muai_supervisor  # noqa: E402
from tools.alpha_panel.server import AlphaPanelServer  # noqa: E402
from tools.alpha_panel.ui import (  # noqa: E402
    PANEL_CSRF_HEADER,
    PANEL_CSRF_VALUE,
    SENSITIVE_MASK_PLACEHOLDER,
)
from tools.muai_ctl import run_cli  # noqa: E402
from tools.muai_ipc_client import IpcErrorCode, IpcResponse, MuaiIpcClient  # noqa: E402
from tools.muai_launcher import _is_pid_alive, probe_supervisor, start_supervisor, stop_supervisor  # noqa: E402
from tools.muai_mcp_bridge import MuaiMcpBridge  # noqa: E402
from tools.muai_supervisor import CRASH_LIMIT, Supervisor, SupervisorState  # noqa: E402

_FAKE_GEMINI_API_KEY = "AIzaSyDrillFakeKey0000000000000000000"
_FAKE_NAPCAT_TOKEN = "drill-fake-napcat-token-999999"
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/-]+")
_RUN, _FAIL = SupervisorState.RUNNING.value, SupervisorState.FAILED.value
_HEALTHY = (
    "import sys\nprint('fake-muai ready', flush=True)\n"
    "for line in sys.stdin:\n    if 'shutdown' in line:\n        break\nsys.exit(0)\n"
)
_CRASH = "import sys\nprint('fake-muai crash', file=sys.stderr, flush=True)\nsys.exit(2)\n"
_MCP_INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
_MCP_ST = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "muai_status"}}


def _pid_alive(pid: int | None) -> bool:
    return bool(pid is not None and pid > 0 and _is_pid_alive(pid))


def _res(r: IpcResponse) -> dict[str, Any]:
    return r.result if r.ok and isinstance(r.result, dict) else {}


def _err_is(r: IpcResponse, code: IpcErrorCode) -> bool:
    return bool(not r.ok and r.error is not None and r.error.code == code)


def _ok_run(d: Any, pid: int | None, child: int | None) -> bool:
    return isinstance(d, dict) and (d.get("state"), d.get("pid"), d.get("child_pid")) == (
        _RUN,
        pid,
        child,
    )


def _sanitize(text: str, secrets: Sequence[str], tmp: str = "") -> str:
    out = _BEARER_RE.sub(r"\1<redacted>", text)
    for tok in (t for t in secrets if t):
        out = out.replace(tok, "<redacted>")
    if tmp:
        out = out.replace(tmp, "<drill-tmpdir>").replace(Path(tmp).as_posix(), "<drill-tmpdir>")
    h = Path.home()
    return out.replace(str(h), "<user-home>").replace(h.as_posix(), "<user-home>")


def _panel_req(
    panel: AlphaPanelServer, method: str, path: str, obj: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection(panel.host, panel.port, timeout=5.0)
    try:
        hdrs = {PANEL_CSRF_HEADER: PANEL_CSRF_VALUE, "Content-Type": "application/json"}
        body = json.dumps(obj, ensure_ascii=False) if obj is not None else ""
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return resp.status, data if isinstance(data, dict) else {}
    finally:
        conn.close()


def _recent_logs(client: MuaiIpcClient, secrets: Sequence[str], tmp: Path) -> tuple[str, ...]:
    items = _res(client.logs()).get("items", [])
    return tuple(
        _sanitize(f"[{i.get('level', 'INFO')}] {i.get('message', '')}", secrets, str(tmp))
        for i in items[-4:]
        if isinstance(i, dict)
    )


@dataclass(frozen=True)
class ScenarioEvidence:
    name: str
    ok: bool
    duration_seconds: float
    summary: str
    pids: dict[str, int | None]
    exit_codes: dict[str, int]
    log_snippets: tuple[str, ...]
    checks: dict[str, bool]
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["duration_seconds"] = round(self.duration_seconds, 4)
        d["log_snippets"] = list(self.log_snippets)
        if self.error is None:
            d.pop("error", None)
        return d


@dataclass(frozen=True)
class DrillReport:
    ok: bool
    soak_seconds: float
    total_duration_seconds: float
    generated_at: str
    zero_leak_verified: bool
    scenarios: tuple[ScenarioEvidence, ...]

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["total_duration_seconds"] = round(self.total_duration_seconds, 4)
        d["scenarios"] = [sc.to_dict() for sc in self.scenarios]
        return d

    def render_markdown(self) -> str:
        st, lk = ("PASS" if self.ok else "FAIL"), ("PASS" if self.zero_leak_verified else "FAIL")
        lines = [
            "# MUAI Local Alpha Phase 5 离线演练报告\n",
            f"- UTC：`{self.generated_at}` | 总体：`{st}` | 零泄露：`{lk}`",
            f"- 连续运行：`{self.soak_seconds:.2f}s` | 总耗时：`{self.total_duration_seconds:.3f}s`\n",
        ]
        for idx, sc in enumerate(self.scenarios, start=1):
            lines.extend(
                [
                    f"## 场景 {idx}：`{sc.name}` — {'PASS' if sc.ok else 'FAIL'}\n",
                    f"- 摘要：{sc.summary}（`{sc.duration_seconds:.3f}s`） | PID：`{json.dumps(sc.pids, ensure_ascii=False)}`",
                ]
            )
            if sc.exit_codes:
                lines.append(f"- 退出码：`{json.dumps(sc.exit_codes, ensure_ascii=False)}`")
            lines.extend(f"  - `[{'x' if v else ' '}]` `{k}`" for k, v in sc.checks.items())
            if sc.log_snippets:
                lines.extend(["```text", *sc.log_snippets[:8], "```"])
            lines.append("")
        return _sanitize("\n".join(lines), ())


@dataclass
class _Ctx:
    tmp: Path
    p_root: Path
    p_disc: Path
    p_env: Path
    secrets: list[str]

    def ipc(self) -> MuaiIpcClient:
        return MuaiIpcClient(project_root=self.p_root, discovery_path=self.p_disc)

    def path_args(self) -> list[str]:
        return ["--project-root", str(self.p_root), "--discovery-path", str(self.p_disc)]

    def panel(self) -> AlphaPanelServer:
        return AlphaPanelServer(project_root=self.p_root, discovery_path=self.p_disc)

    def ev(
        self,
        name: str,
        t0: float,
        checks: dict[str, bool],
        msg: str,
        pids: dict[str, int | None],
        codes: dict[str, int] | None = None,
        logs: tuple[str, ...] = (),
    ) -> ScenarioEvidence:
        ok = all(checks.values())
        dur = time.monotonic() - t0
        return ScenarioEvidence(
            name, ok, dur, msg if ok else f"{name} 失败", pids, codes or {}, logs, checks
        )


def _run_s1(ctx: _Ctx, sup: Supervisor, soak: float) -> tuple[ScenarioEvidence, int | None]:
    t0, checks, det_pid = time.monotonic(), {}, None
    det_root = ctx.tmp / "detached"
    det_root.mkdir(parents=True, exist_ok=True)
    det_disc = det_root / "runtime" / "supervisor_ipc.json"
    kw: dict[str, Any] = {
        "auto_start": False,
        "boot_log_path": det_root / "logs" / "supervisor_boot.log",
        "discovery_path": det_disc,
        "python_executable": Path(sys.executable),
        "prefer_windowless": False,
        "supervisor_script": DEFAULT_PROJECT_ROOT / "tools" / "muai_supervisor.py",
    }
    try:
        r1 = start_supervisor(det_root, **kw)
        det_pid = r1.pid
        if det_disc.is_file():
            tok = json.loads(det_disc.read_text(encoding="utf-8")).get("token", "")
            if isinstance(tok, str) and tok:
                ctx.secrets.append(tok)
        r2 = start_supervisor(det_root, **kw)
        checks["detached_start_ok"] = bool(
            r1.ok and r1.running and not r1.already_running and det_pid
        )
        checks["dedup_same_pid"] = bool(r2.ok and r2.already_running and r2.pid == det_pid)
    finally:
        sr = stop_supervisor(det_root, discovery_path=det_disc)
        checks.update(
            {
                "detached_stop_ok": bool(sr.ok and not sr.running),
                "detached_disc_cleared": not det_disc.exists(),
                "detached_pid_exited": not _pid_alive(det_pid),
                "detached_probe_stopped": not probe_supervisor(det_disc).running,
            }
        )

    st0 = sup.status()
    c0, client = st0.get("child_pid"), ctx.ipc()
    checks["persist_running"] = st0.get("state") == _RUN and isinstance(c0, int)
    checks["ipc_connected"] = _res(client.status()).get("child_pid") == c0

    bridge = str(DEFAULT_PROJECT_ROOT / "tools" / "muai_mcp_bridge.py")
    cmd = [sys.executable, bridge, *ctx.path_args()]
    mcp_in = f"{json.dumps(_MCP_INIT)}\n{json.dumps(_MCP_ST)}\n"
    proc = subprocess.run(cmd, input=mcp_in, text=True, capture_output=True, timeout=15.0)
    out = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
    sc = out[1].get("result", {}).get("structuredContent", {}) if len(out) >= 2 else {}
    checks["mcp_eof_ok"] = proc.returncode == 0 and sc.get("result", {}).get("child_pid") == c0
    with ctx.panel() as panel:
        pc, pb = _panel_req(panel, "GET", "/api/status")
        checks["panel_ok"] = pc == 200 and pb.get("result", {}).get("child_pid") == c0

    if soak > 0:
        time.sleep(soak)
    after = _res(client.status())
    c_after = after.get("child_pid")
    checks["soak_same_child_pid"] = _ok_run(after, st0.get("pid"), c0) and _pid_alive(c_after)
    pids = {"detached_pid": det_pid, "supervisor_pid": st0.get("pid"), "child_after": c_after}
    logs = _recent_logs(client, ctx.secrets, ctx.tmp)
    ev = ctx.ev(
        "detached_persistence_and_dedup",
        t0,
        checks,
        "防双开与常驻通过",
        pids,
        {"mcp_eof": proc.returncode},
        logs,
    )
    return ev, c_after if isinstance(c_after, int) else None


def _run_s2(ctx: _Ctx, pid: int | None, child: int | None) -> ScenarioEvidence:
    t0, ipc = time.monotonic(), ctx.ipc()
    ist, ihc, ilg = ipc.status(), ipc.health_check(), ipc.logs()
    ob, eb = io.StringIO(), io.StringIO()
    cc = run_cli(["status", *ctx.path_args(), "--json"], stdout=ob, stderr=eb)
    cd = json.loads(ob.getvalue()) if cc == 0 and ob.getvalue().strip() else {}
    bridge = MuaiMcpBridge(ctx.ipc())
    bridge.handle_message(_MCP_INIT)
    ms = bridge.handle_message(_MCP_ST) or {}
    mr = ms.get("result", {}).get("structuredContent", {}).get("result")
    with ctx.panel() as panel:
        pc, ps = _panel_req(panel, "GET", "/api/status")
        hc, ph = _panel_req(panel, "GET", "/api/health")
        lc, pl = _panel_req(panel, "GET", "/api/logs")
    blob = json.dumps({"hc": ihc.to_dict(), "logs": ilg.to_dict()}, ensure_ascii=False)
    p_ok = pc == 200 and hc == 200 and lc == 200 and ph.get("ok") is True and pl.get("ok") is True
    checks = {
        "ipc_consistent": _ok_run(_res(ist), pid, child),
        "ipc_health_ok": _res(ihc).get("config") == "ok",
        "cli_consistent": cc == 0
        and _ok_run(cd.get("result") if isinstance(cd, dict) else None, pid, child),
        "mcp_consistent": not ms.get("result", {}).get("isError", True) and _ok_run(mr, pid, child),
        "panel_consistent": p_ok and _ok_run(ps.get("result"), pid, child),
        "logs_redacted": all(t not in blob for t in ctx.secrets if t),
    }
    pids = {"supervisor_pid": pid, "child_pid": child}
    return ctx.ev(
        "client_reconnect_consistency",
        t0,
        checks,
        "四端重连一致",
        pids,
        {"muai_ctl": cc},
        _recent_logs(ipc, ctx.secrets, ctx.tmp),
    )


def _run_s3(ctx: _Ctx, old_pid: int | None) -> ScenarioEvidence:
    t0, client = time.monotonic(), ctx.ipc()
    orig = ctx.p_env.read_text(encoding="utf-8")
    bak = ctx.p_env.with_name(ctx.p_env.name + ".bak")
    upd = _res(client.config_update({"GEMINI_MODEL": "gemini-drill-v2"}))
    after = ctx.p_env.read_text(encoding="utf-8")
    rst = _res(client.restart())
    new_pid = rst.get("child_pid")
    b_url = client.config_update({"NAPCAT_WS_URL": "http://bad"})
    b_key = client.config_update({"UNKNOWN_DRILL_KEY": "1"})
    with ctx.panel() as panel:
        mc, mb = _panel_req(
            panel, "POST", "/api/config", {"values": {"GEMINI_API_KEY": SENSITIVE_MASK_PLACEHOLDER}}
        )
    cg = client.config_get()
    cj = json.dumps(cg.to_dict(), ensure_ascii=False)
    kept = (
        "# MUAI drill comment",
        "NAPCAT_WS_URL=ws://127.0.0.1:3001",
        "GEMINI_MODEL=gemini-drill-v2",
    )
    rst_ok = (
        rst.get("state") == _RUN
        and rst.get("pending_restart") is False
        and isinstance(new_pid, int)
    )
    mask_ok = (
        cg.ok
        and _FAKE_GEMINI_API_KEY not in cj
        and _FAKE_NAPCAT_TOKEN not in cj
        and SENSITIVE_MASK_PLACEHOLDER in cj
    )
    checks = {
        "pending_restart_set": upd.get("pending_restart") is True,
        "env_bak_matches": bak.is_file() and bak.read_text(encoding="utf-8") == orig,
        "comments_preserved": all(s in after for s in kept),
        "restart_new_pid": rst_ok and new_pid != old_pid,
        "old_child_exited": not _pid_alive(old_pid),
        "reject_bad_url": _err_is(b_url, IpcErrorCode.INVALID_CONFIG),
        "reject_unknown_key": _err_is(b_key, IpcErrorCode.INVALID_CONFIG),
        "reject_mask_panel": mc == 400 and mb.get("error", {}).get("code") == "invalid_config",
        "env_uncorrupted": ctx.p_env.read_text(encoding="utf-8") == after,
        "secrets_masked": mask_ok,
    }
    pids = {
        "old_child_pid": old_pid,
        "new_child_pid": new_pid if isinstance(new_pid, int) else None,
    }
    logs = (
        _sanitize(
            f"restart new_pid={new_pid}; invalid updates rejected", ctx.secrets, str(ctx.tmp)
        ),
    )
    return ctx.ev(
        "config_save_backup_restart_and_rollback",
        t0,
        checks,
        "配置保存重启与拦截通过",
        pids,
        logs=logs,
    )


def _run_s4(ctx: _Ctx, healthy: Path, crashing: Path) -> ScenarioEvidence:
    t0, checks = time.monotonic(), {}
    logs: tuple[str, ...] = ()
    c_root = ctx.tmp / "crash_recovery"
    c_root.mkdir(parents=True, exist_ok=True)
    c_env, c_disc = c_root / ".env", c_root / "runtime" / "supervisor_ipc.json"
    c_env.write_text("GEMINI_MODEL=gemini-helium\n", encoding="utf-8")

    orig_backoff = muai_supervisor.BACKOFF_SECONDS
    sup_c = Supervisor(c_root, [sys.executable, str(crashing)], c_env, c_disc, auto_restart=True)
    ctx.secrets.append(sup_c.token)
    muai_supervisor.BACKOFF_SECONDS = (0.02, 0.02, 0.02, 0.02, 0.02)
    try:
        sup_c.start_service()
        sup_c.start()
        end = time.monotonic() + 10.0
        while time.monotonic() < end and sup_c.status().get("state") != _FAIL:
            time.sleep(0.03)
        time.sleep(0.15)
        st = sup_c.status()
        checks["failed_at_limit"] = (st.get("state"), st.get("crash_count")) == (_FAIL, CRASH_LIMIT)
        client = MuaiIpcClient(project_root=c_root, discovery_path=c_disc)
        checks["child_crashed_err"] = _err_is(client.start(), IpcErrorCode.CHILD_CRASHED)
        logs = _recent_logs(client, ctx.secrets, ctx.tmp)
    finally:
        sup_c.close()
        muai_supervisor.BACKOFF_SECONDS = orig_backoff
    checks["failed_disc_removed"] = not c_disc.exists()

    rec_pid, rec_sup = None, None
    sup_ok = Supervisor(c_root, [sys.executable, str(healthy)], c_env, c_disc, auto_restart=True)
    ctx.secrets.append(sup_ok.token)
    try:
        sup_ok.start_service()
        sup_ok.start()
        rec = _res(MuaiIpcClient(project_root=c_root, discovery_path=c_disc).status())
        rec_pid, rec_sup = rec.get("child_pid"), rec.get("pid")
        checks["manual_recovery_ok"] = (
            rec.get("state") == _RUN and rec.get("crash_count") == 0 and isinstance(rec_pid, int)
        )
    finally:
        sup_ok.close()
    checks["zero_orphan_child"] = not _pid_alive(rec_pid)
    checks["recovered_disc_removed"] = not c_disc.exists()
    pids = {"recovered_supervisor_pid": rec_sup, "recovered_child_pid": rec_pid}
    return ctx.ev(
        "crash_limit_failed_and_manual_recovery",
        t0,
        checks,
        "崩溃上限与恢复通过",
        pids,
        {"crash_exit": 2},
        logs,
    )


def run_alpha_drill(soak_seconds: float = 1.0) -> DrillReport:
    """在完全隔离的临时目录中执行 Phase 5 全部 4 个离线演练场景。"""
    if not math.isfinite(soak_seconds) or soak_seconds < 0:
        raise ValueError("soak_seconds 必须是非负有限数字")
    t0 = time.monotonic()
    secrets = [_FAKE_GEMINI_API_KEY, _FAKE_NAPCAT_TOKEN]
    scenarios: list[ScenarioEvidence] = []

    with tempfile.TemporaryDirectory(prefix="muai_alpha_drill_") as raw_tmp:
        tmp = Path(raw_tmp)
        healthy, crashing = tmp / "fake_muai.py", tmp / "crash_muai.py"
        healthy.write_text(_HEALTHY, encoding="utf-8")
        crashing.write_text(_CRASH, encoding="utf-8")
        p_root = tmp / "persist"
        p_root.mkdir(parents=True, exist_ok=True)
        p_env = p_root / ".env"
        p_env.write_text(
            "# MUAI drill comment\nNAPCAT_WS_URL=ws://127.0.0.1:3001\n"
            f"NAPCAT_ACCESS_TOKEN={_FAKE_NAPCAT_TOKEN}\nGEMINI_MODEL=gemini-helium\n"
            f"GEMINI_API_KEY={_FAKE_GEMINI_API_KEY}\n",
            encoding="utf-8",
        )
        ctx = _Ctx(tmp, p_root, p_root / "runtime" / "supervisor_ipc.json", p_env, secrets)
        sup = Supervisor(p_root, [sys.executable, str(healthy)], p_env, ctx.p_disc, True)
        secrets.append(sup.token)
        try:
            sup.start_service()
            sup.start()
            s1, child = _run_s1(ctx, sup, soak_seconds)
            scenarios.extend((s1, _run_s2(ctx, os.getpid(), child), _run_s3(ctx, child)))
        finally:
            sup.close()
        scenarios.append(_run_s4(ctx, healthy, crashing))

    now = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    dur = time.monotonic() - t0
    sc_tuple = tuple(scenarios)
    prelim = DrillReport(all(s.ok for s in sc_tuple), soak_seconds, dur, now, True, sc_tuple)
    blob = f"{json.dumps(prelim.to_dict(), ensure_ascii=False)}\n{prelim.render_markdown()}"
    leaks = (*secrets, str(Path.home()), Path.home().as_posix())
    zero_leak = all(s not in blob for s in leaks if s)
    return DrillReport(prelim.ok and zero_leak, soak_seconds, dur, now, zero_leak, sc_tuple)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="muai_alpha_drill", description="MUAI Alpha Phase 5 演练")
    p.add_argument("--soak-seconds", type=float, default=1.0, help="连续运行时长（秒，>= 0）")
    p.add_argument("--output", type=Path, default=None, help="脱敏 Markdown 报告输出路径")
    p.add_argument("--json", dest="json_output", action="store_true", help="输出 JSON 摘要")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    if not math.isfinite(args.soak_seconds) or args.soak_seconds < 0:
        print("错误：--soak-seconds 必须是非负有限数字", file=sys.stderr)
        return 2
    report = run_alpha_drill(soak_seconds=args.soak_seconds)
    md = report.render_markdown()
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(md, encoding="utf-8", newline="\n")
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) if args.json_output else md)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
