"""单实例锁、自然语言 Function Calling 互动工具与「大脑/外设」跨平台命名空间解耦单元测试。"""

from __future__ import annotations

import ast
import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any

from PIL import Image

import tests  # noqa: F401
from actions import (
    AI_ACTION_TOOL_NAME,
    ActionContext,
    ActionRegistry,
    ActionTool,
    KeywordStickerAction,
    RepeatPlusOneAction,
)
from adapters import QQAdapter
from core.brain import BotBrain
from core.commands import CommandContext, CommandHandler
from core.config import Settings
from core.content_assets import StickerManager
from core.memory import MemoryStore
from core.profile_growth import ProfileGrowthService
from core.protocol import AdapterHostPort
from core.wiring import (
    ActionWiringDeps,
    SkillWiringDeps,
    default_action_registry_factory,
    default_skill_registry_factory,
)
from main import SingleInstanceLock
from skills import BaseSkill, SkillRegistry
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    seal_fixture_instance,
)


class TestActionsAndArchitecture(unittest.IsolatedAsyncioTestCase):
    def test_module_imports_and_single_instance_lock(self) -> None:
        self.assertIsNotNone(CommandContext)
        self.assertIsNotNone(CommandHandler)
        self.assertIsNotNone(ProfileGrowthService)
        self.assertIsNotNone(QQAdapter)

        with tempfile.TemporaryDirectory() as lock_tmp:
            lk1 = SingleInstanceLock(Path(lock_tmp) / "bot.lock", Path(lock_tmp) / "bot.pid")
            lk2 = SingleInstanceLock(Path(lock_tmp) / "bot.lock", Path(lock_tmp) / "bot.pid")
            self.assertTrue(lk1.acquire())
            self.assertFalse(lk2.acquire())
            lk1.release()
            self.assertTrue(lk2.acquire())
            lk2.release()

    async def test_function_calling_interactive_sticker_action(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            s_dir = Path(tmpdir) / "stickers"
            s_dir.mkdir()
            img_24 = s_dir / "24_气到消音_🤬.png"
            Image.new("RGB", (64, 64), (255, 60, 60)).save(img_24, format="PNG")

            kw_file = Path(tmpdir) / "keyword_stickers.txt"
            kw_file.write_text(
                "攻击,立即攻击 | 24 | 当群友让你攻击或教训某位群友时调用\n",
                encoding="utf-8",
            )

            mem = MemoryStore(Path(tmpdir) / "action_mem.db")
            try:
                sid = "qq:group:100001"
                target_uid = "qq:user:55555"
                mem.upsert_user_profile(
                    session_id=sid, user_id=target_uid, nickname="夕小弟", memo="好友"
                )
                self.assertEqual(mem.find_user_id_by_nickname(sid, "夕小弟"), target_uid)
                self.assertIsNone(mem.find_user_id_by_nickname("qq:group:100002", "夕小弟"))

                registry = ActionRegistry()
                registry.register(
                    KeywordStickerAction(rules_path=kw_file, stickers=StickerManager(s_dir))
                )
                registry.register(RepeatPlusOneAction())

                sent_texts: list[tuple[str, str]] = []
                sent_images: list[tuple[str, str, list[str]]] = []
                saved_replies: list[str] = []

                async def _fake_send_text(
                    *,
                    target_id: str,
                    text: str,
                    is_private: bool,
                    reply_message_id: int | None = None,
                ) -> int:
                    sent_texts.append((target_id, text))
                    return 9001

                async def _fake_send_image(
                    *, target_id: str, image_path: Path, is_private: bool, at_user_ids: Any = ()
                ) -> int:
                    sent_images.append((target_id, image_path.name, list(at_user_ids)))
                    return 9002

                def _make_ctx(text: str, at_uids: list[str]) -> ActionContext:
                    return ActionContext(
                        platform="qq",
                        session_id=sid,
                        target_id="100001",
                        user_id="qq:user:10000001",
                        self_id="qq:user:99999",
                        text=text,
                        is_private=False,
                        at_user_ids=at_uids,
                        command_prefix="暮暮",
                        base_reply_probability=0.5,
                        repeat_plus_one_probability=0.0,
                        send_text=_fake_send_text,
                        send_image=_fake_send_image,
                        get_session_lock=lambda s: asyncio.Lock(),
                        is_muted=lambda s: False,
                        can_reply=lambda s, d: True,
                        mark_cooldown=lambda s: None,
                        record_reply_sent=lambda s, d: None,
                        save_assistant_message=lambda s, mid, uid, content: saved_replies.append(
                            content
                        ),
                        resolve_nickname_to_user_id=mem.find_user_id_by_nickname,
                    )

                self.assertFalse(registry.dispatch(_make_ctx("暮暮攻击", [target_uid])))

                decls = registry.get_ai_tool_declarations()
                self.assertEqual(len(decls), 1)
                self.assertEqual(decls[0].name, AI_ACTION_TOOL_NAME)
                self.assertIn("攻击", decls[0].description or "")
                self.assertLessEqual(len(decls[0].description or ""), 150)
                for private_lore in ("Grok", "GPT", "Claude", "千问", "小鱼干", "拆家"):
                    self.assertNotIn(private_lore, decls[0].description or "")

                res = await registry.execute_ai_tool(
                    AI_ACTION_TOOL_NAME,
                    {"action_name": "攻击", "target_qq": "夕小弟", "comment": "接招吧喵~"},
                    _make_ctx("暮暮帮我教训一下夕小弟", []),
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["target_at_uids"], [target_uid])
                self.assertEqual(sent_texts[-1], ("100001", "接招吧喵~"))
                self.assertEqual(sent_images[-1], ("100001", "24_气到消音_🤬.png", [target_uid]))

                res_at_fallback = await registry.execute_ai_tool(
                    AI_ACTION_TOOL_NAME,
                    {"action_name": "攻击"},
                    _make_ctx("暮暮攻击", [target_uid]),
                )
                self.assertTrue(res_at_fallback["ok"])
                self.assertEqual(res_at_fallback["target_at_uids"], [target_uid])
            finally:
                mem.close()

    async def test_wiring_default_assembly_and_brain_registry_injection(self) -> None:
        class _CustomAction(ActionTool):
            name = "custom_injected_action"

        class _CustomSkill(BaseSkill):
            name = "custom_injected_skill"
            display_name = "自定义测试技能"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text("ENABLE_SATIETY=true\n", encoding="utf-8")
            cl_path = root / "CHANGELOG.md"
            cl_path.write_text("## v0.7.2 | 2026-12-31 | 测试\n- ok\n", encoding="utf-8")
            inst_dir = root / "instances"
            seal_fixture_instance(inst_dir)
            cfg = Settings(
                env_path=env_path,
                runtime_dir=root / "runtime",
                knowledge_db_path=root / "knowledge.db",
                changelog_path=cl_path,
                personas_dir=FIXTURE_PERSONAS_DIR,
                instances_dir=inst_dir,
                active_instance_id=FIXTURE_INSTANCE_ID,
            )

            default_brain: BotBrain | None = None
            custom_brain: BotBrain | None = None
            factory_brain: BotBrain | None = None
            try:
                # 1) 默认装配保持 100% 向后兼容，且 BotBrain 满足 AdapterHostPort 窄协议
                default_brain = BotBrain(cfg)
                self.assertIsInstance(default_brain, AdapterHostPort)
                self.assertEqual(
                    default_brain.skills.list_skill_names(),
                    ["star_citizen_guide", "video_watcher"],
                )
                self.assertEqual(
                    default_brain.actions.list_tool_names(),
                    ["action_sticker_ai", "feed_bot_ai", "repeat_plus_one", "memory_recall"],
                )
                self.assertIsNotNone(default_brain.kb)
                self.assertIsNotNone(default_brain.video_watcher)

                # 2) 直接注入自定义 ActionRegistry / SkillRegistry 覆写默认装配
                custom_actions = ActionRegistry()
                custom_actions.register(_CustomAction())
                custom_skills = SkillRegistry()
                custom_skills.register(_CustomSkill())
                custom_brain = BotBrain(
                    cfg,
                    action_registry=custom_actions,
                    skill_registry=custom_skills,
                )
                self.assertIs(custom_brain.actions, custom_actions)
                self.assertIs(custom_brain.skills, custom_skills)
                self.assertEqual(custom_brain.actions.list_tool_names(), ["custom_injected_action"])
                self.assertEqual(custom_brain.skills.list_skill_names(), ["custom_injected_skill"])
                self.assertIsNone(custom_brain.kb)
                self.assertIsNone(custom_brain.video_watcher)

                # 3) 组合根工厂路径复用大脑单实例 memory/llm，不重复构造核心依赖
                captured_skill_deps: list[SkillWiringDeps] = []
                captured_action_deps: list[ActionWiringDeps] = []

                def _skill_factory(deps: SkillWiringDeps) -> SkillRegistry:
                    captured_skill_deps.append(deps)
                    return default_skill_registry_factory(deps)

                def _action_factory(deps: ActionWiringDeps) -> ActionRegistry:
                    captured_action_deps.append(deps)
                    return default_action_registry_factory(deps)

                factory_brain = BotBrain(
                    cfg,
                    skill_registry_factory=_skill_factory,
                    action_registry_factory=_action_factory,
                )
                self.assertEqual(len(captured_skill_deps), 1)
                self.assertEqual(len(captured_action_deps), 1)
                self.assertIs(captured_skill_deps[0].memory, factory_brain.memory)
                self.assertIs(captured_skill_deps[0].llm, factory_brain.llm)
                self.assertIs(captured_action_deps[0].memory, factory_brain.memory)
                self.assertIs(captured_action_deps[0].knowledge, factory_brain.kb)

                # 4) registry 实例与 factory 不可同时传入
                with self.assertRaises(ValueError):
                    BotBrain(
                        cfg,
                        action_registry=custom_actions,
                        action_registry_factory=default_action_registry_factory,
                    )
                with self.assertRaises(ValueError):
                    BotBrain(
                        cfg,
                        skill_registry=custom_skills,
                        skill_registry_factory=default_skill_registry_factory,
                    )
            finally:
                for b in (factory_brain, custom_brain, default_brain):
                    if b is not None:
                        await b.shutdown()
                clear_readonly_tree(root)

    def test_adapters_never_import_core_brain(self) -> None:
        adapters_root = Path(__file__).resolve().parents[2] / "src" / "adapters"
        violations: list[str] = []
        for path in sorted(adapters_root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "core.brain" or alias.name.startswith("core.brain."):
                            violations.append(f"{path.name}:{node.lineno}:{alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if mod == "core.brain" or mod.startswith("core.brain."):
                        violations.append(f"{path.name}:{node.lineno}:{mod}")
                    elif mod == "core" and any(alias.name == "brain" for alias in node.names):
                        violations.append(f"{path.name}:{node.lineno}:core.brain")
        self.assertEqual(violations, [])


if __name__ == "__main__":
    unittest.main()
