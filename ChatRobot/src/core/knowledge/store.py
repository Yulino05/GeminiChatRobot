"""本地轻量 RAG 知识库引擎（支持 .md / .txt / .pdf、增量向量索引与混合检索，供知识型技能调用）。"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

# 本地知识库支持解析与增量索引的文档扩展名集合
_SUPPORTED_SUFFIXES: set[str] = {".md", ".txt", ".pdf"}
# 关键词回退检索使用的中英文分词正则
_TOKEN_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]*|[\u4e00-\u9fff]+")
# 云端默认 Embedding 输出向量维度
_EMBED_DIM: int = 768
# 单次批量调用 Embedding 接口的最大文本片段数，避免请求超载
_EMBED_BATCH_SIZE: int = 20

META_KEY_EMBEDDING_SIGNATURE: str = "embedding_signature"
META_KEY_INDEX_STATE: str = "index_state"
INDEX_STATE_READY: str = "ready"
INDEX_STATE_REBUILDING: str = "rebuilding"
DEFAULT_CLOUD_EMBEDDING_SIGNATURE: str = f"cloud:default:{_EMBED_DIM}"
LEXICAL_ONLY_SIGNATURE: str = "lexical:none:0"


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
                    buf = (
                        f"{tail}\n{para}".strip()
                        if (tail and len(tail) + len(para) + 1 <= max_chars)
                        else para
                    )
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
        local_embed_fn: Any = None,
        local_embedding_signature: str | Callable[[], str] | None = None,
        cloud_embedding_signature: str = "",
    ) -> None:
        self.knowledge_dir = Path(knowledge_dir)
        self.db_path = Path(db_path)
        self._embed_fn = embed_fn
        self._local_embed_fn = local_embed_fn
        self._local_embedding_signature = local_embedding_signature
        self._cloud_embedding_signature = (
            cloud_embedding_signature.strip() if isinstance(cloud_embedding_signature, str) else ""
        )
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

                CREATE TABLE IF NOT EXISTS kb_index_meta (
                    meta_key TEXT PRIMARY KEY,
                    meta_value TEXT NOT NULL
                );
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

    def get_index_meta(self) -> dict[str, str]:
        """返回 `kb_index_meta` 中的元数据键值快照（如 `embedding_signature`、`index_state`）。"""
        with self._lock:
            rows = self._conn.execute("SELECT meta_key, meta_value FROM kb_index_meta").fetchall()
        return {str(r["meta_key"]): str(r["meta_value"]) for r in rows}

    def _resolve_local_signature(self) -> tuple[bool, str]:
        if self._local_embed_fn is None:
            return False, ""
        sig_spec = self._local_embedding_signature
        if sig_spec is None:
            return True, ""
        if callable(sig_spec):
            try:
                raw = sig_spec()
            except Exception:
                logger.debug("获取本地 Embedding 签名失败，回退云端/关键词", exc_info=True)
                return False, ""
            resolved = str(raw or "").strip()
            return (bool(resolved), resolved)
        resolved = str(sig_spec).strip()
        return (bool(resolved), resolved)

    def _resolve_cloud_signature(self) -> str:
        if self._embed_fn is None:
            return ""
        return self._cloud_embedding_signature or DEFAULT_CLOUD_EMBEDDING_SIGNATURE

    @staticmethod
    def _normalize_vector_float32(vec: Any) -> np.ndarray[Any, Any] | None:
        try:
            arr: np.ndarray[Any, Any] = np.asarray(vec, dtype=np.float32)
        except (TypeError, ValueError):
            return None
        if arr.ndim != 1 or arr.size == 0:
            return None
        if not bool(np.all(np.isfinite(arr))):
            return None
        norm = float(np.linalg.norm(arr))
        if not np.isfinite(norm) or norm <= 0.0:
            return None
        return (arr / norm).astype(np.float32, copy=False)

    async def _invoke_local_embed_fn(
        self,
        texts: list[str],
        *,
        is_query: bool,
    ) -> Any:
        fn = self._local_embed_fn
        if fn is None:
            return None
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            accepts_kw = "is_query" in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            is_pos_only = (
                "is_query" in params
                and params["is_query"].kind is inspect.Parameter.POSITIONAL_ONLY
            )
            if accepts_kw and not is_pos_only:
                return await fn(texts, is_query=is_query)
            return await fn(texts, is_query)
        except (TypeError, ValueError):
            return await fn(texts, is_query=is_query)

    async def _embed_batch_for_provider(
        self,
        provider: str,
        batch: list[str],
        *,
        is_query: bool,
        propagate_errors: bool,
    ) -> list[np.ndarray[Any, Any]] | None:
        if provider == "lexical":
            return None
        try:
            if provider == "local":
                raw_vecs = await self._invoke_local_embed_fn(batch, is_query=is_query)
            elif provider == "cloud":
                if self._embed_fn is None:
                    return None
                task_type = "RETRIEVAL_QUERY" if is_query else "RETRIEVAL_DOCUMENT"
                raw_vecs = await self._embed_fn(
                    batch,
                    task_type=task_type,
                    output_dim=_EMBED_DIM,
                )
            else:
                return None
        except Exception:
            if propagate_errors:
                raise
            logger.debug("知识库 %s Embedding 调用失败，准备降级", provider, exc_info=True)
            return None

        if raw_vecs is None or len(raw_vecs) != len(batch):
            return None

        normalized: list[np.ndarray[Any, Any]] = []
        expected_dim: int | None = None
        for vec in raw_vecs:
            unit = self._normalize_vector_float32(vec)
            if unit is None:
                return None
            if expected_dim is None:
                expected_dim = int(unit.size)
            elif int(unit.size) != expected_dim:
                return None
            normalized.append(unit)
        return normalized

    async def _embed_inputs_strict(
        self,
        provider: str,
        embed_inputs: list[str],
        *,
        first_batch_override: list[np.ndarray[Any, Any]] | None = None,
    ) -> list[bytes | None] | None:
        """对单个文档的所有片段批量计算向量；若向量提供方中途返回空/异常则返回 None 或抛错。"""
        if provider == "lexical":
            return [None] * len(embed_inputs)

        vectors: list[bytes | None] = [None] * len(embed_inputs)
        for start in range(0, len(embed_inputs), _EMBED_BATCH_SIZE):
            batch_vecs: list[np.ndarray[Any, Any]] | None
            if start == 0 and first_batch_override is not None:
                batch_vecs = first_batch_override
            else:
                batch = embed_inputs[start : start + _EMBED_BATCH_SIZE]
                batch_vecs = await self._embed_batch_for_provider(
                    provider,
                    batch,
                    is_query=False,
                    propagate_errors=True,
                )
            if batch_vecs is None or len(batch_vecs) != min(
                _EMBED_BATCH_SIZE, len(embed_inputs) - start
            ):
                return None
            for offset, arr in enumerate(batch_vecs):
                vectors[start + offset] = arr.tobytes()
        return vectors

    @staticmethod
    def _build_embed_inputs(rel: str, raw_chunks: Sequence[tuple[str, str]]) -> list[str]:
        stem = Path(rel).stem
        return [
            f"文档：{stem}\n章节：{heading}\n{body}" if heading else f"文档：{stem}\n{body}"
            for heading, body in raw_chunks
        ]

    def _set_meta_locked(self, key: str, value: str) -> None:
        self._conn.execute(
            """
            INSERT INTO kb_index_meta (meta_key, meta_value)
            VALUES (?, ?)
            ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value
            """,
            (key, value),
        )

    def _drop_staging_tables_locked(self) -> None:
        self._conn.execute("DROP TABLE IF EXISTS kb_chunks_staging;")
        self._conn.execute("DROP TABLE IF EXISTS kb_files_staging;")

    def _prepare_staging_tables_locked(self) -> None:
        self._drop_staging_tables_locked()
        self._conn.execute(
            """
            CREATE TABLE kb_files_staging (
                rel_path TEXT PRIMARY KEY,
                file_sha256 TEXT NOT NULL,
                chunk_count INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL
            );
            """
        )
        self._conn.execute(
            """
            CREATE TABLE kb_chunks_staging (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rel_path TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                heading TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                embedding BLOB
            );
            """
        )
        self._set_meta_locked(META_KEY_INDEX_STATE, INDEX_STATE_REBUILDING)

    def _swap_staging_tables_atomically_locked(self, embedding_signature: str) -> None:
        """在单个 SQLite 事务内原子替换正式表并写入就绪状态，绝不暴露混合维度或空表。"""
        if self._conn.in_transaction:
            self._conn.commit()
        self._conn.execute("BEGIN IMMEDIATE;")
        try:
            self._conn.execute("DELETE FROM kb_chunks;")
            self._conn.execute("DELETE FROM kb_files;")
            self._conn.execute(
                """
                INSERT INTO kb_files (rel_path, file_sha256, chunk_count, updated_at)
                SELECT rel_path, file_sha256, chunk_count, updated_at FROM kb_files_staging;
                """
            )
            self._conn.execute(
                """
                INSERT INTO kb_chunks (rel_path, chunk_index, heading, content, embedding)
                SELECT rel_path, chunk_index, heading, content, embedding FROM kb_chunks_staging
                ORDER BY id ASC;
                """
            )
            self._set_meta_locked(META_KEY_EMBEDDING_SIGNATURE, embedding_signature)
            self._set_meta_locked(META_KEY_INDEX_STATE, INDEX_STATE_READY)
            self._conn.execute("COMMIT;")
        except Exception:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK;")
            raise
        try:
            self._drop_staging_tables_locked()
        except Exception:
            logger.debug("知识库原子切换提交后清理 staging 表失败（已忽略）", exc_info=True)

    def _cleanup_failed_staging_locked(self, restore_state: str) -> None:
        try:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK;")
            self._drop_staging_tables_locked()
            with self._conn:
                if restore_state:
                    self._set_meta_locked(META_KEY_INDEX_STATE, restore_state)
                else:
                    self._conn.execute(
                        "DELETE FROM kb_index_meta WHERE meta_key = ?",
                        (META_KEY_INDEX_STATE,),
                    )
        except Exception:
            logger.debug("清理知识库 staging 临时表时出错", exc_info=True)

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

    async def _load_prepared_file(
        self,
        rel: str,
        file_path: Path,
        sha: str,
    ) -> tuple[str, str, list[tuple[str, str]], list[str]] | None:
        raw_text = await asyncio.to_thread(load_document_text, file_path)
        raw_chunks = chunk_document(raw_text)
        if not raw_chunks:
            logger.warning("知识库文档为空或无法提取文字，已跳过: %s", rel)
            return None
        return rel, sha, raw_chunks, self._build_embed_inputs(rel, raw_chunks)

    async def _resolve_active_provider(
        self,
        sample_batch: list[str] | None,
        *,
        local_active: bool,
        local_sig: str,
        cloud_sig: str,
    ) -> tuple[str, str, list[np.ndarray[Any, Any]] | None]:
        """按 local -> cloud -> lexical 优先级确定本轮同步生效的向量提供方与签名。"""
        if local_active:
            if sample_batch is None:
                return "local", (local_sig or f"local:default:{_EMBED_DIM}"), None
            local_vecs = await self._embed_batch_for_provider(
                "local",
                sample_batch,
                is_query=False,
                propagate_errors=False,
            )
            if local_vecs is not None:
                dim = int(local_vecs[0].size) if local_vecs else _EMBED_DIM
                return "local", (local_sig or f"local:default:{dim}"), local_vecs
            logger.info("本地 Embedding 不可用，知识库索引自动回退云端/关键词模式")

        if self._embed_fn is not None:
            if sample_batch is None:
                return "cloud", cloud_sig, None
            cloud_vecs = await self._embed_batch_for_provider(
                "cloud",
                sample_batch,
                is_query=False,
                propagate_errors=False,
            )
            if cloud_vecs is not None:
                return "cloud", cloud_sig, cloud_vecs
            logger.info("云端 Embedding 返回空结果，知识库索引回退纯关键词模式")

        return "lexical", LEXICAL_ONLY_SIGNATURE, None

    async def _rebuild_via_staging(
        self,
        *,
        disk_files: dict[str, Path],
        disk_hashes: dict[str, str],
        removed_count: int,
        provider: str,
        active_sig: str,
        first_prepared: tuple[str, str, list[tuple[str, str]], list[str]] | None,
        first_batch_vecs: list[np.ndarray[Any, Any]] | None,
        previous_state: str,
    ) -> SyncStats:
        with self._lock, self._conn:
            self._prepare_staging_tables_locked()

        updated_files = 0
        try:
            for rel, file_path in disk_files.items():
                prepared: tuple[str, str, list[tuple[str, str]], list[str]] | None
                if first_prepared is not None and rel == first_prepared[0]:
                    prepared = first_prepared
                    batch_override = first_batch_vecs
                else:
                    prepared = await self._load_prepared_file(rel, file_path, disk_hashes[rel])
                    batch_override = None

                if prepared is None:
                    continue

                _, sha, raw_chunks, embed_inputs = prepared
                vectors = await self._embed_inputs_strict(
                    provider,
                    embed_inputs,
                    first_batch_override=batch_override,
                )
                if vectors is None:
                    raise RuntimeError(
                        f"知识库重建中途向量化失败 (provider={provider}, file={rel})，已中止并保留旧索引"
                    )

                ts = int(time.time())
                with self._lock, self._conn:
                    for idx, ((heading, body), vec_blob) in enumerate(
                        zip(raw_chunks, vectors, strict=True)
                    ):
                        self._conn.execute(
                            """
                            INSERT INTO kb_chunks_staging
                                (rel_path, chunk_index, heading, content, embedding)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (rel, idx, heading, body, vec_blob),
                        )
                    self._conn.execute(
                        """
                        INSERT INTO kb_files_staging
                            (rel_path, file_sha256, chunk_count, updated_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (rel, sha, len(raw_chunks), ts),
                    )
                updated_files += 1
                logger.info("知识库 staging 已索引: %s (%d 段)", rel, len(raw_chunks))

            with self._lock:
                self._swap_staging_tables_atomically_locked(active_sig)
        except Exception:
            with self._lock:
                self._cleanup_failed_staging_locked(previous_state)
            raise

        total_files, total_chunks = self.get_stats()
        return SyncStats(
            total_files=total_files,
            updated_files=updated_files,
            removed_files=removed_count,
            total_chunks=total_chunks,
        )

    async def sync_index(self) -> SyncStats:
        """增量扫描 knowledge/ 目录；签名/维度变化或上次重建中断时通过 staging 表原子切换。"""
        disk_files = await asyncio.to_thread(self._discover_files)

        with self._lock:
            db_rows = self._conn.execute("SELECT rel_path, file_sha256 FROM kb_files").fetchall()
            db_hashes = {str(r["rel_path"]): str(r["file_sha256"]) for r in db_rows}
            meta_rows = self._conn.execute(
                "SELECT meta_key, meta_value FROM kb_index_meta"
            ).fetchall()
            meta = {str(r["meta_key"]): str(r["meta_value"]) for r in meta_rows}
            has_existing_chunks = (
                self._conn.execute("SELECT 1 FROM kb_chunks LIMIT 1").fetchone() is not None
            )
            has_existing_vectors = (
                self._conn.execute(
                    "SELECT 1 FROM kb_chunks WHERE embedding IS NOT NULL LIMIT 1"
                ).fetchone()
                is not None
            )

        stored_sig = meta.get(META_KEY_EMBEDDING_SIGNATURE, "")
        stored_state = meta.get(META_KEY_INDEX_STATE, "")
        removed_paths = [p for p in db_hashes if p not in disk_files]

        disk_hashes: dict[str, str] = {}
        for rel, file_path in disk_files.items():
            file_bytes = await asyncio.to_thread(file_path.read_bytes)
            disk_hashes[rel] = hashlib.sha256(file_bytes).hexdigest()

        local_active, local_sig = self._resolve_local_signature()
        cloud_sig = self._resolve_cloud_signature()

        if local_active:
            expected_sig = local_sig
        elif self._embed_fn is not None:
            expected_sig = cloud_sig
        else:
            expected_sig = LEXICAL_ONLY_SIGNATURE

        changed_rels = [rel for rel, sha in disk_hashes.items() if db_hashes.get(rel) != sha]

        # 快速无变更路径：索引就绪、签名已匹配且磁盘文件无增删改，直接零开销返回
        if (
            stored_state == INDEX_STATE_READY
            and expected_sig
            and stored_sig == expected_sig
            and not removed_paths
            and not changed_rels
        ):
            total_files, total_chunks = self.get_stats()
            return SyncStats(
                total_files=total_files,
                updated_files=0,
                removed_files=0,
                total_chunks=total_chunks,
            )

        # 判定是否可能需要重建，并按需准备首个非空文档用于探测可用提供方（绝不重复向量化）
        likely_rebuild = (
            stored_state == INDEX_STATE_REBUILDING
            or (bool(stored_sig) and bool(expected_sig) and stored_sig != expected_sig)
            or (local_active and not local_sig)
            or (
                not stored_sig
                and has_existing_chunks
                and (has_existing_vectors or local_active or self._embed_fn is not None)
            )
        )
        probe_candidates = list(disk_files.keys()) if likely_rebuild else changed_rels

        first_prepared: tuple[str, str, list[tuple[str, str]], list[str]] | None = None
        for rel in probe_candidates:
            prepared = await self._load_prepared_file(rel, disk_files[rel], disk_hashes[rel])
            if prepared is not None:
                first_prepared = prepared
                break

        sample_batch = first_prepared[3][:_EMBED_BATCH_SIZE] if first_prepared is not None else None
        provider, active_sig, first_batch_vecs = await self._resolve_active_provider(
            sample_batch,
            local_active=local_active,
            local_sig=local_sig,
            cloud_sig=cloud_sig,
        )

        needs_staging_rebuild = (
            stored_state == INDEX_STATE_REBUILDING
            or (bool(stored_sig) and stored_sig != active_sig)
            or (
                not stored_sig
                and has_existing_chunks
                and (has_existing_vectors or provider != "lexical")
            )
        )

        if needs_staging_rebuild:
            restore_state = (
                INDEX_STATE_REBUILDING
                if stored_state == INDEX_STATE_REBUILDING
                else (INDEX_STATE_READY if stored_sig else "")
            )
            return await self._rebuild_via_staging(
                disk_files=disk_files,
                disk_hashes=disk_hashes,
                removed_count=len(removed_paths),
                provider=provider,
                active_sig=active_sig,
                first_prepared=first_prepared,
                first_batch_vecs=first_batch_vecs,
                previous_state=restore_state,
            )

        # 增量路径（当前签名一致或空库首次写入）
        if removed_paths:
            with self._lock, self._conn:
                for rel in removed_paths:
                    self._conn.execute("DELETE FROM kb_chunks WHERE rel_path = ?", (rel,))
                    self._conn.execute("DELETE FROM kb_files WHERE rel_path = ?", (rel,))

        updated_files = 0
        for rel in changed_rels:
            if first_prepared is not None and rel == first_prepared[0]:
                prepared = first_prepared
                batch_override = first_batch_vecs
            else:
                prepared = await self._load_prepared_file(rel, disk_files[rel], disk_hashes[rel])
                batch_override = None

            if prepared is None:
                continue

            _, sha, raw_chunks, embed_inputs = prepared
            vectors = await self._embed_inputs_strict(
                provider,
                embed_inputs,
                first_batch_override=batch_override,
            )
            if vectors is None:
                raise RuntimeError(f"知识库增量向量化失败 (provider={provider}, file={rel})")

            ts = int(time.time())
            with self._lock, self._conn:
                self._conn.execute("DELETE FROM kb_chunks WHERE rel_path = ?", (rel,))
                for idx, ((heading, body), vec_blob) in enumerate(
                    zip(raw_chunks, vectors, strict=True)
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

        with self._lock, self._conn:
            self._set_meta_locked(META_KEY_EMBEDDING_SIGNATURE, active_sig)
            self._set_meta_locked(META_KEY_INDEX_STATE, INDEX_STATE_READY)

        total_files, total_chunks = self.get_stats()
        return SyncStats(
            total_files=total_files,
            updated_files=updated_files,
            removed_files=len(removed_paths),
            total_chunks=total_chunks,
        )

    async def _embed_query_vector(self, cleaned_query: str) -> np.ndarray[Any, Any] | None:
        local_active, _ = self._resolve_local_signature()
        if local_active:
            local_vecs = await self._embed_batch_for_provider(
                "local",
                [cleaned_query],
                is_query=True,
                propagate_errors=False,
            )
            if local_vecs and len(local_vecs) == 1:
                return local_vecs[0]

        if self._embed_fn is not None:
            cloud_vecs = await self._embed_batch_for_provider(
                "cloud",
                [cleaned_query],
                is_query=True,
                propagate_errors=False,
            )
            if cloud_vecs and len(cloud_vecs) == 1:
                return cloud_vecs[0]

        return None

    async def search(
        self,
        query: str,
        *,
        top_k: int = 4,
        min_score: float = 0.58,
    ) -> list[KnowledgeChunk]:
        """混合检索（优先本地 0-Token 语义向量，回退云端语义向量或纯离线关键词）。"""
        cleaned_query = query.strip()
        if not cleaned_query:
            return []

        with self._lock:
            rows = self._conn.execute(
                "SELECT rel_path, heading, content, embedding FROM kb_chunks"
            ).fetchall()
        if not rows:
            return []

        query_vec = await self._embed_query_vector(cleaned_query)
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
                doc_vec: np.ndarray[Any, Any] = np.frombuffer(vec_blob, dtype=np.float32)
                if doc_vec.shape == query_vec.shape and bool(np.all(np.isfinite(doc_vec))):
                    cos = float(np.dot(query_vec, doc_vec))
                    # 语义为主 + 精确关键词小幅加分（提升 SC 飞船型号/错误码命中率）
                    final_score = cos + 0.15 * lex
                else:
                    # 维度不等或向量损坏时平滑退回关键词分值，绝不报错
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
