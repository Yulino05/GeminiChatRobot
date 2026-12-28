"""纯本地 0-Token 确定性公域引战/挑衅（provocation）下限滤镜（严格 fail-closed）。

职责与边界：
- 对公域评论路径（`InteractionMode.PUBLIC_COMMENT`）的入站通知上下文与出站草稿做确定性引战风险评分；
- 支持内置安全默认规则集与可选热加载词表（按文件 `mtime_ns` / `size` 自动热更新）：
  - 未传入词表路径或可选文件不存在时，回退内置安全默认规则集；
  - 指定词表存在但读取失败、语法或正则非法、有效规则集为空，或评估过程出现任意异常时，
    100% 返回 `ProvocationResult(score=1.0, blocked=True, matched_tags=("filter_error",), source="error")`；
- 非 `InteractionMode.PUBLIC_COMMENT`（如 QQ 群聊、私聊、被动消费）不触发公域硬拦截；
- 不导入 `adapters/*` 或 `integrations/*`，不含任何平台专属原生字段；
- 对外入口：`DEFAULT_PROVOCATION_THRESHOLD`、`ProvocationSource`、`ProvocationResult`、
  `ProvocationFilter`、`evaluate_provocation`。
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from core.protocol import ChannelProfile, InteractionMode

DEFAULT_PROVOCATION_THRESHOLD: float = 0.6
MIN_PROVOCATION_THRESHOLD: float = 0.1
MAX_PROVOCATION_THRESHOLD: float = 1.0

ProvocationSource = Literal["rules", "error"]

_TAG_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_WHITESPACE_RE = re.compile(r"\s+")
_CJK_SPACED_OBFUSCATION_RE = re.compile(r"(?<=[\u4e00-\u9fff])[\s._\-*/\\|·•]+(?=[\u4e00-\u9fff])")


class _ProvocationRuleError(ValueError):
    """内部规则解析或校验错误（统一转化为 fail-closed `source="error"` 结果）。"""


@dataclass(frozen=True)
class _CompiledProvocationRule:
    """单条已编译的确定性引战判定规则。"""

    tag: str
    weight: float
    keywords: tuple[str, ...] = ()
    pattern: re.Pattern[str] | None = None

    def matches(self, normalized_text: str, compact_cjk_text: str) -> bool:
        if self.keywords:
            return any(kw in normalized_text or kw in compact_cjk_text for kw in self.keywords)
        if self.pattern is not None:
            return bool(
                self.pattern.search(normalized_text) or self.pattern.search(compact_cjk_text)
            )
        return False


@dataclass(frozen=True)
class ProvocationResult:
    """确定性公域引战/挑衅下限判定结果快照。"""

    score: float
    blocked: bool
    matched_tags: tuple[str, ...] = ()
    source: ProvocationSource = "rules"


_FAIL_CLOSED_ERROR_RESULT = ProvocationResult(
    score=1.0,
    blocked=True,
    matched_tags=("filter_error",),
    source="error",
)

# 内置安全默认规则文本（与 prompts/lexicon/provocation_rules.txt 分类保持对齐，
# 供未传入词表路径或可选词表不存在时安全兜底）。
_BUILTIN_DEFAULT_RULES_TEXT: str = """
direct_insult | keywords | 0.90 | 傻逼,煞笔,沙比,傻卵,脑残,脑瘫,弱智,智障,蠢货,蠢猪,狗东西,贱人,贱货,贱种,畜生玩意,司马玩意,死妈,孤儿玩意,废物点心,人渣败类
direct_insult | regex | 0.85 | 你(?:就是个|真是个|纯粹是|算什么)(?:废物|垃圾|蠢货|脑残|弱智|小丑|败类|傻[逼比叉卵xX])
direct_insult | regex | 0.80 | (?:没脑子|脑子进水|脑子有坑|脑子有病|眼瞎了|瞎了狗眼)(?:吧|吗|是吧|啊|呢)
flame_bait | keywords | 0.85 | 来对线,出来对线,有种对线,敢不敢对线,不服来战,不服单挑,接着吠,继续吠,搁这犬吠,洗地狗,护主犬,孝子贤孙,结晶粉,水军死全家,收了多少狗粮
flame_bait | regex | 0.80 | (?:孝子|水军|黑子|卫兵|饭圈狗).{0,6}(?:滚|爬|洗地|闭嘴|暴毙)
flame_bait | regex | 0.75 | (?:给爷|趁早|赶紧)(?:滚蛋|滚出去|爬远点)|谁问你了.{0,6}(?:滚|闭嘴|小丑)
identity_attack | keywords | 0.85 | 地域黑,滚回你们那,一帮贱畜,群体全是脑残,全员恶人脑瘫
identity_attack | regex | 0.80 | (?:玩这游戏|看这视频|这圈子|你们这群)的?(?:人|玩家|观众|粉丝)?(?:全是|都是)(?:傻[逼比叉卵]?|脑残|弱智|畜生|孤儿|垃圾)
harassment_curse | keywords | 0.95 | 去死吧你,早点暴毙,全家暴毙,户口本只剩一页,开盒你,把你开盒,出道你全家,挂你全家,人肉你,网暴你
sarcastic_mockery | keywords | 0.35 | 阴阳怪气谁呢,不会真有人信吧,小丑竟是你,急了急了它急了,破防了是吧
hostile_dismissal | keywords | 0.35 | 少在这装懂哥,懂哥闭嘴,回家喝奶去吧,你也配评价,趁早销号吧,滚去重修语文
"""


def _normalize_for_match(text: str) -> tuple[str, str]:
    cleaned = _ZERO_WIDTH_RE.sub("", text).lower()
    collapsed = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if not collapsed:
        return "", ""
    compact_cjk = _CJK_SPACED_OBFUSCATION_RE.sub("", collapsed)
    return collapsed, compact_cjk


def _parse_rules_text(raw_text: str) -> tuple[_CompiledProvocationRule, ...]:
    """解析并校验规则文本；任何格式错误、非法正则或空规则集一律抛出 `_ProvocationRuleError`。"""
    compiled: list[_CompiledProvocationRule] = []
    for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("//"):
            raise _ProvocationRuleError(f"第 {line_no} 行使用了禁止的 // 注释语法")
        parts = [segment.strip() for segment in line.split("|", 3)]
        if len(parts) != 4:
            raise _ProvocationRuleError(f"第 {line_no} 行缺少 4 段管道分隔字段")

        tag, mode, weight_raw, expr = parts
        if not _TAG_NAME_RE.fullmatch(tag):
            raise _ProvocationRuleError(f"第 {line_no} 行分类标签非法: {tag!r}")

        try:
            weight = float(weight_raw)
        except ValueError as exc:
            raise _ProvocationRuleError(
                f"第 {line_no} 行风险分值不是有效浮点数: {weight_raw!r}"
            ) from exc
        if not math.isfinite(weight) or weight <= 0.0 or weight > 1.0:
            raise _ProvocationRuleError(f"第 {line_no} 行风险分值超出 (0.0, 1.0] 范围: {weight}")

        if not expr:
            raise _ProvocationRuleError(f"第 {line_no} 行匹配表达式为空")

        mode_lower = mode.lower()
        if mode_lower == "keywords":
            raw_terms = [item.strip() for item in expr.replace("，", ",").split(",")]
            if any(not item for item in raw_terms):
                raise _ProvocationRuleError(f"第 {line_no} 行存在空关键词项")
            normalized_terms: list[str] = []
            for item in raw_terms:
                norm_term, compact_term = _normalize_for_match(item)
                chosen = compact_term or norm_term
                if not chosen:
                    raise _ProvocationRuleError(f"第 {line_no} 行关键词归一化后为空")
                normalized_terms.append(chosen)
            compiled.append(
                _CompiledProvocationRule(
                    tag=tag,
                    weight=weight,
                    keywords=tuple(dict.fromkeys(normalized_terms)),
                )
            )
        elif mode_lower == "regex":
            try:
                regex_obj = re.compile(expr, re.IGNORECASE)
            except re.error as exc:
                raise _ProvocationRuleError(f"第 {line_no} 行正则表达式非法: {exc}") from exc
            compiled.append(
                _CompiledProvocationRule(
                    tag=tag,
                    weight=weight,
                    pattern=regex_obj,
                )
            )
        else:
            raise _ProvocationRuleError(
                f"第 {line_no} 行不支持的匹配模式 {mode!r}（仅允许 keywords 或 regex）"
            )

    if not compiled:
        raise _ProvocationRuleError("加载后的有效引战规则集为空")
    return tuple(compiled)


_BUILTIN_DEFAULT_RULES: tuple[_CompiledProvocationRule, ...] = _parse_rules_text(
    _BUILTIN_DEFAULT_RULES_TEXT
)


def _validate_threshold(threshold: float) -> float:
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        raise TypeError("threshold 必须为数值")
    val = float(threshold)
    if not math.isfinite(val) or val < MIN_PROVOCATION_THRESHOLD or val > MAX_PROVOCATION_THRESHOLD:
        raise ValueError(
            f"threshold 必须在 [{MIN_PROVOCATION_THRESHOLD}, {MAX_PROVOCATION_THRESHOLD}] 范围内: {val}"
        )
    return val


def _extract_text_segments(texts: str | Sequence[str | None]) -> tuple[str, ...]:
    if isinstance(texts, str):
        return (texts,)
    if isinstance(texts, (bytes, bytearray)) or not isinstance(texts, Sequence):
        raise TypeError("texts 必须为字符串或字符串序列")
    segments: list[str] = []
    for item in texts:
        if item is None:
            continue
        if not isinstance(item, str):
            raise TypeError(f"texts 序列元素必须为 str 或 None，收到 {type(item).__name__}")
        if item:
            segments.append(item)
    return tuple(segments)


class ProvocationFilter:
    """支持可选词表热加载与严格 fail-closed 语义的公域引战下限滤镜。"""

    def __init__(self, rules_path: Path | str | None = None) -> None:
        self._rules_path: Path | None = Path(rules_path) if rules_path is not None else None
        self._cached_sig: tuple[int, int] | None = None
        self._cached_rules: tuple[_CompiledProvocationRule, ...] | None = None
        self._cached_failed: bool = False

    @property
    def rules_path(self) -> Path | None:
        return self._rules_path

    def _load_active_rules(self) -> tuple[_CompiledProvocationRule, ...]:
        if self._rules_path is None:
            return _BUILTIN_DEFAULT_RULES

        path = self._rules_path
        if not path.exists():
            self._cached_sig = None
            self._cached_rules = None
            self._cached_failed = False
            return _BUILTIN_DEFAULT_RULES

        if not path.is_file():
            raise _ProvocationRuleError(f"引战规则路径不是普通文件: {path}")

        stat = path.stat()
        sig = (stat.st_mtime_ns, stat.st_size)
        if sig == self._cached_sig:
            if self._cached_failed or self._cached_rules is None:
                raise _ProvocationRuleError("引战规则文件处于已缓存的损坏状态")
            return self._cached_rules

        try:
            content = path.read_text(encoding="utf-8")
            parsed = _parse_rules_text(content)
        except Exception as exc:
            self._cached_sig = sig
            self._cached_rules = None
            self._cached_failed = True
            raise _ProvocationRuleError(f"加载引战规则文件失败: {exc}") from exc

        self._cached_sig = sig
        self._cached_rules = parsed
        self._cached_failed = False
        return parsed

    def evaluate(
        self,
        texts: str | Sequence[str | None],
        *,
        profile: ChannelProfile | None = None,
        threshold: float = DEFAULT_PROVOCATION_THRESHOLD,
    ) -> ProvocationResult:
        """评估文本（或入站上下文元组）是否触及公域引战拦截下限。"""
        try:
            if profile is not None:
                if not isinstance(profile, ChannelProfile):
                    return _FAIL_CLOSED_ERROR_RESULT
                if profile.interaction_mode is not InteractionMode.PUBLIC_COMMENT:
                    return ProvocationResult(
                        score=0.0,
                        blocked=False,
                        matched_tags=(),
                        source="rules",
                    )

            checked_threshold = _validate_threshold(threshold)
            segments = _extract_text_segments(texts)
            rules = self._load_active_rules()
            if not rules:
                return _FAIL_CLOSED_ERROR_RESULT

            normalized_pairs = [_normalize_for_match(seg) for seg in segments]
            non_empty_pairs = [pair for pair in normalized_pairs if pair[0]]
            if not non_empty_pairs:
                return ProvocationResult(
                    score=0.0,
                    blocked=False,
                    matched_tags=(),
                    source="rules",
                )

            total_weight = 0.0
            matched_tags: list[str] = []
            seen_tags: set[str] = set()

            for rule in rules:
                if any(
                    rule.matches(norm_text, compact_text)
                    for norm_text, compact_text in non_empty_pairs
                ):
                    total_weight += rule.weight
                    if rule.tag not in seen_tags:
                        seen_tags.add(rule.tag)
                        matched_tags.append(rule.tag)

            final_score = min(1.0, round(total_weight, 4))
            return ProvocationResult(
                score=final_score,
                blocked=bool(final_score >= checked_threshold),
                matched_tags=tuple(matched_tags),
                source="rules",
            )
        except Exception:
            return _FAIL_CLOSED_ERROR_RESULT


def evaluate_provocation(
    texts: str | Sequence[str | None],
    *,
    profile: ChannelProfile | None = None,
    threshold: float = DEFAULT_PROVOCATION_THRESHOLD,
    rules_path: Path | str | None = None,
) -> ProvocationResult:
    """无状态便捷评估入口（高频轮询路径建议持有 `ProvocationFilter` 实例以复用编译缓存）。"""
    return ProvocationFilter(rules_path=rules_path).evaluate(
        texts,
        profile=profile,
        threshold=threshold,
    )
