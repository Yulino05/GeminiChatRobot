"""星际公民攻略技能 (StarCitizenGuideSkill)：封装本地 RAG 知识库索引、`/查攻略` 指令与自动攻略检索注入。"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence

from core.config import Settings
from core.content_assets import StickerManager, extract_sticker_tag
from core.knowledge import KnowledgeBase
from core.llm import ModelGateway
from core.memory import MemoryStore
from core.prompt_templates import PromptTemplateManager
from skills.base import BaseSkill, SkillCommandContext, SkillPromptInjection

logger = logging.getLogger(__name__)

# 直呼对话自动触发攻略检索的最短字符数（过滤口水短句）
_MIN_AUTO_QUERY_LENGTH: int = 4
# 直呼对话自动攻略检索返回的最大片段数
_AUTO_SEARCH_TOP_K: int = 3
# 显式 `/查攻略` 指令返回的最大片段数与最低匹配阈值
_CMD_SEARCH_TOP_K: int = 4
_CMD_SEARCH_MIN_SCORE: float = 0.45

_DEFAULT_SKILL_TEMPLATES: dict[str, str] = {
    "context_header": "【参考星际公民攻略知识库（请优先依据以下资料准确回答，资料没写到的不要乱编数值）】",
    "answer_guidance": (
        "【字数控制：攻略问答】对方正在询问攻略，请把关键步骤、位置或数值讲清楚"
        "（简洁有条理，约 2~5 句话，保持当前人设口语化不要太死板）。"
    ),
    "help_hint": "{prefix}/查攻略 <问题> — 检索星际公民攻略",
    "usage_reply": "用法：{prefix}/查攻略 <星际公民问题>，例如：{prefix}/查攻略 秃鹫号打捞怎么卖货",
    "empty_kb_reply": "知识库里还是空的呢~ 请管理员先把攻略文档放进 knowledge 文件夹再发 {prefix}/更新知识库！",
    "no_match_reply": "翻遍了攻略库也没找到「{query}」相关内容，可以换个关键词再问我~",
    "sync_start_reply": "收到！正在扫描 knowledge 目录并增量更新攻略索引...",
    "sync_done_reply": (
        "攻略知识库同步完成~ 本次新增/更新 {updated_files} 个文档，清理 {removed_files} 个旧文档；"
        "当前共 {total_files} 个文档、{total_chunks} 条知识片段。"
    ),
}


class StarCitizenGuideSkill(BaseSkill):
    """星际公民本地 RAG 攻略技能（所有提示词与指令别名支持通过 prompts/skills/star_citizen_guide.md 热修改）。"""

    name = "star_citizen_guide"
    display_name = "星际公民攻略"

    def __init__(
        self,
        *,
        cfg: Settings,
        llm: ModelGateway,
        memory: MemoryStore,
        stickers: StickerManager,
        kb: KnowledgeBase | None = None,
        local_embed_fn: Callable[..., Awaitable[Sequence[Sequence[float]] | None]] | None = None,
        local_embedding_signature: str | Callable[[], str] | None = None,
    ) -> None:
        self.cfg = cfg
        self.llm = llm
        self.memory = memory
        self.stickers = stickers
        self.kb = kb or KnowledgeBase(
            knowledge_dir=cfg.knowledge_dir,
            db_path=cfg.knowledge_db_path,
            embed_fn=llm.embed_texts,
            local_embed_fn=local_embed_fn,
            local_embedding_signature=local_embedding_signature,
        )
        self.templates = PromptTemplateManager(
            cfg.star_citizen_skill_path,
            defaults=_DEFAULT_SKILL_TEMPLATES,
        )
        self._synced_on_boot: bool = False

    def _tpl(self) -> PromptTemplateManager:
        if self.templates.file_path != self.cfg.star_citizen_skill_path:
            self.templates = PromptTemplateManager(
                self.cfg.star_citizen_skill_path,
                defaults=_DEFAULT_SKILL_TEMPLATES,
            )
        return self.templates

    def _get_display_name(self) -> str:
        return self._tpl().get_meta("display_name", self.display_name) or self.display_name

    def _query_commands(self) -> tuple[str, ...]:
        raw = self._tpl().get_meta("commands", "/查攻略, /攻略, /查资料, /知识库")
        cmds = tuple(
            c.strip() for c in raw.replace("，", ",").split(",") if c.strip().startswith("/")
        )
        return cmds or ("/查攻略", "/攻略", "/查资料", "/知识库")

    def _admin_commands(self) -> tuple[str, ...]:
        raw = self._tpl().get_meta("admin_commands", "/更新知识库, /重载知识库")
        cmds = tuple(
            c.strip() for c in raw.replace("，", ",").split(",") if c.strip().startswith("/")
        )
        return cmds or ("/更新知识库", "/重载知识库")

    def _skill_temperature(self) -> float:
        raw = self._tpl().get_meta("temperature", "0.6")
        try:
            return max(0.0, min(2.0, float(raw)))
        except ValueError:
            return 0.6

    def _skill_min_tokens(self) -> int:
        raw = self._tpl().get_meta("min_output_tokens", "600")
        try:
            return max(200, int(raw))
        except ValueError:
            return 600

    async def on_startup(self) -> None:
        if self._synced_on_boot:
            return
        self._synced_on_boot = True
        stats = await self.kb.sync_index()
        if stats.total_files > 0 or stats.removed_files > 0:
            logger.info(
                "技能[%s] 启动索引同步完成：文档=%d（更新 %d / 清理 %d），共 %d 条片段",
                self._get_display_name(),
                stats.total_files,
                stats.updated_files,
                stats.removed_files,
                stats.total_chunks,
            )

    async def on_shutdown(self) -> None:
        self.kb.close()

    def get_help_hint(self, prefix: str) -> str:
        return self._tpl().render("help_hint", prefix=prefix)

    def get_admin_command_names(self, prefix: str) -> list[str]:
        cmds = self._admin_commands()
        return [f"{prefix}{cmds[0]}"] if cmds else []

    def get_status_lines(self) -> list[str]:
        kb_files, kb_chunks = self.kb.get_stats()
        auto_flag = "开" if self.cfg.kb_auto_search else "关"
        return [
            f"- 技能[{self._get_display_name()}]：{kb_files} 个文档 / {kb_chunks} 条片段（自动检索：{auto_flag}）"
        ]

    def _build_injection(self, formatted_chunks: str) -> SkillPromptInjection:
        tpl = self._tpl()
        header = tpl.get("context_header")
        block = f"{header}\n{formatted_chunks}" if header else formatted_chunks
        return SkillPromptInjection(
            skill_name=self.name,
            context_block=block,
            length_guidance=tpl.get("answer_guidance"),
            temperature=self._skill_temperature(),
            min_max_output_tokens=self._skill_min_tokens(),
            disable_bubble_split=True,
            disable_stickers_and_tools=True,
        )

    async def enrich_chat(
        self,
        query_text: str,
        *,
        is_direct: bool,
        is_private: bool,
    ) -> SkillPromptInjection | None:
        if not (
            is_direct
            and self.cfg.kb_auto_search
            and len((query_text or "").strip()) >= _MIN_AUTO_QUERY_LENGTH
            and self.kb.get_stats()[1] > 0
        ):
            return None

        hits = await self.kb.search(
            query_text,
            top_k=_AUTO_SEARCH_TOP_K,
            min_score=self.cfg.kb_min_score,
        )
        if not hits:
            return None

        logger.info(
            "技能[%s] 命中 %d 条资料 (最高分=%.2f): %s",
            self._get_display_name(),
            len(hits),
            hits[0].score,
            hits[0].source,
        )
        formatted = self.kb.format_chunks_for_prompt(hits)
        return self._build_injection(formatted) if formatted else None

    async def try_handle_command(self, cmd: str, ctx: SkillCommandContext) -> bool:
        tpl = self._tpl()
        pfx = f"{ctx.command_prefix} " if ctx.command_prefix else ""

        # 1) 管理员索引同步指令
        if cmd in self._admin_commands():
            if not ctx.is_admin:
                await ctx.reply("呜喵，这个管理指令只有管理员才能用哦~")
                return True
            await ctx.reply(tpl.render("sync_start_reply", prefix=pfx))
            stats = await self.kb.sync_index()
            await ctx.reply(
                tpl.render(
                    "sync_done_reply",
                    updated_files=stats.updated_files,
                    removed_files=stats.removed_files,
                    total_files=stats.total_files,
                    total_chunks=stats.total_chunks,
                )
            )
            return True

        # 2) 用户显式查询攻略指令
        matched_prefix = ""
        for kb_prefix in self._query_commands():
            if cmd == kb_prefix or cmd.startswith(kb_prefix + " "):
                matched_prefix = kb_prefix
                break
        if not matched_prefix:
            return False

        query = cmd[len(matched_prefix) :].strip()
        if not query:
            await ctx.reply(tpl.render("usage_reply", prefix=pfx))
            return True

        _, total_chunks = self.kb.get_stats()
        if total_chunks == 0:
            await ctx.reply(tpl.render("empty_kb_reply", prefix=pfx))
            return True

        hits = await self.kb.search(query, top_k=_CMD_SEARCH_TOP_K, min_score=_CMD_SEARCH_MIN_SCORE)
        formatted = self.kb.format_chunks_for_prompt(hits)
        if not formatted:
            await ctx.reply(tpl.render("no_match_reply", query=query, prefix=pfx))
            return True

        inj = self._build_injection(formatted)
        result = await self.llm.chat_reply_with_tools(
            recent_messages=[],
            current_sender=f"{ctx.nickname}(ID:{ctx.user_id})",
            current_content=query,
            speaker_cards=ctx.speaker_card,
            skill_context=inj.context_block,
            skill_guidance=inj.length_guidance,
            skill_temperature=inj.temperature,
            skill_min_output_tokens=inj.min_max_output_tokens,
            is_direct=True,
            is_private=ctx.is_private,
            session_id=ctx.session_id,
        )
        answer = result.text
        clean_answer, _ = extract_sticker_tag(answer, [], sticker_manager=self.stickers)
        final_text = clean_answer or answer
        sent_id = await ctx.reply(final_text)
        ctx.on_reply_increment()
        self.memory.save_message(
            session_id=ctx.session_id,
            message_id=sent_id,
            user_id=ctx.self_id,
            nickname=self.cfg.bot_name,
            role="assistant",
            content=final_text,
        )
        return True
