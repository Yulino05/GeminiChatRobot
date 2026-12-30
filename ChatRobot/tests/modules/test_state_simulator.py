"""离线状态仿真器单元测试。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import tools.simulate_state as simulate_state
from tools.simulate_state import (
    ACTIVITY_MODES,
    _resolve_persona_preset,
    main,
)

from core.memory.database import SQLiteDatabase
from core.persona.instance_manager import InstanceManager
from core.persona.state import StateEngine
from tests.support import FIXTURE_PERSONA_ID, FIXTURE_PERSONA_PATH, FIXTURE_PERSONAS_DIR


class TestStateSimulator(unittest.TestCase):
    def test_state_engine_accepts_virtual_clock_without_changing_default_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = SQLiteDatabase(Path(td) / "memory.db")
            try:
                engine = StateEngine(db, clock=lambda: 1_700_000_123.75)
                state = engine.get_state()
                self.assertEqual(state.updated_at, 1_700_000_123)
                self.assertFalse(engine.is_in_rest_period())
            finally:
                db.close()

    def test_all_standard_scripts_are_deterministic_and_isolated(self) -> None:
        args = [
            "--persona",
            str(FIXTURE_PERSONA_PATH),
            "--scenario",
            "all",
            "--days",
            "2",
            "--step-minutes",
            "60",
            "--start-ts",
            "2026-01-01T00:00:00Z",
            "--seed",
            "11",
            "--timezone",
            "Asia/Shanghai",
            "--json",
        ]
        outputs: list[dict[str, object]] = []
        for _ in range(2):
            stream = io.StringIO()
            with redirect_stdout(stream):
                self.assertEqual(main(args), 0)
            outputs.append(json.loads(stream.getvalue()))

        self.assertEqual(outputs[0], outputs[1])
        payload = outputs[0]
        self.assertEqual(payload["schema_version"], 1)
        results = payload["results"]
        self.assertIsInstance(results, list)
        assert isinstance(results, list)
        self.assertEqual(
            [item["scenario"] for item in results],
            [
                "balanced_chat",
                "group_spam",
                "owner_dm_burst",
                "night_recovery",
            ],
        )
        by_name = {str(item["scenario"]): item for item in results}
        for item in results:
            self.assertEqual(item["kernel_mode"], "dual_scale")
            self.assertEqual(item["sample_count"], 48)
            self.assertGreater(item["event_count"], 0)
            self.assertEqual(set(item["activity_mode_counts"]), set(ACTIVITY_MODES))
            self.assertEqual(sum(item["activity_mode_counts"].values()), 48)
            self.assertGreaterEqual(item["activity_mode_transitions"], 0)
            self.assertEqual(
                set(item["state_distribution"]),
                {
                    "mood",
                    "mood_fast",
                    "mood_slow",
                    "energy",
                    "social_battery",
                    "satiety",
                },
            )
            self.assertEqual(set(item["p_level_ratio"]), {f"P{i}" for i in range(1, 8)})
            fast_stats = item["state_distribution"]["mood_fast"]
            self.assertGreaterEqual(fast_stats["min"], -20.0)
            self.assertLessEqual(fast_stats["max"], 20.0)
            self.assertEqual(sum(fast_stats["distribution"].values()), item["sample_count"])
        self.assertLess(
            by_name["group_spam"]["state_distribution"]["energy"]["min"],
            by_name["balanced_chat"]["state_distribution"]["energy"]["min"],
        )

        simulator_runtime = (
            Path(__file__).resolve().parents[2] / "runtime" / "state_simulator_instances"
        )
        self.assertFalse(simulator_runtime.exists())

    def test_retired_kernel_flags_and_missing_persona_return_exit_code_2(self) -> None:
        err_stream = io.StringIO()
        with redirect_stderr(err_stream):
            self.assertEqual(main(["--kernel-mode", "dual_scale"]), 2)
            self.assertEqual(main(["--compare-kernels"]), 2)
            self.assertEqual(main(["--persona", "non_existent_persona_xyz", "--json"]), 2)

    def test_persona_preview_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            instances_dir = Path(td) / "instances"
            preset = InstanceManager(FIXTURE_PERSONAS_DIR, instances_dir).preview(
                FIXTURE_PERSONA_ID
            )
            self.assertEqual(preset.preset_id, FIXTURE_PERSONA_ID)
            self.assertFalse(instances_dir.exists())

    def test_default_persona_and_dry_run_work_without_production_personas(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty_personas = root / "empty_personas"
            empty_personas.mkdir()

            # 1) 生产 personas 为空时自动回退到离线测试夹具
            fallback_preset = _resolve_persona_preset(
                None,
                personas_dir=empty_personas,
                fixture_personas_dir=FIXTURE_PERSONAS_DIR,
                active_instance_id="archived_main",
            )
            self.assertEqual(fallback_preset.preset_id, FIXTURE_PERSONA_ID)

            # 2) ACTIVE_INSTANCE_ID 派生人设目录存在时优先匹配对应人设
            custom_dir = root / "custom_personas" / "alpha"
            custom_dir.mkdir(parents=True)
            (custom_dir / "persona.md").write_text(
                "---\npersona_id: alpha\ndisplay_name: 阿尔法\n---\n- 简短自然聊天。\n",
                encoding="utf-8",
            )
            active_preset = _resolve_persona_preset(
                None,
                personas_dir=root / "custom_personas",
                fixture_personas_dir=FIXTURE_PERSONAS_DIR,
                active_instance_id="alpha_main",
            )
            self.assertEqual(active_preset.preset_id, "alpha")

            # 3) CLI 省略 --persona 并传入 --dry-run 时在无生产人设目录的情况下正常运行
            stream = io.StringIO()
            with (
                patch.object(
                    simulate_state,
                    "_resolve_persona_preset",
                    side_effect=lambda raw: _resolve_persona_preset(
                        raw,
                        personas_dir=empty_personas,
                        fixture_personas_dir=FIXTURE_PERSONAS_DIR,
                        active_instance_id="archived_main",
                    ),
                ),
                redirect_stdout(stream),
            ):
                rc = main(
                    [
                        "--scenario",
                        "balanced_chat",
                        "--days",
                        "1",
                        "--step-minutes",
                        "120",
                        "--start-ts",
                        "2026-01-01T00:00:00Z",
                        "--dry-run",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(stream.getvalue())
            self.assertEqual(payload["persona"], FIXTURE_PERSONA_ID)
            self.assertEqual(len(payload["results"]), 1)


if __name__ == "__main__":
    unittest.main()
