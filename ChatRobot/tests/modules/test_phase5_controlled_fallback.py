"""Phase 5 关键帧资源限制与候选筛选离线测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from skills.video_watcher import VideoWatcherSkill
from skills.video_watcher.models import VideoReport
from skills.video_watcher.protocols import SourceSearchItem, SourceVideoRef
from skills.video_watcher.reader import extract_keyframes_with_ffmpeg


class TestPhase5ControlledFallback(unittest.IsolatedAsyncioTestCase):
    def test_keyframe_rejects_remote_or_oversized_media_before_ffmpeg(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "video.mp4"
            path.write_bytes(b"small")
            with patch("skills.video_watcher.reader.shutil.which", return_value="ffmpeg"):
                self.assertIsNone(
                    extract_keyframes_with_ffmpeg(
                        "https://example.invalid/video.mp4",
                        max_bytes=100,
                    )
                )
                self.assertIsNone(
                    extract_keyframes_with_ffmpeg(
                        str(path),
                        duration_sec=4000,
                        max_duration_sec=1800,
                    )
                )
                self.assertIsNone(
                    extract_keyframes_with_ffmpeg(str(path), max_bytes=1)
                )

    async def test_candidate_filter_skips_irrelevant_and_repeated_failures(self) -> None:
        class _Client:
            async def search(self, query: str, *, limit: int = 5, page: int = 1) -> list[SourceSearchItem]:
                return [
                    SourceSearchItem(SourceVideoRef("bili", "bad", "https://b/1"), "无关内容", "u", duration_sec=10),
                    SourceSearchItem(
                        SourceVideoRef("bili", "BVgood001", "https://b/2"),
                        "星际战斗实测",
                        "u",
                        duration_sec=10,
                    ),
                ]

        class _Reader:
            assets = None
            client = _Client()

            async def read_video(self, ref: SourceVideoRef, **kwargs: object) -> VideoReport:
                raise RuntimeError("candidate failed")

        skill = VideoWatcherSkill(reader=cast(Any, _Reader()))
        for _ in range(3):
            outcome = await skill.browse_by_topic("星际", limit=5)
            self.assertEqual(outcome.status.value, "failed")
        self.assertEqual(skill._candidate_failures.get("BVgood001"), 3)
        outcome = await skill.browse_by_topic("星际", limit=5)
        self.assertEqual(outcome.status.value, "empty")

    async def test_candidate_filter_matches_unspaced_mixed_cjk_topic_terms(self) -> None:
        class _Client:
            async def search(self, query: str, *, limit: int = 5, page: int = 1) -> list[SourceSearchItem]:
                return [
                    SourceSearchItem(
                        SourceVideoRef("bili", "BVnoise01", "https://b/1"),
                        "今日美食做饭日常",
                        "厨师",
                        duration_sec=120,
                    ),
                    SourceSearchItem(
                        SourceVideoRef("bili", "BVai202601", "https://b/2"),
                        "2026 AI 大模型趋势实测",
                        "科技UP",
                        duration_sec=180,
                    ),
                ]

        class _Reader:
            assets = None
            client = _Client()

            async def read_video(self, ref: SourceVideoRef, **kwargs: object) -> VideoReport:
                return VideoReport(
                    source_id=ref.source_id,
                    title="2026 AI 大模型趋势实测",
                    author="科技UP",
                    duration_sec=180,
                    tier_used="tier1",
                    source_url=ref.source_url,
                    summary="客观总结",
                )

        skill = VideoWatcherSkill(reader=cast(Any, _Reader()))
        outcome = await skill.browse_by_topic("AI发展", limit=5)
        self.assertEqual(outcome.status.value, "success")
        assert outcome.report is not None
        self.assertEqual(outcome.report.source_id, "BVai202601")


if __name__ == "__main__":
    unittest.main()

