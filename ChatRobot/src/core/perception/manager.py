"""Unified local perception manager aggregating Embedding, OCR, and shared ONNX runtime.

Boundaries:
- Holds ONE shared `LocalOnnxRuntime`, ONE `LocalEmbeddingPlugin`, ONE `LocalOcrPlugin`,
  and a read-only `text_matcher: LocalTextMatcher` bound to local `embed_texts`.
- Provides hot-reload config synchronization (`update_config`) with immediate
  `unload_all()` on disable, idle session reclamation (`unload_if_idle`), bounded
  shutdown (`aclose`), and pure side-effect-free `rerank_deep_memories(...)`.
- ZERO top-level imports of optional ONNX/tokenizers/RapidOCR packages and ZERO DB/LLM I/O.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from core.config_values import (
    LOCAL_EMBEDDING_DEDUP_THRESHOLD_DEFAULT,
    LOCAL_EMBEDDING_LORE_MIN_SCORE_DEFAULT,
    LOCAL_OCR_MIN_CHARS_DEFAULT,
    LOCAL_OCR_MIN_CONFIDENCE_DEFAULT,
    LOCAL_ONNX_COOLDOWN_SECONDS_DEFAULT,
    LOCAL_ONNX_FAILURE_THRESHOLD_DEFAULT,
    LOCAL_ONNX_IDLE_UNLOAD_SECONDS_DEFAULT,
    LOCAL_ONNX_MAX_IN_FLIGHT_DEFAULT,
    LOCAL_ONNX_THREADS_DEFAULT,
    LOCAL_ONNX_TIMEOUT_SECONDS_DEFAULT,
    LocalPerceptionConfig,
)
from core.perception.embedding import EmbeddingBackendLoader, LocalEmbeddingPlugin
from core.perception.ocr import (
    DEFAULT_OCR_MIN_TEXT_AREA_RATIO,
    CropRegion,
    LocalOcrPlugin,
    OcrBackendLoader,
    OcrResult,
)
from core.perception.ocr import (
    should_intercept_cloud_vision as _should_intercept_cloud_vision,
)
from core.perception.runtime import DEFAULT_CLOSE_TIMEOUT_SECONDS, LocalOnnxRuntime
from core.perception.similarity import (
    LocalTextMatcher,
    VectorLike,
    cosine_similarity,
    l2_normalize,
)

# === Deep memory fusion rerank weights (internal sorting only, never injected into Prompt) ===
RERANK_SEMANTIC_WEIGHT: float = 0.65
RERANK_RETENTION_WEIGHT: float = 0.35


def _extract_perception_config(cfg: LocalPerceptionConfig | Any) -> LocalPerceptionConfig:
    """Normalize `Settings`, `LocalPerceptionConfig`, or duck-typed config objects."""
    if isinstance(cfg, LocalPerceptionConfig):
        return cfg
    nested = getattr(cfg, "local_perception_config", None)
    if isinstance(nested, LocalPerceptionConfig):
        return nested
    raw_models_dir = getattr(cfg, "local_models_dir", Path("runtime/models"))
    return LocalPerceptionConfig(
        enable_local_perception=bool(getattr(cfg, "enable_local_perception", False)),
        local_models_dir=Path(raw_models_dir),
        local_onnx_threads=int(getattr(cfg, "local_onnx_threads", LOCAL_ONNX_THREADS_DEFAULT)),
        local_onnx_max_in_flight=int(
            getattr(cfg, "local_onnx_max_in_flight", LOCAL_ONNX_MAX_IN_FLIGHT_DEFAULT)
        ),
        local_onnx_timeout_seconds=float(
            getattr(cfg, "local_onnx_timeout_seconds", LOCAL_ONNX_TIMEOUT_SECONDS_DEFAULT)
        ),
        local_onnx_idle_unload_seconds=int(
            getattr(cfg, "local_onnx_idle_unload_seconds", LOCAL_ONNX_IDLE_UNLOAD_SECONDS_DEFAULT)
        ),
        local_onnx_failure_threshold=int(
            getattr(cfg, "local_onnx_failure_threshold", LOCAL_ONNX_FAILURE_THRESHOLD_DEFAULT)
        ),
        local_onnx_cooldown_seconds=int(
            getattr(cfg, "local_onnx_cooldown_seconds", LOCAL_ONNX_COOLDOWN_SECONDS_DEFAULT)
        ),
        enable_local_embedding=bool(getattr(cfg, "enable_local_embedding", True)),
        local_embedding_dedup_threshold=float(
            getattr(
                cfg,
                "local_embedding_dedup_threshold",
                LOCAL_EMBEDDING_DEDUP_THRESHOLD_DEFAULT,
            )
        ),
        local_embedding_lore_min_score=float(
            getattr(
                cfg,
                "local_embedding_lore_min_score",
                LOCAL_EMBEDDING_LORE_MIN_SCORE_DEFAULT,
            )
        ),
        enable_local_ocr=bool(getattr(cfg, "enable_local_ocr", True)),
        local_ocr_min_confidence=float(
            getattr(cfg, "local_ocr_min_confidence", LOCAL_OCR_MIN_CONFIDENCE_DEFAULT)
        ),
        local_ocr_min_chars=int(getattr(cfg, "local_ocr_min_chars", LOCAL_OCR_MIN_CHARS_DEFAULT)),
        local_ocr_skip_cloud_vision=bool(getattr(cfg, "local_ocr_skip_cloud_vision", True)),
    )


def _extract_retention_weight(candidate: Any) -> float:
    raw = getattr(candidate, "retention_weight", 0.0)
    if isinstance(raw, bool):
        return 0.0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(val) or val <= 0.0:
        return 0.0
    return val


def _lookup_candidate_embedding(
    candidate: Any,
    index: int,
    candidate_embeddings: Sequence[VectorLike | None] | Mapping[Any, VectorLike | None],
) -> VectorLike | None:
    if isinstance(candidate_embeddings, Mapping):
        cand_id = getattr(candidate, "id", None)
        if cand_id is not None and cand_id in candidate_embeddings:
            return candidate_embeddings[cand_id]
        try:
            if candidate in candidate_embeddings:
                return candidate_embeddings[candidate]
        except TypeError:
            pass
        content = getattr(candidate, "content", None)
        if isinstance(content, str) and content in candidate_embeddings:
            return candidate_embeddings[content]
        summary = getattr(candidate, "summary", None)
        if isinstance(summary, str) and summary in candidate_embeddings:
            return candidate_embeddings[summary]
        return None
    if 0 <= index < len(candidate_embeddings):
        return candidate_embeddings[index]
    return None


def rerank_deep_memories[T](
    candidates: Sequence[T],
    *,
    query_embedding: VectorLike | None,
    candidate_embeddings: Sequence[VectorLike | None] | Mapping[Any, VectorLike | None] | None,
    limit: int = 3,
    semantic_weight: float = RERANK_SEMANTIC_WEIGHT,
    retention_weight: float = RERANK_RETENTION_WEIGHT,
) -> tuple[T, ...]:
    """Side-effect-free fusion reranker for private `deep_memories` candidates.

    Computes `score = 0.65 * cosine_similarity + 0.35 * normalized_retention_weight`
    with deterministic tie-break by original input order. Never mutates candidates or
    injects weights into text. Falls back 100% to `tuple(candidates[:limit])` when
    embeddings are absent, malformed, or mismatched.
    """
    max_items = max(0, int(limit))
    if max_items == 0 or not candidates:
        return ()

    if query_embedding is None or candidate_embeddings is None:
        return tuple(candidates[:max_items])
    if isinstance(candidate_embeddings, (str, bytes)):
        return tuple(candidates[:max_items])

    query_unit = l2_normalize(query_embedding)
    if query_unit is None:
        return tuple(candidates[:max_items])

    if not isinstance(candidate_embeddings, Mapping) and len(candidate_embeddings) != len(
        candidates
    ):
        return tuple(candidates[:max_items])

    q_dim = len(query_unit)
    normalized_vecs: list[tuple[float, ...] | None] = []
    valid_vec_count = 0
    for idx, cand in enumerate(candidates):
        raw_vec = _lookup_candidate_embedding(cand, idx, candidate_embeddings)
        unit = l2_normalize(raw_vec) if raw_vec is not None else None
        if unit is not None and len(unit) == q_dim:
            normalized_vecs.append(unit)
            valid_vec_count += 1
        else:
            normalized_vecs.append(None)

    if valid_vec_count == 0:
        return tuple(candidates[:max_items])

    raw_weights = [_extract_retention_weight(cand) for cand in candidates]
    max_weight = max(raw_weights, default=0.0)
    if max_weight > 1.0:
        norm_weights = [w / max_weight for w in raw_weights]
    else:
        norm_weights = [min(1.0, w) for w in raw_weights]

    scored: list[tuple[float, int, T]] = []
    for idx, (cand, cand_unit, norm_w) in enumerate(
        zip(candidates, normalized_vecs, norm_weights, strict=True)
    ):
        cos = cosine_similarity(query_unit, cand_unit) if cand_unit is not None else 0.0
        score = (semantic_weight * cos) + (retention_weight * norm_w)
        scored.append((score, idx, cand))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return tuple(item[2] for item in scored[:max_items])


class LocalPerceptionManager:
    """Unified facade owning a single shared `LocalOnnxRuntime`, Embedding, OCR, and matcher."""

    def __init__(
        self,
        cfg: LocalPerceptionConfig | Any,
        *,
        embedding_backend_loader: EmbeddingBackendLoader | None = None,
        ocr_backend_loader: OcrBackendLoader | None = None,
        embedding_unloader: Callable[[Any], None] | None = None,
        ocr_unloader: Callable[[Any], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        lp_cfg = _extract_perception_config(cfg)
        self._lock = threading.Lock()
        self._config: LocalPerceptionConfig = lp_cfg

        self._runtime = LocalOnnxRuntime(
            intra_op_num_threads=lp_cfg.local_onnx_threads,
            max_in_flight=lp_cfg.local_onnx_max_in_flight,
            timeout_seconds=lp_cfg.local_onnx_timeout_seconds,
            idle_unload_seconds=lp_cfg.local_onnx_idle_unload_seconds,
            failure_threshold=lp_cfg.local_onnx_failure_threshold,
            cooldown_seconds=lp_cfg.local_onnx_cooldown_seconds,
            clock=clock,
        )

        self._embedding = LocalEmbeddingPlugin(
            runtime=self._runtime,
            models_dir=lp_cfg.local_models_dir,
            enabled=lp_cfg.enable_local_perception and lp_cfg.enable_local_embedding,
            backend_loader=embedding_backend_loader,
            unloader=embedding_unloader,
        )
        self._ocr = LocalOcrPlugin(
            runtime=self._runtime,
            models_dir=lp_cfg.local_models_dir,
            enabled=lp_cfg.enable_local_perception and lp_cfg.enable_local_ocr,
            backend_loader=ocr_backend_loader,
            unloader=ocr_unloader,
        )
        self._text_matcher = LocalTextMatcher(embed_fn=self.embed_texts)

    # === Read-only properties ===

    @property
    def config(self) -> LocalPerceptionConfig:
        with self._lock:
            return self._config

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._config.enable_local_perception and not self._runtime.closed

    @property
    def embedding_enabled(self) -> bool:
        with self._lock:
            return (
                self._config.enable_local_perception
                and self._config.enable_local_embedding
                and not self._runtime.closed
            )

    @property
    def ocr_enabled(self) -> bool:
        with self._lock:
            return (
                self._config.enable_local_perception
                and self._config.enable_local_ocr
                and not self._runtime.closed
            )

    @property
    def runtime(self) -> LocalOnnxRuntime:
        return self._runtime

    @property
    def embedding(self) -> LocalEmbeddingPlugin:
        return self._embedding

    @property
    def ocr(self) -> LocalOcrPlugin:
        return self._ocr

    @property
    def text_matcher(self) -> LocalTextMatcher:
        return self._text_matcher

    @property
    def embedding_signature(self) -> str:
        """Return `local:<model_version>:<dim>` when enabled & verified, else `""`."""
        if not self.embedding_enabled:
            return ""
        return self._embedding.embedding_signature

    # === Inference delegates ===

    async def embed_texts(
        self,
        texts: Sequence[str],
        is_query: bool = False,
    ) -> list[tuple[float, ...]] | None:
        """Encode texts using local Embedding when both master & embedding switches are on."""
        if not self.embedding_enabled:
            return None
        return await self._embedding.embed_texts(texts, is_query=is_query)

    async def recognize_image(self, image_bytes: bytes) -> OcrResult | None:
        """Run full-image local OCR when both master & OCR switches are on."""
        if not self.ocr_enabled:
            return None
        return await self._ocr.recognize_image(image_bytes)

    async def recognize_region(
        self,
        image_bytes: bytes,
        region: CropRegion,
    ) -> OcrResult | None:
        """Run region-cropped local OCR when both master & OCR switches are on."""
        if not self.ocr_enabled:
            return None
        return await self._ocr.recognize_region(image_bytes, region)

    def should_intercept_cloud_vision(
        self,
        ocr: OcrResult | None,
        *,
        is_animated: bool = False,
        min_text_area_ratio: float = DEFAULT_OCR_MIN_TEXT_AREA_RATIO,
    ) -> bool:
        """Evaluate cloud Vision interception using current config thresholds."""
        cfg = self.config
        return _should_intercept_cloud_vision(
            ocr,
            is_animated=is_animated,
            min_confidence=cfg.local_ocr_min_confidence,
            min_chars=cfg.local_ocr_min_chars,
            min_text_area_ratio=min_text_area_ratio,
        )

    # === Hot reload, idle reclamation, and bounded shutdown ===

    def update_config(self, cfg: LocalPerceptionConfig | Any) -> None:
        """Hot-update runtime limits and plugin switches; immediately unloads when disabled."""
        new_cfg = _extract_perception_config(cfg)
        with self._lock:
            prev_cfg = self._config
            self._config = new_cfg

        prev_emb_enabled = prev_cfg.enable_local_perception and prev_cfg.enable_local_embedding
        prev_ocr_enabled = prev_cfg.enable_local_perception and prev_cfg.enable_local_ocr
        new_emb_enabled = new_cfg.enable_local_perception and new_cfg.enable_local_embedding
        new_ocr_enabled = new_cfg.enable_local_perception and new_cfg.enable_local_ocr

        self._runtime.update_limits(
            intra_op_num_threads=new_cfg.local_onnx_threads,
            max_in_flight=new_cfg.local_onnx_max_in_flight,
            timeout_seconds=new_cfg.local_onnx_timeout_seconds,
            idle_unload_seconds=new_cfg.local_onnx_idle_unload_seconds,
            failure_threshold=new_cfg.local_onnx_failure_threshold,
            cooldown_seconds=new_cfg.local_onnx_cooldown_seconds,
        )
        self._embedding.update_config(
            enabled=new_emb_enabled,
            models_dir=new_cfg.local_models_dir,
        )
        self._ocr.update_config(
            enabled=new_ocr_enabled,
            models_dir=new_cfg.local_models_dir,
        )

        master_disabled = not new_cfg.enable_local_perception
        sub_disabled = (prev_emb_enabled and not new_emb_enabled) or (
            prev_ocr_enabled and not new_ocr_enabled
        )
        models_dir_changed = new_cfg.local_models_dir != prev_cfg.local_models_dir
        threads_changed = new_cfg.local_onnx_threads != prev_cfg.local_onnx_threads

        if master_disabled or sub_disabled or models_dir_changed or threads_changed:
            self._runtime.unload_all()
        if master_disabled or not new_emb_enabled:
            self._embedding.clear_cache()

    def unload_if_idle(self, now_mono: float | None = None) -> tuple[str, ...]:
        """Reclaim idle ONNX plugin sessions when no inference is in flight."""
        return self._runtime.unload_if_idle(now_mono=now_mono)

    async def aclose(self, timeout: float = DEFAULT_CLOSE_TIMEOUT_SECONDS) -> None:
        """Idempotently clear in-memory caches and close the shared ONNX runtime."""
        self._embedding.clear_cache()
        await self._runtime.aclose(timeout=timeout)


__all__ = [
    "RERANK_RETENTION_WEIGHT",
    "RERANK_SEMANTIC_WEIGHT",
    "LocalPerceptionManager",
    "rerank_deep_memories",
]
