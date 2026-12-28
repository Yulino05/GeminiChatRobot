"""v0.6.4 Phase 5 默认关闭的脱敏运行遥测与数据轨 D2 B 站热评被动采集离线单元测试。"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import tests  # noqa: F401
from core.telemetry import (
    HOT_COMMENT_ALLOWED_KEYS,
    TELEMETRY_ALLOWED_KEYS,
    BiliHotCommentCollector,
    TelemetryRecord,
    TelemetryWriter,
    sanitize_hot_comment_text,
)
from skills.video_watcher import VideoWatcherReader, VideoWatcherSkill
from skills.video_watcher.protocols import (
    SourceComment,
    SourceSearchItem,
    SourceVideo,
    SourceVideoRef,
)

DAY_SEC = 86400


class _CountingVideoClient:
    def __init__(self, comments: list[SourceComment]) -> None:
        self._comments = comments
        self.get_video_calls = 0
        self.get_subtitles_calls = 0
        self.get_comments_calls = 0

    async def resolve(self, text: str) -> list[SourceVideoRef]:
        if "BV1xx411c7mD" in text:
            return [
                SourceVideoRef(
                    "bili", "BV1xx411c7mD", "https://www.bilibili.com/video/BV1xx411c7mD"
                )
            ]
        return []

    async def search(
        self,
        query: str,
        *,
        limit: int = 5,
        page: int = 1,
    ) -> list[SourceSearchItem]:
        del query, limit, page
        return []

    async def get_video(self, ref: SourceVideoRef) -> SourceVideo:
        self.get_video_calls += 1
        return SourceVideo(
            ref=ref,
            title="离线测试视频标题",
            author="测试创作者",
            description="离线视频简介",
            duration_sec=120,
            source_url="https://www.bilibili.com/video/BV1xx411c7mD",
        )

    async def get_subtitles(self, ref: SourceVideoRef, *, max_chars: int = 4000) -> list[str]:
        del ref, max_chars
        self.get_subtitles_calls += 1
        return ["第一句客观测试字幕", "第二句客观测试字幕"]

    async def get_comments(
        self,
        ref: SourceVideoRef,
        *,
        limit: int = 20,
    ) -> list[SourceComment]:
        del ref, limit
        self.get_comments_calls += 1
        return list(self._comments)

    async def aclose(self) -> None:
        return None


class TestTelemetryAndD2Collector(unittest.IsolatedAsyncioTestCase):
    def test_default_disabled_creates_zero_directories_and_zero_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            telemetry_dir = root / "runtime" / "telemetry"
            datasets_dir = root / "runtime" / "datasets"

            writer = TelemetryWriter(telemetry_dir)
            collector = BiliHotCommentCollector(datasets_dir)
            self.assertFalse(writer.enabled)
            self.assertFalse(collector.enabled)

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
            written = collector.collect(
                "BV1xx411c7mD",
                [SourceComment(author="观众甲", content="这条评论在关闭时不应落盘", likes=12)],
                now_ts=1_780_000_000,
            )
            writer.update_config(enabled=False, ttl_days=7)
            collector.update_config(enabled=False, ttl_days=15)

            self.assertIsNone(res)
            self.assertEqual(written, 0)
            self.assertFalse(telemetry_dir.exists())
            self.assertFalse((telemetry_dir / ".salt").exists())
            self.assertFalse(datasets_dir.exists())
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

    def test_privacy_guard_zero_pii_or_secret_leakage_in_telemetry_and_d2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            telemetry_dir = root / "telemetry"
            datasets_dir = root / "datasets"
            day_ts = int(datetime(2026, 12, 28, 12, 0, tzinfo=UTC).timestamp())

            # 1) 向遥测喂入包含原始会话号、模拟昵称、正文、owner_signal_note 与敏感凭证词的异常字段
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

            # 2) 向 D2 采集器喂入含模拟作者昵称、@提及、URL、b23 短链、BV 号、长数字与敏感凭证的热评
            collector = BiliHotCommentCollector(datasets_dir, enabled=True, ttl_days=10)
            expired_ds = datasets_dir / "bili_hot_comments_2026-12-01.jsonl"
            datasets_dir.mkdir(parents=True, exist_ok=True)
            expired_ds.write_text('{"ts":1}\n', encoding="utf-8")

            dirty_comments = [
                SourceComment(
                    author="秘密作者昵称甲_mid_88776655",
                    content=(
                        "@路人朋友乙 @UP主本尊 这个飞船跃迁音效太震撼了 "
                        "https://www.bilibili.com/video/BV1Ab411c7mD?p=2 "
                        "b23.tv/xyz987 876543210 SESSDATA=FAKE_COOKIE_ABC "
                        "api_key=FAKE_TOKEN_999"
                    ),
                    likes=128,
                ),
                # 清洗后完全相同的重复文本（应按 text_hash 去重仅落盘 1 次）
                SourceComment(
                    author="另一位观众丙",
                    content="@别人 这个飞船跃迁音效太震撼了 BV1Zz4y1x7qP 998877665",
                    likes=64,
                ),
                # 清洗后不足 4 个字符的纯 @ / 链接噪音评论（应被直接跳过）
                SourceComment(
                    author="纯噪音用户",
                    content="@某人 https://example.com/test BV1xx411c7mD 12345678 喵!",
                    likes=3,
                ),
            ]
            # 追加第 4~10 条评论验证单视频最多处理前 8 条上限
            for idx in range(4, 12):
                dirty_comments.append(
                    SourceComment(
                        author=f"作者_{idx}",
                        content=f"有效热评讨论条目第{idx}号画面细节到位",
                        likes=idx,
                    )
                )

            written_cnt = collector.collect("BV1xx411c7mD", dirty_comments, now_ts=day_ts)
            # 前 8 条中：#1 写入，#2 去重跳过，#3 过短跳过，#4..#8 共 5 条写入 => 合计 6 条（#9..#11 超出前 8 条上限不采集）
            self.assertEqual(written_cnt, 6)
            self.assertFalse(expired_ds.exists())

            # 新建第二个采集器实例读取同一日分片：验证跨重启当日分片按 text_hash 去重生效
            collector_reloaded = BiliHotCommentCollector(datasets_dir, enabled=True, ttl_days=10)
            dup_cnt = collector_reloaded.collect(
                "BV1xx411c7mD",
                dirty_comments[:2],
                now_ts=day_ts + 30,
            )
            self.assertEqual(dup_cnt, 0)

            ds_raw = (datasets_dir / "bili_hot_comments_2026-12-28.jsonl").read_text(
                encoding="utf-8"
            )
            for leaked_token in (
                "秘密作者昵称甲",
                "88776655",
                "另一位观众丙",
                "@路人朋友乙",
                "@UP主本尊",
                "https://",
                "b23.tv",
                "BV1Ab411c7mD",
                "BV1Zz4y1x7qP",
                "BV1xx411c7mD",
                "876543210",
                "998877665",
                "FAKE_COOKIE_ABC",
                "FAKE_TOKEN_999",
                "SESSDATA",
                "api_key",
            ):
                self.assertNotIn(leaked_token, ds_raw)

            rows = [json.loads(line) for line in ds_raw.splitlines()]
            self.assertEqual(len(rows), 6)
            for row in rows:
                self.assertEqual(set(row.keys()), HOT_COMMENT_ALLOWED_KEYS)
                self.assertEqual(row["collected_date"], "2026-12-28")
                self.assertEqual(len(row["video_hash"]), 16)
                self.assertGreaterEqual(len(row["text"]), 4)

            self.assertEqual(
                sanitize_hot_comment_text("@昵称 https://a.cn BV1xx411c7mD 654321 好耶真棒"),
                "好耶真棒",
            )

    async def test_video_watcher_reader_passive_collection_makes_zero_extra_requests(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            datasets_dir = root / "datasets"
            collector = BiliHotCommentCollector(datasets_dir, enabled=True, ttl_days=30)
            sample_comments = [
                SourceComment(
                    author="热评作者A",
                    content="@好友 这段镜头调度和配乐配合得太绝妙了 BV1xx411c7mD",
                    likes=256,
                ),
                SourceComment(
                    author="热评作者B",
                    content="最后三十秒的反转真的让人眼前一亮",
                    likes=99,
                ),
            ]
            client = _CountingVideoClient(sample_comments)

            async def _fake_summary_caller(
                prompt: str,
                schema: Any,
                images: Any,
            ) -> dict[str, Any]:
                del prompt, schema, images
                return {
                    "summary": "客观汇总视频镜头调度与结尾反转要点。",
                    "hooks": ["镜头调度出色", "结尾反转精彩"],
                }

            skill = VideoWatcherSkill(
                client=client,
                comment_collector=collector.collect,
            )
            assert skill.reader is not None
            skill.reader._summary_caller = _fake_summary_caller

            report = await skill.reader.read_video(
                SourceVideoRef("bili", "BV1xx411c7mD"),
                record_timeline=False,
            )
            self.assertTrue(report.analysis_succeeded)
            # 核心契约：开启 D2 被动采集后，get_comments 严格只调用 1 次（0 额外网络请求）
            self.assertEqual(client.get_video_calls, 1)
            self.assertEqual(client.get_subtitles_calls, 1)
            self.assertEqual(client.get_comments_calls, 1)

            shards = list(datasets_dir.glob("bili_hot_comments_*.jsonl"))
            self.assertEqual(len(shards), 1)
            saved_rows = [
                json.loads(line) for line in shards[0].read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(saved_rows), 2)
            self.assertNotIn("热评作者A", shards[0].read_text(encoding="utf-8"))
            self.assertNotIn("BV1xx411c7mD", shards[0].read_text(encoding="utf-8"))

            # 采集回调即使抛异常，也绝不影响 VideoWatcherReader.read_video() 正常返回
            def _broken_collector(vid: str, cmts: Any) -> None:
                del vid, cmts
                raise OSError("disk full simulation")

            resilient_reader = VideoWatcherReader(
                client=client,
                summary_caller=_fake_summary_caller,
                comment_collector=_broken_collector,
            )
            report2 = await resilient_reader.read_video(
                SourceVideoRef("bili", "BV1yy411c7mE"),
                record_timeline=False,
            )
            self.assertTrue(report2.analysis_succeeded)

    def test_reply_pipeline_telemetry_hook_zero_overhead_when_off_and_sanitized_when_on(
        self,
    ) -> None:
        from types import SimpleNamespace

        from core.protocol import (
            AdapterCapabilities,
            SessionScope,
            derive_channel_profile,
        )
        from core.reply_pipeline import ReplyPipeline
        from core.simulation import GlobalAttentionTracker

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
            pipeline = ReplyPipeline(stub_brain)  # type: ignore[arg-type]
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
