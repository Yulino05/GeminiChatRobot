"""纯规则活体记忆生产、来源监控、冲突检测与前瞻小纸条核销单测（0 DB、0 LLM）。"""

from __future__ import annotations

import ast
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, cast

import tests  # noqa: F401
from core.memory.memory_production import (
    MAX_CANDIDATE_CONTENT_CHARS,
    MAX_PROSPECTIVE_CONTENT_CHARS,
    MAX_PROSPECTIVE_TOPIC_HINT_CHARS,
    MAX_PROSPECTIVE_TTL_SECONDS,
    MIN_CANDIDATE_CONTENT_CHARS,
    MIN_PROSPECTIVE_TTL_SECONDS,
    REFLECTION_NOTE_TTL_SECONDS,
    SENSITIVE_CANDIDATE_CATEGORY,
    SOURCE_CONFIDENCE_CAPS,
    ActiveDeepMemoryRef,
    ActiveProspectiveNoteRef,
    CandidateConflictStatus,
    CandidateSourceKind,
    MemoryCandidateProposal,
    ProspectiveNoteProposal,
    ReflectionHookResult,
    can_source_drive_promotion,
    clamp_confidence_for_source,
    detect_candidate_conflicts,
    match_completed_prospective_notes,
    produce_from_private_message,
    produce_from_reflection_hook,
)

PRODUCTION_MODULE_PATH = (
    Path(__file__).resolve().parents[2] / "src" / "core" / "memory" / "memory_production.py"
)


class TestMemoryProductionPurityAndEnums(unittest.TestCase):
    def test_module_has_zero_db_llm_clock_or_platform_imports(self) -> None:
        tree = ast.parse(
            PRODUCTION_MODULE_PATH.read_text(encoding="utf-8"),
            filename=str(PRODUCTION_MODULE_PATH),
        )
        forbidden = (
            "sqlite3",
            "time",
            "datetime",
            "core.memory.living_memory_store",
            "core.memory.store",
            "core.memory.database",
            "core.brain",
            "core.llm",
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
                            f"memory_production.py 不允许导入 {alias.name}",
                        )
            elif isinstance(node, ast.ImportFrom) and node.module:
                for bad in forbidden:
                    self.assertFalse(
                        node.module == bad or node.module.startswith(f"{bad}."),
                        f"memory_production.py 不允许从 {node.module} 导入",
                    )

    def test_source_and_conflict_enums_and_caps_match_spec(self) -> None:
        self.assertEqual(CandidateSourceKind.USER_EXPLICIT, "user_explicit")
        self.assertEqual(CandidateSourceKind.INFERRED, "inferred")
        self.assertEqual(CandidateSourceKind.SUMMARY, "summary")
        self.assertEqual(CandidateSourceKind.EXTERNAL_MEDIA, "external_media")

        self.assertEqual(CandidateConflictStatus.NONE, "none")
        self.assertEqual(CandidateConflictStatus.POTENTIAL_CONFLICT, "potential_conflict")
        self.assertEqual(CandidateConflictStatus.SUPERSEDED, "superseded")

        self.assertEqual(SOURCE_CONFIDENCE_CAPS[CandidateSourceKind.USER_EXPLICIT], 0.85)
        self.assertEqual(SOURCE_CONFIDENCE_CAPS[CandidateSourceKind.INFERRED], 0.72)
        self.assertEqual(SOURCE_CONFIDENCE_CAPS[CandidateSourceKind.SUMMARY], 0.70)
        self.assertEqual(SOURCE_CONFIDENCE_CAPS[CandidateSourceKind.EXTERNAL_MEDIA], 0.55)

        self.assertEqual(clamp_confidence_for_source(0.99, CandidateSourceKind.USER_EXPLICIT), 0.85)
        self.assertEqual(clamp_confidence_for_source(0.99, CandidateSourceKind.INFERRED), 0.72)
        self.assertEqual(clamp_confidence_for_source(0.99, CandidateSourceKind.SUMMARY), 0.70)
        self.assertEqual(
            clamp_confidence_for_source(0.99, CandidateSourceKind.EXTERNAL_MEDIA), 0.55
        )
        self.assertEqual(clamp_confidence_for_source(-0.5, "user_explicit"), 0.0)
        self.assertEqual(clamp_confidence_for_source(float("nan"), "summary"), 0.0)
        self.assertEqual(clamp_confidence_for_source(float("inf"), "external_media"), 0.55)
        with self.assertRaises(TypeError):
            clamp_confidence_for_source(cast(Any, True), "user_explicit")

        self.assertTrue(can_source_drive_promotion(CandidateSourceKind.USER_EXPLICIT))
        self.assertTrue(can_source_drive_promotion(CandidateSourceKind.INFERRED))
        self.assertTrue(can_source_drive_promotion(CandidateSourceKind.SUMMARY))
        self.assertFalse(can_source_drive_promotion(CandidateSourceKind.EXTERNAL_MEDIA))

    def test_proposals_are_frozen_and_clamped(self) -> None:
        proposal = MemoryCandidateProposal(
            category="preference",
            content="我喜欢喝热红茶",
            source_kind=CandidateSourceKind.EXTERNAL_MEDIA,
            confidence=0.95,
        )
        self.assertEqual(proposal.confidence, 0.55)
        with self.assertRaises(FrozenInstanceError):
            cast(Any, proposal).confidence = 0.9

        note = ProspectiveNoteProposal(
            topic_hint="超长主题提示" * 10,
            content="正文内容" * 40,
            ttl_seconds=60,
            expires_at=1700000000,
        )
        self.assertLessEqual(len(note.topic_hint), MAX_PROSPECTIVE_TOPIC_HINT_CHARS)
        self.assertLessEqual(len(note.content), MAX_PROSPECTIVE_CONTENT_CHARS)
        self.assertEqual(note.ttl_seconds, MIN_PROSPECTIVE_TTL_SECONDS)

        with self.assertRaises(ValueError):
            ReflectionHookResult(prospective_note=note, candidate=proposal)


