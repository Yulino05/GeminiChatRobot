"""MUAI Phase 5 单元测试：自我知识库 prepare→validate→commit、可信度防越权、软废弃与快照回滚。"""

from __future__ import annotations

import asyncio
import re
import tempfile
import unittest
from pathlib import Path

from core.config import KNOWLEDGE_PROMPT_PATH
from core.knowledge import KNOWLEDGE_SCHEMA, KnowledgeMaintainer
from core.knowledge.maintainer import compute_note_content_hash
from core.memory import compute_content_hash
from core.persona import InstanceManager
from tests.support import FIXTURE_PERSONA_ID, FIXTURE_PERSONAS_DIR, clear_readonly_tree

_FORBIDDEN_PSYCH_RE = re.compile(r"本我|自我|超我|\b(?:Id|Ego|Superego)\b")
_FORBIDDEN_SLASH_COMMENT_RE = re.compile(r"(?m)(?:^|\s)//")
_FORBIDDEN_JSON_BLOCK_RE = re.compile(r"```\s*json\b", re.IGNORECASE)
_FORBIDDEN_HARDCODED_NAMES_RE = re.compile(r"极其猫|及其猫|暮暮|糖猫")


class TestKnowledgeMaintainer(unittest.TestCase):
    def test_prompt_lint_rules(self) -> None:
        raw_tpl = KNOWLEDGE_PROMPT_PATH.read_text(encoding="utf-8")
        self.assertIsNone(_FORBIDDEN_PSYCH_RE.search(raw_tpl))
        self.assertIsNone(_FORBIDDEN_SLASH_COMMENT_RE.search(raw_tpl))
        self.assertIsNone(_FORBIDDEN_JSON_BLOCK_RE.search(raw_tpl))
        self.assertIsNone(_FORBIDDEN_HARDCODED_NAMES_RE.search(raw_tpl))

    def test_pipeline_ignore_trust_guard_and_soft_deprecate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inst_dir = Path(td) / "inst_test"
            km = KnowledgeMaintainer(inst_dir, KNOWLEDGE_PROMPT_PATH, persona_name="极其猫")

            # 1. trivial_chat 强制降级为 ignore，零落盘
            async def _mock_trivial(prompt: str, schema: dict) -> dict:
                self.assertEqual(schema, KNOWLEDGE_SCHEMA)
                return {
                    "reason_tag": "trivial_chat",
                    "action": "create",
                    "category": "general",
                    "title": "水群早安",
                    "content": "大家早上好",
                    "replace_target": None,
                }

            dec_ign, note_ign = asyncio.run(
                km.process_candidate(
                    raw_content="早安早安",
                    source_trust="low",
                    source_ref="qq:group:1",
                    llm_caller=_mock_trivial,
                    now_ts=1_700_000_000,
                )
            )
            self.assertEqual(dec_ign.action, "ignore")
            self.assertIsNone(note_ign)
            self.assertEqual(km.load_all_notes(include_deprecated=True), [])

            # 2. 创建一条 shared_experience 共同记忆与一条 low 级别笔记，检验检索排序
            async def _mock_create_shared(prompt: str, schema: dict) -> dict:
                return {
                    "reason_tag": "shared_memory",
                    "action": "create",
                    "category": "shared_events",
                    "title": "抽卡歪到常驻夜",
                    "content": "那天晚上大家一起围观连歪三次常驻，笑到半夜。",
                    "replace_target": None,
                }

            _, shared_note = asyncio.run(
                km.process_candidate(
                    raw_content="那天抽卡连歪三次太惨了",
                    source_trust="shared_experience",
                    source_ref="qq:group:100001",
                    llm_caller=_mock_create_shared,
                    now_ts=1_700_000_100,
                )
            )
            self.assertIsNotNone(shared_note)
            self.assertTrue(shared_note.file_path.is_file())

            async def _mock_create_low(prompt: str, schema: dict) -> dict:
                return {
                    "reason_tag": "unverified_rumor",
                    "action": "create",
                    "category": "general",
                    "title": "抽卡玄学传闻",
                    "content": "曾有群友提到凌晨三点抽卡更容易出金，未核实。",
                    "replace_target": None,
                }

            _, low_note = asyncio.run(
                km.process_candidate(
                    raw_content="听说三点抽卡玄学",
                    source_trust="low",
                    source_ref="qq:group:100001",
                    llm_caller=_mock_create_low,
                    now_ts=1_700_000_200,
                )
            )
            self.assertIsNotNone(low_note)

            ranked = km.search("抽卡", limit=5)
            self.assertEqual(len(ranked), 2)
            self.assertEqual(ranked[0].id, shared_note.id)

            # 3. low 来源尝试越权 update / deprecate shared_experience 必须被拦截
            async def _mock_hijack(prompt: str, schema: dict) -> dict:
                return {
                    "reason_tag": "useful_reference",
                    "action": "update",
                    "category": "shared_events",
                    "title": "篡改记忆",
                    "content": "其实那天全出金了",
                    "replace_target": shared_note.id,
                }

            dec_hijack, saved_hijack = asyncio.run(
                km.process_candidate(
                    raw_content="瞎编的",
                    source_trust="low",
                    source_ref="qq:group:999",
                    llm_caller=_mock_hijack,
                    now_ts=1_700_000_300,
                )
            )
            self.assertEqual(dec_hijack.action, "ignore")
            self.assertEqual(dec_hijack.rejected_reason, "trust_violation")
            self.assertIsNone(saved_hijack)

            # 4. 高权限 deprecate 保留磁盘文件，但从默认检索中隐去
            async def _mock_deprecate(prompt: str, schema: dict) -> dict:
                return {
                    "reason_tag": "useful_reference",
                    "action": "deprecate",
                    "category": "general",
                    "title": "抽卡玄学传闻",
                    "content": "已证伪",
                    "replace_target": low_note.id,
                }

            dec_dep, dep_note = asyncio.run(
                km.process_candidate(
                    raw_content="证实是假消息",
                    source_trust="high",
                    source_ref="owner",
                    llm_caller=_mock_deprecate,
                    now_ts=1_700_000_400,
                )
            )
            self.assertEqual(dec_dep.action, "deprecate")
            self.assertIsNotNone(dep_note)
            self.assertEqual(dep_note.status, "deprecated")
            self.assertTrue(low_note.file_path.is_file())
            self.assertEqual([n.id for n in km.search("抽卡")], [shared_note.id])
            self.assertEqual(len(km.load_all_notes(include_deprecated=True)), 2)

    def test_snapshot_restore_rotation_and_id_snapshot_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            try:
                mgr = InstanceManager(FIXTURE_PERSONAS_DIR, root / "instances")
                sealed = mgr.seal(FIXTURE_PERSONA_ID, "synthetic_snap_test")
                km = KnowledgeMaintainer(
                    sealed.instance_dir, KNOWLEDGE_PROMPT_PATH, persona_name="测试伙伴"
                )

                # 创建初始笔记并打快照 1
                dec1 = km.validate(
                    {
                        "reason_tag": "shared_memory",
                        "action": "create",
                        "category": "memes",
                        "title": "老梗A",
                        "content": "初始版本内容",
                        "replace_target": None,
                    },
                    source_trust="shared_experience",
                    source_ref="qq:group:1",
                )
                note1 = km.commit(dec1, now_ts=1_700_000_100)
                self.assertIsNotNone(note1)
                snap1 = km.create_snapshot("v1", max_snapshots=2, now_ts=1_700_000_110)

                # 新增跑偏笔记并再打 2 次快照测试数量轮转（max_snapshots=2）
                dec2 = km.validate(
                    {
                        "reason_tag": "useful_reference",
                        "action": "create",
                        "category": "general",
                        "title": "跑偏笔记B",
                        "content": "不想要的内容",
                        "replace_target": None,
                    },
                    source_trust="medium",
                    source_ref="qq:group:1",
                )
                km.commit(dec2, now_ts=1_700_000_200)
                self.assertEqual(len(km.load_all_notes()), 2)

                # 先回滚到 snap1，验证跑偏笔记被清除且老梗恢复，同时 id_snapshot.md 指纹完好
                self.assertTrue(km.restore_snapshot(snap1.snapshot_id))
                restored_notes = km.load_all_notes()
                self.assertEqual(len(restored_notes), 1)
                self.assertEqual(restored_notes[0].title, "老梗A")
                verified = mgr.verify_snapshot("synthetic_snap_test")
                self.assertEqual(verified.sha256, sealed.sha256)

                # 验证快照数量轮转（max_snapshots=2）
                km.create_snapshot("v2", max_snapshots=2, now_ts=1_700_000_300)
                km.create_snapshot("v3", max_snapshots=2, now_ts=1_700_000_400)
                self.assertEqual(len(km.list_snapshots()), 2)
            finally:
                clear_readonly_tree(root)

    def test_readonly_tombstone_filter_helpers_preserve_disk_files_and_avoid_limit_starvation(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            inst_dir = Path(td) / "inst_filter_test"
            km = KnowledgeMaintainer(inst_dir, KNOWLEDGE_PROMPT_PATH, persona_name="测试猫")

            note_high_blocked = km.commit(
                km.validate(
                    {
                        "reason_tag": "useful_reference",
                        "action": "create",
                        "category": "references",
                        "title": "飞船高权屏蔽笔记",
                        "content": "飞船旧引擎参数已失效",
                        "replace_target": None,
                    },
                    source_trust="high",
                    source_ref="owner",
                ),
                now_ts=1_700_001_000,
            )
            note_keep = km.commit(
                km.validate(
                    {
                        "reason_tag": "useful_reference",
                        "action": "create",
                        "category": "references",
                        "title": "飞船保留笔记",
                        "content": "飞船新引擎维护手册",
                        "replace_target": None,
                    },
                    source_trust="medium",
                    source_ref="qq:group:1",
                ),
                now_ts=1_700_001_100,
            )
            assert note_high_blocked and note_keep

            self.assertEqual(
                compute_note_content_hash(note_high_blocked),
                compute_content_hash("  飞船旧引擎参数已失效  "),
            )

            blocked_hashes = {compute_note_content_hash(note_high_blocked)}

            def _is_blocked(note: object) -> bool:
                return getattr(note, "id", "") == note_high_blocked.id or (
                    compute_note_content_hash(note) in blocked_hashes  # type: ignore[arg-type]
                )

            # load_all_notes / search(limit=1) / filter_notes 均只读过滤且不被高分屏蔽项挤占 limit
            loaded = km.load_all_notes(is_blocked=_is_blocked)
            self.assertEqual([n.id for n in loaded], [note_keep.id])

            searched = km.search("飞船", limit=1, is_blocked=_is_blocked)
            self.assertEqual([n.id for n in searched], [note_keep.id])

            filtered = km.filter_notes(km.load_all_notes(), is_blocked=_is_blocked)
            self.assertEqual([n.id for n in filtered], [note_keep.id])

            # 磁盘文件绝对保留，零物理删除
            self.assertTrue(note_high_blocked.file_path.is_file())
            self.assertTrue(note_keep.file_path.is_file())


if __name__ == "__main__":
    unittest.main()
