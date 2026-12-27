"""Phase 1 平台无关视频协议、缓存兼容与配置收口测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType

import tests  # noqa: F401
from core.config import Settings
from core.media import PreparedImage
from core.memory import MemoryStore
from skills.video_watcher import VideoWatcherReader, VideoWatcherSkill
from skills.video_watcher.models import VideoReport
from skills.video_watcher.protocols import (
    BrowseStatus,
    SourceComment,
    SourceSearchItem,
    SourceVideo,
    SourceVideoRef,
)


class _FakeVideoSourceClient:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def resolve(self, text: str) -> list[SourceVideoRef]:
        self.calls.append("resolve")
        return [SourceVideoRef("demo", "demo-1", "https://example.test/demo-1")]

    async def search(self, query: str, *, limit: int = 5) -> list[SourceSearchItem]:
        self.calls.append("search")
        return [
            SourceSearchItem(
                ref=SourceVideoRef("demo", "demo-1", "https://example.test/demo-1"),
                title="平台无关演示视频",
                author="测试作者",
                description="用于协议注入测试",
                duration_sec=42,
            )
        ][:limit]

    async def get_video(self, ref: SourceVideoRef) -> SourceVideo:
        self.calls.append("get_video")
        return SourceVideo(
            ref=ref,
            title="平台无关演示视频",
            author="测试作者",
            description="用于协议注入测试",
            duration_sec=42,
            source_url=ref.source_url,
        )

    async def get_subtitles(self, ref: SourceVideoRef, *, max_chars: int = 4000) -> list[str]:
        self.calls.append("get_subtitles")
        return ["这是字幕内容"]

    async def get_comments(self, ref: SourceVideoRef, *, limit: int = 20) -> list[SourceComment]:
        self.calls.append("get_comments")
        return [SourceComment(author="评论者", content="评论内容", likes=3)]

    async def aclose(self) -> None:
        self.calls.append("aclose")


class TestPhase1PlatformNeutral(unittest.IsolatedAsyncioTestCase):
    async def test_objective_caller_separates_medium_text_and_minimal_keyframes(self) -> None:
        levels: list[str] = []

        class _LLM:
            async def generate_structured_json(self, **kwargs: object) -> dict[str, object]:
                levels.append(str(kwargs["thinking_level"]))
                return {"summary": "ok", "hooks": []}

        skill = VideoWatcherSkill(llm=_LLM())
        caller = skill._make_objective_llm_caller()
        await caller("text", {}, [])
        await caller(
            "frames",
            {},
            [PreparedImage(data=b"jpeg", mime_type="image/jpeg", sha256="hash")],
        )
        self.assertEqual(levels, ["medium", "minimal"])

    async def test_fake_source_client_generates_generic_report_and_timeline_ref(self) -> None:
        client = _FakeVideoSourceClient()
        with tempfile.TemporaryDirectory() as td:
            memory = MemoryStore(Path(td) / "memory.db")
            try:
                reader = VideoWatcherReader(
                    client=client, assets=memory.assets, timeline=memory.timeline
                )
                report = await reader.read_video(
                    SourceVideoRef("demo", "demo-1", "https://example.test/demo-1")
                )

                self.assertEqual(report.source_platform, "demo")
                self.assertEqual(report.source_id, "demo-1")
                self.assertEqual(report.cache_key, "video:demo:demo-1")
                self.assertEqual(report.schema_version, 2)
                self.assertEqual(
                    memory.timeline.get_recent_events(1)[0].source_ref_id, report.cache_key
                )
                self.assertNotIn("bvid", report.to_cache_payload())
            finally:
                memory.close()

    async def test_injected_client_is_used_by_skill_browse_once(self) -> None:
        client = _FakeVideoSourceClient()
        skill = VideoWatcherSkill(client=client)
        outcome = await skill.browse_once("演示")

        self.assertEqual(outcome.status, BrowseStatus.SUCCESS)
        assert outcome.report is not None
        self.assertEqual(outcome.report.source_platform, "bili")
        self.assertIn("search", client.calls)

    def test_old_bvid_cache_reads_and_new_payload_is_platform_neutral(self) -> None:
        modern_payload = MappingProxyType(
            {
                "source_id": "BV-new",
                "title": "标准缓存",
                "author": "作者",
                "duration_sec": 10,
                "tier_used": "tier0_metadata",
                "source_url": "https://www.bilibili.com/video/BV-new",
                "summary": "标准摘要",
            }
        )
        report = VideoReport.from_cache_payload(modern_payload)
        self.assertEqual(report.source_id, "BV-new")
        self.assertEqual(report.cache_key, "video:bili:BV-new")
        self.assertEqual(report.schema_version, 2)
        self.assertNotIn("bvid", report.to_cache_payload())

        legacy_bvid_only = MappingProxyType({"bvid": "BV-old", "title": "旧缓存"})
        self.assertEqual(VideoReport.from_cache_payload(legacy_bvid_only).source_id, "")

    def test_bili_owner_config_is_present_in_settings_and_platform_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "BILI_OWNER_UID=123456\nBILI_CREDENTIAL_NOTIFY_OWNER=false\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
            self.assertEqual(cfg.bili_owner_uid, "123456")
            self.assertFalse(cfg.bili_credential_notify_owner)
            self.assertEqual(cfg.platform_config.bili_owner_uid, "123456")
            self.assertFalse(cfg.platform_config.bili_credential_notify_owner)
