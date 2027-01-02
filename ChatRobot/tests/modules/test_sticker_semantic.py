"""Offline unit tests for StickerOcrCache and synchronous StickerManager semantic helpers."""

from __future__ import annotations

import hashlib
import inspect
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import tests  # noqa: F401
from core.content_assets import (
    STICKER_OCR_CACHE_SCHEMA_VERSION,
    StickerManager,
    StickerOcrCache,
    StickerOcrEntry,
)


def _save_sticker_image(path: Path, color: tuple[int, int, int]) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (48, 48), color).save(path, format="PNG")
    return path.read_bytes()


class TestStickerOcrCache(unittest.TestCase):
    def test_atomic_write_and_incremental_lifecycle_preserves_sticker_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            stickers_dir = root / "stickers"
            cache_path = root / "runtime" / "cache" / "sticker_ocr_index.json"

            img_happy = stickers_dir / "开心" / "01_大笑.png"
            img_sad = stickers_dir / "委屈" / "02_求抱抱.png"
            raw_happy = _save_sticker_image(img_happy, (255, 220, 0))
            raw_sad = _save_sticker_image(img_sad, (100, 150, 255))
            sha_happy = hashlib.sha256(raw_happy).hexdigest()
            sha_sad = hashlib.sha256(raw_sad).hexdigest()

            cache = StickerOcrCache(cache_path)
            targets = cache.list_stale_or_missing(stickers_dir, max_items=10)
            self.assertEqual(
                [t.rel_path for t in targets], ["委屈/02_求抱抱.png", "开心/01_大笑.png"]
            )

            # Respects max_items budget
            limited = cache.list_stale_or_missing(stickers_dir, max_items=1)
            self.assertEqual(len(limited), 1)

            written = cache.upsert_entries(
                [
                    StickerOcrEntry(
                        rel_path="开心/01_大笑.png",
                        sha256=sha_happy,
                        text="哈哈哈哈笑死我了",
                        confidence=0.94,
                        updated_at=1700000001,
                    ),
                    StickerOcrEntry(
                        rel_path="委屈/02_求抱抱.png",
                        sha256=sha_sad,
                        text="委屈巴巴求投喂",
                        confidence=0.91,
                        updated_at=1700000002,
                    ),
                ],
                ocr_model_version="ppocrv4-mobile-int8",
            )
            self.assertEqual(written, 2)
            self.assertTrue(cache_path.is_file())
            # Zero leftover temp files
            self.assertEqual(list(cache_path.parent.glob("*.tmp")), [])

            disk_payload = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_payload["schema_version"], STICKER_OCR_CACHE_SCHEMA_VERSION)
            self.assertEqual(disk_payload["ocr_model_version"], "ppocrv4-mobile-int8")
            self.assertEqual(disk_payload["items"]["开心/01_大笑.png"]["text"], "哈哈哈哈笑死我了")

            # Reload from disk and verify unchanged files are skipped
            reloaded = StickerOcrCache(cache_path)
            self.assertEqual(
                reloaded.get_text("开心/01_大笑.png", sha256=sha_happy), "哈哈哈哈笑死我了"
            )
            self.assertEqual(reloaded.get_text("开心/01_大笑.png", sha256="0" * 64), "")
            self.assertEqual(
                reloaded.get_all_texts(),
                {"开心/01_大笑.png": "哈哈哈哈笑死我了", "委屈/02_求抱抱.png": "委屈巴巴求投喂"},
            )
            self.assertEqual(reloaded.list_stale_or_missing(stickers_dir, max_items=10), [])

            # Modify one sticker image -> only that entry becomes stale
            new_raw_happy = _save_sticker_image(img_happy, (255, 10, 10))
            self.assertNotEqual(new_raw_happy, raw_happy)
            stale_after_edit = reloaded.list_stale_or_missing(stickers_dir, max_items=10)
            self.assertEqual([t.rel_path for t in stale_after_edit], ["开心/01_大笑.png"])

            # Changing OCR model version marks all entries stale and converges across batches
            stale_model_ver = reloaded.list_stale_or_missing(
                stickers_dir, max_items=1, ocr_model_version="ppocrv5-int8"
            )
            self.assertEqual(len(stale_model_ver), 1)
            reloaded.upsert_entries(
                [
                    StickerOcrEntry(
                        rel_path=stale_model_ver[0].rel_path,
                        sha256=stale_model_ver[0].sha256,
                        text="新模型配文",
                        confidence=0.95,
                        updated_at=1700000005,
                    )
                ],
                ocr_model_version="ppocrv5-int8",
            )
            stale_remaining = reloaded.list_stale_or_missing(
                stickers_dir, max_items=10, ocr_model_version="ppocrv5-int8"
            )
            self.assertEqual(len(stale_remaining), 1)
            self.assertNotEqual(stale_remaining[0].rel_path, stale_model_ver[0].rel_path)

            # Prune removed sticker
            img_sad.unlink()
            pruned = reloaded.prune_missing(["开心/01_大笑.png"])
            self.assertEqual(pruned, 1)
            self.assertEqual(reloaded.get_text("委屈/02_求抱抱.png"), "")

            # Original untouched sticker bytes were never mutated by cache operations
            self.assertEqual(img_happy.read_bytes(), new_raw_happy)

    def test_corrupt_json_and_wrong_schema_silently_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = Path(tmpdir) / "sticker_ocr_index.json"
            cache_path.write_text("{broken json!!!", encoding="utf-8")

            cache = StickerOcrCache(cache_path)
            self.assertEqual(cache.get_all_texts(), {})
            self.assertEqual(cache.ocr_model_version, "")

            # Wrong schema version also silently resets
            cache_path.write_text(
                json.dumps({"schema_version": 999, "items": {"a.png": {}}}),
                encoding="utf-8",
            )
            cache.reload()
            self.assertEqual(cache.get_all_texts(), {})

    def test_atomic_write_cleans_temp_file_on_replace_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = Path(tmpdir) / "sticker_ocr_index.json"
            cache = StickerOcrCache(cache_path)
            valid_sha = "a" * 64
            cache.upsert_entries(
                {"a.png": {"sha256": valid_sha, "text": "初始配文", "confidence": 0.9}},
                ocr_model_version="v1",
            )
            original_disk = cache_path.read_text(encoding="utf-8")

            with patch("core.assets.sticker_ocr.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    cache.upsert_entries(
                        {"b.png": {"sha256": "b" * 64, "text": "新配文", "confidence": 0.9}},
                        ocr_model_version="v1",
                    )

            self.assertEqual(cache_path.read_text(encoding="utf-8"), original_disk)
            self.assertEqual(cache.get_all_texts(), {"a.png": "初始配文"})
            self.assertEqual(list(cache_path.parent.glob("*.tmp")), [])

    def test_concurrent_upserts_serialized_by_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = Path(tmpdir) / "sticker_ocr_index.json"
            cache = StickerOcrCache(cache_path)
            errors: list[Exception] = []

            def _worker(idx: int) -> None:
                try:
                    sha = hashlib.sha256(f"item-{idx}".encode()).hexdigest()
                    cache.upsert_entries(
                        {
                            f"bucket/item_{idx}.png": {
                                "sha256": sha,
                                "text": f"配文{idx}",
                                "confidence": 0.88,
                            }
                        },
                        ocr_model_version="v1",
                    )
                except Exception as exc:  # pragma: no cover - defensive
                    errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            fresh = StickerOcrCache(cache_path)
            self.assertEqual(len(fresh.get_all_texts()), 8)


