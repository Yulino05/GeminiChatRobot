"""v0.5.0 Track B Phase 1 单元测试：B 站只读协议、WBI 签名、跨平台视频阅读与只读搜索（100% 离线 Mock）。"""

from __future__ import annotations

import io
import ssl
import tempfile
import unittest
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast
from unittest.mock import patch

import httpcore
import httpx
from google.genai import types
from PIL import Image

import tests  # noqa: F401
from core.media import PreparedImage
from core.memory import MemoryStore
from integrations.bilibili import (
    BiliAuthManager,
    BilibiliClient,
    expand_b23_url,
    extract_b23_urls,
    extract_bvid,
    resolve_bvids_in_text,
    wbi_sign,
)
from integrations.common import ReadOnlyAccessError
from skills.video_watcher import (
    VIDEO_REPORT_SUMMARY_SCHEMA,
    VideoWatcherReader,
    VideoWatcherSkill,
    build_keyframe_collage,
    extract_keyframes_with_ffmpeg,
)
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
        del text
        self.calls.append("resolve")
        return [SourceVideoRef("demo", "demo-1", "https://example.test/demo-1")]

    async def search(self, query: str, *, limit: int = 5, page: int = 1) -> list[SourceSearchItem]:
        del query, page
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
        del ref, max_chars
        self.calls.append("get_subtitles")
        return ["这是字幕内容"]

    async def get_comments(self, ref: SourceVideoRef, *, limit: int = 20) -> list[SourceComment]:
        del ref, limit
        self.calls.append("get_comments")
        return [SourceComment(author="评论者", content="评论内容", likes=3)]

    async def aclose(self) -> None:
        self.calls.append("aclose")


