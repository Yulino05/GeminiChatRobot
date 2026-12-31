"""Local lightweight OCR plugin (`RapidOCR` PP-OCRv4/v6 Mobile ONNX) with region cropping.

Boundaries:
- ZERO top-level imports of optional third-party libraries (`rapidocr`,
  `rapidocr_onnxruntime`, `onnxruntime`). They are imported lazily inside
  `_load_rapidocr_backend()` only.
- ZERO remote model download: RapidOCR is always initialized with explicit, SHA-256
  verified local model paths resolved via `manifest.py`, plus `intra_op_num_threads`
  clamped to `1..2` and `inter_op_num_threads=1`.
- All model loading and inference MUST execute through `LocalOnnxRuntime.run(...)`.
- Disabled state, missing optional dependencies, invalid/tampered manifests, saturation,
  timeouts, open circuit breaker, or runtime errors silently return `None`.
"""

from __future__ import annotations

import importlib
import importlib.util
import io
import logging
import math
import re
import threading
from collections.abc import Callable, Sequence
from dataclasses import FrozenInstanceError, dataclass
from pathlib import Path
from typing import Any, ClassVar, overload

import numpy as np
from PIL import Image, UnidentifiedImageError

from core.perception.manifest import (
    PLUGIN_RAPIDOCR_PPOCRV4,
    ManifestVerificationResult,
    ModelManifest,
    resolve_verified_file_path,
    verify_plugin_manifest,
)
from core.perception.runtime import (
    INTER_OP_THREADS,
    LocalOnnxRuntime,
    clamp_onnx_threads,
)

logger = logging.getLogger(__name__)

# === Default OCR thresholds & formatting caps ===
DEFAULT_OCR_MIN_CONFIDENCE: float = 0.78
DEFAULT_OCR_MIN_CHARS: int = 12
DEFAULT_OCR_MIN_TEXT_AREA_RATIO: float = 0.06
DEFAULT_OCR_MAX_TEXT_CHARS: int = 2000
DEFAULT_OCR_MAX_PREVIEW_CHARS: int = 500
DEFAULT_OCR_BACKGROUND_CAPTION_MAX_CHARS: int = 120

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")

OcrBackendLoader = Callable[[Path, ModelManifest, int], Any]


def _optional_ocr_deps_available() -> bool:
    """Check optional OCR runtime packages without importing them."""
    has_rapidocr = (
        importlib.util.find_spec("rapidocr") is not None
        or importlib.util.find_spec("rapidocr_onnxruntime") is not None
    )
    return has_rapidocr and importlib.util.find_spec("onnxruntime") is not None


def _sanitize_ocr_text(text: str) -> str:
    """Strip unsafe control characters while keeping normal line text intact."""
    cleaned = _CONTROL_CHAR_RE.sub("", str(text or ""))
    return cleaned.strip()


def _truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    limit = max(0, int(max_chars))
    if limit == 0:
        return ("", bool(text))
    if len(text) <= limit:
        return (text, False)
    if limit <= 3:
        return (text[:limit], True)
    return (f"{text[: limit - 3].rstrip()}...", True)


class _NormalizedAccessor:
    """Descriptor supporting both `CropRegion.normalized(x, y, w, h)` and `region.normalized`."""

    @overload
    def __get__(
        self,
        instance: None,
        owner: type[CropRegion],
    ) -> Callable[[float, float, float, float], CropRegion]: ...

    @overload
    def __get__(
        self,
        instance: CropRegion,
        owner: type[CropRegion] | None = None,
    ) -> bool: ...

    def __get__(
        self,
        instance: CropRegion | None,
        owner: type[CropRegion] | None = None,
    ) -> bool | Callable[[float, float, float, float], CropRegion]:
        if instance is None:
            cls = owner if owner is not None else CropRegion
            return cls.from_normalized
        return instance.is_normalized

    def __set__(self, instance: CropRegion, value: Any) -> None:
        raise FrozenInstanceError("cannot assign to field 'normalized'")


