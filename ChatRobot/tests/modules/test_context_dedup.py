"""主回复四源上下文确定性减法与脱敏审计单测（0 DB、0 ONNX、0 LLM）。"""

from __future__ import annotations

import ast
import inspect
import unittest
from dataclasses import FrozenInstanceError, dataclass
from pathlib import Path
from typing import Any, cast

import tests  # noqa: F401
from core.context_dedup import (
    DEDUP_OVERLAP_THRESHOLD,
    DEDUP_SEMANTIC_THRESHOLD,
    DEDUP_SOURCE_PRIORITY,
    MIN_DEDUP_EFFECTIVE_TOKENS,
    REASON_EXACT_HASH,
    REASON_SEMANTIC_SIMILARITY,
    REASON_TOKEN_OVERLAP,
    SOURCE_DEEP_MEMORIES,
    SOURCE_RECENT_MESSAGES,
    SOURCE_SELF_KNOWLEDGE_NOTES,
    SOURCE_TIMELINE_EVENTS,
    DroppedContextItem,
    compute_normalized_dedup_hash,
    compute_token_overlap_ratio,
    deduplicate_context,
    extract_effective_dedup_tokens,
)

DEDUP_MODULE_PATH = Path(__file__).resolve().parents[2] / "src" / "core" / "context_dedup.py"


@dataclass(frozen=True)
class _StubMsg:
    id: int
    content: str


@dataclass(frozen=True)
class _StubDeepMem:
    id: int
    content: str


@dataclass(frozen=True)
class _StubTimeline:
    id: int
    first_person_summary: str


