"""Local perception model manifest (meta.json) parser and fail-closed verifier.

Boundaries:
- Depends only on Python stdlib and `core.path_policy`; zero ONNX/network/DB imports.
- Strictly enforces resource limits (<=64 KiB manifest, nesting depth <=8, <=32 files,
  single file <=128 MiB, total <=256 MiB), path traversal / symlink escape prevention,
  exact `size_bytes`, and streaming lowercase 64-hex SHA-256 verification.
- `ManifestVerificationResult` and `ModelManifest` are strictly sanitized and NEVER
  expose absolute filesystem paths.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import ntpath
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard

from core.path_policy import normalize_path

# === Manifest schema & resource hard limits ===
MANIFEST_SCHEMA_VERSION: int = 1
MANIFEST_FILENAME: str = "meta.json"

MAX_MANIFEST_BYTES: int = 64 * 1024
MAX_MANIFEST_DEPTH: int = 8
MAX_MANIFEST_FILES: int = 32
MAX_SINGLE_FILE_BYTES: int = 128 * 1024 * 1024
MAX_TOTAL_FILES_BYTES: int = 256 * 1024 * 1024

MIN_EMBEDDING_DIM: int = 1
MAX_EMBEDDING_DIM: int = 4096
MAX_TOKEN_LENGTH: int = 32768
MAX_TEXT_FIELD_LEN: int = 128

_HASH_CHUNK_BYTES: int = 65536

# === Known plugin identifiers ===
PLUGIN_BGE_SMALL_ZH: str = "bge_small_zh"
PLUGIN_RAPIDOCR_PPOCRV4: str = "rapidocr_ppocrv4"
KNOWN_PLUGIN_IDS: tuple[str, ...] = (PLUGIN_BGE_SMALL_ZH, PLUGIN_RAPIDOCR_PPOCRV4)
EMBEDDING_PLUGIN_IDS: frozenset[str] = frozenset({PLUGIN_BGE_SMALL_ZH})

# === Sanitized error categories ===
ERR_INVALID_PLUGIN_ID: str = "invalid_plugin_id"
ERR_MODELS_DIR_MISSING: str = "models_dir_missing"
ERR_PLUGIN_DIR_MISSING: str = "plugin_dir_missing"
ERR_MANIFEST_MISSING: str = "manifest_missing"
ERR_MANIFEST_LIMIT_EXCEEDED: str = "manifest_limit_exceeded"
ERR_MANIFEST_UNREADABLE: str = "manifest_unreadable"
ERR_MANIFEST_INVALID_JSON: str = "manifest_invalid_json"
ERR_MANIFEST_INVALID_SCHEMA: str = "manifest_invalid_schema"
ERR_UNSUPPORTED_SCHEMA_VERSION: str = "unsupported_schema_version"
ERR_PLUGIN_ID_MISMATCH: str = "plugin_id_mismatch"
ERR_INVALID_MODEL_VERSION: str = "invalid_model_version"
ERR_INVALID_DIM: str = "invalid_dim"
ERR_PATH_TRAVERSAL: str = "path_traversal"
ERR_FILE_MISSING: str = "file_missing"
ERR_FILE_NOT_REGULAR: str = "file_not_regular"
ERR_FILE_UNREADABLE: str = "file_unreadable"
ERR_FILE_SIZE_MISMATCH: str = "file_size_mismatch"
ERR_INVALID_SHA256_FORMAT: str = "invalid_sha256_format"
ERR_SHA256_MISMATCH: str = "sha256_mismatch"

_PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SHA256_LOWER_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class ManifestFileEntry:
    """Verified single file record inside a plugin manifest (relative POSIX path only)."""

    role: str
    relative_path: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True)
class ModelManifest:
    """Verified, immutable plugin manifest metadata (zero absolute paths)."""

    schema_version: int
    plugin_id: str
    model_version: str
    files: tuple[ManifestFileEntry, ...]
    dim: int | None = None
    max_length: int | None = None

    def get_file_by_role(self, role: str) -> ManifestFileEntry | None:
        """Return the first manifest file matching `role`, or `None`."""
        for entry in self.files:
            if entry.role == role:
                return entry
        return None

    def get_files_by_role(self, role: str) -> tuple[ManifestFileEntry, ...]:
        """Return all manifest files matching `role` in declared order."""
        return tuple(entry for entry in self.files if entry.role == role)


@dataclass(frozen=True)
class ManifestVerificationResult:
    """Sanitized verification result; strictly free of any absolute path."""

    ok: bool
    plugin_id: str
    error_category: str = ""
    detail: str = ""
    model_version: str = ""
    dim: int | None = None
    file_count: int = 0
    total_bytes: int = 0
    manifest: ModelManifest | None = None

    @property
    def status(self) -> str:
        """Normalized status string (`ok` / `missing` / `invalid`) for CLI & diagnostics."""
        if self.ok:
            return "ok"
        if self.error_category in {
            ERR_MODELS_DIR_MISSING,
            ERR_PLUGIN_DIR_MISSING,
            ERR_MANIFEST_MISSING,
            ERR_FILE_MISSING,
        }:
            return "missing"
        return "invalid"

    def to_public_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable, strictly path-free diagnostic dictionary."""
        return {
            "ok": self.ok,
            "plugin_id": self.plugin_id,
            "status": self.status,
            "model_version": self.model_version,
            "dim": self.dim,
            "file_count": self.file_count,
            "total_bytes": self.total_bytes,
            "error_category": self.error_category,
            "detail": self.detail,
        }


