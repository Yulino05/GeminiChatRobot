from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.qq import QQAdapter, build_qq_adapter
from core.config import Settings


class _Brain:
    def __init__(self) -> None:
        self.adapters: list[Any] = []

    def register_adapter(self, adapter: Any) -> None:
        self.adapters.append(adapter)


class TestQQPhase4Compatibility(unittest.TestCase):
    def test_default_factory_builds_modular_qq_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Settings(env_path=Path(td) / ".env")
            brain = _Brain()
            adapter = build_qq_adapter(cfg, brain)  # type: ignore[arg-type]
            self.assertIsInstance(adapter, QQAdapter)
            self.assertEqual(brain.adapters, [adapter])

    def test_legacy_napcat_imports_are_completely_removed_from_production(self) -> None:
        root = Path(__file__).resolve().parents[2]
        pattern = re.compile(
            r"^\s*(?:from|import)\s+adapters\.napcat(?:_legacy|_parser)?(?:\s|\.|$)"
        )
        violations: list[str] = []
        for path in (root / "src").rglob("*.py"):
            relative = path.relative_to(root)
            if "__pycache__" in relative.parts:
                continue
            for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    violations.append(f"{relative}:{line_number}")
        self.assertEqual(violations, [])


if __name__ == "__main__":
    unittest.main()
