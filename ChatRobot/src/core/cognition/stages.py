"""四段认知管线单向阶段协议与执行期二次公域门禁（Gate 2）。

职责与边界：
- 定义严格单向的四段结构协议：`PerceptionStage` → `CognitionStage` →
  `ExpressionStage` → `ExecutionStage`，后段只消费前段不可变 DTO；
- 提供执行期二次公域硬门禁 `guard_expression_plan_for_execution`：即使上游调用方绕过
  `ExpressionPlanner` 直接构造携带 `affect_cue` / `inner_thought_hint` 的 `ExpressionPlan`，
  在进入模型调用前也会依据权威 `SessionScope` / `ChannelProfile` / `is_owner_dm` 强制剥离
  或拒绝，并返回结构化脱敏告警结果（绝不在日志或异常中泄露私域原文）。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from core.cognition.expression import (
    AFFECT_CUE_PREFIX,
    PUBLIC_CHANNEL_GUIDANCE_HINT,
    THINKING_LEVEL_RANKS,
    CognitionSnapshot,
    ExpressionPlan,
)
from core.cognition.perception import PerceptionFrame
from core.protocol import ChannelProfile, InteractionMode, MemoryReadScope, SessionScope

if TYPE_CHECKING:
    from core.persona.affect_flavors import AffectExpressionBundle


class PublicChannelExpressionViolationError(ValueError):
    """执行期二次公域门禁在严格拒绝模式下抛出的脱敏契约异常。"""

    def __init__(
        self,
        *,
        reason: str,
        stripped_fields: tuple[str, ...],
        is_public_channel: bool,
    ) -> None:
        self.reason = reason
        self.stripped_fields = stripped_fields
        self.is_public_channel = is_public_channel
        fields_text = ",".join(stripped_fields)
        super().__init__(
            f"cognition.gate2 rejected expression plan (fields={fields_text}, reason={reason})"
        )


@dataclass(frozen=True)
class ExecutionGuardResult:
    """执行期二次公域门禁校验结果（含脱敏结构化违规指示）。"""

    plan: ExpressionPlan
    violated: bool = False
    stripped_fields: tuple[str, ...] = ()
    reason: str = ""
    is_public_channel: bool = False

    def format_sanitized_warning(self, *, session_id: str = "") -> str:
        """生成仅含字段名与原因码的脱敏告警文本，严禁包含任何私域提示正文。"""
        if not self.violated:
            return ""
        sid_part = f" session={session_id}" if session_id else ""
        fields_part = ",".join(self.stripped_fields)
        return (
            f"[cognition.gate2]{sid_part} stripped private expression fields "
            f"({fields_part}) reason={self.reason}"
        )


def _ensure_public_guidance(guidance: str) -> str:
    base = str(guidance or "")
    if PUBLIC_CHANNEL_GUIDANCE_HINT in base:
        return base
    return f"{base}\n{PUBLIC_CHANNEL_GUIDANCE_HINT}" if base else PUBLIC_CHANNEL_GUIDANCE_HINT


def _strip_affect_lines_from_tail(tail: str) -> tuple[str, bool]:
    raw = str(tail or "")
    if AFFECT_CUE_PREFIX not in raw:
        return raw, False
    kept = [line for line in raw.splitlines() if not line.strip().startswith(AFFECT_CUE_PREFIX)]
    cleaned = "\n".join(kept)
    return cleaned, cleaned != raw


def guard_expression_plan_for_execution(
    plan: ExpressionPlan,
    *,
    scope: SessionScope,
    channel_profile: ChannelProfile | None = None,
    is_owner_dm: bool = False,
    strict_reject: bool = False,
    base_thinking_level: str = "",
) -> ExecutionGuardResult:
    """第二道公域门禁（执行期）：对照权威 `SessionScope` 与 `ChannelProfile` 复核并净化 `ExpressionPlan`。

    - 判定 `is_public` 为 `scope.is_public_channel` 或 `channel_profile.memory_read_scope == PUBLIC_READONLY`
      或 `channel_profile.interaction_mode in {PUBLIC_COMMENT, PASSIVE_CONSUME}`；
    - 仅当 `is_owner_dm and scope.is_private and not is_public` 时允许保留私域情绪、弹性篇幅、
      拆泡节奏与表情包偏置字段；
    - 公域下若 `plan.thinking_level` 被违规抬升至高于 `base_thinking_level`（或缺少合法基准档却携带非空覆盖），
      强制回退至 `base_thinking_level` 并记录脱敏违规字段名与原因码；
    - 若绕过 `ExpressionPlanner` 传入非法私域/思考字段（或在公域传入表情包列表）：
      - `strict_reject=True` 时直接抛出脱敏异常 `PublicChannelExpressionViolationError`；
      - 默认剥离违规字段，返回净化后的 `ExpressionPlan` 与 `violated=True` 的结构化告警结果。
    """
    is_public = bool(
        scope.is_public_channel
        or (
            channel_profile is not None
            and (
                channel_profile.memory_read_scope is MemoryReadScope.PUBLIC_READONLY
                or channel_profile.interaction_mode
                in {InteractionMode.PUBLIC_COMMENT, InteractionMode.PASSIVE_CONSUME}
            )
        )
    )
    effective_owner_dm = bool(is_owner_dm and scope.is_private and not is_public)

    has_affect_cue = bool((plan.affect_cue or "").strip())
    has_inner_thought = plan.inner_thought_hint is not None and bool(
        str(plan.inner_thought_hint).strip()
    )
    has_affect_length_guidance = bool((plan.affect_length_guidance or "").strip())
    has_affect_max_output_tokens = int(plan.affect_max_output_tokens or 0) > 0
    has_bubble_delay_scale = abs(float(plan.bubble_delay_scale) - 1.0) > 1e-9
    has_affect_disables_split = bool(plan.affect_disables_split)
    has_sticker_bucket_bias = bool(plan.sticker_bucket_bias)
    cleaned_tail, has_tail_affect_line = (
        _strip_affect_lines_from_tail(plan.dynamic_tail_cue)
        if not effective_owner_dm
        else (plan.dynamic_tail_cue, False)
    )
    has_public_stickers = is_public and bool(plan.available_stickers)

    norm_plan_thinking = str(plan.thinking_level or "").strip().lower()
    norm_base_thinking = str(base_thinking_level or "").strip().lower()
    has_public_thinking_bump = False
    fallback_thinking = plan.thinking_level
    if is_public and norm_plan_thinking in THINKING_LEVEL_RANKS:
        if norm_base_thinking in THINKING_LEVEL_RANKS:
            if THINKING_LEVEL_RANKS[norm_plan_thinking] > THINKING_LEVEL_RANKS[norm_base_thinking]:
                has_public_thinking_bump = True
                fallback_thinking = norm_base_thinking
        else:
            has_public_thinking_bump = True
            fallback_thinking = ""

    stripped: list[str] = []
    reason = ""
    if not effective_owner_dm:
        if has_affect_cue:
            stripped.append("affect_cue")
        if has_inner_thought:
            stripped.append("inner_thought_hint")
        if has_affect_length_guidance:
            stripped.append("affect_length_guidance")
        if has_affect_max_output_tokens:
            stripped.append("affect_max_output_tokens")
        if has_bubble_delay_scale:
            stripped.append("bubble_delay_scale")
        if has_affect_disables_split:
            stripped.append("affect_disables_split")
        if has_sticker_bucket_bias:
            stripped.append("sticker_bucket_bias")
        if has_tail_affect_line:
            stripped.append("dynamic_tail_cue")
        if stripped:
            reason = "public_channel_private_cue" if is_public else "non_owner_dm_private_cue"
    if has_public_stickers:
        stripped.append("available_stickers")
        if not reason:
            reason = "public_channel_stickers"
    if has_public_thinking_bump:
        stripped.append("thinking_level")
        if not reason:
            reason = "public_channel_thinking_bump"

    if stripped:
        stripped_tuple = tuple(stripped)
        if strict_reject:
            raise PublicChannelExpressionViolationError(
                reason=reason,
                stripped_fields=stripped_tuple,
                is_public_channel=is_public,
            )
        sanitized_plan = replace(
            plan,
            dynamic_tail_cue=cleaned_tail if not effective_owner_dm else plan.dynamic_tail_cue,
            affect_cue="" if not effective_owner_dm else plan.affect_cue,
            inner_thought_hint=None if not effective_owner_dm else plan.inner_thought_hint,
            affect_length_guidance="" if not effective_owner_dm else plan.affect_length_guidance,
            affect_max_output_tokens=0 if not effective_owner_dm else plan.affect_max_output_tokens,
            bubble_delay_scale=1.0 if not effective_owner_dm else plan.bubble_delay_scale,
            affect_disables_split=False if not effective_owner_dm else plan.affect_disables_split,
            sticker_bucket_bias=() if not effective_owner_dm else plan.sticker_bucket_bias,
            thinking_level=fallback_thinking if has_public_thinking_bump else plan.thinking_level,
            available_stickers=() if is_public else plan.available_stickers,
            effective_skill_guidance=(
                _ensure_public_guidance(plan.effective_skill_guidance)
                if is_public
                else plan.effective_skill_guidance
            ),
            is_owner_dm=effective_owner_dm,
            is_public_channel=is_public,
        )
        return ExecutionGuardResult(
            plan=sanitized_plan,
            violated=True,
            stripped_fields=stripped_tuple,
            reason=reason,
            is_public_channel=is_public,
        )

    expected_guidance = (
        _ensure_public_guidance(plan.effective_skill_guidance)
        if is_public
        else plan.effective_skill_guidance
    )
    if (
        plan.is_public_channel != is_public
        or plan.is_owner_dm != effective_owner_dm
        or plan.effective_skill_guidance != expected_guidance
    ):
        normalized_plan = replace(
            plan,
            effective_skill_guidance=expected_guidance,
            is_owner_dm=effective_owner_dm,
            is_public_channel=is_public,
        )
        return ExecutionGuardResult(
            plan=normalized_plan,
            violated=False,
            stripped_fields=(),
            reason="",
            is_public_channel=is_public,
        )

    return ExecutionGuardResult(
        plan=plan,
        violated=False,
        stripped_fields=(),
        reason="",
        is_public_channel=is_public,
    )


@runtime_checkable
class PerceptionStage[TInput](Protocol):
    """阶段 ① 感知协议：从入站事件/连发上下文构建深层只读 `PerceptionFrame`。"""

    async def perceive(self, raw_input: TInput) -> PerceptionFrame: ...


@runtime_checkable
class CognitionStage(Protocol):
    """阶段 ② 认知演化协议：只消费不可变 `PerceptionFrame`，产出不可变 `CognitionSnapshot`。"""

    async def evolve(self, frame: PerceptionFrame) -> CognitionSnapshot: ...


@runtime_checkable
class ExpressionStage(Protocol):
    """阶段 ③ 表达规划协议：纯函数消费 `PerceptionFrame` 与 `CognitionSnapshot`，产出不可变 `ExpressionPlan`。"""

    def plan(
        self,
        frame: PerceptionFrame,
        cognition: CognitionSnapshot,
        *,
        slim_prompt: bool = False,
        rendered_base_tail: str = "",
        anti_repeat_hint: str = "",
        living_memory_tail: str = "",
        available_stickers: Sequence[str] = (),
        catchphrase_hint: str = "",
        reply_length_profile: str = "",
        affect_cue: str = "",
        inner_thought_hint: str | None = None,
        emotion_label: str = "",
        voice_style: str = "",
        avatar_motion: str = "",
        timing_hint: str = "",
        affect_bundle: AffectExpressionBundle | None = None,
        affect_length_guidance: str = "",
        affect_max_output_tokens: int | None = None,
        bubble_delay_scale: float | None = None,
        affect_disables_split: bool | None = None,
        sticker_bucket_bias: Sequence[tuple[str, float]] | None = None,
        base_thinking_level: str = "",
        enable_adaptive_thinking: bool = False,
        is_direct: bool | None = None,
        is_question_mode: bool | None = None,
    ) -> ExpressionPlan: ...


@runtime_checkable
class ExecutionStage[TResult](Protocol):
    """阶段 ④ 模型与执行协议：消费上游不可变交接对象，经 Gate 2 校验后执行模型调用与发送。"""

    async def execute(
        self,
        frame: PerceptionFrame,
        cognition: CognitionSnapshot,
        plan: ExpressionPlan,
    ) -> TResult: ...
