"""活体记忆与前瞻小纸条纯规则生产与核销计算引擎（0 DB、0 LLM、显式时钟注入）。

职责与边界：
- 仅提供纯确定性规则计算，严禁导入 `sqlite3`、数据库仓储、`BotBrain`、`ModelGateway`、
  `adapters`、`integrations`、`tools` 或隐式时钟；
- 定义与 §2.3 对齐的来源枚举 `CandidateSourceKind`、置信度上限 `SOURCE_CONFIDENCE_CAPS`
  及冲突枚举 `CandidateConflictStatus`；
- 实现私域消息过滤、事实/偏好/敏感候选提案、轻量极性冲突检测、前瞻小纸条提案、
  前瞻小纸条完成核销（含否定前缀与纯疑问保护）以及夜间反思 `tomorrow_hook` 确定性提取。
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Protocol

# === 长度、TTL 与匹配阈值常量 ===
SENSITIVE_CANDIDATE_CATEGORY: str = "owner_sensitive"
MIN_EFFECTIVE_MESSAGE_CHARS: int = 4
MIN_CANDIDATE_CONTENT_CHARS: int = 6
MAX_CANDIDATE_CONTENT_CHARS: int = 120
MAX_PROSPECTIVE_TOPIC_HINT_CHARS: int = 24
MAX_PROSPECTIVE_CONTENT_CHARS: int = 120

MIN_PROSPECTIVE_TTL_SECONDS: int = 3 * 86400
DEFAULT_PROSPECTIVE_TTL_SECONDS: int = 5 * 86400
MAX_PROSPECTIVE_TTL_SECONDS: int = 7 * 86400
REFLECTION_NOTE_TTL_SECONDS: int = 3 * 86400
DEFAULT_CANDIDATE_TTL_SECONDS: int = 14 * 86400

COMPLETION_MIN_CJK_CHARS: int = 2
COMPLETION_MIN_ALNUM_TOKENS: int = 2


class CandidateSourceKind(StrEnum):
    """候选记忆来源分类（对齐 v0.7.3 §2.3，与字符串兼容）。"""

    USER_EXPLICIT = "user_explicit"
    INFERRED = "inferred"
    SUMMARY = "summary"
    EXTERNAL_MEDIA = "external_media"


class CandidateConflictStatus(StrEnum):
    """候选与既有活跃深层记忆的冲突状态枚举。"""

    NONE = "none"
    POTENTIAL_CONFLICT = "potential_conflict"
    SUPERSEDED = "superseded"


SOURCE_CONFIDENCE_CAPS: MappingProxyType[CandidateSourceKind, float] = MappingProxyType(
    {
        CandidateSourceKind.USER_EXPLICIT: 0.85,
        CandidateSourceKind.INFERRED: 0.72,
        CandidateSourceKind.SUMMARY: 0.70,
        CandidateSourceKind.EXTERNAL_MEDIA: 0.55,
    }
)


class DeepMemoryLike(Protocol):
    """轻量只读活跃深层记忆协议（避免依赖 SQLite 仓储 DTO）。"""

    @property
    def id(self) -> int: ...

    @property
    def content(self) -> str: ...


class ProspectiveNoteLike(Protocol):
    """轻量只读前瞻小纸条协议（避免依赖 SQLite 仓储 DTO）。"""

    @property
    def id(self) -> int: ...

    @property
    def topic_hint(self) -> str: ...

    @property
    def content(self) -> str: ...

    @property
    def status(self) -> str: ...


@dataclass(frozen=True)
class ActiveDeepMemoryRef:
    """用于冲突检测的不可变深层记忆只读引用。"""

    id: int
    content: str
    category: str = "fact"
    subject_user_id: str = ""


@dataclass(frozen=True)
class ActiveProspectiveNoteRef:
    """用于核销匹配的不可变前瞻小纸条只读引用。"""

    id: int
    topic_hint: str
    content: str
    status: str = "active"
    target_user_id: str = ""


@dataclass(frozen=True)
class MemoryCandidateProposal:
    """纯规则提取出的候选记忆不可变提案。"""

    category: str
    content: str
    source_kind: CandidateSourceKind
    confidence: float
    affect_intensity: float = 0.2
    conflict_status: CandidateConflictStatus = CandidateConflictStatus.NONE
    conflict_target_ids: tuple[int, ...] = ()
    source_message_ids: tuple[int, ...] = ()
    expires_at: int | None = None

    def __post_init__(self) -> None:
        resolved_source = CandidateSourceKind(self.source_kind)
        resolved_conflict = CandidateConflictStatus(self.conflict_status)
        clamped_conf = clamp_confidence_for_source(self.confidence, resolved_source)
        clamped_affect = _clamp_unit_float(self.affect_intensity, field_name="affect_intensity")
        object.__setattr__(self, "source_kind", resolved_source)
        object.__setattr__(self, "conflict_status", resolved_conflict)
        object.__setattr__(self, "confidence", clamped_conf)
        object.__setattr__(self, "affect_intensity", clamped_affect)
        object.__setattr__(self, "category", str(self.category or "fact").strip() or "fact")
        object.__setattr__(self, "content", str(self.content).strip())
        object.__setattr__(
            self,
            "conflict_target_ids",
            tuple(int(i) for i in self.conflict_target_ids if not isinstance(i, bool)),
        )
        object.__setattr__(
            self,
            "source_message_ids",
            tuple(int(i) for i in self.source_message_ids if not isinstance(i, bool)),
        )


@dataclass(frozen=True)
class ProspectiveNoteProposal:
    """纯规则提取出的前瞻小纸条不可变提案。"""

    topic_hint: str
    content: str
    ttl_seconds: int
    expires_at: int
    source_kind: CandidateSourceKind = CandidateSourceKind.USER_EXPLICIT
    source_message_id: int | None = None

    def __post_init__(self) -> None:
        if isinstance(self.ttl_seconds, bool) or not isinstance(self.ttl_seconds, int):
            raise TypeError("ttl_seconds 必须为整数")
        if isinstance(self.expires_at, bool) or not isinstance(self.expires_at, int):
            raise TypeError("expires_at 必须为整数")
        clamped_ttl = max(
            MIN_PROSPECTIVE_TTL_SECONDS,
            min(MAX_PROSPECTIVE_TTL_SECONDS, self.ttl_seconds),
        )
        object.__setattr__(self, "ttl_seconds", clamped_ttl)
        object.__setattr__(self, "source_kind", CandidateSourceKind(self.source_kind))
        object.__setattr__(
            self,
            "topic_hint",
            str(self.topic_hint).strip()[:MAX_PROSPECTIVE_TOPIC_HINT_CHARS],
        )
        object.__setattr__(
            self,
            "content",
            str(self.content).strip()[:MAX_PROSPECTIVE_CONTENT_CHARS],
        )


@dataclass(frozen=True)
class MessageProductionResult:
    """单条私域消息纯规则提取结果。"""

    candidates: tuple[MemoryCandidateProposal, ...] = ()
    prospective_notes: tuple[ProspectiveNoteProposal, ...] = ()
    skipped_reason: str = ""

    @property
    def has_proposals(self) -> bool:
        return bool(self.candidates or self.prospective_notes)


@dataclass(frozen=True)
class NoteCompletionMatch:
    """前瞻小纸条完成核销命中结果。"""

    note_id: int
    matched_keyword: str
    overlap_tokens: tuple[str, ...]


@dataclass(frozen=True)
class ReflectionHookResult:
    """夜间反思 `tomorrow_hook` 确定性提取结果（至多产出一项提案）。"""

    prospective_note: ProspectiveNoteProposal | None = None
    candidate: MemoryCandidateProposal | None = None
    skipped_reason: str = ""

    def __post_init__(self) -> None:
        if self.prospective_note is not None and self.candidate is not None:
            raise ValueError("ReflectionHookResult 不能同时产出 prospective_note 与 candidate")

    @property
    def is_empty(self) -> bool:
        return self.prospective_note is None and self.candidate is None


# === 正则与固定词表 ===
_WHITESPACE_RE = re.compile(r"\s+")
_URL_RE = re.compile(r"(?i)(?:https?://\S+|www\.[a-z0-9.-]+\.[a-z]{2,}\S*)")
_MEDIA_PLACEHOLDER_RE = re.compile(
    r"\[(?:"
    r"图片|语音|语音消息|表情|动画表情|表情包|视频|短视频|文件|转发消息|合并转发|"
    r"聊天记录|分享|位置|红包|转账|名片|戳一戳|发了一张图片/表情包"
    r")\]"
)
_EFFECTIVE_CHAR_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")
_CLAUSE_SPLIT_RE = re.compile(r"[，。！？；,!?;]+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;\n])")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ALNUM_TOKEN_RE = re.compile(r"[a-z0-9]+")
_EXPLICIT_DATE_TIME_RE = re.compile(
    r"(?:\d{1,2}\s*月\s*\d{1,2}\s*[日号]|\d{1,2}\s*点(?:半|\d{1,2}分)?|周[一二三四五六日天]|星期[一二三四五六日天]|礼拜[一二三四五六日天])"
)

_SENSITIVE_KEYWORDS: tuple[str, ...] = (
    "家庭住址",
    "住址",
    "地址是",
    "住在",
    "生日",
    "过敏",
    "住院",
    "吃药",
    "生病",
    "诊断",
    "体检报告",
    "抑郁",
    "焦虑症",
    "工资",
    "月薪",
    "年薪",
    "存款",
    "欠款",
    "负债",
    "手机号",
    "电话号",
    "电话是",
    "微信号",
    "身份证",
    "密码",
    "真名",
    "本名",
    "别告诉别人",
    "不要外传",
    "仅私聊",
    "秘密",
    "我爸",
    "我妈",
    "父母",
    "家人",
    "伴侣",
    "男朋友",
    "女朋友",
    "老公",
    "老婆",
)

_EXPLICIT_PREFERENCE_CUES: tuple[str, ...] = (
    "我最喜欢",
    "我超喜欢",
    "我更喜欢",
    "我平时喜欢",
    "我不喜欢",
    "我最讨厌",
    "我讨厌",
    "我受不了",
    "我喜欢",
    "我爱吃",
    "我爱喝",
    "我爱玩",
    "我爱看",
    "我偏爱",
    "我习惯",
    "我不吃",
    "我不喝",
    "我不爱",
    "我戒了",
    "我戒掉",
    "我改喝",
    "我改吃",
    "我平时都",
    "我一般喝",
    "我一般吃",
    "我常喝",
    "我常吃",
)

_FIRST_PERSON_PREF_RE = re.compile(
    r"我(?:现在|最近|其实|以前|早就|已经|真的|确实|本来|一直|平时|一般|实在|有点儿?|比较|特别|非常|超级|不再|开始|居然){1,2}"
    r"(?:不喜欢|最喜欢|超喜欢|更喜欢|喜欢|最讨厌|讨厌|受不了|偏爱|爱吃|爱喝|爱玩|爱看|不吃|不喝|不爱|戒了|戒掉|改喝|改吃)"
)

_INFERRED_PREFERENCE_CUES: tuple[str, ...] = (
    "实在不喜欢",
    "一直很喜欢",
    "每天都要",
    "太好喝了",
    "真好吃",
    "真好喝",
    "最爱吃",
    "最爱喝",
    "最爱",
    "超爱",
    "天天喝",
    "天天吃",
    "受不了",
)

_EXPLICIT_FACT_CUES: tuple[str, ...] = (
    "帮我记住",
    "记住我",
    "我刚入职",
    "我毕业了",
    "我的职业",
    "我的工作",
    "我做的是",
    "我学会了",
    "我搬到",
    "我养了",
    "我买了",
    "我换了",
    "我在学",
    "我其实",
    "我的猫",
    "我的狗",
    "我是",
    "我在",
)

_INFERRED_FACT_CUES: tuple[str, ...] = (
    "最近一直在",
    "这段时间一直",
    "最近在学",
    "平时上班",
    "平时在玩",
    "最近在玩",
)

_FUTURE_INTENT_CUES: tuple[str, ...] = (
    "记得提醒",
    "提醒我",
    "别忘了",
    "约好了",
    "预约了",
    "报名了",
    "安排了",
    "要开会",
    "要面试",
    "要答辩",
    "要体检",
    "要出发",
    "打算",
    "准备",
    "计划",
    "要去",
    "要做",
    "要写",
    "要买",
    "要考",
    "要交",
    "要发",
    "得去",
    "得交",
    "得写",
    "得买",
    "想去",
    "要修",
    "要办",
)

_SHORT_TIME_CLUES: tuple[str, ...] = (
    "大后天",
    "明天上午",
    "明天下午",
    "明天晚上",
    "今晚",
    "明早",
    "明晚",
    "明天",
    "后天",
)

_MEDIUM_TIME_CLUES: tuple[str, ...] = (
    "过两天",
    "过几天",
    "这周",
    "本周",
    "周末",
    "周六",
    "周日",
)

_LONG_TIME_CLUES: tuple[str, ...] = (
    "下个月",
    "几天后",
    "下周",
    "月底",
    "月初",
)

_ALL_TIME_CLUES: tuple[str, ...] = (
    *_SHORT_TIME_CLUES,
    *_MEDIUM_TIME_CLUES,
    *_LONG_TIME_CLUES,
)

# 极性冲突检测词表（按最长优先排列，防止短词遮蔽否定词）
_NEGATIVE_POLARITY_MARKERS: tuple[str, ...] = tuple(
    sorted(
        (
            "实在不喜欢",
            "已经不再",
            "不再喜欢",
            "不喜欢",
            "不爱吃",
            "不爱喝",
            "不爱玩",
            "不爱看",
            "受不了",
            "不爱",
            "讨厌",
            "厌恶",
            "反感",
            "不吃",
            "不喝",
            "戒了",
            "戒掉",
            "过敏",
            "从不",
            "不再",
            "不会",
            "不是",
            "没养",
            "没住",
            "拒绝",
        ),
        key=len,
        reverse=True,
    )
)

_POSITIVE_POLARITY_MARKERS: tuple[str, ...] = tuple(
    sorted(
        (
            "最喜欢",
            "超喜欢",
            "更喜欢",
            "喜欢",
            "爱吃",
            "爱喝",
            "爱玩",
            "爱看",
            "偏爱",
            "最爱",
            "超爱",
            "常喝",
            "常吃",
            "习惯",
            "经常",
            "养了",
            "住在",
            "爱",
        ),
        key=len,
        reverse=True,
    )
)

_CONFLICT_STRIP_TERMS: tuple[str, ...] = tuple(
    sorted(
        (
            *_NEGATIVE_POLARITY_MARKERS,
            *_POSITIVE_POLARITY_MARKERS,
            "我现在",
            "我其实",
            "平时",
            "一般",
            "已经",
            "现在",
            "以前",
            "最近",
            "一直",
            "特别",
            "非常",
            "比较",
            "超级",
            "有点",
            "真的",
            "居然",
            "每天",
            "天天",
            "主人",
            "我们",
            "你们",
            "自己",
            "开始",
            "变得",
            "吃",
            "喝",
            "玩",
            "看",
            "我",
            "你",
            "他",
            "她",
            "它",
            "的",
            "了",
            "很",
            "太",
            "真",
            "最",
            "更",
            "都",
            "也",
            "还",
            "就",
            "是",
            "在",
            "对",
            "改",
            "不",
            "呀",
            "啊",
            "啦",
            "呢",
            "吧",
        ),
        key=len,
        reverse=True,
    )
)

# 小纸条完成核销词表（按最长优先排列）
_COMPLETION_KEYWORDS: tuple[str, ...] = tuple(
    sorted(
        (
            "打卡成功",
            "顺利通过",
            "已经去过",
            "完成了",
            "做完了",
            "写完了",
            "考完了",
            "交完了",
            "买好了",
            "买到了",
            "搞定了",
            "弄好了",
            "办好了",
            "发完了",
            "结束了",
            "已提交",
            "提交了",
            "通过了",
            "去过了",
            "看完了",
            "修好了",
            "改好了",
            "上线了",
            "发布了",
            "搞完了",
            "办妥了",
            "搞完",
            "做完",
            "写完",
            "考完",
            "完成",
            "搞定",
            "弄好",
            "办妥",
            "已办",
        ),
        key=len,
        reverse=True,
    )
)

_COMPLETION_NEGATION_PREFIXES: tuple[str, ...] = (
    "还没来得及",
    "还没有",
    "没来得及",
    "还没做",
    "还没搞",
    "还没写",
    "还没买",
    "还没去",
    "还没考",
    "还没交",
    "不打算",
    "还没",
    "没有",
    "还未",
    "尚未",
    "没做",
    "没搞",
    "没写",
    "没买",
    "没去",
    "没考",
    "没交",
    "没能",
    "不算",
    "差点",
    "准备",
    "打算",
    "快要",
    "将要",
    "不要",
    "未",
    "没",
    "别",
)

_QUESTION_TAIL_RE = re.compile(r"(?:[?？]|(?:[吗呢么]|(?:了|完|好|过)没[呀啊]?)[!！。.~～]*)$")
_QUESTION_INTERROGATIVE_CUES: tuple[str, ...] = (
    "是不是",
    "有没有",
    "完成没",
    "搞定没",
    "弄好没",
    "做完没",
    "写完没",
    "考完没",
    "交了没",
    "买了没",
    "什么时候",
    "几点",
    "哪天",
)

_COMPLETION_STOPWORD_PHRASES: tuple[str, ...] = (
    *_COMPLETION_KEYWORDS,
    *_FUTURE_INTENT_CUES,
    *_ALL_TIME_CLUES,
    "今天",
    "昨天",
    "刚才",
    "刚刚",
    "之前",
    "以前",
    "现在",
    "已经",
    "终于",
    "全部",
    "顺便",
    "一下",
    "一个",
    "这个",
    "那个",
    "这事",
    "那事",
    "东西",
    "事情",
    "我们",
    "你们",
    "他们",
    "我的",
    "你的",
)

_COMPLETION_STOP_CJK_CHARS: frozenset[str] = frozenset(
    "我你他她它的得了在是有和也就都还很太真要会去来把被让给对跟到过着吧吗呢啊哦嗯哈啦呀这那哪么一"
)

_ENGLISH_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "that",
        "this",
        "with",
        "from",
        "have",
        "has",
        "had",
        "are",
        "was",
        "were",
        "you",
        "your",
        "not",
        "but",
        "can",
        "will",
        "just",
        "about",
        "into",
        "all",
        "its",
        "done",
        "todo",
        "ok",
        "yes",
    }
)

_REFLECTION_NOISE_HOOKS: frozenset[str] = frozenset(
    {
        "无",
        "暂无",
        "没有",
        "没什么",
        "待定",
        "略",
        "none",
        "null",
        "n/a",
        "na",
        "明天再说",
        "继续保持",
        "正常互动",
        "自然陪伴",
    }
)

_REFLECTION_FOLLOWUP_CUES: tuple[str, ...] = (
    *_FUTURE_INTENT_CUES,
    *_ALL_TIME_CLUES,
    "顺嘴问",
    "问问",
    "问一下",
    "跟进",
    "聊聊",
    "关心",
    "确认",
    "看看",
    "记得",
    "提醒",
    "关注",
)

_TOPIC_LEADING_FILLERS_RE = re.compile(
    r"^(?:我|明天|后天|大后天|今晚|明早|明晚|这周|本周|下周|周末|周[一二三四五六日天]|"
    r"星期[一二三四五六日天]|礼拜[一二三四五六日天]|过两天|过几天|记得|提醒我|别忘了|"
    r"打算|准备|计划|想要|要去|得去|要|得|会|想)+"
)


def _require_int_ts(now_ts: int) -> int:
    if isinstance(now_ts, bool) or not isinstance(now_ts, int):
        raise TypeError("now_ts 必须为显式整数时间戳")
    return now_ts


def _clamp_unit_float(value: float, *, field_name: str) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{field_name} 不能为布尔值")
    num = float(value)
    if math.isnan(num):
        return 0.0
    if math.isinf(num):
        return 1.0 if num > 0 else 0.0
    return max(0.0, min(1.0, num))


def clamp_confidence_for_source(
    confidence: float,
    source_kind: CandidateSourceKind | str,
) -> float:
    """按来源置信度上限钳制候选置信度（防 NaN / Inf / 布尔值 / 越上限）。"""
    resolved = CandidateSourceKind(source_kind)
    unit = _clamp_unit_float(confidence, field_name="confidence")
    cap = SOURCE_CONFIDENCE_CAPS[resolved]
    return min(unit, cap)


def can_source_drive_promotion(source_kind: CandidateSourceKind | str) -> bool:
    """判断该来源是否允许单独推动候选晋升（`external_media` 严禁单独推动晋升）。"""
    resolved = CandidateSourceKind(source_kind)
    return resolved is not CandidateSourceKind.EXTERNAL_MEDIA


def _collapse_ws(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text).strip()


def _count_effective_chars(text: str) -> int:
    return len(_EFFECTIVE_CHAR_RE.findall(text))


def _is_pure_question(text: str) -> bool:
    cleaned = text.strip()
    if not cleaned:
        return False
    if _QUESTION_TAIL_RE.search(cleaned):
        return True
    return any(cue in cleaned for cue in _QUESTION_INTERROGATIVE_CUES)


def _clean_message_text(text: str) -> tuple[str, str, bool]:
    """清理输入文本，返回 `(cleaned_text, skip_reason, found_url)`。"""
    raw = str(text or "").strip()
    if not raw:
        return "", "empty", False
    if raw.startswith("/"):
        return "", "slash_command", False

    found_url = bool(_URL_RE.search(raw))
    without_urls = _URL_RE.sub(" ", raw)
    if found_url and _count_effective_chars(_MEDIA_PLACEHOLDER_RE.sub(" ", without_urls)) == 0:
        return "", "url_only", True

    had_media_placeholder = bool(_MEDIA_PLACEHOLDER_RE.search(without_urls))
    without_media = _MEDIA_PLACEHOLDER_RE.sub(" ", without_urls)
    cleaned = _collapse_ws(without_media)
    if not cleaned:
        if had_media_placeholder:
            return "", "media_placeholder", found_url
        return "", "empty", found_url

    if _count_effective_chars(cleaned) < MIN_EFFECTIVE_MESSAGE_CHARS:
        return "", "too_short", found_url
    return cleaned, "", found_url


def _trim_text_at_boundary(text: str, max_chars: int) -> str:
    cleaned = _collapse_ws(text)
    if len(cleaned) <= max_chars:
        return cleaned
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(cleaned) if s.strip()]
    kept: list[str] = []
    total = 0
    for sentence in sentences:
        sep = 1 if kept else 0
        if total + sep + len(sentence) <= max_chars:
            kept.append(sentence)
            total += sep + len(sentence)
        else:
            break
    if kept:
        return " ".join(kept)
    return cleaned[:max_chars].strip()


def _extract_polarity(text: str) -> int:
    for neg in _NEGATIVE_POLARITY_MARKERS:
        if neg in text:
            return -1
    for pos in _POSITIVE_POLARITY_MARKERS:
        if pos in text:
            return 1
    return 0


def _extract_conflict_topic_tokens(text: str) -> tuple[frozenset[str], frozenset[str]]:
    lowered = text.lower()
    for term in _CONFLICT_STRIP_TERMS:
        lowered = lowered.replace(term, " ")

    cjk_bigrams: set[str] = set()
    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) >= 2:
            for idx in range(len(run) - 1):
                cjk_bigrams.add(run[idx : idx + 2])

    alnum_tokens = {
        tok
        for tok in _ALNUM_TOKEN_RE.findall(lowered)
        if len(tok) >= 2 and tok not in _ENGLISH_STOPWORDS
    }
    return frozenset(cjk_bigrams), frozenset(alnum_tokens)


def detect_candidate_conflicts(
    content: str,
    active_deep_memories: Sequence[DeepMemoryLike],
) -> tuple[CandidateConflictStatus, tuple[int, ...]]:
    """轻量否定/极性反义冲突检测：比对同会话活跃深层记忆并标记 `potential_conflict`。"""
    if not content.strip() or not active_deep_memories:
        return CandidateConflictStatus.NONE, ()

    cand_polarity = _extract_polarity(content)
    if cand_polarity == 0:
        return CandidateConflictStatus.NONE, ()
    cand_cjk, cand_alnum = _extract_conflict_topic_tokens(content)
    if not cand_cjk and not cand_alnum:
        return CandidateConflictStatus.NONE, ()

    matched_ids: list[int] = []
    seen_ids: set[int] = set()
    for mem in active_deep_memories:
        mem_text = str(mem.content or "").strip()
        if not mem_text:
            continue
        mem_polarity = _extract_polarity(mem_text)
        if cand_polarity * mem_polarity != -1:
            continue
        mem_cjk, mem_alnum = _extract_conflict_topic_tokens(mem_text)
        if (cand_cjk & mem_cjk) or (cand_alnum & mem_alnum):
            mem_id = int(mem.id)
            if mem_id not in seen_ids:
                seen_ids.add(mem_id)
                matched_ids.append(mem_id)

    if matched_ids:
        return CandidateConflictStatus.POTENTIAL_CONFLICT, tuple(matched_ids)
    return CandidateConflictStatus.NONE, ()


def _match_candidate_rule(
    text: str,
    *,
    is_owner_dm: bool,
    has_external_media: bool,
) -> tuple[str, CandidateSourceKind, float, float] | None:
    """匹配事实/偏好/敏感候选规则，返回 `(category, source_kind, confidence, affect_intensity)`。"""
    if _is_pure_question(text):
        return None
    if text.startswith("你") and "我" not in text:
        return None

    has_sensitive = any(kw in text for kw in _SENSITIVE_KEYWORDS)
    has_explicit_pref = any(cue in text for cue in _EXPLICIT_PREFERENCE_CUES) or bool(
        _FIRST_PERSON_PREF_RE.search(text)
    )
    has_inferred_pref = any(cue in text for cue in _INFERRED_PREFERENCE_CUES)
    has_explicit_fact = any(cue in text for cue in _EXPLICIT_FACT_CUES)
    has_inferred_fact = any(cue in text for cue in _INFERRED_FACT_CUES)

    if has_sensitive:
        is_explicit = "我" in text or is_owner_dm or has_explicit_pref or has_explicit_fact
        source = CandidateSourceKind.USER_EXPLICIT if is_explicit else CandidateSourceKind.INFERRED
        base_conf = 0.82 if is_explicit else 0.68
        category = SENSITIVE_CANDIDATE_CATEGORY
        affect = 0.45
    elif has_explicit_pref:
        source = CandidateSourceKind.USER_EXPLICIT
        base_conf = 0.82
        category = "preference"
        affect = 0.35
    elif has_explicit_fact:
        source = CandidateSourceKind.USER_EXPLICIT
        base_conf = 0.80
        category = "fact"
        affect = 0.25
    elif has_inferred_pref:
        source = CandidateSourceKind.INFERRED
        base_conf = 0.68
        category = "preference"
        affect = 0.30
    elif has_inferred_fact:
        source = CandidateSourceKind.INFERRED
        base_conf = 0.66
        category = "fact"
        affect = 0.20
    else:
        return None

    if has_external_media:
        source = CandidateSourceKind.EXTERNAL_MEDIA
        base_conf = clamp_confidence_for_source(base_conf, source)
    else:
        base_conf = clamp_confidence_for_source(base_conf, source)
    return category, source, base_conf, affect


def _derive_prospective_ttl(text: str) -> int:
    if any(clue in text for clue in _SHORT_TIME_CLUES):
        return MIN_PROSPECTIVE_TTL_SECONDS
    if any(clue in text for clue in _LONG_TIME_CLUES) or _EXPLICIT_DATE_TIME_RE.search(text):
        return MAX_PROSPECTIVE_TTL_SECONDS
    if any(clue in text for clue in _MEDIUM_TIME_CLUES):
        return DEFAULT_PROSPECTIVE_TTL_SECONDS
    return DEFAULT_PROSPECTIVE_TTL_SECONDS


def _extract_topic_hint(text: str) -> str:
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(text) if c.strip()]
    base = clauses[0] if clauses else text.strip()
    stripped = _TOPIC_LEADING_FILLERS_RE.sub("", base).strip(" ，。！？；,!?;：:")
    candidate = stripped if len(stripped) >= 2 else base
    return candidate[:MAX_PROSPECTIVE_TOPIC_HINT_CHARS].strip()


def _extract_prospective_proposal(
    text: str,
    *,
    now_ts: int,
    source_kind: CandidateSourceKind,
    source_message_id: int | None,
) -> ProspectiveNoteProposal | None:
    if _is_pure_question(text):
        return None
    if text.startswith("你") and "我" not in text:
        return None

    has_future_intent = any(cue in text for cue in _FUTURE_INTENT_CUES)
    has_time_clue = any(clue in text for clue in _ALL_TIME_CLUES) or bool(
        _EXPLICIT_DATE_TIME_RE.search(text)
    )
    if not (has_future_intent and has_time_clue):
        return None

    content = _trim_text_at_boundary(text, MAX_PROSPECTIVE_CONTENT_CHARS)
    if len(content) < MIN_CANDIDATE_CONTENT_CHARS:
        return None

    topic_hint = _extract_topic_hint(content)
    if not topic_hint:
        return None

    ttl_seconds = _derive_prospective_ttl(content)
    return ProspectiveNoteProposal(
        topic_hint=topic_hint,
        content=content,
        ttl_seconds=ttl_seconds,
        expires_at=now_ts + ttl_seconds,
        source_kind=source_kind,
        source_message_id=source_message_id,
    )


def produce_from_private_message(
    text: str,
    *,
    now_ts: int,
    is_public_channel: bool = False,
    is_bot_message: bool = False,
    is_ally_bot: bool = False,
    is_owner_dm: bool = False,
    source_message_id: int | None = None,
    active_deep_memories: Sequence[DeepMemoryLike] = (),
    has_external_media: bool = False,
) -> MessageProductionResult:
    """从单条私域入站消息按纯确定性规则提取候选记忆与前瞻小纸条提案。"""
    ts = _require_int_ts(now_ts)
    if is_public_channel:
        return MessageProductionResult(skipped_reason="public_channel")
    if is_bot_message:
        return MessageProductionResult(skipped_reason="bot_message")
    if is_ally_bot:
        return MessageProductionResult(skipped_reason="ally_bot")

    cleaned, skip_reason, found_url = _clean_message_text(text)
    if skip_reason:
        return MessageProductionResult(skipped_reason=skip_reason)

    effective_external = bool(has_external_media or found_url)
    msg_ids: tuple[int, ...] = (
        (source_message_id,)
        if source_message_id is not None and not isinstance(source_message_id, bool)
        else ()
    )

    candidates: list[MemoryCandidateProposal] = []
    matched = _match_candidate_rule(
        cleaned,
        is_owner_dm=is_owner_dm,
        has_external_media=effective_external,
    )
    if matched is not None:
        category, source_kind, confidence, affect = matched
        candidate_content = _trim_text_at_boundary(cleaned, MAX_CANDIDATE_CONTENT_CHARS)
        if len(candidate_content) >= MIN_CANDIDATE_CONTENT_CHARS:
            conflict_status, conflict_ids = detect_candidate_conflicts(
                candidate_content,
                active_deep_memories,
            )
            candidates.append(
                MemoryCandidateProposal(
                    category=category,
                    content=candidate_content,
                    source_kind=source_kind,
                    confidence=confidence,
                    affect_intensity=affect,
                    conflict_status=conflict_status,
                    conflict_target_ids=conflict_ids,
                    source_message_ids=msg_ids,
                    expires_at=ts + DEFAULT_CANDIDATE_TTL_SECONDS,
                )
            )

    notes: list[ProspectiveNoteProposal] = []
    note_source = (
        CandidateSourceKind.EXTERNAL_MEDIA
        if effective_external
        else CandidateSourceKind.USER_EXPLICIT
    )
    note_proposal = _extract_prospective_proposal(
        cleaned,
        now_ts=ts,
        source_kind=note_source,
        source_message_id=(
            source_message_id
            if source_message_id is not None and not isinstance(source_message_id, bool)
            else None
        ),
    )
    if note_proposal is not None:
        notes.append(note_proposal)

    return MessageProductionResult(
        candidates=tuple(candidates),
        prospective_notes=tuple(notes),
    )


def _extract_unnegated_completion_clauses(text: str) -> tuple[tuple[str, str], ...]:
    """按分句提取包含无否定前缀固定完成词的 `(clause, keyword)` 列表，隔离否定/疑问分句。"""
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(text) if c.strip()]
    matched_clauses: list[tuple[str, str]] = []
    for clause in clauses:
        if _is_pure_question(clause):
            continue
        for keyword in _COMPLETION_KEYWORDS:
            idx = clause.find(keyword)
            if idx == -1:
                continue
            prefix = clause[:idx]
            if any(neg in prefix for neg in _COMPLETION_NEGATION_PREFIXES):
                continue
            matched_clauses.append((clause, keyword))
            break
    return tuple(matched_clauses)


def _extract_completion_meaningful_tokens(text: str) -> tuple[frozenset[str], frozenset[str]]:
    """提取用于小纸条核销的去停用词有效汉字集与字母数字词元集。"""
    normalized = text.lower()
    for phrase in _COMPLETION_STOPWORD_PHRASES:
        normalized = normalized.replace(phrase, " ")

    cjk_chars: set[str] = set()
    for run in _CJK_RUN_RE.findall(normalized):
        for ch in run:
            if ch not in _COMPLETION_STOP_CJK_CHARS:
                cjk_chars.add(ch)

    alnum_tokens = {
        tok
        for tok in _ALNUM_TOKEN_RE.findall(normalized)
        if len(tok) >= 2 and tok not in _ENGLISH_STOPWORDS
    }
    return frozenset(cjk_chars), frozenset(alnum_tokens)


def match_completed_prospective_notes(
    text: str,
    active_notes: Sequence[ProspectiveNoteLike],
    *,
    is_public_channel: bool = False,
    is_bot_message: bool = False,
    is_ally_bot: bool = False,
) -> tuple[NoteCompletionMatch, ...]:
    """检测消息是否完成某条活跃前瞻小纸条（仅在无否定完成分句内计算有效词面交集）。"""
    if is_public_channel or is_bot_message or is_ally_bot or not active_notes:
        return ()

    cleaned, skip_reason, _ = _clean_message_text(text)
    if skip_reason or _is_pure_question(cleaned):
        return ()

    completion_clauses = _extract_unnegated_completion_clauses(cleaned)
    if not completion_clauses:
        return ()

    clause_token_sets: list[tuple[str, frozenset[str], frozenset[str]]] = []
    for clause, keyword in completion_clauses:
        clause_cjk, clause_alnum = _extract_completion_meaningful_tokens(clause)
        if (
            len(clause_cjk) >= COMPLETION_MIN_CJK_CHARS
            or len(clause_alnum) >= COMPLETION_MIN_ALNUM_TOKENS
        ):
            clause_token_sets.append((keyword, clause_cjk, clause_alnum))

    if not clause_token_sets:
        return ()

    matches: list[NoteCompletionMatch] = []
    for note in active_notes:
        if str(note.status) != "active":
            continue
        note_text = f"{note.topic_hint} {note.content}".strip()
        if not note_text:
            continue
        note_cjk, note_alnum = _extract_completion_meaningful_tokens(note_text)
        for keyword, clause_cjk, clause_alnum in clause_token_sets:
            shared_cjk = sorted(clause_cjk & note_cjk)
            shared_alnum = sorted(clause_alnum & note_alnum)
            if (
                len(shared_cjk) >= COMPLETION_MIN_CJK_CHARS
                or len(shared_alnum) >= COMPLETION_MIN_ALNUM_TOKENS
            ):
                matches.append(
                    NoteCompletionMatch(
                        note_id=int(note.id),
                        matched_keyword=keyword,
                        overlap_tokens=tuple((*shared_cjk, *shared_alnum)),
                    )
                )
                break
    return tuple(matches)


def produce_from_reflection_hook(
    tomorrow_hook: str | None,
    *,
    now_ts: int,
) -> ReflectionHookResult:
    """从夜间反思已通过 Schema 校验的 `tomorrow_hook` 确定性产出 1 条小纸条或低置信摘要候选。"""
    ts = _require_int_ts(now_ts)
    if not isinstance(tomorrow_hook, str):
        return ReflectionHookResult(skipped_reason="invalid_hook")

    cleaned, skip_reason, _ = _clean_message_text(tomorrow_hook)
    if skip_reason:
        return ReflectionHookResult(skipped_reason=skip_reason)

    if cleaned.lower().strip(" 。.!！?？") in _REFLECTION_NOISE_HOOKS:
        return ReflectionHookResult(skipped_reason="noise_hook")

    content = _trim_text_at_boundary(cleaned, MAX_PROSPECTIVE_CONTENT_CHARS)
    if len(content) < MIN_CANDIDATE_CONTENT_CHARS:
        return ReflectionHookResult(skipped_reason="too_short")

    has_followup_cue = any(cue in content for cue in _REFLECTION_FOLLOWUP_CUES) or bool(
        _EXPLICIT_DATE_TIME_RE.search(content)
    )
    if has_followup_cue:
        topic_hint = _extract_topic_hint(content)
        if topic_hint:
            note = ProspectiveNoteProposal(
                topic_hint=topic_hint,
                content=content,
                ttl_seconds=REFLECTION_NOTE_TTL_SECONDS,
                expires_at=ts + REFLECTION_NOTE_TTL_SECONDS,
                source_kind=CandidateSourceKind.SUMMARY,
                source_message_id=None,
            )
            return ReflectionHookResult(prospective_note=note)

    category = (
        SENSITIVE_CANDIDATE_CATEGORY if any(kw in content for kw in _SENSITIVE_KEYWORDS) else "fact"
    )
    candidate = MemoryCandidateProposal(
        category=category,
        content=content,
        source_kind=CandidateSourceKind.SUMMARY,
        confidence=0.65,
        affect_intensity=0.2,
        conflict_status=CandidateConflictStatus.NONE,
        conflict_target_ids=(),
        source_message_ids=(),
        expires_at=ts + DEFAULT_CANDIDATE_TTL_SECONDS,
    )
    return ReflectionHookResult(candidate=candidate)
