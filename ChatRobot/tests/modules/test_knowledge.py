"""本地 RAG 知识库文档切分、增量索引与关键词检索单元测试。"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import numpy as np

import tests  # noqa: F401
from core.config import Settings
from core.content_assets import StickerManager
from core.knowledge import KnowledgeBase, chunk_document
from core.knowledge.store import (
    DEFAULT_CLOUD_EMBEDDING_SIGNATURE,
    INDEX_STATE_READY,
    INDEX_STATE_REBUILDING,
    LEXICAL_ONLY_SIGNATURE,
    META_KEY_EMBEDDING_SIGNATURE,
    META_KEY_INDEX_STATE,
)
from core.memory import MemoryStore
from core.wiring import SkillWiringDeps, default_skill_registry_factory
from skills import StarCitizenGuideSkill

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

    @staticmethod
    def _make_fixed_dim_vec(text: str, dim: int) -> list[float]:
        vec = [0.0] * dim
        if any(k in text for k in ("Vulture", "秃鹫", "RMC", "TDD", "打捞")):
            vec[0] = 1.0
        elif any(k in text for k in ("C2", "跑商", "贸易", "货运")):
            vec[1] = 1.0
        else:
            vec[2] = 1.0
        return vec

    @staticmethod
    def _list_tables(db_path: Path) -> set[str]:
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {str(r[0]) for r in rows}

    @staticmethod
    def _chunk_vector_dims(db_path: Path) -> set[int]:
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            rows = conn.execute("SELECT embedding FROM kb_chunks").fetchall()
        dims: set[int] = set()
        for (blob,) in rows:
            if blob is None:
                dims.add(0)
            else:
                dims.add(int(np.frombuffer(blob, dtype=np.float32).size))
        return dims

    async def test_atomic_staging_rebuild_between_cloud_768_and_local_512(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            kb_dir = root / "knowledge"
            kb_dir.mkdir()
            (kb_dir / "sc_salvage.md").write_text(_SAMPLE_MD, encoding="utf-8")
            (kb_dir / "sc_trade.md").write_text(
                "# 货运跑商指南\n\n使用 C2 运输舰跑商时建议避开海盗高频航线。\n",
                encoding="utf-8",
            )
            db_path = root / "knowledge.db"

            cloud_calls = 0
            local_calls = 0

            async def _cloud_embed(
                texts: list[str], *, task_type: str = "", output_dim: int = 768
            ) -> list[list[float]]:
                nonlocal cloud_calls
                del task_type
                cloud_calls += 1
                return [self._make_fixed_dim_vec(t, output_dim) for t in texts]

            async def _local_embed(
                texts: list[str], *, is_query: bool = False
            ) -> list[tuple[float, ...]]:
                nonlocal local_calls
                del is_query
                local_calls += 1
                return [tuple(self._make_fixed_dim_vec(t, 512)) for t in texts]

            # 1. Initial build with 768-dim cloud embeddings
            kb_cloud = KnowledgeBase(
                knowledge_dir=kb_dir,
                db_path=db_path,
                embed_fn=_cloud_embed,
            )
            try:
                stats_cloud = await kb_cloud.sync_index()
                self.assertEqual(stats_cloud.total_files, 2)
                self.assertEqual(self._chunk_vector_dims(db_path), {768})
                meta = kb_cloud.get_index_meta()
                self.assertEqual(
                    meta[META_KEY_EMBEDDING_SIGNATURE], DEFAULT_CLOUD_EMBEDDING_SIGNATURE
                )
                self.assertEqual(meta[META_KEY_INDEX_STATE], INDEX_STATE_READY)
            finally:
                kb_cloud.close()

            # 2. Switch to 512-dim local embeddings -> atomic staging rebuild
            cloud_calls_before_local = cloud_calls
            kb_local = KnowledgeBase(
                knowledge_dir=kb_dir,
                db_path=db_path,
                embed_fn=_cloud_embed,
                local_embed_fn=_local_embed,
                local_embedding_signature="local:bge-small-zh-test:512",
            )
            try:
                stats_local = await kb_local.sync_index()
                self.assertEqual(stats_local.total_files, 2)
                self.assertEqual(stats_local.updated_files, 2)
                self.assertEqual(self._chunk_vector_dims(db_path), {512})
                meta = kb_local.get_index_meta()
                self.assertEqual(meta[META_KEY_EMBEDDING_SIGNATURE], "local:bge-small-zh-test:512")
                self.assertEqual(meta[META_KEY_INDEX_STATE], INDEX_STATE_READY)
                tables = self._list_tables(db_path)
                self.assertNotIn("kb_files_staging", tables)
                self.assertNotIn("kb_chunks_staging", tables)
                self.assertEqual(cloud_calls, cloud_calls_before_local)

                # Search prefers local 0-Token embedding (zero cloud calls)
                hits = await kb_local.search("C2 货运跑商", top_k=2, min_score=0.5)
                self.assertTrue(hits)
                self.assertIn("C2", hits[0].content)
                self.assertEqual(cloud_calls, cloud_calls_before_local)
                self.assertGreater(local_calls, 0)

                # Second sync with unchanged signature & files is a no-op
                local_before_noop = local_calls
                stats_noop = await kb_local.sync_index()
                self.assertEqual(stats_noop.updated_files, 0)
                self.assertEqual(local_calls, local_before_noop)
            finally:
                kb_local.close()

            # 3. Switch back to 768-dim cloud (local signature disabled -> "")
            kb_back = KnowledgeBase(
                knowledge_dir=kb_dir,
                db_path=db_path,
                embed_fn=_cloud_embed,
                local_embed_fn=_local_embed,
                local_embedding_signature=lambda: "",
            )
            try:
                stats_back = await kb_back.sync_index()
                self.assertEqual(stats_back.total_files, 2)
                self.assertEqual(self._chunk_vector_dims(db_path), {768})
                self.assertEqual(
                    kb_back.get_index_meta()[META_KEY_EMBEDDING_SIGNATURE],
                    DEFAULT_CLOUD_EMBEDDING_SIGNATURE,
                )
            finally:
                kb_back.close()

    async def test_mid_rebuild_failure_preserves_old_readable_index_and_concurrent_search_sees_no_mixed_dims(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            kb_dir = root / "knowledge"
            kb_dir.mkdir()
            (kb_dir / "a_salvage.md").write_text(_SAMPLE_MD, encoding="utf-8")
            (kb_dir / "b_trade.md").write_text(
                "# 货运跑商指南\n\n使用 C2 运输舰跑商收益高。\n",
                encoding="utf-8",
            )
            db_path = root / "knowledge.db"

            async def _cloud_embed(
                texts: list[str], *, task_type: str = "", output_dim: int = 768
            ) -> list[list[float]]:
                del task_type
                return [self._make_fixed_dim_vec(t, output_dim) for t in texts]

            kb_init = KnowledgeBase(knowledge_dir=kb_dir, db_path=db_path, embed_fn=_cloud_embed)
            try:
                await kb_init.sync_index()
                self.assertEqual(self._chunk_vector_dims(db_path), {768})
            finally:
                kb_init.close()

            # Pause rebuild on file #2 to verify concurrent search only reads untouched 768-dim formal table,
            # then raise mid-rebuild error and verify rollback drops staging & keeps old 768-dim formal table.
            file2_entered = asyncio.Event()
            release_file2 = asyncio.Event()
            local_doc_calls = 0

            async def _failing_local_embed(
                texts: list[str], *, is_query: bool = False
            ) -> list[tuple[float, ...]]:
                nonlocal local_doc_calls
                if is_query:
                    return [tuple(self._make_fixed_dim_vec(t, 512)) for t in texts]
                local_doc_calls += 1
                if local_doc_calls == 1:
                    return [tuple(self._make_fixed_dim_vec(t, 512)) for t in texts]
                file2_entered.set()
                await release_file2.wait()
                raise RuntimeError("simulated mid-rebuild crash")

            kb_rebuild = KnowledgeBase(
                knowledge_dir=kb_dir,
                db_path=db_path,
                embed_fn=_cloud_embed,
                local_embed_fn=_failing_local_embed,
                local_embedding_signature="local:bge-test:512",
            )
            try:
                sync_task = asyncio.create_task(kb_rebuild.sync_index())
                await asyncio.wait_for(file2_entered.wait(), timeout=2.0)

                # During active staging rebuild, formal kb_chunks MUST still be 100% 768-dim (zero mixed dims)
                self.assertEqual(self._chunk_vector_dims(db_path), {768})
                # Concurrent search with 512-dim query smoothly falls back to lexical score without error
                mid_hits = await kb_rebuild.search("Vulture 秃鹫号 TDD", top_k=2, min_score=0.2)
                self.assertTrue(mid_hits)
                self.assertIn("TDD", mid_hits[0].content)

                release_file2.set()
                with self.assertRaises(RuntimeError):
                    await sync_task

                # After mid-rebuild failure: staging tables dropped, old 768-dim formal index preserved intact
                tables = self._list_tables(db_path)
                self.assertNotIn("kb_files_staging", tables)
                self.assertNotIn("kb_chunks_staging", tables)
                self.assertEqual(self._chunk_vector_dims(db_path), {768})
                meta = kb_rebuild.get_index_meta()
                self.assertEqual(
                    meta[META_KEY_EMBEDDING_SIGNATURE], DEFAULT_CLOUD_EMBEDDING_SIGNATURE
                )
                self.assertEqual(meta[META_KEY_INDEX_STATE], INDEX_STATE_READY)
            finally:
                kb_rebuild.close()

            # Old readable index remains fully searchable with cloud embedder
            kb_verify = KnowledgeBase(knowledge_dir=kb_dir, db_path=db_path, embed_fn=_cloud_embed)
            try:
                hits = await kb_verify.search("C2 运输舰跑商", top_k=2, min_score=0.5)
                self.assertTrue(hits)
                self.assertIn("C2", hits[0].content)
            finally:
                kb_verify.close()

    async def test_interrupted_rebuilding_state_recovers_and_dim_mismatch_row_falls_back_to_lexical(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            kb_dir = root / "knowledge"
            kb_dir.mkdir()
            (kb_dir / "sc_salvage.md").write_text(_SAMPLE_MD, encoding="utf-8")
            db_path = root / "knowledge.db"

            async def _local_embed(
                texts: list[str], is_query: bool = False
            ) -> list[tuple[float, ...]]:
                del is_query
                return [tuple(self._make_fixed_dim_vec(t, 512)) for t in texts]

            kb = KnowledgeBase(
                knowledge_dir=kb_dir,
                db_path=db_path,
                local_embed_fn=_local_embed,
                local_embedding_signature="local:bge-test:512",
            )
            try:
                await kb.sync_index()
                # Simulate interrupted previous rebuild with leftover staging tables
                with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                    conn.execute(
                        "UPDATE kb_index_meta SET meta_value = ? WHERE meta_key = ?",
                        (INDEX_STATE_REBUILDING, META_KEY_INDEX_STATE),
                    )
                    conn.execute("CREATE TABLE kb_files_staging (rel_path TEXT PRIMARY KEY)")
                    conn.execute("CREATE TABLE kb_chunks_staging (id INTEGER PRIMARY KEY)")
                    conn.commit()

                stats = await kb.sync_index()
                self.assertEqual(stats.updated_files, 1)
                self.assertEqual(kb.get_index_meta()[META_KEY_INDEX_STATE], INDEX_STATE_READY)
                self.assertNotIn("kb_files_staging", self._list_tables(db_path))

                # Inject a mismatched 768-dim blob into one row and ensure search falls back to lexical safely
                wrong_blob = np.ones(768, dtype=np.float32).tobytes()
                with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                    conn.execute("UPDATE kb_chunks SET embedding = ?", (wrong_blob,))
                    conn.commit()

                hits = await kb.search("Vulture 秃鹫号 RMC TDD", top_k=2, min_score=0.2)
                self.assertTrue(hits)
                self.assertIn("TDD", hits[0].content)
            finally:
                kb.close()

    async def test_local_unavailable_falls_back_to_cloud_and_lexical_and_wiring_forwards_callbacks(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            kb_dir = root / "knowledge"
            kb_dir.mkdir()
            (kb_dir / "sc_salvage.md").write_text(_SAMPLE_MD, encoding="utf-8")

            cloud_calls = 0

            async def _cloud_embed(
                texts: list[str], *, task_type: str = "", output_dim: int = 768
            ) -> list[list[float]]:
                nonlocal cloud_calls
                del task_type
                cloud_calls += 1
                return [self._make_fixed_dim_vec(t, output_dim) for t in texts]

            async def _unavailable_local(texts: list[str], is_query: bool = False) -> None:
                del texts, is_query
                return None

            # 1. Local returns None -> falls back to cloud 768-dim
            db_cloud = root / "kb_cloud_fallback.db"
            kb1 = KnowledgeBase(
                knowledge_dir=kb_dir,
                db_path=db_cloud,
                embed_fn=_cloud_embed,
                local_embed_fn=_unavailable_local,
                local_embedding_signature="local:bge:512",
            )
            try:
                await kb1.sync_index()
                self.assertGreater(cloud_calls, 0)
                self.assertEqual(self._chunk_vector_dims(db_cloud), {768})
                hits = await kb1.search("Vulture 秃鹫号", top_k=2, min_score=0.5)
                self.assertTrue(hits)
            finally:
                kb1.close()

            # 2. Both local and cloud unavailable -> falls back to lexical
            db_lex = root / "kb_lex_fallback.db"
            kb2 = KnowledgeBase(
                knowledge_dir=kb_dir,
                db_path=db_lex,
                embed_fn=None,
                local_embed_fn=_unavailable_local,
                local_embedding_signature="local:bge:512",
            )
            try:
                await kb2.sync_index()
                self.assertEqual(
                    kb2.get_index_meta()[META_KEY_EMBEDDING_SIGNATURE], LEXICAL_ONLY_SIGNATURE
                )
                hits = await kb2.search("Vulture TDD", top_k=2, min_score=0.2)
                self.assertTrue(hits)
            finally:
                kb2.close()

            # 3. SkillWiringDeps & default_skill_registry_factory forward narrow local callbacks
            env_path = root / ".env"
            env_path.write_text("BOT_NAME=测试猫\n", encoding="utf-8")
            cfg = Settings(
                env_path=env_path,
                runtime_dir=root / "runtime",
                logs_dir=root / "logs",
            )
            store = MemoryStore(root / "mem.db")
            try:
                llm_stub = cast(Any, SimpleNamespace(embed_texts=_cloud_embed))
                sig_fn = lambda: "local:wired:512"  # noqa: E731
                deps = SkillWiringDeps(
                    cfg=cfg,
                    llm=llm_stub,
                    memory=store,
                    stickers=StickerManager(root / "stickers"),
                    local_embed_fn=_unavailable_local,
                    local_embedding_signature=sig_fn,
                )
                registry = default_skill_registry_factory(deps)
                guide = registry.get_skill("star_citizen_guide")
                self.assertIsInstance(guide, StarCitizenGuideSkill)
                assert isinstance(guide, StarCitizenGuideSkill)
                self.assertIs(guide.kb._local_embed_fn, _unavailable_local)
                self.assertIs(guide.kb._local_embedding_signature, sig_fn)
                await guide.on_shutdown()
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
