"""外置提示词热加载 (PromptTemplateManager) 与可插拔星际公民攻略技能 (StarCitizenGuideSkill) 单元测试。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

import tests  # noqa: F401
from core.config import Settings
from core.content_assets import StickerManager
from core.llm import ChatReplyResult, ModelGateway
from core.memory import MemoryStore
from core.prompt_templates import DEFAULT_LLM_TEMPLATES, PromptTemplateManager
from skills import SkillCommandContext, SkillRegistry, StarCitizenGuideSkill


class TestSkillsAndPromptTemplates(unittest.IsolatedAsyncioTestCase):
    def test_prompt_template_hot_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tpl_file = Path(tmpdir) / "llm_prompts.md"
            tpl_file.write_text(
                "## [reply_empty_fallback]\n自定义人设兜底一：{bot_name}\n",
                encoding="utf-8",
            )
            mgr = PromptTemplateManager(tpl_file, defaults=DEFAULT_LLM_TEMPLATES)
            self.assertEqual(
                mgr.render("reply_empty_fallback", bot_name="测试机"), "自定义人设兜底一：测试机"
            )
            # 未覆写字段自动使用默认模板
            self.assertTrue(len(mgr.get("image_caption_prompt")) > 5)

            time.sleep(0.03)
            tpl_file.write_text(
                "## [reply_empty_fallback]\n热修改后的人设兜底二：{bot_name}\n",
                encoding="utf-8",
            )
            self.assertEqual(
                mgr.render("reply_empty_fallback", bot_name="测试机"),
                "热修改后的人设兜底二：测试机",
            )

    async def test_star_citizen_guide_skill_commands_and_chat_enrichment(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            kb_dir = root / "knowledge"
            kb_dir.mkdir()
            (kb_dir / "vulture.md").write_text(
                "# 星际公民打捞攻略\n\n## 秃鹫号卖货\n打捞完 RMC 箱子后前往主城 TDD 出售。\n",
                encoding="utf-8",
            )
            skill_prompt = root / "star_citizen_guide.md"
            skill_prompt.write_text(
                "name: star_citizen_guide\n"
                "display_name: 星际公民攻略\n"
                "commands: /查攻略, /攻略\n"
                "admin_commands: /更新知识库\n"
                "temperature: 0.55\n"
                "min_output_tokens: 650\n\n"
                "## [context_header]\n【星际公民技能资料注入】\n\n"
                "## [answer_guidance]\n【攻略技能回答要求】请准确列出步骤。\n",
                encoding="utf-8",
            )
            env_file = root / ".env"
            env_file.write_text(
                "BOT_NAME=极其猫\nKB_AUTO_SEARCH=true\nKB_MIN_SCORE=0.2\n", encoding="utf-8"
            )

            cfg = Settings(
                env_path=env_file,
                knowledge_db_path=root / "knowledge.db",
                knowledge_dir=kb_dir,
                star_citizen_skill_path=skill_prompt,
                stickers_dir=root / "stickers",
            )
            memory = MemoryStore(root / "memory.db")
            llm = ModelGateway(cfg, budget_store=memory.token_budget)

            captured_llm_kwargs: list[dict] = []

            async def _stub_chat_reply(**kwargs):
                captured_llm_kwargs.append(kwargs)
                return ChatReplyResult(text="开秃鹫号去主城 TDD 卖 RMC 就好啦~")

            llm.chat_reply_with_tools = _stub_chat_reply  # type: ignore[method-assign]
            # 离线测试禁用远程 embedding，走本地词法混合检索
            llm.embed_texts = lambda *a, **kw: None  # type: ignore[method-assign, assignment]

            skill = StarCitizenGuideSkill(
                cfg=cfg,
                llm=llm,
                memory=memory,
                stickers=StickerManager(cfg.stickers_dir),
            )
            skill.kb._embed_fn = None
            registry = SkillRegistry()
            registry.register(skill)

            try:
                await registry.startup_all()
                status_lines = registry.collect_status_lines()
                self.assertTrue(
                    any("星际公民攻略" in ln and "1 个文档" in ln for ln in status_lines)
                )

                # 1) 日常直呼自动检索注入
                inj = await registry.enrich_chat(
                    "秃鹫号 RMC 去哪卖货？",
                    is_direct=True,
                    is_private=False,
                )
                self.assertIsNotNone(inj)
                assert inj is not None
                self.assertIn("【星际公民技能资料注入】", inj.context_block)
                self.assertIn("TDD", inj.context_block)
                self.assertEqual(inj.temperature, 0.55)
                self.assertEqual(inj.min_max_output_tokens, 650)

                # 2) `/查攻略` 斜杠指令处理
                replies: list[str] = []

                async def _reply(text: str) -> int:
                    replies.append(text)
                    return 8801

                cmd_ctx = SkillCommandContext(
                    session_id="qq:group:100001",
                    target_id="100001",
                    user_id="qq:user:20001",
                    self_id="qq:user:99999",
                    message_id=301,
                    nickname="卡丘",
                    is_private=False,
                    is_admin=True,
                    command_prefix="暮暮",
                    speaker_card="- 昵称：卡丘 | ID：qq:user:20001",
                    reply=_reply,
                    on_reply_increment=lambda: None,
                )
                handled = await registry.dispatch_command("/查攻略 秃鹫号怎么卖货", cmd_ctx)
                self.assertTrue(handled)
                self.assertIn("TDD", replies[-1])
                self.assertIn("【星际公民技能资料注入】", captured_llm_kwargs[-1]["skill_context"])

                # 3) 管理员 `/更新知识库` 指令处理
                handled_sync = await registry.dispatch_command("/更新知识库", cmd_ctx)
                self.assertTrue(handled_sync)
                self.assertGreaterEqual(len(replies), 3)
            finally:
                await registry.shutdown_all()
                memory.close()


if __name__ == "__main__":
    unittest.main()
