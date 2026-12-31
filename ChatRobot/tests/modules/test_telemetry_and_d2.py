"""默认关闭的脱敏运行遥测（TelemetryWriter）离线单元测试。"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import tests  # noqa: F401
from core.protocol import (
    AdapterCapabilities,
    SessionScope,
    derive_channel_profile,
)
from core.reply_pipeline import ReplyPipeline
from core.simulation import GlobalAttentionTracker
from core.telemetry import (
    TELEMETRY_ALLOWED_KEYS,
    TelemetryRecord,
    TelemetryWriter,
)


class TestTelemetryWriter(unittest.IsolatedAsyncioTestCase):
    def test_default_disabled_creates_zero_directories_and_zero_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            telemetry_dir = root / "runtime" / "telemetry"

            writer = TelemetryWriter(telemetry_dir)
            self.assertFalse(writer.enabled)

            res = writer.record(
                session_id="qq:group:100001",
                interaction_mode="realtime_group",
                activity_mode="活跃",
                mood_fast=1.5,
                mood_slow=62.0,
                attention_load=0.3,
                provocation_score=0.0,
                replied=True,
                now_ts=1_780_000_000,
            )
            writer.update_config(enabled=False, ttl_days=7)

            self.assertIsNone(res)
            self.assertFalse(telemetry_dir.exists())
            self.assertFalse((telemetry_dir / ".salt").exists())
            self.assertFalse((root / "runtime").exists())

    def test_telemetry_schema_lazy_salt_persistence_ttl_cleanup_and_silent_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            telemetry_dir = root / "telemetry"

            # 1) 启用但尚未写入前：不提前创建目录或 .salt
            writer1 = TelemetryWriter(telemetry_dir, enabled=True, ttl_days=14)
            self.assertFalse(telemetry_dir.exists())

            day_ts = int(datetime(2026, 12, 28, 10, 0, tzinfo=UTC).timestamp())
            rec1 = writer1.record(
                session_id="qq:group:100001",
                interaction_mode="realtime_group",
                activity_mode="活跃",
                mood_fast=2.34567,
                mood_slow=61.2,
                attention_load=0.35,
                provocation_score=0.0,
                replied=True,
                now_ts=day_ts,
            )
            self.assertIsInstance(rec1, TelemetryRecord)
            assert rec1 is not None
            salt_file = telemetry_dir / ".salt"
            self.assertTrue(salt_file.is_file())
            persisted_salt = salt_file.read_text(encoding="utf-8").strip()
            self.assertEqual(len(persisted_salt), 64)

            expected_hash = hashlib.sha256(
                f"{persisted_salt}:qq:group:100001".encode()
            ).hexdigest()[:16]
            self.assertEqual(rec1.scope_hash, expected_hash)

            # 2) 模拟跨重启新建实例：自动复用已有 .salt，同 session_id 的 scope_hash 保持一致
            writer2 = TelemetryWriter(telemetry_dir, enabled=True, ttl_days=5)
            stale_shard = telemetry_dir / "telemetry_2026-12-20.jsonl"
            kept_shard = telemetry_dir / "telemetry_2026-12-25.jsonl"
            stale_shard.write_text('{"ts":1}\n', encoding="utf-8")
            kept_shard.write_text('{"ts":2}\n', encoding="utf-8")

            rec2 = writer2.record(
                session_id="qq:group:100001",
                interaction_mode="realtime_group",
                activity_mode="摸鱼",
                mood_fast=-1.2,
                mood_slow=58.0,
                attention_load=0.1,
                provocation_score=0.0,
                replied=False,
                now_ts=day_ts + 60,
            )
            assert rec2 is not None
            self.assertEqual(rec2.scope_hash, expected_hash)

            # 超出 5 天 TTL 的 12-20 分片被自动清理，5 天内的 12-25 与当日 12-28 保留
            self.assertFalse(stale_shard.exists())
            self.assertTrue(kept_shard.exists())

            today_shard = telemetry_dir / "telemetry_2026-12-28.jsonl"
            lines = [
                json.loads(line) for line in today_shard.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(lines), 2)
            for item in lines:
                self.assertEqual(set(item.keys()), TELEMETRY_ALLOWED_KEYS)

            # 3) 注入固定 salt 时确定性计算 scope_hash
            injected_dir = root / "injected_telemetry"
            writer_inj = TelemetryWriter(
                injected_dir,
                enabled=True,
                salt="unit_test_fixed_salt_0123456789abcdef",
            )
            rec_inj = writer_inj.record(
                session_id="qq:dm:10001",
                interaction_mode="private_im",
                activity_mode="活跃",
                now_ts=day_ts,
            )
            assert rec_inj is not None
            self.assertEqual(
                rec_inj.scope_hash,
                TelemetryWriter.compute_scope_hash(
                    "qq:dm:10001",
                    salt="unit_test_fixed_salt_0123456789abcdef",
                ),
            )

            # 4) 损坏目录（将 base_dir 指向普通文件触发 OSError）：静默返回 None 绝不抛异常
            broken_target = root / "blocked_file_not_dir"
            broken_target.write_text("occupy", encoding="utf-8")
            broken_writer = TelemetryWriter(
                broken_target, enabled=True, salt="fixed_salt_value_1234567890123456"
            )
            self.assertIsNone(
                broken_writer.record(
                    session_id="qq:group:100001",
                    interaction_mode="realtime_group",
                    activity_mode="活跃",
                    now_ts=day_ts,
                )
            )

    def test_privacy_guard_zero_pii_or_secret_leakage_in_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            telemetry_dir = root / "telemetry"
            day_ts = int(datetime(2026, 12, 28, 12, 0, tzinfo=UTC).timestamp())

            # 向遥测喂入包含原始会话号、模拟昵称、正文、owner_signal_note 与敏感凭证词的异常字段
            writer = TelemetryWriter(
                telemetry_dir,
                enabled=True,
                salt="privacy_guard_test_salt_abcdef0123456789",
            )
            writer.record(
                session_id="qq:group:765432109",
                interaction_mode="私密正文与昵称卡丘 api_key=SECRET_VAL_XYZ",
                activity_mode="owner_signal_note:主人心情低落 SESSDATA=SENSITIVE_COOKIE_999",
                mood_fast=float("nan"),
                mood_slow=60.0,
                attention_load=0.2,
                provocation_score=0.45,
                replied=True,
                now_ts=day_ts,
            )
            telemetry_raw = (telemetry_dir / "telemetry_2026-12-28.jsonl").read_text(
                encoding="utf-8"
            )
            for forbidden in (
                "765432109",
                "卡丘",
                "私密正文",
                "owner_signal_note",
                "主人心情低落",
                "SECRET_VAL_XYZ",
                "SENSITIVE_COOKIE_999",
            ):
                self.assertNotIn(forbidden, telemetry_raw)
            parsed_tel = json.loads(telemetry_raw.strip())
            self.assertEqual(parsed_tel["interaction_mode"], "unknown")
            self.assertEqual(parsed_tel["activity_mode"], "unknown")
            self.assertEqual(parsed_tel["mood_fast"], 0.0)

    def test_reply_pipeline_telemetry_hook_zero_overhead_when_off_and_sanitized_when_on(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tel_dir = root / "telemetry"
            writer = TelemetryWriter(
                tel_dir, enabled=False, salt="pipeline_hook_fixed_salt_12345678"
            )
            attn = GlobalAttentionTracker(clock=lambda: 100.0)
            attn.record_activity("qq:group:100001", weight=0.30, hold_seconds=60.0)
            stub_brain = SimpleNamespace(
                cfg=SimpleNamespace(
                    bili_provocation_threshold=0.6,
                    provocation_rules_path=None,
                ),
                telemetry_writer=writer,
                global_attention=attn,
            )
            pipeline = ReplyPipeline(cast(Any, stub_brain))
            pub_profile = derive_channel_profile(
                AdapterCapabilities(is_public_channel=True),
                SessionScope(
                    platform="bilibili",
                    session_id="bilibili:thread:t_hook_01",
                    target_id="t_hook_01",
                    is_private=False,
                    is_public_channel=True,
                ),
            )
            state_snap = SimpleNamespace(activity_mode="活跃", mood_fast=1.25, mood_slow=61.5)

            # 1) 默认关闭：不落盘不建目录
            pipeline._record_flush_telemetry(
                session_id="bilibili:thread:t_hook_01",
                channel_profile=pub_profile,
                state_snapshot=state_snap,
                current_content="私密正文不应落盘 来对线",
                replied=True,
            )
            self.assertFalse(tel_dir.exists())

            # 2) 热开启后：写入纯特征记录，含 provocation_score 与 attention_load，无正文或原始 session_id
            writer.update_config(enabled=True)
            pipeline._record_flush_telemetry(
                session_id="bilibili:thread:t_hook_01",
                channel_profile=pub_profile,
                state_snapshot=state_snap,
                current_content="私密正文不应落盘 来对线",
                replied=True,
            )
            shards = list(tel_dir.glob("telemetry_*.jsonl"))
            self.assertEqual(len(shards), 1)
            raw_text = shards[0].read_text(encoding="utf-8")
            self.assertNotIn("私密正文不应落盘", raw_text)
            self.assertNotIn("t_hook_01", raw_text)
            row = json.loads(raw_text.strip())
            self.assertEqual(set(row.keys()), TELEMETRY_ALLOWED_KEYS)
            self.assertEqual(row["interaction_mode"], "public_comment")
            self.assertEqual(row["activity_mode"], "活跃")
            self.assertGreater(row["provocation_score"], 0.0)
            self.assertAlmostEqual(row["attention_load"], 0.30, places=4)
            self.assertTrue(row["replied"])


if __name__ == "__main__":
    unittest.main()