class TestStickerManagerSemanticSelection(unittest.TestCase):
    def test_rank_candidates_semantically_is_sync_and_preserves_cooldown(self) -> None:
        self.assertFalse(inspect.iscoroutinefunction(StickerManager.rank_candidates_semantically))
        self.assertFalse(inspect.iscoroutinefunction(StickerManager.pick_sticker))

        with tempfile.TemporaryDirectory() as tmpdir:
            s_dir = Path(tmpdir) / "stickers"
            for bucket in ("开心", "委屈", "炸毛", "摸鱼"):
                _save_sticker_image(s_dir / bucket / f"{bucket}_1.png", (128, 128, 128))

            mgr = StickerManager(s_dir, recent_cooldown=2)
            # Cooldown excludes "开心" for this session
            mgr.mark_used(100001, "开心")
            cooled = mgr.get_shuffled_candidates(100001)
            self.assertNotIn("开心", cooled)

            ranked = mgr.rank_candidates_semantically(
                cooled,
                query_embedding=(1.0, 0.0, 0.0),
                bucket_embeddings={
                    "开心": (1.0, 0.0, 0.0),  # cooled-down bucket must NOT be re-added
                    "委屈": (0.2, 0.98, 0.0),
                    "炸毛": (0.99, 0.1, 0.0),
                    # "摸鱼" intentionally missing vector -> stays after scored buckets
                },
            )
            self.assertEqual(ranked, ["炸毛", "委屈", "摸鱼"])
            self.assertNotIn("开心", ranked)

            # Fallback when vectors absent or invalid
            self.assertEqual(mgr.rank_candidates_semantically(cooled), cooled)
            self.assertEqual(
                mgr.rank_candidates_semantically(
                    cooled,
                    query_embedding=(1.0, 0.0),
                    bucket_embeddings={"炸毛": (1.0, 0.0, 0.0)},  # wrong dim
                ),
                cooled,
            )

    def test_pick_sticker_semantic_respects_last_picked_low_weight_and_random_fallback(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            s_dir = Path(tmpdir) / "stickers"
            img_best = s_dir / "开心" / "01_大笑.png"
            img_second = s_dir / "开心" / "02_比耶.png"
            img_low = s_dir / "开心" / "low_03_冷笑.png"
            _save_sticker_image(img_best, (255, 255, 0))
            _save_sticker_image(img_second, (0, 255, 0))
            _save_sticker_image(img_low, (100, 100, 100))

            mgr = StickerManager(s_dir)
            query_vec = (1.0, 0.0)
            # Even though `low_03_冷笑.png` has cosine=1.0, its 0.25x weight (score 0.25)
            # must lose to normal `01_大笑.png` (cos=0.9 -> score 0.95) and `02_比耶.png` (cos=0.5 -> 0.75).
            embeddings = {
                "开心/01_大笑.png": (0.9, 0.43588989),
                "开心/02_比耶.png": (0.5, 0.8660254),
                "开心/low_03_冷笑.png": (1.0, 0.0),
            }

            pick1 = mgr.pick_sticker(
                "开心",
                query_embedding=query_vec,
                sticker_embeddings=embeddings,
            )
            self.assertEqual(pick1, img_best)

            # Next call avoids `_last_picked` (`img_best`) and deterministically chooses `img_second`
            pick2 = mgr.pick_sticker(
                "开心",
                query_embedding=query_vec,
                sticker_embeddings=embeddings,
            )
            self.assertEqual(pick2, img_second)

            # Filename-keyed mapping also supported
            pick3 = mgr.pick_sticker(
                "开心",
                query_embedding=query_vec,
                sticker_embeddings={"01_大笑.png": (1.0, 0.0), "low_03_冷笑.png": (1.0, 0.0)},
            )
            self.assertEqual(pick3, img_best)

            # Fallback to existing `_weighted_pick` when vectors are None or unmapped
            with patch.object(mgr, "_weighted_pick", return_value=img_low) as mock_weighted:
                fallback_none = mgr.pick_sticker("开心")
                self.assertEqual(fallback_none, img_low)
                mock_weighted.assert_called_once()

            with patch.object(mgr, "_weighted_pick", return_value=img_second) as mock_weighted2:
                fallback_unmapped = mgr.pick_sticker(
                    "开心",
                    query_embedding=query_vec,
                    sticker_embeddings={"其他桶/foo.png": (1.0, 0.0)},
                )
                self.assertEqual(fallback_unmapped, img_second)
                mock_weighted2.assert_called_once()

    def test_apply_affect_bucket_bias_is_sync_preserves_cooldown_rule_buckets_and_low_weight(
        self,
    ) -> None:
        self.assertFalse(inspect.iscoroutinefunction(StickerManager.apply_affect_bucket_bias))

        with tempfile.TemporaryDirectory() as tmpdir:
            s_dir = Path(tmpdir) / "stickers"
            for bucket in ("开心", "夸夸", "炸毛", "委屈", "_困了晚安"):
                _save_sticker_image(s_dir / bucket / f"01_{bucket}.png", (128, 128, 128))
            _save_sticker_image(s_dir / "炸毛" / "low_02_稀缺.png", (64, 64, 64))

            mgr = StickerManager(s_dir, recent_cooldown=2)
            base_candidates = ["开心", "夸夸", "炸毛", "委屈", "_困了晚安"]

            # 1) 空偏置：零变化
            self.assertEqual(mgr.apply_affect_bucket_bias(base_candidates, ()), base_candidates)

            # 2) 中度生气偏置：提升炸毛、压低开心/夸夸但不删除（不强绑死），规则桶位置原样保留
            biased = mgr.apply_affect_bucket_bias(
                base_candidates,
                (("炸毛", 1.30), ("开心", 0.25), ("夸夸", 0.25)),
            )
            self.assertEqual(biased[0], "炸毛")
            self.assertEqual(biased[-1], "_困了晚安")
            self.assertEqual(set(biased), set(base_candidates))
            self.assertGreater(biased.index("开心"), biased.index("委屈"))
            self.assertGreater(biased.index("夸夸"), biased.index("委屈"))

            # 3) 越界偏置有界钳制（0.0 不删除，99.0 不越界破坏等权相对顺序）
            bounded = mgr.apply_affect_bucket_bias(
                ["_困了晚安", "开心", "炸毛", "委屈"],
                (("炸毛", 99.0), ("委屈", 50.0), ("开心", 0.0)),
            )
            self.assertEqual(bounded, ["_困了晚安", "炸毛", "委屈", "开心"])

            # 4) 保留 recent_cooldown：冷却排除的桶即使有正偏置也绝不重新加入
            mgr.mark_used(100001, "炸毛")
            cooled = mgr.get_shuffled_candidates(100001)
            self.assertNotIn("炸毛", cooled)
            biased_cooled = mgr.apply_affect_bucket_bias(cooled, (("炸毛", 1.50), ("委屈", 1.35)))
            self.assertNotIn("炸毛", biased_cooled)
            self.assertEqual(biased_cooled[0], "委屈")

            # 5) 桶内抽图继续保留 low_ 前缀 0.25x 降权
            pick_vec = mgr.pick_sticker(
                "炸毛",
                query_embedding=(1.0, 0.0),
                sticker_embeddings={
                    "炸毛/01_炸毛.png": (0.8, 0.6),
                    "炸毛/low_02_稀缺.png": (1.0, 0.0),
                },
            )
            self.assertEqual(pick_vec, s_dir / "炸毛" / "01_炸毛.png")


if __name__ == "__main__":
    unittest.main()
