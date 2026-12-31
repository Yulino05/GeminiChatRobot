"""v0.5.0 Track A 饱食度（Satiety）全链路离线 Mock 单元测试。"""

from __future__ import annotations

import asyncio
import os
import random
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image

import tests  # noqa: F401
from actions import AI_FEED_TOOL_NAME, ActionRegistry
from core.brain import BotBrain
from core.changelog_tool import ChangelogManager
from core.commands import CommandContext, CommandHandler
from core.config import (
    DIALOGUE_CUE_TEMPLATE_PATH,
    FOODS_PATH,
    PROACTIVE_PROMPT_PATH,
    Settings,
)
from core.content_assets import (
    CatchphraseManager,
    FoodLexiconManager,
    MemeManager,
    StickerManager,
)
from core.identifiers import ExternalMessageId, ExternalMessageIdInput
from core.llm import ChatReplyResult, ToolCallRequest
from core.memory import (
    LATEST_SCHEMA_VERSION,
    MemoryStore,
    apply_migrations,
    get_schema_version,
)
from core.pacing import DynamicInterjectionTracker, MessageDebouncer
from core.persona import (
    DEFAULT_CUE_POOL,
    MAX_GROUP_WINDOW_MOOD_DELTA,
    MAX_TONE_CUE_CHARS,
    DialogueCueRenderer,
    LifecycleScheduler,
    PhysicalSignal,
    StateEngine,
    get_satiety_label,
)
from core.protocol import AdapterCapabilities, IncomingMessage, PlatformAdapter
from skills import SkillRegistry
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    make_test_env,
    preview_fixture_persona,
    seal_fixture_instance,
)


