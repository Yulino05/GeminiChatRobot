"""v0.5.4 板块 C（Phase 2）0 Token 反重复引擎、识图 minimal 思考、长视频抽样热加载与重封存工具离线单测。"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import tests  # noqa: F401
from core.brain import BotBrain
from core.config import BASE_DIR, STICKERS_DIR, Settings
from core.content_assets import StickerManager, extract_sticker_tag
from core.identifiers import ExternalMessageId, ExternalMessageIdInput
from core.llm import ChatReplyResult, ModelGateway
from core.media import PreparedImage
from core.memory import MemoryStore, StoredMessage
from core.persona import DEFAULT_CUE_POOL, InstanceManager
from core.protocol import AdapterCapabilities, IncomingMessage, PlatformAdapter
from core.reply_context import extract_reply_opener
from core.reply_pipeline import (
    build_anti_repetition_hint,
    filter_recent_stickers,
)
from integrations.bilibili.client import BiliCommentItem, BiliVideoInfo
from skills.video_watcher.reader import (
    _format_objective_prompt,
    sample_long_subtitles,
)
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONA_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    close_brain_databases,
    preview_fixture_persona,
    seal_fixture_instance,
)


def _load_reseal_module():
    tool_path = BASE_DIR / "tools" / "reseal_persona.py"
    spec = importlib.util.spec_from_file_location("reseal_persona_tool", tool_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _cleanup_readonly_snapshots(tmp_root: Path) -> None:
    clear_readonly_tree(tmp_root)


class _CaptureAdapter(PlatformAdapter):
    platform_name = "qq"

    def __init__(self) -> None:
        self.capabilities = AdapterCapabilities(
            supports_proactive=True,
            proactive_window_hours=None,
            supports_markdown=False,
            is_public_channel=False,
        )
        self.sent_texts: list[tuple[str, str, bool]] = []

    async def send_text(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        self.sent_texts.append((target_id, text, is_private))
        return str(7000 + len(self.sent_texts))

    async def send_image(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Any = (),
    ) -> ExternalMessageId | None:
        return None


def _msg(role: str, content: str, idx: int = 1) -> StoredMessage:
    return StoredMessage(
        id=idx,
        session_id="qq:group:100001",
        message_id=str(100 + idx),
        user_id="qq:user:999999" if role == "assistant" else "qq:user:20001",
        nickname="极其猫" if role == "assistant" else "群友",
        role=role,
        content=content,
        image_urls=[],
        image_caption="",
        created_at=1_700_000_000 + idx * 10,
    )


class TestReplyAntiRepeatAndRefinement(unittest.TestCase):
    """覆盖 v0.5.4 Phase 2 全部 5 类离线验收项。"""

    def test_extract_opener_anti_repeat_hint_and_sticker_filter(self) -> None:
        # 1. extract_reply_opener
        self.assertEqual(extract_reply_opener("好家伙，这波直接起飞"), "好家伙")
        self.assertEqual(extract_reply_opener("[表情:偷笑吃瓜] 啊这！居然还能这样"), "啊这")
        self.assertEqual(extract_reply_opener("今天天气不错呢"), "今天天")
        self.assertEqual(extract_reply_opener("[表情:元气招手]"), "")

        # 2. build_anti_repetition_hint：空历史返回空串；连续 3 条喵/捏/~ 触发去尾词提醒
        self.assertEqual(build_anti_repetition_hint([]), "")
        history = [
            _msg("user", "看看这个", 1),
            _msg("assistant", "好家伙，这也太离谱了喵", 2),
            _msg("assistant", "好家伙！真有你的捏", 3),
            _msg("assistant", "啊这，有点离谱~", 4),
        ]
        hint = build_anti_repetition_hint(history, scan_limit=5)
        self.assertIn("[避重]", hint)
        self.assertIn("好家伙", hint)
        self.assertIn("啊这", hint)
        self.assertIn("喵/捏/~", hint)

        # 3. filter_recent_stickers：过滤近期标签，全滤空时安全回退原池
        sticker_history = [
            _msg("assistant", "笑死 [已发图:偷笑吃瓜]", 1),
            _msg("assistant", "绝了 [已发图:翻白眼]", 2),
        ]
        filtered = filter_recent_stickers(
            ["偷笑吃瓜", "翻白眼", "星星眼"],
            sticker_history,
            window=3,
        )
        self.assertEqual(filtered, ["星星眼"])

        fallback = filter_recent_stickers(
            ["偷笑吃瓜", "翻白眼"],
            sticker_history,
            window=3,
        )
        self.assertEqual(fallback, ["偷笑吃瓜", "翻白眼"])

    def test_reader_long_subtitle_sampling_desc_500_and_hot_prompt_reload(self) -> None:
        # 1. 长字幕 > 3500 字均匀抽取：前 1400 + 中段 1100 + 尾段 1000
        head_part = "A" * 1400
        mid_pad1 = "B" * 600
        mid_core = "M" * 1100
        mid_pad2 = "C" * 600
        tail_part = "Z" * 1000
        long_sub = head_part + mid_pad1 + mid_core + mid_pad2 + tail_part
        self.assertGreater(len(long_sub), 3500)

        sampled = sample_long_subtitles(long_sub)
        self.assertTrue(sampled.startswith("A" * 100))
        self.assertIn("M" * 100, sampled)
        self.assertTrue(sampled.endswith("Z" * 100))
        self.assertIn("中段抽样", sampled)
        self.assertIn("尾段抽样", sampled)

        # 短字幕原样保留
        short_sub = "短字幕内容" * 10
        self.assertEqual(sample_long_subtitles(short_sub), short_sub)

        # 2. 简介 500 字上限 + 热加载 prompts/skills/video_watcher.md
        with tempfile.TemporaryDirectory() as tmp:
            custom_prompt = Path(tmp) / "video_watcher.md"
            custom_prompt.write_text(
                "CUSTOM_HOT_TEMPLATE\n标题={title}\n作者={author}\n分区={tname}\n"
                "时长={duration_sec}\n简介={description}\n字幕={subtitles_block}\n热评={comments_block}",
                encoding="utf-8",
            )
            desc_600 = "D" * 490 + "END500XXXX" + "Y" * 100
            info = BiliVideoInfo(
                bvid="BV1SAMPLE0001",
                aid=12345,
                cid=67890,
                title="长视频测试",
                author="测试UP",
                tname="科技",
                duration_sec=1800,
                description=desc_600,
            )
            rendered = _format_objective_prompt(
                info,
                [long_sub],
                [BiliCommentItem(rpid=1, author="路人甲", content="热评一", likes=99)],
                prompt_path=custom_prompt,
            )
            self.assertIn("CUSTOM_HOT_TEMPLATE", rendered)
            # 确认前 500 字保留（490 个 D + END500XXXX），第 501 字起被截断
            self.assertIn("END500XXXX", rendered)
            self.assertNotIn("Y" * 10, rendered)

            # 热修改文件立即生效
            custom_prompt.write_text(
                "UPDATED_HOT_V2 {title} {author} {tname} {duration_sec} {description} {subtitles_block} {comments_block}",
                encoding="utf-8",
            )
            rendered2 = _format_objective_prompt(info, ["简短字幕"], [], prompt_path=custom_prompt)
            self.assertTrue(rendered2.startswith("UPDATED_HOT_V2"))

    def test_describe_images_forces_minimal_thinking_level(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            env_path = tmp_root / ".env"
            env_path.write_text("", encoding="utf-8")
            cfg = Settings(
                env_path=env_path,
                runtime_dir=tmp_root / "runtime",
                logs_dir=tmp_root / "logs",
                instances_dir=tmp_root / "instances",
                personas_dir=FIXTURE_PERSONAS_DIR,
            )
            cfg.gemini_api_key = "test-key"
            cfg.gemini_model = "gemini-helium"
            cfg.gemini_bg_thinking_level = "medium"

            store = MemoryStore(tmp_root / "budget.db")
            try:
                llm = ModelGateway(cfg, budget_store=store.token_budget)
                captured_configs: list[Any] = []

                async def _fake_generate_content(*, model: str, contents: Any, config: Any) -> Any:
                    captured_configs.append((model, config))
                    return SimpleNamespace(text="一只猫猫表情包")

                fake_client = SimpleNamespace(
                    aio=SimpleNamespace(
                        models=SimpleNamespace(generate_content=_fake_generate_content)
                    )
                )
                object.__setattr__(llm, "_get_client", lambda: fake_client)

                img = PreparedImage(
                    data=b"\xff\xd8\xff\xd9",
                    mime_type="image/jpeg",
                    source_url="https://example.com/a.jpg",
                    sha256="abc123",
                )
                desc = asyncio.run(llm.describe_images([img], session_id="qq:group:100001"))
                self.assertEqual(desc, "一只猫猫表情包")
                self.assertEqual(len(captured_configs), 1)
                _model, gen_cfg = captured_configs[0]
                self.assertIsNotNone(gen_cfg.thinking_config)
                level_val = str(gen_cfg.thinking_config.thinking_level).lower()
                self.assertIn("minimal", level_val)
            finally:
                store.close()

    def test_real_sqlite_pipeline_fixed_prefix_byte_identical_and_dynamic_tail_anti_repeat(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            brain: BotBrain | None = None
            try:
                instances_dir = tmp_root / "instances"
                env_path = tmp_root / ".env"
                env_path.write_text("", encoding="utf-8")
                seal_fixture_instance(instances_dir)

                cfg = Settings(
                    env_path=env_path,
                    runtime_dir=tmp_root / "runtime",
                    logs_dir=tmp_root / "logs",
                    instances_dir=instances_dir,
                    personas_dir=FIXTURE_PERSONAS_DIR,
                )
                cfg.active_instance_id = FIXTURE_INSTANCE_ID
                cfg.allowed_groups = {"qq:group:100001"}
                cfg.owner_users = {"qq:user:10001"}
                cfg.admin_users = {"qq:user:10001"}
                cfg.bot_name = "极其猫"
                cfg.bot_aliases = ["极其猫", "暮暮"]
                cfg.command_prefix = "暮暮"
                cfg.random_reply_probability = 0.0
                cfg.group_cooldown_seconds = 0.0
                cfg.at_cooldown_seconds = 0.0
                cfg.reply_delay_range = (0.0, 0.0)
                cfg.followup_delay_range = (0.0, 0.0)
                cfg.message_debounce_seconds = 0.01
                cfg.followup_debounce_seconds = 0.01
                cfg.enable_reply_anti_repeat = True
                cfg.reply_anti_repeat_window = 5

                brain = BotBrain(cfg)
                adapter = _CaptureAdapter()
                llm_invocations: list[dict[str, Any]] = []

                async def _fake_chat_reply(**kwargs: Any) -> ChatReplyResult:
                    llm_invocations.append(
                        {
                            "system_instruction_override": kwargs.get(
                                "system_instruction_override", ""
                            ),
                            "dynamic_tail_cue": kwargs.get("dynamic_tail_cue", ""),
                        }
                    )
                    return ChatReplyResult(
                        text="直接接话没毛病", thinking_level="low", latency_sec=0.02
                    )

                async def _run() -> None:
                    try:
                        now_ts = int(time.time()) - 30
                        # 第 1 轮（无历史机器人回复）
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id="qq:group:100001",
                                target_id="100001",
                                user_id="qq:user:10001",
                                self_id="qq:user:999999",
                                message_id=8101,
                                nickname="主公",
                                text="暮暮 聊聊今天",
                                display_content="暮暮 聊聊今天",
                                is_private=False,
                                is_at_bot=True,
                                created_at=now_ts,
                            ),
                            adapter,
                        )
                        await asyncio.sleep(0.08)

                        # 写入 3 条「好家伙，...喵」历史到真实 SQLite（紧邻当前时间线）
                        cur_ts = int(time.time())
                        for idx in range(3):
                            brain.memory.save_message(
                                session_id="qq:group:100001",
                                message_id=8200 + idx,
                                user_id="qq:user:999999",
                                nickname="极其猫",
                                role="assistant",
                                content=f"好家伙，这也太离谱了吧第{idx + 1}次喵",
                                created_at=cur_ts + idx,
                            )

                        # 第 2 轮（应命中动态尾部避重，但固定前缀必须与第 1 轮字节级完全一致）
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id="qq:group:100001",
                                target_id="100001",
                                user_id="qq:user:10001",
                                self_id="qq:user:999999",
                                message_id=8301,
                                nickname="主公",
                                text="暮暮 再说说这个",
                                display_content="暮暮 再说说这个",
                                is_private=False,
                                is_at_bot=True,
                                created_at=cur_ts + 5,
                            ),
                            adapter,
                        )
                        await asyncio.sleep(0.08)

                        self.assertEqual(len(llm_invocations), 2)
                        p1 = llm_invocations[0]["system_instruction_override"]
                        p2 = llm_invocations[1]["system_instruction_override"]
                        self.assertEqual(p1.encode("utf-8"), p2.encode("utf-8"))
                        self.assertNotIn("[避重]", p2)

                        tail2 = llm_invocations[1]["dynamic_tail_cue"]
                        self.assertIn("[避重]", tail2)
                        self.assertIn("好家伙", tail2)
                        self.assertIn("喵/捏/~", tail2)
                    finally:
                        await brain.shutdown()

                with patch.object(brain.llm, "chat_reply_with_tools", new=_fake_chat_reply):
                    asyncio.run(_run())
            finally:
                close_brain_databases(brain)
                _cleanup_readonly_snapshots(tmp_root)

    def test_reseal_persona_tool_dry_run_and_lossless_memory_db(self) -> None:
        reseal_mod = _load_reseal_module()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            try:
                personas_dir = tmp_root / "personas"
                instances_dir = tmp_root / "instances"
                shutil.copytree(
                    FIXTURE_PERSONAS_DIR / FIXTURE_PERSONA_ID,
                    personas_dir / FIXTURE_PERSONA_ID,
                )

                mgr = InstanceManager(personas_dir, instances_dir)
                initial = mgr.seal(FIXTURE_PERSONA_ID, FIXTURE_INSTANCE_ID)

                # 模拟已存在的 memory.db，校验重封存前后字节级零改动
                mem_db = initial.instance_dir / "memory.db"
                mem_db.write_bytes(b"SQLITE_MOCK_BINARY_BYTES_0123456789")
                db_hash_before = hashlib.sha256(mem_db.read_bytes()).hexdigest()

                # 修改临时蓝图内容
                persona_file = personas_dir / FIXTURE_PERSONA_ID / "persona.md"
                persona_file.write_text(
                    persona_file.read_text(encoding="utf-8") + "\n- 测试重封存新增习惯\n",
                    encoding="utf-8",
                )

                # 1. --dry-run 不落盘修改
                dry_res = reseal_mod.reseal_persona(
                    persona_id=FIXTURE_PERSONA_ID,
                    instance_id=FIXTURE_INSTANCE_ID,
                    personas_dir=personas_dir,
                    instances_dir=instances_dir,
                    dry_run=True,
                )
                self.assertTrue(dry_res["dry_run"])
                self.assertTrue(dry_res["changed"])
                self.assertEqual(mgr.verify_snapshot(FIXTURE_INSTANCE_ID).sha256, initial.sha256)

                # 2. 正式重封存 -> verify_snapshot 通过且 memory.db 零改动
                real_res = reseal_mod.reseal_persona(
                    persona_id=FIXTURE_PERSONA_ID,
                    instance_id=FIXTURE_INSTANCE_ID,
                    personas_dir=personas_dir,
                    instances_dir=instances_dir,
                    dry_run=False,
                )
                self.assertFalse(real_res["dry_run"])
                self.assertTrue(real_res["changed"])
                self.assertNotEqual(real_res["new_sha256"], initial.sha256)
                verified = mgr.verify_snapshot(FIXTURE_INSTANCE_ID)
                self.assertEqual(verified.sha256, real_res["new_sha256"])

                db_hash_after = hashlib.sha256(mem_db.read_bytes()).hexdigest()
                self.assertEqual(db_hash_before, db_hash_after)
            finally:
                _cleanup_readonly_snapshots(tmp_root)

    def test_sticker_bucket_catalog_rule_buckets_low_weight_and_direct_alias(self) -> None:
        sm = StickerManager(STICKERS_DIR)
        # 日常候选仅暴露 14 个核心情绪桶，不含 `_` 前缀规则触发桶
        daily_labels = sm.list_available_categories(include_rule_buckets=False)
        all_labels = sm.list_available_categories(include_rule_buckets=True)
        self.assertEqual(len(daily_labels), 14)
        self.assertEqual(len(all_labels), 17)
        self.assertTrue(all(not lbl.startswith("_") for lbl in daily_labels))
        self.assertIn("_困了晚安", all_labels)
        self.assertIn("_冷热体感", all_labels)
        self.assertIn("_特殊场景", all_labels)

        # 规则触发桶按语境 0 Token 激活
        self.assertIn("_困了晚安", sm.match_rule_bucket_labels("好困，先睡了晚安"))
        self.assertIn("_冷热体感", sm.match_rule_bucket_labels("今天好热开空调吧"))
        self.assertIn("_特殊场景", sm.match_rule_bucket_labels("谢谢老板发红包"))
        self.assertEqual(sm.match_rule_bucket_labels("普通聊天内容"), [])

        # 动作工具编号/旧标签仍精确命中原单张图
        p24 = sm.pick_sticker("24")
        self.assertIsNotNone(p24)
        assert p24 is not None
        self.assertIn("24_气到消音", p24.name)

        p10 = sm.pick_sticker("馋哭想吃")
        self.assertIsNotNone(p10)
        assert p10 is not None
        self.assertIn("10_馋哭想吃", p10.name)

        # low_ 前缀降权校验：抽样统计中 low_65_遇见讨厌.png 显著少于普通图
        sm_tmp = StickerManager(STICKERS_DIR)
        counts = {"low": 0, "normal": 0}
        for _ in range(300):
            sm_tmp._last_picked.clear()
            picked = sm_tmp.pick_sticker("炸毛")
            assert picked is not None
            if picked.stem.startswith("low_"):
                counts["low"] += 1
            else:
                counts["normal"] += 1
        self.assertGreater(counts["normal"], counts["low"] * 3)

        # 同时兼容 [sticker:标签名] 与 [表情:标签名] 解析
        clean1, tag1 = extract_sticker_tag(
            "哼才没有呢 [sticker:傲娇]", daily_labels, sticker_manager=sm
        )
        self.assertEqual(clean1, "哼才没有呢")
        self.assertEqual(tag1, "傲娇")
        clean2, tag2 = extract_sticker_tag(
            "先睡啦 [sticker:_困了晚安]", all_labels, sticker_manager=sm
        )
        self.assertEqual(clean2, "先睡啦")
        self.assertEqual(tag2, "_困了晚安")

        # 冷却默认 3、库存准确计数 71 张 (14 日常 + 3 规则)、动态释义仅渲染传入子集
        self.assertEqual(sm.recent_cooldown, 3)
        self.assertEqual(sm.count_stickers(), (71, 14, 3))
        rendered_sub = StickerManager.format_candidates_for_prompt(["傲娇", "_困了晚安"])
        self.assertIn("- 傲娇：", rendered_sub)
        self.assertIn("- _困了晚安：", rendered_sub)
        self.assertNotIn("- 开心：", rendered_sub)

    def test_log_splitting_test_isolation_and_max_tone_cue_45(self) -> None:
        import logging

        import main as bot_main
        from core.persona.cue_renderer import MAX_TONE_CUE_CHARS

        # 1. MAX_TONE_CUE_CHARS 提升至 45，且默认池与夹具人设全部态势短句不超上限
        self.assertEqual(MAX_TONE_CUE_CHARS, 45)
        fixture_preset = preview_fixture_persona()
        for source_name, pool in (
            ("DEFAULT_CUE_POOL", DEFAULT_CUE_POOL),
            ("fixture_preset", fixture_preset.cue_overrides),
        ):
            for level, cues in pool.items():
                for cue in cues:
                    self.assertLessEqual(
                        len(cue),
                        MAX_TONE_CUE_CHARS,
                        msg=f"{source_name} cue[{level}] 超出 {MAX_TONE_CUE_CHARS} 字: {cue}",
                    )

        # 2. 单测环境默认不创建生产日志文件
        with tempfile.TemporaryDirectory() as tmp:
            iso_dir = Path(tmp) / "isolated_logs"
            iso_logger = logging.getLogger(f"test_log_iso_{id(self)}")
            iso_logger.handlers.clear()
            iso_logger.propagate = False
            try:
                bot_main._setup_logging(iso_dir, target_logger=iso_logger)
                self.assertFalse(iso_dir.exists())
            finally:
                for h in list(iso_logger.handlers):
                    h.close()
                    iso_logger.removeHandler(h)

        # 3. 显式启用文件日志时按 bot.log / error.log / http.log 精准三分流
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp) / "prod_logs"
            split_logger = logging.getLogger(f"test_log_split_{id(self)}")
            split_logger.handlers.clear()
            split_logger.propagate = False
            try:
                bot_main._setup_logging(
                    logs_dir, enable_file_handlers=True, target_logger=split_logger
                )
                for rec in (
                    logging.LogRecord(
                        "jiqimao.brain", logging.INFO, __file__, 1, "业务回复正常", (), None
                    ),
                    logging.LogRecord(
                        "httpx", logging.INFO, __file__, 2, "GET /x/msgfeed/at 200", (), None
                    ),
                    logging.LogRecord(
                        "jiqimao.adapter.bilibili",
                        logging.WARNING,
                        __file__,
                        3,
                        "HTTP 412 风控熔断",
                        (),
                        None,
                    ),
                ):
                    split_logger.handle(rec)
                for h in list(split_logger.handlers):
                    h.flush()
            finally:
                for h in list(split_logger.handlers):
                    h.close()
                    split_logger.removeHandler(h)

            bot_txt = (logs_dir / "bot.log").read_text(encoding="utf-8")
            err_txt = (logs_dir / "error.log").read_text(encoding="utf-8")
            http_txt = (logs_dir / "http.log").read_text(encoding="utf-8")

            self.assertIn("业务回复正常", bot_txt)
            self.assertIn("HTTP 412 风控熔断", bot_txt)
            self.assertNotIn("GET /x/msgfeed/at 200", bot_txt)

            self.assertIn("HTTP 412 风控熔断", err_txt)
            self.assertNotIn("业务回复正常", err_txt)
            self.assertNotIn("GET /x/msgfeed/at 200", err_txt)

            self.assertIn("GET /x/msgfeed/at 200", http_txt)
            self.assertNotIn("业务回复正常", http_txt)


if __name__ == "__main__":
    unittest.main()