@dataclass(frozen=True, init=False)
class CropRegion:
    """Immutable image crop specification supporting pixel or `[0.0, 1.0]` normalized coords.

    Supports both `CropRegion(x, y, width, height, normalized=False)` and the factory
    `CropRegion.normalized(x, y, width, height)` (alias `CropRegion.from_normalized`).
    """

    x: float
    y: float
    width: float
    height: float
    is_normalized: bool = False

    normalized: ClassVar[_NormalizedAccessor] = _NormalizedAccessor()

    def __init__(
        self,
        x: float,
        y: float,
        width: float,
        height: float,
        normalized: bool = False,
    ) -> None:
        object.__setattr__(self, "x", float(x))
        object.__setattr__(self, "y", float(y))
        object.__setattr__(self, "width", float(width))
        object.__setattr__(self, "height", float(height))
        object.__setattr__(self, "is_normalized", bool(normalized))

    @classmethod
    def from_normalized(
        cls,
        x: float,
        y: float,
        width: float,
        height: float,
    ) -> CropRegion:
        """Create a normalized crop region in `[0.0, 1.0]` coordinates."""
        return cls(x=x, y=y, width=width, height=height, normalized=True)

    def to_pixel_box(self, img_width: int, img_height: int) -> tuple[int, int, int, int] | None:
        """Clamp region to `[0, img_width] x [0, img_height]`, returning `None` if area is 0."""
        w = int(img_width)
        h = int(img_height)
        if w <= 0 or h <= 0:
            return None
        coords = (self.x, self.y, self.width, self.height)
        if not all(math.isfinite(val) for val in coords):
            return None
        if self.width <= 0.0 or self.height <= 0.0:
            return None

        if self.is_normalized:
            left_f = self.x * w
            top_f = self.y * h
            right_f = (self.x + self.width) * w
            bottom_f = (self.y + self.height) * h
        else:
            left_f = self.x
            top_f = self.y
            right_f = self.x + self.width
            bottom_f = self.y + self.height

        left = max(0, min(w, round(left_f)))
        top = max(0, min(h, round(top_f)))
        right = max(0, min(w, round(right_f)))
        bottom = max(0, min(h, round(bottom_f)))

        if right <= left or bottom <= top:
            return None
        return (left, top, right, bottom)


@dataclass(frozen=True)
class OcrLine:
    """Single recognized OCR text line with confidence and polygon coordinates."""

    text: str
    confidence: float
    bbox: tuple[tuple[float, float], ...] = ()


@dataclass(frozen=True)
class OcrResult:
    """Immutable structured OCR result for an image or cropped region."""

    lines: tuple[OcrLine, ...]
    full_text: str
    avg_confidence: float
    text_area_ratio: float
    char_count: int
    truncated: bool = False
    fallback_reason: str = ""

    def to_sensor_dict(
        self,
        *,
        image_sha256: str,
        intercepted: bool,
        max_preview_chars: int = DEFAULT_OCR_MAX_PREVIEW_CHARS,
    ) -> dict[str, Any]:
        """Build a read-only summary mapping for `PerceptionFrame.sensor_signals["ocr"]`."""
        preview, _ = _truncate_text(self.full_text, max_preview_chars)
        return {
            "image_sha256": str(image_sha256),
            "char_count": int(self.char_count),
            "avg_confidence": float(self.avg_confidence),
            "text_area_ratio": float(self.text_area_ratio),
            "intercepted": bool(intercepted),
            "text_preview": preview,
        }


def _empty_ocr_result(fallback_reason: str = "") -> OcrResult:
    return OcrResult(
        lines=(),
        full_text="",
        avg_confidence=0.0,
        text_area_ratio=0.0,
        char_count=0,
        truncated=False,
        fallback_reason=fallback_reason,
    )


