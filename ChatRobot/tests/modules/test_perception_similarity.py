"""100% offline unit tests for pure numpy similarity math, lexical fallback, and LocalTextMatcher."""

from __future__ import annotations

import math
import unittest
from collections.abc import Sequence
from typing import Any

import numpy as np

from core.perception.similarity import (
    LocalTextMatcher,
    cosine_similarity,
    extract_lexical_tokens,
    find_cross_source_pairs,
    l2_normalize,
    lexical_overlap_similarity,
    match_prototypes,
    match_text_candidates,
    match_text_prototypes,
    top_k_similar,
)


class TestVectorMath(unittest.TestCase):
    def test_l2_normalize_valid_and_invalid_inputs(self) -> None:
        unit = l2_normalize([3.0, 4.0])
        self.assertIsNotNone(unit)
        assert unit is not None
        self.assertIsInstance(unit, tuple)
        self.assertAlmostEqual(unit[0], 0.6, places=6)
        self.assertAlmostEqual(unit[1], 0.8, places=6)
        self.assertAlmostEqual(math.hypot(*unit), 1.0, places=6)

        arr_unit = l2_normalize(np.array([0.0, 5.0, 0.0], dtype=np.float32))
        self.assertEqual(arr_unit, (0.0, 1.0, 0.0))

        self.assertIsNone(l2_normalize([]))
        self.assertIsNone(l2_normalize([0.0, 0.0, 0.0]))
        self.assertIsNone(l2_normalize([float("nan"), 1.0]))
        self.assertIsNone(l2_normalize([float("inf"), 1.0]))
        self.assertIsNone(l2_normalize([float("-inf"), 1.0]))
        self.assertIsNone(l2_normalize(np.array([[1.0, 0.0]])))

    def test_cosine_similarity_edges(self) -> None:
        self.assertAlmostEqual(cosine_similarity([2.0, 0.0], [5.0, 0.0]), 1.0, places=6)
        self.assertAlmostEqual(cosine_similarity([1.0, 0.0], [0.0, 1.0]), 0.0, places=6)
        self.assertAlmostEqual(cosine_similarity([1.0, 0.0], [-3.0, 0.0]), -1.0, places=6)

        # Mismatched dims / empty / zero / non-finite -> 0.0 safely
        self.assertEqual(cosine_similarity([1.0, 0.0], [1.0, 0.0, 0.0]), 0.0)
        self.assertEqual(cosine_similarity([], []), 0.0)
        self.assertEqual(cosine_similarity([0.0, 0.0], [1.0, 0.0]), 0.0)
        self.assertEqual(cosine_similarity([float("nan"), 1.0], [1.0, 1.0]), 0.0)

    def test_top_k_similar_deterministic_tie_break_and_filtering(self) -> None:
        query = [1.0, 0.0]
        candidates = [
            ("first_tie", [0.8, 0.6]),
            ("best", [2.0, 0.0]),
            ("second_tie", [0.8, -0.6]),
            ("wrong_dim", [1.0, 0.0, 0.0]),
            ("zero_vec", [0.0, 0.0]),
            ("below_min", [0.1, 0.99]),
        ]
        hits = top_k_similar(query, candidates, top_k=3, min_score=0.5)
        self.assertEqual([h.item for h in hits], ["best", "first_tie", "second_tie"])
        self.assertEqual([h.index for h in hits], [1, 0, 2])
        self.assertAlmostEqual(hits[0].score, 1.0, places=6)
        self.assertAlmostEqual(hits[1].score, 0.8, places=6)

        # Invalid/dim-mismatch candidates must not match even if min_score <= 0.0
        hits_neg = top_k_similar(
            query, [("bad", [1.0, 0.0, 0.0]), ("zero", [0.0, 0.0])], top_k=5, min_score=-1.0
        )
        self.assertEqual(hits_neg, ())
        self.assertEqual(top_k_similar(query, candidates, top_k=0), ())
        self.assertEqual(top_k_similar([0.0, 0.0], candidates, top_k=3), ())

    def test_match_prototypes_takes_max_per_label_with_stable_order(self) -> None:
        query = [1.0, 0.0]
        prototypes = {
            "joy": [[0.0, 1.0], [0.9, 0.43588989]],
            "calm": [[0.9, -0.43588989]],
            "anger": [[-1.0, 0.0]],
        }
        matches = match_prototypes(query, prototypes, min_score=0.5)
        self.assertEqual([m.label for m in matches], ["joy", "calm"])
        self.assertEqual(matches[0].matched_index, 1)
        self.assertEqual(matches[0].match_mode, "vector")
        self.assertEqual(matches[1].matched_index, 0)


