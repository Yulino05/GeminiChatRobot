"""Gemini 多模态对话、图片/表情包理解与群聊文字总结封装。"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
from typing import Any, Sequence

from google import genai
from google.genai import types

from core.config import Settings
from core.memory import OwnerMemory, StoredMessage, UserProfile, UserRelation
from core.tools import (
    PreparedImage,
    format_current_time,
    format_timestamp,
    resolve_reply_length_profile,
)

logger = logging.getLogger(__name__)

# === Gemini 生成温度与输出 Token 上限常数 ===
# 日常闲聊采样温度（略高以保持自然活泼的猫娘口语变化）
_TEMP_CHAT: float = 0.85
# 攻略知识库问答采样温度（偏低以减少数值与流程幻觉）
_TEMP_KNOWLEDGE: float = 0.6
# 聊天总结采样温度（兼顾准确性与活泼收尾）
_TEMP_SUMMARY: float = 0.5
# 联网查梗采样温度（优先忠实搜索结果）
_TEMP_ONLINE_LOOKUP: float = 0.4
# 后台图片描述与结构化 JSON 提炼采样温度（要求客观稳定）
_TEMP_STRUCTURED: float = 0.2
# 攻略问答场景最小输出 Token 上限
_KB_MIN_MAX_OUTPUT_TOKENS: int = 600
# 版本更新介绍场景最小输出 Token 上限
_CHANGELOG_MIN_MAX_OUTPUT_TOKENS: int = 450
# 后台图片极简描述输出 Token 上限
_CAPTION_MAX_OUTPUT_TOKENS: int = 256
# 群聊/私聊总结报告输出 Token 上限
_SUMMARY_MAX_OUTPUT_TOKENS: int = 1200
# 后台提炼群友性格与关系 JSON 输出 Token 上限
_PROFILE_EXTRACT_MAX_OUTPUT_TOKENS: int = 700
# 后台提炼主人深层记忆 JSON 输出 Token 上限
_OWNER_MEM_EXTRACT_MAX_OUTPUT_TOKENS: int = 600
# 联网查梗回答输出 Token 上限
_ONLINE_MEME_MAX_OUTPUT_TOKENS: int = 500
# 本地知识库默认语义向量维度
_DEFAULT_EMBED_DIM: int = 768


@dataclass
class ToolCallRequest:
    name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass
class ChatReplyResult:
    text: str
    tool_calls: list[ToolCallRequest] = field(default_factory=list)


class GeminiLLM:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client: genai.Client | None = None
        self._client_api_key: str = ""

    def _get_client(self) -> genai.Client:
        key = self.settings.gemini_api_key
        if not key:
            raise RuntimeError("未配置 GEMINI_API_KEY，请先在根目录 .env 中填写。")
        if self._client is None or self._client_api_key != key:
            self._client = genai.Client(api_key=key)
            self._client_api_key = key
        return self._client

    @staticmethod
    def _extract_text(response: types.GenerateContentResponse) -> str:
        """从响应中安全提取纯文本（忽略 thought_signature 与 function_call 分片，避免 SDK 刷屏警告）。"""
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
                f"{msg.nickname}(QQ:{msg.user_id})"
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
                lines.append(f"- {p.nickname}(QQ:{p.user_id})：{'；'.join(parts)}")
        return "\n".join(lines)

    @staticmethod
    def _format_relations(relations: Sequence[UserRelation]) -> str:
        if not relations:
            return ""
        return "\n".join(
            f"- {r.nick_a}(QQ:{r.user_a}) ↔ {r.nick_b}(QQ:{r.user_b})：{r.relation}"
            for r in relations
            if r.relation
        )

    async def chat_reply(
        self,
        *,
        recent_messages: Sequence[StoredMessage],
        current_sender: str,
        current_content: str,
        speaker_cards: str = "",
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
    ) -> str:
        """兼容纯文本调用入口：返回生成的回复文本。"""
        result = await self.chat_reply_with_tools(
            recent_messages=recent_messages,
            current_sender=current_sender,
            current_content=current_content,
            speaker_cards=speaker_cards,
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
            function_declarations=(),
        )
        return result.text

    async def chat_reply_with_tools(
        self,
        *,
        recent_messages: Sequence[StoredMessage],
        current_sender: str,
        current_content: str,
        speaker_cards: str = "",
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
        function_declarations: Sequence[types.FunctionDeclaration] = (),
    ) -> ChatReplyResult:
        """结合上下文、对话对象身份卡片、在场成员性格与关系、印象和附带图片/表情包，生成回复。"""
        prompt_sections: list[str] = [f"【当前时间】\n{format_current_time()}"]

        if owner_memory_context:
            prompt_sections.append(owner_memory_context)

        profile_block = self._format_profiles(profiles)
        if profile_block:
            profile_title = "【你记住的对方性格与备注】" if is_private else "【本群在场成员性格与备注】"
            prompt_sections.append(f"{profile_title}\n{profile_block}")

        relation_block = self._format_relations(relations)
        if relation_block and not is_private:
            prompt_sections.append(f"【本群在场成员之间的关系】\n{relation_block}")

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
            prompt_sections.append(f"【当前对话对象（请根据 QQ 号准确区分是谁，不要把不同人混为一谈）】\n{speaker_cards}")

        if knowledge_context:
            prompt_sections.append(
                "【参考星际公民攻略知识库（请优先依据以下资料准确回答，资料没写到的不要乱编数值）】\n"
                f"{knowledge_context}"
            )

        if meme_context:
            prompt_sections.append(
                "【命中的热梗/谐音/黑话词典（请瞬间听懂并自然接梗，不要生硬背诵词典定义）】\n"
                f"{meme_context}"
            )

        if changelog_context:
            prompt_sections.append(changelog_context)

        if is_private:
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
        length_guidance = length_profile.guidance
        max_tokens = length_profile.max_output_tokens
        if knowledge_context or is_knowledge_query:
            length_guidance = (
                "【字数控制：攻略问答】群友正在问星际公民攻略，请把关键步骤、位置或数值讲清楚"
                "（简洁有条理，约 2~5 句话，保持猫娘口语化不要太死板）。"
            )
            max_tokens = max(max_tokens, _KB_MIN_MAX_OUTPUT_TOKENS)
        elif changelog_context:
            length_guidance = (
                "【字数控制：介绍近期更新】对方在问你最近更新了什么或有哪些新功能，"
                "请依据上面的更新日志重点挑最新 1~3 个亮点，用俏皮自然的猫娘口语简洁讲清楚（2~4 句话）。"
            )
            max_tokens = max(max_tokens, _CHANGELOG_MIN_MAX_OUTPUT_TOKENS)

        sticker_hint = ""
        if available_stickers:
            cats = "、".join(available_stickers)
            sticker_only_note = (
                "如果此刻只甩一张表情包比打字更合适，也可以直接**只输出** `[表情:标签名]` 不打字；"
                if not (knowledge_context or is_knowledge_query)
                else ""
            )
            sticker_hint = (
                f"\n【可选表情包】你手头有这些情绪的表情包：{cats}。"
                "请优先挑一个最贴合此刻细微情绪的具体标签，在回复最末尾另附 `[表情:标签名]`"
                f"（例如 `[表情:偷笑吃瓜]`，标签名必须严格从上面列表里选一个；{sticker_only_note}确实不需要配图才不加）。"
            )
        bubble_hint = ""
        if self.settings.split_reply_bubbles and not (knowledge_context or is_knowledge_query):
            bubble_hint = (
                "\n【QQ 气泡习惯】像真人发 QQ 一样自然说话；如果想表达 2~3 个短想法，"
                "直接用换行分段（每段一句简短口语，句尾不必加句号）。"
            )
        pass_hint = ""
        if allow_pass and not (knowledge_context or is_knowledge_query):
            pass_hint = (
                "\n【可选择不说话】如果看完上下文觉得群友正在聊私事/正经事，或者此刻插嘴很尴尬、"
                "没必要接话，可以只回复 `[PASS]`（不要带任何其他文字），表示默默看一眼不打扰。"
            )
        catchphrase_block = ""
        if catchphrase_hint:
            catchphrase_block = (
                f"\n【本轮小彩蛋口癖】如果和当前语境自然顺口，可以顺手融入一次口癖 {catchphrase_hint}；"
                "若和当前话题完全不搭，则不要生硬硬塞。"
            )
        prompt_sections.append(
            f"【当前触发消息】\n{trigger_hint}：\n{current_sender}: {current_content}{image_hint}\n\n"
            f"{length_guidance}{bubble_hint}{pass_hint}{catchphrase_block}{sticker_hint}\n"
            f"请以「{self.settings.bot_name}」的身份直接回复："
        )

        contents: list[types.Part | str] = ["\n\n".join(prompt_sections)]
        for img in images:
            contents.append(types.Part.from_bytes(data=img.data, mime_type=img.mime_type))

        config_kwargs: dict[str, Any] = {
            "system_instruction": self.settings.system_prompt,
            "temperature": _TEMP_KNOWLEDGE if (knowledge_context or is_knowledge_query) else _TEMP_CHAT,
            "max_output_tokens": max_tokens,
        }
        if function_declarations and not (knowledge_context or is_knowledge_query):
            config_kwargs["tools"] = [types.Tool(function_declarations=list(function_declarations))]

        try:
            response = await self._get_client().aio.models.generate_content(
                model=self.settings.gemini_model,
                contents=contents,
                config=types.GenerateContentConfig(**config_kwargs),
            )
            tool_calls = self._extract_function_calls(response)
            reply = self._extract_text(response)
            if not reply and not tool_calls:
                return ChatReplyResult(text="呜喵，刚刚脑子突然短路了一下，再说一遍好不好嘛~")
            return ChatReplyResult(text=reply, tool_calls=tool_calls)
        except Exception as exc:
            logger.exception("调用 Gemini 对话接口失败: %s", exc)
            return ChatReplyResult(
                text=f"喵呜…{self.settings.bot_name}信号好像掉线了一秒，稍后再戳我试试吧~"
            )

    async def describe_images(self, images: Sequence[PreparedImage]) -> str:
        """为群友发送的图片/表情包生成极简客观描述，存入 Memory.db 供后续总结使用。"""
        if not images:
            return ""
        contents: list[types.Part | str] = [
            "请用一句极简中文（30字以内）概括这些群聊图片或表情包的画面、文字和情绪，不要多余解释。"
        ]
        for img in images:
            contents.append(types.Part.from_bytes(data=img.data, mime_type=img.mime_type))

        try:
            response = await self._get_client().aio.models.generate_content(
                model=self.settings.gemini_model,
                contents=contents,
                config=types.GenerateContentConfig(
                    temperature=_TEMP_STRUCTURED,
                    max_output_tokens=_CAPTION_MAX_OUTPUT_TOKENS,
                ),
            )
            return self._extract_text(response)
        except Exception as exc:
            logger.warning("后台图片描述生成失败: %s", exc)
            return ""

    async def summarize_chat(
        self,
        *,
        messages: Sequence[StoredMessage],
        scope_label: str,
        is_private: bool = False,
    ) -> str:
        """分析并总结指定区间的群聊或私聊记录。"""
        if not messages:
            return f"喵？{scope_label}里还没有存到聊天记录呢，先多唠两句吧~"

        transcript = self._format_history(messages)
        chat_type = "一对一私聊" if is_private else "QQ 群聊"
        prompt = (
            f"当前时间：{format_current_time()}\n"
            f"以下是【{scope_label}】的{chat_type}记录（共 {len(messages)} 条）：\n\n"
            f"{transcript}\n\n"
            "请按要求生成聊天分析与总结："
        )

        try:
            response = await self._get_client().aio.models.generate_content(
                model=self.settings.summary_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=self.settings.summary_prompt,
                    temperature=_TEMP_SUMMARY,
                    max_output_tokens=_SUMMARY_MAX_OUTPUT_TOKENS,
                ),
            )
            result = self._extract_text(response)
            return result or f"呜喵，这段记录太神秘了，{self.settings.bot_name}一时没总结出来~"
        except Exception as exc:
            logger.exception("调用 Gemini 聊天总结接口失败: %s", exc)
            return "喵呜…生成聊天总结时出了点小状况，请稍后再试一下~"

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        output_dim: int = _DEFAULT_EMBED_DIM,
    ) -> list[list[float]] | None:
        """批量生成文本语义向量，供本地知识库 RAG 检索使用。"""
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
            logger.warning("调用 Gemini Embedding 失败，将回退到关键词检索: %s", exc)
            return None

    async def extract_profiles_and_relations(
        self,
        *,
        messages: Sequence[StoredMessage],
        existing_profiles: Sequence[UserProfile],
        existing_relations: Sequence[UserRelation],
    ) -> dict[str, list[dict[str, Any]]]:
        """从近期群聊中低频提炼确定性高的成员性格/喜好与成员间关系（返回严格 JSON）。"""
        if not messages:
            return {"profiles": [], "relations": []}

        transcript = self._format_history(messages)
        old_profiles = self._format_profiles(existing_profiles) or "（暂无）"
        old_relations = self._format_relations(existing_relations) or "（暂无）"

        prompt = (
            "你是一个群聊关系与性格档案整理助手。请根据下面一段 QQ 群聊记录，增量提炼成员的性格/喜好与成员间关系。\n\n"
            "【已有性格档案】\n"
            f"{old_profiles}\n\n"
            "【已有成员关系】\n"
            f"{old_relations}\n\n"
            "【近期群聊记录】\n"
            f"{transcript}\n\n"
            "【严格要求】\n"
            "1. 只提炼证据充分、反复体现或明确说出的性格、兴趣、游戏偏好（如星际公民爱开什么船/玩法）与真实关系；一次性随口玩笑不要写进档案。\n"
            "2. 对已有档案的人，把新特点与旧特点合并精炼成简短中文短语（每人 traits 最多 45 字，用顿号分隔，不编造）。\n"
            "3. 每条 relation 控制在 25 字以内（例如「经常一起打捞翻车的搭档」「爱互怼的亲友」），只填确实互动明显的两人。\n"
            "4. user_id / user_a / user_b 必须是上面聊天记录里真实出现过的纯数字 QQ 号，绝不可编造。\n"
            "5. 若某人或某对关系没有新发现，不必输出。严格输出如下 JSON：\n"
            '{"profiles": [{"user_id": 123456, "traits": "性格与喜好短语"}], '
            '"relations": [{"user_a": 123456, "user_b": 654321, "relation": "一句话关系"}]}'
        )

        try:
            response = await self._get_client().aio.models.generate_content(
                model=self.settings.gemini_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=_TEMP_STRUCTURED,
                    max_output_tokens=_PROFILE_EXTRACT_MAX_OUTPUT_TOKENS,
                    response_mime_type="application/json",
                ),
            )
            raw_text = self._extract_text(response)
            if not raw_text:
                return {"profiles": [], "relations": []}
            # 容错：剥离可能的 ```json ... ``` 包裹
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
            logger.warning("后台提炼群友性格与关系失败: %s", exc)
            return {"profiles": [], "relations": []}

    async def extract_owner_memories(
        self,
        *,
        messages: Sequence[StoredMessage],
        existing_memories: Sequence[OwnerMemory],
        current_time_str: str,
    ) -> list[dict[str, Any]]:
        """从主人私聊中提炼高价值深层记忆胶囊（生日/纪念日/偏好/近况/约定），自动分级私密性。"""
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

        prompt = (
            "你是主人的贴心长期记忆整理助手。请从下面一段【主人与机器人的私聊记录】中，"
            "提炼出值得跨群长期记住的「主人重要事实胶囊」。\n\n"
            f"【当前时间】\n{current_time_str}\n\n"
            f"【已记住的主人深层记忆】\n{old_block}\n\n"
            f"【最近私聊记录】\n{transcript}\n\n"
            "【严格提取规则】\n"
            "1. 只提炼主人明确说出的重要事实：生日/纪念日、长期喜好/雷点/称呼习惯、近期重要状态（如生病/出差/考试/放假/旅游）、或交代机器人的约定；\n"
            "   普通寒暄、随口调侃、一次性闲聊不要提炼！若没有值得新记住的内容，返回空列表。\n"
            "2. 相对日期必须结合【当前时间】换算为具体日期！例如当前是 2026-12-23，主人说「今天是我生日」→ "
            'category="纪念日", content="12月23日是主人的生日", event_mmdd="12-23", ttl_days=null。\n'
            "3. 严格做好隐私分级（share_in_group）：\n"
            "   - true（可同步到亲友群）：生日/纪念日、公开兴趣爱好、称呼偏好、可以大方聊的近况（如放假/打游戏/旅游）；\n"
            "   - false（仅限私聊，绝不可在群里泄露）：情绪倾诉/私密吐槽、健康隐私、感情/工作秘密、住址/手机号/账号，或主人说「别告诉别人/保密/私下说」。\n"
            "4. 时效设置（ttl_days）：生日、偏好、长期约定填 null（永久有效）；短期近况（如今天感冒、这周出差、明天考试）填 3~14 之间的合理天数。\n"
            "5. 与已有记忆完全重复的不要重复输出；每条 content 控制在 40 字以内，客观清晰。\n"
            "严格输出如下 JSON：\n"
            '{"memories": [{"category": "纪念日", "content": "12月23日是主人的生日", '
            '"share_in_group": true, "event_mmdd": "12-23", "ttl_days": null}]}'
        )

        try:
            response = await self._get_client().aio.models.generate_content(
                model=self.settings.gemini_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=_TEMP_STRUCTURED,
                    max_output_tokens=_OWNER_MEM_EXTRACT_MAX_OUTPUT_TOKENS,
                    response_mime_type="application/json",
                ),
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
            logger.warning("后台提炼主人深层记忆失败: %s", exc)
            return []

    async def lookup_meme_online(
        self,
        *,
        query: str,
        speaker_card: str = "",
        is_private: bool = False,
    ) -> str:
        """使用 Gemini 原生 Google Search 联网查询最新网络热梗/热点，并用猫娘口吻简洁科普。"""
        sections = [f"【当前时间】\n{format_current_time()}"]
        if speaker_card:
            sections.append(f"【当前提问对象】\n{speaker_card}")
        chat_scene = "私聊" if is_private else "QQ 群聊"
        sections.append(
            f"群友正在{chat_scene}里让你联网查一下这个梗或热点：「{query}」。\n"
            "请先通过搜索确认它最新的出处、含义和常见用法，然后以「"
            f"{self.settings.bot_name}」的自然猫娘口吻，用 2~4 句简洁易懂的话解释清楚（不要太死板，也不要堆砌链接）。"
        )
        try:
            response = await self._get_client().aio.models.generate_content(
                model=self.settings.gemini_model,
                contents="\n\n".join(sections),
                config=types.GenerateContentConfig(
                    system_instruction=self.settings.system_prompt,
                    temperature=_TEMP_ONLINE_LOOKUP,
                    max_output_tokens=_ONLINE_MEME_MAX_OUTPUT_TOKENS,
                    tools=[types.Tool(google_search=types.GoogleSearch())],
                ),
            )
            text = self._extract_text(response)
            return text or f"呜喵，网上没搜到关于「{query}」的靠谱解释呢，是不是你们自己造的新梗呀？"
        except Exception as exc:
            logger.exception("联网查梗失败 (%s): %s", query, exc)
            return "喵呜…联网查梗时信号飘去星云外了，稍后再试试吧~"
