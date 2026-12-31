"""100% offline unit tests for manifest verification and LocalOnnxRuntime (zero real ONNX)."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from core.perception.manifest import (
    ERR_FILE_MISSING,
    ERR_FILE_SIZE_MISMATCH,
    ERR_INVALID_DIM,
    ERR_INVALID_MODEL_VERSION,
    ERR_INVALID_PLUGIN_ID,
    ERR_INVALID_SHA256_FORMAT,
    ERR_MANIFEST_INVALID_JSON,
    ERR_MANIFEST_INVALID_SCHEMA,
    ERR_MANIFEST_LIMIT_EXCEEDED,
    ERR_MANIFEST_MISSING,
    ERR_MODELS_DIR_MISSING,
    ERR_PATH_TRAVERSAL,
    ERR_PLUGIN_DIR_MISSING,
    ERR_PLUGIN_ID_MISMATCH,
    ERR_SHA256_MISMATCH,
    ERR_UNSUPPORTED_SCHEMA_VERSION,
    MAX_MANIFEST_BYTES,
    MAX_MANIFEST_FILES,
    MAX_SINGLE_FILE_BYTES,
    PLUGIN_BGE_SMALL_ZH,
    PLUGIN_RAPIDOCR_PPOCRV4,
    resolve_verified_file_path,
    verify_models_directory,
    verify_plugin_manifest,
)
from core.perception.runtime import (
    INTER_OP_THREADS,
    WORKER_THREAD_NAME_PREFIX,
    LocalOnnxRuntime,
    clamp_max_in_flight,
    clamp_onnx_threads,
    configure_onnx_session_options,
)

PERCEPTION_SRC_DIR = Path(__file__).resolve().parents[2] / "src" / "core" / "perception"


def _write_plugin_fixture(
    models_dir: Path,
    plugin_id: str,
    files: dict[str, bytes],
    *,
    model_version: str = "test-model-v1",
    dim: int | None = 512,
    max_length: int | None = 512,
    meta_overrides: dict[str, Any] | None = None,
) -> Path:
    plugin_dir = models_dir / plugin_id
    plugin_dir.mkdir(parents=True, exist_ok=True)
    file_entries: list[dict[str, Any]] = []
    for idx, (rel_path, content) in enumerate(files.items()):
        target = plugin_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        file_entries.append(
            {
                "role": "model" if idx == 0 else f"asset_{idx}",
                "path": rel_path,
                "sha256": hashlib.sha256(content).hexdigest(),
                "size_bytes": len(content),
            }
        )
    payload: dict[str, Any] = {
        "schema_version": 1,
        "plugin_id": plugin_id,
        "model_version": model_version,
        "files": file_entries,
    }
    if dim is not None:
        payload["dim"] = dim
    if max_length is not None:
        payload["max_length"] = max_length
    if meta_overrides:
        payload.update(meta_overrides)
    (plugin_dir / "meta.json").write_text(json.dumps(payload), encoding="utf-8")
    return plugin_dir


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self._lock = threading.Lock()
        self._now = initial

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> float:
        with self._lock:
            self._now += seconds
            return self._now


class TestZeroTopLevelOptionalImports(unittest.TestCase):
    def test_perception_modules_have_no_forbidden_or_optional_top_level_imports(self) -> None:
        forbidden = {
            "onnxruntime",
            "tokenizers",
            "rapidocr_onnxruntime",
            "adapters",
            "integrations",
            "tools",
            "google",
        }
        py_files = sorted(PERCEPTION_SRC_DIR.glob("*.py"))
        self.assertTrue(py_files)
        for path in py_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root_pkg = alias.name.split(".")[0]
                        self.assertNotIn(root_pkg, forbidden, msg=f"{path.name}: {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    root_pkg = node.module.split(".")[0]
                    self.assertNotIn(root_pkg, forbidden, msg=f"{path.name}: {node.module}")


class TestManifestVerification(unittest.TestCase):
    def _assert_no_abs_path_leak(self, result: Any, root: Path) -> None:
        serialized = json.dumps(result.to_public_dict(), ensure_ascii=False)
        raw_repr = repr(result)
        for candidate in (str(root), str(root.resolve()), root.resolve().as_posix()):
            self.assertNotIn(candidate, serialized)
            self.assertNotIn(candidate, raw_repr)

    def test_valid_embedding_and_ocr_manifests_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            _write_plugin_fixture(
                models_dir,
                PLUGIN_BGE_SMALL_ZH,
                {"model_int8.onnx": b"onnx-weights-payload", "tokenizer.json": b'{"vocab":{}}'},
                model_version="bge-small-zh-v1.5-int8",
                dim=512,
                max_length=512,
            )
            _write_plugin_fixture(
                models_dir,
                PLUGIN_RAPIDOCR_PPOCRV4,
                {"det/det.onnx": b"det", "rec/rec.onnx": b"rec", "dict.txt": b"a\nb\n"},
                model_version="ppocrv4-mobile-int8",
                dim=None,
                max_length=None,
            )

            emb_res = verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH)
            ocr_res = verify_plugin_manifest(models_dir, PLUGIN_RAPIDOCR_PPOCRV4)

            self.assertTrue(emb_res.ok)
            self.assertEqual(emb_res.status, "ok")
            self.assertEqual(emb_res.dim, 512)
            self.assertEqual(emb_res.file_count, 2)
            self.assertIsNotNone(emb_res.manifest)
            assert emb_res.manifest is not None
            model_entry = emb_res.manifest.get_file_by_role("model")
            self.assertIsNotNone(model_entry)
            assert model_entry is not None
            resolved = resolve_verified_file_path(models_dir, emb_res.manifest, model_entry)
            self.assertIsNotNone(resolved)
            assert resolved is not None
            self.assertEqual(resolved.read_bytes(), b"onnx-weights-payload")

            self.assertTrue(ocr_res.ok)
            self.assertIsNone(ocr_res.dim)
            self.assertEqual(ocr_res.file_count, 3)

            self._assert_no_abs_path_leak(emb_res, Path(tmp))
            self._assert_no_abs_path_leak(ocr_res, Path(tmp))

            batch = verify_models_directory(models_dir)
            self.assertEqual([item.ok for item in batch], [True, True])

    def test_missing_paths_fail_closed_without_leaking_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_models = root / "does_not_exist"
            res_root = verify_plugin_manifest(missing_models, PLUGIN_BGE_SMALL_ZH)
            self.assertFalse(res_root.ok)
            self.assertEqual(res_root.error_category, ERR_MODELS_DIR_MISSING)
            self.assertEqual(res_root.status, "missing")
            self._assert_no_abs_path_leak(res_root, root)

            models_dir = root / "models"
            models_dir.mkdir()
            res_plugin = verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH)
            self.assertEqual(res_plugin.error_category, ERR_PLUGIN_DIR_MISSING)
            self._assert_no_abs_path_leak(res_plugin, root)

            (models_dir / PLUGIN_BGE_SMALL_ZH).mkdir()
            res_meta = verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH)
            self.assertEqual(res_meta.error_category, ERR_MANIFEST_MISSING)
            self._assert_no_abs_path_leak(res_meta, root)

            res_bad_id = verify_plugin_manifest(models_dir, "../escape")
            self.assertEqual(res_bad_id.error_category, ERR_INVALID_PLUGIN_ID)
            self._assert_no_abs_path_leak(res_bad_id, root)

    def test_resource_limits_rejected_with_manifest_limit_exceeded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            plugin_dir = models_dir / PLUGIN_BGE_SMALL_ZH
            plugin_dir.mkdir(parents=True)

            # 1) meta.json > 64 KiB
            (plugin_dir / "meta.json").write_bytes(b" " * (MAX_MANIFEST_BYTES + 1))
            res_oversize = verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH)
            self.assertEqual(res_oversize.error_category, ERR_MANIFEST_LIMIT_EXCEEDED)

            # 2) JSON nesting depth > 8 (and deeply nested anti-RecursionError payload)
            deep_nested = "[" * 10 + "]" * 10
            (plugin_dir / "meta.json").write_text(deep_nested, encoding="utf-8")
            res_depth = verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH)
            self.assertEqual(res_depth.error_category, ERR_MANIFEST_LIMIT_EXCEEDED)

            very_deep = "[" * 2000 + "]" * 2000
            (plugin_dir / "meta.json").write_text(very_deep, encoding="utf-8")
            res_very_deep = verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH)
            self.assertEqual(res_very_deep.error_category, ERR_MANIFEST_LIMIT_EXCEEDED)

            # 3) > 32 files
            too_many_files = [
                {
                    "role": f"f{i}",
                    "path": f"f{i}.bin",
                    "sha256": hashlib.sha256(b"x").hexdigest(),
                    "size_bytes": 1,
                }
                for i in range(MAX_MANIFEST_FILES + 1)
            ]
            (plugin_dir / "meta.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "plugin_id": PLUGIN_BGE_SMALL_ZH,
                        "model_version": "v1",
                        "dim": 512,
                        "files": too_many_files,
                    }
                ),
                encoding="utf-8",
            )
            res_many = verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH)
            self.assertEqual(res_many.error_category, ERR_MANIFEST_LIMIT_EXCEEDED)

            # 4) Single file > 128 MiB declared
            (plugin_dir / "meta.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "plugin_id": PLUGIN_BGE_SMALL_ZH,
                        "model_version": "v1",
                        "dim": 512,
                        "files": [
                            {
                                "role": "model",
                                "path": "big.onnx",
                                "sha256": "a" * 64,
                                "size_bytes": MAX_SINGLE_FILE_BYTES + 1,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            res_single = verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH)
            self.assertEqual(res_single.error_category, ERR_MANIFEST_LIMIT_EXCEEDED)

            # 5) Total declared bytes > 256 MiB across 3 files (each <= 128 MiB)
            chunk_size = 100 * 1024 * 1024
            (plugin_dir / "meta.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "plugin_id": PLUGIN_BGE_SMALL_ZH,
                        "model_version": "v1",
                        "dim": 512,
                        "files": [
                            {
                                "role": f"part_{i}",
                                "path": f"p{i}.onnx",
                                "sha256": "b" * 64,
                                "size_bytes": chunk_size,
                            }
                            for i in range(3)
                        ],
                    }
                ),
                encoding="utf-8",
            )
            res_total = verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH)
            self.assertEqual(res_total.error_category, ERR_MANIFEST_LIMIT_EXCEEDED)

    def test_schema_size_and_sha256_tamper_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            plugin_dir = _write_plugin_fixture(
                models_dir,
                PLUGIN_BGE_SMALL_ZH,
                {"model.onnx": b"abcdef123456"},
                dim=512,
            )

            # Tamper byte without changing file size -> sha256 mismatch
            (plugin_dir / "model.onnx").write_bytes(b"abcdef123457")
            res_hash = verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH)
            self.assertEqual(res_hash.error_category, ERR_SHA256_MISMATCH)

            # Change file size -> size mismatch
            (plugin_dir / "model.onnx").write_bytes(b"short")
            res_size = verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH)
            self.assertEqual(res_size.error_category, ERR_FILE_SIZE_MISMATCH)

            # Missing declared file
            (plugin_dir / "model.onnx").unlink()
            res_missing = verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH)
            self.assertEqual(res_missing.error_category, ERR_FILE_MISSING)

            # Uppercase sha256 rejected
            _write_plugin_fixture(
                models_dir,
                PLUGIN_BGE_SMALL_ZH,
                {"model.onnx": b"ok"},
                meta_overrides={
                    "files": [
                        {
                            "role": "model",
                            "path": "model.onnx",
                            "sha256": hashlib.sha256(b"ok").hexdigest().upper(),
                            "size_bytes": 2,
                        }
                    ]
                },
            )
            res_upper = verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH)
            self.assertEqual(res_upper.error_category, ERR_INVALID_SHA256_FORMAT)

            # Unsupported schema_version (including bool True!)
            _write_plugin_fixture(
                models_dir,
                PLUGIN_BGE_SMALL_ZH,
                {"model.onnx": b"ok"},
                meta_overrides={"schema_version": True},
            )
            self.assertEqual(
                verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH).error_category,
                ERR_UNSUPPORTED_SCHEMA_VERSION,
            )

            # plugin_id mismatch
            _write_plugin_fixture(
                models_dir,
                PLUGIN_BGE_SMALL_ZH,
                {"model.onnx": b"ok"},
                meta_overrides={"plugin_id": "other_plugin"},
            )
            self.assertEqual(
                verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH).error_category,
                ERR_PLUGIN_ID_MISMATCH,
            )

            # Missing dim for embedding plugin & invalid model_version
            _write_plugin_fixture(
                models_dir,
                PLUGIN_BGE_SMALL_ZH,
                {"model.onnx": b"ok"},
                dim=None,
            )
            self.assertEqual(
                verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH).error_category,
                ERR_INVALID_DIM,
            )
            _write_plugin_fixture(
                models_dir,
                PLUGIN_BGE_SMALL_ZH,
                {"model.onnx": b"ok"},
                model_version="   ",
            )
            self.assertEqual(
                verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH).error_category,
                ERR_INVALID_MODEL_VERSION,
            )

            # Invalid JSON and non-object root
            (plugin_dir / "meta.json").write_text("{broken json", encoding="utf-8")
            self.assertEqual(
                verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH).error_category,
                ERR_MANIFEST_INVALID_JSON,
            )
            (plugin_dir / "meta.json").write_text("[]", encoding="utf-8")
            self.assertEqual(
                verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH).error_category,
                ERR_MANIFEST_INVALID_SCHEMA,
            )

    def test_path_traversal_and_symlink_escape_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models_dir = root / "models"
            outside_secret = root / "secret.bin"
            outside_secret.write_bytes(b"top-secret")

            unsafe_paths = [
                "../secret.bin",
                "sub/../../secret.bin",
                "/etc/passwd",
                "\\windows\\system32\\cmd.exe",
                "C:\\evil.onnx",
                "C:evil.onnx",
                "model.onnx:ads",
                "./model.onnx",
                "sub//model.onnx",
                "model.onnx/",
            ]
            for bad_path in unsafe_paths:
                _write_plugin_fixture(
                    models_dir,
                    PLUGIN_BGE_SMALL_ZH,
                    {"placeholder.onnx": b"x"},
                    meta_overrides={
                        "files": [
                            {
                                "role": "model",
                                "path": bad_path,
                                "sha256": hashlib.sha256(b"x").hexdigest(),
                                "size_bytes": 1,
                            }
                        ]
                    },
                )
                res = verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH)
                self.assertFalse(res.ok, msg=f"Should reject {bad_path!r}")
                self.assertEqual(res.error_category, ERR_PATH_TRAVERSAL, msg=bad_path)
                self._assert_no_abs_path_leak(res, root)
                self.assertNotIn(bad_path, res.detail)

            # Symlink escape check: test real symlink when OS permits, plus deterministic mock
            plugin_dir = _write_plugin_fixture(
                models_dir,
                PLUGIN_BGE_SMALL_ZH,
                {"model.onnx": b"top-secret"},
            )
            link_path = plugin_dir / "escape.onnx"
            symlink_created = False
            try:
                os.symlink(outside_secret, link_path)
                symlink_created = True
            except OSError:
                symlink_created = False

            if symlink_created:
                (plugin_dir / "meta.json").write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "plugin_id": PLUGIN_BGE_SMALL_ZH,
                            "model_version": "v1",
                            "dim": 512,
                            "files": [
                                {
                                    "role": "model",
                                    "path": "escape.onnx",
                                    "sha256": hashlib.sha256(b"top-secret").hexdigest(),
                                    "size_bytes": len(b"top-secret"),
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                res_link = verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH)
                self.assertEqual(res_link.error_category, ERR_PATH_TRAVERSAL)
                self._assert_no_abs_path_leak(res_link, root)

            # Deterministic symlink escape test even on restricted Windows privileges
            _write_plugin_fixture(
                models_dir,
                PLUGIN_BGE_SMALL_ZH,
                {"model.onnx": b"top-secret"},
            )
            real_resolve = Path.resolve

            def _fake_escape_resolve(self_path: Path, strict: bool = False) -> Path:
                if self_path.name == "model.onnx":
                    return outside_secret.resolve(strict=True)
                return real_resolve(self_path, strict=strict)

            with patch.object(Path, "resolve", _fake_escape_resolve):
                res_mock_escape = verify_plugin_manifest(models_dir, PLUGIN_BGE_SMALL_ZH)
            self.assertEqual(res_mock_escape.error_category, ERR_PATH_TRAVERSAL)
            self._assert_no_abs_path_leak(res_mock_escape, root)


class TestLocalOnnxRuntime(unittest.IsolatedAsyncioTestCase):
    def test_thread_clamping_and_session_options(self) -> None:
        self.assertEqual(clamp_onnx_threads(0), 1)
        self.assertEqual(clamp_onnx_threads(-5), 1)
        self.assertEqual(clamp_onnx_threads(1), 1)
        self.assertEqual(clamp_onnx_threads(2), 2)
        self.assertEqual(clamp_onnx_threads(8), 2)
        self.assertEqual(clamp_max_in_flight(0), 1)
        self.assertEqual(clamp_max_in_flight(99), 16)

        class _FakeSessionOptions:
            intra_op_num_threads: int = 0
            inter_op_num_threads: int = 0
            execution_mode: str = ""

        opts = configure_onnx_session_options(
            _FakeSessionOptions(),
            intra_op_num_threads=16,
            execution_mode_sequential="ORT_SEQUENTIAL",
        )
        self.assertEqual(opts.intra_op_num_threads, 2)
        self.assertEqual(opts.inter_op_num_threads, INTER_OP_THREADS)
        self.assertEqual(opts.execution_mode, "ORT_SEQUENTIAL")

        rt = LocalOnnxRuntime(intra_op_num_threads=12, max_in_flight=32)
        self.assertEqual(rt.intra_op_num_threads, 2)
        self.assertEqual(rt.inter_op_num_threads, 1)
        self.assertEqual(rt.max_in_flight, 16)

    async def test_lazy_load_single_worker_thread_name_and_session_reuse(self) -> None:
        clock = _FakeClock(100.0)
        rt = LocalOnnxRuntime(intra_op_num_threads=2, clock=clock)
        self.assertFalse(rt.is_loaded("emb"))
        self.assertEqual(rt.get_stats().loaded_plugins, ())

        load_count = 0
        seen_threads: list[str] = []

        def _loader() -> dict[str, int]:
            nonlocal load_count
            load_count += 1
            seen_threads.append(threading.current_thread().name)
            return {"session_id": load_count}

        def _infer(session: dict[str, int]) -> int:
            seen_threads.append(threading.current_thread().name)
            return session["session_id"] * 10

        try:
            r1 = await rt.run("emb", _loader, _infer)
            r2 = await rt.run("emb", _loader, _infer)
            self.assertEqual(r1, 10)
            self.assertEqual(r2, 10)
            self.assertEqual(load_count, 1)
            self.assertTrue(rt.is_loaded("emb"))
            self.assertTrue(
                all(name.startswith(WORKER_THREAD_NAME_PREFIX) for name in seen_threads)
            )
            self.assertEqual(len(set(seen_threads)), 1)
        finally:
            await rt.aclose()

    async def test_max_in_flight_immediate_rejection_and_no_breaker_trip(self) -> None:
        rt = LocalOnnxRuntime(max_in_flight=2, timeout_seconds=2.0, failure_threshold=2)
        entered = threading.Event()
        release = threading.Event()

        def _slow_infer(_session: object) -> str:
            entered.set()
            release.wait(timeout=2.0)
            return "done"

        try:
            t1 = asyncio.create_task(rt.run("p1", lambda: object(), _slow_infer))
            await asyncio.to_thread(entered.wait, 1.0)
            t2 = asyncio.create_task(rt.run("p1", lambda: object(), lambda _s: "second"))
            await asyncio.sleep(0.02)
            self.assertEqual(rt.in_flight, 2)

            start = time.monotonic()
            rejected = await rt.run("p1", lambda: object(), lambda _s: "third")
            elapsed = time.monotonic() - start
            self.assertIsNone(rejected)
            self.assertLess(elapsed, 0.1)
            # Backpressure rejection must not count as plugin failure
            self.assertEqual(rt.get_plugin_snapshot("p1").consecutive_failures, 0)

            release.set()
            res1, res2 = await asyncio.gather(t1, t2)
            self.assertEqual(res1, "done")
            self.assertEqual(res2, "second")
            self.assertEqual(rt.in_flight, 0)
        finally:
            release.set()
            await rt.aclose()

    async def test_timeout_cancel_token_skips_queued_work_and_prevents_slot_leak(self) -> None:
        rt = LocalOnnxRuntime(
            max_in_flight=2,
            timeout_seconds=0.05,
            failure_threshold=10,
        )
        entered = threading.Event()
        release = threading.Event()
        queued_side_effects: list[str] = []

        def _slow_first(_session: object) -> str:
            entered.set()
            release.wait(timeout=2.0)
            return "late"

        def _queued_second(_session: object) -> str:
            queued_side_effects.append("executed")
            return "should-not-run"

        try:
            t1 = asyncio.create_task(rt.run("p1", lambda: object(), _slow_first))
            await asyncio.to_thread(entered.wait, 1.0)
            t2 = asyncio.create_task(rt.run("p1", lambda: object(), _queued_second))

            r1, r2 = await asyncio.gather(t1, t2)
            self.assertIsNone(r1)
            self.assertIsNone(r2)

            # Slot MUST NOT be decremented in coroutine timeout branch while worker is still busy!
            self.assertEqual(rt.in_flight, 2)
            # New request must still see saturation and fast-reject
            self.assertIsNone(await rt.run("p1", lambda: object(), lambda _s: "rejected"))

            # Release slow task -> worker finishes t1, skips cancelled t2 with zero side effects,
            # and decrements in_flight back to 0 in worker finally.
            release.set()
            deadline = time.monotonic() + 2.0
            while rt.in_flight > 0 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)

            self.assertEqual(rt.in_flight, 0)
            self.assertEqual(queued_side_effects, [])

            # Slots recovered: fresh request succeeds cleanly
            r3 = await rt.run("p1", lambda: object(), lambda _s: "ok", timeout_seconds=1.0)
            self.assertEqual(r3, "ok")
        finally:
            release.set()
            await rt.aclose()

    async def test_per_plugin_circuit_breaker_cooldown_and_single_half_open_probe(self) -> None:
        clock = _FakeClock(500.0)
        rt = LocalOnnxRuntime(
            max_in_flight=4,
            timeout_seconds=1.0,
            failure_threshold=3,
            cooldown_seconds=60.0,
            clock=clock,
        )

        def _boom(_session: object) -> str:
            raise RuntimeError("boom")

        try:
            # 3 consecutive failures on plugin_a open breaker for plugin_a only
            for _ in range(3):
                self.assertIsNone(await rt.run("plugin_a", lambda: object(), _boom))

            self.assertTrue(rt.is_breaker_open("plugin_a"))
            self.assertFalse(rt.is_breaker_open("plugin_b"))

            # plugin_b stays unaffected
            self.assertEqual(
                await rt.run("plugin_b", lambda: object(), lambda _s: "healthy"), "healthy"
            )

            # plugin_a fast-rejects during cooldown without calling fn
            called_during_open = 0

            def _should_not_call(_session: object) -> str:
                nonlocal called_during_open
                called_during_open += 1
                return "nope"

            clock.advance(30.0)
            self.assertIsNone(await rt.run("plugin_a", lambda: object(), _should_not_call))
            self.assertEqual(called_during_open, 0)

            # Advance past cooldown -> single-concurrency half-open probe
            clock.advance(31.0)
            probe_entered = threading.Event()
            probe_release = threading.Event()

            def _failing_probe(_session: object) -> str:
                probe_entered.set()
                probe_release.wait(timeout=2.0)
                raise RuntimeError("probe still broken")

            probe_task = asyncio.create_task(rt.run("plugin_a", lambda: object(), _failing_probe))
            await asyncio.to_thread(probe_entered.wait, 1.0)
            self.assertTrue(rt.get_plugin_snapshot("plugin_a").half_open_probe_in_flight)

            # Concurrent second call during active half-open probe MUST be rejected immediately
            concurrent_calls = 0

            def _second_probe(_session: object) -> str:
                nonlocal concurrent_calls
                concurrent_calls += 1
                return "bad"

            self.assertIsNone(await rt.run("plugin_a", lambda: object(), _second_probe))
            self.assertEqual(concurrent_calls, 0)

            # Failing probe re-opens breaker for another cooldown
            probe_release.set()
            self.assertIsNone(await probe_task)
            self.assertTrue(rt.is_breaker_open("plugin_a"))
            self.assertFalse(rt.get_plugin_snapshot("plugin_a").half_open_probe_in_flight)

            # Advance past second cooldown -> successful probe closes breaker & resets failures
            clock.advance(61.0)
            recovered = await rt.run("plugin_a", lambda: object(), lambda _s: "recovered")
            self.assertEqual(recovered, "recovered")
            snap = rt.get_plugin_snapshot("plugin_a")
            self.assertFalse(snap.breaker_open)
            self.assertEqual(snap.consecutive_failures, 0)
            self.assertFalse(snap.half_open_probe_in_flight)
        finally:
            await rt.aclose()

    async def test_unload_if_idle_respects_in_flight_and_runs_on_worker_thread(self) -> None:
        clock = _FakeClock(1000.0)
        rt = LocalOnnxRuntime(idle_unload_seconds=60.0, clock=clock)
        unloaded_threads: list[str] = []
        load_calls = 0

        def _loader() -> str:
            nonlocal load_calls
            load_calls += 1
            return f"sess-{load_calls}"

        def _unloader(_session: str) -> None:
            unloaded_threads.append(threading.current_thread().name)

        try:
            self.assertEqual(
                await rt.run("emb", _loader, lambda s: s, unloader=_unloader),
                "sess-1",
            )
            self.assertTrue(rt.is_loaded("emb"))

            # Not idle long enough
            clock.advance(59.0)
            self.assertEqual(rt.unload_if_idle(), ())
            self.assertTrue(rt.is_loaded("emb"))

            # Busy in-flight task prevents unload_if_idle even if clock > idle_unload_seconds
            entered = threading.Event()
            release = threading.Event()

            def _busy_fn(session: str) -> str:
                entered.set()
                release.wait(timeout=2.0)
                return session

            busy_task = asyncio.create_task(rt.run("emb", _loader, _busy_fn, unloader=_unloader))
            await asyncio.to_thread(entered.wait, 1.0)
            clock.advance(500.0)
            self.assertEqual(rt.unload_if_idle(), ())
            self.assertTrue(rt.is_loaded("emb"))

            release.set()
            self.assertEqual(await busy_task, "sess-1")

            # Now idle beyond threshold with in_flight == 0 -> unloads on worker thread
            clock.advance(61.0)
            unloaded = rt.unload_if_idle()
            self.assertEqual(unloaded, ("emb",))
            self.assertFalse(rt.is_loaded("emb"))
            self.assertEqual(len(unloaded_threads), 1)
            self.assertTrue(unloaded_threads[0].startswith(WORKER_THREAD_NAME_PREFIX))

            # Next call lazily reloads fresh session
            self.assertEqual(
                await rt.run("emb", _loader, lambda s: s, unloader=_unloader),
                "sess-2",
            )
            self.assertEqual(load_calls, 2)
        finally:
            await rt.aclose()

    async def test_unload_all_bumps_generation_and_skips_queued_stale_tasks(self) -> None:
        rt = LocalOnnxRuntime(max_in_flight=4, timeout_seconds=2.0)
        entered = threading.Event()
        release = threading.Event()
        stale_called = False
        unloaded_sessions: list[str] = []
        load_seq = 0

        def _loader() -> str:
            nonlocal load_seq
            load_seq += 1
            return f"gen-sess-{load_seq}"

        def _slow(session: str) -> str:
            entered.set()
            release.wait(timeout=2.0)
            return session

        def _queued_stale(session: str) -> str:
            nonlocal stale_called
            stale_called = True
            return session

        try:
            gen_before = rt.generation
            t1 = asyncio.create_task(
                rt.run("ocr", _loader, _slow, unloader=unloaded_sessions.append)
            )
            await asyncio.to_thread(entered.wait, 1.0)
            t2 = asyncio.create_task(
                rt.run("ocr", _loader, _queued_stale, unloader=unloaded_sessions.append)
            )
            await asyncio.sleep(0.02)

            rt.unload_all()
            self.assertGreater(rt.generation, gen_before)

            release.set()
            await t1
            r2 = await t2
            self.assertIsNone(r2)
            self.assertFalse(stale_called)

            # Wait briefly for worker cleanup to finish
            deadline = time.monotonic() + 2.0
            while rt.is_loaded("ocr") and time.monotonic() < deadline:
                await asyncio.sleep(0.01)

            self.assertFalse(rt.is_loaded("ocr"))
            self.assertEqual(unloaded_sessions, ["gen-sess-1"])

            # Fresh call after unload_all lazily reloads new session
            r3 = await rt.run("ocr", _loader, lambda s: s, unloader=unloaded_sessions.append)
            self.assertEqual(r3, "gen-sess-2")
        finally:
            release.set()
            await rt.aclose()

    async def test_aclose_is_bounded_and_idempotent_even_with_hung_worker(self) -> None:
        rt = LocalOnnxRuntime(max_in_flight=2, timeout_seconds=0.05)
        entered = threading.Event()
        never_released = threading.Event()

        def _hung(_session: object) -> str:
            entered.set()
            never_released.wait(timeout=10.0)
            return "never"

        task = asyncio.create_task(rt.run("emb", lambda: object(), _hung))
        await asyncio.to_thread(entered.wait, 1.0)
        await task  # times out in 0.05s while worker stays hung

        start = time.monotonic()
        await rt.aclose(timeout=0.08)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 0.5)
        self.assertTrue(rt.closed)

        # Idempotent second aclose and immediate rejection of new runs
        await rt.aclose(timeout=0.08)
        self.assertIsNone(await rt.run("emb", lambda: object(), lambda _s: "after-close"))

        # Clean up background hung thread so test process exits promptly
        never_released.set()

    async def test_caller_cancel_while_fn_raises_does_not_trip_breaker(self) -> None:
        rt = LocalOnnxRuntime(failure_threshold=1, cooldown_seconds=300.0, timeout_seconds=2.0)
        entered = threading.Event()
        release = threading.Event()

        def _failing_after_cancel(_session: object) -> str:
            entered.set()
            release.wait(timeout=2.0)
            raise RuntimeError("failed after caller cancelled")

        try:
            task = asyncio.create_task(rt.run("emb", lambda: object(), _failing_after_cancel))
            await asyncio.to_thread(entered.wait, 1.0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            release.set()

            deadline = time.monotonic() + 2.0
            while rt.in_flight > 0 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)

            snap = rt.get_plugin_snapshot("emb")
            self.assertEqual(snap.consecutive_failures, 0)
            self.assertFalse(snap.breaker_open)
        finally:
            release.set()
            await rt.aclose()

    async def test_aclose_timeout_still_unloads_idle_other_plugins(self) -> None:
        rt = LocalOnnxRuntime(max_in_flight=2, timeout_seconds=0.05)
        entered = threading.Event()
        release = threading.Event()
        unloaded: list[str] = []

        # Pre-load an idle second plugin ("ocr")
        self.assertEqual(
            await rt.run("ocr", lambda: "ocr-sess", lambda s: s, unloader=unloaded.append),
            "ocr-sess",
        )
        self.assertTrue(rt.is_loaded("ocr"))

        def _hung(_session: object) -> str:
            entered.set()
            release.wait(timeout=5.0)
            return "done"

        task = asyncio.create_task(
            rt.run("emb", lambda: "emb-sess", _hung, unloader=unloaded.append)
        )
        await asyncio.to_thread(entered.wait, 1.0)
        await task  # times out while worker stays busy on "emb"

        await rt.aclose(timeout=0.05)
        # Idle "ocr" session must be detached immediately even while "emb" is still busy
        self.assertFalse(rt.is_loaded("ocr"))
        ocr_deadline = time.monotonic() + 1.0
        while "ocr-sess" not in unloaded and time.monotonic() < ocr_deadline:
            await asyncio.sleep(0.005)
        self.assertIn("ocr-sess", unloaded)

        release.set()
        deadline = time.monotonic() + 2.0
        while rt.is_loaded("emb") and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        self.assertFalse(rt.is_loaded("emb"))
        self.assertIn("emb-sess", unloaded)


if __name__ == "__main__":
    unittest.main()