class TestLexicalAndHybridMatching(unittest.TestCase):
    def test_extract_lexical_tokens_and_overlap_modes(self) -> None:
        self.assertEqual(extract_lexical_tokens(""), frozenset())
        self.assertEqual(extract_lexical_tokens("！！！...   "), frozenset())

        tokens = extract_lexical_tokens("星际公民 量子跃迁 报错 Error 30000!")
        self.assertIn("星际", tokens)
        self.assertIn("量子", tokens)
        self.assertIn("error", tokens)
        self.assertIn("30000", tokens)

        self.assertEqual(lexical_overlap_similarity("", "星际公民"), 0.0)
        jaccard = lexical_overlap_similarity(
            "星际公民量子跃迁", "星际公民量子跃迁攻略手册", mode="jaccard"
        )
        containment = lexical_overlap_similarity(
            "星际公民量子跃迁",
            "星际公民量子跃迁攻略手册",
            mode="containment",
        )
        self.assertGreater(containment, jaccard)
        self.assertAlmostEqual(containment, 1.0, places=6)
        self.assertGreaterEqual(jaccard, 0.0)
        self.assertLessEqual(jaccard, 1.0)

        with self.assertRaises(ValueError):
            lexical_overlap_similarity("a", "b", mode="invalid")  # type: ignore[arg-type]

    def test_match_text_candidates_vector_and_lexical_fallback(self) -> None:
        candidates = [
            ("doc_a", "星际公民贸易路线与货船配装"),
            ("doc_b", "晚饭想吃红烧肉和青菜"),
            ("doc_c", "量子引擎跃迁冷却时间计算"),
        ]

        # Vector mode when complete same-dim vectors provided
        vec_hits = match_text_candidates(
            "毫无字面重合的语义查询",
            candidates,
            query_vec=[1.0, 0.0],
            candidate_vecs=[[0.2, 0.98], [0.95, 0.31], [0.7, 0.71]],
            top_k=2,
            min_vector_score=0.65,
        )
        self.assertEqual([h.item for h in vec_hits], ["doc_b", "doc_c"])
        self.assertTrue(all(h.match_mode == "vector" for h in vec_hits))

        # Lexical fallback when vectors absent
        lex_hits = match_text_candidates(
            "星际公民贸易货船",
            candidates,
            top_k=2,
            min_lexical_score=0.20,
        )
        self.assertEqual([h.item for h in lex_hits], ["doc_a"])
        self.assertEqual(lex_hits[0].match_mode, "lexical")

        # Lexical fallback when candidate_vecs has mismatched dimension
        fallback_hits = match_text_candidates(
            "量子引擎跃迁冷却",
            candidates,
            query_vec=[1.0, 0.0],
            candidate_vecs=[[1.0, 0.0], [1.0, 0.0, 0.0], [1.0, 0.0]],
            min_lexical_score=0.20,
        )
        self.assertEqual([h.item for h in fallback_hits], ["doc_c"])
        self.assertEqual(fallback_hits[0].match_mode, "lexical")

    def test_match_text_prototypes_vector_and_lexical_fallback(self) -> None:
        prototypes = {
            "happy": ["太开心了哈哈", "心情特别舒畅"],
            "anxious": ["心里好紧张焦虑", "有点担心出问题"],
        }

        vec_res = match_text_prototypes(
            "completely different wording",
            prototypes,
            query_vec=[0.0, 1.0],
            prototype_vecs={
                "happy": [[1.0, 0.0], [0.9, 0.1]],
                "anxious": [[0.1, 0.99], [0.0, 1.0]],
            },
            min_vector_score=0.6,
        )
        self.assertEqual(len(vec_res), 1)
        self.assertEqual(vec_res[0].label, "anxious")
        self.assertEqual(vec_res[0].matched_index, 1)
        self.assertEqual(vec_res[0].match_mode, "vector")

        lex_res = match_text_prototypes(
            "今天心情舒畅开心",
            prototypes,
            min_lexical_score=0.15,
            lexical_mode="containment",
        )
        self.assertTrue(lex_res)
        self.assertEqual(lex_res[0].label, "happy")
        self.assertEqual(lex_res[0].match_mode, "lexical")

    def test_find_cross_source_pairs_vector_and_lexical_fallback(self) -> None:
        left = [("L0", "星际公民货船配装"), ("L1", "报错代码30000断线")]
        right = [("R0", "断线报错代码30000排查"), ("R1", "今天吃拉面")]

        vec_pairs = find_cross_source_pairs(
            left,
            right,
            left_vecs=[[1.0, 0.0], [0.0, 1.0]],
            right_vecs=[[0.0, 1.0], [0.9, 0.43588989]],
            max_pairs=2,
            min_vector_score=0.62,
        )
        self.assertEqual([(p.left, p.right) for p in vec_pairs], [("L1", "R0"), ("L0", "R1")])
        self.assertTrue(all(p.match_mode == "vector" for p in vec_pairs))

        lex_pairs = find_cross_source_pairs(
            left,
            right,
            max_pairs=2,
            min_lexical_score=0.20,
        )
        self.assertEqual([(p.left, p.right) for p in lex_pairs], [("L1", "R0")])
        self.assertEqual(lex_pairs[0].match_mode, "lexical")


