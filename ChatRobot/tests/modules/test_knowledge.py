"""本地 RAG 知识库文档切分、增量索引与关键词检索单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import tests  # noqa: F401
from core.knowledge import KnowledgeBase, chunk_document

_SAMPLE_MD = (
    "# 星际公民打捞攻略\n\n"
    "## 秃鹫号 (Vulture) 卖货流程\n"
    "开 Vulture 打捞完 RMC 再生材料箱子后，可前往主城 TDD（贸易发展部）出售，单箱收益很稳定。\n\n"
    "## 常见 Bug 排查\n"
    "遇到电梯吞人或 30k 断线时，重启客户端后飞船通常会触发恢复保护，尽量不要急着直接理赔。\n"
)


class TestKnowledgeBase(unittest.IsolatedAsyncioTestCase):
    def test_chunk_document_by_headings(self) -> None:
        chunks = chunk_document(_SAMPLE_MD, max_chars=120, overlap_chars=20)
        self.assertGreaterEqual(len(chunks), 2)
        self.assertTrue(any("Vulture" in h for h, _ in chunks))

    async def test_incremental_sync_and_lexical_search(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            kb_dir = Path(tmpdir) / "knowledge"
            kb_dir.mkdir()
            (kb_dir / "sc_salvage.md").write_text(_SAMPLE_MD, encoding="utf-8")
            kb = KnowledgeBase(
                knowledge_dir=kb_dir,
                db_path=Path(tmpdir) / "knowledge.db",
                embed_fn=None,
            )
            try:
                stats1 = await kb.sync_index()
                self.assertEqual(stats1.total_files, 1)
                self.assertEqual(stats1.updated_files, 1)
                self.assertGreaterEqual(stats1.total_chunks, 2)

                # 二次同步未改动文件应跳过
                stats2 = await kb.sync_index()
                self.assertEqual(stats2.updated_files, 0)

                hits = await kb.search("Vulture 秃鹫号 RMC 怎么卖货", top_k=2, min_score=0.2)
                self.assertTrue(hits)
                self.assertIn("TDD", hits[0].content)
            finally:
                kb.close()


if __name__ == "__main__":
    unittest.main()