class TestPrivateMessageProduction(unittest.TestCase):
    NOW_TS = 1700000000

    def test_skips_filtered_inputs_and_public_channels(self) -> None:
        cases: list[tuple[str, bool, bool, bool, str]] = [
            ("我喜欢喝热红茶", True, False, False, "public_channel"),
            ("我喜欢喝热红茶", False, True, False, "bot_message"),
            ("我喜欢喝热红茶", False, False, True, "ally_bot"),
            ("   \n\t  ", False, False, False, "empty"),
            ("[图片]", False, False, False, "media_placeholder"),
            ("[语音] [表情] [转发消息]", False, False, False, "media_placeholder"),
            ("[视频][文件]", False, False, False, "media_placeholder"),
            ("/记忆待审", False, False, False, "slash_command"),
            ("/总结 20", False, False, False, "slash_command"),
            ("https://example.test/video/12345", False, False, False, "url_only"),
            ("www.example.test/abc", False, False, False, "url_only"),
            ("哈哈", False, False, False, "too_short"),
            ("好的！", False, False, False, "too_short"),
        ]
        for text, is_pub, is_bot, is_ally, expected_reason in cases:
            with self.subTest(text=text, is_pub=is_pub, is_bot=is_bot, is_ally=is_ally):
                result = produce_from_private_message(
                    text,
                    now_ts=self.NOW_TS,
                    is_public_channel=is_pub,
                    is_bot_message=is_bot,
                    is_ally_bot=is_ally,
                )
                self.assertFalse(result.has_proposals)
                self.assertEqual(result.skipped_reason, expected_reason)

        with self.assertRaises(TypeError):
            produce_from_private_message("我喜欢喝热红茶", now_ts=cast(Any, True))

    def test_extracts_preference_fact_and_owner_sensitive_candidates(self) -> None:
        pref_res = produce_from_private_message(
            "我平时喜欢喝温热的伯爵红茶",
            now_ts=self.NOW_TS,
            source_message_id=101,
        )
        self.assertEqual(len(pref_res.candidates), 1)
        pref = pref_res.candidates[0]
        self.assertEqual(pref.category, "preference")
        self.assertEqual(pref.source_kind, CandidateSourceKind.USER_EXPLICIT)
        self.assertLessEqual(pref.confidence, 0.85)
        self.assertEqual(pref.source_message_ids, (101,))
        self.assertEqual(pref.conflict_status, CandidateConflictStatus.NONE)

        inferred_res = produce_from_private_message(
            "这家店的抹茶千层真好吃呀",
            now_ts=self.NOW_TS,
        )
        self.assertEqual(len(inferred_res.candidates), 1)
        inferred = inferred_res.candidates[0]
        self.assertEqual(inferred.category, "preference")
        self.assertEqual(inferred.source_kind, CandidateSourceKind.INFERRED)
        self.assertLessEqual(inferred.confidence, 0.72)

        fact_res = produce_from_private_message(
            "我养了一只叫汤圆的橘猫",
            now_ts=self.NOW_TS,
        )
        self.assertEqual(len(fact_res.candidates), 1)
        self.assertEqual(fact_res.candidates[0].category, "fact")
        self.assertEqual(fact_res.candidates[0].source_kind, CandidateSourceKind.USER_EXPLICIT)

        # owner_sensitive 优先于普通 preference/fact
        sensitive_res = produce_from_private_message(
            "我其实对海鲜严重过敏，仅私聊说说别告诉别人",
            now_ts=self.NOW_TS,
            is_owner_dm=True,
        )
        self.assertEqual(len(sensitive_res.candidates), 1)
        self.assertEqual(sensitive_res.candidates[0].category, SENSITIVE_CANDIDATE_CATEGORY)
        self.assertLessEqual(sensitive_res.candidates[0].confidence, 0.85)

    def test_external_media_caps_confidence_and_length_bounds_enforced(self) -> None:
        ext_res = produce_from_private_message(
            "我超喜欢这个飞船演示视频 https://example.test/watch/42",
            now_ts=self.NOW_TS,
        )
        self.assertEqual(len(ext_res.candidates), 1)
        self.assertEqual(ext_res.candidates[0].source_kind, CandidateSourceKind.EXTERNAL_MEDIA)
        self.assertLessEqual(ext_res.candidates[0].confidence, 0.55)
        self.assertFalse(can_source_drive_promotion(ext_res.candidates[0].source_kind))

        # 过短候选（< 6 字符）不生成
        short_res = produce_from_private_message("我喜欢茶", now_ts=self.NOW_TS)
        self.assertEqual(short_res.candidates, ())

        # 超长文本裁剪在 6..120 字符内
        long_text = "我喜欢在安静的深夜喝热红茶。" + ("顺便听一些舒缓的纯音乐放松心情。" * 10)
        long_res = produce_from_private_message(long_text, now_ts=self.NOW_TS)
        self.assertEqual(len(long_res.candidates), 1)
        content_len = len(long_res.candidates[0].content)
        self.assertGreaterEqual(content_len, MIN_CANDIDATE_CONTENT_CHARS)
        self.assertLessEqual(content_len, MAX_CANDIDATE_CONTENT_CHARS)

        # 纯疑问句与第二人称提问不提取候选
        self.assertEqual(
            produce_from_private_message("你喜欢喝热红茶吗？", now_ts=self.NOW_TS).candidates,
            (),
        )
        self.assertEqual(
            produce_from_private_message("我喜欢喝热红茶吗？", now_ts=self.NOW_TS).candidates,
            (),
        )

    def test_conflict_detection_against_active_deep_memories(self) -> None:
        active_memories = (
            ActiveDeepMemoryRef(id=10, content="我喜欢喝热红茶"),
            ActiveDeepMemoryRef(id=11, content="我讨厌吃香菜"),
            ActiveDeepMemoryRef(id=12, content="我喜欢写Python脚本"),
        )

        # 极性反转 + 主题重合 -> potential_conflict
        res_tea = produce_from_private_message(
            "我现在不喜欢喝热红茶了",
            now_ts=self.NOW_TS,
            active_deep_memories=active_memories,
        )
        self.assertEqual(len(res_tea.candidates), 1)
        self.assertEqual(
            res_tea.candidates[0].conflict_status,
            CandidateConflictStatus.POTENTIAL_CONFLICT,
        )
        self.assertEqual(res_tea.candidates[0].conflict_target_ids, (10,))

        # 反向反转（原讨厌 -> 现喜欢）
        status_coriander, ids_coriander = detect_candidate_conflicts(
            "我最近居然开始喜欢吃香菜了",
            active_memories,
        )
        self.assertEqual(status_coriander, CandidateConflictStatus.POTENTIAL_CONFLICT)
        self.assertEqual(ids_coriander, (11,))

        # 英文/字母数字主题极性反转
        status_py, ids_py = detect_candidate_conflicts(
            "我现在有点讨厌写Python脚本",
            active_memories,
        )
        self.assertEqual(status_py, CandidateConflictStatus.POTENTIAL_CONFLICT)
        self.assertEqual(ids_py, (12,))

        # 同极性不同主题 / 异极性无主题交集 -> none
        status_same, ids_same = detect_candidate_conflicts(
            "我喜欢喝乌龙茶和抹茶",
            active_memories,
        )
        self.assertEqual(status_same, CandidateConflictStatus.NONE)
        self.assertEqual(ids_same, ())

        status_unrelated, ids_unrelated = detect_candidate_conflicts(
            "我讨厌下雨天出门",
            active_memories,
        )
        self.assertEqual(status_unrelated, CandidateConflictStatus.NONE)
        self.assertEqual(ids_unrelated, ())

    def test_prospective_note_requires_both_future_intent_and_time_clue(self) -> None:
        # 短期时间线索 -> 3 天 TTL
        short_res = produce_from_private_message(
            "我明天打算去医院做年度体检",
            now_ts=self.NOW_TS,
            source_message_id=201,
        )
        self.assertEqual(len(short_res.prospective_notes), 1)
        note_short = short_res.prospective_notes[0]
        self.assertEqual(note_short.ttl_seconds, MIN_PROSPECTIVE_TTL_SECONDS)
        self.assertEqual(note_short.expires_at, self.NOW_TS + MIN_PROSPECTIVE_TTL_SECONDS)
        self.assertLessEqual(len(note_short.topic_hint), MAX_PROSPECTIVE_TOPIC_HINT_CHARS)
        self.assertLessEqual(len(note_short.content), MAX_PROSPECTIVE_CONTENT_CHARS)
        self.assertEqual(note_short.source_message_id, 201)

        # 中期时间线索 -> 5 天 TTL
        med_res = produce_from_private_message(
            "这周末准备去郊区爬山拍照",
            now_ts=self.NOW_TS,
        )
        self.assertEqual(len(med_res.prospective_notes), 1)
        self.assertGreaterEqual(
            med_res.prospective_notes[0].ttl_seconds, MIN_PROSPECTIVE_TTL_SECONDS
        )
        self.assertLessEqual(med_res.prospective_notes[0].ttl_seconds, MAX_PROSPECTIVE_TTL_SECONDS)

        # 长期/明确日期时间线索 -> 7 天 TTL
        long_res = produce_from_private_message(
            "下周计划提交毕业论文初稿",
            now_ts=self.NOW_TS,
        )
        self.assertEqual(len(long_res.prospective_notes), 1)
        self.assertEqual(long_res.prospective_notes[0].ttl_seconds, MAX_PROSPECTIVE_TTL_SECONDS)

        # 缺明确时间线索 / 缺未来意图 / 过去时 / 纯疑问 -> 不生成小纸条
        for non_note_text in (
            "以后打算抽空学一下水彩画",
            "明天天气预报说可能会下大雨",
            "昨天去医院做年度体检了",
            "明天打算去哪里吃午饭？",
        ):
            with self.subTest(text=non_note_text):
                res = produce_from_private_message(non_note_text, now_ts=self.NOW_TS)
                self.assertEqual(res.prospective_notes, ())