def _is_strict_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_safe_label(value: Any, *, max_len: int = MAX_TEXT_FIELD_LEN) -> bool:
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped or len(stripped) > max_len:
        return False
    return _CONTROL_CHAR_RE.search(stripped) is None


def _check_json_nesting_depth(raw_text: str, max_depth: int) -> bool:
    """Iteratively verify JSON container (`{`/`[`) nesting depth <= `max_depth`.

    Runs before `json.loads()` so deeply nested adversarial payloads cannot trigger
    `RecursionError` inside the JSON parser.
    """
    depth = 0
    in_string = False
    escaped = False
    for ch in raw_text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                return False
        elif ch in "}]":
            if depth > 0:
                depth -= 1
    return True


def _validate_relative_path(raw_path: Any) -> tuple[str, tuple[str, ...]] | None:
    """Validate and normalize a pure relative manifest file path.

    Rejects:
    - Non-strings, empty strings, control chars / NUL bytes
    - Leading `/` or `\\`, Windows drive letters, UNC prefixes, `:` (including ADS)
    - Empty path segments, `.` or `..` segments
    Returns `(normalized_posix_path, path_parts)` or `None` if unsafe.
    """
    if not isinstance(raw_path, str):
        return None
    if not raw_path or raw_path != raw_path.strip() or _CONTROL_CHAR_RE.search(raw_path):
        return None
    if raw_path.startswith(("/", "\\")):
        return None
    if ":" in raw_path:
        return None
    drive, _ = ntpath.splitdrive(raw_path)
    if drive:
        return None
    if raw_path.endswith(("/", "\\")):
        return None

    normalized = raw_path.replace("\\", "/")
    parts = tuple(normalized.split("/"))
    if not parts:
        return None
    for part in parts:
        if not part or part in {".", ".."}:
            return None
    return "/".join(parts), parts


def compute_file_sha256(
    path: Path,
    *,
    max_bytes: int | None = None,
) -> tuple[str, int]:
    """Stream-hash a file with SHA-256 and return `(lowercase_hex, byte_count)`.

    If `max_bytes` is set and the stream exceeds `max_bytes`, raises `ValueError`.
    """
    hasher = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise ValueError("file exceeds maximum allowed byte limit")
            hasher.update(chunk)
    return hasher.hexdigest(), total


def _fail(
    plugin_id: str,
    error_category: str,
    detail: str,
    *,
    model_version: str = "",
    dim: int | None = None,
) -> ManifestVerificationResult:
    safe_plugin_id = plugin_id if _PLUGIN_ID_RE.fullmatch(plugin_id) else "invalid_plugin"
    return ManifestVerificationResult(
        ok=False,
        plugin_id=safe_plugin_id,
        error_category=error_category,
        detail=detail,
        model_version=model_version,
        dim=dim,
    )


