"""分段式 Markdown 提示词模板热读取器（用于外置 LLM 风格提示词与技能提示词）。"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

_SECTION_HEADING_RE = re.compile(r"^##\s*\[([a-zA-Z0-9_.-]+)\]\s*$")
_META_LINE_RE = re.compile(r"^([a-zA-Z0-9_.-]+)\s*[:：]\s*(.+)$")

# 当 prompts/llm_prompts.md 被误删时的最小中性回退模板（不含特定人设硬编码）
DEFAULT_LLM_TEMPLATES: dict[str, str] = {
    "changelog_guidance": (
        "【字数控制：介绍近期更新】对方在问你最近更新了什么或有哪些新功能，"
        "请依据上面的更新日志挑最新 1~3 个亮点，按你当前的人设口吻自然简洁讲清楚（2~4 句话）。"
    ),
    "sticker_only_note": "如果此刻只发表情包比打字更合适，也可以直接只输出 `[表情:标签名]` 不打字；",
    "sticker_hint": (
        "【可选表情包】你手头有这些情绪的表情包：{categories}。"
        "可挑最贴合此刻情绪的一个标签在回复末尾另附 `[表情:标签名]`（{sticker_only_note}不需要配图则不加）。"
    ),
    "bubble_hint": "【多气泡习惯】若想表达 2~3 个短想法，可直接用换行分段（每段一句简短口语，句尾不必加句号）。",
    "pass_hint": "【可选择不说话】若此刻插嘴尴尬或没必要接话，可只回复 `[PASS]`。",
    "catchphrase_hint": "【本轮彩蛋口癖】若语境自然顺口可融入一次口癖 {catchphrase}；不搭则不加。",
    "reply_empty_fallback": "刚刚信号闪了一下，再说一遍好不好~",
    "reply_error_fallback": "{bot_name}信号好像掉线了一秒，稍后再试试吧~",
    "image_caption_prompt": "请用一句极简中文（30字以内）概括这些图片或表情包的画面、文字和情绪，不要多余解释。",
    "summary_empty_reply": "{scope_label}里还没有存到聊天记录呢~",
    "summary_fallback": "这段记录暂时没总结出来~",
    "summary_error_fallback": "生成聊天总结时出了点小状况，请稍后再试一下~",
    "online_lookup_prompt": (
        "对方正在{chat_scene}里让你联网搜索：「{query}」。\n"
        "请先通过搜索核实最新、可靠的信息，然后以「{bot_name}」的自然口语风格，用 2~5 句简洁清晰的话给出重点结论（不确定时如实说明，不要堆砌裸链接）。"
    ),
    "online_lookup_empty": "网上暂时没搜到关于「{query}」的靠谱信息呢，换个关键词试试吧~",
    "online_lookup_error": "联网搜索时连接超时了，稍后再试试吧~",
    "profile_extract_prompt": (
        "请根据下面聊天记录，增量提炼成员性格/喜好与成员关系。\n\n"
        "【已有性格档案】\n{old_profiles}\n\n"
        "【已有成员关系】\n{old_relations}\n\n"
        "【近期聊天记录】\n{transcript}\n\n"
        "要求：只提炼证据充分的长期特点（traits<=45字）与真实互动关系（relation<=25字），"
        "user_id / user_a / user_b 必须原样使用记录中的用户 ID，严格输出 JSON：\n"
        '{{"profiles": [{{"user_id": "qq:user:123456", "traits": "性格与喜好"}}], '
        '"relations": [{{"user_a": "qq:user:123456", "user_b": "qq:user:654321", "relation": "关系"}}]}}'
    ),
    "owner_memory_extract_prompt": (
        "请从下面【主人与机器人的私聊记录】中提炼值得长期记住的重要事实胶囊。\n\n"
        "【当前时间】\n{current_time_str}\n\n"
        "【已记住的主人深层记忆】\n{old_block}\n\n"
        "【最近私聊记录】\n{transcript}\n\n"
        "要求：只提炼生日/纪念日、长期偏好、重要近况或约定；相对日期换算为 MM-DD；"
        "严格区分 share_in_group（私密填 false，公开填 true），短期近况设置 ttl_days（3~14），长期填 null。\n"
        '严格输出 JSON：{{"memories": [{{"category": "纪念日", "content": "...", '
        '"share_in_group": true, "event_mmdd": "12-23", "ttl_days": null}}]}}'
    ),
}


def parse_markdown_template_file(raw_text: str) -> tuple[dict[str, str], dict[str, str]]:
    """解析带可选头部元数据与 `## [section]` 分段的 Markdown 模板文件。

    Returns:
        (metadata_dict, sections_dict)
    """
    meta: dict[str, str] = {}
    sections: dict[str, list[str]] = {}
    current_key: str | None = None

    for raw_line in (raw_text or "").splitlines():
        stripped = raw_line.strip()
        heading_match = _SECTION_HEADING_RE.match(stripped)
        if heading_match:
            current_key = heading_match.group(1).strip()
            sections.setdefault(current_key, [])
            continue

        if current_key is None:
            if not stripped or stripped.startswith("#"):
                continue
            meta_match = _META_LINE_RE.match(stripped)
            if meta_match:
                meta[meta_match.group(1).strip().lower()] = meta_match.group(2).strip()
            continue

        if stripped.startswith("# ") and not sections[current_key]:
            continue
        sections[current_key].append(raw_line)

    cleaned_sections = {k: "\n".join(lines).strip() for k, lines in sections.items() if "\n".join(lines).strip()}
    return meta, cleaned_sections


class PromptTemplateManager:
    """按文件 mtime 热缓存分段式提示词模板。"""

    def __init__(
        self,
        file_path: Path | str,
        defaults: dict[str, str] | None = None,
    ) -> None:
        self.file_path = Path(file_path)
        self.defaults: dict[str, str] = dict(defaults or {})
        self._cached_sig: tuple[int, int] | None = None
        self._cached_meta: dict[str, str] = {}
        self._cached_sections: dict[str, str] = {}

    def _reload_if_needed(self) -> None:
        if not self.file_path.is_file():
            self._cached_sig = None
            self._cached_meta = {}
            self._cached_sections = {}
            return
        try:
            st = self.file_path.stat()
            sig = (st.st_mtime_ns, st.st_size)
            if sig == self._cached_sig:
                return
            raw = self.file_path.read_text(encoding="utf-8")
        except OSError:
            return
        meta, sections = parse_markdown_template_file(raw)
        self._cached_sig = sig
        self._cached_meta = meta
        self._cached_sections = sections

    def get_meta(self, key: str, default: str = "") -> str:
        self._reload_if_needed()
        return self._cached_meta.get(key.lower(), default)

    def get(self, key: str, fallback: str = "") -> str:
        self._reload_if_needed()
        val = self._cached_sections.get(key)
        if val:
            return val
        return self.defaults.get(key, fallback)

    def render(self, key: str, fallback: str = "", **kwargs: Any) -> str:
        template = self.get(key, fallback=fallback)
        if not template:
            return ""
        try:
            return template.format(**kwargs)
        except KeyError:
            return template
