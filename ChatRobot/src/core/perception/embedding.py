"""Local Chinese embedding plugin (`bge-small-zh` INT8 ONNX) with bounded memory LRU cache.

Boundaries:
- ZERO top-level imports of optional third-party libraries (`onnxruntime`, `tokenizers`).
  They are imported lazily inside `_load_onnx_embedding_backend()` only.
- All model loading and inference MUST execute through `LocalOnnxRuntime.run(...)` and
  fail-closed manifest verification via `verify_plugin_manifest(...)`.
- In-process bounded memory-only LRU cache (default max 2048 entries, key
  `(model_version, is_query, sha256(text))`) NEVER writes private text or vectors to disk.
- Disabled state, missing optional dependencies, invalid/tampered manifests, saturation,
  timeouts, open circuit breaker, or any runtime error silently returns `None`.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import logging
import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from core.perception.manifest import (
    PLUGIN_BGE_SMALL_ZH,
    ManifestVerificationResult,
    ModelManifest,
    resolve_verified_file_path,
    verify_plugin_manifest,
)
from core.perception.runtime import LocalOnnxRuntime, configure_onnx_session_options
from core.perception.similarity import l2_normalize

logger = logging.getLogger(__name__)

# Standard BAAI Chinese retrieval query instruction prefix for bge-small-zh
BGE_ZH_QUERY_PREFIX: str = "为这个句子生成表示以用于检索相关文章："
DEFAULT_EMBEDDING_CACHE_SIZE: int = 2048
DEFAULT_MAX_TOKEN_LENGTH: int = 512

EmbeddingBackendLoader = Callable[[Path, ModelManifest, int], Any]
EmbeddingCacheKey = tuple[str, bool, str]


def _optional_embedding_deps_available() -> bool:
    """Check optional embedding runtime packages without importing them."""
    return (
        importlib.util.find_spec("onnxruntime") is not None
        and importlib.util.find_spec("tokenizers") is not None
    )


def _hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _invoke_backend_encode(
    backend: Any,
    texts: list[str],
) -> Sequence[Sequence[float]] | np.ndarray[Any, Any]:
    encode_method = getattr(backend, "encode", None)
    if callable(encode_method):
        return encode_method(texts)
    if callable(backend):
        return backend(texts)
    raise TypeError("Embedding backend must be callable or expose an encode(texts) method")


def _default_backend_unloader(session: Any) -> None:
    backend = session.backend if isinstance(session, _LoadedEmbeddingSession) else session
    close_fn = getattr(backend, "close", None)
    if callable(close_fn):
        close_fn()


@dataclass(frozen=True)
class _LoadedEmbeddingSession:
    backend: Any
    manifest: ModelManifest


class _OnnxBgeBackend:
    """Thin ONNX Runtime + HuggingFace tokenizers wrapper (loaded strictly on worker thread)."""

    def __init__(
        self,
        *,
        session: Any,
        tokenizer: Any,
        expected_dim: int | None,
    ) -> None:
        self._session = session
        self._tokenizer = tokenizer
        self._expected_dim = expected_dim
        self._input_names: frozenset[str] = frozenset(inp.name for inp in session.get_inputs())

    def encode(self, texts: Sequence[str]) -> list[np.ndarray[Any, Any]]:
        if not texts:
            return []
        encodings = self._tokenizer.encode_batch(list(texts))
        input_ids = np.asarray([enc.ids for enc in encodings], dtype=np.int64)
        attention_mask = np.asarray([enc.attention_mask for enc in encodings], dtype=np.int64)

        feed: dict[str, np.ndarray[Any, Any]] = {}
        if "input_ids" in self._input_names:
            feed["input_ids"] = input_ids
        if "attention_mask" in self._input_names:
            feed["attention_mask"] = attention_mask
        if "token_type_ids" in self._input_names:
            token_type_ids = np.asarray([enc.type_ids for enc in encodings], dtype=np.int64)
            feed["token_type_ids"] = token_type_ids

        outputs = self._session.run(None, feed)
        if not outputs:
            raise RuntimeError("ONNX embedding session returned no outputs")

        raw = np.asarray(outputs[0], dtype=np.float32)
        if raw.ndim == 3:
            # Standard BGE CLS pooling (first token representation)
            if raw.shape[1] < 1:
                raise RuntimeError("ONNX embedding output has empty sequence dimension")
            pooled = raw[:, 0, :]
        elif raw.ndim == 2:
            pooled = raw
        else:
            raise RuntimeError(f"Unexpected ONNX embedding output rank: {raw.ndim}")

        if pooled.shape[0] != len(texts):
            raise RuntimeError(
                f"ONNX embedding batch mismatch: expected {len(texts)}, got {pooled.shape[0]}"
            )
        if self._expected_dim is not None and pooled.shape[1] != self._expected_dim:
            raise RuntimeError(
                f"ONNX embedding dim mismatch: expected {self._expected_dim}, got {pooled.shape[1]}"
            )

        return [pooled[i] for i in range(pooled.shape[0])]

    def close(self) -> None:
        self._session = None
        self._tokenizer = None


def _configure_tokenizer(tokenizers_mod: Any, tokenizer: Any, max_len: int) -> Any:
    """Configure truncation & padding compatibly across `tokenizers` 0.x and 1.x."""
    enable_trunc = getattr(tokenizer, "enable_truncation", None)
    if callable(enable_trunc):
        enable_trunc(max_length=max_len)
        enable_pad = getattr(tokenizer, "enable_padding", None)
        if callable(enable_pad):
            enable_pad(length=None)
        return tokenizer

    trunc_cls = getattr(tokenizers_mod, "Truncation", None)
    if trunc_cls is not None:
        tokenizer.truncation = trunc_cls(max_length=max_len)
    pad_cls = getattr(tokenizers_mod, "Padding", None)
    if pad_cls is not None:
        tokenizer.padding = pad_cls()
    compile_fn = getattr(tokenizer, "compile", None)
    if callable(compile_fn):
        return compile_fn()
    return tokenizer


def _load_onnx_embedding_backend(
    models_dir: Path,
    manifest: ModelManifest,
    intra_op_threads: int,
) -> _OnnxBgeBackend:
    """Lazily import `onnxruntime` and `tokenizers` and load verified local model files."""
    ort: Any = importlib.import_module("onnxruntime")
    tokenizers_mod: Any = importlib.import_module("tokenizers")
    tokenizer_cls: Any = tokenizers_mod.Tokenizer

    model_entry = manifest.get_file_by_role("model")
    tokenizer_entry = manifest.get_file_by_role("tokenizer")
    if model_entry is None or tokenizer_entry is None:
        raise FileNotFoundError(
            "Embedding manifest must declare both 'model' and 'tokenizer' roles"
        )

    model_path = resolve_verified_file_path(models_dir, manifest, model_entry)
    tokenizer_path = resolve_verified_file_path(models_dir, manifest, tokenizer_entry)
    if model_path is None or tokenizer_path is None:
        raise FileNotFoundError("Failed to resolve verified local embedding files")

    sess_opts = ort.SessionOptions()
    seq_mode = getattr(getattr(ort, "ExecutionMode", None), "ORT_SEQUENTIAL", None)
    configure_onnx_session_options(
        sess_opts,
        intra_op_num_threads=intra_op_threads,
        execution_mode_sequential=seq_mode,
    )
    session = ort.InferenceSession(
        str(model_path),
        sess_options=sess_opts,
        providers=["CPUExecutionProvider"],
    )

    raw_tokenizer = tokenizer_cls.from_file(str(tokenizer_path))
    max_len = manifest.max_length or DEFAULT_MAX_TOKEN_LENGTH
    tokenizer = _configure_tokenizer(tokenizers_mod, raw_tokenizer, max_len)

    return _OnnxBgeBackend(
        session=session,
        tokenizer=tokenizer,
        expected_dim=manifest.dim,
    )


class LocalEmbeddingPlugin:
    """Controlled local Chinese embedding plugin (`bge-small-zh` INT8 ONNX).

    All loading and inference run through `LocalOnnxRuntime.run(plugin_id, ...)` with
    fail-closed manifest verification and an in-process bounded memory-only LRU cache.
    """

    def __init__(
        self,
        *,
        runtime: LocalOnnxRuntime,
        models_dir: Path | str,
        enabled: bool = True,
        use_query_prefix: bool = True,
        query_prefix: str = BGE_ZH_QUERY_PREFIX,
        cache_max_size: int = DEFAULT_EMBEDDING_CACHE_SIZE,
        plugin_id: str = PLUGIN_BGE_SMALL_ZH,
        backend_loader: EmbeddingBackendLoader | None = None,
        unloader: Callable[[Any], None] | None = None,
    ) -> None:
        self._runtime = runtime
        self._models_dir = Path(models_dir)
        self._enabled = bool(enabled)
        self._use_query_prefix = bool(use_query_prefix)
        self._query_prefix = str(query_prefix)
        self._cache_max_size = max(0, int(cache_max_size))
        self._plugin_id = str(plugin_id)
        self._backend_loader = backend_loader
        self._user_unloader = unloader

        self._state_lock = threading.Lock()
        self._cache: OrderedDict[EmbeddingCacheKey, tuple[float, ...]] = OrderedDict()
        self._verified_manifest: ModelManifest | None = None
        self._last_verification: ManifestVerificationResult | None = None
        self._config_version: int = 0

    # === Configuration & read-only properties ===

    @property
    def plugin_id(self) -> str:
        return self._plugin_id

    @property
    def enabled(self) -> bool:
        with self._state_lock:
            return self._enabled

    @property
    def models_dir(self) -> Path:
        with self._state_lock:
            return self._models_dir

    @property
    def use_query_prefix(self) -> bool:
        with self._state_lock:
            return self._use_query_prefix

    @property
    def cache_max_size(self) -> int:
        with self._state_lock:
            return self._cache_max_size

    @property
    def cache_size(self) -> int:
        with self._state_lock:
            return len(self._cache)

    @property
    def last_verification(self) -> ManifestVerificationResult | None:
        with self._state_lock:
            return self._last_verification

    @property
    def model_version(self) -> str:
        manifest = self._get_or_verify_manifest_if_enabled()
        return manifest.model_version if manifest is not None else ""

    @property
    def dim(self) -> int | None:
        manifest = self._get_or_verify_manifest_if_enabled()
        return manifest.dim if manifest is not None else None

    @property
    def embedding_signature(self) -> str:
        """Return `local:<model_version>:<dim>` when enabled & verified, else `""`."""
        manifest = self._get_or_verify_manifest_if_enabled()
        if manifest is None or manifest.dim is None:
            return ""
        return f"local:{manifest.model_version}:{manifest.dim}"

    def has_backend_dependencies(self) -> bool:
        """Whether an injectable backend or optional ONNX/tokenizers packages are available."""
        return self._backend_loader is not None or _optional_embedding_deps_available()

    def verify_manifest(self) -> ManifestVerificationResult:
        """Run fail-closed manifest verification and cache the verified metadata if valid."""
        with self._state_lock:
            models_dir = self._models_dir
            plugin_id = self._plugin_id
        result = verify_plugin_manifest(models_dir, plugin_id, require_dim=True)
        with self._state_lock:
            self._last_verification = result
            self._verified_manifest = result.manifest if result.ok else None
        return result

    def _get_or_verify_manifest_if_enabled(self) -> ModelManifest | None:
        with self._state_lock:
            if not self._enabled or self._runtime.closed:
                return None
            if not self.has_backend_dependencies():
                return None
            cached = self._verified_manifest
        if cached is not None:
            return cached
        verification = self.verify_manifest()
        return verification.manifest if verification.ok else None

    def update_config(
        self,
        *,
        enabled: bool | None = None,
        models_dir: Path | str | None = None,
        use_query_prefix: bool | None = None,
        query_prefix: str | None = None,
        cache_max_size: int | None = None,
    ) -> None:
        """Hot-update plugin switches, prefix behavior, or in-memory cache bounds."""
        with self._state_lock:
            invalidate_manifest = False
            invalidate_cache = False

            if enabled is not None:
                new_enabled = bool(enabled)
                if not new_enabled and self._enabled:
                    invalidate_cache = True
                self._enabled = new_enabled

            if models_dir is not None:
                new_dir = Path(models_dir)
                if new_dir != self._models_dir:
                    self._models_dir = new_dir
                    invalidate_manifest = True
                    invalidate_cache = True

            if use_query_prefix is not None:
                new_use_prefix = bool(use_query_prefix)
                if new_use_prefix != self._use_query_prefix:
                    self._use_query_prefix = new_use_prefix
                    invalidate_cache = True

            if query_prefix is not None:
                new_prefix = str(query_prefix)
                if new_prefix != self._query_prefix:
                    self._query_prefix = new_prefix
                    invalidate_cache = True

            if cache_max_size is not None:
                self._cache_max_size = max(0, int(cache_max_size))
                while len(self._cache) > self._cache_max_size:
                    self._cache.popitem(last=False)

            if invalidate_manifest:
                self._verified_manifest = None
                self._last_verification = None
            if invalidate_cache:
                self._config_version += 1
                self._cache.clear()

    def clear_cache(self) -> None:
        """Clear all in-memory cached embeddings immediately."""
        with self._state_lock:
            self._config_version += 1
            self._cache.clear()

    # === In-process memory-only LRU helpers ===

    def _cache_get(self, key: EmbeddingCacheKey) -> tuple[float, ...] | None:
        with self._state_lock:
            vec = self._cache.get(key)
            if vec is not None:
                self._cache.move_to_end(key)
            return vec

    def _cache_put_many(
        self,
        items: Sequence[tuple[EmbeddingCacheKey, tuple[float, ...]]],
        *,
        expected_config_version: int,
    ) -> bool:
        with self._state_lock:
            if self._config_version != expected_config_version or not self._enabled:
                return False
            limit = self._cache_max_size
            if limit <= 0:
                return True
            for key, vec in items:
                if key in self._cache:
                    self._cache.move_to_end(key)
                    self._cache[key] = vec
                else:
                    self._cache[key] = vec
                    if len(self._cache) > limit:
                        self._cache.popitem(last=False)
            return True

    # === Public async inference API ===

    async def embed_texts(
        self,
        texts: Sequence[str],
        is_query: bool = False,
    ) -> list[tuple[float, ...]] | None:
        """Encode texts into L2-normalized immutable float tuples via `LocalOnnxRuntime`.

        Accepts `is_query` both positionally (for `LocalTextMatcher.EmbedFn`) and as a
        keyword argument. Returns `None` silently on disabled state, missing deps,
        invalid manifest, saturation, timeout, open circuit breaker, or any error.
        """
        with self._state_lock:
            if not self._enabled or self._runtime.closed:
                return None
            models_dir = self._models_dir
            use_query_prefix = self._use_query_prefix
            query_prefix = self._query_prefix
            cached_manifest = self._verified_manifest
            plugin_id = self._plugin_id
            config_version = self._config_version

        if not self.has_backend_dependencies():
            return None

        if self._runtime.is_breaker_open(plugin_id):
            return None

        text_list = [str(t) for t in texts]
        if not text_list:
            return []

        query_flag = bool(is_query)
        digests = [_hash_text(t) for t in text_list]

        # Fast path: if manifest is already verified and every item hits memory LRU cache,
        # skip touching the worker thread while preserving LRU recency.
        results: list[tuple[float, ...] | None] = [None] * len(text_list)
        missing_unique: list[tuple[str, str]] = []
        missing_digest_to_idx: dict[str, int] = {}

        if cached_manifest is not None:
            model_ver = cached_manifest.model_version
            for idx, (text, digest) in enumerate(zip(text_list, digests, strict=True)):
                hit = self._cache_get((model_ver, query_flag, digest))
                if hit is not None:
                    results[idx] = hit
                elif digest not in missing_digest_to_idx:
                    missing_digest_to_idx[digest] = len(missing_unique)
                    missing_unique.append((text, digest))
            if not missing_unique:
                return [vec for vec in results if vec is not None]
        else:
            for text, digest in zip(text_list, digests, strict=True):
                if digest not in missing_digest_to_idx:
                    missing_digest_to_idx[digest] = len(missing_unique)
                    missing_unique.append((text, digest))

        model_inputs = [
            f"{query_prefix}{text}" if (query_flag and use_query_prefix and query_prefix) else text
            for text, _ in missing_unique
        ]
        intra_threads = self._runtime.intra_op_num_threads
        backend_loader = self._backend_loader
        user_unloader = self._user_unloader

        def _loader() -> _LoadedEmbeddingSession:
            verification = verify_plugin_manifest(models_dir, plugin_id, require_dim=True)
            with self._state_lock:
                self._last_verification = verification
                self._verified_manifest = verification.manifest if verification.ok else None
            if not verification.ok or verification.manifest is None:
                raise RuntimeError(
                    f"Manifest verification failed for '{plugin_id}': {verification.error_category}"
                )
            manifest = verification.manifest
            if backend_loader is not None:
                backend = backend_loader(models_dir, manifest, intra_threads)
            else:
                backend = _load_onnx_embedding_backend(models_dir, manifest, intra_threads)
            if backend is None:
                raise RuntimeError(f"Embedding backend loader returned None for '{plugin_id}'")
            return _LoadedEmbeddingSession(backend=backend, manifest=manifest)

        def _infer(session: _LoadedEmbeddingSession) -> tuple[str, list[tuple[float, ...]]]:
            raw_vectors = _invoke_backend_encode(session.backend, model_inputs)
            if len(raw_vectors) != len(model_inputs):
                raise RuntimeError(
                    f"Embedding output count mismatch: expected {len(model_inputs)}, "
                    f"got {len(raw_vectors)}"
                )
            expected_dim = session.manifest.dim
            normalized_batch: list[tuple[float, ...]] = []
            for raw_vec in raw_vectors:
                unit = l2_normalize(raw_vec)
                if unit is None:
                    raise ValueError("Embedding backend produced empty, zero, or non-finite vector")
                if expected_dim is None:
                    expected_dim = len(unit)
                elif len(unit) != expected_dim:
                    raise ValueError(
                        f"Embedding vector dim mismatch: expected {expected_dim}, got {len(unit)}"
                    )
                normalized_batch.append(unit)
            return session.manifest.model_version, normalized_batch

        def _unload(session: _LoadedEmbeddingSession) -> None:
            if user_unloader is not None:
                user_unloader(session.backend)
            else:
                _default_backend_unloader(session)

        run_outcome = await self._runtime.run(
            plugin_id,
            _loader,
            _infer,
            unloader=_unload,
        )
        if run_outcome is None:
            return None

        resolved_model_ver, computed_vectors = run_outcome
        digest_to_vec: dict[str, tuple[float, ...]] = {}
        cache_entries: list[tuple[EmbeddingCacheKey, tuple[float, ...]]] = []
        for (_, digest), vec in zip(missing_unique, computed_vectors, strict=True):
            digest_to_vec[digest] = vec
            cache_entries.append(((resolved_model_ver, query_flag, digest), vec))

        if not self._cache_put_many(cache_entries, expected_config_version=config_version):
            return None

        final_vectors: list[tuple[float, ...]] = []
        for idx, digest in enumerate(digests):
            existing = results[idx]
            if existing is not None:
                final_vectors.append(existing)
            else:
                computed = digest_to_vec.get(digest)
                if computed is None:
                    return None
                final_vectors.append(computed)
        return final_vectors


__all__ = [
    "BGE_ZH_QUERY_PREFIX",
    "DEFAULT_EMBEDDING_CACHE_SIZE",
    "DEFAULT_MAX_TOKEN_LENGTH",
    "EmbeddingBackendLoader",
    "EmbeddingCacheKey",
    "LocalEmbeddingPlugin",
]