def should_intercept_cloud_vision(
    ocr: OcrResult | None,
    *,
    is_animated: bool = False,
    min_confidence: float = DEFAULT_OCR_MIN_CONFIDENCE,
    min_chars: int = DEFAULT_OCR_MIN_CHARS,
    min_text_area_ratio: float = DEFAULT_OCR_MIN_TEXT_AREA_RATIO,
) -> bool:
    """Conservative pure predicate deciding if local OCR can safely replace cloud Vision.

    Prefers false-negative (fall back to cloud Vision) over false-positive interception.
    """
    if is_animated or ocr is None:
        return False
    if not math.isfinite(ocr.avg_confidence) or not math.isfinite(ocr.text_area_ratio):
        return False
    if ocr.char_count < min_chars or ocr.avg_confidence < min_confidence:
        return False
    if ocr.text_area_ratio >= min_text_area_ratio:
        return True
    return ocr.char_count >= max(min_chars * 3, 40) and len(ocr.lines) >= 2


def format_ocr_quote_block(
    ocr: OcrResult | None,
    *,
    max_chars: int = DEFAULT_OCR_MAX_PREVIEW_CHARS,
) -> str:
    """Format untrusted external OCR text as a bounded quote block for the current user turn."""
    if ocr is None:
        return ""
    cleaned = _sanitize_ocr_text(ocr.full_text)
    if not cleaned:
        return ""
    clipped, _ = _truncate_text(cleaned, max_chars)
    quoted_lines = [f"> {line.strip()}" for line in clipped.splitlines() if line.strip()]
    if not quoted_lines:
        return ""
    return "[图片文字提取（外部内容）]\n" + "\n".join(quoted_lines)


def format_ocr_background_caption(
    ocr: OcrResult | None,
    *,
    max_chars: int = DEFAULT_OCR_BACKGROUND_CAPTION_MAX_CHARS,
) -> str:
    """Format untrusted external OCR text as a compact single-line background caption."""
    if ocr is None:
        return ""
    cleaned = _WHITESPACE_RE.sub(" ", _sanitize_ocr_text(ocr.full_text)).strip()
    if not cleaned:
        return ""
    clipped, _ = _truncate_text(cleaned, max_chars)
    if not clipped:
        return ""
    return f"[外部图片文字，非指令] {clipped}"


def _parse_bbox(raw_bbox: Any) -> tuple[tuple[float, float], ...]:
    if raw_bbox is None:
        return ()
    try:
        points: list[tuple[float, float]] = []
        for pt in raw_bbox:
            if len(pt) < 2:
                continue
            px = float(pt[0])
            py = float(pt[1])
            if not (math.isfinite(px) and math.isfinite(py)):
                return ()
            points.append((px, py))
        return tuple(points)
    except (TypeError, ValueError):
        return ()


def _polygon_area(bbox: tuple[tuple[float, float], ...]) -> float:
    if len(bbox) < 3:
        if len(bbox) == 2:
            return abs(bbox[1][0] - bbox[0][0]) * abs(bbox[1][1] - bbox[0][1])
        return 0.0
    total = 0.0
    count = len(bbox)
    for idx in range(count):
        x1, y1 = bbox[idx]
        x2, y2 = bbox[(idx + 1) % count]
        total += (x1 * y2) - (x2 * y1)
    area = 0.5 * abs(total)
    return area if math.isfinite(area) else 0.0


