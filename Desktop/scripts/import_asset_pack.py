"""Offline asset pack importer and WebP spritesheet baker for MUAI Desktop Companion.

Supports two output modes:
- ``spritesheet`` (preferred when ``ffmpeg`` is available): decodes transparent
  VP9-Alpha ``.webm`` clips at 600x400 @ 12fps and packs 8x6 (48 frames/sheet)
  transparent WebP spritesheets.
- ``webm`` (passthrough, or automatic fallback when ``ffmpeg`` is unavailable):
  copies transparent ``.webm`` clips directly at nominal 1280x720 @ 24fps.

All emitted manifest paths are strictly validated POSIX relative paths with zero
host absolute paths.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from PIL import Image

SCHEMA_VERSION = 1

SPRITESHEET_FRAME_W = 600
SPRITESHEET_FRAME_H = 400
SPRITESHEET_FPS = 12
SPRITESHEET_COLS = 8
SPRITESHEET_ROWS = 6
SPRITESHEET_FRAMES_PER_SHEET = SPRITESHEET_COLS * SPRITESHEET_ROWS
SPRITESHEET_WEBP_QUALITY = 85
SPRITESHEET_WEBP_METHOD = 4
FFMPEG_TIMEOUT_SECONDS = 120
MAX_BAKED_FRAMES = 2400
DEFAULT_BAKE_WORKERS = 4
ALPHA_BBOX_THRESHOLD = 24
NORM_SCALE_MIN = 0.78
NORM_SCALE_MAX = 1.25
NORM_OFFSET_Y_LIMIT = 24.0
NOMINAL_STAGE_HEIGHT_PX = 240.0

WEBM_FRAME_W = 1280
WEBM_FRAME_H = 720
WEBM_FPS = 24

CLIP_ID_RE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")
RELATIVE_PATH_RE = re.compile(
    r"^(?!/)(?!.*(?:^|/)\.\.?(?:/|$))[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$"
)

CANONICAL_SOUNDS: tuple[str, ...] = (
    "alert",
    "bonk",
    "hiss",
    "land",
    "nom",
    "nya",
    "palm",
)

# Frozen Core 24 clip baseline covering all MUAI v0.8.0 desktop states:
# - 4 activity_mode: idle (+ move_step wander), whisper_daydream, act_yawn, act_nap
# - 8 affect_flavors: click_happy, play_pet_cat, click_shy, act_spin,
#                     bal_frown, play_gamer_rage, work_wait, bal_zero
# - 2 feed: eat_token, eat_snack
# - 3 touch/drag: drag, click_wave, click_tickle
# - 5 background_glint: work_think, work_tool, act_note, act_code, work_result
# - 1 edge_peek: whisper_screen
CORE_24_CLIPS: tuple[str, ...] = (
    "idle",
    "move_step",
    "whisper_daydream",
    "act_yawn",
    "act_nap",
    "click_happy",
    "play_pet_cat",
    "click_shy",
    "act_spin",
    "bal_frown",
    "play_gamer_rage",
    "work_wait",
    "bal_zero",
    "eat_token",
    "eat_snack",
    "drag",
    "click_wave",
    "click_tickle",
    "work_think",
    "work_tool",
    "act_note",
    "act_code",
    "work_result",
    "whisper_screen",
)
CORE_24_SET: frozenset[str] = frozenset(CORE_24_CLIPS)

REQUIRED_ACTIVITY_MODES: tuple[str, ...] = ("活跃", "摸鱼", "犯困", "休眠")
REQUIRED_AFFECT_FLAVORS: tuple[str, ...] = (
    "joy_smug",
    "warm_cozy",
    "flustered",
    "excited",
    "hurt_chain",
    "angry",
    "worried",
    "down_guilty",
)

LOOPING_CLIPS: frozenset[str] = frozenset(
    {
        "idle",
        "move_step",
        "move_crab",
        "move_run",
        "whisper_daydream",
        "whisper_screen",
        "act_hum",
        "act_nap",
        "act_code",
        "act_note",
        "drag",
        "work_think",
        "work_tool",
        "work_wait",
        "bal_frown",
        "bal_zero",
        "bal_empty",
        "bal_normal",
        "bal_full",
        "bal_jingling",
        "play_pet_cat",
        "play_bubbles",
    }
)

# Extended food keyword mapping (gracefully falls back to eat_snack / eat_token in core tier).
FEED_KEYWORD_TO_CLIP: dict[str, str] = {
    "早餐": "eat_breakfast",
    "breakfast": "eat_breakfast",
    "午餐": "eat_lunch",
    "午饭": "eat_lunch",
    "lunch": "eat_lunch",
    "晚餐": "eat_dinner",
    "晚饭": "eat_dinner",
    "dinner": "eat_dinner",
    "火锅": "eat_hotpot",
    "hotpot": "eat_hotpot",
    "冰淇淋": "eat_icecream",
    "雪糕": "eat_icecream",
    "icecream": "eat_icecream",
    "面": "eat_noodles",
    "面条": "eat_noodles",
    "拉面": "eat_noodles",
    "noodles": "eat_noodles",
    "米饭": "eat_rice",
    "盖饭": "eat_rice",
    "rice": "eat_rice",
    "螃蟹": "eat_crab",
    "大闸蟹": "eat_crab",
    "crab": "eat_crab",
    "糖葫芦": "eat_tanghulu",
    "tanghulu": "eat_tanghulu",
    "西瓜": "eat_watermelon",
    "watermelon": "eat_watermelon",
    "零食": "eat_snack",
    "饼干": "eat_snack",
    "蛋糕": "eat_snack",
    "甜点": "eat_snack",
    "奶茶": "eat_snack",
    "snack": "eat_snack",
    "token": "eat_token",
    "星光": "eat_token",
    "能量": "eat_token",
}


class AssetPackError(ValueError):
    """Raised when an asset pack fails validation, path security, or baking."""


@dataclass(frozen=True)
class ImportSummary:
    pack_id: str
    asset_kind: str
    tier: str
    clip_count: int
    sound_count: int
    manifest_path: Path


def validate_safe_relpath(relpath: str) -> str:
    """Validate and return a safe POSIX relative path with zero traversal risk."""
    if not isinstance(relpath, str) or not relpath:
        raise AssetPackError("relative path must be a non-empty string")
    if "\\" in relpath or ":" in relpath or "\x00" in relpath:
        raise AssetPackError(f"unsafe path characters in relative path: {relpath!r}")
    if any(ord(ch) < 32 for ch in relpath):
        raise AssetPackError(f"control characters in relative path: {relpath!r}")
    if not RELATIVE_PATH_RE.fullmatch(relpath):
        raise AssetPackError(f"invalid relative path: {relpath!r}")
    posix = PurePosixPath(relpath)
    if posix.is_absolute() or any(part in {"", ".", ".."} for part in posix.parts):
        raise AssetPackError(f"path traversal detected in relative path: {relpath!r}")
    return relpath


def validate_clip_id(clip_id: str) -> str:
    """Ensure a clip or pack identifier is a strict snake_case token."""
    if not isinstance(clip_id, str) or not CLIP_ID_RE.fullmatch(clip_id):
        raise AssetPackError(f"invalid snake_case identifier: {clip_id!r}")
    return clip_id


def _ensure_no_symlink_components(path: Path, root: Path) -> None:
    """Reject symlinks at ``path`` or any intermediate directory up to ``root``."""
    resolved_root = root.resolve()
    current = path
    while True:
        if current.is_symlink():
            raise AssetPackError(f"symlink is not allowed: {current.name}")
        if current == root or current.resolve() == resolved_root:
            break
        parent = current.parent
        if parent == current:
            break
        current = parent


def _resolve_contained_path(root: Path, relpath: str) -> Path:
    """Resolve ``relpath`` beneath ``root`` while rejecting symlinks and escapes."""
    safe_rel = validate_safe_relpath(relpath)
    root_resolved = root.resolve()
    candidate = root.joinpath(*PurePosixPath(safe_rel).parts)
    _ensure_no_symlink_components(candidate, root)
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise AssetPackError(f"path escapes root directory: {safe_rel!r}")
    return candidate


def _resolve_ffmpeg(explicit_ffmpeg: str | None) -> str | None:
    """Locate ffmpeg executable according to explicit override or PATH."""
    if explicit_ffmpeg is not None:
        trimmed = explicit_ffmpeg.strip()
        if not trimmed:
            raise AssetPackError("--ffmpeg value cannot be empty")
        explicit_path = Path(trimmed)
        if explicit_path.is_file():
            return str(explicit_path)
        located = shutil.which(trimmed)
        if located:
            return located
        raise AssetPackError(f"specified --ffmpeg executable not found: {trimmed}")
    return shutil.which("ffmpeg")


def _discover_source_assets(
    source_root: Path, tier: str
) -> tuple[dict[str, Path], dict[str, Path], Path]:
    """Validate source directory structure and return clips, sounds, and idle image."""
    if source_root.is_symlink():
        raise AssetPackError("source directory cannot be a symlink")
    if not source_root.exists() or not source_root.is_dir():
        raise AssetPackError("source directory does not exist or is not a directory")

    assets_dir = _resolve_contained_path(source_root, "assets")
    webm_dir = _resolve_contained_path(source_root, "assets/webm")
    sounds_dir = _resolve_contained_path(source_root, "assets/sounds")
    sprites_dir = _resolve_contained_path(source_root, "assets/sprites")

    for required_dir, label in (
        (assets_dir, "assets"),
        (webm_dir, "assets/webm"),
        (sounds_dir, "assets/sounds"),
        (sprites_dir, "assets/sprites"),
    ):
        if not required_dir.is_dir():
            raise AssetPackError(f"missing required source directory: {label}")

    idle_png = _resolve_contained_path(source_root, "assets/sprites/idle.png")
    if not idle_png.is_file():
        raise AssetPackError(
            "missing required fallback sprite: assets/sprites/idle.png"
        )

    sound_files: dict[str, Path] = {}
    missing_sounds: list[str] = []
    for sound_name in CANONICAL_SOUNDS:
        rel = f"assets/sounds/{sound_name}.wav"
        sound_path = _resolve_contained_path(source_root, rel)
        if not sound_path.is_file():
            missing_sounds.append(sound_name)
        else:
            sound_files[sound_name] = sound_path
    if missing_sounds:
        raise AssetPackError(
            f"missing required sound files: {', '.join(missing_sounds)}"
        )

    discovered_webms: dict[str, Path] = {}
    for entry in sorted(webm_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink():
            raise AssetPackError(f"symlink not allowed in assets/webm: {entry.name}")
        if not entry.is_file():
            continue
        if entry.suffix.lower() != ".webm":
            continue
        clip_id = validate_clip_id(entry.stem)
        resolved_entry = _resolve_contained_path(
            source_root, f"assets/webm/{entry.name}"
        )
        if clip_id in discovered_webms:
            raise AssetPackError(
                f"duplicate clip id detected in assets/webm: {clip_id!r}"
            )
        discovered_webms[clip_id] = resolved_entry

    missing_core = [clip for clip in CORE_24_CLIPS if clip not in discovered_webms]
    if missing_core:
        raise AssetPackError(
            f"missing required Core 24 clips: {', '.join(missing_core)}"
        )

    if tier == "core":
        selected_clips = {
            clip: discovered_webms[clip] for clip in sorted(CORE_24_CLIPS)
        }
    elif tier == "full":
        selected_clips = dict(sorted(discovered_webms.items()))
    else:
        raise AssetPackError(f"unsupported tier: {tier!r}")

    return selected_clips, sound_files, idle_png


def _filter_existing(
    candidates: Sequence[str], available: Mapping[str, Any]
) -> list[str]:
    return [clip for clip in candidates if clip in available]


def build_state_mapping(available_clips: Mapping[str, Any]) -> dict[str, Any]:
    """Build referentially complete MUAI state -> clip mapping for available clips."""
    missing_core = [clip for clip in CORE_24_CLIPS if clip not in available_clips]
    if missing_core:
        raise AssetPackError(
            f"cannot build stateMapping; missing Core 24 clips: {', '.join(missing_core)}"
        )

    activity_mode: dict[str, dict[str, Any]] = {
        "活跃": {
            "primary": "idle",
            "fallbacks": _filter_existing(
                ("move_step", "move_crab", "turn", "act_stretch", "act_curtsy"),
                available_clips,
            ),
        },
        "摸鱼": {
            "primary": "whisper_daydream",
            "fallbacks": _filter_existing(
                (
                    "act_hum",
                    "act_tail_pat",
                    "act_mirror",
                    "play_bubbles",
                    "play_pet_cat",
                ),
                available_clips,
            ),
        },
        "犯困": {
            "primary": "act_yawn",
            "fallbacks": _filter_existing(
                ("act_doze_wake", "act_nap"), available_clips
            ),
        },
        "休眠": {
            "primary": "act_nap",
            "fallbacks": _filter_existing(("act_yawn",), available_clips),
        },
    }

    affect_flavors: dict[str, dict[str, Any]] = {
        "joy_smug": {
            "primary": "click_happy",
            "fallbacks": _filter_existing(
                ("work_success", "play_idol_dance"), available_clips
            ),
            "sound": "nya",
        },
        "warm_cozy": {
            "primary": "play_pet_cat",
            "fallbacks": _filter_existing(("act_curtsy", "act_hum"), available_clips),
            "sound": "nya",
        },
        "flustered": {
            "primary": "click_shy",
            "fallbacks": _filter_existing(
                ("click_tsundere", "act_squish"), available_clips
            ),
        },
        "excited": {
            "primary": "act_spin",
            "fallbacks": _filter_existing(
                ("play_gemini_stars", "play_magic_flower", "fireworks"), available_clips
            ),
        },
        "hurt_chain": {
            "primary": "bal_frown",
            "fallbacks": _filter_existing(("bal_empty",), available_clips),
        },
        "angry": {
            "primary": "play_gamer_rage",
            "fallbacks": _filter_existing(("work_error",), available_clips),
            "sound": "hiss",
        },
        "worried": {
            "primary": "work_wait",
            "fallbacks": _filter_existing(("act_startled",), available_clips),
            "sound": "alert",
        },
        "down_guilty": {
            "primary": "bal_zero",
            "fallbacks": _filter_existing(("act_squish", "bal_frown"), available_clips),
        },
    }

    feed_keywords: dict[str, str] = {}
    for keyword, target_clip in FEED_KEYWORD_TO_CLIP.items():
        if target_clip in available_clips:
            feed_keywords[keyword] = target_clip
        else:
            feed_keywords[keyword] = "eat_snack"

    return {
        "activity_mode": activity_mode,
        "affect_flavors": affect_flavors,
        "feed": {
            "default": "eat_token",
            "snack": "eat_snack",
            "sound": "nom",
            "keywords": feed_keywords,
        },
        "touch": {
            "drag": "drag",
            "tap": "click_wave",
            "double_tap": "click_happy",
            "stroke": "click_shy",
            "landSound": "land",
            "zones": {
                "head": {"clip": "click_wave", "sound": "palm"},
                "cheek": {"clip": "click_shy", "sound": "nya"},
                "body": {
                    "clip": "click_tsundere"
                    if "click_tsundere" in available_clips
                    else "click_shy",
                    "sound": "bonk",
                },
            },
        },
        "background_glint": {
            "think": "work_think",
            "tool": "work_tool",
            "note": "act_note",
            "code": "act_code",
            "result": "work_result",
        },
        "edge_peek": {
            "peek": "whisper_screen",
            "wave": "click_wave",
        },
    }


def _build_clip_segments(
    clip_id: str,
    available_clips: Mapping[str, Any],
) -> dict[str, dict[str, Any]] | None:
    """Attach canonical 3-stage Start-Loop-End segment references where applicable."""
    if clip_id == "act_nap":
        segments: dict[str, dict[str, Any]] = {
            "start": {"clip": "act_yawn"},
            "loop": {"clip": "act_nap"},
        }
        if "act_doze_wake" in available_clips:
            segments["end"] = {"clip": "act_doze_wake"}
        return segments
    if clip_id == "work_think":
        return {
            "loop": {"clip": "work_think"},
            "end": {"clip": "work_result"},
        }
    return None


def _frame_sort_key(path: Path) -> int:
    """Extract numeric frame index from ``frame_<N>.png`` for numeric sorting."""
    parts = path.stem.split("_", 1)
    if len(parts) != 2 or not parts[1].isdigit():
        raise AssetPackError(f"unexpected extracted frame filename: {path.name!r}")
    return int(parts[1])


@dataclass(frozen=True)
class _ClipVisualBounds:
    median_height: float
    median_bottom: float


def _measure_rgba_vertical_bounds(rgba: Image.Image) -> tuple[int, int] | None:
    """Return ``(height, bottom)`` of opaque body pixels (alpha >= 24) in a frame."""
    alpha = rgba.getchannel("A")
    mask = alpha.point(lambda a: 255 if a >= ALPHA_BBOX_THRESHOLD else 0)
    bbox = mask.getbbox()
    if not bbox:
        return None
    _left, top, _right, bottom = bbox
    height = bottom - top
    if height < 16:
        return None
    return height, bottom


def _compute_normalized_render_metrics(
    bounds_by_clip: Mapping[str, _ClipVisualBounds],
    frame_h: int,
) -> dict[str, tuple[float, float]]:
    """Normalize per-clip ``(renderScale, renderOffsetY)`` against ``idle`` height & foot baseline."""
    ref = bounds_by_clip.get("idle")
    if ref is None or ref.median_height < 16:
        return {clip_id: (1.0, 0.0) for clip_id in bounds_by_clip}

    stage_ratio = NOMINAL_STAGE_HEIGHT_PX / max(1.0, float(frame_h))
    results: dict[str, tuple[float, float]] = {}
    for clip_id, b in bounds_by_clip.items():
        if clip_id == "idle" or b.median_height < 16:
            results[clip_id] = (1.0, 0.0)
            continue
        raw_scale = ref.median_height / b.median_height
        clamped_scale = max(NORM_SCALE_MIN, min(NORM_SCALE_MAX, raw_scale))
        if abs(clamped_scale - 1.0) < 0.03:
            clamped_scale = 1.0
        # Renderer anchors bottom edge of frame at footY; compensate per-clip transparent bottom pad.
        ref_bottom_pad = float(frame_h) - ref.median_bottom
        clip_bottom_pad_scaled = (float(frame_h) - b.median_bottom) * clamped_scale
        offset_y_px = (clip_bottom_pad_scaled - ref_bottom_pad) * stage_ratio
        offset_y_px = max(-NORM_OFFSET_Y_LIMIT, min(NORM_OFFSET_Y_LIMIT, offset_y_px))
        if abs(offset_y_px) < 1.5:
            offset_y_px = 0.0
        results[clip_id] = (round(clamped_scale, 3), round(offset_y_px, 1))
    return results


def _bake_clip_with_bounds(
    ffmpeg_bin: str,
    src_webm: Path,
    out_root: Path,
    clip_id: str,
) -> tuple[list[str], dict[str, int], _ClipVisualBounds | None]:
    """Decode a VP9-Alpha WebM via ffmpeg and tile into 8x6 transparent WebP sheets."""
    clip_dir_rel = f"clips/{clip_id}"
    clip_dir = _resolve_contained_path(out_root, clip_dir_rel)
    clip_dir.mkdir(parents=True, exist_ok=True)

    vf = (
        f"fps={SPRITESHEET_FPS},"
        f"scale={SPRITESHEET_FRAME_W}:{SPRITESHEET_FRAME_H}:force_original_aspect_ratio=decrease,"
        f"pad={SPRITESHEET_FRAME_W}:{SPRITESHEET_FRAME_H}:(ow-iw)/2:(oh-ih)/2:color=0x00000000"
    )
    frame_limit_arg = str(MAX_BAKED_FRAMES + 1)

    with tempfile.TemporaryDirectory(prefix=f"muai_bake_{clip_id}_") as tmp_dir:
        vp9_dir = Path(tmp_dir) / "vp9"
        vp9_dir.mkdir()
        vp9_pattern = str(vp9_dir / "frame_%04d.png")
        cmd_vp9 = [
            ffmpeg_bin,
            "-v",
            "error",
            "-y",
            "-c:v",
            "libvpx-vp9",
            "-i",
            str(src_webm),
            "-vf",
            vf,
            "-frames:v",
            frame_limit_arg,
            "-pix_fmt",
            "rgba",
            vp9_pattern,
        ]
        try:
            completed = subprocess.run(
                cmd_vp9,
                check=False,
                capture_output=True,
                text=True,
                timeout=FFMPEG_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise AssetPackError(
                f"ffmpeg timed out after {FFMPEG_TIMEOUT_SECONDS}s while baking clip {clip_id!r}"
            ) from exc

        active_frame_dir = vp9_dir
        if completed.returncode != 0:
            # Fallback to default decoder in an isolated directory so partial
            # attempt-1 frames never pollute attempt-2.
            auto_dir = Path(tmp_dir) / "auto"
            auto_dir.mkdir()
            auto_pattern = str(auto_dir / "frame_%04d.png")
            cmd_auto = [
                ffmpeg_bin,
                "-v",
                "error",
                "-y",
                "-i",
                str(src_webm),
                "-vf",
                vf,
                "-frames:v",
                frame_limit_arg,
                "-pix_fmt",
                "rgba",
                auto_pattern,
            ]
            try:
                completed = subprocess.run(
                    cmd_auto,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=FFMPEG_TIMEOUT_SECONDS,
                )
            except subprocess.TimeoutExpired as exc:
                raise AssetPackError(
                    f"ffmpeg timed out after {FFMPEG_TIMEOUT_SECONDS}s while baking clip {clip_id!r}"
                ) from exc
            if completed.returncode != 0:
                stderr_excerpt = (completed.stderr or "").strip()[:300]
                raise AssetPackError(
                    f"ffmpeg failed while baking clip {clip_id!r}: {stderr_excerpt}"
                )
            active_frame_dir = auto_dir

        frame_paths = sorted(active_frame_dir.glob("frame_*.png"), key=_frame_sort_key)
        if not frame_paths:
            raise AssetPackError(f"ffmpeg extracted zero frames for clip {clip_id!r}")
        if len(frame_paths) > MAX_BAKED_FRAMES:
            raise AssetPackError(
                f"clip {clip_id!r} exceeded max baked frame cap ({MAX_BAKED_FRAMES})"
            )

        frame_count = len(frame_paths)
        sheet_count = math.ceil(frame_count / SPRITESHEET_FRAMES_PER_SHEET)
        sheet_w = SPRITESHEET_COLS * SPRITESHEET_FRAME_W
        sheet_h = SPRITESHEET_ROWS * SPRITESHEET_FRAME_H
        rel_files: list[str] = []
        sampled_heights: list[int] = []
        sampled_bottoms: list[int] = []
        sample_stride = max(1, frame_count // 12)

        for sheet_idx in range(sheet_count):
            sheet = Image.new("RGBA", (sheet_w, sheet_h), (0, 0, 0, 0))
            start_i = sheet_idx * SPRITESHEET_FRAMES_PER_SHEET
            end_i = min(start_i + SPRITESHEET_FRAMES_PER_SHEET, frame_count)
            for local_i, frame_path in enumerate(frame_paths[start_i:end_i]):
                global_i = start_i + local_i
                col = local_i % SPRITESHEET_COLS
                row = local_i // SPRITESHEET_COLS
                with Image.open(frame_path) as frame_img:
                    rgba = frame_img.convert("RGBA")
                    if global_i % sample_stride == 0:
                        vb = _measure_rgba_vertical_bounds(rgba)
                        if vb is not None:
                            sampled_heights.append(vb[0])
                            sampled_bottoms.append(vb[1])
                    sheet.paste(
                        rgba, (col * SPRITESHEET_FRAME_W, row * SPRITESHEET_FRAME_H)
                    )
            rel_file = f"{clip_dir_rel}/sheet_{sheet_idx:03d}.webp"
            out_file = _resolve_contained_path(out_root, rel_file)
            sheet.save(
                out_file,
                format="WEBP",
                quality=SPRITESHEET_WEBP_QUALITY,
                method=SPRITESHEET_WEBP_METHOD,
            )
            rel_files.append(rel_file)

    visual_bounds = (
        _ClipVisualBounds(
            median_height=float(statistics.median(sampled_heights)),
            median_bottom=float(statistics.median(sampled_bottoms)),
        )
        if sampled_heights and sampled_bottoms
        else None
    )
    spritesheet_meta = {
        "cols": SPRITESHEET_COLS,
        "rows": SPRITESHEET_ROWS,
        "frameCount": frame_count,
        "frameW": SPRITESHEET_FRAME_W,
        "frameH": SPRITESHEET_FRAME_H,
    }
    return rel_files, spritesheet_meta, visual_bounds


def _bake_clip_to_spritesheets(
    ffmpeg_bin: str,
    src_webm: Path,
    out_root: Path,
    clip_id: str,
) -> tuple[list[str], dict[str, int]]:
    """Backwards-compatible 2-tuple wrapper over ``_bake_clip_with_bounds``."""
    rel_files, spritesheet_meta, _bounds = _bake_clip_with_bounds(
        ffmpeg_bin=ffmpeg_bin,
        src_webm=src_webm,
        out_root=out_root,
        clip_id=clip_id,
    )
    return rel_files, spritesheet_meta


def validate_manifest(manifest: Mapping[str, Any]) -> list[str]:
    """Validate a manifest dictionary against the frozen v1 contract (stdlib-only)."""
    errors: list[str] = []
    required_top = (
        "schemaVersion",
        "packId",
        "displayName",
        "assetKind",
        "frameW",
        "frameH",
        "fallbackIdle",
        "sounds",
        "stateMapping",
        "clips",
    )
    allowed_top = set(required_top) | {"tier"}
    for key in required_top:
        if key not in manifest:
            errors.append(f"missing required top-level key: {key}")
    for key in manifest:
        if key not in allowed_top:
            errors.append(f"unexpected top-level key: {key}")
    if errors:
        return errors

    if manifest["schemaVersion"] != SCHEMA_VERSION or isinstance(
        manifest["schemaVersion"], bool
    ):
        errors.append("schemaVersion must equal integer 1")
    pack_id = manifest["packId"]
    if not isinstance(pack_id, str) or not CLIP_ID_RE.fullmatch(pack_id):
        errors.append(f"invalid packId: {pack_id!r}")
    display_name = manifest["displayName"]
    if not isinstance(display_name, str) or not (1 <= len(display_name) <= 120):
        errors.append("displayName must be a string of length 1..120")
    asset_kind = manifest["assetKind"]
    if not isinstance(asset_kind, str) or asset_kind not in {
        "spritesheet",
        "webm",
        "static",
    }:
        errors.append(f"invalid assetKind: {asset_kind!r}")
    if "tier" in manifest and (
        not isinstance(manifest["tier"], str)
        or manifest["tier"] not in {"core", "full", "static"}
    ):
        errors.append(f"invalid tier: {manifest['tier']!r}")

    for dim_key in ("frameW", "frameH"):
        val = manifest[dim_key]
        if isinstance(val, bool) or not isinstance(val, int) or not (1 <= val <= 4096):
            errors.append(f"{dim_key} must be an integer in 1..4096")

    fallback_idle = manifest["fallbackIdle"]
    if not isinstance(fallback_idle, str):
        errors.append("fallbackIdle must be a string")
    else:
        try:
            validate_safe_relpath(fallback_idle)
        except AssetPackError as exc:
            errors.append(f"fallbackIdle: {exc}")

    sounds = manifest["sounds"]
    if not isinstance(sounds, Mapping):
        errors.append("sounds must be an object")
    else:
        sound_keys = set(sounds.keys())
        expected_sounds = set(CANONICAL_SOUNDS)
        if sound_keys != expected_sounds:
            errors.append(
                f"sounds keys mismatch: expected {sorted(expected_sounds)}, got {sorted(sound_keys)}"
            )
        for skey, spath in sounds.items():
            if not isinstance(spath, str):
                errors.append(f"sounds.{skey} must be a string")
                continue
            try:
                validate_safe_relpath(spath)
            except AssetPackError as exc:
                errors.append(f"sounds.{skey}: {exc}")

    clips = manifest["clips"]
    if not isinstance(clips, Mapping) or len(clips) < 1:
        errors.append("clips must be a non-empty object")
        return errors

    for clip_id, clip_spec in clips.items():
        if not isinstance(clip_id, str) or not CLIP_ID_RE.fullmatch(clip_id):
            errors.append(f"invalid clip id: {clip_id!r}")
            continue
        if not isinstance(clip_spec, Mapping):
            errors.append(f"clip {clip_id!r} must be an object")
            continue
        req_clip_keys = {"files", "fps", "renderScale", "renderOffsetY", "loop", "tier"}
        allowed_clip_keys = req_clip_keys | {"spritesheet", "segments"}
        missing_ck = req_clip_keys - set(clip_spec.keys())
        extra_ck = set(clip_spec.keys()) - allowed_clip_keys
        if missing_ck:
            errors.append(f"clip {clip_id!r} missing keys: {sorted(missing_ck)}")
        if extra_ck:
            errors.append(f"clip {clip_id!r} unexpected keys: {sorted(extra_ck)}")
        files = clip_spec.get("files")
        if not isinstance(files, list) or not files:
            errors.append(f"clip {clip_id!r} files must be a non-empty list")
        else:
            for item in files:
                if not isinstance(item, str):
                    errors.append(f"clip {clip_id!r} file must be a string")
                    continue
                try:
                    validate_safe_relpath(item)
                except AssetPackError as exc:
                    errors.append(f"clip {clip_id!r} file: {exc}")
        fps = clip_spec.get("fps")
        if (
            isinstance(fps, bool)
            or not isinstance(fps, (int, float))
            or not math.isfinite(fps)
            or not (0 < fps <= 120)
        ):
            errors.append(f"clip {clip_id!r} fps must be a finite number in (0, 120]")
        scale = clip_spec.get("renderScale")
        if (
            isinstance(scale, bool)
            or not isinstance(scale, (int, float))
            or not math.isfinite(scale)
            or not (0 < scale <= 4)
        ):
            errors.append(
                f"clip {clip_id!r} renderScale must be a finite number in (0, 4]"
            )
        offset_y = clip_spec.get("renderOffsetY")
        if (
            isinstance(offset_y, bool)
            or not isinstance(offset_y, (int, float))
            or not math.isfinite(offset_y)
            or not (-1000 <= offset_y <= 1000)
        ):
            errors.append(
                f"clip {clip_id!r} renderOffsetY must be a finite number in [-1000, 1000]"
            )
        if not isinstance(clip_spec.get("loop"), bool):
            errors.append(f"clip {clip_id!r} loop must be boolean")
        clip_tier = clip_spec.get("tier")
        if not isinstance(clip_tier, str) or clip_tier not in {"core", "extended"}:
            errors.append(f"clip {clip_id!r} tier must be 'core' or 'extended'")

        if "spritesheet" in clip_spec:
            sp = clip_spec["spritesheet"]
            if not isinstance(sp, Mapping):
                errors.append(f"clip {clip_id!r} spritesheet must be an object")
            else:
                req_sp = {"cols", "rows", "frameCount", "frameW", "frameH"}
                if set(sp.keys()) != req_sp:
                    errors.append(
                        f"clip {clip_id!r} spritesheet keys must be {sorted(req_sp)}"
                    )
                else:
                    bounds: dict[str, tuple[int, int | None]] = {
                        "cols": (1, 64),
                        "rows": (1, 64),
                        "frameCount": (1, None),
                        "frameW": (1, 4096),
                        "frameH": (1, 4096),
                    }
                    sp_valid = True
                    for k, (min_v, max_v) in bounds.items():
                        v = sp[k]
                        if (
                            isinstance(v, bool)
                            or not isinstance(v, int)
                            or v < min_v
                            or (max_v is not None and v > max_v)
                        ):
                            sp_valid = False
                            bound_desc = (
                                f"int in {min_v}..{max_v}"
                                if max_v is not None
                                else f"int >= {min_v}"
                            )
                            errors.append(
                                f"clip {clip_id!r} spritesheet.{k} must be {bound_desc}"
                            )
                    if sp_valid and isinstance(files, list):
                        expected_sheets = math.ceil(
                            sp["frameCount"] / (sp["cols"] * sp["rows"])
                        )
                        if len(files) != expected_sheets:
                            errors.append(
                                f"clip {clip_id!r} spritesheet expects {expected_sheets} files, got {len(files)}"
                            )
        elif asset_kind == "spritesheet":
            errors.append(
                f"clip {clip_id!r} missing spritesheet metadata in spritesheet pack"
            )

        if "segments" in clip_spec:
            segs = clip_spec["segments"]
            if not isinstance(segs, Mapping):
                errors.append(f"clip {clip_id!r} segments must be an object")
            else:
                for seg_name, seg_val in segs.items():
                    if not isinstance(seg_name, str) or seg_name not in {
                        "start",
                        "loop",
                        "end",
                    }:
                        errors.append(
                            f"clip {clip_id!r} invalid segment key: {seg_name!r}"
                        )
                        continue
                    if not isinstance(seg_val, Mapping):
                        errors.append(
                            f"clip {clip_id!r} segment {seg_name!r} must be an object"
                        )
                        continue
                    if set(seg_val.keys()) == {"clip"}:
                        ref_clip = seg_val["clip"]
                        if not isinstance(ref_clip, str) or ref_clip not in clips:
                            errors.append(
                                f"clip {clip_id!r} segment {seg_name!r} references unknown clip {ref_clip!r}"
                            )
                    elif set(seg_val.keys()) == {"startFrame", "endFrame"}:
                        sf = seg_val["startFrame"]
                        ef = seg_val["endFrame"]
                        if (
                            isinstance(sf, bool)
                            or isinstance(ef, bool)
                            or not isinstance(sf, int)
                            or not isinstance(ef, int)
                            or sf < 0
                            or ef < sf
                        ):
                            errors.append(
                                f"clip {clip_id!r} segment {seg_name!r} has invalid frame range"
                            )
                    else:
                        errors.append(
                            f"clip {clip_id!r} segment {seg_name!r} invalid shape"
                        )

    state_mapping = manifest["stateMapping"]
    if not isinstance(state_mapping, Mapping):
        errors.append("stateMapping must be an object")
        return errors

    expected_sm_keys = {
        "activity_mode",
        "affect_flavors",
        "feed",
        "touch",
        "background_glint",
        "edge_peek",
    }
    if set(state_mapping.keys()) != expected_sm_keys:
        errors.append(f"stateMapping keys mismatch: got {sorted(state_mapping.keys())}")
        return errors

    def _check_entry(prefix: str, entry: Any) -> None:
        if not isinstance(entry, Mapping):
            errors.append(f"{prefix} must be an object")
            return
        extra_entry_keys = set(entry.keys()) - {"primary", "fallbacks", "sound"}
        if extra_entry_keys:
            errors.append(f"{prefix} unexpected keys: {sorted(extra_entry_keys)}")
        primary = entry.get("primary")
        if not isinstance(primary, str) or primary not in clips:
            errors.append(f"{prefix}.primary references missing clip {primary!r}")
        fallbacks = entry.get("fallbacks")
        if not isinstance(fallbacks, list):
            errors.append(f"{prefix}.fallbacks must be a list")
        else:
            for fb in fallbacks:
                if not isinstance(fb, str) or fb not in clips:
                    errors.append(f"{prefix}.fallbacks references missing clip {fb!r}")
        if "sound" in entry and (
            not isinstance(entry["sound"], str)
            or entry["sound"] not in CANONICAL_SOUNDS
        ):
            errors.append(f"{prefix}.sound invalid: {entry['sound']!r}")

    act_map = state_mapping["activity_mode"]
    if not isinstance(act_map, Mapping) or set(act_map.keys()) != set(
        REQUIRED_ACTIVITY_MODES
    ):
        errors.append("stateMapping.activity_mode must cover all 4 activity modes")
    else:
        for mode in REQUIRED_ACTIVITY_MODES:
            _check_entry(f"stateMapping.activity_mode.{mode}", act_map[mode])

    aff_map = state_mapping["affect_flavors"]
    if not isinstance(aff_map, Mapping) or set(aff_map.keys()) != set(
        REQUIRED_AFFECT_FLAVORS
    ):
        errors.append("stateMapping.affect_flavors must cover all 8 affect flavors")
    else:
        for flavor in REQUIRED_AFFECT_FLAVORS:
            _check_entry(f"stateMapping.affect_flavors.{flavor}", aff_map[flavor])

    feed = state_mapping["feed"]
    if not isinstance(feed, Mapping):
        errors.append("stateMapping.feed must be an object")
    else:
        extra_feed_keys = set(feed.keys()) - {"default", "snack", "sound", "keywords"}
        if extra_feed_keys:
            errors.append(
                f"stateMapping.feed unexpected keys: {sorted(extra_feed_keys)}"
            )
        for fk in ("default", "snack"):
            fval = feed.get(fk)
            if not isinstance(fval, str) or fval not in clips:
                errors.append(
                    f"stateMapping.feed.{fk} references missing clip {fval!r}"
                )
        fsound = feed.get("sound")
        if not isinstance(fsound, str) or fsound not in CANONICAL_SOUNDS:
            errors.append(f"stateMapping.feed.sound invalid: {fsound!r}")
        kws = feed.get("keywords")
        if not isinstance(kws, Mapping):
            errors.append("stateMapping.feed.keywords must be an object")
        else:
            for kw, target in kws.items():
                if not isinstance(kw, str):
                    errors.append(f"stateMapping.feed.keywords key must be str: {kw!r}")
                if not isinstance(target, str) or target not in clips:
                    errors.append(
                        f"stateMapping.feed.keywords[{kw!r}] references missing clip {target!r}"
                    )

    touch = state_mapping["touch"]
    if not isinstance(touch, Mapping):
        errors.append("stateMapping.touch must be an object")
    else:
        extra_touch_keys = set(touch.keys()) - {
            "drag",
            "tap",
            "double_tap",
            "stroke",
            "zones",
            "landSound",
        }
        if extra_touch_keys:
            errors.append(
                f"stateMapping.touch unexpected keys: {sorted(extra_touch_keys)}"
            )
        for tk in ("drag", "tap", "double_tap", "stroke"):
            tval = touch.get(tk)
            if not isinstance(tval, str) or tval not in clips:
                errors.append(
                    f"stateMapping.touch.{tk} references missing clip {tval!r}"
                )
        if "landSound" in touch and (
            not isinstance(touch["landSound"], str)
            or touch["landSound"] not in CANONICAL_SOUNDS
        ):
            errors.append(
                f"stateMapping.touch.landSound invalid: {touch['landSound']!r}"
            )
        zones = touch.get("zones")
        if not isinstance(zones, Mapping) or set(zones.keys()) != {
            "head",
            "cheek",
            "body",
        }:
            errors.append("stateMapping.touch.zones must cover head, cheek, body")
        else:
            for zn, zspec in zones.items():
                if not isinstance(zspec, Mapping):
                    errors.append(f"stateMapping.touch.zones.{zn} must be an object")
                    continue
                extra_zone_keys = set(zspec.keys()) - {"clip", "sound"}
                if extra_zone_keys:
                    errors.append(
                        f"stateMapping.touch.zones.{zn} unexpected keys: {sorted(extra_zone_keys)}"
                    )
                zclip = zspec.get("clip")
                if not isinstance(zclip, str) or zclip not in clips:
                    errors.append(
                        f"stateMapping.touch.zones.{zn}.clip missing: {zclip!r}"
                    )
                zsound = zspec.get("sound")
                if not isinstance(zsound, str) or zsound not in CANONICAL_SOUNDS:
                    errors.append(
                        f"stateMapping.touch.zones.{zn}.sound invalid: {zsound!r}"
                    )

    glint = state_mapping["background_glint"]
    if not isinstance(glint, Mapping) or set(glint.keys()) != {
        "think",
        "tool",
        "note",
        "code",
        "result",
    }:
        errors.append(
            "stateMapping.background_glint must cover think, tool, note, code, result"
        )
    else:
        for gk, gclip in glint.items():
            if not isinstance(gclip, str) or gclip not in clips:
                errors.append(
                    f"stateMapping.background_glint.{gk} references missing clip"
                )

    edge = state_mapping["edge_peek"]
    if not isinstance(edge, Mapping) or set(edge.keys()) != {"peek", "wave"}:
        errors.append("stateMapping.edge_peek must cover peek and wave")
    else:
        for ek, eclip in edge.items():
            if not isinstance(eclip, str) or eclip not in clips:
                errors.append(f"stateMapping.edge_peek.{ek} references missing clip")

    return errors


def import_asset_pack(
    *,
    source_dir: Path,
    out_dir: Path,
    pack_id: str = "catgirl_default",
    display_name: str = "Catgirl Default",
    mode: str = "auto",
    tier: str = "core",
    ffmpeg_path: str | None = None,
    workers: int = DEFAULT_BAKE_WORKERS,
) -> ImportSummary:
    """Import an external asset pack into ``out_dir`` and emit a validated manifest."""
    validate_clip_id(pack_id)
    if not display_name or not display_name.strip() or len(display_name.strip()) > 120:
        raise AssetPackError("display_name must be a non-empty string up to 120 chars")
    clean_display_name = display_name.strip()

    if mode not in {"auto", "spritesheet", "webm"}:
        raise AssetPackError(f"unsupported mode: {mode!r}")
    if tier not in {"core", "full"}:
        raise AssetPackError(f"unsupported tier: {tier!r}")

    source_root = Path(source_dir)
    out_root = Path(out_dir)
    if out_root.is_symlink():
        raise AssetPackError("output directory cannot be a symlink")
    if out_root.exists() and not out_root.is_dir():
        raise AssetPackError("output path exists and is not a directory")

    selected_clips, sound_files, idle_png = _discover_source_assets(source_root, tier)

    resolved_source = source_root.resolve()
    resolved_out = out_root.resolve()
    if (
        resolved_out == resolved_source
        or resolved_out.is_relative_to(resolved_source)
        or resolved_source.is_relative_to(resolved_out)
    ):
        raise AssetPackError(
            "output directory cannot be identical to or nested with source directory"
        )

    ffmpeg_bin = _resolve_ffmpeg(ffmpeg_path)
    if mode == "spritesheet":
        if not ffmpeg_bin:
            raise AssetPackError(
                "ffmpeg executable not found; install ffmpeg or pass --mode webm"
            )
        effective_kind = "spritesheet"
    elif mode == "webm":
        effective_kind = "webm"
    else:
        effective_kind = "spritesheet" if ffmpeg_bin else "webm"

    out_root.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = Path(
        tempfile.mkdtemp(prefix=f".{out_root.name}.staging_", dir=out_root.parent)
    )
    try:
        sprites_out_dir = _resolve_contained_path(staging_dir, "sprites")
        sounds_out_dir = _resolve_contained_path(staging_dir, "sounds")
        clips_out_dir = _resolve_contained_path(staging_dir, "clips")
        sprites_out_dir.mkdir(parents=True, exist_ok=True)
        sounds_out_dir.mkdir(parents=True, exist_ok=True)
        clips_out_dir.mkdir(parents=True, exist_ok=True)

        idle_rel = "sprites/idle.png"
        shutil.copy2(idle_png, _resolve_contained_path(staging_dir, idle_rel))

        # Preserve optional pre-baked side_peek.webp if present in source or existing output pack.
        optional_side_peek_rel = "sprites/side_peek.webp"
        for candidate_side_peek in (
            source_root / "assets" / "sprites" / "side_peek.webp",
            out_root / "sprites" / "side_peek.webp",
        ):
            if candidate_side_peek.is_file() and not candidate_side_peek.is_symlink():
                shutil.copy2(
                    candidate_side_peek,
                    _resolve_contained_path(staging_dir, optional_side_peek_rel),
                )
                break

        sounds_manifest: dict[str, str] = {}
        for sound_name in CANONICAL_SOUNDS:
            sound_rel = f"sounds/{sound_name}.wav"
            shutil.copy2(
                sound_files[sound_name],
                _resolve_contained_path(staging_dir, sound_rel),
            )
            sounds_manifest[sound_name] = sound_rel

        clips_manifest: dict[str, dict[str, Any]] = {}
        if effective_kind == "spritesheet":
            assert ffmpeg_bin is not None
            max_workers = max(1, min(8, int(workers)))
            baked_results: dict[
                str, tuple[list[str], dict[str, int], _ClipVisualBounds | None]
            ] = {}

            def _bake_one(
                item: tuple[str, Path],
            ) -> tuple[str, list[str], dict[str, int], _ClipVisualBounds | None]:
                cid, webm_path = item
                files_rel, sheet_meta, bounds = _bake_clip_with_bounds(
                    ffmpeg_bin=ffmpeg_bin,
                    src_webm=webm_path,
                    out_root=staging_dir,
                    clip_id=cid,
                )
                return cid, files_rel, sheet_meta, bounds

            if max_workers == 1 or len(selected_clips) <= 2:
                for item in selected_clips.items():
                    cid, files_rel, sheet_meta, bounds = _bake_one(item)
                    baked_results[cid] = (files_rel, sheet_meta, bounds)
            else:
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    for cid, files_rel, sheet_meta, bounds in pool.map(
                        _bake_one, selected_clips.items()
                    ):
                        baked_results[cid] = (files_rel, sheet_meta, bounds)

            bounds_map = {
                cid: bounds
                for cid, (_files, _meta, bounds) in baked_results.items()
                if bounds is not None
            }
            norm_metrics = _compute_normalized_render_metrics(
                bounds_map, SPRITESHEET_FRAME_H
            )

            for clip_id in selected_clips:
                clip_tier = "core" if clip_id in CORE_24_SET else "extended"
                segments = _build_clip_segments(clip_id, selected_clips)
                files_rel, sheet_meta, _bounds = baked_results[clip_id]
                render_scale, render_offset_y = norm_metrics.get(clip_id, (1.0, 0.0))
                clip_entry: dict[str, Any] = {
                    "files": files_rel,
                    "fps": SPRITESHEET_FPS,
                    "renderScale": render_scale,
                    "renderOffsetY": render_offset_y,
                    "loop": clip_id in LOOPING_CLIPS,
                    "tier": clip_tier,
                    "spritesheet": sheet_meta,
                }
                if segments is not None:
                    clip_entry["segments"] = segments
                clips_manifest[clip_id] = clip_entry
        else:
            for clip_id, src_webm in selected_clips.items():
                clip_tier = "core" if clip_id in CORE_24_SET else "extended"
                segments = _build_clip_segments(clip_id, selected_clips)
                clip_rel = f"clips/{clip_id}.webm"
                shutil.copy2(src_webm, _resolve_contained_path(staging_dir, clip_rel))
                clip_entry = {
                    "files": [clip_rel],
                    "fps": WEBM_FPS,
                    "renderScale": 1.0,
                    "renderOffsetY": 0.0,
                    "loop": clip_id in LOOPING_CLIPS,
                    "tier": clip_tier,
                }
                if segments is not None:
                    clip_entry["segments"] = segments
                clips_manifest[clip_id] = clip_entry

        manifest: dict[str, Any] = {
            "schemaVersion": SCHEMA_VERSION,
            "packId": pack_id,
            "displayName": clean_display_name,
            "assetKind": effective_kind,
            "tier": tier,
            "frameW": SPRITESHEET_FRAME_W
            if effective_kind == "spritesheet"
            else WEBM_FRAME_W,
            "frameH": SPRITESHEET_FRAME_H
            if effective_kind == "spritesheet"
            else WEBM_FRAME_H,
            "fallbackIdle": idle_rel,
            "sounds": sounds_manifest,
            "stateMapping": build_state_mapping(clips_manifest),
            "clips": clips_manifest,
        }

        validation_errors = validate_manifest(manifest)
        if validation_errors:
            raise AssetPackError(
                f"generated manifest failed validation: {'; '.join(validation_errors)}"
            )

        staged_manifest = _resolve_contained_path(staging_dir, "manifest.json")
        staged_manifest.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        _swap_staging_into_output(staging_dir, out_root)
    except Exception:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    return ImportSummary(
        pack_id=pack_id,
        asset_kind=effective_kind,
        tier=tier,
        clip_count=len(clips_manifest),
        sound_count=len(sounds_manifest),
        manifest_path=out_root / "manifest.json",
    )


def _swap_staging_into_output(staging_dir: Path, out_root: Path) -> None:
    """Atomically replace ``out_root`` with ``staging_dir``, rolling back on failure."""
    backup_dir: Path | None = None
    if out_root.exists():
        backup_dir = Path(
            tempfile.mkdtemp(prefix=f".{out_root.name}.backup_", dir=out_root.parent)
        )
        backup_dir.rmdir()
        os.replace(out_root, backup_dir)
    try:
        os.replace(staging_dir, out_root)
    except Exception as swap_exc:
        if backup_dir is not None and backup_dir.exists() and not out_root.exists():
            try:
                os.replace(backup_dir, out_root)
            except OSError as rollback_exc:
                raise AssetPackError(
                    f"failed to swap staged pack into output ({swap_exc}) "
                    f"and failed to restore backup {backup_dir.name!r} ({rollback_exc})"
                ) from swap_exc
        raise
    if backup_dir is not None and backup_dir.exists():
        shutil.rmtree(backup_dir, ignore_errors=True)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Offline asset pack importer for MUAI Desktop Companion."
    )
    parser.add_argument(
        "--source",
        required=True,
        type=Path,
        help="Path to the unpacked source asset pack directory.",
    )
    parser.add_argument(
        "--out",
        required=True,
        type=Path,
        help="Destination pack directory (typically Desktop/assets/packs/<pack_id>).",
    )
    parser.add_argument(
        "--pack-id",
        default="catgirl_default",
        help="Neutral snake_case pack identifier (default: catgirl_default).",
    )
    parser.add_argument(
        "--display-name",
        default="Catgirl Default",
        help="Human-readable pack display name (default: Catgirl Default).",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "spritesheet", "webm"),
        default="auto",
        help="Asset output mode: auto (ffmpeg spritesheet else webm), spritesheet, or webm.",
    )
    parser.add_argument(
        "--tier",
        choices=("core", "full"),
        default="core",
        help="Clip coverage tier: core (Core 24 baseline) or full (all discovered clips).",
    )
    parser.add_argument(
        "--ffmpeg",
        default=None,
        help="Optional explicit path to ffmpeg executable.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_BAKE_WORKERS,
        help=f"Parallel ffmpeg baking workers (default: {DEFAULT_BAKE_WORKERS}).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        summary = import_asset_pack(
            source_dir=args.source,
            out_dir=args.out,
            pack_id=args.pack_id,
            display_name=args.display_name,
            mode=args.mode,
            tier=args.tier,
            ffmpeg_path=args.ffmpeg,
            workers=args.workers,
        )
    except AssetPackError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(
        f"Imported pack '{summary.pack_id}' "
        f"(assetKind={summary.asset_kind}, tier={summary.tier}, "
        f"clips={summary.clip_count}, sounds={summary.sound_count})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