class TestVideoWatcherAndBiliPhase1(unittest.IsolatedAsyncioTestCase):
    def test_decoupling_boundaries_and_schema_validation(self) -> None:
        # 1. core/brain.py 严禁直接 import integrations.bilibili 或 adapters.bilibili
        brain_src = (Path(__file__).resolve().parents[2] / "src" / "core" / "brain.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("integrations.bilibili", brain_src)
        self.assertNotIn("adapters.bilibili", brain_src)

        # 2. skills/video_watcher/ 严禁依赖 adapters.bilibili
        vw_dir = Path(__file__).resolve().parents[2] / "src" / "skills" / "video_watcher"
        for py_file in vw_dir.glob("*.py"):
            self.assertNotIn("adapters.bilibili", py_file.read_text(encoding="utf-8"))

        # 3. 阶段一客观汇总 Schema 必须通过 google-genai types.Schema 校验
        validated = types.Schema.model_validate(VIDEO_REPORT_SUMMARY_SCHEMA)
        self.assertIsNotNone(validated)

    def test_wbi_sign_and_url_extraction(self) -> None:
        signed = wbi_sign(
            {"bvid": "BV1xx411c7mD", "cid": 12345, "note": "hello!'()*world"},
            img_key="7cd084941338484aae1ad9425b84077c",
            sub_key="4932caff0ff746eab6f01bf08b70ac45",
            wts=1700000000,
        )
        self.assertEqual(signed["wts"], "1700000000")
        self.assertEqual(signed["note"], "helloworld")
        self.assertEqual(len(signed["w_rid"]), 32)
        # 同样输入签名结果必须确定性一致
        signed_again = wbi_sign(
            {"cid": 12345, "bvid": "BV1xx411c7mD", "note": "hello!'()*world"},
            img_key="7cd084941338484aae1ad9425b84077c",
            sub_key="4932caff0ff746eab6f01bf08b70ac45",
            wts=1700000000,
        )
        self.assertEqual(signed["w_rid"], signed_again["w_rid"])

        self.assertEqual(
            extract_bvid("快看这个视频 https://www.bilibili.com/video/BV1xx411c7mD?p=1"),
            "BV1xx411c7mD",
        )
        self.assertEqual(
            extract_b23_urls("分享一个短链 https://b23.tv/AbCd123 快点开"),
            ["https://b23.tv/AbCd123"],
        )

    async def test_b23_expand_and_qr_login_and_wbi_12h_cache(self) -> None:
        nav_calls = 0

        def _handler(request: httpx.Request) -> httpx.Response:
            nonlocal nav_calls
            url_str = str(request.url)
            if url_str.startswith("https://b23.tv/AbCd123"):
                return httpx.Response(
                    302,
                    headers={"Location": "https://www.bilibili.com/video/BV1AB411c7mD"},
                )
            if url_str.startswith("https://www.bilibili.com/video/BV1AB411c7mD"):
                return httpx.Response(200, text="ok")
            if "qrcode/generate" in url_str:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "qrcode_key": "qr_key_001",
                            "url": "https://passport.bilibili.com/h5-app/passport/login/scan?key=qr_key_001",
                        },
                    },
                )
            if "qrcode/poll" in url_str:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "code": 0,
                            "message": "",
                            "refresh_token": "ref_tok_999",
                            "url": (
                                "https://passport.biligame.com/x/passport-login/web/crossDomain"
                                "?DedeUserID=123456&SESSDATA=sess_abc&bili_jct=csrf_xyz"
                            ),
                        },
                    },
                )
            if "/x/web-interface/nav" in url_str:
                nav_calls += 1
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
            return httpx.Response(404)

        transport = httpx.MockTransport(_handler)
        with tempfile.TemporaryDirectory() as td:
            cred_path = Path(td) / "bili_credentials.json"
            auth = BiliAuthManager(cred_path)
            async with httpx.AsyncClient(transport=transport) as http_client:
                # 1. b23.tv 短链展开（注入离线公网 DNS 解析器）
                def _public_resolver(_host: str, _port: int) -> list[str]:
                    return ["93.184.216.34"]

                expanded = await expand_b23_url(
                    "https://b23.tv/AbCd123",
                    http_client,
                    resolver=_public_resolver,
                )
                self.assertIn("BV1AB411c7mD", expanded or "")
                bvids = await resolve_bvids_in_text(
                    "看看 https://b23.tv/AbCd123",
                    http_client=http_client,
                    resolver=_public_resolver,
                )
                self.assertEqual(bvids, ["BV1AB411c7mD"])

                # 2. 方式 A 扫码登录流程 + 原子落盘
                qr_key, scan_url = await auth.generate_qrcode(http_client)
                self.assertEqual(qr_key, "qr_key_001")
                self.assertIn("scan", scan_url)
                poll_res = await auth.poll_qrcode(http_client, qr_key)
                self.assertEqual(poll_res["code"], 0)
                creds = poll_res["credentials"]
                self.assertIsNotNone(creds)
                auth.save_credentials(creds)
                reloaded = auth.load_credentials()
                self.assertIsNotNone(reloaded)
                assert reloaded is not None
                self.assertEqual(reloaded.dede_user_id, "123456")
                self.assertEqual(reloaded.refresh_token, "ref_tok_999")

                # 3. WBI 密钥 12 小时缓存生效
                k1 = await auth.get_wbi_keys(http_client, now_ts=1_700_000_000.0)
                k2 = await auth.get_wbi_keys(http_client, now_ts=1_700_010_000.0)
                self.assertEqual(k1, k2)
                self.assertEqual(nav_calls, 1)
                # 超过 12 小时自动刷新
                await auth.get_wbi_keys(http_client, now_ts=1_700_050_000.0)
                self.assertEqual(nav_calls, 2)

    async def test_video_watcher_tier1_cache_degradation_and_bili_search(self) -> None:
        http_calls: list[str] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            url_str = str(request.url)
            http_calls.append(url_str)
            if "/x/web-interface/nav" in url_str:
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
            if "/x/web-interface/view" in url_str:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "bvid": "BV1xx411c7mD",
                            "aid": 987654,
                            "cid": 112233,
                            "title": "星际公民 4.0 Pyro 星系实测体验",
                            "owner": {"name": "星际老舰长"},
                            "desc": "带大家实测新星系的任务收益与 PVP 风险。",
                            "duration": 420,
                            "tname": "单机游戏",
                            "stat": {"view": 15200, "like": 1200},
                        },
                    },
                )
            if "/x/player/wbi/v2" in url_str:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "subtitle": {
                                "subtitles": [
                                    {
                                        "lan": "ai-zh",
                                        "subtitle_url": "//aisubtitle.hdslb.com/bfs/ai_subtitle/demo.json",
                                    }
                                ]
                            }
                        },
                    },
                )
            if "aisubtitle.hdslb.com" in url_str:
                return httpx.Response(
                    200,
                    json={
                        "body": [
                            {"content": "大家好今天我们实测 Pyro 星系的新赏金任务。"},
                            {"content": "虽然单次收益高了不少，但空间站外经常有人蹲点。"},
                        ]
                    },
                )
            if "/x/v2/reply/main" in url_str:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "replies": [
                                {
                                    "rpid": 55501,
                                    "like": 320,
                                    "member": {"uname": "路人甲"},
                                    "content": {"message": "单人开秃鹫进去刮船皮刚出来就被劫了"},
                                }
                            ]
                        },
                    },
                )
            if "/x/web-interface/wbi/search/type" in url_str:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "result": [
                                {
                                    "bvid": "BV1xx411c7mD",
                                    "title": '<em class="keyword">星际公民</em> 4.0 Pyro 攻略',
                                    "author": "星际老舰长",
                                    "duration": "7:00",
                                    "description": "新手入门指南",
                                    "play": 15200,
                                }
                            ]
                        },
                    },
                )
            return httpx.Response(404)

        transport = httpx.MockTransport(_handler)
        llm_calls = 0

        async def _mock_summary_caller(
            prompt: str, schema: Mapping[str, Any], images: Sequence[Any]
        ) -> dict[str, Any]:
            nonlocal llm_calls
            llm_calls += 1
            # 验证阶段一提示词严格客观且包含字幕与热评
            self.assertIn("中立、客观", prompt)
            self.assertIn("Pyro 星系的新赏金任务", prompt)
            self.assertIn("单人开秃鹫进去刮船皮", prompt)
            return {
                "summary": "视频实测了 Pyro 星系新赏金任务的收益与风险，评论区普遍反映单人玩家容易遭遇蹲点劫掠。",
                "hooks": ["收益高但空间站外蹲点严重", "单人打捞容易被劫"],
            }

        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory.db")
            auth = BiliAuthManager(Path(td) / "bili_credentials.json")
            try:
                async with httpx.AsyncClient(transport=transport) as http_client:
                    bili_client = BilibiliClient(auth=auth, http_client=http_client)
                    reader = VideoWatcherReader(
                        client=bili_client,
                        assets=store.assets,
                        timeline=store.timeline,
                        summary_caller=_mock_summary_caller,
                    )

                    # 1. 首次读取：走 Tier 1（字幕+热评），写回 media_cache 与 self_timeline
                    report1 = await reader.read_video("BV1xx411c7mD")
                    self.assertEqual(report1.tier_used, "tier1_subtitle_comments")
                    self.assertEqual(report1.cache_key, "video:bili:BV1xx411c7mD")
                    self.assertEqual(len(report1.hooks), 2)
                    self.assertEqual(llm_calls, 1)
                    self.assertEqual(store.timeline.count_events(event_types=("watched_video",)), 1)

                    # 2. 二次读取：0 HTTP / 0 Token 命中 media_cache
                    calls_before_cache = len(http_calls)
                    report2 = await reader.read_video("BV1xx411c7mD")
                    self.assertEqual(report2, report1)
                    self.assertEqual(len(http_calls), calls_before_cache)
                    self.assertEqual(llm_calls, 1)

                    # 3. VideoWatcherSkill.enrich_chat 注入客观背景（不禁用冒泡/表情包，留给 BotBrain 主观判断）
                    skill = VideoWatcherSkill(reader=reader, http_client=http_client)
                    inj = await skill.enrich_chat(
                        "大家看看这个 https://www.bilibili.com/video/BV1xx411c7mD 怎么样",
                        is_direct=True,
                        is_private=False,
                    )
                    self.assertIsNotNone(inj)
                    assert inj is not None
                    self.assertEqual(inj.skill_name, "video_watcher")
                    self.assertIn("视频客观资料", inj.context_block)
                    self.assertIn("星际公民 4.0 Pyro", inj.context_block)
                    self.assertFalse(inj.disable_bubble_split)
                    self.assertFalse(inj.disable_stickers_and_tools)

                    # 4. LLM 异常时自动降级为 tier0_metadata（标题+简介）
                    async def _failing_llm(
                        prompt: str, schema: Mapping[str, Any], images: Sequence[Any]
                    ) -> Any:
                        raise TimeoutError("mock llm timeout")

                    class _RecordingAssets:
                        def __init__(self) -> None:
                            self.saved = 0

                        def get_media_cache(self, key: str) -> None:
                            return None

                        def save_media_cache(self, key: str, payload: dict[str, Any]) -> None:
                            self.saved += 1

                    class _RecordingTimeline:
                        def __init__(self) -> None:
                            self.writes = 0

                        def add_event(self, **kwargs: Any) -> None:
                            self.writes += 1

                    fallback_assets = _RecordingAssets()
                    fallback_timeline = _RecordingTimeline()
                    reader_fallback = VideoWatcherReader(
                        client=bili_client,
                        assets=fallback_assets,
                        timeline=fallback_timeline,
                        summary_caller=_failing_llm,
                    )
                    fb_report = await reader_fallback.read_video(
                        "BV1xx411c7mD", record_timeline=True
                    )
                    self.assertEqual(fb_report.tier_used, "tier0_metadata")
                    self.assertFalse(fb_report.analysis_succeeded)
                    self.assertEqual(fallback_assets.saved, 0)
                    self.assertEqual(fallback_timeline.writes, 0)
                    self.assertIn("星际公民 4.0 Pyro", fb_report.summary)

                    # 5. 通过平台无关搜索协议读取标准化结果
                    search_results = await bili_client.search("星际公民", limit=5)
                    self.assertEqual(len(search_results), 1)
                    self.assertIsInstance(search_results[0], SourceSearchItem)
                    self.assertEqual(search_results[0].ref.source_id, "BV1xx411c7mD")
                    self.assertEqual(search_results[0].title, "星际公民 4.0 Pyro 攻略")
                    self.assertEqual(search_results[0].duration_sec, 420)
                    self.assertEqual(search_results[0].ref.source_platform, "bili")
            finally:
                store.close()

    def test_tier2_keyframe_collage_and_missing_ffmpeg_graceful_fallback(self) -> None:
        # 构造 3 张测试帧验证 2x2 拼图输出有效 JPEG
        frames: list[bytes] = []
        for color in ((255, 0, 0), (0, 255, 0), (0, 0, 255)):
            buf = io.BytesIO()
            Image.new("RGB", (120, 80), color).save(buf, format="PNG")
            frames.append(buf.getvalue())
        collage = build_keyframe_collage(frames)
        self.assertIsNotNone(collage)
        assert collage is not None
        self.assertEqual(collage.mime_type, "image/jpeg")
        self.assertEqual(len(collage.sha256), 64)

        # 未安装 ffmpeg 时静默返回 None，绝不抛异常
        with patch("skills.video_watcher.reader.shutil.which", return_value=None):
            self.assertIsNone(extract_keyframes_with_ffmpeg("fake_video.mp4", duration_sec=60))

    async def test_reader_does_not_write_cache_or_timeline_after_read_failure(self) -> None:
        class _FailingSource:
            async def resolve(self, text: str) -> list[SourceVideoRef]:
                del text
                return []

            async def search(self, query: str, *, limit: int = 5) -> list[SourceSearchItem]:
                del query, limit
                return []

            async def get_video(self, ref: SourceVideoRef) -> SourceVideo:
                return SourceVideo(ref=ref, title="测试", author="作者")

            async def get_subtitles(
                self, ref: SourceVideoRef, *, max_chars: int = 4000
            ) -> list[str]:
                del ref, max_chars
                raise ReadOnlyAccessError("timeout", "subtitle timeout", retryable=True)

            async def get_comments(
                self, ref: SourceVideoRef, *, limit: int = 20
            ) -> list[SourceComment]:
                del ref, limit
                return []

            async def aclose(self) -> None:
                return None

        class _Assets:
            def __init__(self) -> None:
                self.saved = 0

            def get_media_cache(self, key: str) -> None:
                del key
                return None

            def save_media_cache(self, key: str, payload: dict[str, object]) -> None:
                del key, payload
                self.saved += 1

        class _Timeline:
            def __init__(self) -> None:
                self.writes = 0

            def add_event(self, **kwargs: object) -> None:
                del kwargs
                self.writes += 1

        assets = _Assets()
        timeline = _Timeline()

        async def summary(
            prompt: str,
            schema: Mapping[str, Any],
            images: Sequence[PreparedImage],
        ) -> Any:
            del prompt, schema, images
            return {"summary": "ok", "hooks": []}

        reader = VideoWatcherReader(
            client=cast(Any, _FailingSource()),
            assets=assets,
            timeline=timeline,
            summary_caller=summary,
        )
        with self.assertRaises(ReadOnlyAccessError):
            await reader.read_video(SourceVideoRef("bili", "BV-failure"))
        self.assertEqual(assets.saved, 0)
        self.assertEqual(timeline.writes, 0)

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
                self.assertIsNone(extract_keyframes_with_ffmpeg(str(path), max_bytes=1))

    async def test_candidate_filter_skips_irrelevant_and_repeated_failures(self) -> None:
        class _Client:
            async def search(
                self, query: str, *, limit: int = 5, page: int = 1
            ) -> list[SourceSearchItem]:
                del query, limit, page
                return [
                    SourceSearchItem(
                        SourceVideoRef("bili", "bad", "https://b/1"),
                        "无关内容",
                        "u",
                        duration_sec=10,
                    ),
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
                del ref, kwargs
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
            async def search(
                self, query: str, *, limit: int = 5, page: int = 1
            ) -> list[SourceSearchItem]:
                del query, limit, page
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
                del kwargs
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

    async def test_b23_expand_blocks_private_off_domain_and_pins_ip_against_dns_rebinding(
        self,
    ) -> None:
        # 1) 拦截跳向私网、IPv4-mapped IPv6、钓鱼域名（evilbilibili.com）及超跳重定向
        def _handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/to-private":
                return httpx.Response(302, headers={"Location": "http://127.0.0.1:8080/admin"})
            if path == "/to-mapped-v6":
                return httpx.Response(302, headers={"Location": "http://[::ffff:127.0.0.1]/secret"})
            if path == "/to-phish":
                return httpx.Response(
                    302, headers={"Location": "https://evilbilibili.com/video/BV1xx411c7mD"}
                )
            if path == "/to-loop":
                return httpx.Response(302, headers={"Location": "https://b23.tv/to-loop"})
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
            for bad_url in (
                "https://b23.tv/to-private",
                "https://b23.tv/to-mapped-v6",
                "https://b23.tv/to-phish",
                "https://b23.tv/to-loop",
                "https://evilbilibili.com/AbCd123",
            ):
                expanded = await expand_b23_url(
                    bad_url,
                    http_client,
                    max_redirects=2,
                    resolver=lambda _h, _p: ["93.184.216.34"],
                )
                self.assertIsNone(expanded, msg=f"应拦截危险短链: {bad_url}")

        # 2) 动态 DNS Rebinding 防护：可观测 fake AsyncNetworkBackend 断言实际 connect_tcp 目标为第 1 次公网 IP
        class _Stream(httpcore.AsyncNetworkStream):
            def __init__(
                self,
                raw: bytes,
                on_tls: Callable[[str | None], None],
                on_write: Callable[[bytes], None],
            ) -> None:
                self._raw = raw
                self._pos = 0
                self._on_tls = on_tls
                self._on_write = on_write

            async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
                del timeout
                if self._pos >= len(self._raw):
                    return b""
                chunk = self._raw[self._pos : self._pos + max(1, max_bytes)]
                self._pos += len(chunk)
                return chunk

            async def write(self, buffer: bytes, timeout: float | None = None) -> None:
                del timeout
                self._on_write(buffer)

            async def aclose(self) -> None:
                return None

            async def start_tls(
                self,
                ssl_context: ssl.SSLContext,
                server_hostname: str | None = None,
                timeout: float | None = None,
            ) -> httpcore.AsyncNetworkStream:
                del ssl_context, timeout
                self._on_tls(server_hostname)
                return self

            def get_extra_info(self, info: str) -> Any:
                del info
                return None

        class _Backend(httpcore.AsyncNetworkBackend):
            def __init__(self, responses: list[bytes]) -> None:
                self._responses = list(responses)
                self.tcp_targets: list[tuple[str, int]] = []
                self.tls_hostnames: list[str | None] = []
                self.sent_payloads: list[bytes] = []

            async def connect_tcp(
                self,
                host: str,
                port: int,
                timeout: float | None = None,
                local_address: str | None = None,
                socket_options: Any = None,
            ) -> httpcore.AsyncNetworkStream:
                del timeout, local_address, socket_options
                self.tcp_targets.append((host, port))
                return _Stream(
                    self._responses.pop(0),
                    self.tls_hostnames.append,
                    self.sent_payloads.append,
                )

            async def connect_unix_socket(
                self,
                path: str,
                timeout: float | None = None,
                socket_options: Any = None,
            ) -> httpcore.AsyncNetworkStream:
                del path, timeout, socket_options
                raise AssertionError("不应调用 connect_unix_socket")

            async def sleep(self, seconds: float) -> None:
                del seconds
                return None

        b23_calls = 0

        def _rebinding_resolver(host: str, port: int) -> list[str]:
            nonlocal b23_calls
            del port
            if host == "b23.tv":
                b23_calls += 1
                return ["93.184.216.34"] if b23_calls == 1 else ["10.0.0.8"]
            if host == "www.bilibili.com":
                return ["1.1.1.1"]
            return ["127.0.0.1"]

        hop1 = (
            b"HTTP/1.1 302 Found\r\n"
            b"Location: https://www.bilibili.com/video/BV1AB411c7mD\r\n"
            b"Content-Length: 0\r\n\r\n"
        )
        hop2 = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
        backend = _Backend([hop1, hop2])

        with patch("socket.getaddrinfo", side_effect=AssertionError("不得回落系统默认 DNS")):
            expanded_ok = await expand_b23_url(
                "https://b23.tv/Safe123",
                http_client=None,
                resolver=_rebinding_resolver,
                network_backend=backend,
            )
            self.assertEqual(expanded_ok, "https://www.bilibili.com/video/BV1AB411c7mD")
            self.assertEqual(backend.tcp_targets, [("93.184.216.34", 443), ("1.1.1.1", 443)])
            self.assertEqual(backend.tls_hostnames, ["b23.tv", "www.bilibili.com"])

            # 第 2 次展开时 b23.tv 变脸为 10.0.0.8，必须在 connect_tcp 前拦截
            expanded_rebound = await expand_b23_url(
                "https://b23.tv/Safe123",
                http_client=None,
                resolver=_rebinding_resolver,
                network_backend=backend,
            )
            self.assertIsNone(expanded_rebound)
            self.assertEqual(backend.tcp_targets, [("93.184.216.34", 443), ("1.1.1.1", 443)])

    async def test_browse_by_topic_returns_budget_blocked_without_penalizing_candidate(
        self,
    ) -> None:
        from core.token_budget import BudgetDecision, TokenBudgetExceeded

        class _BudgetBlockedLLM:
            def __init__(self) -> None:
                self.raise_flags: list[bool] = []

            async def generate_structured_json(self, **kwargs: Any) -> Any:
                self.raise_flags.append(bool(kwargs.get("raise_on_budget_exceeded")))
                raise TokenBudgetExceeded(
                    BudgetDecision(
                        allowed=False,
                        reason="budget_blocked_background",
                        claim_id="claim.test",
                        local_date="2027-01-01",
                        remaining_tokens=100,
                    )
                )

        client = _FakeVideoSourceClient()
        llm = _BudgetBlockedLLM()
        skill = VideoWatcherSkill(llm=llm, client=client)
        outcome = await skill.browse_by_topic("演示", limit=5)

        self.assertEqual(llm.raise_flags, [True])
        self.assertEqual(outcome.status, BrowseStatus.BUDGET_BLOCKED)
        self.assertEqual(outcome.error_category, "budget_blocked_background")
        assert outcome.report is not None
        self.assertFalse(outcome.report.analysis_succeeded)
        self.assertEqual(outcome.report.budget_blocked_reason, "budget_blocked_background")
        self.assertNotIn("budget_blocked_reason", outcome.report.to_cache_payload())
        self.assertEqual(skill._candidate_failures, {})


if __name__ == "__main__":
    unittest.main()