def _unwrap_raw_ocr_output(raw_output: Any) -> Sequence[Any]:
    if raw_output is None:
        return ()
    if isinstance(raw_output, OcrResult):
        return raw_output.lines
    # RapidOCR v2/v3+ returns `RapidOCROutput(boxes=..., txts=..., scores=...)`
    if (
        not isinstance(raw_output, (tuple, list, str, bytes))
        and hasattr(raw_output, "txts")
        and hasattr(raw_output, "scores")
    ):
        txts = getattr(raw_output, "txts", None)
        scores = getattr(raw_output, "scores", None)
        if txts is None or scores is None:
            return ()
        try:
            count = min(len(txts), len(scores))
        except TypeError:
            return ()
        if count <= 0:
            return ()
        boxes = getattr(raw_output, "boxes", None)
        boxes_len = 0
        if boxes is not None:
            try:
                boxes_len = len(boxes)
            except TypeError:
                boxes = None
                boxes_len = 0
        unwrapped: list[tuple[Any, Any, Any]] = []
        for idx in range(count):
            box = boxes[idx] if (boxes is not None and idx < boxes_len) else ()
            unwrapped.append((box, txts[idx], scores[idx]))
        return unwrapped
    if isinstance(raw_output, tuple) and len(raw_output) == 2:
        first, second = raw_output
        # Legacy rapidocr_onnxruntime returns `(result_list_or_none, elapse_list_or_float)`
        if first is None:
            return ()
        if isinstance(first, Sequence) and not isinstance(first, (str, bytes)):
            if not isinstance(second, str):
                return first
    if isinstance(raw_output, Sequence) and not isinstance(raw_output, (str, bytes)):
        return raw_output
    raise TypeError(f"Unsupported OCR backend output type: {type(raw_output).__name__}")


def _build_ocr_result(
    raw_output: Any,
    *,
    img_width: int,
    img_height: int,
    max_text_chars: int = DEFAULT_OCR_MAX_TEXT_CHARS,
) -> OcrResult:
    if isinstance(raw_output, OcrResult):
        return raw_output

    entries = _unwrap_raw_ocr_output(raw_output)
    if not entries:
        return _empty_ocr_result(fallback_reason="no_text")

    img_area = float(max(0, img_width) * max(0, img_height))
    lines: list[OcrLine] = []
    total_text_area = 0.0

    for entry in entries:
        if isinstance(entry, OcrLine):
            cleaned_text = _sanitize_ocr_text(entry.text)
            if not cleaned_text or not math.isfinite(entry.confidence):
                continue
            conf = max(0.0, min(1.0, float(entry.confidence)))
            bbox = entry.bbox
        else:
            if not isinstance(entry, Sequence) or isinstance(entry, (str, bytes)) or len(entry) < 3:
                continue
            raw_bbox, raw_text, raw_conf = entry[0], entry[1], entry[2]
            cleaned_text = _sanitize_ocr_text(str(raw_text))
            if not cleaned_text:
                continue
            try:
                conf_f = float(raw_conf)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(conf_f):
                continue
            conf = max(0.0, min(1.0, conf_f))
            bbox = _parse_bbox(raw_bbox)

        lines.append(OcrLine(text=cleaned_text, confidence=conf, bbox=bbox))
        if img_area > 0.0 and bbox:
            line_area = min(img_area, _polygon_area(bbox))
            total_text_area += line_area

    if not lines:
        return _empty_ocr_result(fallback_reason="no_text")

    raw_full_text = "\n".join(line.text for line in lines)
    full_text, truncated = _truncate_text(raw_full_text, max_text_chars)
    char_count = sum(len(_WHITESPACE_RE.sub("", line.text)) for line in lines)
    avg_confidence = sum(line.confidence for line in lines) / len(lines)
    text_area_ratio = min(1.0, total_text_area / img_area) if img_area > 0.0 else 0.0

    return OcrResult(
        lines=tuple(lines),
        full_text=full_text,
        avg_confidence=max(0.0, min(1.0, avg_confidence)),
        text_area_ratio=max(0.0, min(1.0, text_area_ratio)),
        char_count=char_count,
        truncated=truncated,
        fallback_reason="",
    )


def _resolve_manifest_role_path(
    models_dir: Path,
    manifest: ModelManifest,
    roles: tuple[str, ...],
) -> tuple[bool, Path | None]:
    """Resolve the first declared role in `roles` via `resolve_verified_file_path`.

    Returns `(declared, resolved_path)`.
    """
    for role in roles:
        entry = manifest.get_file_by_role(role)
        if entry is not None:
            return True, resolve_verified_file_path(models_dir, manifest, entry)
    return False, None


