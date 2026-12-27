"""本地轻量 RAG 知识库引擎（支持 .md / .txt / .pdf、增量向量索引与混合检索，供知识型技能调用）。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

# 本地知识库支持解析与增量索引的文档扩展名集合
_SUPPORTED_SUFFIXES: set[str] = {".md", ".txt", ".pdf"}
# 关键词回退检索使用的中英文分词正则
_TOKEN_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]*|[\u4e00-\u9fff]+")
# Gemini Embedding 输出向量维度（与 gemini-embedding-001 对齐）
_EMBED_DIM: int = 768
# 单次批量调用 Embedding 接口的最大文本片段数，避免请求超载
_EMBED_BATCH_SIZE: int = 20


@dataclass
class KnowledgeChunk:
    source: str
    heading: str
    content: str
    score: float


@dataclass
class SyncStats:
    total_files: int
    updated_files: int
    removed_files: int
    total_chunks: int


def _read_text_with_fallback(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _extract_pdf_text(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        logger.warning("未安装 pypdf，跳过 PDF 文件: %s", path.name)
        return ""
    try:
        reader = PdfReader(str(path))
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
        return "\n\n".join(p for p in pages if p)
    except Exception as exc:
        logger.warning("解析 PDF 失败 (%s): %s", path.name, exc)
        return ""


def load_document_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return _extract_pdf_text(path)
    if suffix in {".md", ".txt"}:
        return _read_text_with_fallback(path)
    return ""


def chunk_document(
    text: str,
    *,
    max_chars: int = 450,
    overlap_chars: int = 80,
) -> list[tuple[str, str]]:
    """按 Markdown 标题层级与自然段切分文档，返回 [(heading, chunk_text), ...]。"""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return []

    heading_stack: list[tuple[int, str]] = []
    sections: list[tuple[str, list[str]]] = []
    current_heading = ""
    current_lines: list[str] = []

    for line in cleaned.splitlines():
        stripped = line.strip()
        heading_match = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if heading_match:
            if current_lines:
                sections.append((current_heading, current_lines))
                current_lines = []
            level = len(heading_match.group(1))
            title = heading_match.group(2).strip()
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, title))
            current_heading = " > ".join(t for _, t in heading_stack)
        else:
            current_lines.append(line)

    if current_lines:
        sections.append((current_heading, current_lines))

    chunks: list[tuple[str, str]] = []
    for heading, lines in sections:
        body = "\n".join(lines).strip()
        if not body:
            continue
        paragraphs = [p.strip() for p in re.split(r"\n{2,}", body) if p.strip()]
        buf = ""
        for para in paragraphs:
            if len(para) > max_chars:
                if buf:
                    chunks.append((heading, buf))
                    buf = ""
                # 超长段落按字符滑窗切分
                step = max(100, max_chars - overlap_chars)
                for start in range(0, len(para), step):
                    piece = para[start : start + max_chars].strip()
                    if piece:
                        chunks.append((heading, piece))
                continue

            candidate = f"{buf}\n\n{para}" if buf else para
            if len(candidate) <= max_chars:
                buf = candidate
            else:
                if buf:
                    chunks.append((heading, buf))
                    tail = buf[-overlap_chars:].strip() if overlap_chars > 0 else ""
                    buf = f"{tail}\n{para}".strip() if (tail and len(tail) + len(para) + 1 <= max_chars) else para
                else:
                    buf = para
        if buf:
            chunks.append((heading, buf))

    return chunks


def _extract_lexical_terms(text: str) -> set[str]:
    """提取中英文关键词与中文双字切词，兼容星际公民中英混杂术语（如 C2 / Vulture / 秃鹫 / 30k）。"""
    terms: set[str] = set()
    for match in _TOKEN_RE.finditer(text.lower()):
        tok = match.group(0)
        if tok.isascii():
            if len(tok) >= 2:
                terms.add(tok)
        else:
            if len(tok) <= 2:
                terms.add(tok)
            else:
                for i in range(len(tok) - 1):
                    terms.add(tok[i : i + 2])
    return terms


def _lexical_score(query_terms: set[str], doc_text: str) -> float:
    if not query_terms:
        return 0.0
    doc_lower = doc_text.lower()
    hits = sum(1 for term in query_terms if term in doc_lower)
    return hits / len(query_terms)


class KnowledgeBase:
    """基于 SQLite + numpy 余弦相似度 + 关键词加权的本地 RAG 知识库。"""

    def __init__(
        self,
        *,
        knowledge_dir: Path | str,
        db_path: Path | str,
        embed_fn: Any = None,
    ) -> None:
        self.knowledge_dir = Path(knowledge_dir)
        self.db_path = Path(db_path)
        self._embed_fn = embed_fn
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=15.0,
        )
        self._conn.row_factory = sqlite3.Row
        self.init_db()

    def init_db(self) -> None:
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kb_files (
                    rel_path TEXT PRIMARY KEY,
                    file_sha256 TEXT NOT NULL,
                    chunk_count INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kb_chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rel_path TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    heading TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    embedding BLOB
                );

                CREATE INDEX IF NOT EXISTS idx_kb_chunks_path
                    ON kb_chunks (rel_path);
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_stats(self) -> tuple[int, int]:
        """返回 (已索引文档数, 已索引片段数)。"""
        with self._lock:
            f_row = self._conn.execute("SELECT COUNT(*) AS cnt FROM kb_files").fetchone()
            c_row = self._conn.execute("SELECT COUNT(*) AS cnt FROM kb_chunks").fetchone()
        return (int(f_row["cnt"]) if f_row else 0, int(c_row["cnt"]) if c_row else 0)

    def _discover_files(self) -> dict[str, Path]:
        result: dict[str, Path] = {}
        if not self.knowledge_dir.is_dir():
            return result
        for path in sorted(self.knowledge_dir.rglob("*")):
            if not path.is_file():
                continue
            if path.name.lower() == "readme.txt":
                continue
            if any(part.startswith(".") for part in path.relative_to(self.knowledge_dir).parts):
                continue
            if path.suffix.lower() in _SUPPORTED_SUFFIXES:
                rel = path.relative_to(self.knowledge_dir).as_posix()
                result[rel] = path
        return result

    async def sync_index(self) -> SyncStats:
        """增量扫描 knowledge/ 目录，仅对新增或变更的文档重新切分并生成向量。"""
        disk_files = await asyncio.to_thread(self._discover_files)

        with self._lock:
            db_rows = self._conn.execute("SELECT rel_path, file_sha256 FROM kb_files").fetchall()
            db_hashes = {str(r["rel_path"]): str(r["file_sha256"]) for r in db_rows}

        removed_paths = [p for p in db_hashes if p not in disk_files]
        if removed_paths:
            with self._lock, self._conn:
                for rel in removed_paths:
                    self._conn.execute("DELETE FROM kb_chunks WHERE rel_path = ?", (rel,))
                    self._conn.execute("DELETE FROM kb_files WHERE rel_path = ?", (rel,))

        updated_files = 0
        for rel, file_path in disk_files.items():
            file_bytes = await asyncio.to_thread(file_path.read_bytes)
            sha = hashlib.sha256(file_bytes).hexdigest()
            if db_hashes.get(rel) == sha:
                continue

            raw_text = await asyncio.to_thread(load_document_text, file_path)
            raw_chunks = chunk_document(raw_text)
            if not raw_chunks:
                logger.warning("知识库文档为空或无法提取文字，已跳过: %s", rel)
                continue

            # 组装用于向量化的文本（带文件名和标题前缀，大幅提升游戏名词检索命中率）
            embed_inputs = [
                f"文档：{Path(rel).stem}\n章节：{heading}\n{body}" if heading else f"文档：{Path(rel).stem}\n{body}"
                for heading, body in raw_chunks
            ]

            vectors: list[bytes | None] = [None] * len(embed_inputs)
            if self._embed_fn is not None:
                for start in range(0, len(embed_inputs), _EMBED_BATCH_SIZE):
                    batch = embed_inputs[start : start + _EMBED_BATCH_SIZE]
                    batch_vecs = await self._embed_fn(batch, task_type="RETRIEVAL_DOCUMENT", output_dim=_EMBED_DIM)
                    if batch_vecs and len(batch_vecs) == len(batch):
                        for offset, vec in enumerate(batch_vecs):
                            arr = np.asarray(vec, dtype=np.float32)
                            norm = float(np.linalg.norm(arr))
                            if norm > 0:
                                arr = arr / norm
                            vectors[start + offset] = arr.tobytes()

            ts = int(time.time())
            with self._lock, self._conn:
                self._conn.execute("DELETE FROM kb_chunks WHERE rel_path = ?", (rel,))
                for idx, ((heading, body), vec_blob) in enumerate(
                    zip(raw_chunks, vectors, strict=False)
                ):
                    self._conn.execute(
                        """
                        INSERT INTO kb_chunks (rel_path, chunk_index, heading, content, embedding)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (rel, idx, heading, body, vec_blob),
                    )
                self._conn.execute(
                    """
                    INSERT INTO kb_files (rel_path, file_sha256, chunk_count, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(rel_path) DO UPDATE SET
                        file_sha256 = excluded.file_sha256,
                        chunk_count = excluded.chunk_count,
                        updated_at = excluded.updated_at
                    """,
                    (rel, sha, len(raw_chunks), ts),
                )
            updated_files += 1
            logger.info("知识库已索引: %s (%d 段)", rel, len(raw_chunks))

        total_files, total_chunks = self.get_stats()
        return SyncStats(
            total_files=total_files,
            updated_files=updated_files,
            removed_files=len(removed_paths),
            total_chunks=total_chunks,
        )

    async def search(
        self,
        query: str,
        *,
        top_k: int = 4,
        min_score: float = 0.58,
    ) -> list[KnowledgeChunk]:
        """混合检索（语义余弦相似度 + 中英文关键词加权）。"""
        cleaned_query = query.strip()
        if not cleaned_query:
            return []

        with self._lock:
            rows = self._conn.execute(
                "SELECT rel_path, heading, content, embedding FROM kb_chunks"
            ).fetchall()
        if not rows:
            return []

        query_vec: np.ndarray | None = None
        if self._embed_fn is not None:
            vecs = await self._embed_fn([cleaned_query], task_type="RETRIEVAL_QUERY", output_dim=_EMBED_DIM)
            if vecs and len(vecs) == 1:
                arr = np.asarray(vecs[0], dtype=np.float32)
                norm = float(np.linalg.norm(arr))
                if norm > 0:
                    query_vec = arr / norm

        query_terms = _extract_lexical_terms(cleaned_query)
        scored: list[KnowledgeChunk] = []

        for row in rows:
            rel_path = str(row["rel_path"])
            heading = str(row["heading"] or "")
            content = str(row["content"])
            full_for_lex = f"{Path(rel_path).stem} {heading} {content}"
            lex = _lexical_score(query_terms, full_for_lex)

            vec_blob = row["embedding"]
            if query_vec is not None and vec_blob:
                doc_vec = np.frombuffer(vec_blob, dtype=np.float32)
                if doc_vec.shape == query_vec.shape:
                    cos = float(np.dot(query_vec, doc_vec))
                    # 语义为主 + 精确关键词小幅加分（提升 SC 飞船型号/错误码命中率）
                    final_score = cos + 0.15 * lex
                else:
                    final_score = lex
            else:
                # 纯离线关键词回退
                final_score = lex

            if final_score >= min_score:
                scored.append(
                    KnowledgeChunk(
                        source=Path(rel_path).stem,
                        heading=heading,
                        content=content,
                        score=final_score,
                    )
                )

        scored.sort(key=lambda c: c.score, reverse=True)
        return scored[:top_k]

    @staticmethod
    def format_chunks_for_prompt(chunks: list[KnowledgeChunk]) -> str:
        if not chunks:
            return ""
        blocks: list[str] = []
        for idx, c in enumerate(chunks, 1):
            loc = f"{c.source} / {c.heading}" if c.heading else c.source
            blocks.append(f"[{idx}] 来源：{loc}\n{c.content}")
        return "\n\n".join(blocks)