class TestContextDedupPurityAndContract(unittest.TestCase):
    def test_module_has_zero_db_onnx_llm_or_clock_imports(self) -> None:
        tree = ast.parse(
            DEDUP_MODULE_PATH.read_text(encoding="utf-8"),
            filename=str(DEDUP_MODULE_PATH),
        )
        forbidden = (
            "sqlite3",
            "onnxruntime",
            "time",
            "datetime",
            "core.brain",
            "core.llm",
            "core.memory.store",
            "core.memory.database",
            "adapters",
            "integrations",
            "tools",
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    for bad in forbidden:
                        self.assertFalse(
                            alias.name == bad or alias.name.startswith(f"{bad}."),
                            f"context_dedup.py 不允许导入 {alias.name}",
                        )
            elif isinstance(node, ast.ImportFrom) and node.module:
                for bad in forbidden:
                    self.assertFalse(
                        node.module == bad or node.module.startswith(f"{bad}."),
                        f"context_dedup.py 不允许从 {node.module} 导入",
                    )

    def test_four_source_priority_strictly_excludes_summaries(self) -> None:
        self.assertEqual(DEDUP_OVERLAP_THRESHOLD, 0.72)
        self.assertEqual(DEDUP_SEMANTIC_THRESHOLD, 0.86)
        self.assertEqual(REASON_SEMANTIC_SIMILARITY, "semantic_similarity")
        self.assertEqual(MIN_DEDUP_EFFECTIVE_TOKENS, 3)
        self.assertEqual(
            DEDUP_SOURCE_PRIORITY,
            (
                SOURCE_RECENT_MESSAGES,
                SOURCE_DEEP_MEMORIES,
                SOURCE_TIMELINE_EVENTS,
                SOURCE_SELF_KNOWLEDGE_NOTES,
            ),
        )
        self.assertNotIn("summaries", DEDUP_SOURCE_PRIORITY)
        params = inspect.signature(deduplicate_context).parameters
        self.assertNotIn("summaries", params)
        self.assertEqual(
            set(params.keys()),
            {
                "recent_messages",
                "deep_memories",
                "timeline_events",
                "self_knowledge_lines",
                "overlap_threshold",
                "semantic_vectors",
                "semantic_threshold",
            },
        )

    def test_invalid_overlap_and_semantic_thresholds_rejected(self) -> None:
        for bad in (0.0, -0.1, 1.01, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                deduplicate_context(overlap_threshold=bad)
            with self.assertRaises(ValueError):
                deduplicate_context(semantic_threshold=bad)
        with self.assertRaises(TypeError):
            deduplicate_context(overlap_threshold=cast(Any, True))
        with self.assertRaises(TypeError):
            deduplicate_context(semantic_threshold=cast(Any, True))
        with self.assertRaises(TypeError):
            deduplicate_context(semantic_vectors=cast(Any, [1.0, 2.0]))


class TestContextDedupBehavior(unittest.TestCase):
    def test_recent_messages_never_dropped_and_priority_order_enforced(self) -> None:
        msg1 = _StubMsg(id=1, content="我晚上喜欢喝热红茶配柠檬")
        msg2 = _StubMsg(id=2, content="我晚上喜欢喝热红茶配柠檬")

        mem_dup_recent = _StubDeepMem(id=10, content="我晚上喜欢喝热红茶配柠檬！")
        mem_unique = _StubDeepMem(id=11, content="周末喜欢研究星际公民飞船涂装")

        tl_dup_mem = _StubTimeline(id=20, first_person_summary="周末喜欢研究星际公民飞船涂装")
        tl_unique = _StubTimeline(id=21, first_person_summary="上午整理了手工咖啡冲煮笔记")

        sk_dup_tl = "- [自述] 上午整理了手工咖啡冲煮笔记"
        sk_unique = "- [自述] 偏好低饱和度复古手绘风格"
        sk_dup_self = "- [自述] 偏好低饱和度复古手绘风格！"

        result = deduplicate_context(
            recent_messages=(msg1, msg2),
            deep_memories=(mem_dup_recent, mem_unique),
            timeline_events=(tl_dup_mem, tl_unique),
            self_knowledge_lines=(sk_dup_tl, sk_unique, sk_dup_self),
        )

        # Priority 1: recent_messages 完整保留，永不裁剪
        self.assertEqual(result.recent_messages, (msg1, msg2))
        # Priority 2: 仅丢弃与 recent_messages 重复的 mem_dup_recent
        self.assertEqual(result.deep_memories, (mem_unique,))
        # Priority 3: 仅丢弃与 deep_memories 重复的 tl_dup_mem
        self.assertEqual(result.timeline_events, (tl_unique,))
        # Priority 4: 丢弃与 timeline_events 及同源前项重复的行
        self.assertEqual(result.self_knowledge_lines, (sk_unique,))

        self.assertEqual(len(result.dropped_items), 4)
        self.assertEqual(
            [(d.source, d.reason, d.kept_by_source) for d in result.dropped_items],
            [
                (SOURCE_DEEP_MEMORIES, REASON_EXACT_HASH, SOURCE_RECENT_MESSAGES),
                (SOURCE_TIMELINE_EVENTS, REASON_EXACT_HASH, SOURCE_DEEP_MEMORIES),
                (SOURCE_SELF_KNOWLEDGE_NOTES, REASON_EXACT_HASH, SOURCE_TIMELINE_EVENTS),
                (SOURCE_SELF_KNOWLEDGE_NOTES, REASON_EXACT_HASH, SOURCE_SELF_KNOWLEDGE_NOTES),
            ],
        )

    def test_token_overlap_dedup_for_cjk_and_alnum_and_keeps_novel_items(self) -> None:
        recent = (
            _StubMsg(
                id=1,
                content="今天在群里跟大家详细聊了星际公民飞船涂装配色方案和光影细节",
            ),
            _StubMsg(
                id=2,
                content="we finished deploying python mypy ruff offline checks in pipeline",
            ),
        )
        # 被 recent 高比例覆盖（>= 0.72）的 CJK 与 alnum 条目应被剔除
        deep_redundant_cjk = _StubDeepMem(id=101, content="聊了星际公民飞船涂装配色方案")
        deep_redundant_alnum = _StubDeepMem(id=102, content="python mypy ruff offline checks")
        # 含大量新增信息的条目（重叠 < 0.72）必须保留
        deep_novel = _StubDeepMem(
            id=103,
            content="星际公民外还喜欢周末骑行环湖并在山顶拍胶片星空照片",
        )

        result = deduplicate_context(
            recent_messages=recent,
            deep_memories=(deep_redundant_cjk, deep_redundant_alnum, deep_novel),
        )

        self.assertEqual(result.deep_memories, (deep_novel,))
        self.assertEqual(len(result.dropped_items), 2)
        self.assertTrue(all(d.reason == REASON_TOKEN_OVERLAP for d in result.dropped_items))
        self.assertTrue(
            all(d.kept_by_source == SOURCE_RECENT_MESSAGES for d in result.dropped_items)
        )

    def test_short_or_stopword_strings_never_falsely_dropped_by_overlap(self) -> None:
        # 停用词为主或有效词元 < 3 的短句绝不触发 token_overlap 误删
        self.assertLess(len(extract_effective_dedup_tokens("我也是这样觉得的")), 3)
        self.assertLess(len(extract_effective_dedup_tokens("喝红茶")), 3)
        self.assertEqual(
            compute_token_overlap_ratio(
                extract_effective_dedup_tokens("喝红茶"),
                extract_effective_dedup_tokens("平时喝红茶呀"),
            ),
            0.0,
        )

        result = deduplicate_context(
            recent_messages=("我也是这样觉得的", "好的呀", "喝红茶"),
            deep_memories=("我也是这样知道的", "好的呢", "喝红茶呀"),
            timeline_events=("其实这个事情可以再看看",),
            self_knowledge_lines=("【自我知识库】", "红茶香"),
        )
        self.assertEqual(len(result.deep_memories), 3)
        self.assertEqual(len(result.timeline_events), 1)
        self.assertEqual(len(result.self_knowledge_lines), 2)
        self.assertEqual(result.dropped_items, ())

    def test_normalized_hash_and_redacted_audit_contain_zero_sensitive_text(self) -> None:
        self.assertEqual(
            compute_normalized_dedup_hash("- [隐私] 喜欢喝热红茶！"),
            compute_normalized_dedup_hash("喜欢喝热红茶"),
        )
        self.assertEqual(compute_normalized_dedup_hash("   ...   "), "")

        canary_secret = "绝密私聊暗号_CANARY_998877"
        canary_nick = "测试昵称_NICK_ALPHA"
        canary_uid = "qq:user:55443322"
        sensitive_line = f"{canary_nick}({canary_uid}) 提到 {canary_secret}"

        result = deduplicate_context(
            recent_messages=(sensitive_line,),
            deep_memories=(_StubDeepMem(id=42, content=sensitive_line),),
            self_knowledge_lines=(f"- {sensitive_line}",),
        )

        self.assertEqual(len(result.dropped_items), 2)
        self.assertEqual(result.dropped_items[0].item_key, "id:42")
        self.assertTrue(result.dropped_items[1].item_key.startswith("idx:0:sha:"))

        # 严格脱敏：DroppedContextItem 与 summary 绝不含原文、昵称或用户 ID
        serialized = repr(result.dropped_items) + repr(result.to_redacted_summary())
        for canary in (canary_secret, canary_nick, canary_uid):
            self.assertNotIn(canary, serialized)

        summary = result.to_redacted_summary()
        self.assertEqual(
            summary,
            {
                "kept_counts": {
                    SOURCE_RECENT_MESSAGES: 1,
                    SOURCE_DEEP_MEMORIES: 0,
                    SOURCE_TIMELINE_EVENTS: 0,
                    SOURCE_SELF_KNOWLEDGE_NOTES: 0,
                },
                "dropped_count": 2,
                "dropped_reasons": {REASON_EXACT_HASH: 2},
            },
        )

        # 不可变性校验
        with self.assertRaises(FrozenInstanceError):
            cast(Any, result).dropped_items = ()
        with self.assertRaises(FrozenInstanceError):
            cast(Any, result.dropped_items[0]).reason = "tampered"
        self.assertIsInstance(result.dropped_items[0], DroppedContextItem)

    def test_semantic_similarity_dedup_priority_and_recent_protection(self) -> None:
        recent_a = _StubMsg(id=1, content="夜里总是睡不着")
        recent_b = _StubMsg(id=2, content="通宵失眠很精神")
        deep_paraphrase = _StubDeepMem(id=10, content="经常半夜清醒难入眠")
        deep_novel = _StubDeepMem(id=11, content="打算去露营看银河")
        tl_paraphrase_deep = _StubTimeline(id=20, first_person_summary="计划野外扎营拍星河")
        tl_novel = _StubTimeline(id=21, first_person_summary="刚修好老式胶片相机")
        sk_paraphrase_tl = "- [自述] 最近把复古胶卷机调好了"
        sk_novel = "- [自述] 偏爱清淡手冲绿茶"

        vectors = {
            compute_normalized_dedup_hash(recent_a.content): (1.0, 0.0, 0.0),
            compute_normalized_dedup_hash(recent_b.content): (0.99, 0.14, 0.0),
            compute_normalized_dedup_hash(deep_paraphrase.content): (0.98, 0.19, 0.0),
            compute_normalized_dedup_hash(deep_novel.content): (0.0, 1.0, 0.0),
            compute_normalized_dedup_hash(tl_paraphrase_deep.first_person_summary): (
                0.0,
                0.96,
                0.28,
            ),
            compute_normalized_dedup_hash(tl_novel.first_person_summary): (0.0, 0.0, 1.0),
            compute_normalized_dedup_hash(sk_paraphrase_tl): (0.0, 0.15, 0.988),
            compute_normalized_dedup_hash(sk_novel): (0.5, 0.5, 0.707),
        }

        # 无向量时回退 v0.7.3 纯规则，词面无重叠则全部保留
        baseline = deduplicate_context(
            recent_messages=(recent_a, recent_b),
            deep_memories=(deep_paraphrase, deep_novel),
            timeline_events=(tl_paraphrase_deep, tl_novel),
            self_knowledge_lines=(sk_paraphrase_tl, sk_novel),
            semantic_vectors=None,
        )
        self.assertEqual(baseline.dropped_items, ())
        self.assertEqual(len(baseline.deep_memories), 2)
        self.assertEqual(len(baseline.timeline_events), 2)
        self.assertEqual(len(baseline.self_knowledge_lines), 2)

        # 提供语义向量后，按四源优先级裁剪近义条目，但 recent_messages 永不裁剪
        result = deduplicate_context(
            recent_messages=(recent_a, recent_b),
            deep_memories=(deep_paraphrase, deep_novel),
            timeline_events=(tl_paraphrase_deep, tl_novel),
            self_knowledge_lines=(sk_paraphrase_tl, sk_novel),
            semantic_vectors=vectors,
        )
        self.assertEqual(result.recent_messages, (recent_a, recent_b))
        self.assertEqual(result.deep_memories, (deep_novel,))
        self.assertEqual(result.timeline_events, (tl_novel,))
        self.assertEqual(result.self_knowledge_lines, (sk_novel,))
        self.assertEqual(
            [(d.source, d.reason, d.kept_by_source) for d in result.dropped_items],
            [
                (SOURCE_DEEP_MEMORIES, REASON_SEMANTIC_SIMILARITY, SOURCE_RECENT_MESSAGES),
                (SOURCE_TIMELINE_EVENTS, REASON_SEMANTIC_SIMILARITY, SOURCE_DEEP_MEMORIES),
                (SOURCE_SELF_KNOWLEDGE_NOTES, REASON_SEMANTIC_SIMILARITY, SOURCE_TIMELINE_EVENTS),
            ],
        )
        self.assertEqual(
            result.to_redacted_summary()["dropped_reasons"],
            {REASON_SEMANTIC_SIMILARITY: 3},
        )

    def test_match_precedence_and_invalid_or_mismatched_vectors_fallback(self) -> None:
        recent_exact = _StubMsg(id=1, content="周末整理了星际公民飞船涂装配色方案")
        deep_exact = _StubDeepMem(id=10, content="周末整理了星际公民飞船涂装配色方案！")
        deep_overlap = _StubDeepMem(id=11, content="整理了星际公民飞船涂装配色方案")
        deep_bad_vec = _StubDeepMem(id=12, content="完全不同的零向量测试文本")
        deep_dim_mismatch = _StubDeepMem(id=13, content="维度不匹配的安全回退条目")
        deep_nan_vec = _StubDeepMem(id=14, content="含非有限数的安全回退条目")
        deep_missing_vec = _StubDeepMem(id=15, content="缺失向量的条目正常保留")

        vectors: dict[str, Any] = {
            compute_normalized_dedup_hash(recent_exact.content): [1.0, 0.0],
            compute_normalized_dedup_hash(deep_exact.content): [1.0, 0.0],
            compute_normalized_dedup_hash(deep_overlap.content): [1.0, 0.0],
            compute_normalized_dedup_hash(deep_bad_vec.content): [0.0, 0.0],
            compute_normalized_dedup_hash(deep_dim_mismatch.content): [1.0, 0.0, 0.0],
            compute_normalized_dedup_hash(deep_nan_vec.content): [float("nan"), 1.0],
        }

        result = deduplicate_context(
            recent_messages=(recent_exact,),
            deep_memories=(
                deep_exact,
                deep_overlap,
                deep_bad_vec,
                deep_dim_mismatch,
                deep_nan_vec,
                deep_missing_vec,
            ),
            semantic_vectors=vectors,
        )
        # exact_hash 与 token_overlap 严格先于 semantic_similarity 命中
        self.assertEqual(
            [(d.item_key, d.reason, d.kept_by_source) for d in result.dropped_items],
            [
                ("id:10", REASON_EXACT_HASH, SOURCE_RECENT_MESSAGES),
                ("id:11", REASON_TOKEN_OVERLAP, SOURCE_RECENT_MESSAGES),
            ],
        )
        # 零向量、维度不匹配、NaN 向量与缺向量均安全保留且不抛异常
        self.assertEqual(
            result.deep_memories,
            (deep_bad_vec, deep_dim_mismatch, deep_nan_vec, deep_missing_vec),
        )


if __name__ == "__main__":
    unittest.main()