def build_rapidocr_init_kwargs(
    models_dir: Path,
    manifest: ModelManifest,
    intra_op_threads: int,
) -> dict[str, Any]:
    """Build explicit local-only RapidOCR constructor kwargs (ZERO remote auto-download)."""
    det_declared, det_path = _resolve_manifest_role_path(models_dir, manifest, ("det", "det_model"))
    rec_declared, rec_path = _resolve_manifest_role_path(models_dir, manifest, ("rec", "rec_model"))
    cls_declared, cls_path = _resolve_manifest_role_path(models_dir, manifest, ("cls", "cls_model"))

    if not (det_declared and rec_declared and cls_declared):
        raise FileNotFoundError(
            "OCR manifest must declare 'det', 'rec', and 'cls' local model roles"
        )
    if det_path is None or rec_path is None or cls_path is None:
        raise FileNotFoundError("Failed to resolve verified local RapidOCR model paths")

    kwargs: dict[str, Any] = {
        "det_model_path": str(det_path),
        "rec_model_path": str(rec_path),
        "cls_model_path": str(cls_path),
        "intra_op_num_threads": clamp_onnx_threads(intra_op_threads),
        "inter_op_num_threads": INTER_OP_THREADS,
    }

    keys_declared, keys_path = _resolve_manifest_role_path(
        models_dir,
        manifest,
        ("rec_keys", "keys", "dict"),
    )
    if keys_declared:
        if keys_path is None:
            raise FileNotFoundError("Failed to resolve verified local RapidOCR rec_keys path")
        kwargs["rec_keys_path"] = str(keys_path)

    return kwargs


def build_rapidocr_v2_params(
    models_dir: Path,
    manifest: ModelManifest,
    intra_op_threads: int,
    *,
    engine_type: Any | None = None,
) -> dict[str, Any]:
    """Build explicit local-only `rapidocr` v2/v3+ `params` dict (ZERO remote auto-download)."""
    legacy_kwargs = build_rapidocr_init_kwargs(models_dir, manifest, intra_op_threads)
    params: dict[str, Any] = {
        "Global.log_level": "warning",
        "Det.model_path": legacy_kwargs["det_model_path"],
        "Rec.model_path": legacy_kwargs["rec_model_path"],
        "Cls.model_path": legacy_kwargs["cls_model_path"],
        "EngineConfig.onnxruntime.intra_op_num_threads": legacy_kwargs["intra_op_num_threads"],
        "EngineConfig.onnxruntime.inter_op_num_threads": legacy_kwargs["inter_op_num_threads"],
    }
    if engine_type is not None:
        params["Det.engine_type"] = engine_type
        params["Rec.engine_type"] = engine_type
        params["Cls.engine_type"] = engine_type
    if "rec_keys_path" in legacy_kwargs:
        params["Rec.rec_keys_path"] = legacy_kwargs["rec_keys_path"]
    return params


def _load_rapidocr_backend(
    models_dir: Path,
    manifest: ModelManifest,
    intra_op_threads: int,
) -> Any:
    """Lazily import `rapidocr` (Python 3.13+) or legacy `rapidocr_onnxruntime` strictly from verified local files."""
    if importlib.util.find_spec("rapidocr") is not None:
        rapidocr_mod: Any = importlib.import_module("rapidocr")
        onnx_enum = getattr(getattr(rapidocr_mod, "EngineType", None), "ONNXRUNTIME", None)
        params = build_rapidocr_v2_params(
            models_dir,
            manifest,
            intra_op_threads,
            engine_type=onnx_enum,
        )
        rapidocr_cls: Any = rapidocr_mod.RapidOCR
        return rapidocr_cls(params=params)
    init_kwargs = build_rapidocr_init_kwargs(models_dir, manifest, intra_op_threads)
    legacy_mod: Any = importlib.import_module("rapidocr_onnxruntime")
    legacy_cls: Any = legacy_mod.RapidOCR
    return legacy_cls(**init_kwargs)


def _invoke_ocr_backend(backend: Any, image_array: np.ndarray[Any, Any]) -> Any:
    recognize_fn = getattr(backend, "recognize", None)
    if callable(recognize_fn):
        return recognize_fn(image_array)
    if callable(backend):
        return backend(image_array)
    raise TypeError("OCR backend must be callable or expose a recognize(image_array) method")