class _FakeAdapter(PlatformAdapter):
    platform_name = "qq"

    def __init__(self, capabilities: AdapterCapabilities | None = None) -> None:
        self.capabilities = capabilities or AdapterCapabilities(
            supports_proactive=True,
            proactive_window_hours=None,
            supports_markdown=False,
            is_public_channel=False,
        )
        self.sent_texts: list[tuple[str, str, bool]] = []
        self.sent_images: list[tuple[str, str, bool]] = []

    async def send_text(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        self.sent_texts.append((target_id, text, is_private))
        return str(1000 + len(self.sent_texts))

    async def send_image(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Any = (),
    ) -> ExternalMessageId | None:
        self.sent_images.append((target_id, image_path.name, is_private))
        return str(2000 + len(self.sent_images))

    async def run_forever(self) -> None:
        return None


class TestSatiety(unittest.IsolatedAsyncioTestCase):
    def _make_engine(
        self,
        tmp_dir: str,
        *,
        seed: int = 42,
        enable_satiety: bool = True,
        decay_per_hour: float = 8.0,
    ) -> tuple[MemoryStore, StateEngine, Any]:
        preset = preview_fixture_persona(Path(tmp_dir) / "instances")
        store = MemoryStore(Path(tmp_dir) / "memory.db")
        try:
            engine = StateEngine(
                store.db,
                knobs=preset.knobs,
                cue_overrides=preset.cue_overrides,
                rng=random.Random(seed),
                enable_satiety=enable_satiety,
                satiety_decay_per_hour=decay_per_hour,
            )
            return store, engine, preset
        except Exception:
            store.close()
            raise

    # 1. schema v5 原生包含饱食度字段且幂等初始化无损数据
    def test_v5_schema_includes_satiety_columns_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "satiety_v5.db"
            store = MemoryStore(db_path)
            try:
                self.assertGreaterEqual(LATEST_SCHEMA_VERSION, 6)
                self.assertEqual(get_schema_version(store.db.conn), LATEST_SCHEMA_VERSION)
                # 重复执行迁移必须幂等无异常
                self.assertEqual(apply_migrations(store.db.conn), LATEST_SCHEMA_VERSION)
                self.assertEqual(apply_migrations(store.db.conn), LATEST_SCHEMA_VERSION)

                cols = {
                    str(r[1])
                    for r in store.db.conn.execute("PRAGMA table_info(global_state)").fetchall()
                }
                for col in ("satiety", "last_fed_at", "last_food", "satiety_updated_at"):
                    self.assertIn(col, cols)

                engine = StateEngine(store.db)
                st = engine.get_state()
                self.assertAlmostEqual(st.satiety, 70.0)
                self.assertEqual(st.satiety_updated_at, 0)
                engine.apply_satiety_decay(st, 1_700_100_000, local_hour=14)
                self.assertAlmostEqual(st.satiety, 70.0)
                self.assertEqual(st.satiety_updated_at, 1_700_100_000)
            finally:
                store.close()

    # 2. 常规 / 饭点 / 休眠三段衰减速率与 [0, 100] 钳制
    def test_three_tier_satiety_decay_rates_and_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, engine, _ = self._make_engine(td, decay_per_hour=8.0)
            try:
                base_ts = 1_700_000_000

                # 常规清醒时段（14:00，1.0x）：2 小时 -16.0
                st = engine.get_state()
                st.satiety = 70.0
                st.satiety_updated_at = base_ts
                engine.apply_satiety_decay(st, base_ts + 7200, local_hour=14)
                self.assertAlmostEqual(st.satiety, 54.0, places=3)

                # 饭点时段（12:00，1.25x）：2 小时 -20.0
                st.satiety = 70.0
                st.satiety_updated_at = base_ts
                engine.apply_satiety_decay(st, base_ts + 7200, local_hour=12)
                self.assertAlmostEqual(st.satiety, 50.0, places=3)

                # 休眠时段（03:00，0.35x）：2 小时 -5.6
                st.satiety = 70.0
                st.satiety_updated_at = base_ts
                engine.apply_satiety_decay(st, base_ts + 7200, local_hour=3)
                self.assertAlmostEqual(st.satiety, 64.4, places=3)

                # 长离线边界钳制到 0.0，绝不产生负数
                st.satiety = 10.0
                st.satiety_updated_at = base_ts
                engine.apply_satiety_decay(st, base_ts + 24 * 3600, local_hour=15)
                self.assertEqual(st.satiety, 0.0)
                self.assertEqual(get_satiety_label(st.satiety), "饿扁了")
            finally:
                store.close()

    # 3. 食物词典命中、别名匹配、未知兜底、黑暗料理负情绪、热重载
    def test_food_lexicon_matching_fallback_and_hot_reload(self) -> None:
        mgr_default = FoodLexiconManager(FOODS_PATH)
        self.assertGreaterEqual(len(mgr_default.load_entries()), 10)

        fish = mgr_default.resolve_food("烤鱼干")
        self.assertTrue(fish.matched_from_lexicon)
        self.assertEqual(fish.name, "小鱼干")
        self.assertGreater(fish.satiety_delta, 0)
        self.assertGreater(fish.mood_delta, 0)

        dark = mgr_default.resolve_food("仰望星空")
        self.assertTrue(dark.matched_from_lexicon)
        self.assertEqual(dark.name, "黑暗料理")
        self.assertLess(dark.mood_delta, 0)

        unknown = mgr_default.resolve_food("星际特调能量棒")
        self.assertFalse(unknown.matched_from_lexicon)
        self.assertEqual(unknown.name, "星际特调能量棒")
        self.assertEqual(unknown.satiety_delta, FoodLexiconManager.DEFAULT_SATIETY_DELTA)
        self.assertEqual(unknown.mood_delta, FoodLexiconManager.DEFAULT_MOOD_DELTA)

        # 热修改 foods.txt 无需重启立即生效
        with tempfile.TemporaryDirectory() as td:
            food_file = Path(td) / "foods.txt"
            food_file.write_text("测试布丁/布丁 | 20 | 3 | 软乎乎的布丁~\n", encoding="utf-8")
            mgr = FoodLexiconManager(food_file)
            self.assertEqual(mgr.resolve_food("布丁").satiety_delta, 20.0)

            food_file.write_text("测试布丁/布丁 | 33 | 4 | 超级加倍布丁！\n", encoding="utf-8")
            # 强制变更 mtime/size 触发缓存失效
            os.utime(food_file, (time.time() + 2, time.time() + 2))
            updated = mgr.resolve_food("布丁")
            self.assertEqual(updated.satiety_delta, 33.0)
            self.assertIn("超级加倍", updated.reaction)

    # 4. satiety >= 95 吃撑拦截 + 单群时间窗情绪限幅
    def test_stuffed_rejection_and_group_window_mood_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, engine, _ = self._make_engine(td)
            try:
                base_ts = 1_700_000_000
                st = engine.get_state()
                st.mood_slow = 50.0
                st.mood_fast = 0.0
                st.satiety = 96.0
                st.satiety_updated_at = base_ts
                engine.save_state(st)

                # >=95 拒绝继续进食，不涨饱食度也不涨情绪
                res_full = engine.feed(
                    "小鱼干",
                    22.0,
                    4.0,
                    session_id="qq:group:100001",
                    now_ts=base_ts + 5,
                    local_hour=14,
                )
                self.assertFalse(res_full.accepted)
                self.assertEqual(res_full.rejected_reason, "stuffed")
                self.assertAlmostEqual(engine.get_state().mood, 50.0, places=2)

                # 连续投喂刷 mood 必须受 MAX_GROUP_WINDOW_MOOD_DELTA 限幅保护
                st = engine.get_state()
                st.mood_slow = 50.0
                st.mood_fast = 0.0
                st.satiety = 10.0
                st.satiety_updated_at = base_ts + 10
                engine.save_state(st)

                mood_start = engine.get_state().mood
                for i in range(6):
                    res = engine.feed(
                        f"零食{i}",
                        10.0,
                        4.0,
                        session_id="qq:group:100001",
                        now_ts=base_ts + 15 + i * 5,
                        local_hour=14,
                    )
                    self.assertTrue(res.accepted)

                after = engine.get_state()
                self.assertLessEqual(after.mood - mood_start, MAX_GROUP_WINDOW_MOOD_DELTA + 0.1)
                self.assertAlmostEqual(after.satiety, 70.0, delta=0.5)
            finally:
                store.close()

    # 5. 正常区间不改态势短句、极端饥饿/撑到短句严守 <= 40 字且不污染固定前缀
    def test_tone_cue_normal_unchanged_extreme_within_40_and_fixed_prefix_pure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, engine, preset = self._make_engine(td, seed=7)
            try:
                renderer = DialogueCueRenderer(DIALOGUE_CUE_TEMPLATE_PATH)
                prefix_before = renderer.render_fixed_prefix(preset)
                base_ts = 1_700_000_000

                # 正常饱食度（60）：输出完全属于原有 P7 池
                st = engine.get_state()
                st.satiety = 60.0
                st.satiety_updated_at = base_ts
                st.energy = 80.0
                st.social_battery = 80.0
                st.mood_slow = 65.0
                st.mood_fast = 0.0
                engine.save_state(st)

                normal_sig = PhysicalSignal(
                    session_id="qq:group:100001",
                    user_id="qq:user:20001",
                    text="今天天气不错",
                    now_ts=base_ts + 10,
                    local_hour=14,
                )
                normal_cue = engine.synthesize_tone_cue(normal_sig)
                self.assertEqual(normal_cue.level, "P7")
                expected_p7 = set(preset.cue_overrides.get("P7") or DEFAULT_CUE_POOL["P7"])
                self.assertIn(normal_cue.synthesized_tone_cue, expected_p7)

                # 饿扁了（<20）且非 P1：触发饥饿体感短句且 <= 40 字
                st = engine.get_state()
                st.satiety = 12.0
                st.satiety_updated_at = base_ts + 10
                engine.save_state(st)
                hungry_cue = engine.synthesize_tone_cue(normal_sig)
                self.assertIn("hungry", hungry_cue.cue_id)
                self.assertLessEqual(len(hungry_cue.synthesized_tone_cue), MAX_TONE_CUE_CHARS)

                # P1 极度犯困优先级高于饥饿：不覆盖 P1
                st = engine.get_state()
                st.energy = 15.0
                st.activity_mode = "休眠"
                engine.save_state(st)
                p1_cue = engine.synthesize_tone_cue(
                    PhysicalSignal(
                        session_id="qq:dm:10001",
                        user_id="qq:user:10001",
                        text="在吗",
                        now_ts=base_ts + 20,
                        local_hour=3,
                        is_owner_dm=True,
                    )
                )
                self.assertEqual(p1_cue.level, "P1")
                self.assertNotIn("hungry", p1_cue.cue_id)

                # 刚吃撑（>=95 且 <= 30 分钟内）：触发饱腹短句且 <= 40 字
                st = engine.get_state()
                st.energy = 85.0
                st.social_battery = 85.0
                st.activity_mode = "活跃"
                st.satiety = 98.0
                st.last_fed_at = base_ts + 30
                st.last_food = "绝密私聊小鱼干"
                st.satiety_updated_at = base_ts + 30
                engine.save_state(st)
                stuffed_cue = engine.synthesize_tone_cue(
                    PhysicalSignal(
                        session_id="qq:group:100002",
                        user_id="qq:user:20002",
                        text="晚上干嘛",
                        now_ts=base_ts + 300,
                        local_hour=15,
                    )
                )
                self.assertIn("stuffed", stuffed_cue.cue_id)
                self.assertLessEqual(len(stuffed_cue.synthesized_tone_cue), MAX_TONE_CUE_CHARS)
                # 跨群不泄漏喂食食物/投喂者诱因
                self.assertNotIn("绝密私聊", stuffed_cue.synthesized_tone_cue)

                # 公开只读渠道绝不注入私有投喂体感
                pub_cue = engine.synthesize_tone_cue(
                    PhysicalSignal(
                        session_id="bilibili:group:99999",
                        user_id="bilibili:user:88888",
                        text="视频不错",
                        now_ts=base_ts + 310,
                        local_hour=15,
                        is_public_channel=True,
                    )
                )
                self.assertTrue(pub_cue.cue_id.startswith(f"{pub_cue.level}_pub_"))
                self.assertNotIn("stuffed", pub_cue.cue_id)

                # 固定前缀跨轮字节级一致，不含任何饱食度数字
                prefix_after = renderer.render_fixed_prefix(preset)
                self.assertEqual(prefix_before.encode("utf-8"), prefix_after.encode("utf-8"))
                self.assertNotIn("饱食度", prefix_after)
            finally:
                store.close()

    # 6. /投喂 指令、/状态（7 项精简）与 /详细状态 输出校验
    async def test_feed_command_and_status_panels(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "BOT_NAME=极其猫\nCOMMAND_PREFIX=暮暮\nOWNER_QQ=10001\n"
                "ALLOWED_GROUPS=100001\nENABLE_SATIETY=true\nSATIETY_DECAY_PER_HOUR=8.0\n",
                encoding="utf-8",
            )
            cl_path = root / "CHANGELOG.md"
            cl_path.write_text("## v0.4.3 | 2026-12-25 | 测试版本\n- 测试条目\n", encoding="utf-8")
            cfg = Settings(
                env_path=env_path,
                changelog_path=cl_path,
                foods_path=FOODS_PATH,
                instances_dir=root / "instances",
            )
            store, engine, _ = self._make_engine(td)
            replies: list[str] = []

            async def _send_text(**kwargs: Any) -> int:
                replies.append(str(kwargs.get("text", "")))
                return len(replies)

            try:
                handler = CommandHandler(
                    cfg=cfg,
                    memory=store,
                    llm=type(
                        "_StubLLM",
                        (),
                        {
                            "error_reporter": type(
                                "_ER", (), {"total_errors": 0, "last_event": None}
                            )()
                        },
                    )(),
                    skills=SkillRegistry(),
                    stickers=StickerManager(root / "stickers"),
                    catchphrases=CatchphraseManager(root / "cp.txt"),
                    memes=MemeManager(root / "memes.txt"),
                    interjection=DynamicInterjectionTracker(),
                    debouncer=MessageDebouncer(
                        on_flush=lambda s, i: asyncio.sleep(0),
                        get_delay=lambda: 0.0,
                    ),
                    actions=ActionRegistry(),
                    growth=None,
                    owner_memory=None,
                    changelog=ChangelogManager(cl_path),
                    muted_sessions=set(),
                    send_text=_send_text,
                    get_runtime_stats=lambda: (3, 1),
                    on_reply_increment=lambda: None,
                    state_engine=engine,
                    instance_id=FIXTURE_INSTANCE_ID,
                    foods=FoodLexiconManager(FOODS_PATH),
                )

                def _ctx(
                    text: str, *, uid: str = "qq:user:20001", is_private: bool = False
                ) -> CommandContext:
                    return CommandContext(
                        session_id=("qq:dm:10001" if is_private else "qq:group:100001"),
                        target_id=("10001" if is_private else "100001"),
                        user_id=uid,
                        self_id="qq:user:99999",
                        message_id=101,
                        nickname="群友A",
                        text=text,
                        at_user_ids=[],
                        is_private=is_private,
                        is_at_bot=True,
                    )

                # 无参 /投喂 显示用法与当前档位
                self.assertTrue(await handler.handle(_ctx("暮暮 /投喂")))
                self.assertIn("用法：", replies[-1])
                self.assertIn("刚好", replies[-1])

                # 正常 /投喂 小鱼干（普通群友可用）
                self.assertTrue(await handler.handle(_ctx("暮暮 /投喂 小鱼干")))
                self.assertIn("小鱼干", replies[-1])
                self.assertIn("吃饱了", replies[-1])  # 70 + 22 = 92 -> 吃饱了

                # 再次投喂火锅 -> 92 + 42 = 100（吃撑了），第三次应被吃撑拦截
                self.assertTrue(await handler.handle(_ctx("暮暮 /投喂 火锅")))
                self.assertIn("吃撑了", replies[-1])
                self.assertTrue(await handler.handle(_ctx("暮暮 /feed 奶茶")))
                self.assertIn("吃不下了", replies[-1])

                # /帮助 包含 /投喂
                self.assertTrue(await handler.handle(_ctx("暮暮 /帮助")))
                self.assertIn("/投喂", replies[-1])

                # /状态 保持 8 项精简结构（当前情绪与当前饱食度同级，隐藏情绪/精力/社交电量数值）
                self.assertTrue(await handler.handle(_ctx("暮暮 /状态", uid="qq:user:10001")))
                status_text = replies[-1]
                bullet_lines = [ln for ln in status_text.splitlines() if ln.startswith("- ")]
                self.assertEqual(len(bullet_lines), 8)
                self.assertIn("- 当前饱食度：吃撑了", status_text)
                self.assertNotIn("社交电量", status_text)
                self.assertNotIn("精力 ", status_text)

                # /状态 详细 展示当前情绪详细数值、精确饱食度、档位、上次食物与时长
                self.assertTrue(await handler.handle(_ctx("暮暮 /状态 详细", uid="qq:user:10001")))
                detail_text = replies[-1]
                self.assertIn("- 当前情绪：", detail_text)
                self.assertIn("社交电量", detail_text)
                self.assertIn("饱食度：", detail_text)
                self.assertIn("100.0/100", detail_text)
                self.assertIn("火锅", detail_text)
                self.assertIn("刚刚", detail_text)
            finally:
                store.close()

    # 7. FeedBotAction Function Calling 端到端链路（含 BotBrain 真实回调与表情包匹配）
    async def test_feed_bot_action_function_calling_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s_dir = root / "stickers"
            s_dir.mkdir()
            for fname in (
                "10_馋哭想吃_🤤.png",
                "13_贴贴幸福_🥰.png",
                "46_嫌弃yue了_🤮.png",
                "58_达咩拒绝_🙂‍↔.png",
            ):
                Image.new("RGB", (32, 32), (240, 200, 180)).save(s_dir / fname, format="PNG")

            env_path = root / ".env"
            env_path.write_text(
                "BOT_NAME=极其猫\nCOMMAND_PREFIX=暮暮\nALLOWED_GROUPS=100001\n"
                "ENABLE_SATIETY=true\nENABLE_AI_ACTION_TOOLS=true\n"
                "REPLY_DELAY_SECONDS=0\nMESSAGE_DEBOUNCE_SECONDS=0\n",
                encoding="utf-8",
            )
            cl_path = root / "CHANGELOG.md"
            cl_path.write_text("## v0.4.3 | 2026-12-25 | 测试\n- ok\n", encoding="utf-8")
            inst_dir = root / "instances"
            brain: BotBrain | None = None
            adapter = _FakeAdapter()

            try:
                seal_fixture_instance(inst_dir)
                cfg = Settings(
                    env_path=env_path,
                    knowledge_db_path=root / "knowledge.db",
                    changelog_path=cl_path,
                    stickers_dir=s_dir,
                    foods_path=FOODS_PATH,
                    personas_dir=FIXTURE_PERSONAS_DIR,
                    instances_dir=inst_dir,
                    active_instance_id=FIXTURE_INSTANCE_ID,
                )
                brain = BotBrain(cfg)
                decls = brain.actions.get_ai_tool_declarations()
                tool_names = [d.name for d in decls]
                self.assertIn(AI_FEED_TOOL_NAME, tool_names)

                # 先将饱食度调至 50，模拟自然语言投喂「给你小鱼干」触发 Function Calling
                st = brain.state_engine.get_state()
                st.satiety = 50.0
                st.satiety_updated_at = int(time.time())
                brain.state_engine.save_state(st)

                async def _mock_chat_reply_with_tools(**kwargs: Any) -> ChatReplyResult:
                    return ChatReplyResult(
                        text="",
                        tool_calls=[
                            ToolCallRequest(
                                name=AI_FEED_TOOL_NAME,
                                args={"food_name": "小鱼干", "comment": "哇谢谢投喂小鱼干喵~"},
                            )
                        ],
                    )

                object.__setattr__(brain.llm, "chat_reply_with_tools", _mock_chat_reply_with_tools)

                msg = IncomingMessage(
                    platform="qq",
                    session_id="qq:group:100001",
                    target_id="100001",
                    user_id="qq:user:20001",
                    self_id="qq:user:99999",
                    message_id=501,
                    nickname="小王",
                    text="@极其猫 给你小鱼干",
                    display_content="@极其猫 给你小鱼干",
                    is_private=False,
                    is_at_bot=True,
                )
                await brain.handle_incoming(msg, adapter)
                await asyncio.sleep(0.9)

                after = brain.state_engine.get_state()
                expected_after = min(100.0, 50.0 + brain.foods.resolve_food("小鱼干").satiety_delta)
                self.assertAlmostEqual(after.satiety, expected_after, delta=0.5)
                self.assertEqual(after.last_food, "小鱼干")
                self.assertTrue(any("小鱼干" in txt for _, txt, _ in adapter.sent_texts))
                self.assertTrue(any("馋哭想吃" in img for _, img, _ in adapter.sent_images))

                # 吃撑（>=95）时调用 feed_bot，应婉拒并覆盖乐观 comment + 发出拒绝表情包
                after.satiety = 98.0
                brain.state_engine.save_state(after)
                tool_ctx = brain._build_action_context(
                    adapter,
                    platform="qq",
                    session_id="qq:group:100001",
                    target_id="100001",
                    user_id="qq:user:20001",
                    self_id="qq:user:99999",
                    text="再吃个炸鸡",
                    is_private=False,
                    is_at_bot=True,
                )
                res_full = await brain.actions.execute_ai_tool(
                    AI_FEED_TOOL_NAME,
                    {"food_name": "炸鸡", "comment": "太好了我全吃掉！"},
                    tool_ctx,
                )
                self.assertTrue(res_full["ok"])
                self.assertFalse(res_full["accepted"])
                self.assertIn("吃撑", res_full["reply_text"])
                self.assertNotIn("/100", res_full["reply_text"])
                self.assertIn("达咩拒绝", res_full["sticker"])

                # 热关闭 ENABLE_SATIETY 后，FeedBotAction 不再暴露 Function Declaration
                cfg.enable_satiety = False
                decls_disabled = brain.actions.get_ai_tool_declarations()
                self.assertNotIn(AI_FEED_TOOL_NAME, [d.name for d in decls_disabled])
            finally:
                if brain is not None:
                    await brain.shutdown()
                clear_readonly_tree(root)

    # 8. 主动分享门禁：satiety==0 + 休眠/低电量/退避期严格拦截；低饱食度不限饭点且全门禁通过才生成每日最多 1 条素材
    async def test_proactive_hunger_respects_all_hard_gates_and_daily_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store, engine, preset = self._make_engine(td)
            llm_calls = 0

            async def _mock_llm(prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
                nonlocal llm_calls
                llm_calls += 1
                return {
                    "hook_quality": "strong",
                    "should_send": True,
                    "message": "肚子咕咕叫啦，主人今天中午吃啥呀？",
                    "material_id": None,
                    "timeline_note": "饭点饿了问主人吃什么",
                }

            scheduler = LifecycleScheduler(
                state_engine=engine,
                timeline=store.timeline,
                preset=preset,
                prompt_path=PROACTIVE_PROMPT_PATH,
                llm_caller=_mock_llm,
                enable_satiety=True,
            )
            adapter = _FakeAdapter()
            # 固定一个本地中午 12:15 的时间戳
            noon_ts = int(datetime(2026, 12, 25, 12, 15, 0).timestamp())

            try:
                # 场景 A：satiety == 0 + 休眠时段（03:00）-> 严格拦截，0 LLM 调用
                st = engine.get_state()
                st.satiety = 0.0
                st.satiety_updated_at = noon_ts
                st.energy = 80.0
                st.social_battery = 80.0
                engine.save_state(st)

                dec_sleep = await scheduler.evaluate_and_maybe_send(
                    adapter=adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=noon_ts - 3600,
                    now_ts=noon_ts,
                    local_hour=3,
                )
                self.assertFalse(dec_sleep.sent)
                self.assertEqual(dec_sleep.blocked_reason, "sleep_hours_blocked")
                self.assertEqual(llm_calls, 0)

                # 场景 B：satiety == 0 + 低精力 -> 严格拦截
                st = engine.get_state()
                st.energy = 20.0
                st.activity_mode = "休眠"
                engine.save_state(st)
                dec_low_e = await scheduler.evaluate_and_maybe_send(
                    adapter=adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=noon_ts - 3600,
                    now_ts=noon_ts,
                    local_hour=12,
                )
                self.assertFalse(dec_low_e.sent)
                self.assertEqual(llm_calls, 0)

                # 场景 C：satiety == 0 + 退避期（consecutive_ignored 达阈值且未过退避间隔）-> 严格拦截
                st = engine.get_state()
                st.energy = 85.0
                st.social_battery = 85.0
                st.activity_mode = "活跃"
                st.consecutive_ignored = 3
                st.last_proactive_ts = noon_ts - 1800
                engine.save_state(st)
                dec_backoff = await scheduler.evaluate_and_maybe_send(
                    adapter=adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=noon_ts - 3600,
                    now_ts=noon_ts,
                    local_hour=12,
                )
                self.assertFalse(dec_backoff.sent)
                self.assertEqual(dec_backoff.blocked_reason, "cooldown_or_backoff")
                self.assertEqual(llm_calls, 0)

                # 场景 D：非饭点（15:00）+ satiety == 10 + 所有 7 项门禁全过 -> 自动补充 1 条饥饿素材并成功发送
                afternoon_ts = int(datetime(2026, 12, 25, 15, 0, 0).timestamp())
                st = engine.get_state()
                st.satiety = 10.0
                st.satiety_updated_at = afternoon_ts
                st.consecutive_ignored = 0
                st.last_proactive_ts = 0
                engine.save_state(st)

                dec_ok = await scheduler.evaluate_and_maybe_send(
                    adapter=adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=afternoon_ts - 3600,
                    now_ts=afternoon_ts,
                    local_hour=15,
                )
                self.assertTrue(dec_ok.sent)
                self.assertEqual(llm_calls, 1)
                self.assertEqual(len(adapter.sent_texts), 1)

                # 当日再次评估（即使清空冷却）：当日已发过饥饿冒泡，不再重复生成素材
                st = engine.get_state()
                st.consecutive_ignored = 0
                st.last_proactive_ts = 0
                engine.save_state(st)
                dec_dup = await scheduler.evaluate_and_maybe_send(
                    adapter=adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=afternoon_ts - 3600,
                    now_ts=afternoon_ts + 300,
                    local_hour=15,
                )
                self.assertFalse(dec_dup.sent)
                self.assertEqual(dec_dup.blocked_reason, "empty_material_pool")
                self.assertEqual(llm_calls, 1)
            finally:
                store.close()

    async def test_hunger_nudge_non_meal_hard_gates_block_without_writing_timeline(self) -> None:
        with make_test_env(enable_satiety=True) as env:
            captured_prompts: list[str] = []

            async def _llm_caller(prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
                del schema
                captured_prompts.append(prompt)
                return {
                    "hook_quality": "strong",
                    "should_send": True,
                    "message": "下午突然有点饿了，你手边有零食吗？",
                    "material_id": None,
                    "timeline_note": "饿了找主人讨零食",
                }

            scheduler = LifecycleScheduler(
                state_engine=env.engine,
                timeline=env.store.timeline,
                preset=env.preset,
                prompt_path=PROACTIVE_PROMPT_PATH,
                llm_caller=_llm_caller,
                error_cooldown_seconds=60,
                enable_satiety=True,
            )
            non_meal_ts = int(datetime(2026, 12, 26, 15, 30, 0).timestamp())
            env.set_active_state(non_meal_ts, satiety=10.0)

            d_sleep = await scheduler.evaluate_and_maybe_send(
                adapter=env.adapter,
                target_session_id="qq:dm:10001",
                last_chat_ts=non_meal_ts - 1800,
                now_ts=non_meal_ts,
                local_hour=3,
            )
            self.assertFalse(d_sleep.sent)
            self.assertEqual(d_sleep.blocked_reason, "sleep_hours_blocked")
            self.assertEqual(env.store.timeline.count_events(event_types=("hunger_nudge",)), 0)

            d_muted = await scheduler.evaluate_and_maybe_send(
                adapter=env.adapter,
                target_session_id="qq:dm:10001",
                last_chat_ts=non_meal_ts - 1800,
                now_ts=non_meal_ts,
                local_hour=15,
                is_muted=True,
            )
            self.assertFalse(d_muted.sent)
            self.assertEqual(d_muted.blocked_reason, "session_muted_blocked")
            self.assertEqual(env.store.timeline.count_events(event_types=("hunger_nudge",)), 0)

            st = env.engine.get_state()
            st.energy = 25.0
            st.activity_mode = "犯困"
            env.engine.save_state(st)
            d_low_e = await scheduler.evaluate_and_maybe_send(
                adapter=env.adapter,
                target_session_id="qq:dm:10001",
                last_chat_ts=non_meal_ts - 1800,
                now_ts=non_meal_ts,
                local_hour=15,
            )
            self.assertFalse(d_low_e.sent)
            self.assertEqual(d_low_e.blocked_reason, "low_energy_blocked")
            self.assertEqual(env.store.timeline.count_events(event_types=("hunger_nudge",)), 0)

            st = env.engine.get_state()
            st.energy = 85.0
            st.consecutive_ignored = 3
            st.last_proactive_ts = non_meal_ts - 1800
            env.engine.save_state(st)
            d_backoff = await scheduler.evaluate_and_maybe_send(
                adapter=env.adapter,
                target_session_id="qq:dm:10001",
                last_chat_ts=non_meal_ts - 1800,
                now_ts=non_meal_ts,
                local_hour=15,
            )
            self.assertFalse(d_backoff.sent)
            self.assertEqual(d_backoff.blocked_reason, "cooldown_or_backoff")
            self.assertEqual(env.store.timeline.count_events(event_types=("hunger_nudge",)), 0)
            self.assertEqual(env.adapter.sent_messages, [])
            self.assertEqual(captured_prompts, [])

    async def test_hunger_nudge_solo_priority_llm_failure_retry_and_daily_cap(self) -> None:
        with make_test_env(enable_satiety=True) as env:
            captured_prompts: list[str] = []
            should_fail_llm = True

            async def _llm_caller(prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
                del schema
                captured_prompts.append(prompt)
                if should_fail_llm:
                    raise RuntimeError("503 synthetic proactive llm failure")
                return {
                    "hook_quality": "strong",
                    "should_send": True,
                    "message": "下午突然有点饿了，你手边有零食吗？",
                    "material_id": None,
                    "timeline_note": "饿了找主人讨零食",
                }

            scheduler = LifecycleScheduler(
                state_engine=env.engine,
                timeline=env.store.timeline,
                preset=env.preset,
                prompt_path=PROACTIVE_PROMPT_PATH,
                llm_caller=_llm_caller,
                error_cooldown_seconds=60,
                enable_satiety=True,
            )
            non_meal_ts = int(datetime(2026, 12, 26, 15, 30, 0).timestamp())
            video_id = env.store.timeline.add_event(
                event_type="watched_video",
                first_person_summary="刚看完一期机械键盘轴体横评视频",
                sanitized_source_platform="bili",
                source_ref_id="video:bili:BV1COMPETE01",
                timestamp=non_meal_ts - 600,
            )
            env.store.timeline.add_event(
                event_type="chat_highlight",
                first_person_summary="群里大家在讨论周末露营",
                sanitized_source_platform="qq",
                timestamp=non_meal_ts - 300,
            )
            env.set_active_state(non_meal_ts, satiety=18.0)

            d_err = await scheduler.evaluate_and_maybe_send(
                adapter=env.adapter,
                target_session_id="qq:dm:10001",
                last_chat_ts=non_meal_ts - 1800,
                now_ts=non_meal_ts,
                local_hour=15,
            )
            self.assertFalse(d_err.sent)
            self.assertEqual(d_err.blocked_reason, "llm_error")
            self.assertEqual(len(captured_prompts), 1)
            self.assertIn("type=hunger_nudge]", captured_prompts[0])
            self.assertNotIn("机械键盘轴体横评视频", captured_prompts[0])
            self.assertNotIn("周末露营", captured_prompts[0])

            hunger_events = env.store.timeline.get_recent_events(
                limit=5, event_types=("hunger_nudge",)
            )
            self.assertEqual(len(hunger_events), 1)
            self.assertEqual(hunger_events[0].shared_at, 0)
            self.assertEqual(env.adapter.sent_messages, [])

            should_fail_llm = False
            retry_ts = non_meal_ts + 120
            d_ok = await scheduler.evaluate_and_maybe_send(
                adapter=env.adapter,
                target_session_id="qq:dm:10001",
                last_chat_ts=non_meal_ts - 1800,
                now_ts=retry_ts,
                local_hour=15,
            )
            self.assertTrue(d_ok.sent)
            self.assertEqual(d_ok.material_id, str(hunger_events[0].id))
            self.assertEqual(len(captured_prompts), 2)
            self.assertIn("type=hunger_nudge]", captured_prompts[1])
            self.assertNotIn("机械键盘轴体横评视频", captured_prompts[1])
            self.assertEqual(env.store.timeline.count_events(event_types=("hunger_nudge",)), 1)
            self.assertEqual(len(env.adapter.sent_messages), 1)

            unshared_videos = env.store.timeline.get_unshared_events(event_types=("watched_video",))
            self.assertEqual([ev.id for ev in unshared_videos], [video_id])

            st = env.engine.get_state()
            st.satiety = 5.0
            st.satiety_updated_at = retry_ts + 300
            st.consecutive_ignored = 0
            st.last_proactive_ts = 0
            env.engine.save_state(st)
            await scheduler.evaluate_and_maybe_send(
                adapter=env.adapter,
                target_session_id="qq:dm:10001",
                last_chat_ts=non_meal_ts - 1800,
                now_ts=retry_ts + 300,
                local_hour=16,
            )
            self.assertEqual(env.store.timeline.count_events(event_types=("hunger_nudge",)), 1)
            self.assertNotIn("type=hunger_nudge]", captured_prompts[2])
            self.assertIn("机械键盘轴体横评视频", captured_prompts[2])


if __name__ == "__main__":
    unittest.main()
