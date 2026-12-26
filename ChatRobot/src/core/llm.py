"""Gemini 多模态对话、图片/表情包理解、结构化档案提炼与聊天总结通用封装。

所有人设语气词、任务提示词与兜底台词均由 `prompts/` 热加载，本模块不包含特定人设或特定游戏领域硬编码。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable, Mapping, Sequence

from google import genai
from google.genai import types

from core.config import Settings
from core.llm_error_reporter import LLMErrorEvent, LLMErrorReporter
from core.memory import OwnerMemory, StoredMessage, UserProfile, UserRelation
from core.prompt_templates import DEFAULT_LLM_TEMPLATES, PromptTemplateManager
from core.pacing import (
    PreparedImage,
    format_current_time,
    format_timestamp,
    resolve_reply_length_profile,
)

logger = logging.getLogger(__name__)

# === Gemini 生成温度与输出 Token 上限常数 ===
# 日常闲聊默认采样温度
_TEMP_CHAT: float = 0.85
# 技能知识问答默认采样温度（偏低以减少事实与数值幻觉）
_TEMP_SKILL_DEFAULT: float = 0.6
# 聊天总结采样温度
_TEMP_SUMMARY: float = 0.5
# 联网查梗采样温度（优先忠实搜索结果）
_TEMP_ONLINE_LOOKUP: float = 0.4
# 后台图片描述与结构化 JSON 提炼采样温度（要求客观稳定）
_TEMP_STRUCTURED: float = 0.2
# 技能知识问答场景默认最小输出 Token 上限
_SKILL_MIN_MAX_OUTPUT_TOKENS: int = 600
# 版本更新介绍场景最小输出 Token 上限
_CHANGELOG_MIN_MAX_OUTPUT_TOKENS: int = 450
# 后台图片极简描述输出 Token 上限
_CAPTION_MAX_OUTPUT_TOKENS: int = 256
# 群聊/私聊总结报告输出 Token 上限
_SUMMARY_MAX_OUTPUT_TOKENS: int = 1200
# 后台提炼群友性格与关系 JSON 输出 Token 上限
_PROFILE_EXTRACT_MAX_OUTPUT_TOKENS: int = 1800
# 后台提炼主人深层记忆 JSON 输出 Token 上限
_OWNER_MEM_EXTRACT_MAX_OUTPUT_TOKENS: int = 1200
# 联网搜索回答输出 Token 上限
_ONLINE_SEARCH_MAX_OUTPUT_TOKENS: int = 650
# 本地知识库默认语义向量维度
_DEFAULT_EMBED_DIM: int = 768
# 单次 Function Calling 最多允许两轮工具回合，防止模型死循环拖慢群聊响应。
MAX_TOOL_ROUNDS: int = 2
# gemini-helium 思考 token 计入 max_output_tokens：按 thinking_level 设定最低输出预算防正文被截断
_THINKING_LEVEL_MIN_OUTPUT_TOKENS: dict[str, int] = {
    "minimal": 512,
    "low": 1024,
    "medium": 2048,
    "high": 4096,
    "xhigh": 8192,
}


@dataclass
class ToolCallRequest:
    name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass
class ChatReplyResult:
    text: str
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    thinking_level: str = ""
    latency_sec: float = 0.0
    thinking_tokens: int | None = None


ToolExecutor = Callable[[ToolCallRequest], Awaitable[dict[str, Any] | None]]


class GeminiLLM:
    def __init__(
        self,
        settings: Settings,
        error_reporter: LLMErrorReporter | None = None,
    ) -> None:
        self.settings = settings
        self.templates = PromptTemplateManager(
            settings.llm_prompts_path,
            defaults=DEFAULT_LLM_TEMPLATES,
        )
        self.error_reporter = error_reporter or LLMErrorReporter(
            logs_dir=settings.logs_dir,
            get_api_key=lambda: self.settings.gemini_api_key,
            is_notify_enabled=lambda: self.settings.llm_error_notify_owner,
            get_notify_cooldown=lambda: self.settings.llm_error_notify_cooldown_seconds,
        )
        self._client: genai.Client | None = None
        self._client_api_key: str = ""

    def _report_error(
        self,
        *,
        operation: str,
        model: str,
        exc: BaseException,
        session_id: str = "",
    ) -> LLMErrorEvent:
        return self.error_reporter.report_error(
            operation=operation,
            model=model,
            exc=exc,
            session_id=session_id,
        )

    def _templates(self) -> PromptTemplateManager:
        if self.templates.file_path != self.settings.llm_prompts_path:
            self.templates = PromptTemplateManager(
                self.settings.llm_prompts_path,
                defaults=DEFAULT_LLM_TEMPLATES,
            )
        return self.templates

    def _get_client(self) -> genai.Client:
        key = self.settings.gemini_api_key
        if not key:
            raise RuntimeError("未配置 GEMINI_API_KEY，请先在根目录 .env 中填写。")
        if self._client is None or self._client_api_key != key:
            self._client = genai.Client(api_key=key)
            self._client_api_key = key
        return self._client

    @staticmethod
    def _build_thinking_config(thinking_level: str) -> types.ThinkingConfig | None:
        """构造 google-genai 3.x ThinkingConfig（显式传递 thinking_level，兼容旧版 SDK 降级）。"""
        level = (thinking_level or "").strip().lower()
        if not level or not hasattr(types, "ThinkingConfig"):
            return None
        try:
            return types.ThinkingConfig(thinking_level=level)
        except Exception:
            return None

    @staticmethod
    def _apply_thinking_token_floor(max_tokens: int, thinking_level: str) -> int:
        """为开启 thinking_level 的请求提供最低输出 Token 预算，避免思考 token 挤占正文。"""
        floor = _THINKING_LEVEL_MIN_OUTPUT_TOKENS.get((thinking_level or "").strip().lower(), 0)
        return max(int(max_tokens), floor)

    @staticmethod
    def _extract_text(response: types.GenerateContentResponse) -> str:
        """从响应中安全提取纯文本（忽略 thought_signature 与 function_call 分片）。"""
        parts_text: list[str] = []
        candidates = getattr(response, "candidates", None) or []
        if candidates:
            content = getattr(candidates[0], "content", None)
            parts = getattr(content, "parts", None) or []
            if parts:
                for part in parts:
                    if getattr(part, "thought", False):
                        continue
                    t = getattr(part, "text", None)
                    if t:
                        parts_text.append(t)
                return "".join(parts_text).strip()
        return (getattr(response, "text", None) or "").strip()

    @staticmethod
    def _extract_function_calls(response: types.GenerateContentResponse) -> list[ToolCallRequest]:
        """从响应中提取 Gemini Function Calling 工具调用列表。"""
        calls: list[ToolCallRequest] = []
        candidates = getattr(response, "candidates", None) or []
        if candidates:
            content = getattr(candidates[0], "content", None)
            for part in getattr(content, "parts", None) or []:
                fc = getattr(part, "function_call", None)
                if fc is not None and getattr(fc, "name", None):
                    raw_args = getattr(fc, "args", None)
                    args_dict = dict(raw_args) if isinstance(raw_args, dict) else {}
                    calls.append(ToolCallRequest(name=str(fc.name), args=args_dict))
        return calls

    @staticmethod
    def _format_history(messages: Sequence[StoredMessage]) -> str:
        lines: list[str] = []
        for msg in messages:
            ts = format_timestamp(msg.created_at)
            text = msg.content or "[非文本消息]"
            if msg.image_caption:
                text = f"{text}（图片/表情包内容：{msg.image_caption}）"
            speaker = (
                f"{msg.nickname}(ID:{msg.user_id})"
                if msg.role == "user"
                else msg.nickname
            )
            lines.append(f"[{ts}] {speaker}: {text}")
        return "\n".join(lines)

    @staticmethod
    def _format_profiles(profiles: Sequence[UserProfile]) -> str:
        if not profiles:
            return ""
        lines: list[str] = []
        for p in profiles:
            parts: list[str] = []
            if p.traits:
                parts.append(f"性格/喜好：{p.traits}")
            if p.memo:
                parts.append(f"备注：{p.memo}")
            if parts:
                lines.append(f"- {p.nickname}(ID:{p.user_id})：{'；'.join(parts)}")
        return "\n".join(lines)

    @staticmethod
    def _format_relations(relations: Sequence[UserRelation]) -> str:
        if not relations:
            return ""
        return "\n".join(
            f"- {r.nick_a}(ID:{r.user_a}) ↔ {r.nick_b}(ID:{r.user_b})：{r.relation}"
            for r in relations
            if r.relation
        )

    async def chat_reply(
        self,
        *,
        recent_messages: Sequence[StoredMessage],
        current_sender: str,
        current_content: str,
        current_sender_is_owner: bool = False,
        speaker_cards: str = "",
        skill_context: str = "",
        skill_guidance: str = "",
        skill_temperature: float | None = None,
        skill_min_output_tokens: int = 0,
        knowledge_context: str = "",
        meme_context: str = "",
        is_knowledge_query: bool = False,
        images: Sequence[PreparedImage] = (),
        quoted_context: str = "",
        profiles: Sequence[UserProfile] = (),
        relations: Sequence[UserRelation] = (),
        is_direct: bool = True,
        is_private: bool = False,
        allow_pass: bool = False,
        available_stickers: Sequence[str] = (),
        catchphrase_hint: str = "",
        owner_memory_context: str = "",
        changelog_context: str = "",
        self_knowledge_context: str = "",
        is_question_mode: bool = False,
        system_instruction_override: str = "",
        dynamic_tail_cue: str = "",
        native_contents: Sequence[dict[str, Any]] | None = None,
        session_id: str = "",
    ) -> str:
        """兼容纯文本调用入口：返回生成的回复文本。"""
        result = await self.chat_reply_with_tools(
            recent_messages=recent_messages,
            current_sender=current_sender,
            current_content=current_content,
            current_sender_is_owner=current_sender_is_owner,
            speaker_cards=speaker_cards,
            skill_context=skill_context,
            skill_guidance=skill_guidance,
            skill_temperature=skill_temperature,
            skill_min_output_tokens=skill_min_output_tokens,
            knowledge_context=knowledge_context,
            meme_context=meme_context,
            is_knowledge_query=is_knowledge_query,
            images=images,
            quoted_context=quoted_context,
            profiles=profiles,
            relations=relations,
            is_direct=is_direct,
            is_private=is_private,
            allow_pass=allow_pass,
            available_stickers=available_stickers,
            catchphrase_hint=catchphrase_hint,
            owner_memory_context=owner_memory_context,
            changelog_context=changelog_context,
            self_knowledge_context=self_knowledge_context,
            is_question_mode=is_question_mode,
            system_instruction_override=system_instruction_override,
            dynamic_tail_cue=dynamic_tail_cue,
            function_declarations=(),
            native_contents=native_contents,
            session_id=session_id,
        )
        return result.text

    async def chat_reply_with_tools(
        self,
        *,
        recent_messages: Sequence[StoredMessage],
        current_sender: str,
        current_content: str,
        current_sender_is_owner: bool = False,
        speaker_cards: str = "",
        skill_context: str = "",
        skill_guidance: str = "",
        skill_temperature: float | None = None,
        skill_min_output_tokens: int = 0,
        knowledge_context: str = "",
        meme_context: str = "",
        is_knowledge_query: bool = False,
        images: Sequence[PreparedImage] = (),
        quoted_context: str = "",
        profiles: Sequence[UserProfile] = (),
        relations: Sequence[UserRelation] = (),
        is_direct: bool = True,
        is_private: bool = False,
        allow_pass: bool = False,
        available_stickers: Sequence[str] = (),
        catchphrase_hint: str = "",
        attention_context_block: str = "",
        owner_memory_context: str = "",
        changelog_context: str = "",
        self_knowledge_context: str = "",
        is_question_mode: bool = False,
        system_instruction_override: str = "",
        dynamic_tail_cue: str = "",
        function_declarations: Sequence[types.FunctionDeclaration] = (),
        native_contents: Sequence[dict[str, Any]] | None = None,
        tool_executor: ToolExecutor | None = None,
        max_tool_rounds: int = 2,
        session_id: str = "",
    ) -> ChatReplyResult:
        """结合上下文、身份卡片、成员档案、技能注入上下文与多模态图片生成回复。"""
        tpl = self._templates()
        native_mode = bool(native_contents)
        prompt_sections: list[str] = []
        if not native_mode:
            prompt_sections.append(f"【当前时间】\n{format_current_time()}")

        if owner_memory_context:
            prompt_sections.append(owner_memory_context)

        profile_block = self._format_profiles(profiles)
        if profile_block:
            profile_title = "【你记住的对方性格与备注】" if is_private else "【本群在场成员性格与备注】"
            prompt_sections.append(f"{profile_title}\n{profile_block}")

        relation_block = self._format_relations(relations)
        if relation_block and not is_private:
            prompt_sections.append(f"【本群在场成员之间的关系】\n{relation_block}")

        if not native_mode:
            if attention_context_block:
                prompt_sections.append(attention_context_block)
            else:
                history_block = self._format_history(recent_messages)
                if history_block:
                    history_title = "【最近的私聊记录】" if is_private else "【最近的群聊记录】"
                    prompt_sections.append(f"{history_title}\n{history_block}")

        if quoted_context:
            prompt_sections.append(f"【当前消息引用的原消息】\n{quoted_context}")

        if speaker_cards:
            prompt_sections.append(
                f"【当前对话对象（请根据用户 ID 准确区分是谁，不要把不同人混为一谈）】\n{speaker_cards}"
            )

        effective_skill_block = skill_context or (
            f"【参考知识库资料（请优先依据以下资料准确回答，资料未提及的不要编造）】\n{knowledge_context}"
            if knowledge_context
            else ""
        )
        has_skill_mode = bool(effective_skill_block or is_knowledge_query or skill_guidance)
        if effective_skill_block:
            prompt_sections.append(effective_skill_block)

        if meme_context:
            prompt_sections.append(
                "【命中的热梗/谐音/黑话词典（请瞬间听懂并自然接梗，不要生硬背诵词典定义）】\n"
                f"{meme_context}"
            )

        if changelog_context:
            prompt_sections.append(changelog_context)

        if self_knowledge_context:
            prompt_sections.append(self_knowledge_context)

        slim_native_mode = native_mode and str(getattr(self.settings, "prompt_profile", "full")).lower() == "slim"
        if current_sender_is_owner:
            trigger_hint = f"主人「{current_sender}」正在和你对话"
        elif is_private:
            trigger_hint = f"好友「{current_sender}」正在和你一对一私聊"
        elif is_direct:
            trigger_hint = f"群友「{current_sender}」正在直接和你搭话（或提到了你）"
        else:
            trigger_hint = f"群友「{current_sender}」在群里发了消息，你决定自然地插一句嘴互动"

        image_hint = (
            f"\n本次附带了 {len(images)} 张图片或表情包（若是多格横向拼接图，代表动图表情包的连续关键帧），请结合图里的画面、文字和情绪来接话。"
            if images
            else ""
        )

        length_profile = resolve_reply_length_profile(
            verbosity=self.settings.reply_verbosity,
            text=current_content,
            is_direct=is_direct,
            has_images=bool(images),
        )
        custom_length = tpl.get(f"length_{length_profile.mode}")
        length_guidance = custom_length or length_profile.guidance
        max_tokens = length_profile.max_output_tokens

        if has_skill_mode:
            if skill_guidance:
                length_guidance = skill_guidance
            max_tokens = max(
                max_tokens,
                skill_min_output_tokens or _SKILL_MIN_MAX_OUTPUT_TOKENS,
            )
        elif changelog_context:
            length_guidance = tpl.get("changelog_guidance")
            max_tokens = max(max_tokens, _CHANGELOG_MIN_MAX_OUTPUT_TOKENS)
        elif self_knowledge_context:
            max_tokens = max(max_tokens, 380)

        sticker_hint = ""
        if available_stickers:
            from core.content_assets import StickerManager

            if native_mode and str(getattr(self.settings, "prompt_profile", "full")).lower() == "slim":
                # 原生多轮 Slim 只需要候选标签，详细释义会把尾部膨胀成 14 行。
                sticker_hint = f"\n[表情包可用：{'/'.join(str(item) for item in available_stickers)}]"
            else:
                cats = StickerManager.format_candidates_for_prompt(available_stickers)
                sticker_only_note = "" if has_skill_mode else tpl.get("sticker_only_note")
                rendered_sticker = tpl.render(
                    "sticker_hint",
                    categories=cats,
                    sticker_only_note=sticker_only_note,
                )
                sticker_hint = f"\n{rendered_sticker}" if rendered_sticker else ""

        bubble_hint = ""
        if (
            self.settings.split_reply_bubbles
            and not has_skill_mode
            and (is_direct or is_private)
            and length_profile.mode not in {"short", "ambient"}
        ):
            raw_bubble = tpl.get("bubble_hint")
            bubble_hint = f"\n{raw_bubble}" if raw_bubble else ""

        pass_hint = ""
        if allow_pass and not has_skill_mode:
            raw_pass = tpl.get("pass_hint")
            pass_hint = f"\n{raw_pass}" if raw_pass else ""

        catchphrase_block = ""
        if catchphrase_hint:
            rendered_cp = tpl.render("catchphrase_hint", catchphrase=catchphrase_hint)
            catchphrase_block = f"\n{rendered_cp}" if rendered_cp else ""

        question_hint = ""
        if is_question_mode and not has_skill_mode:
            question_hint = (
                "\n【当前为提问模式】对方正在认真问你问题：请先正面、准确、清晰地回答核心问题，"
                "再保持自然口语感；不要用撒娇、卖萌或“才不告诉你”回避问题。"
            )

        if dynamic_tail_cue:
            prompt_sections.append(dynamic_tail_cue.strip())

        if native_mode:
            if slim_native_mode:
                scene_label = "主人" if current_sender_is_owner else ("好友" if is_private else "群友")
                trigger_guidance = (
                    f"【回复场景】{scene_label}{image_hint}\n\n"
                    f"{length_guidance}{question_hint}{bubble_hint}{pass_hint}{catchphrase_block}{sticker_hint}\n"
                    f"请以「{self.settings.bot_name}」的身份直接回复："
                )
            else:
                trigger_guidance = (
                    f"【回复场景】\n{trigger_hint}{image_hint}\n\n"
                    f"{length_guidance}{question_hint}{bubble_hint}{pass_hint}{catchphrase_block}{sticker_hint}\n"
                    f"请以「{self.settings.bot_name}」的身份直接回复："
                )
        else:
            trigger_guidance = (
                f"【当前触发消息】\n{trigger_hint}：\n{current_sender}: {current_content}{image_hint}\n\n"
                f"{length_guidance}{question_hint}{bubble_hint}{pass_hint}{catchphrase_block}{sticker_hint}\n"
                f"请以「{self.settings.bot_name}」的身份直接回复："
            )

        if native_mode:
            # 历史 user/model 轮次由 ReplyPipeline 折叠完成。其余动态上下文
            # 追加到最后一条 user，避免在历史前缀中混入当前时间或状态。
            native_tail = "\n\n".join([*prompt_sections, trigger_guidance]).strip()
            contents: list[Any] = [
                {
                    "role": str(item.get("role", "user")),
                    "parts": [
                        dict(part) if isinstance(part, Mapping) else part
                        for part in item.get("parts", [])
                    ],
                }
                for item in (native_contents or [])
            ]
            if contents and native_tail:
                last_parts = contents[-1].setdefault("parts", [])
                text_part = next(
                    (part for part in last_parts if isinstance(part, dict) and "text" in part),
                    None,
                )
                if text_part is None:
                    last_parts.insert(0, {"text": native_tail})
                else:
                    text_part["text"] = f"{text_part.get('text', '').rstrip()}\n\n{native_tail}"
        else:
            contents = ["\n\n".join([*prompt_sections, trigger_guidance])]
            for img in images:
                contents.append(types.Part.from_bytes(data=img.data, mime_type=img.mime_type))

        chat_temp = getattr(self.settings, "gemini_chat_temperature", _TEMP_CHAT)
        temperature = (
            skill_temperature
            if skill_temperature is not None
            else (_TEMP_SKILL_DEFAULT if has_skill_mode else chat_temp)
        )
        chat_thinking_level = getattr(self.settings, "gemini_thinking_level", "low") or "low"
        raw_system_instruction: Any = system_instruction_override
        if isinstance(raw_system_instruction, Mapping):
            # systemInstruction 是独立配置字段，不接受 role=user 的 contents 形状。
            raw_parts = raw_system_instruction.get("parts", [])
            system_instruction: Any = "\n".join(
                str(part.get("text", ""))
                for part in raw_parts
                if isinstance(part, Mapping)
            ).strip()
        else:
            system_instruction = str(raw_system_instruction or "").strip() or self.settings.system_prompt
        config_kwargs: dict[str, Any] = {
            "system_instruction": str(system_instruction),
            "temperature": temperature,
            "max_output_tokens": self._apply_thinking_token_floor(max_tokens, chat_thinking_level),
        }
        thinking_cfg = self._build_thinking_config(chat_thinking_level)
        if thinking_cfg is not None:
            config_kwargs["thinking_config"] = thinking_cfg
        if function_declarations and not has_skill_mode:
            config_kwargs["tools"] = [types.Tool(function_declarations=list(function_declarations))]

        t0 = time.monotonic()
        try:
            response = await self._get_client().aio.models.generate_content(
                model=self.settings.gemini_model,
                contents=contents,
                config=types.GenerateContentConfig(**config_kwargs),
            )
            latency_sec = max(0.0, time.monotonic() - t0)
            tool_calls = self._extract_function_calls(response)
            reply = self._extract_text(response)

            # 只有显式传入只读 executor 时才进入工具回合。动作类工具仍由
            # BotBrain 的确定性路径处理，避免副作用动作被重复执行。
            rounds = 0
            max_rounds = max(0, min(MAX_TOOL_ROUNDS, int(max_tool_rounds)))
            deferred_action_seen = False
            while tool_executor is not None and tool_calls and rounds < max_rounds:
                round_results: list[tuple[ToolCallRequest, dict[str, Any]]] = []
                deferred_action = False
                failed_result = False
                for call in tool_calls:
                    try:
                        result = await asyncio.wait_for(tool_executor(call), timeout=8.0)
                    except asyncio.TimeoutError:
                        logger.warning("Function Calling 工具 %s 超时，静默回退", call.name)
                        result = None
                    except Exception as exc:
                        logger.warning("Function Calling 工具 %s 失败，静默回退: %s", call.name, exc)
                        result = None
                    if result is None:
                        failed_result = True
                        break
                    if not isinstance(result, dict) or not result:
                        logger.warning("Function Calling 工具 %s 返回空结果，静默回退", call.name)
                        failed_result = True
                        break
                    if result.get("_defer"):
                        deferred_action = True
                        break
                    round_results.append((call, result))
                if deferred_action:
                    deferred_action_seen = True
                    break
                if failed_result or not round_results:
                    tool_calls = []
                    reply = reply or tpl.render("reply_empty_fallback", bot_name=self.settings.bot_name)
                    break

                model_content = getattr(getattr(response, "candidates", [None])[0], "content", None)
                if model_content is not None and isinstance(contents, list):
                    contents.append(model_content)
                    contents.append(
                        types.Content(
                            role="user",
                            parts=[
                                types.Part.from_function_response(
                                    name=call.name,
                                    response=result,
                                )
                                for call, result in round_results
                            ],
                        )
                    )
                response = await self._get_client().aio.models.generate_content(
                    model=self.settings.gemini_model,
                    contents=contents,
                    config=types.GenerateContentConfig(**config_kwargs),
                )
                rounds += 1
                tool_calls = self._extract_function_calls(response)
                reply = self._extract_text(response)

            if tool_executor is not None and tool_calls and not deferred_action_seen and rounds >= max_rounds:
                logger.warning("Function Calling 达到 max_tool_rounds=%d，截断后续工具调用", max_rounds)
                tool_calls = []
                reply = reply or tpl.render("reply_empty_fallback", bot_name=self.settings.bot_name)

            usage = getattr(response, "usage_metadata", None)
            raw_thoughts = getattr(usage, "thoughts_token_count", None) if usage is not None else None
            thinking_tokens = int(raw_thoughts) if isinstance(raw_thoughts, int) and raw_thoughts > 0 else None
            if not reply and not tool_calls:
                return ChatReplyResult(
                    text=tpl.render("reply_empty_fallback", bot_name=self.settings.bot_name),
                    thinking_level=chat_thinking_level,
                    latency_sec=latency_sec,
                    thinking_tokens=thinking_tokens,
                )
            return ChatReplyResult(
                text=reply,
                tool_calls=tool_calls,
                thinking_level=chat_thinking_level,
                latency_sec=latency_sec,
                thinking_tokens=thinking_tokens,
            )
        except Exception as exc:
            ev = self._report_error(
                operation="对话回复",
                model=self.settings.gemini_model,
                exc=exc,
                session_id=session_id,
            )
            logger.error("调用 Gemini 对话接口失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary)
            return ChatReplyResult(
                text=tpl.render("reply_error_fallback", bot_name=self.settings.bot_name)
            )

    async def describe_images(
        self,
        images: Sequence[PreparedImage],
        *,
        session_id: str = "",
    ) -> str:
        """为聊天中的图片/表情包生成极简客观描述，存入 Memory.db 供后续总结使用。"""
        if not images:
            return ""
        tpl = self._templates()
        contents: list[types.Part | str] = [tpl.get("image_caption_prompt")]
        for img in images:
            contents.append(types.Part.from_bytes(data=img.data, mime_type=img.mime_type))

        bg_model = self.settings.bg_model
        try:
            # 25 字内后台静默识图固定使用 minimal 思考档，砍掉多余思考 Token 并提速
            caption_thinking_level = "minimal"
            cfg_kwargs: dict[str, Any] = {
                "temperature": _TEMP_STRUCTURED,
                "max_output_tokens": self._apply_thinking_token_floor(
                    _CAPTION_MAX_OUTPUT_TOKENS,
                    caption_thinking_level,
                ),
            }
            thinking_cfg = self._build_thinking_config(caption_thinking_level)
            if thinking_cfg is not None:
                cfg_kwargs["thinking_config"] = thinking_cfg
            response = await self._get_client().aio.models.generate_content(
                model=bg_model,
                contents=contents,
                config=types.GenerateContentConfig(**cfg_kwargs),
            )
            return self._extract_text(response)
        except Exception as exc:
            ev = self._report_error(
                operation="后台图片描述",
                model=bg_model,
                exc=exc,
                session_id=session_id,
            )
            logger.warning("后台图片描述生成失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary)
            return ""

    async def summarize_chat(
        self,
        *,
        messages: Sequence[StoredMessage],
        scope_label: str,
        is_private: bool = False,
        session_id: str = "",
    ) -> str:
        """分析并总结指定区间的群聊或私聊记录。"""
        tpl = self._templates()
        if not messages:
            return tpl.render(
                "summary_empty_reply",
                scope_label=scope_label,
                bot_name=self.settings.bot_name,
            )

        transcript = self._format_history(messages)
        chat_type = "一对一私聊" if is_private else "群聊"
        prompt = (
            f"当前时间：{format_current_time()}\n"
            f"以下是【{scope_label}】的{chat_type}记录（共 {len(messages)} 条）：\n\n"
            f"{transcript}\n\n"
            "请按要求生成聊天分析与总结："
        )

        try:
            bg_thinking_level = getattr(self.settings, "gemini_bg_thinking_level", "medium") or "medium"
            cfg_kwargs: dict[str, Any] = {
                "system_instruction": self.settings.summary_prompt,
                "temperature": _TEMP_SUMMARY,
                "max_output_tokens": self._apply_thinking_token_floor(
                    _SUMMARY_MAX_OUTPUT_TOKENS,
                    bg_thinking_level,
                ),
            }
            thinking_cfg = self._build_thinking_config(bg_thinking_level)
            if thinking_cfg is not None:
                cfg_kwargs["thinking_config"] = thinking_cfg
            response = await self._get_client().aio.models.generate_content(
                model=self.settings.summary_model,
                contents=prompt,
                config=types.GenerateContentConfig(**cfg_kwargs),
            )
            result = self._extract_text(response)
            return result or tpl.render("summary_fallback", bot_name=self.settings.bot_name)
        except Exception as exc:
            ev = self._report_error(
                operation="聊天记录总结",
                model=self.settings.summary_model,
                exc=exc,
                session_id=session_id,
            )
            logger.error("调用 Gemini 聊天总结接口失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary)
            return tpl.render("summary_error_fallback", bot_name=self.settings.bot_name)

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        output_dim: int = _DEFAULT_EMBED_DIM,
    ) -> list[list[float]] | None:
        """批量生成文本语义向量，供知识库技能 RAG 检索使用。"""
        if not texts:
            return []
        try:
            resp = await self._get_client().aio.models.embed_content(
                model=self.settings.gemini_embedding_model,
                contents=list(texts),
                config=types.EmbedContentConfig(
                    task_type=task_type,
                    output_dimensionality=output_dim,
                ),
            )
            embeddings = getattr(resp, "embeddings", None) or []
            vectors = [list(emb.values) for emb in embeddings if getattr(emb, "values", None)]
            return vectors if len(vectors) == len(texts) else None
        except Exception as exc:
            ev = self._report_error(
                operation="知识库向量化(Embedding)",
                model=self.settings.gemini_embedding_model,
                exc=exc,
            )
            logger.warning(
                "调用 Gemini Embedding 失败，回退关键词检索 [%s] %s: %s",
                ev.error_id,
                ev.category,
                ev.summary,
            )
            return None

    async def extract_profiles_and_relations(
        self,
        *,
        messages: Sequence[StoredMessage],
        existing_profiles: Sequence[UserProfile],
        existing_relations: Sequence[UserRelation],
        session_id: str = "",
    ) -> dict[str, list[dict[str, Any]]]:
        """从近期群聊中低频提炼确定性高的成员性格/喜好与成员间关系（返回严格 JSON）。"""
        if not messages:
            return {"profiles": [], "relations": []}

        transcript = self._format_history(messages)
        old_profiles = self._format_profiles(existing_profiles) or "（暂无）"
        old_relations = self._format_relations(existing_relations) or "（暂无）"

        prompt = self._templates().render(
            "profile_extract_prompt",
            old_profiles=old_profiles,
            old_relations=old_relations,
            transcript=transcript,
        )

        try:
            bg_thinking_level = getattr(self.settings, "gemini_bg_thinking_level", "medium") or "medium"
            cfg_kwargs: dict[str, Any] = {
                "temperature": _TEMP_STRUCTURED,
                "max_output_tokens": self._apply_thinking_token_floor(
                    _PROFILE_EXTRACT_MAX_OUTPUT_TOKENS,
                    bg_thinking_level,
                ),
                "response_mime_type": "application/json",
            }
            thinking_cfg = self._build_thinking_config(bg_thinking_level)
            if thinking_cfg is not None:
                cfg_kwargs["thinking_config"] = thinking_cfg
            response = await self._get_client().aio.models.generate_content(
                model=self.settings.bg_model,
                contents=prompt,
                config=types.GenerateContentConfig(**cfg_kwargs),
            )
            raw_text = self._extract_text(response)
            if not raw_text:
                return {"profiles": [], "relations": []}
            cleaned = raw_text.strip()
            if cleaned.startswith("```"):
                cleaned = cleaned.strip("`").lstrip("json").strip()
            data = json.loads(cleaned)
            if not isinstance(data, dict):
                return {"profiles": [], "relations": []}
            profiles = data.get("profiles") if isinstance(data.get("profiles"), list) else []
            relations = data.get("relations") if isinstance(data.get("relations"), list) else []
            return {"profiles": profiles, "relations": relations}
        except Exception as exc:
            ev = self._report_error(
                operation="群友性格与关系提炼",
                model=self.settings.bg_model,
                exc=exc,
                session_id=session_id,
            )
            logger.warning("后台提炼群友性格与关系失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary)
            return {"profiles": [], "relations": []}

    async def extract_owner_memories(
        self,
        *,
        messages: Sequence[StoredMessage],
        existing_memories: Sequence[OwnerMemory],
        current_time_str: str,
        session_id: str = "",
    ) -> list[dict[str, Any]]:
        """从主人私聊中提炼高价值深层记忆胶囊，自动分级私密性。"""
        if not messages:
            return []

        transcript = self._format_history(messages)
        if existing_memories:
            old_lines = [
                f"- [{m.category}]{'(' + m.event_mmdd + ')' if m.event_mmdd else ''} {m.content}"
                f"（{'可跨群' if m.share_in_group else '仅私聊'}）"
                for m in existing_memories
            ]
            old_block = "\n".join(old_lines)
        else:
            old_block = "（暂无）"

        prompt = self._templates().render(
            "owner_memory_extract_prompt",
            current_time_str=current_time_str,
            old_block=old_block,
            transcript=transcript,
        )

        try:
            bg_thinking_level = getattr(self.settings, "gemini_bg_thinking_level", "medium") or "medium"
            cfg_kwargs: dict[str, Any] = {
                "temperature": _TEMP_STRUCTURED,
                "max_output_tokens": self._apply_thinking_token_floor(
                    _OWNER_MEM_EXTRACT_MAX_OUTPUT_TOKENS,
                    bg_thinking_level,
                ),
                "response_mime_type": "application/json",
            }
            thinking_cfg = self._build_thinking_config(bg_thinking_level)
            if thinking_cfg is not None:
                cfg_kwargs["thinking_config"] = thinking_cfg
            response = await self._get_client().aio.models.generate_content(
                model=self.settings.bg_model,
                contents=prompt,
                config=types.GenerateContentConfig(**cfg_kwargs),
            )
            raw_text = self._extract_text(response)
            if not raw_text:
                return []
            cleaned = raw_text.strip()
            if cleaned.startswith("```"):
                cleaned = cleaned.strip("`").lstrip("json").strip()
            data = json.loads(cleaned)
            if isinstance(data, dict) and isinstance(data.get("memories"), list):
                return [item for item in data["memories"] if isinstance(item, dict)]
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
            return []
        except Exception as exc:
            ev = self._report_error(
                operation="主人深层记忆提炼",
                model=self.settings.gemini_model,
                exc=exc,
                session_id=session_id,
            )
            logger.warning("后台提炼主人深层记忆失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary)
            return []

    async def search_online(
        self,
        *,
        query: str,
        speaker_card: str = "",
        is_private: bool = False,
        session_id: str = "",
    ) -> str:
        """使用 Gemini 原生 Google Search 联网搜索通用信息、热点或热梗。"""
        tpl = self._templates()
        sections = [f"【当前时间】\n{format_current_time()}"]
        if speaker_card:
            sections.append(f"【当前提问对象】\n{speaker_card}")
        chat_scene = "私聊" if is_private else "群聊"
        sections.append(
            tpl.render(
                "online_lookup_prompt",
                chat_scene=chat_scene,
                query=query,
                bot_name=self.settings.bot_name,
            )
        )
        try:
            chat_thinking_level = getattr(self.settings, "gemini_thinking_level", "low") or "low"
            cfg_kwargs: dict[str, Any] = {
                "system_instruction": self.settings.system_prompt,
                "temperature": _TEMP_ONLINE_LOOKUP,
                "max_output_tokens": self._apply_thinking_token_floor(
                    _ONLINE_SEARCH_MAX_OUTPUT_TOKENS,
                    chat_thinking_level,
                ),
                "tools": [types.Tool(google_search=types.GoogleSearch())],
            }
            thinking_cfg = self._build_thinking_config(chat_thinking_level)
            if thinking_cfg is not None:
                cfg_kwargs["thinking_config"] = thinking_cfg
            response = await self._get_client().aio.models.generate_content(
                model=self.settings.gemini_model,
                contents="\n\n".join(sections),
                config=types.GenerateContentConfig(**cfg_kwargs),
            )
            text = self._extract_text(response)
            return text or tpl.render("online_lookup_empty", query=query, bot_name=self.settings.bot_name)
        except Exception as exc:
            ev = self._report_error(
                operation=f"联网搜索({query[:24]})",
                model=self.settings.gemini_model,
                exc=exc,
                session_id=session_id,
            )
            logger.error("联网搜索失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary)
            return tpl.render("online_lookup_error", query=query, bot_name=self.settings.bot_name)

    async def lookup_meme_online(
        self,
        *,
        query: str,
        speaker_card: str = "",
        is_private: bool = False,
        session_id: str = "",
    ) -> str:
        """向下兼容别名：委托 `search_online()` 执行通用联网搜索。"""
        return await self.search_online(
            query=query,
            speaker_card=speaker_card,
            is_private=is_private,
            session_id=session_id,
        )

    async def generate_structured_json(
        self,
        *,
        prompt: str,
        response_schema: dict[str, Any],
        operation: str = "后台结构化任务",
        temperature: float | None = None,
        max_output_tokens: int = 800,
        thinking_level: str | None = None,
        model_override: str | None = None,
        images: Sequence[PreparedImage] = (),
        session_id: str = "",
    ) -> Any:
        """通用后台原生 Structured Outputs 调用（默认使用 bg_model，支持 model_override 与多模态图片）。"""
        model_id = (model_override or "").strip() or self.settings.bg_model
        temp = self.settings.gemini_bg_temperature if temperature is None else float(temperature)
        effective_level = (
            (thinking_level or "").strip().lower()
            or getattr(self.settings, "gemini_bg_thinking_level", "medium")
            or "medium"
        )
        config_kwargs: dict[str, Any] = {
            "temperature": temp,
            "max_output_tokens": self._apply_thinking_token_floor(max_output_tokens, effective_level),
            "response_mime_type": "application/json",
            "response_schema": response_schema,
        }
        thinking_cfg = self._build_thinking_config(effective_level)
        if thinking_cfg is not None:
            config_kwargs["thinking_config"] = thinking_cfg

        contents: Any = prompt
        if images:
            contents = [
                prompt,
                *(
                    types.Part.from_bytes(data=img.data, mime_type=img.mime_type)
                    for img in images
                ),
            ]

        try:
            response = await self._get_client().aio.models.generate_content(
                model=model_id,
                contents=contents,
                config=types.GenerateContentConfig(**config_kwargs),
            )
            raw = self._extract_text(response)
            if not raw:
                return None
            return json.loads(raw)
        except Exception as exc:
            ev = self._report_error(
                operation=operation,
                model=model_id,
                exc=exc,
                session_id=session_id,
            )
            logger.warning("%s失败 [%s] %s: %s", operation, ev.error_id, ev.category, ev.summary)
            return None