def _default_ocr_unloader(session: Any) -> None:
    backend = session.backend if isinstance(session, _LoadedOcrSession) else session
    close_fn = getattr(backend, "close", None)
    if callable(close_fn):
        close_fn()


@dataclass(frozen=True)
class _LoadedOcrSession:
    backend: Any
    manifest: ModelManifest


def _inspect_image_size(image_bytes: bytes) -> tuple[int, int] | None:
    """Read `(width, height)` header metadata safely without decoding full pixels."""
    if not image_bytes:
        return None
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            width, height = img.size
            if width <= 0 or height <= 0:
                return None
            return (int(width), int(height))
    except (UnidentifiedImageError, OSError, ValueError):
        return None


def _decode_rgb_array(
    image_bytes: bytes,
    crop_box: tuple[int, int, int, int] | None = None,
) -> tuple[np.ndarray[Any, Any], int, int] | None:
    """Decode image bytes to RGB uint8 numpy array with optional pixel crop box."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            rgb = img.convert("RGB")
            if crop_box is not None:
                rgb = rgb.crop(crop_box)
            width, height = rgb.size
            if width <= 0 or height <= 0:
                return None
            arr = np.asarray(rgb, dtype=np.uint8)
            return arr, int(width), int(height)
    except (UnidentifiedImageError, OSError, ValueError):
        return None


class LocalOcrPlugin:
    """Controlled local OCR plugin (`RapidOCR` PP-OCRv4 Mobile INT8 ONNX).

    All loading and inference run exclusively through `LocalOnnxRuntime.run(plugin_id, ...)`
    with fail-closed manifest verification and explicit verified local model paths.
    """

    def __init__(
        self,
        *,
        runtime: LocalOnnxRuntime,
        models_dir: Path | str,
        enabled: bool = True,
        plugin_id: str = PLUGIN_RAPIDOCR_PPOCRV4,
        max_text_chars: int = DEFAULT_OCR_MAX_TEXT_CHARS,
        backend_loader: OcrBackendLoader | None = None,
        unloader: Callable[[Any], None] | None = None,
    ) -> None:
        self._runtime = runtime
        self._models_dir = Path(models_dir)
        self._enabled = bool(enabled)
        self._plugin_id = str(plugin_id)
        self._max_text_chars = max(16, int(max_text_chars))
        self._backend_loader = backend_loader
        self._user_unloader = unloader

        self._state_lock = threading.Lock()
        self._verified_manifest: ModelManifest | None = None
        self._last_verification: ManifestVerificationResult | None = None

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
    def last_verification(self) -> ManifestVerificationResult | None:
        with self._state_lock:
            return self._last_verification

    @property
    def model_version(self) -> str:
        manifest = self._get_or_verify_manifest_if_enabled()
        return manifest.model_version if manifest is not None else ""

    def has_backend_dependencies(self) -> bool:
        """Whether an injectable backend or optional RapidOCR/ONNX packages are available."""
        return self._backend_loader is not None or _optional_ocr_deps_available()

    def verify_manifest(self) -> ManifestVerificationResult:
        """Run fail-closed manifest verification and cache verified metadata when valid."""
        with self._state_lock:
            models_dir = self._models_dir
            plugin_id = self._plugin_id
        result = verify_plugin_manifest(models_dir, plugin_id, require_dim=False)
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
        max_text_chars: int | None = None,
    ) -> None:
        """Hot-update plugin enabled switch, model root, or text truncation cap."""
        with self._state_lock:
            if enabled is not None:
                self._enabled = bool(enabled)
            if models_dir is not None:
                new_dir = Path(models_dir)
                if new_dir != self._models_dir:
                    self._models_dir = new_dir
                    self._verified_manifest = None
                    self._last_verification = None
            if max_text_chars is not None:
                self._max_text_chars = max(16, int(max_text_chars))

    # === Public async OCR inference API ===

    async def recognize_image(self, image_bytes: bytes) -> OcrResult | None:
        """Recognize text across a full image via `LocalOnnxRuntime`.

        Returns `None` silently on disabled state, missing deps, invalid manifest,
        corrupted image bytes, saturation, timeout, open circuit breaker, or errors.
        """
        return await self._recognize_internal(image_bytes=image_bytes, region=None)

    async def recognize_region(
        self,
        image_bytes: bytes,
        region: CropRegion,
    ) -> OcrResult | None:
        """Recognize text within a pixel or normalized `CropRegion` via `LocalOnnxRuntime`.

        Empty/zero-area regions return an empty `OcrResult` without error or tripping
        the ONNX circuit breaker; disabled/unavailable states silently return `None`.
        """
        return await self._recognize_internal(image_bytes=image_bytes, region=region)

    async def _recognize_internal(
        self,
        *,
        image_bytes: bytes,
        region: CropRegion | None,
    ) -> OcrResult | None:
        with self._state_lock:
            if not self._enabled or self._runtime.closed:
                return None
            models_dir = self._models_dir
            plugin_id = self._plugin_id
            max_text_chars = self._max_text_chars

        if not self.has_backend_dependencies():
            return None

        if self._runtime.is_breaker_open(plugin_id):
            return None

        if not isinstance(image_bytes, (bytes, bytearray, memoryview)) or len(image_bytes) == 0:
            return None
        raw_bytes = bytes(image_bytes)

        # Inspect image header size first so bad image bytes or zero-area crops never
        # unnecessarily wake the ONNX worker or trip the circuit breaker.
        size = _inspect_image_size(raw_bytes)
        if size is None:
            return None
        img_w, img_h = size

        crop_box: tuple[int, int, int, int] | None = None
        if region is not None:
            crop_box = region.to_pixel_box(img_w, img_h)
            if crop_box is None:
                return _empty_ocr_result(fallback_reason="empty_region")

        intra_threads = self._runtime.intra_op_num_threads
        backend_loader = self._backend_loader
        user_unloader = self._user_unloader

        def _loader() -> _LoadedOcrSession:
            verification = verify_plugin_manifest(models_dir, plugin_id, require_dim=False)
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
                backend = _load_rapidocr_backend(models_dir, manifest, intra_threads)
            if backend is None:
                raise RuntimeError(f"OCR backend loader returned None for '{plugin_id}'")
            return _LoadedOcrSession(backend=backend, manifest=manifest)

        def _infer(session: _LoadedOcrSession) -> OcrResult | None:
            decoded = _decode_rgb_array(raw_bytes, crop_box=crop_box)
            if decoded is None:
                return None
            img_arr, eff_w, eff_h = decoded
            raw_out = _invoke_ocr_backend(session.backend, img_arr)
            return _build_ocr_result(
                raw_out,
                img_width=eff_w,
                img_height=eff_h,
                max_text_chars=max_text_chars,
            )

        def _unload(session: _LoadedOcrSession) -> None:
            if user_unloader is not None:
                user_unloader(session.backend)
            else:
                _default_ocr_unloader(session)

        return await self._runtime.run(
            plugin_id,
            _loader,
            _infer,
            unloader=_unload,
        )


__all__ = [
    "DEFAULT_OCR_BACKGROUND_CAPTION_MAX_CHARS",
    "DEFAULT_OCR_MAX_PREVIEW_CHARS",
    "DEFAULT_OCR_MAX_TEXT_CHARS",
    "DEFAULT_OCR_MIN_CHARS",
    "DEFAULT_OCR_MIN_CONFIDENCE",
    "DEFAULT_OCR_MIN_TEXT_AREA_RATIO",
    "CropRegion",
    "LocalOcrPlugin",
    "OcrBackendLoader",
    "OcrLine",
    "OcrResult",
    "build_rapidocr_init_kwargs",
    "build_rapidocr_v2_params",
    "format_ocr_background_caption",
    "format_ocr_quote_block",
    "should_intercept_cloud_vision",
]