class TestProspectiveNoteCompletionMatching(unittest.TestCase):
    def setUp(self) -> None:
        self.notes = (
            ActiveProspectiveNoteRef(
                id=1,
                topic_hint="提交毕业论文",
                content="下周计划提交毕业论文初稿",
                status="active",
            ),
            ActiveProspectiveNoteRef(
                id=2,
                topic_hint="写周报",
                content="周五前要写完研发周报",
                status="active",
            ),
            ActiveProspectiveNoteRef(
                id=3,
                topic_hint="python mypy CI",
                content="fix python mypy release workflow",
                status="active",
            ),
            ActiveProspectiveNoteRef(
                id=4,
                topic_hint="买猫粮",
                content="周末要去买猫粮",
                status="done",
            ),
        )

    def test_matches_unnegated_completion_with_meaningful_overlap(self) -> None:
        cjk_matches = match_completed_prospective_notes(
            "毕业论文初稿终于提交了，松了口气",
            self.notes,
        )
        self.assertEqual(len(cjk_matches), 1)
        self.assertEqual(cjk_matches[0].note_id, 1)
        self.assertEqual(cjk_matches[0].matched_keyword, "提交了")
        self.assertGreaterEqual(len(cjk_matches[0].overlap_tokens), 2)

        # 前分句否定、后分句转折完成 -> 正确命中
        contrast_matches = match_completed_prospective_notes(
            "昨天一直没写完，今天终于把研发周报写完了",
            self.notes,
        )
        self.assertEqual([m.note_id for m in contrast_matches], [2])

        # 字母数字词元 >= 2 命中
        alnum_matches = match_completed_prospective_notes(
            "python mypy 检查刚刚全部搞定了",
            self.notes,
        )
        self.assertEqual([m.note_id for m in alnum_matches], [3])

    def test_cross_clause_negation_does_not_leak_tokens_to_other_notes(self) -> None:
        notes_with_active_cat_food = (
            ActiveProspectiveNoteRef(
                id=1,
                topic_hint="提交毕业论文",
                content="下周计划提交毕业论文初稿",
                status="active",
            ),
            ActiveProspectiveNoteRef(
                id=5,
                topic_hint="买猫粮",
                content="周末要去买猫粮",
                status="active",
            ),
            ActiveProspectiveNoteRef(
                id=6,
                topic_hint="修电脑",
                content="明天要去电脑店修电脑",
                status="active",
            ),
        )
        # 分句1显式否定毕业论文，分句2完成买猫粮：只能核销 #5，严禁误核销 #1
        matches = match_completed_prospective_notes(
            "毕业论文还没提交，今天先把猫粮买好了",
            notes_with_active_cat_food,
        )
        self.assertEqual([m.note_id for m in matches], [5])
        self.assertEqual(matches[0].matched_keyword, "买好了")

        # 否定口语提问 "<动词>了没" 绝不核销 #6
        self.assertEqual(
            match_completed_prospective_notes("电脑修好了没", notes_with_active_cat_food),
            (),
        )

    def test_rejects_negation_prefixes_questions_repetition_and_weak_overlap(self) -> None:
        non_matching_messages = (
            # 各类否定前缀保护
            "毕业论文还没提交",
            "毕业论文没有提交",
            "毕业论文未完成",
            "今天没来得及写完研发周报",
            "研发周报还没写完",
            "研发周报没做完",
            "python mypy 还没搞定",
            "还没把毕业论文提交了",
            # 纯疑问保护（含无问号口语 "<动词>了没/好没/完没/过没"）
            "毕业论文提交了吗？",
            "研发周报写完了吗",
            "毕业论文写完了呢",
            "毕业论文提交没",
            "研发周报写完了没",
            "电脑修好了没",
            "毕业论文提交了没。",
            "研发周报写完没",
            # 单纯复述无完成词
            "下周计划提交毕业论文初稿",
            # 泛泛完成无主题交集 / 仅单个英文词元
            "今天终于全部搞定了",
            "python 搞定了",
            # 已非 active 状态的小纸条（id=4）不应再次命中
            "猫粮买好了",
        )
        for text in non_matching_messages:
            with self.subTest(text=text):
                self.assertEqual(match_completed_prospective_notes(text, self.notes), ())

        # 公域/机器人/友军消息强制跳过
        self.assertEqual(
            match_completed_prospective_notes(
                "毕业论文初稿提交了",
                self.notes,
                is_public_channel=True,
            ),
            (),
        )
        self.assertEqual(
            match_completed_prospective_notes(
                "毕业论文初稿提交了",
                self.notes,
                is_bot_message=True,
            ),
            (),
        )
        self.assertEqual(
            match_completed_prospective_notes(
                "毕业论文初稿提交了",
                self.notes,
                is_ally_bot=True,
            ),
            (),
        )