class TestLocalTextMatcher(unittest.IsolatedAsyncioTestCase):
    async def test_matcher_uses_vector_mode_when_embedder_succeeds(self) -> None:
        seen_calls: list[tuple[list[str], bool]] = []
        vec_table = {
            "query": [1.0, 0.0],
            "doc1": [0.98, 0.2],
            "doc2": [0.0, 1.0],
            "proto_a": [1.0, 0.0],
            "proto_b": [0.0, 1.0],
            "left_1": [0.0, 1.0],
            "right_1": [0.0, 1.0],
        }

        async def _fake_embed(texts: Sequence[str], is_query: bool) -> list[tuple[float, ...]]:
            seen_calls.append((list(texts), is_query))
            return [tuple(vec_table[t]) for t in texts]

        matcher = LocalTextMatcher(embed_fn=_fake_embed)
        self.assertTrue(matcher.has_embedder)

        cand_hits = await matcher.match_candidates(
            "query",
            [("c1", "doc1"), ("c2", "doc2")],
            min_vector_score=0.65,
        )
        self.assertEqual([h.item for h in cand_hits], ["c1"])
        self.assertEqual(cand_hits[0].match_mode, "vector")
        # Query encoded with is_query=True, candidates with is_query=False
        self.assertEqual(seen_calls[0], (["query"], True))
        self.assertEqual(seen_calls[1], (["doc1", "doc2"], False))

        proto_hits = await matcher.match_prototypes(
            "query",
            {"label_a": ["proto_a"], "label_b": ["proto_b"]},
            min_vector_score=0.60,
        )
        self.assertEqual([p.label for p in proto_hits], ["label_a"])
        self.assertEqual(proto_hits[0].match_mode, "vector")

        cross_hits = await matcher.match_cross_source(
            [("L", "left_1")],
            [("R", "right_1")],
            min_vector_score=0.62,
        )
        self.assertEqual(len(cross_hits), 1)
        self.assertEqual(cross_hits[0].match_mode, "vector")

    async def test_matcher_falls_back_silently_when_embedder_missing_none_or_raises(self) -> None:
        # 1) embed_fn=None
        no_emb = LocalTextMatcher(embed_fn=None)
        self.assertFalse(no_emb.has_embedder)
        self.assertIsNone(await no_emb.encode_texts(["hello"]))
        hits = await no_emb.match_candidates(
            "星际公民量子跃迁",
            [("a", "星际公民量子跃迁指南"), ("b", "无关内容")],
            min_lexical_score=0.20,
        )
        self.assertEqual([h.item for h in hits], ["a"])
        self.assertEqual(hits[0].match_mode, "lexical")

        # 2) embed_fn raises RuntimeError -> silently falls back to lexical
        async def _raising_embed(_texts: Sequence[str], _is_query: bool) -> None:
            raise RuntimeError("onnx unavailable")

        failing = LocalTextMatcher(embed_fn=_raising_embed)
        self.assertIsNone(await failing.encode_texts(["abc"]))
        proto_hits = await failing.match_prototypes(
            "报错30000断线",
            {"network": ["断线报错30000解决"], "food": ["红烧肉"]},
            min_lexical_score=0.15,
            lexical_mode="containment",
        )
        self.assertEqual([p.label for p in proto_hits], ["network"])
        self.assertEqual(proto_hits[0].match_mode, "lexical")

        # 3) embed_fn returns NaN / mismatched count -> silently falls back to lexical
        async def _bad_vec_embed(_texts: Sequence[str], _is_query: bool) -> list[tuple[float, ...]]:
            return [(float("nan"), 1.0)]

        malformed = LocalTextMatcher(embed_fn=_bad_vec_embed)
        self.assertIsNone(await malformed.encode_texts(["x"]))
        cross = await malformed.match_cross_source(
            [("L", "星际公民量子引擎")],
            [("R", "星际公民量子引擎参数")],
            min_lexical_score=0.20,
        )
        self.assertEqual(len(cross), 1)
        self.assertEqual(cross[0].match_mode, "lexical")

    async def test_encode_texts_swallows_non_sequence_or_raising_return(self) -> None:
        async def _non_sequence(_texts: Sequence[str], _is_query: bool) -> Any:
            return 12345  # len(raw) would raise TypeError

        class _BoomSequence:
            def __len__(self) -> int:
                return 1

            def __iter__(self) -> Any:
                raise RuntimeError("boom during iteration")

        async def _raising_iter(_texts: Sequence[str], _is_query: bool) -> Any:
            return _BoomSequence()

        self.assertIsNone(await LocalTextMatcher(_non_sequence).encode_texts(["hello"]))
        self.assertIsNone(await LocalTextMatcher(_raising_iter).encode_texts(["hello"]))


if __name__ == "__main__":
    unittest.main()
