"""Phase 4A 离线状态仿真器测试。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from tools.simulate_state import main

from core.config import PERSONAS_DIR
from core.memory.database import SQLiteDatabase
from core.persona.instance_manager import InstanceManager
from core.persona.state import StateEngine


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
            "jiqimao",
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
            self.assertEqual(item["sample_count"], 48)
            self.assertGreater(item["event_count"], 0)
            self.assertEqual(
                set(item["state_distribution"]),
                {
                    "mood",
                    "energy",
                    "social_battery",
                    "satiety",
                },
            )
            self.assertEqual(set(item["p_level_ratio"]), {f"P{i}" for i in range(1, 8)})
        self.assertLess(
            by_name["group_spam"]["state_distribution"]["energy"]["min"],
            by_name["balanced_chat"]["state_distribution"]["energy"]["min"],
        )

        simulator_runtime = (
            Path(__file__).resolve().parents[2] / "runtime" / "state_simulator_instances"
        )
        self.assertFalse(simulator_runtime.exists())

    def test_persona_preview_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            instances_dir = Path(td) / "instances"
            preset = InstanceManager(PERSONAS_DIR, instances_dir).preview("jiqimao")
            self.assertEqual(preset.preset_id, "jiqimao")
            self.assertFalse(instances_dir.exists())
