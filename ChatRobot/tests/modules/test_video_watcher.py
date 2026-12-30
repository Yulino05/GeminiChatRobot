"""v0.5.0 Track B Phase 1 单元测试：B 站只读协议、WBI 签名、跨平台视频阅读与只读搜索（100% 离线 Mock）。"""

from __future__ import annotations

import io
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import httpx
from google.genai import types
from PIL import Image

import tests  # noqa: F401
from adapters.common import ReadOnlyAccessError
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
from skills.video_watcher import (
    VIDEO_REPORT_SUMMARY_SCHEMA,
    VideoWatcherReader,
    VideoWatcherSkill,
    build_keyframe_collage,
    extract_keyframes_with_ffmpeg,
)
from skills.video_watcher.protocols import (
    SourceComment,
    SourceSearchItem,
    SourceVideo,
    SourceVideoRef,
)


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
                # 1. b23.tv 短链展开
                expanded = await expand_b23_url("https://b23.tv/AbCd123", http_client)
                self.assertIn("BV1AB411c7mD", expanded or "")
                bvids = await resolve_bvids_in_text(
                    "看看 https://b23.tv/AbCd123",
                    http_client=http_client,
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
            prompt: str, schema: dict[str, Any], images: Any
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
                    async def _failing_llm(prompt: str, schema: dict[str, Any], images: Any) -> Any:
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


if __name__ == "__main__":
    unittest.main()
