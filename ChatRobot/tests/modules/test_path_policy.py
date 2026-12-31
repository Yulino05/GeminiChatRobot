"""跨平台路径策略、日志/备份路径构造与纯只读权限元数据单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath

import tests  # noqa: F401
from core.config import Settings
from core.path_policy import (
    PathStyle,
    build_migration_backup_path,
    build_pure_migration_backup_path,
    classify_pure_path,
    derive_pure_backup_location,
    format_backup_timestamp,
    inspect_path_readonly,
    is_cross_platform_absolute,
    join_pure_path,
    normalize_path,
    parse_pure_path,
    resolve_backup_dir,
    resolve_log_file_paths,
)


class TestPureCrossPlatformPaths(unittest.TestCase):
    def test_windows_drive_path_semantics(self) -> None:
        raw = r"D:\muai\instances\mumu_main\memory.db"
        self.assertEqual(classify_pure_path(raw), PathStyle.WINDOWS_DRIVE)
        self.assertTrue(is_cross_platform_absolute(raw))
        self.assertTrue(is_cross_platform_absolute("C:/muai/logs"))
        self.assertFalse(is_cross_platform_absolute("C:relative/file.db"))

        parsed = parse_pure_path(raw)
        self.assertIsInstance(parsed, PureWindowsPath)
        backup_dir, stem = derive_pure_backup_location(raw)
        self.assertEqual(backup_dir, PureWindowsPath(r"D:\muai\instances\mumu_main\backups"))
        self.assertEqual(stem, "memory")

        backup_file = build_pure_migration_backup_path(
            backup_dir,
            stem,
            8,
            9,
            timestamp="20261231T010203_000456Z",
        )
        self.assertEqual(
            backup_file,
            PureWindowsPath(
                r"D:\muai\instances\mumu_main\backups\memory_20261231T010203_000456Z_from_v8_to_v9.db"
            ),
        )

    def test_windows_unc_path_semantics(self) -> None:
        raw = r"\\fileserver\muai_share\instances\mumu_main\memory.db"
        self.assertEqual(classify_pure_path(raw), PathStyle.WINDOWS_UNC)
        self.assertTrue(is_cross_platform_absolute(raw))

        parsed = parse_pure_path(raw)
        self.assertIsInstance(parsed, PureWindowsPath)
        self.assertEqual(parsed.drive, r"\\fileserver\muai_share")

        backup_dir, stem = derive_pure_backup_location(raw)
        self.assertEqual(
            backup_dir,
            PureWindowsPath(r"\\fileserver\muai_share\instances\mumu_main\backups"),
        )
        self.assertEqual(stem, "memory")

        joined = join_pure_path(backup_dir, "sub")
        self.assertEqual(
            joined,
            PureWindowsPath(r"\\fileserver\muai_share\instances\mumu_main\backups\sub"),
        )

    def test_linux_posix_absolute_path_semantics(self) -> None:
        raw = "/srv/muai/instances/mumu_main/memory.db"
        self.assertEqual(classify_pure_path(raw), PathStyle.POSIX)
        self.assertTrue(is_cross_platform_absolute(raw))

        parsed = parse_pure_path(raw)
        self.assertIsInstance(parsed, PurePosixPath)

        backup_dir, stem = derive_pure_backup_location(raw)
        self.assertEqual(backup_dir, PurePosixPath("/srv/muai/instances/mumu_main/backups"))
        self.assertEqual(stem, "memory")

        backup_file = build_pure_migration_backup_path(
            backup_dir,
            stem,
            8,
            9,
            timestamp="20261231T010203_000456Z",
            seq=2,
        )
        self.assertEqual(
            backup_file,
            PurePosixPath(
                "/srv/muai/instances/mumu_main/backups/memory_20261231T010203_000456Z_02_from_v8_to_v9.db"
            ),
        )

    def test_relative_path_classification_and_validation(self) -> None:
        self.assertEqual(classify_pure_path("runtime/bili_credentials.json"), PathStyle.RELATIVE)
        self.assertFalse(is_cross_platform_absolute("runtime/bili_credentials.json"))
        with self.assertRaises(ValueError):
            classify_pure_path("   ")
        with self.assertRaises(ValueError):
            build_pure_migration_backup_path(
                PurePosixPath("/srv/backups"),
                "../escape",
                8,
                9,
                timestamp="20261231T010203_000456Z",
            )


class TestRuntimePathPolicy(unittest.TestCase):
    def test_normalize_path_and_log_and_backup_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            rel = normalize_path("sub/../runtime/bili_credentials.json", base_dir=root)
            self.assertEqual(
                rel, (root / "runtime" / "bili_credentials.json").resolve(strict=False)
            )
            self.assertTrue(rel.is_absolute())

            logs = resolve_log_file_paths("logs", base_dir=root)
            self.assertEqual(logs.logs_dir, (root / "logs").resolve(strict=False))
            self.assertEqual(logs.bot_log, logs.logs_dir / "bot.log")
            self.assertEqual(logs.error_log, logs.logs_dir / "error.log")
            self.assertEqual(logs.http_log, logs.logs_dir / "http.log")

            db_path = root / "instances" / "demo" / "memory.db"
            backup_dir, stem = resolve_backup_dir(db_path)
            self.assertEqual(backup_dir, (db_path.parent / "backups").resolve(strict=False))
            self.assertEqual(stem, "memory")

            custom_dir, custom_stem = resolve_backup_dir(
                db_path,
                backup_dir="custom_backups",
                base_dir=root,
            )
            self.assertEqual(custom_dir, (root / "custom_backups").resolve(strict=False))
            self.assertEqual(custom_stem, "memory")

            ts = format_backup_timestamp(datetime(2026, 12, 31, 1, 2, 3, 456, tzinfo=UTC))
            self.assertEqual(ts, "20261231T010203_000456Z")
            backup_file = build_migration_backup_path(backup_dir, stem, 8, 9, timestamp=ts)
            self.assertEqual(
                backup_file,
                backup_dir / "memory_20261231T010203_000456Z_from_v8_to_v9.db",
            )
            self.assertFalse(backup_dir.exists())
            self.assertFalse(logs.logs_dir.exists())

    def test_inspect_path_readonly_creates_zero_files_or_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            existing_file = root / "sample.txt"
            existing_file.write_text("ok", encoding="utf-8")
            missing_nested = root / "never_created" / "child" / "backups"

            before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
            file_snap = inspect_path_readonly(existing_file)
            dir_snap = inspect_path_readonly(root)
            missing_snap = inspect_path_readonly(missing_nested)
            after = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))

            self.assertEqual(before, after)
            self.assertFalse((root / "never_created").exists())
            self.assertTrue(file_snap.exists and file_snap.is_file and not file_snap.is_dir)
            self.assertTrue(file_snap.readable and file_snap.is_absolute)
            self.assertTrue(dir_snap.exists and dir_snap.is_dir and dir_snap.writable)
            self.assertFalse(missing_snap.exists)
            self.assertFalse(missing_snap.parent_exists)
            self.assertTrue(missing_snap.nearest_existing_writable)

    def test_config_normalizes_relative_bili_credentials_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = Path(tmpdir) / ".env"
            env.write_text(
                "BILI_CREDENTIALS_PATH=runtime/../runtime/custom_bili_creds.json\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env)
            self.assertTrue(cfg.bili_credentials_path.is_absolute())
            self.assertEqual(cfg.bili_credentials_path.name, "custom_bili_creds.json")
            self.assertNotIn("..", cfg.bili_credentials_path.parts)


if __name__ == "__main__":
    unittest.main()
