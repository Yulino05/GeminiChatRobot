from __future__ import annotations

import importlib
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.napcat_legacy import NapCatAdapter as LegacyNapCatAdapter
from adapters.qq.factory import build_qq_adapter, rollback_qq_adapter
from core.config import Settings


class _Brain:
    def __init__(self) -> None:
        self.adapters: list[Any] = []

    def register_adapter(self, adapter: Any) -> None:
        self.adapters.append(adapter)


class _Factory:
    def build(self, cfg: Settings, brain: _Brain, *, impl: str) -> Any:
        return build_qq_adapter(cfg, brain, impl=impl)  # type: ignore[arg-type]


class TestQQPhase4Compatibility(unittest.IsolatedAsyncioTestCase):
    def test_legacy_import_remains_exact_compatibility_alias(self) -> None:
        compatibility_module = importlib.import_module("adapters.napcat")
        self.assertIs(compatibility_module.NapCatAdapter, LegacyNapCatAdapter)

    def test_old_production_imports_are_limited_to_compatibility_boundary(self) -> None:
        root = Path(__file__).resolve().parents[2]
        allowed = {
            Path("src/adapters/__init__.py"),
            Path("src/adapters/napcat.py"),
        }
        pattern = re.compile(r"^\s*(?:from|import)\s+adapters\.napcat(?:\s|\.|$)")
        violations: list[str] = []
        for path in root.rglob("*.py"):
            relative = path.relative_to(root)
            if "__pycache__" in relative.parts or "tests" in relative.parts:
                continue
            if relative in allowed:
                continue
            for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    violations.append(f"{relative}:{line_number}")
        self.assertEqual(violations, [])

    async def test_real_factory_rollback_returns_legacy_without_network(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Settings(env_path=Path(td) / ".env")
            brain = _Brain()
            current = build_qq_adapter(cfg, brain, impl="modular")
            replacement = await rollback_qq_adapter(current, _Factory(), cfg, brain)
            self.assertIsInstance(replacement, LegacyNapCatAdapter)
            self.assertTrue(current.is_stopped)
            self.assertEqual(len(brain.adapters), 2)


if __name__ == "__main__":
    unittest.main()
