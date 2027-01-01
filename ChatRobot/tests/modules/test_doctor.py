"""只读 doctor 核心模型、脱敏契约、退出码与单项检查矩阵单元测试。"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tools import doctor as doctor_cli

import tests  # noqa: F401
from core.config import Settings
from core.doctor import (
    DOCTOR_SCHEMA_VERSION,
    DoctorCheckResult,
    DoctorMode,
    DoctorReport,
    DoctorStatus,
    assert_no_sensitive_leaks,
    sanitize_error_category,
    sanitize_text,
)
from core.perception.manifest import PLUGIN_EMBEDDING, PLUGIN_OCR


def _make_offline_settings(root: Path, *, env_text: str) -> Settings:
    env_path = root / ".env"
    env_path.write_text(env_text, encoding="utf-8")
    runtime_dir = root / "runtime"
    logs_dir = root / "logs"
    instances_dir = root / "instances"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)
    (instances_dir / "mumu_main" / "backups").mkdir(parents=True, exist_ok=True)
    return Settings(
        env_path=env_path,
        runtime_dir=runtime_dir,
        logs_dir=logs_dir,
        instances_dir=instances_dir,
        personas_dir=root / "personas",
    )


class TestDoctorCoreModelAndDesensitization(unittest.TestCase):
    def test_report_json_schema_summary_and_exit_codes(self) -> None:
        ok_report = DoctorReport(
            mode=DoctorMode.OFFLINE,
            checks=(
                DoctorCheckResult("sqlite_schema", DoctorStatus.PASS),
                DoctorCheckResult(
                    "media_ffmpeg", DoctorStatus.WARN, "ffmpeg_missing", "install ffmpeg"
                ),
                DoctorCheckResult(
                    "bili_video", DoctorStatus.SKIPPED, "offline_mode", "pass --live"
                ),
            ),
        )
        self.assertEqual(ok_report.exit_code, 0)
        payload = json.loads(ok_report.to_json())
        self.assertEqual(payload["schema_version"], DOCTOR_SCHEMA_VERSION)
        self.assertEqual(payload["mode"], "offline")
        self.assertEqual(payload["summary"], {"pass": 1, "warn": 1, "fail": 0, "skipped": 1})
        self.assertEqual(len(payload["checks"]), 3)
        self.assertEqual(
            set(payload["checks"][0].keys()),
            {"name", "status", "error_category", "advice"},
        )
        assert_no_sensitive_leaks(ok_report.to_json())
        assert_no_sensitive_leaks(ok_report.format_text())

        fail_report = DoctorReport(
            mode=DoctorMode.LIVE,
            checks=(
                DoctorCheckResult(
                    "sqlite_schema", DoctorStatus.FAIL, "schema_version_too_new", "upgrade"
                ),
            ),
        )
        self.assertEqual(fail_report.exit_code, 1)

    def test_desensitization_strips_secrets_cookies_keys_ids_and_paths(self) -> None:
        raw = (
            "SESSDATA=secret_sess_999; bili_jct=secret_jct_888; refresh_token=tok_777; "
            "w_rid=deadbeef123456; Bearer my_secret_token_12345; AIzaSyFakeKeyValue123456789012; "
            r"D:\Desktop\secret\memory.db \\fileserver\share\creds.json /home/alice/runtime/bili.json "
            "qq:user:99887766\nline2"
        )
        cleaned = sanitize_text(raw, max_chars=500)
        self.assertNotIn("secret_sess_999", cleaned)
        self.assertNotIn("secret_jct_888", cleaned)
        self.assertNotIn("tok_777", cleaned)
        self.assertNotIn("deadbeef123456", cleaned)
        self.assertNotIn("my_secret_token_12345", cleaned)
        self.assertNotIn("AIzaSyFakeKeyValue123456789012", cleaned)
        self.assertNotIn(r"D:\Desktop\secret\memory.db", cleaned)
        self.assertNotIn(r"\\fileserver\share\creds.json", cleaned)
        self.assertNotIn("/home/alice/runtime/bili.json", cleaned)
        self.assertNotIn("qq:user:99887766", cleaned)
        self.assertNotIn("\n", cleaned)

        self.assertEqual(
            sanitize_error_category("HTTP 429 / SESSDATA=abc\n"),
            "http_429_sessdata_abc",
        )
        with self.assertRaises(ValueError):
            assert_no_sensitive_leaks("leaked SESSDATA=abc123")
        with self.assertRaises(ValueError):
            assert_no_sensitive_leaks(r"leaked C:\Users\alice\memory.db")
        with self.assertRaises(ValueError):
            assert_no_sensitive_leaks("leaked /home/alice/memory.db")
        with self.assertRaises(ValueError):
            assert_no_sensitive_leaks("plain output with secret_val", secrets=["secret_val"])


class TestDoctorCliAndMatrix(unittest.TestCase):
    def test_cli_argument_errors_return_exit_code_2(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            self.assertEqual(doctor_cli.main(["--unknown-flag"]), 2)
            self.assertEqual(doctor_cli.main(["--bvid", "not_a_bvid"]), 2)
            self.assertEqual(doctor_cli.main(["--qq-target", "invalid_target"]), 2)

    def test_missing_optional_deps_creds_bvid_and_qq_never_fake_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = _make_offline_settings(
                root,
                env_text=(
                    "GEMINI_API_KEY=dummy_valid_key_placeholder\n"
                    "ALLOWED_GROUPS=10001\n"
                    "NAPCAT_WS_URL=ws://127.0.0.1:3001\n"
                    "NAPCAT_ACCESS_TOKEN=local_tok\n"
                ),
            )

            async def _disconnected_qq(_cfg: Settings) -> DoctorCheckResult:
                return DoctorCheckResult(
                    "qq_live",
                    DoctorStatus.WARN,
                    "qq_ws_unreachable",
                    "ensure NapCat WebSocket server is running",
                )

            report = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(
                    live=True, bvid="", probe_send=True, qq_target="qq:user:1001"
                ),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=2 * 1024 * 1024 * 1024),
                    which_fn=lambda _name: None,
                    find_spec_fn=lambda name: None if name == "PIL" else object(),
                    qq_live_probe=_disconnected_qq,
                ),
            )
            by_name = {c.name: c for c in report.checks}
            self.assertEqual(by_name["bili_credentials"].status, DoctorStatus.WARN)
            self.assertEqual(by_name["bili_credentials"].error_category, "missing_credentials")
            self.assertEqual(by_name["bili_credentials_live"].status, DoctorStatus.SKIPPED)
            self.assertEqual(by_name["bili_video"].status, DoctorStatus.SKIPPED)
            self.assertEqual(by_name["bili_video"].error_category, "missing_bvid")
            self.assertEqual(by_name["qq_live"].status, DoctorStatus.WARN)
            self.assertEqual(by_name["qq_probe_send"].status, DoctorStatus.SKIPPED)
            self.assertEqual(by_name["qq_probe_send"].error_category, "probe_send_not_confirmed")
            self.assertEqual(by_name["media_ffmpeg"].status, DoctorStatus.WARN)
            self.assertEqual(by_name["media_ffmpeg"].error_category, "ffmpeg_missing")
            self.assertEqual(by_name["media_dependencies"].status, DoctorStatus.WARN)
            self.assertEqual(by_name["media_dependencies"].error_category, "pillow_missing")
            self.assertEqual(by_name["sqlite_schema"].status, DoctorStatus.WARN)
            self.assertEqual(by_name["sqlite_schema"].error_category, "database_missing")
            self.assertEqual(report.exit_code, 0)

    def test_sqlite_schema_too_new_and_disk_critical_produce_fail_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = _make_offline_settings(
                root,
                env_text="GEMINI_API_KEY=dummy_valid_key\nALLOWED_GROUPS=10001\n",
            )
            db_path = cfg.active_instance_dir / "memory.db"
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, name TEXT, applied_at INTEGER)"
                )
                conn.execute("INSERT INTO schema_version VALUES (99, 'future_v99', 1)")
                conn.commit()
            finally:
                conn.close()

            report = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg,
                    db_path=db_path,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=10 * 1024 * 1024),
                    which_fn=lambda _name: "/usr/bin/ffmpeg",
                    find_spec_fn=lambda _name: object(),
                ),
            )
            by_name = {c.name: c for c in report.checks}
            self.assertEqual(by_name["sqlite_schema"].status, DoctorStatus.FAIL)
            self.assertEqual(by_name["sqlite_schema"].error_category, "schema_version_too_new")
            self.assertEqual(by_name["disk"].status, DoctorStatus.FAIL)
            self.assertEqual(by_name["disk"].error_category, "disk_space_critical")
            self.assertEqual(report.exit_code, 1)

    def test_v8_pending_upgrade_and_orphaned_wal_do_not_create_shm(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = _make_offline_settings(
                root,
                env_text=(
                    "GEMINI_API_KEY=dummy_valid_key\n"
                    "ALLOWED_GROUPS=10001\n"
                    "NAPCAT_WS_URL=ws://127.0.0.1:3001\n"
                    "NAPCAT_ACCESS_TOKEN=\n"
                ),
            )
            db_path = cfg.active_instance_dir / "memory.db"
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, name TEXT, applied_at INTEGER)"
                )
                conn.execute("INSERT INTO schema_version VALUES (8, 'v8_baseline', 1)")
                conn.commit()
            finally:
                conn.close()
            # 模拟残留 -wal 且无 -shm
            wal_path = db_path.parent / "memory.db-wal"
            wal_path.write_bytes(b"")

            report = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg,
                    db_path=db_path,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=200 * 1024 * 1024),
                    which_fn=lambda _name: "/usr/bin/ffmpeg",
                    find_spec_fn=lambda _name: object(),
                ),
            )
            by_name = {c.name: c for c in report.checks}
            self.assertEqual(by_name["sqlite_schema"].status, DoctorStatus.WARN)
            self.assertEqual(by_name["sqlite_schema"].error_category, "schema_upgrade_pending")
            self.assertEqual(by_name["sqlite_wal"].status, DoctorStatus.WARN)
            self.assertEqual(by_name["sqlite_wal"].error_category, "wal_without_shm")
            self.assertFalse((db_path.parent / "memory.db-shm").exists())
            self.assertEqual(by_name["disk"].status, DoctorStatus.WARN)
            self.assertEqual(by_name["disk"].error_category, "disk_space_low")
            self.assertEqual(by_name["qq_config"].status, DoctorStatus.WARN)
            self.assertEqual(by_name["qq_config"].error_category, "qq_auth_token_missing")

    def test_invalid_budget_non_loopback_qq_and_bili_credential_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cred_path = root / "runtime" / "bili_credentials.json"
            cfg = _make_offline_settings(
                root,
                env_text=(
                    "GEMINI_API_KEY=dummy_valid_key\n"
                    "ALLOWED_GROUPS=10001\n"
                    "TOKEN_BUDGET_DAILY_LIMIT=100\n"
                    "TOKEN_BUDGET_OWNER_RESERVE=200\n"
                    "NAPCAT_WS_URL=ws://192.168.1.50:3001\n"
                    "NAPCAT_ACCESS_TOKEN=\n"
                    f"BILI_CREDENTIALS_PATH={cred_path}\n"
                ),
            )
            cred_path.write_text("{not-json", encoding="utf-8")

            report = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=2 * 1024 * 1024 * 1024),
                    which_fn=lambda _name: "/usr/bin/ffmpeg",
                    find_spec_fn=lambda _name: object(),
                ),
            )
            by_name = {c.name: c for c in report.checks}
            self.assertEqual(by_name["config"].status, DoctorStatus.FAIL)
            self.assertEqual(by_name["config"].error_category, "token_budget_invalid")
            self.assertEqual(by_name["qq_config"].status, DoctorStatus.FAIL)
            self.assertEqual(by_name["qq_config"].error_category, "qq_non_loopback_no_auth")
            self.assertEqual(by_name["bili_credentials"].status, DoctorStatus.FAIL)
            self.assertEqual(by_name["bili_credentials"].error_category, "credentials_invalid_json")
            self.assertEqual(report.exit_code, 1)

            # 凭证过期与缺少 refresh_token 均报告 WARN 且不泄露字段值
            cred_path.write_text(
                json.dumps(
                    {
                        "SESSDATA": "secret_s",
                        "bili_jct": "secret_j",
                        "DedeUserID": "123456",
                        "refresh_token": "",
                        "expires_at": 1000,
                    }
                ),
                encoding="utf-8",
            )
            expired_report = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg,
                    now_ts=2000,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=2 * 1024 * 1024 * 1024),
                    which_fn=lambda _name: "/usr/bin/ffmpeg",
                    find_spec_fn=lambda _name: object(),
                ),
            )
            expired_by_name = {c.name: c for c in expired_report.checks}
            self.assertEqual(expired_by_name["bili_credentials"].status, DoctorStatus.WARN)
            self.assertEqual(
                expired_by_name["bili_credentials"].error_category,
                "credentials_expired",
            )
            assert_no_sensitive_leaks(
                expired_report.to_json(),
                secrets=["secret_s", "secret_j", "123456"],
            )

    @staticmethod
    def _write_valid_plugin_manifest(
        models_dir: Path,
        plugin_id: str,
        *,
        dim: int | None = None,
        tamper_file: bool = False,
    ) -> None:
        plugin_dir = models_dir / plugin_id
        plugin_dir.mkdir(parents=True, exist_ok=True)
        payload = b"dummy-onnx-weights-bytes"
        weight_path = plugin_dir / "model.onnx"
        weight_path.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        manifest: dict[str, object] = {
            "schema_version": 1,
            "plugin_id": plugin_id,
            "model_version": f"{plugin_id}-v1-int8",
            "files": [
                {
                    "role": "model",
                    "path": "model.onnx",
                    "sha256": digest,
                    "size_bytes": len(payload),
                }
            ],
        }
        if dim is not None:
            manifest["dim"] = dim
        (plugin_dir / "meta.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if tamper_file:
            weight_path.write_bytes(b"TAMPERED-onnx-weights-XX")

    @staticmethod
    def _snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
        snap: dict[str, tuple[int, int]] = {}
        for item in sorted(root.rglob("*")):
            st = item.stat()
            snap[item.relative_to(root).as_posix()] = (st.st_mtime_ns, st.st_size)
        return snap

    def test_local_perception_18th_check_states_readonly_and_desensitized(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            models_dir = root / "runtime" / "models"
            base_env = (
                "GEMINI_API_KEY=dummy_valid_key\n"
                "ALLOWED_GROUPS=10001\n"
                "NAPCAT_WS_URL=ws://127.0.0.1:3001\n"
                "NAPCAT_ACCESS_TOKEN=local_tok\n"
                f"LOCAL_MODELS_DIR={models_dir}\n"
            )

            # 1. Default disabled -> SKIPPED (total 18 checks)
            cfg_off = _make_offline_settings(root, env_text=base_env)
            before_off = self._snapshot_tree(root)
            report_off = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg_off,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=2 * 1024 * 1024 * 1024),
                    which_fn=lambda _name: "/usr/bin/ffmpeg",
                    find_spec_fn=lambda _name: object(),
                ),
            )
            self.assertEqual(len(report_off.checks), 18)
            self.assertEqual(self._snapshot_tree(root), before_off)
            by_name_off = {c.name: c for c in report_off.checks}
            self.assertEqual(by_name_off["local_perception"].status, DoctorStatus.SKIPPED)
            self.assertEqual(
                by_name_off["local_perception"].error_category,
                "local_perception_disabled",
            )
            assert_no_sensitive_leaks(report_off.to_json(), secrets=[str(root)])

            # 2. Master enabled but both sub-switches disabled -> SKIPPED
            cfg_sub_off = _make_offline_settings(
                root,
                env_text=(
                    base_env
                    + "ENABLE_LOCAL_PERCEPTION=true\n"
                    + "ENABLE_LOCAL_EMBEDDING=false\n"
                    + "ENABLE_LOCAL_OCR=false\n"
                ),
            )
            report_sub_off = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg_sub_off,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=2 * 1024 * 1024 * 1024),
                    which_fn=lambda _name: "/usr/bin/ffmpeg",
                    find_spec_fn=lambda _name: object(),
                ),
            )
            by_name_sub_off = {c.name: c for c in report_sub_off.checks}
            self.assertEqual(by_name_sub_off["local_perception"].status, DoctorStatus.SKIPPED)
            self.assertEqual(
                by_name_sub_off["local_perception"].error_category,
                "local_perception_plugins_disabled",
            )

            # 3. Enabled with missing optional packages -> WARN (no ONNX import)
            cfg_on = _make_offline_settings(
                root,
                env_text=base_env + "ENABLE_LOCAL_PERCEPTION=true\n",
            )
            report_missing_deps = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg_on,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=2 * 1024 * 1024 * 1024),
                    which_fn=lambda _name: "/usr/bin/ffmpeg",
                    find_spec_fn=lambda name: None if name == "onnxruntime" else object(),
                ),
            )
            by_name_deps = {c.name: c for c in report_missing_deps.checks}
            self.assertEqual(by_name_deps["local_perception"].status, DoctorStatus.WARN)
            self.assertEqual(
                by_name_deps["local_perception"].error_category,
                "local_perception_deps_missing",
            )
            self.assertIn(".[local-perception]", by_name_deps["local_perception"].advice)
            assert_no_sensitive_leaks(report_missing_deps.to_json(), secrets=[str(root)])

            # 4. Enabled with deps present but missing models -> WARN (zero disk writes)
            before_missing = self._snapshot_tree(root)
            report_missing_manifest = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg_on,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=2 * 1024 * 1024 * 1024),
                    which_fn=lambda _name: "/usr/bin/ffmpeg",
                    find_spec_fn=lambda _name: object(),
                ),
            )
            self.assertEqual(self._snapshot_tree(root), before_missing)
            by_name_missing = {c.name: c for c in report_missing_manifest.checks}
            self.assertEqual(by_name_missing["local_perception"].status, DoctorStatus.WARN)
            self.assertEqual(
                by_name_missing["local_perception"].error_category,
                "local_perception_manifest_missing",
            )
            self.assertIn(
                "tools/dev_cli.py verify-models", by_name_missing["local_perception"].advice
            )
            assert_no_sensitive_leaks(report_missing_manifest.to_json(), secrets=[str(root)])

            # 5. Tampered manifest -> WARN (manifest_invalid)
            self._write_valid_plugin_manifest(
                models_dir, PLUGIN_EMBEDDING, dim=512, tamper_file=True
            )
            self._write_valid_plugin_manifest(models_dir, PLUGIN_OCR)
            before_tampered = self._snapshot_tree(root)
            report_tampered = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg_on,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=2 * 1024 * 1024 * 1024),
                    which_fn=lambda _name: "/usr/bin/ffmpeg",
                    find_spec_fn=lambda _name: object(),
                ),
            )
            self.assertEqual(self._snapshot_tree(root), before_tampered)
            by_name_tampered = {c.name: c for c in report_tampered.checks}
            self.assertEqual(by_name_tampered["local_perception"].status, DoctorStatus.WARN)
            self.assertEqual(
                by_name_tampered["local_perception"].error_category,
                "local_perception_manifest_invalid",
            )
            assert_no_sensitive_leaks(report_tampered.to_json(), secrets=[str(root)])

            # 6. Both manifests valid -> PASS (accepting Python 3.13+ `rapidocr` without legacy `rapidocr_onnxruntime`)
            self._write_valid_plugin_manifest(models_dir, PLUGIN_EMBEDDING, dim=512)
            before_pass = self._snapshot_tree(root)
            report_pass = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg_on,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=2 * 1024 * 1024 * 1024),
                    which_fn=lambda _name: "/usr/bin/ffmpeg",
                    find_spec_fn=lambda name: (
                        object() if name in {"onnxruntime", "tokenizers", "rapidocr"} else None
                    ),
                ),
            )
            self.assertEqual(self._snapshot_tree(root), before_pass)
            by_name_pass = {c.name: c for c in report_pass.checks}
            self.assertEqual(by_name_pass["local_perception"].status, DoctorStatus.PASS)
            self.assertEqual(report_pass.exit_code, 0)
            assert_no_sensitive_leaks(report_pass.to_json(), secrets=[str(root)])
            assert_no_sensitive_leaks(report_pass.format_text(), secrets=[str(root)])

            # 6b. Legacy `rapidocr_onnxruntime` alone is no longer accepted
            report_legacy_only = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg_on,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=2 * 1024 * 1024 * 1024),
                    which_fn=lambda _name: "/usr/bin/ffmpeg",
                    find_spec_fn=lambda name: (
                        object()
                        if name in {"onnxruntime", "tokenizers", "rapidocr_onnxruntime"}
                        else None
                    ),
                ),
            )
            by_name_legacy = {c.name: c for c in report_legacy_only.checks}
            self.assertEqual(by_name_legacy["local_perception"].status, DoctorStatus.WARN)
            self.assertEqual(
                by_name_legacy["local_perception"].error_category,
                "local_perception_deps_missing",
            )

    def test_v10_schema_check_passes_and_detects_missing_affect_flavors_column_readonly(
        self,
    ) -> None:
        from core.memory.migrations import LATEST_SCHEMA_VERSION, apply_migrations

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            cfg = _make_offline_settings(
                root,
                env_text=(
                    "GEMINI_API_KEY=dummy_valid_key\n"
                    "ALLOWED_GROUPS=10001\n"
                    "NAPCAT_WS_URL=ws://127.0.0.1:3001\n"
                    "NAPCAT_ACCESS_TOKEN=local_tok\n"
                ),
            )
            db_path = cfg.active_instance_dir / "memory.db"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path))
            try:
                self.assertEqual(apply_migrations(conn), LATEST_SCHEMA_VERSION)
            finally:
                conn.close()

            before_snap = self._snapshot_tree(root)
            report_ok = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg,
                    db_path=db_path,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=2 * 1024 * 1024 * 1024),
                    which_fn=lambda _name: "/usr/bin/ffmpeg",
                    find_spec_fn=lambda _name: object(),
                ),
            )
            self.assertEqual(self._snapshot_tree(root), before_snap)
            by_name_ok = {c.name: c for c in report_ok.checks}
            self.assertEqual(by_name_ok["sqlite_schema"].status, DoctorStatus.PASS)

            # 模拟伪造 v10 版本号但缺失 affect_flavors_json 列 -> FAIL (schema_columns_incomplete)
            broken_db = root / "broken_v10.db"
            conn_broken = sqlite3.connect(str(broken_db))
            try:
                conn_broken.execute(
                    "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, name TEXT, applied_at INTEGER)"
                )
                conn_broken.execute(
                    "INSERT INTO schema_version VALUES (?, 'fake_v10', 1)",
                    (LATEST_SCHEMA_VERSION,),
                )
                conn_broken.execute("CREATE TABLE global_state (id INTEGER PRIMARY KEY)")
                conn_broken.execute(
                    "CREATE TABLE scope_runtime_state (session_id TEXT PRIMARY KEY, breaker_open_until_ts INTEGER DEFAULT 0)"
                )
                conn_broken.execute("CREATE TABLE token_budget_daily (local_date TEXT PRIMARY KEY)")
                conn_broken.execute("CREATE TABLE token_budget_claims (claim_id TEXT PRIMARY KEY)")
                conn_broken.execute(
                    "CREATE TABLE scheduler_runtime_state (state_key TEXT PRIMARY KEY)"
                )
                conn_broken.commit()
            finally:
                conn_broken.close()

            report_broken = doctor_cli.run_doctor(
                doctor_cli.DoctorOptions(),
                env=doctor_cli.DoctorEnvironment(
                    settings=cfg,
                    db_path=broken_db,
                    disk_usage_fn=lambda _p: SimpleNamespace(free=2 * 1024 * 1024 * 1024),
                    which_fn=lambda _name: "/usr/bin/ffmpeg",
                    find_spec_fn=lambda _name: object(),
                ),
            )
            by_name_broken = {c.name: c for c in report_broken.checks}
            self.assertEqual(by_name_broken["sqlite_schema"].status, DoctorStatus.FAIL)
            self.assertEqual(
                by_name_broken["sqlite_schema"].error_category,
                "schema_columns_incomplete",
            )


if __name__ == "__main__":
    unittest.main()
