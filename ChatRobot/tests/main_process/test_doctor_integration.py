"""tools/doctor.py 端到端集成测试：零写入/mtime 不变性、WAL 场景与 MockTransport --live 分类。"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx
from tools import doctor as doctor_cli

import tests  # noqa: F401
from core.config import Settings
from core.doctor import DoctorCheckResult, DoctorStatus, assert_no_sensitive_leaks
from core.memory import MemoryStore
from core.memory.runtime_state_store import ScopeRuntimeState


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    for item in sorted(root.rglob("*")):
        st = item.stat()
        snap[item.relative_to(root).as_posix()] = (st.st_mtime_ns, st.st_size)
    return snap


def _build_temp_v9_workspace(root: Path) -> tuple[Settings, Path, Path]:
    runtime_dir = root / "runtime"
    logs_dir = root / "logs"
    instances_dir = root / "instances"
    instance_dir = instances_dir / "mumu_main"
    backups_dir = instance_dir / "backups"
    for d in (runtime_dir, logs_dir, instance_dir, backups_dir):
        d.mkdir(parents=True, exist_ok=True)

    db_path = instance_dir / "memory.db"
    store = MemoryStore(db_path)
    store.close()

    cred_path = runtime_dir / "bili_credentials.json"
    cred_path.write_text(
        json.dumps(
            {
                "SESSDATA": "top_secret_sessdata_value",
                "bili_jct": "top_secret_csrf_value",
                "DedeUserID": "9988776655",
                "refresh_token": "top_secret_refresh_token",
                "buvid3": "top_secret_buvid3",
                "updated_at": 1700000000,
                "expires_at": 2000000000,
            }
        ),
        encoding="utf-8",
    )

    env_path = root / ".env"
    env_path.write_text(
        "\n".join(
            [
                "GEMINI_API_KEY=AIzaSySuperSecretIntegrationKey1234567890",
                "ALLOWED_GROUPS=123456789",
                "NAPCAT_WS_URL=ws://127.0.0.1:3001",
                "NAPCAT_ACCESS_TOKEN=super_secret_napcat_token_999",
                f"BILI_CREDENTIALS_PATH={cred_path}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    cfg = Settings(
        env_path=env_path,
        runtime_dir=runtime_dir,
        logs_dir=logs_dir,
        instances_dir=instances_dir,
        personas_dir=root / "personas",
    )
    return cfg, db_path, cred_path


class TestDoctorIntegration(unittest.TestCase):
    def test_offline_doctor_writes_nothing_and_preserves_db_wal_log_cache_mtimes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            cfg, db_path, _cred_path = _build_temp_v9_workspace(root)
            before = _snapshot_tree(root)

            stdout_buf = io.StringIO()
            with contextlib.redirect_stdout(stdout_buf):
                code = doctor_cli.main(
                    ["--json"],
                    env=doctor_cli.DoctorEnvironment(
                        settings=cfg,
                        db_path=db_path,
                        now_ts=1750000000,
                        disk_usage_fn=lambda _p: SimpleNamespace(free=4 * 1024 * 1024 * 1024),
                        which_fn=lambda _name: "/usr/bin/ffmpeg",
                        find_spec_fn=lambda _name: object(),
                    ),
                )

            after = _snapshot_tree(root)
            self.assertEqual(code, 0)
            self.assertEqual(before, after)
            self.assertFalse((db_path.parent / "memory.db-wal").exists())
            self.assertFalse((db_path.parent / "memory.db-shm").exists())
            self.assertFalse((cfg.logs_dir / "bot.log").exists())

            raw_output = stdout_buf.getvalue()
            assert_no_sensitive_leaks(
                raw_output,
                secrets=[
                    "top_secret_sessdata_value",
                    "top_secret_csrf_value",
                    "top_secret_refresh_token",
                    "top_secret_buvid3",
                    "9988776655",
                    "AIzaSySuperSecretIntegrationKey1234567890",
                    "super_secret_napcat_token_999",
                    str(root),
                ],
            )
            payload = json.loads(raw_output)
            self.assertEqual(payload["schema_version"], 1)
            self.assertEqual(payload["mode"], "offline")
            by_name = {item["name"]: item for item in payload["checks"]}
            self.assertEqual(by_name["config"]["status"], "PASS")
            self.assertEqual(by_name["paths"]["status"], "PASS")
            self.assertEqual(by_name["sqlite_schema"]["status"], "PASS")
            self.assertEqual(by_name["sqlite_wal"]["status"], "PASS")
            self.assertEqual(by_name["risk_state"]["status"], "PASS")
            self.assertEqual(by_name["publish_gate"]["status"], "PASS")
            self.assertEqual(by_name["capabilities"]["status"], "PASS")
            self.assertEqual(by_name["bili_credentials"]["status"], "PASS")
            self.assertEqual(by_name["qq_live"]["status"], "SKIPPED")
            self.assertEqual(by_name["qq_probe_send"]["status"], "SKIPPED")
            self.assertEqual(by_name["bili_credentials_live"]["status"], "SKIPPED")
            self.assertEqual(by_name["bili_video"]["status"], "SKIPPED")

    def test_offline_doctor_reads_active_wal_breaker_without_touching_mtimes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            cfg, db_path, _cred_path = _build_temp_v9_workspace(root)

            # 保持一个活跃 WAL 连接并写入未过期的熔断记录
            live_store = MemoryStore(db_path)
            try:
                live_store.runtime_state.save_state(
                    ScopeRuntimeState(
                        session_id="bilibili:feed:risk_global",
                        breaker_open_until_ts=1750003600,
                        consecutive_failures=3,
                        last_trip_reason="http_412",
                    )
                )
                self.assertTrue((db_path.parent / "memory.db-wal").exists())
                self.assertTrue((db_path.parent / "memory.db-shm").exists())
                before = _snapshot_tree(root)

                report = doctor_cli.run_doctor(
                    doctor_cli.DoctorOptions(),
                    env=doctor_cli.DoctorEnvironment(
                        settings=cfg,
                        db_path=db_path,
                        now_ts=1750000000,
                        disk_usage_fn=lambda _p: SimpleNamespace(free=4 * 1024 * 1024 * 1024),
                        which_fn=lambda _name: "/usr/bin/ffmpeg",
                        find_spec_fn=lambda _name: object(),
                    ),
                )
                after = _snapshot_tree(root)
            finally:
                live_store.close()

            self.assertEqual(before, after)
            by_name = {c.name: c for c in report.checks}
            self.assertEqual(by_name["sqlite_schema"].status, DoctorStatus.PASS)
            self.assertEqual(by_name["sqlite_wal"].status, DoctorStatus.PASS)
            self.assertEqual(by_name["risk_state"].status, DoctorStatus.WARN)
            self.assertEqual(by_name["risk_state"].error_category, "circuit_breaker_open")
            assert_no_sensitive_leaks(report.to_json(), secrets=["bilibili:feed:risk_global"])

    def test_live_mode_with_mock_transport_and_probe_send_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            cfg, db_path, cred_path = _build_temp_v9_workspace(root)
            cred_before = cred_path.read_text(encoding="utf-8")

            def _handler(request: httpx.Request) -> httpx.Response:
                url = str(request.url)
                if "/x/passport-login/web/cookie/info" in url:
                    return httpx.Response(200, json={"code": 0, "data": {"refresh": False}})
                if "/x/web-interface/nav" in url:
                    return httpx.Response(
                        200,
                        json={
                            "code": 0,
                            "data": {
                                "wbi_img": {
                                    "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                                    "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                                }
                            },
                        },
                    )
                if "/x/web-interface/view" in url:
                    return httpx.Response(
                        200,
                        json={
                            "code": 0,
                            "data": {
                                "bvid": "BV1xx411c7mD",
                                "aid": 12345,
                                "cid": 67890,
                                "title": "PrivateSensitiveVideoTitleXYZ",
                                "owner": {"name": "PrivateAuthorNickname"},
                                "desc": "desc",
                                "duration": 120,
                            },
                        },
                    )
                if "/x/player/wbi/v2" in url:
                    return httpx.Response(
                        200,
                        json={"code": 0, "data": {"subtitle": {"subtitles": []}}},
                    )
                if "/x/v2/reply/main" in url:
                    return httpx.Response(
                        200,
                        json={
                            "code": 0,
                            "data": {
                                "replies": [
                                    {
                                        "rpid": 1,
                                        "like": 10,
                                        "member": {"uname": "CommenterNick"},
                                        "content": {"message": "SensitiveCommentBodyABC"},
                                    }
                                ]
                            },
                        },
                    )
                return httpx.Response(404, json={"code": -404})

            probe_calls: list[str] = []

            async def _qq_live(_cfg: Settings) -> DoctorCheckResult:
                return DoctorCheckResult("qq_live", DoctorStatus.PASS)

            async def _qq_send(_cfg: Settings, target: str) -> DoctorCheckResult:
                probe_calls.append(target)
                return DoctorCheckResult("qq_probe_send", DoctorStatus.PASS)

            stdout_buf = io.StringIO()
            with contextlib.redirect_stdout(stdout_buf):
                code = doctor_cli.main(
                    [
                        "--json",
                        "--live",
                        "--bvid",
                        "BV1xx411c7mD",
                        "--probe-send",
                        "--qq-target",
                        "qq:private:555666777",
                        "--confirm-send",
                    ],
                    env=doctor_cli.DoctorEnvironment(
                        settings=cfg,
                        db_path=db_path,
                        now_ts=1750000000,
                        disk_usage_fn=lambda _p: SimpleNamespace(free=4 * 1024 * 1024 * 1024),
                        which_fn=lambda _name: "/usr/bin/ffmpeg",
                        find_spec_fn=lambda _name: object(),
                        http_transport=httpx.MockTransport(_handler),
                        qq_live_probe=_qq_live,
                        qq_send_probe=_qq_send,
                    ),
                )

            self.assertEqual(code, 0)
            self.assertEqual(probe_calls, ["qq:private:555666777"])
            self.assertEqual(cred_path.read_text(encoding="utf-8"), cred_before)

            raw_output = stdout_buf.getvalue()
            assert_no_sensitive_leaks(
                raw_output,
                secrets=[
                    "PrivateSensitiveVideoTitleXYZ",
                    "PrivateAuthorNickname",
                    "CommenterNick",
                    "SensitiveCommentBodyABC",
                    "555666777",
                    "7cd084941338484aae1ad9425b84077c",
                    "4932caff0ff746eab6f01bf08b70ac45",
                    "top_secret_sessdata_value",
                ],
            )
            payload = json.loads(raw_output)
            self.assertEqual(payload["mode"], "live")
            by_name = {item["name"]: item for item in payload["checks"]}
            self.assertEqual(by_name["qq_live"]["status"], "PASS")
            self.assertEqual(by_name["qq_probe_send"]["status"], "PASS")
            self.assertEqual(by_name["bili_credentials_live"]["status"], "PASS")
            self.assertEqual(by_name["bili_video"]["status"], "PASS")

    def test_live_mode_classifies_bili_429_and_412_without_mutating_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            cfg, db_path, cred_path = _build_temp_v9_workspace(root)
            cred_before = cred_path.read_text(encoding="utf-8")

            def _rate_limited_handler(request: httpx.Request) -> httpx.Response:
                url = str(request.url)
                if "/x/passport-login/web/cookie/info" in url:
                    return httpx.Response(429, headers={"Retry-After": "120"}, text="rate limited")
                if "/x/web-interface/view" in url:
                    return httpx.Response(412, text="risk blocked")
                return httpx.Response(200, json={"code": 0, "data": {}})

            async def _qq_live(_cfg: Settings) -> DoctorCheckResult:
                return DoctorCheckResult("qq_live", DoctorStatus.PASS)

            report = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(live=True, bvid="BV1xx411c7mD"),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg,
                    db_path=db_path,
                    now_ts=1750000000,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=4 * 1024 * 1024 * 1024),
                    which_fn=lambda _name: "/usr/bin/ffmpeg",
                    find_spec_fn=lambda _name: object(),
                    http_transport=httpx.MockTransport(_rate_limited_handler),
                    qq_live_probe=_qq_live,
                ),
            )
            by_name = {c.name: c for c in report.checks}
            self.assertEqual(by_name["bili_credentials_live"].status, DoctorStatus.WARN)
            self.assertEqual(by_name["bili_credentials_live"].error_category, "http_429_rate_limit")
            self.assertEqual(by_name["bili_video"].status, DoctorStatus.WARN)
            self.assertEqual(by_name["bili_video"].error_category, "http_412_risk")
            self.assertEqual(cred_path.read_text(encoding="utf-8"), cred_before)
            self.assertEqual(report.exit_code, 0)

    def test_corrupt_sqlite_file_fails_cleanly_without_creating_wal(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            cfg, db_path, _cred_path = _build_temp_v9_workspace(root)
            db_path.write_bytes(b"not a valid sqlite database payload")
            before = _snapshot_tree(root)

            report = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg,
                    db_path=db_path,
                    now_ts=1750000000,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=4 * 1024 * 1024 * 1024),
                    which_fn=lambda _name: "/usr/bin/ffmpeg",
                    find_spec_fn=lambda _name: object(),
                ),
            )
            after = _snapshot_tree(root)
            self.assertEqual(before, after)
            by_name = {c.name: c for c in report.checks}
            self.assertEqual(by_name["sqlite_schema"].status, DoctorStatus.FAIL)
            self.assertEqual(
                by_name["sqlite_schema"].error_category,
                "sqlite_corrupt_or_unreadable",
            )
            self.assertEqual(report.exit_code, 1)

    def test_live_invalid_cookie_fails_and_probe_send_requires_all_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            cfg, db_path, _cred_path = _build_temp_v9_workspace(root)

            def _invalid_cookie_handler(request: httpx.Request) -> httpx.Response:
                url = str(request.url)
                if "/x/passport-login/web/cookie/info" in url:
                    return httpx.Response(200, json={"code": -101, "message": "not logged in"})
                return httpx.Response(200, json={"code": 0, "data": {}})

            probe_called = False

            async def _qq_live(_cfg: Settings) -> DoctorCheckResult:
                return DoctorCheckResult("qq_live", DoctorStatus.PASS)

            async def _qq_send(_cfg: Settings, _target: str) -> DoctorCheckResult:
                nonlocal probe_called
                probe_called = True
                return DoctorCheckResult("qq_probe_send", DoctorStatus.PASS)

            # 缺 --confirm-send 时探针发送必须保持 SKIPPED 且绝不触发发送
            report = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(
                    live=True,
                    probe_send=True,
                    qq_target="qq:private:12345",
                    confirm_send=False,
                ),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg,
                    db_path=db_path,
                    now_ts=1750000000,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=4 * 1024 * 1024 * 1024),
                    which_fn=lambda _name: "/usr/bin/ffmpeg",
                    find_spec_fn=lambda _name: object(),
                    http_transport=httpx.MockTransport(_invalid_cookie_handler),
                    qq_live_probe=_qq_live,
                    qq_send_probe=_qq_send,
                ),
            )
            self.assertFalse(probe_called)
            by_name = {c.name: c for c in report.checks}
            self.assertEqual(by_name["bili_credentials_live"].status, DoctorStatus.FAIL)
            self.assertEqual(by_name["bili_credentials_live"].error_category, "cookie_invalid")
            self.assertEqual(by_name["qq_probe_send"].status, DoctorStatus.SKIPPED)
            self.assertEqual(by_name["qq_probe_send"].error_category, "probe_send_not_confirmed")
            self.assertEqual(report.exit_code, 1)


if __name__ == "__main__":
    unittest.main()