def verify_plugin_manifest(
    models_dir: Path | str,
    plugin_id: str,
    *,
    require_dim: bool | None = None,
) -> ManifestVerificationResult:
    """Verify `<models_dir>/<plugin_id>/meta.json` and all declared weight files fail-closed.

    Never raises for invalid/missing/tampered manifests or I/O errors; always returns a
    sanitized `ManifestVerificationResult` with zero absolute path leakage.
    """
    if not isinstance(plugin_id, str) or not _PLUGIN_ID_RE.fullmatch(plugin_id):
        return _fail(
            str(plugin_id) if isinstance(plugin_id, str) else "",
            ERR_INVALID_PLUGIN_ID,
            "Invalid plugin identifier format",
        )

    need_dim = (plugin_id in EMBEDDING_PLUGIN_IDS) if require_dim is None else bool(require_dim)

    try:
        models_root = normalize_path(models_dir)
    except (TypeError, ValueError, OSError):
        return _fail(plugin_id, ERR_MODELS_DIR_MISSING, "Models root directory path is invalid")

    if not models_root.exists() or not models_root.is_dir():
        return _fail(plugin_id, ERR_MODELS_DIR_MISSING, "Models root directory does not exist")

    try:
        models_root_resolved = models_root.resolve(strict=True)
    except OSError:
        return _fail(plugin_id, ERR_MODELS_DIR_MISSING, "Models root directory cannot be resolved")

    plugin_dir = models_root_resolved / plugin_id
    if not plugin_dir.exists() or not plugin_dir.is_dir():
        return _fail(plugin_id, ERR_PLUGIN_DIR_MISSING, "Plugin model directory does not exist")

    try:
        plugin_dir_resolved = plugin_dir.resolve(strict=True)
    except OSError:
        return _fail(plugin_id, ERR_PLUGIN_DIR_MISSING, "Plugin model directory cannot be resolved")

    if not plugin_dir_resolved.is_relative_to(models_root_resolved):
        return _fail(
            plugin_id,
            ERR_PATH_TRAVERSAL,
            "Plugin directory escapes models root via symlink",
        )

    meta_candidate = plugin_dir_resolved / MANIFEST_FILENAME
    if not meta_candidate.exists():
        return _fail(plugin_id, ERR_MANIFEST_MISSING, "Manifest meta.json does not exist")

    try:
        meta_resolved = meta_candidate.resolve(strict=True)
    except OSError:
        return _fail(plugin_id, ERR_MANIFEST_UNREADABLE, "Manifest meta.json cannot be resolved")

    if not meta_resolved.is_relative_to(plugin_dir_resolved):
        return _fail(
            plugin_id,
            ERR_PATH_TRAVERSAL,
            "Manifest meta.json escapes plugin directory via symlink",
        )
    if not meta_resolved.is_file():
        return _fail(plugin_id, ERR_MANIFEST_INVALID_SCHEMA, "Manifest meta.json is not a file")

    try:
        meta_stat_size = meta_resolved.stat().st_size
    except OSError:
        return _fail(plugin_id, ERR_MANIFEST_UNREADABLE, "Failed to stat manifest meta.json")

    if meta_stat_size > MAX_MANIFEST_BYTES:
        return _fail(
            plugin_id,
            ERR_MANIFEST_LIMIT_EXCEEDED,
            f"Manifest meta.json exceeds {MAX_MANIFEST_BYTES} byte limit",
        )

    try:
        with meta_resolved.open("rb") as handle:
            raw_bytes = handle.read(MAX_MANIFEST_BYTES + 1)
    except OSError:
        return _fail(plugin_id, ERR_MANIFEST_UNREADABLE, "Failed to read manifest meta.json")

    if len(raw_bytes) > MAX_MANIFEST_BYTES:
        return _fail(
            plugin_id,
            ERR_MANIFEST_LIMIT_EXCEEDED,
            f"Manifest meta.json exceeds {MAX_MANIFEST_BYTES} byte limit",
        )

    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return _fail(plugin_id, ERR_MANIFEST_INVALID_JSON, "Manifest meta.json is not valid UTF-8")

    if not _check_json_nesting_depth(raw_text, MAX_MANIFEST_DEPTH):
        return _fail(
            plugin_id,
            ERR_MANIFEST_LIMIT_EXCEEDED,
            f"Manifest JSON nesting depth exceeds {MAX_MANIFEST_DEPTH}",
        )

    try:
        payload = json.loads(raw_text)
    except (json.JSONDecodeError, RecursionError, ValueError):
        return _fail(plugin_id, ERR_MANIFEST_INVALID_JSON, "Manifest meta.json is not valid JSON")

    if not isinstance(payload, dict):
        return _fail(plugin_id, ERR_MANIFEST_INVALID_SCHEMA, "Manifest root must be a JSON object")

    schema_version = payload.get("schema_version")
    if not _is_strict_int(schema_version) or schema_version != MANIFEST_SCHEMA_VERSION:
        return _fail(
            plugin_id,
            ERR_UNSUPPORTED_SCHEMA_VERSION,
            f"Manifest schema_version must be {MANIFEST_SCHEMA_VERSION}",
        )

    declared_plugin_id = payload.get("plugin_id")
    if not isinstance(declared_plugin_id, str) or declared_plugin_id != plugin_id:
        return _fail(
            plugin_id,
            ERR_PLUGIN_ID_MISMATCH,
            "Manifest plugin_id does not match target plugin",
        )

    raw_model_version = payload.get("model_version")
    if not _is_safe_label(raw_model_version):
        return _fail(
            plugin_id,
            ERR_INVALID_MODEL_VERSION,
            "Manifest model_version must be a non-empty sanitized string",
        )
    model_version = str(raw_model_version).strip()

    raw_dim = payload.get("dim")
    dim: int | None = None
    if raw_dim is None:
        if need_dim:
            return _fail(
                plugin_id,
                ERR_INVALID_DIM,
                "Embedding plugin manifest requires integer dim in [1, 4096]",
                model_version=model_version,
            )
    else:
        if not _is_strict_int(raw_dim) or not (MIN_EMBEDDING_DIM <= raw_dim <= MAX_EMBEDDING_DIM):
            return _fail(
                plugin_id,
                ERR_INVALID_DIM,
                "Manifest dim must be an integer in [1, 4096]",
                model_version=model_version,
            )
        dim = raw_dim

    raw_max_length = payload.get("max_length")
    max_length: int | None = None
    if raw_max_length is not None:
        if not _is_strict_int(raw_max_length) or not (1 <= raw_max_length <= MAX_TOKEN_LENGTH):
            return _fail(
                plugin_id,
                ERR_MANIFEST_INVALID_SCHEMA,
                "Manifest max_length must be a positive integer",
                model_version=model_version,
                dim=dim,
            )
        max_length = raw_max_length

    raw_files = payload.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        return _fail(
            plugin_id,
            ERR_MANIFEST_INVALID_SCHEMA,
            "Manifest files must be a non-empty array",
            model_version=model_version,
            dim=dim,
        )

    if len(raw_files) > MAX_MANIFEST_FILES:
        return _fail(
            plugin_id,
            ERR_MANIFEST_LIMIT_EXCEEDED,
            f"Manifest declares more than {MAX_MANIFEST_FILES} files",
            model_version=model_version,
            dim=dim,
        )

    parsed_files: list[tuple[str, str, tuple[str, ...], int, str]] = []
    seen_paths: set[str] = set()
    total_declared_bytes = 0

    # Pass 1: validate all metadata fields, relative path syntax, and declared byte limits
    # before performing any disk I/O or streaming SHA-256 hashing.
    for idx, item in enumerate(raw_files):
        if not isinstance(item, dict):
            return _fail(
                plugin_id,
                ERR_MANIFEST_INVALID_SCHEMA,
                f"Manifest files[{idx}] must be an object",
                model_version=model_version,
                dim=dim,
            )

        raw_role = item.get("role")
        if not _is_safe_label(raw_role, max_len=64):
            return _fail(
                plugin_id,
                ERR_MANIFEST_INVALID_SCHEMA,
                f"Manifest files[{idx}].role is invalid",
                model_version=model_version,
                dim=dim,
            )
        role = str(raw_role).strip()

        validated_path = _validate_relative_path(item.get("path"))
        if validated_path is None:
            return _fail(
                plugin_id,
                ERR_PATH_TRAVERSAL,
                f"Manifest files[{idx}].path is not a safe relative path",
                model_version=model_version,
                dim=dim,
            )
        norm_rel_path, parts = validated_path
        if norm_rel_path in seen_paths:
            return _fail(
                plugin_id,
                ERR_MANIFEST_INVALID_SCHEMA,
                f"Duplicate relative path in manifest files[{idx}]",
                model_version=model_version,
                dim=dim,
            )
        seen_paths.add(norm_rel_path)

        raw_size = item.get("size_bytes")
        if not _is_strict_int(raw_size) or raw_size < 0:
            return _fail(
                plugin_id,
                ERR_MANIFEST_INVALID_SCHEMA,
                f"Manifest files[{idx}].size_bytes must be a non-negative integer",
                model_version=model_version,
                dim=dim,
            )
        if raw_size > MAX_SINGLE_FILE_BYTES:
            return _fail(
                plugin_id,
                ERR_MANIFEST_LIMIT_EXCEEDED,
                f"Manifest files[{idx}] exceeds single-file byte limit",
                model_version=model_version,
                dim=dim,
            )
        total_declared_bytes += raw_size
        if total_declared_bytes > MAX_TOTAL_FILES_BYTES:
            return _fail(
                plugin_id,
                ERR_MANIFEST_LIMIT_EXCEEDED,
                "Manifest total declared file size exceeds plugin limit",
                model_version=model_version,
                dim=dim,
            )

        raw_sha256 = item.get("sha256")
        if not isinstance(raw_sha256, str) or not _SHA256_LOWER_HEX_RE.fullmatch(raw_sha256):
            return _fail(
                plugin_id,
                ERR_INVALID_SHA256_FORMAT,
                f"Manifest files[{idx}].sha256 must be 64 lowercase hex characters",
                model_version=model_version,
                dim=dim,
            )

        parsed_files.append((role, norm_rel_path, parts, raw_size, raw_sha256))

    # Pass 2: resolve files safely within plugin_dir and verify exact size & streaming SHA-256.
    verified_entries: list[ManifestFileEntry] = []
    total_actual_bytes = 0

    for role, norm_rel_path, parts, declared_size, declared_sha256 in parsed_files:
        candidate = plugin_dir_resolved.joinpath(*parts)
        try:
            resolved_file = candidate.resolve(strict=True)
        except FileNotFoundError:
            return _fail(
                plugin_id,
                ERR_FILE_MISSING,
                f"Declared manifest file for role '{role}' is missing",
                model_version=model_version,
                dim=dim,
            )
        except OSError:
            return _fail(
                plugin_id,
                ERR_FILE_UNREADABLE,
                f"Declared manifest file for role '{role}' cannot be resolved",
                model_version=model_version,
                dim=dim,
            )

        if not resolved_file.is_relative_to(plugin_dir_resolved):
            return _fail(
                plugin_id,
                ERR_PATH_TRAVERSAL,
                f"Declared manifest file for role '{role}' escapes plugin directory",
                model_version=model_version,
                dim=dim,
            )

        if resolved_file.is_dir() or not resolved_file.is_file():
            return _fail(
                plugin_id,
                ERR_FILE_NOT_REGULAR,
                f"Declared manifest file for role '{role}' is not a regular file",
                model_version=model_version,
                dim=dim,
            )

        try:
            actual_size = resolved_file.stat().st_size
        except OSError:
            return _fail(
                plugin_id,
                ERR_FILE_UNREADABLE,
                f"Failed to stat manifest file for role '{role}'",
                model_version=model_version,
                dim=dim,
            )

        if actual_size > MAX_SINGLE_FILE_BYTES:
            return _fail(
                plugin_id,
                ERR_MANIFEST_LIMIT_EXCEEDED,
                f"Actual file size for role '{role}' exceeds single-file byte limit",
                model_version=model_version,
                dim=dim,
            )
        total_actual_bytes += actual_size
        if total_actual_bytes > MAX_TOTAL_FILES_BYTES:
            return _fail(
                plugin_id,
                ERR_MANIFEST_LIMIT_EXCEEDED,
                "Actual total plugin files size exceeds plugin limit",
                model_version=model_version,
                dim=dim,
            )
        if actual_size != declared_size:
            return _fail(
                plugin_id,
                ERR_FILE_SIZE_MISMATCH,
                f"Byte size mismatch for role '{role}'",
                model_version=model_version,
                dim=dim,
            )

        try:
            digest, streamed_bytes = compute_file_sha256(
                resolved_file,
                max_bytes=MAX_SINGLE_FILE_BYTES,
            )
        except ValueError:
            return _fail(
                plugin_id,
                ERR_MANIFEST_LIMIT_EXCEEDED,
                f"Streamed file size for role '{role}' exceeds single-file byte limit",
                model_version=model_version,
                dim=dim,
            )
        except OSError:
            return _fail(
                plugin_id,
                ERR_FILE_UNREADABLE,
                f"Failed to read manifest file for role '{role}'",
                model_version=model_version,
                dim=dim,
            )

        if streamed_bytes != declared_size:
            return _fail(
                plugin_id,
                ERR_FILE_SIZE_MISMATCH,
                f"Streamed byte size mismatch for role '{role}'",
                model_version=model_version,
                dim=dim,
            )

        if not hmac.compare_digest(digest, declared_sha256):
            return _fail(
                plugin_id,
                ERR_SHA256_MISMATCH,
                f"SHA-256 checksum mismatch for role '{role}'",
                model_version=model_version,
                dim=dim,
            )

        verified_entries.append(
            ManifestFileEntry(
                role=role,
                relative_path=norm_rel_path,
                sha256=declared_sha256,
                size_bytes=declared_size,
            )
        )

    manifest = ModelManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        plugin_id=plugin_id,
        model_version=model_version,
        files=tuple(verified_entries),
        dim=dim,
        max_length=max_length,
    )
    return ManifestVerificationResult(
        ok=True,
        plugin_id=plugin_id,
        model_version=model_version,
        dim=dim,
        file_count=len(verified_entries),
        total_bytes=total_actual_bytes,
        manifest=manifest,
    )