class TestReflectionHookExtraction(unittest.TestCase):
    NOW_TS = 1700100000

    def test_followup_hook_produces_3day_prospective_note(self) -> None:
        res_a = produce_from_reflection_hook(
            "明天顺嘴问问主人年度体检顺不顺利",
            now_ts=self.NOW_TS,
        )
        res_b = produce_from_reflection_hook(
            "明天顺嘴问问主人年度体检顺不顺利",
            now_ts=self.NOW_TS,
        )
        self.assertEqual(res_a, res_b)
        self.assertFalse(res_a.is_empty)
        self.assertIsNone(res_a.candidate)
        self.assertIsNotNone(res_a.prospective_note)
        assert res_a.prospective_note is not None
        self.assertEqual(res_a.prospective_note.ttl_seconds, REFLECTION_NOTE_TTL_SECONDS)
        self.assertEqual(
            res_a.prospective_note.expires_at,
            self.NOW_TS + REFLECTION_NOTE_TTL_SECONDS,
        )
        self.assertEqual(res_a.prospective_note.source_kind, CandidateSourceKind.SUMMARY)
        self.assertLessEqual(
            len(res_a.prospective_note.topic_hint), MAX_PROSPECTIVE_TOPIC_HINT_CHARS
        )

    def test_descriptive_hook_produces_low_confidence_summary_candidate(self) -> None:
        res = produce_from_reflection_hook(
            "主人近期偏好安静的纯音乐作为睡前背景",
            now_ts=self.NOW_TS,
        )
        self.assertFalse(res.is_empty)
        self.assertIsNone(res.prospective_note)
        self.assertIsNotNone(res.candidate)
        assert res.candidate is not None
        self.assertEqual(res.candidate.source_kind, CandidateSourceKind.SUMMARY)
        self.assertLessEqual(res.candidate.confidence, 0.70)

    def test_empty_invalid_and_noise_hooks_return_empty(self) -> None:
        for bad_hook in (
            None,
            "",
            "   ",
            "无",
            "暂无",
            "none",
            "明天再说",
            "正常互动",
            "/总结",
            "https://example.test/hook",
            "太短了",
        ):
            with self.subTest(hook=bad_hook):
                res = produce_from_reflection_hook(bad_hook, now_ts=self.NOW_TS)
                self.assertTrue(res.is_empty)
                self.assertNotEqual(res.skipped_reason, "")

        with self.assertRaises(TypeError):
            produce_from_reflection_hook("明天问问进展", now_ts=cast(Any, False))


if __name__ == "__main__":
    unittest.main()
