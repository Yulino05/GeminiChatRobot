"""Offline unit tests for `LocalEmbeddingPlugin` (100% fake backend, zero ONNX deps)."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import math
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import tests  # noqa: F401
from core.perception import (
    BGE_ZH_QUERY_PREFIX,
    ERR_MANIFEST_MISSING,
    ERR_PLUGIN_DIR_MISSING,
    ERR_SHA256_MISMATCH,
    PLUGIN_BGE_SMALL_ZH,
    WORKER_THREAD_NAME_PREFIX,
    LocalEmbeddingPlugin,
    LocalOnnxRuntime,
    LocalTextMatcher,
    ModelManifest,
)

EMBEDDING_SRC_PATH = (
    Path(__file__).resolve().parents[2] / "src" / "core" / "perception" / "embedding.py"
)


def _create_valid_bge_manifest(
    models_dir: Path,
    *,
    model_version: str = "bge-small-zh-test-v1",
    dim: int = 4,
) -> Path:
    plugin_dir = models_dir / PLUGIN_BGE_SMALL_ZH
    plugin_dir.mkdir(parents=True, exist_ok=True)
    model_bytes = b"fake-onnx-bge-model-bytes"
    tok_bytes = b'{"version": "1.0"}'
    model_file = plugin_dir / "model_int8.onnx"
    tok_file = plugin_dir / "tokenizer.json"
    model_file.write_bytes(model_bytes)
    tok_file.write_bytes(tok_bytes)

    manifest_data = {
        "schema_version": 1,
        "plugin_id": PLUGIN_BGE_SMALL_ZH,
        "model_version": model_version,
        "dim": dim,
        "max_length": 128,
        "files": [
            {
                "role": "model",
                "path": "model_int8.onnx",
                "sha256": hashlib.sha256(model_bytes).hexdigest(),
                "size_bytes": len(model_bytes),
            },
            {
                "role": "tokenizer",
                "path": "tokenizer.json",
                "sha256": hashlib.sha256(tok_bytes).hexdigest(),
                "size_bytes": len(tok_bytes),
            },
        ],
    }
    (plugin_dir / "meta.json").write_text(json.dumps(manifest_data), encoding="utf-8")
    return plugin_dir


def _deterministic_vector(text: str, dim: int = 4) -> list[float]:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return [float(digest[i] + 1) for i in range(dim)]


class TestLocalEmbeddingPlugin(unittest.IsolatedAsyncioTestCase):
    def test_zero_top_level_optional_imports(self) -> None:
        tree = ast.parse(EMBEDDING_SRC_PATH.read_text(encoding="utf-8"))
        forbidden = {"onnxruntime", "tokenizers", "rapidocr_onnxruntime"}
        top_level_imports: list[str] = []
        for node in tree.body:
            if isinstance(node, ast.Import):
                top_level_imports.extend(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                top_level_imports.append(node.module.split(".")[0])
        self.assertEqual(set(top_level_imports) & forbidden, set())

    async def test_disabled_plugin_returns_none_and_empty_signature(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            models_dir = Path(td) / "models"
            _create_valid_bge_manifest(models_dir, dim=4)
            loader_calls = 0

            def _loader(mdir: Path, manifest: ModelManifest, threads: int) -> Any:
                nonlocal loader_calls
                loader_calls += 1
                return lambda texts: [_deterministic_vector(t, 4) for t in texts]

            runtime = LocalOnnxRuntime()
            try:
                plugin = LocalEmbeddingPlugin(
                    runtime=runtime,
                    models_dir=models_dir,
                    enabled=False,
                    backend_loader=_loader,
                )
                self.assertFalse(plugin.enabled)
                self.assertEqual(plugin.embedding_signature, "")
                self.assertIsNone(await plugin.embed_texts(["你好"]))
                self.assertEqual(loader_calls, 0)
            finally:
                await runtime.aclose()

    async def test_missing_optional_deps_returns_none_silently(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            models_dir = Path(td) / "models"
            _create_valid_bge_manifest(models_dir, dim=4)
            runtime = LocalOnnxRuntime()
            try:
                plugin = LocalEmbeddingPlugin(
                    runtime=runtime,
                    models_dir=models_dir,
                    enabled=True,
                    backend_loader=None,
                )
                with patch(
                    "core.perception.embedding._optional_embedding_deps_available",
                    return_value=False,
                ):
                    self.assertEqual(plugin.embedding_signature, "")
                    self.assertIsNone(await plugin.embed_texts(["测试文本"]))
            finally:
                await runtime.aclose()

    async def test_missing_and_tampered_manifest_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            models_dir = Path(td) / "models"
            models_dir.mkdir()
            loader_calls = 0

            def _loader(mdir: Path, manifest: ModelManifest, threads: int) -> Any:
                nonlocal loader_calls
                loader_calls += 1
                return lambda texts: [_deterministic_vector(t, 4) for t in texts]

            runtime = LocalOnnxRuntime()
            try:
                # 1. Missing plugin dir & missing manifest
                plugin = LocalEmbeddingPlugin(
                    runtime=runtime,
                    models_dir=models_dir,
                    enabled=True,
                    backend_loader=_loader,
                )
                self.assertEqual(plugin.embedding_signature, "")
                self.assertIsNone(await plugin.embed_texts(["测试"]))
                self.assertEqual(loader_calls, 0)
                assert plugin.last_verification is not None
                self.assertEqual(plugin.last_verification.error_category, ERR_PLUGIN_DIR_MISSING)

                (models_dir / PLUGIN_BGE_SMALL_ZH).mkdir(parents=True, exist_ok=True)
                self.assertIsNone(await plugin.embed_texts(["测试"]))
                self.assertEqual(loader_calls, 0)
                assert plugin.last_verification is not None
                self.assertEqual(plugin.last_verification.error_category, ERR_MANIFEST_MISSING)

                # 2. Tampered model weight (same length, different bytes) fails SHA-256 verification
                plugin_dir = _create_valid_bge_manifest(models_dir, dim=4)
                orig_len = (plugin_dir / "model_int8.onnx").stat().st_size
                (plugin_dir / "model_int8.onnx").write_bytes(b"X" * orig_len)

                runtime2 = LocalOnnxRuntime()
                try:
                    plugin2 = LocalEmbeddingPlugin(
                        runtime=runtime2,
                        models_dir=models_dir,
                        enabled=True,
                        backend_loader=_loader,
                    )
                    self.assertEqual(plugin2.embedding_signature, "")
                    self.assertIsNone(await plugin2.embed_texts(["测试"]))
                    self.assertEqual(loader_calls, 0)
                    assert plugin2.last_verification is not None
                    self.assertEqual(
                        plugin2.last_verification.error_category,
                        ERR_SHA256_MISMATCH,
                    )
                finally:
                    await runtime2.aclose()
            finally:
                await runtime.aclose()

    async def test_query_prefix_l2_norm_worker_thread_and_signature(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            models_dir = Path(td) / "models"
            _create_valid_bge_manifest(models_dir, model_version="bge-small-zh-v1.5-int8", dim=4)

            seen_inputs: list[list[str]] = []
            worker_threads: list[str] = []

            class _FakeBackend:
                def encode(self, texts: list[str]) -> list[list[float]]:
                    worker_threads.append(threading.current_thread().name)
                    seen_inputs.append(list(texts))
                    # Deliberately return non-unit vectors to verify L2 normalization
                    return [
                        [3.0, 4.0, 0.0, 0.0] if "查询" in t else [0.0, 0.0, 5.0, 12.0]
                        for t in texts
                    ]

            runtime = LocalOnnxRuntime(intra_op_num_threads=2)
            try:
                plugin = LocalEmbeddingPlugin(
                    runtime=runtime,
                    models_dir=models_dir,
                    enabled=True,
                    use_query_prefix=True,
                    backend_loader=lambda _m, _man, _t: _FakeBackend(),
                )
                self.assertEqual(plugin.embedding_signature, "local:bge-small-zh-v1.5-int8:4")

                doc_vecs = await plugin.embed_texts(["星际公民文档"], is_query=False)
                assert doc_vecs is not None
                self.assertEqual(len(doc_vecs), 1)
                self.assertIsInstance(doc_vecs[0], tuple)
                self.assertAlmostEqual(math.sqrt(sum(v * v for v in doc_vecs[0])), 1.0, places=6)
                self.assertEqual(seen_inputs[-1], ["星际公民文档"])

                query_vecs = await plugin.embed_texts(["查询打捞攻略"], True)
                assert query_vecs is not None
                self.assertAlmostEqual(query_vecs[0][0], 0.6, places=6)
                self.assertAlmostEqual(query_vecs[0][1], 0.8, places=6)
                self.assertEqual(seen_inputs[-1], [f"{BGE_ZH_QUERY_PREFIX}查询打捞攻略"])
                self.assertTrue(
                    all(name.startswith(WORKER_THREAD_NAME_PREFIX) for name in worker_threads)
                )

                # Disable query prefix via update_config -> cache invalidated & no prefix added
                plugin.update_config(use_query_prefix=False)
                self.assertEqual(plugin.cache_size, 0)
                no_prefix_vecs = await plugin.embed_texts(["查询打捞攻略"], is_query=True)
                assert no_prefix_vecs is not None
                self.assertEqual(seen_inputs[-1], ["查询打捞攻略"])
            finally:
                await runtime.aclose()

    async def test_bounded_memory_lru_cache_hit_eviction_and_zero_disk_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            models_dir = root / "models"
            _create_valid_bge_manifest(models_dir, dim=4)
            files_before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))

            backend_calls: list[list[str]] = []

            def _encode(texts: list[str]) -> list[list[float]]:
                backend_calls.append(list(texts))
                return [_deterministic_vector(t, 4) for t in texts]

            runtime = LocalOnnxRuntime()
            try:
                plugin = LocalEmbeddingPlugin(
                    runtime=runtime,
                    models_dir=models_dir,
                    enabled=True,
                    cache_max_size=2,
                    backend_loader=lambda _m, _man, _t: _encode,
                )

                # Deduplicates within single call and populates LRU (A, B)
                v1 = await plugin.embed_texts(["A", "B", "A"], is_query=False)
                assert v1 is not None
                self.assertEqual(v1[0], v1[2])
                self.assertEqual(len(backend_calls), 1)
                self.assertEqual(backend_calls[0], ["A", "B"])
                self.assertEqual(plugin.cache_size, 2)

                # Full cache hit for "A" -> refreshes "A" recency, zero backend calls
                v_hit = await plugin.embed_texts(["A"], is_query=False)
                assert v_hit is not None
                self.assertEqual(v_hit[0], v1[0])
                self.assertEqual(len(backend_calls), 1)

                # Insert "C" -> evicts LRU "B", keeps "A" and "C"
                v_c = await plugin.embed_texts(["C"], is_query=False)
                assert v_c is not None
                self.assertEqual(plugin.cache_size, 2)
                self.assertEqual(len(backend_calls), 2)

                # "A" still cached, "B" was evicted and triggers backend call
                await plugin.embed_texts(["A"], is_query=False)
                self.assertEqual(len(backend_calls), 2)
                await plugin.embed_texts(["B"], is_query=False)
                self.assertEqual(len(backend_calls), 3)

                # Same text with is_query=True uses distinct cache key
                await plugin.embed_texts(["B"], is_query=True)
                self.assertEqual(len(backend_calls), 4)

                # clear_cache() empties memory cache
                plugin.clear_cache()
                self.assertEqual(plugin.cache_size, 0)

                # Zero disk persistence: no files created anywhere under tmpdir
                files_after = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
                self.assertEqual(files_before, files_after)
            finally:
                await runtime.aclose()

    async def test_timeout_and_circuit_breaker_silent_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            models_dir = Path(td) / "models"
            _create_valid_bge_manifest(models_dir, dim=4)

            now_val = 100.0
            should_fail = True
            call_count = 0

            def _clock() -> float:
                return now_val

            def _flaky_encode(texts: list[str]) -> list[list[float]]:
                nonlocal call_count
                call_count += 1
                if should_fail:
                    time.sleep(0.08)
                return [_deterministic_vector(t, 4) for t in texts]

            runtime = LocalOnnxRuntime(
                timeout_seconds=0.02,
                failure_threshold=2,
                cooldown_seconds=60.0,
                clock=_clock,
            )
            try:
                plugin = LocalEmbeddingPlugin(
                    runtime=runtime,
                    models_dir=models_dir,
                    enabled=True,
                    backend_loader=lambda _m, _man, _t: _flaky_encode,
                )

                # Two timeouts trip the per-plugin circuit breaker
                self.assertIsNone(await plugin.embed_texts(["t1"]))
                await asyncio.sleep(0.10)
                self.assertIsNone(await plugin.embed_texts(["t2"]))
                await asyncio.sleep(0.10)
                self.assertTrue(runtime.is_breaker_open(PLUGIN_BGE_SMALL_ZH, now_mono=now_val))

                # While breaker is open, returns None immediately without calling backend
                before_open = call_count
                self.assertIsNone(await plugin.embed_texts(["t3"]))
                self.assertEqual(call_count, before_open)

                # Advance clock past cooldown and allow half-open probe to succeed
                should_fail = False
                now_val += 61.0
                recovered = await plugin.embed_texts(["t4"])
                self.assertIsNotNone(recovered)
                self.assertFalse(runtime.is_breaker_open(PLUGIN_BGE_SMALL_ZH, now_mono=now_val))
            finally:
                await runtime.aclose()

    async def test_malformed_backend_output_returns_none_and_text_matcher_compat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            models_dir = Path(td) / "models"
            _create_valid_bge_manifest(models_dir, dim=4)

            # Wrong dimension from backend -> silent None
            runtime_bad = LocalOnnxRuntime()
            try:
                bad_plugin = LocalEmbeddingPlugin(
                    runtime=runtime_bad,
                    models_dir=models_dir,
                    enabled=True,
                    backend_loader=lambda _m, _man, _t: lambda texts: [[1.0, 2.0] for _ in texts],
                )
                self.assertIsNone(await bad_plugin.embed_texts(["dim-mismatch"]))
            finally:
                await runtime_bad.aclose()

            # Compatible with LocalTextMatcher (vector mode when enabled, lexical when disabled)
            runtime_ok = LocalOnnxRuntime()
            try:

                def _semantic_backend(texts: list[str]) -> list[list[float]]:
                    out: list[list[float]] = []
                    for text in texts:
                        if "咖啡" in text or "拿铁" in text:
                            out.append([1.0, 0.0, 0.0, 0.0])
                        else:
                            out.append([0.0, 1.0, 0.0, 0.0])
                    return out

                plugin = LocalEmbeddingPlugin(
                    runtime=runtime_ok,
                    models_dir=models_dir,
                    enabled=True,
                    backend_loader=lambda _m, _man, _t: _semantic_backend,
                )
                matcher = LocalTextMatcher(embed_fn=plugin.embed_texts)
                hits = await matcher.match_candidates(
                    "想喝拿铁",
                    [("c1", "手冲咖啡豆"), ("c2", "修理飞船引擎")],
                    top_k=1,
                    min_vector_score=0.8,
                )
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0].item, "c1")
                self.assertEqual(hits[0].match_mode, "vector")

                plugin.update_config(enabled=False)
                fallback_hits = await matcher.match_candidates(
                    "修理飞船引擎",
                    [("c1", "手冲咖啡豆"), ("c2", "修理飞船引擎")],
                    top_k=1,
                    min_lexical_score=0.2,
                )
                self.assertEqual(len(fallback_hits), 1)
                self.assertEqual(fallback_hits[0].item, "c2")
                self.assertEqual(fallback_hits[0].match_mode, "lexical")
            finally:
                await runtime_ok.aclose()

    def test_configure_tokenizer_supports_both_v0_and_v1_apis(self) -> None:
        from types import SimpleNamespace

        from core.perception.embedding import _configure_tokenizer

        # 1) tokenizers 0.x style (enable_truncation / enable_padding)
        v0_calls: list[tuple[str, Any]] = []

        class _V0Tok:
            def enable_truncation(self, *, max_length: int) -> None:
                v0_calls.append(("trunc", max_length))

            def enable_padding(self, *, length: int | None) -> None:
                v0_calls.append(("pad", length))

        v0 = _V0Tok()
        res_v0 = _configure_tokenizer(SimpleNamespace(), v0, 512)
        self.assertIs(res_v0, v0)
        self.assertEqual(v0_calls, [("trunc", 512), ("pad", None)])

        # 2) tokenizers 1.x style (Truncation / Padding + compile())
        compiled_sentinel = object()

        class _V1Tok:
            def __init__(self) -> None:
                self.truncation: Any = None
                self.padding: Any = None

            def compile(self) -> Any:
                return compiled_sentinel

        v1 = _V1Tok()
        fake_mod = SimpleNamespace(
            Truncation=lambda *, max_length: ("Truncation", max_length),
            Padding=lambda: ("Padding",),
        )
        res_v1 = _configure_tokenizer(fake_mod, v1, 256)
        self.assertIs(res_v1, compiled_sentinel)
        self.assertEqual(v1.truncation, ("Truncation", 256))
        self.assertEqual(v1.padding, ("Padding",))


if __name__ == "__main__":
    unittest.main()