def resolve_verified_file_path(
    models_dir: Path | str,
    manifest: ModelManifest,
    entry: ManifestFileEntry,
) -> Path | None:
    """Resolve a verified `ManifestFileEntry` safely under `models_dir`, or return `None`."""
    if not _PLUGIN_ID_RE.fullmatch(manifest.plugin_id):
        return None
    validated = _validate_relative_path(entry.relative_path)
    if validated is None:
        return None
    _, parts = validated
    try:
        models_root_resolved = normalize_path(models_dir).resolve(strict=True)
        plugin_dir_resolved = (models_root_resolved / manifest.plugin_id).resolve(strict=True)
        if not plugin_dir_resolved.is_relative_to(models_root_resolved):
            return None
        resolved_file = plugin_dir_resolved.joinpath(*parts).resolve(strict=True)
        if not resolved_file.is_relative_to(plugin_dir_resolved):
            return None
        if not resolved_file.is_file():
            return None
        return resolved_file
    except (OSError, ValueError):
        return None


def verify_models_directory(
    models_dir: Path | str,
    plugin_ids: Sequence[str] = KNOWN_PLUGIN_IDS,
) -> tuple[ManifestVerificationResult, ...]:
    """Verify multiple plugins under `models_dir` and return sanitized results in order."""
    return tuple(verify_plugin_manifest(models_dir, plugin_id) for plugin_id in plugin_ids)
