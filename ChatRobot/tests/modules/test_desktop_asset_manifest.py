"""Offline contract tests for Desktop Phase 0 asset manifest, licenses, and importer."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar
from unittest import mock

from PIL import Image

CHATROBOT_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = CHATROBOT_ROOT.parent
DESKTOP_ROOT = REPO_ROOT / "Desktop"
SCHEMA_PATH = DESKTOP_ROOT / "assets" / "manifest.schema.json"
LICENSES_PATH = DESKTOP_ROOT / "THIRD_PARTY_LICENSES.md"
PLACEHOLDER_PATH = DESKTOP_ROOT / "assets" / "fallback" / "idle_placeholder.png"
IMPORTER_PATH = DESKTOP_ROOT / "scripts" / "import_asset_pack.py"
GITIGNORE_PATH = REPO_ROOT / ".gitignore"

MODEL_VERSION_RE = re.compile(
    r"(?i)\b(?:o[1-4](?:[-_.](?:mini|preview|pro))?"
    r"|gemini|gemma|gpt|claude|deepseek|qwen|llama|mistral)"
    r"[-_.:/ ]*v?\d[\w.-]*(?=$|[^A-Za-z0-9])"
)


def _load_importer_module() -> ModuleType:
    module_name = "_muai_desktop_import_asset_pack"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, IMPORTER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _create_synthetic_source_pack(
    root: Path,
    *,
    importer: ModuleType,
    extra_clips: tuple[str, ...] = (),
) -> Path:
    source = root / "source_pack"
    webm_dir = source / "assets" / "webm"
    sounds_dir = source / "assets" / "sounds"
    sprites_dir = source / "assets" / "sprites"
    webm_dir.mkdir(parents=True, exist_ok=True)
    sounds_dir.mkdir(parents=True, exist_ok=True)
    sprites_dir.mkdir(parents=True, exist_ok=True)

    for clip_id in (*importer.CORE_24_CLIPS, *extra_clips):
        (webm_dir / f"{clip_id}.webm").write_bytes(b"WEBM_SYNTHETIC_" + clip_id.encode("ascii"))

    for sound_name in importer.CANONICAL_SOUNDS:
        (sounds_dir / f"{sound_name}.wav").write_bytes(
            b"RIFF_SYNTHETIC_" + sound_name.encode("ascii")
        )

    img = Image.new("RGBA", (32, 32), (255, 240, 200, 180))
    img.save(sprites_dir / "idle.png", format="PNG")
    return source


class TestDesktopAssetManifestContract(unittest.TestCase):
    importer: ClassVar[Any]

    @classmethod
    def setUpClass(cls) -> None:
        cls.importer = _load_importer_module()

    def test_gitignore_blocks_desktop_packs_and_build_artifacts(self) -> None:
        lines = {
            line.strip()
            for line in GITIGNORE_PATH.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        for required_rule in (
            "Desktop/assets/packs/",
            "Desktop/node_modules/",
            "Desktop/dist/",
            "Desktop/src-tauri/target/",
        ):
            self.assertIn(required_rule, lines)

    def test_third_party_licenses_contains_all_three_mit_attributions_and_notice(self) -> None:
        content = LICENSES_PATH.read_text(encoding="utf-8")
        for expected in (
            "Chenxuan-Xie/antigravity-gemini-pet",
            "Copyright (c) 2026 Chenxuan Xie and Contributors",
            "oliverpan0755/antigravity-pet",
            "Copyright (c) 2026 Pangloss",
            "PC2005-cloud/dsh-pet",
            "MIT License",
            "non-commercial",
            "NOT an official Google or Gemini character",
            "Desktop/assets/packs/",
        ):
            self.assertIn(expected, content)
        self.assertGreaterEqual(
            content.count("Permission is hereby granted, free of charge"),
            3,
        )

    def test_fallback_idle_placeholder_is_valid_small_rgba_png(self) -> None:
        self.assertTrue(PLACEHOLDER_PATH.is_file())
        size_bytes = PLACEHOLDER_PATH.stat().st_size
        self.assertGreater(size_bytes, 0)
        self.assertLess(size_bytes, 64 * 1024)
        with Image.open(PLACEHOLDER_PATH) as img:
            self.assertEqual(img.format, "PNG")
            self.assertEqual(img.mode, "RGBA")
            self.assertGreaterEqual(img.width, 64)
            self.assertGreaterEqual(img.height, 64)
            alpha_extrema = img.getchannel("A").getextrema()
            self.assertEqual(alpha_extrema[0], 0, "placeholder should keep transparent background")
            self.assertGreater(alpha_extrema[1], 0, "placeholder should contain visible artwork")

    def test_manifest_schema_enforces_required_top_level_and_clip_fields(self) -> None:
        schema: dict[str, Any] = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertEqual(
            set(schema["required"]),
            {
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
            },
        )
        self.assertEqual(schema["properties"]["schemaVersion"]["const"], 1)
        self.assertEqual(
            schema["properties"]["assetKind"]["enum"],
            ["spritesheet", "webm", "static"],
        )
        self.assertEqual(
            set(schema["properties"]["sounds"]["required"]),
            set(self.importer.CANONICAL_SOUNDS),
        )
        clip_spec = schema["$defs"]["clipSpec"]
        self.assertEqual(
            set(clip_spec["required"]),
            {"files", "fps", "renderScale", "renderOffsetY", "loop", "tier"},
        )
        self.assertIn("spritesheet", clip_spec["properties"])
        self.assertIn("segments", clip_spec["properties"])
        self.assertEqual(
            set(schema["$defs"]["spritesheetSpec"]["required"]),
            {"cols", "rows", "frameCount", "frameW", "frameH"},
        )

    def test_core_24_catalog_and_state_mapping_completeness(self) -> None:
        core_clips = self.importer.CORE_24_CLIPS
        self.assertEqual(len(core_clips), 24)
        self.assertEqual(len(set(core_clips)), 24)
        for clip_id in core_clips:
            self.importer.validate_clip_id(clip_id)

        available = {clip_id: True for clip_id in core_clips}
        mapping = self.importer.build_state_mapping(available)
        self.assertEqual(
            set(mapping["activity_mode"].keys()),
            {"活跃", "摸鱼", "犯困", "休眠"},
        )
        self.assertEqual(
            set(mapping["affect_flavors"].keys()),
            {
                "joy_smug",
                "warm_cozy",
                "flustered",
                "excited",
                "hurt_chain",
                "angry",
                "worried",
                "down_guilty",
            },
        )
        self.assertEqual(
            set(mapping["background_glint"].keys()),
            {"think", "tool", "note", "code", "result"},
        )
        self.assertEqual(set(mapping["edge_peek"].keys()), {"peek", "wave"})

    def test_no_model_version_strings_in_importer_or_schema(self) -> None:
        for path in (IMPORTER_PATH, SCHEMA_PATH):
            text = path.read_text(encoding="utf-8")
            matches = [m.group(0) for m in MODEL_VERSION_RE.finditer(text)]
            self.assertEqual(matches, [], f"unexpected model version match in {path.name}")

    def test_import_webm_core_and_full_tiers_on_synthetic_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            extra = ("eat_hotpot", "act_doze_wake", "play_gemini_stars")
            source = _create_synthetic_source_pack(
                tmp_root, importer=self.importer, extra_clips=extra
            )

            core_out = tmp_root / "out_core"
            core_summary = self.importer.import_asset_pack(
                source_dir=source,
                out_dir=core_out,
                mode="webm",
                tier="core",
            )
            self.assertEqual(core_summary.asset_kind, "webm")
            self.assertEqual(core_summary.tier, "core")
            self.assertEqual(core_summary.clip_count, 24)
            self.assertEqual(core_summary.sound_count, 7)

            raw_core = (core_out / "manifest.json").read_text(encoding="utf-8")
            self.assertNotIn(str(tmp_root), raw_core)
            core_manifest = json.loads(raw_core)
            self.assertEqual(self.importer.validate_manifest(core_manifest), [])
            self.assertEqual(core_manifest["frameW"], 1280)
            self.assertEqual(core_manifest["frameH"], 720)
            self.assertEqual(core_manifest["clips"]["idle"]["fps"], 24)
            self.assertEqual(core_manifest["clips"]["idle"]["files"], ["clips/idle.webm"])
            self.assertEqual(core_manifest["stateMapping"]["feed"]["keywords"]["火锅"], "eat_snack")
            self.assertNotIn("eat_hotpot", core_manifest["clips"])
            self.assertTrue((core_out / "sprites" / "idle.png").is_file())
            self.assertTrue((core_out / "sounds" / "nya.wav").is_file())

            full_out = tmp_root / "out_full"
            full_summary = self.importer.import_asset_pack(
                source_dir=source,
                out_dir=full_out,
                mode="webm",
                tier="full",
            )
            self.assertEqual(full_summary.clip_count, 24 + len(extra))
            full_manifest = json.loads((full_out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(self.importer.validate_manifest(full_manifest), [])
            self.assertEqual(full_manifest["clips"]["eat_hotpot"]["tier"], "extended")
            self.assertEqual(
                full_manifest["stateMapping"]["feed"]["keywords"]["火锅"], "eat_hotpot"
            )
            self.assertEqual(
                full_manifest["clips"]["act_nap"]["segments"]["end"],
                {"clip": "act_doze_wake"},
            )

    def test_auto_mode_falls_back_to_webm_when_ffmpeg_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            source = _create_synthetic_source_pack(tmp_root, importer=self.importer)
            out_dir = tmp_root / "out_auto"
            with mock.patch.object(self.importer.shutil, "which", return_value=None):
                summary = self.importer.import_asset_pack(
                    source_dir=source,
                    out_dir=out_dir,
                    mode="auto",
                    tier="core",
                )
            self.assertEqual(summary.asset_kind, "webm")
            manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["assetKind"], "webm")
            self.assertEqual(self.importer.validate_manifest(manifest), [])

            with (
                mock.patch.object(self.importer.shutil, "which", return_value=None),
                self.assertRaises(self.importer.AssetPackError),
            ):
                self.importer.import_asset_pack(
                    source_dir=source,
                    out_dir=tmp_root / "out_fail_sheet",
                    mode="spritesheet",
                    tier="core",
                )

    def test_spritesheet_mode_bakes_multipage_webp_with_mocked_ffmpeg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            source = _create_synthetic_source_pack(tmp_root, importer=self.importer)
            out_dir = tmp_root / "out_sheets"

            def _fake_ffmpeg(cmd: list[str], **_kwargs: Any) -> Any:
                pattern = Path(cmd[-1])
                frame_dir = pattern.parent
                clip_stem = Path(cmd[cmd.index("-i") + 1]).stem
                # Produce 50 frames for idle (2 sheets of 48) and 2 frames for other clips.
                count = 50 if clip_stem == "idle" else 2
                frame = Image.new("RGBA", (600, 400), (120, 180, 255, 200))
                for idx in range(1, count + 1):
                    frame.save(frame_dir / f"frame_{idx:04d}.png", format="PNG")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.object(self.importer.shutil, "which", return_value="mock_ffmpeg"),
                mock.patch.object(self.importer.subprocess, "run", side_effect=_fake_ffmpeg),
                mock.patch.object(self.importer, "SPRITESHEET_WEBP_METHOD", 0),
            ):
                summary = self.importer.import_asset_pack(
                    source_dir=source,
                    out_dir=out_dir,
                    mode="spritesheet",
                    tier="core",
                )

            self.assertEqual(summary.asset_kind, "spritesheet")
            manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(self.importer.validate_manifest(manifest), [])
            self.assertEqual(manifest["frameW"], 600)
            self.assertEqual(manifest["frameH"], 400)
            idle_clip = manifest["clips"]["idle"]
            self.assertEqual(idle_clip["fps"], 12)
            self.assertEqual(
                idle_clip["files"],
                ["clips/idle/sheet_000.webp", "clips/idle/sheet_001.webp"],
            )
            self.assertEqual(
                idle_clip["spritesheet"],
                {"cols": 8, "rows": 6, "frameCount": 50, "frameW": 600, "frameH": 400},
            )
            sheet_path = out_dir / "clips" / "idle" / "sheet_000.webp"
            self.assertTrue(sheet_path.is_file())
            with Image.open(sheet_path) as sheet_img:
                self.assertEqual(sheet_img.format, "WEBP")
                self.assertEqual(sheet_img.size, (4800, 2400))

    def test_path_traversal_and_unsafe_inputs_are_rejected(self) -> None:
        unsafe_paths = (
            "",
            "../secret.png",
            "clips/../secret.webm",
            "./clips/idle.webm",
            "/etc/passwd",
            "C:/temp/idle.webm",
            "clips\\idle.webm",
            "clips/idle\x00.webm",
            "clips/idle\n.webm",
        )
        for bad in unsafe_paths:
            with self.subTest(bad=bad), self.assertRaises(self.importer.AssetPackError):
                self.importer.validate_safe_relpath(bad)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            source = _create_synthetic_source_pack(tmp_root, importer=self.importer)

            with self.assertRaises(self.importer.AssetPackError):
                self.importer.import_asset_pack(
                    source_dir=source,
                    out_dir=tmp_root / "bad_pack_id",
                    pack_id="../escape",
                    mode="webm",
                )

            with self.assertRaises(self.importer.AssetPackError):
                self.importer.import_asset_pack(
                    source_dir=source,
                    out_dir=source / "nested_out",
                    mode="webm",
                )

            # Unsafe filename inside assets/webm
            (source / "assets" / "webm" / "Bad-Clip!.webm").write_bytes(b"bad")
            with self.assertRaises(self.importer.AssetPackError):
                self.importer.import_asset_pack(
                    source_dir=source,
                    out_dir=tmp_root / "out_bad_name",
                    mode="webm",
                )
            (source / "assets" / "webm" / "Bad-Clip!.webm").unlink()

            # Missing required core clip
            (source / "assets" / "webm" / "idle.webm").unlink()
            with self.assertRaises(self.importer.AssetPackError):
                self.importer.import_asset_pack(
                    source_dir=source,
                    out_dir=tmp_root / "out_missing_core",
                    mode="webm",
                )

    def test_validate_manifest_catches_tampered_paths_and_broken_refs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            source = _create_synthetic_source_pack(tmp_root, importer=self.importer)
            out_dir = tmp_root / "out"
            self.importer.import_asset_pack(source_dir=source, out_dir=out_dir, mode="webm")
            manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(self.importer.validate_manifest(manifest), [])

            bad_traversal = json.loads(json.dumps(manifest))
            bad_traversal["clips"]["idle"]["files"] = ["../escape.webm"]
            self.assertTrue(self.importer.validate_manifest(bad_traversal))

            bad_ref = json.loads(json.dumps(manifest))
            bad_ref["stateMapping"]["edge_peek"]["peek"] = "nonexistent_clip"
            self.assertTrue(self.importer.validate_manifest(bad_ref))

            bad_version = json.loads(json.dumps(manifest))
            bad_version["schemaVersion"] = 2
            self.assertTrue(self.importer.validate_manifest(bad_version))

    def test_validate_manifest_strict_types_finite_numbers_and_spritesheet_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            source = _create_synthetic_source_pack(tmp_root, importer=self.importer)
            out_dir = tmp_root / "out"
            self.importer.import_asset_pack(source_dir=source, out_dir=out_dir, mode="webm")
            base = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))

            # Non-string fallbackIdle / sounds / files must produce validation errors, not TypeError.
            bad_idle = json.loads(json.dumps(base))
            bad_idle["fallbackIdle"] = 123
            self.assertTrue(self.importer.validate_manifest(bad_idle))

            bad_sound = json.loads(json.dumps(base))
            bad_sound["sounds"]["nya"] = 456
            self.assertTrue(self.importer.validate_manifest(bad_sound))

            bad_file = json.loads(json.dumps(base))
            bad_file["clips"]["idle"]["files"] = [789]
            self.assertTrue(self.importer.validate_manifest(bad_file))

            # Non-finite numbers (NaN / Inf / -Inf) must be rejected.
            for field, bad_value in (
                ("fps", float("nan")),
                ("fps", float("inf")),
                ("renderScale", float("nan")),
                ("renderScale", float("-inf")),
                ("renderOffsetY", float("nan")),
                ("renderOffsetY", float("inf")),
            ):
                with self.subTest(field=field, bad_value=bad_value):
                    bad_num = json.loads(json.dumps(base))
                    bad_num["clips"]["idle"][field] = bad_value
                    self.assertTrue(self.importer.validate_manifest(bad_num))

            # Spritesheet schema bounds and sheet file count consistency.
            sheet_manifest = json.loads(json.dumps(base))
            sheet_manifest["assetKind"] = "spritesheet"
            for clip_id, clip_spec in sheet_manifest["clips"].items():
                clip_spec["files"] = [f"clips/{clip_id}/sheet_000.webp"]
                clip_spec["spritesheet"] = {
                    "cols": 8,
                    "rows": 6,
                    "frameCount": 12,
                    "frameW": 600,
                    "frameH": 400,
                }
            self.assertEqual(self.importer.validate_manifest(sheet_manifest), [])

            bad_cols = json.loads(json.dumps(sheet_manifest))
            bad_cols["clips"]["idle"]["spritesheet"]["cols"] = 65
            self.assertTrue(self.importer.validate_manifest(bad_cols))

            bad_fw = json.loads(json.dumps(sheet_manifest))
            bad_fw["clips"]["idle"]["spritesheet"]["frameW"] = 5000
            self.assertTrue(self.importer.validate_manifest(bad_fw))

            bad_sheet_count = json.loads(json.dumps(sheet_manifest))
            bad_sheet_count["clips"]["idle"]["spritesheet"]["frameCount"] = 50
            # 50 frames with 8x6=48/sheet requires 2 files, but only 1 file is listed.
            self.assertTrue(self.importer.validate_manifest(bad_sheet_count))

    def test_staging_atomic_swap_removes_stale_files_and_cleans_up_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            source = _create_synthetic_source_pack(
                tmp_root, importer=self.importer, extra_clips=("eat_hotpot",)
            )
            out_dir = tmp_root / "pack_out"

            # First import full tier (includes eat_hotpot.webm).
            self.importer.import_asset_pack(
                source_dir=source, out_dir=out_dir, mode="webm", tier="full"
            )
            self.assertTrue((out_dir / "clips" / "eat_hotpot.webm").is_file())

            # Re-import core tier into the same out_dir: stale extended clip must be removed.
            self.importer.import_asset_pack(
                source_dir=source, out_dir=out_dir, mode="webm", tier="core"
            )
            self.assertFalse((out_dir / "clips" / "eat_hotpot.webm").exists())
            self.assertEqual(
                [
                    p.name
                    for p in tmp_root.iterdir()
                    if ".staging_" in p.name or ".backup_" in p.name
                ],
                [],
            )

            # Failure during subsequent import must preserve existing out_dir and leave zero staging dirs.
            original_manifest = (out_dir / "manifest.json").read_text(encoding="utf-8")
            with (
                mock.patch.object(self.importer.shutil, "which", return_value="mock_ffmpeg"),
                mock.patch.object(
                    self.importer.subprocess,
                    "run",
                    return_value=mock.Mock(returncode=1, stdout="", stderr="boom"),
                ),
                self.assertRaises(self.importer.AssetPackError),
            ):
                self.importer.import_asset_pack(
                    source_dir=source, out_dir=out_dir, mode="spritesheet", tier="core"
                )
            self.assertEqual(
                (out_dir / "manifest.json").read_text(encoding="utf-8"),
                original_manifest,
            )
            self.assertEqual(
                [
                    p.name
                    for p in tmp_root.iterdir()
                    if ".staging_" in p.name or ".backup_" in p.name
                ],
                [],
            )

    def test_dangling_symlink_output_file_and_duplicate_clip_id_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            source = _create_synthetic_source_pack(tmp_root, importer=self.importer)

            # Regular file at out_dir is rejected.
            file_out = tmp_root / "not_a_dir"
            file_out.write_text("occupied", encoding="utf-8")
            with self.assertRaises(self.importer.AssetPackError):
                self.importer.import_asset_pack(source_dir=source, out_dir=file_out, mode="webm")

            # Dangling symlink (is_symlink=True, exists=False) must still be rejected.
            dangling_out = tmp_root / "dangling_link"
            orig_is_symlink = Path.is_symlink

            def _fake_is_symlink(path_obj: Path) -> bool:
                if path_obj == dangling_out:
                    return True
                return orig_is_symlink(path_obj)

            with (
                mock.patch.object(Path, "is_symlink", _fake_is_symlink),
                self.assertRaises(self.importer.AssetPackError),
            ):
                self.importer.import_asset_pack(
                    source_dir=source, out_dir=dangling_out, mode="webm"
                )

            # Duplicate clip stem (e.g. idle.webm + idle.WEBM on case-sensitive FS) is rejected.
            webm_dir = source / "assets" / "webm"
            orig_iterdir = Path.iterdir
            idle_path = webm_dir / "idle.webm"

            def _fake_iterdir(path_obj: Path) -> Any:
                entries = list(orig_iterdir(path_obj))
                if path_obj == webm_dir:
                    entries.append(idle_path)
                return iter(entries)

            with (
                mock.patch.object(Path, "iterdir", _fake_iterdir),
                self.assertRaises(self.importer.AssetPackError),
            ):
                self.importer.import_asset_pack(
                    source_dir=source, out_dir=tmp_root / "dup_out", mode="webm"
                )

    def test_spritesheet_numeric_frame_sort_timeout_and_frame_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            src_webm = tmp_root / "idle.webm"
            src_webm.write_bytes(b"WEBM")
            out_dir = tmp_root / "out"
            out_dir.mkdir()

            captured_cmds: list[list[str]] = []
            captured_timeouts: list[Any] = []

            def _fake_ffmpeg_order(cmd: list[str], **kwargs: Any) -> Any:
                captured_cmds.append(cmd)
                captured_timeouts.append(kwargs.get("timeout"))
                frame_dir = Path(cmd[-1]).parent
                # Write frame_10000 and frame_9999 so lexical order would reverse numeric order.
                Image.new("RGBA", (600, 400), (240, 20, 20, 255)).save(
                    frame_dir / "frame_9999.png", format="PNG"
                )
                Image.new("RGBA", (600, 400), (20, 40, 240, 255)).save(
                    frame_dir / "frame_10000.png", format="PNG"
                )
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.object(self.importer.subprocess, "run", side_effect=_fake_ffmpeg_order),
                mock.patch.object(self.importer, "SPRITESHEET_WEBP_METHOD", 0),
            ):
                files_rel, meta = self.importer._bake_clip_to_spritesheets(
                    ffmpeg_bin="mock_ffmpeg",
                    src_webm=src_webm,
                    out_root=out_dir,
                    clip_id="idle",
                )

            self.assertEqual(files_rel, ["clips/idle/sheet_000.webp"])
            self.assertEqual(meta["frameCount"], 2)
            self.assertEqual(captured_timeouts, [self.importer.FFMPEG_TIMEOUT_SECONDS])
            self.assertIn("-frames:v", captured_cmds[0])
            fv_idx = captured_cmds[0].index("-frames:v")
            self.assertEqual(captured_cmds[0][fv_idx + 1], str(self.importer.MAX_BAKED_FRAMES + 1))

            with Image.open(out_dir / files_rel[0]) as sheet:
                # Slot 0 (x=10, y=10) must be RED (frame_9999), slot 1 (x=610, y=10) must be BLUE (frame_10000).
                r0, _g0, b0, _a0 = sheet.getpixel((10, 10))
                r1, _g1, b1, _a1 = sheet.getpixel((610, 10))
                self.assertGreater(r0, 180)
                self.assertLess(b0, 80)
                self.assertGreater(b1, 180)
                self.assertLess(r1, 80)

            # TimeoutExpired must raise AssetPackError.
            with (
                mock.patch.object(
                    self.importer.subprocess,
                    "run",
                    side_effect=subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=120),
                ),
                self.assertRaises(self.importer.AssetPackError),
            ):
                self.importer._bake_clip_to_spritesheets(
                    ffmpeg_bin="mock_ffmpeg",
                    src_webm=src_webm,
                    out_root=out_dir,
                    clip_id="idle",
                )

            # Exceeding MAX_BAKED_FRAMES must raise AssetPackError.
            def _fake_ffmpeg_too_many(cmd: list[str], **_kwargs: Any) -> Any:
                frame_dir = Path(cmd[-1]).parent
                img = Image.new("RGBA", (600, 400), (100, 100, 100, 255))
                for idx in range(1, 5):
                    img.save(frame_dir / f"frame_{idx:04d}.png", format="PNG")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.object(self.importer, "MAX_BAKED_FRAMES", 3),
                mock.patch.object(
                    self.importer.subprocess, "run", side_effect=_fake_ffmpeg_too_many
                ),
                self.assertRaises(self.importer.AssetPackError),
            ):
                self.importer._bake_clip_to_spritesheets(
                    ffmpeg_bin="mock_ffmpeg",
                    src_webm=src_webm,
                    out_root=out_dir,
                    clip_id="idle",
                )

    def test_ffmpeg_fallback_isolates_partial_vp9_frames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            src_webm = tmp_root / "idle.webm"
            src_webm.write_bytes(b"WEBM")
            out_dir = tmp_root / "out"
            out_dir.mkdir()
            calls = 0

            def _fake_vp9_fail_then_auto_ok(cmd: list[str], **_kwargs: Any) -> Any:
                nonlocal calls
                calls += 1
                frame_dir = Path(cmd[-1]).parent
                if calls == 1:
                    # Attempt 1 (libvpx-vp9) emits 3 stale partial frames and fails.
                    stale = Image.new("RGBA", (600, 400), (255, 0, 0, 255))
                    for idx in range(1, 4):
                        stale.save(frame_dir / f"frame_{idx:04d}.png", format="PNG")
                    return mock.Mock(returncode=1, stdout="", stderr="vp9 decode error")
                # Attempt 2 (auto decoder) emits 1 clean green frame and succeeds.
                Image.new("RGBA", (600, 400), (0, 220, 40, 255)).save(
                    frame_dir / "frame_0001.png", format="PNG"
                )
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.object(
                    self.importer.subprocess, "run", side_effect=_fake_vp9_fail_then_auto_ok
                ),
                mock.patch.object(self.importer, "SPRITESHEET_WEBP_METHOD", 0),
            ):
                files_rel, meta = self.importer._bake_clip_to_spritesheets(
                    ffmpeg_bin="mock_ffmpeg",
                    src_webm=src_webm,
                    out_root=out_dir,
                    clip_id="idle",
                )

            self.assertEqual(calls, 2)
            self.assertEqual(meta["frameCount"], 1)
            with Image.open(out_dir / files_rel[0]) as sheet:
                r, g, b, _a = sheet.getpixel((10, 10))
                self.assertGreater(g, 180)
                self.assertLess(r, 80)
                self.assertLess(b, 80)

    def test_validate_manifest_unhashable_values_and_closed_object_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            source = _create_synthetic_source_pack(tmp_root, importer=self.importer)
            out_dir = tmp_root / "out"
            self.importer.import_asset_pack(source_dir=source, out_dir=out_dir, mode="webm")
            base = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))

            unhashable_mutations: list[tuple[str, Any]] = [
                ("assetKind", lambda m: m.__setitem__("assetKind", {})),
                ("tier", lambda m: m.__setitem__("tier", [])),
                ("clip_tier", lambda m: m["clips"]["idle"].__setitem__("tier", {})),
                (
                    "segment_clip",
                    lambda m: m["clips"]["act_nap"]["segments"]["start"].__setitem__("clip", []),
                ),
                ("feed_default", lambda m: m["stateMapping"]["feed"].__setitem__("default", [])),
                (
                    "feed_keyword",
                    lambda m: m["stateMapping"]["feed"]["keywords"].__setitem__("火锅", {}),
                ),
                ("touch_drag", lambda m: m["stateMapping"]["touch"].__setitem__("drag", [])),
                (
                    "touch_zone_clip",
                    lambda m: m["stateMapping"]["touch"]["zones"]["head"].__setitem__("clip", {}),
                ),
                (
                    "glint_think",
                    lambda m: m["stateMapping"]["background_glint"].__setitem__("think", []),
                ),
                (
                    "edge_peek",
                    lambda m: m["stateMapping"]["edge_peek"].__setitem__("peek", {}),
                ),
            ]
            for label, mutate in unhashable_mutations:
                with self.subTest(unhashable=label):
                    mutated = json.loads(json.dumps(base))
                    mutate(mutated)
                    errors = self.importer.validate_manifest(mutated)
                    self.assertTrue(errors, f"expected error for unhashable {label}")

            extra_key_mutations: list[tuple[str, Any]] = [
                (
                    "activity_entry",
                    lambda m: m["stateMapping"]["activity_mode"]["活跃"].__setitem__("extra", 1),
                ),
                ("feed", lambda m: m["stateMapping"]["feed"].__setitem__("extra", 1)),
                ("touch", lambda m: m["stateMapping"]["touch"].__setitem__("extra", 1)),
                (
                    "touch_zone",
                    lambda m: m["stateMapping"]["touch"]["zones"]["head"].__setitem__("extra", 1),
                ),
            ]
            for label, mutate in extra_key_mutations:
                with self.subTest(extra_key=label):
                    mutated = json.loads(json.dumps(base))
                    mutate(mutated)
                    errors = self.importer.validate_manifest(mutated)
                    self.assertTrue(errors, f"expected error for extra key in {label}")

    def test_swap_staging_raises_explicit_error_when_rollback_also_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            staging_dir = tmp_root / ".pack.staging_123"
            out_root = tmp_root / "pack"
            staging_dir.mkdir()
            out_root.mkdir()

            real_replace = self.importer.os.replace
            call_count = 0

            def _failing_replace(src: Path, dst: Path) -> None:
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    # Allow moving out_root -> backup_dir
                    real_replace(src, dst)
                    return
                # Fail both staging -> out_root and backup -> out_root
                raise OSError("simulated rename failure")

            with (
                mock.patch.object(self.importer.os, "replace", side_effect=_failing_replace),
                self.assertRaises(self.importer.AssetPackError) as ctx,
            ):
                self.importer._swap_staging_into_output(staging_dir, out_root)

            msg = str(ctx.exception)
            self.assertIn("failed to restore backup", msg)
            self.assertIn(".pack.backup_", msg)
            self.assertNotIn(str(tmp_root), msg)


if __name__ == "__main__":
    unittest.main()
