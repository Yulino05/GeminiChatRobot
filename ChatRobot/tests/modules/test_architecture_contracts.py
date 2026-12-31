"""Offline architecture guard tests for layer boundaries and repository conventions."""

from __future__ import annotations

import ast
import re
import tempfile
import unittest
from pathlib import Path

CHATROBOT_ROOT = Path(__file__).resolve().parents[2]
REPOSITORY_ROOT = CHATROBOT_ROOT.parent
SRC_ROOT = CHATROBOT_ROOT / "src"
TOOLS_ROOT = CHATROBOT_ROOT / "tools"
PROMPTS_ROOT = CHATROBOT_ROOT / "prompts"
PERSONAS_ROOT = CHATROBOT_ROOT / "personas"
DOCS_ROOT = REPOSITORY_ROOT / "docs"

SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")
PLAN_NAME_RE = re.compile(r"^v\d+\.\d+\.\d+_[a-z0-9]+(?:_[a-z0-9]+)*_plan\.md$")
ALLOWED_GOOGLE_GENAI_RELPATH = Path("core") / "llm_providers" / "gemini.py"
MODEL_VERSION_RE = re.compile(
    r"(?i)\b(?:o[1-4](?:[-_.](?:mini|preview|pro))?"
    r"|gemini|gemma|gpt|claude|deepseek|qwen|llama|mistral)"
    r"[-_.:/ ]*v?\d[\w.-]*(?=$|[^A-Za-z0-9])"
)
PROMPT_FORBIDDEN_RE = re.compile(r"本我|自我|超我|\b(?:Id|Ego|Superego)\b")
PROMPT_COMMENT_RE = re.compile(r"^\s*//")
PROMPT_JSON_RE = re.compile(r'^\s*\{\{?\s*"[A-Za-z_][A-Za-z0-9_]*"\s*:')


def _python_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.py")) if root.exists() else []


def _package_for(path: Path, source_root: Path) -> tuple[str, ...]:
    relative = path.relative_to(source_root).with_suffix("")
    return relative.parts[:-1] if relative.name == "__init__" else relative.parts[:-1]


def _resolve_import(path: Path, source_root: Path, module: str | None, level: int) -> str:
    if level == 0:
        return module or ""
    current = _package_for(path, source_root)
    trim = level - 1
    base = current[: len(current) - trim] if trim <= len(current) else ()
    suffix = tuple(module.split(".")) if module else ()
    return ".".join((*base, *suffix))


def _import_targets(path: Path, source_root: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    targets: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.extend((alias.name, node.lineno) for alias in node.names)
            continue
        if not isinstance(node, ast.ImportFrom):
            continue
        resolved = _resolve_import(path, source_root, node.module, node.level)
        if resolved:
            targets.append((resolved, node.lineno))
        for alias in node.names:
            if alias.name == "*":
                continue
            full_target = f"{resolved}.{alias.name}" if resolved else alias.name
            targets.append((full_target, node.lineno))
    return targets


def _architecture_import_violations(source_root: Path) -> list[tuple[str, str, int, str]]:
    violations: list[tuple[str, str, int, str]] = []
    core_root = source_root / "core"
    common_root = source_root / "adapters" / "common"
    integrations_root = source_root / "integrations"

    for path in _python_files(core_root):
        for target, line in _import_targets(path, source_root):
            if target == "adapters" or target.startswith("adapters."):
                violations.append(("core_to_adapters", str(path), line, target))
            elif target == "integrations" or target.startswith("integrations."):
                violations.append(("core_to_integrations", str(path), line, target))

    for path in _python_files(common_root):
        for target, line in _import_targets(path, source_root):
            if target == "integrations" or target.startswith("integrations."):
                violations.append(("common_to_integrations", str(path), line, target))
            elif target == "core.brain" or target.startswith("core.brain."):
                violations.append(("common_to_core_brain", str(path), line, target))
            elif target.startswith("adapters."):
                parts = target.split(".")
                if len(parts) > 1 and parts[1] != "common":
                    violations.append(("common_to_platform_adapter", str(path), line, target))

    for path in _python_files(integrations_root):
        for target, line in _import_targets(path, source_root):
            if target == "core" or target.startswith("core."):
                violations.append(("integrations_to_core", str(path), line, target))
            elif target == "adapters" or target.startswith("adapters."):
                violations.append(("integrations_to_adapters", str(path), line, target))

    adapters_root = source_root / "adapters"
    for path in _python_files(adapters_root):
        for target, line in _import_targets(path, source_root):
            if target == "core.brain" or target.startswith("core.brain."):
                violations.append(("adapters_to_core_brain", str(path), line, target))

    integrations_common_root = integrations_root / "common"
    for path in _python_files(integrations_common_root):
        for target, line in _import_targets(path, source_root):
            if target.startswith("integrations."):
                parts = target.split(".")
                if len(parts) > 1 and parts[1] != "common":
                    violations.append(("integrations_common_to_platform", str(path), line, target))
    return violations


def _google_genai_import_violations(source_root: Path) -> list[tuple[str, str, int, str]]:
    """Enforce that across `src/core/` and `src/actions/`, only `core/llm_providers/gemini.py` imports `google.genai`."""
    violations: list[tuple[str, str, int, str]] = []
    allowed_path = (source_root / ALLOWED_GOOGLE_GENAI_RELPATH).resolve()
    for sub in ("core", "actions"):
        for path in _python_files(source_root / sub):
            if path.resolve() == allowed_path:
                continue
            for target, line in _import_targets(path, source_root):
                if target == "google.genai" or target.startswith("google.genai."):
                    violations.append(("forbidden_google_genai_import", str(path), line, target))
    return violations


def _model_version_violations(chatrobot_root: Path) -> list[tuple[str, int, str]]:
    violations: list[tuple[str, int, str]] = []
    config_path = chatrobot_root / "src" / "core" / "config.py"
    for base in (chatrobot_root / "src", chatrobot_root / "tools"):
        for path in _python_files(base):
            if path == config_path:
                continue
            for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                for match in MODEL_VERSION_RE.finditer(line):
                    violations.append((str(path), line_number, match.group(0)))
    return violations


def _prompt_violations(*roots: Path) -> list[tuple[str, int, str, str]]:
    violations: list[tuple[str, int, str, str]] = []
    for root in roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except UnicodeDecodeError:
                continue
            for line_number, line in enumerate(lines, 1):
                if PROMPT_FORBIDDEN_RE.search(line):
                    violations.append((str(path), line_number, "forbidden-word", line))
                if PROMPT_COMMENT_RE.match(line):
                    violations.append((str(path), line_number, "line-comment", line))
                if PROMPT_JSON_RE.match(line):
                    violations.append((str(path), line_number, "json-example", line))
    return violations


def _repository_convention_violations(
    chatrobot_root: Path, repository_root: Path
) -> list[tuple[str, str]]:
    violations: list[tuple[str, str]] = []
    for base in (chatrobot_root / "src", chatrobot_root / "tests"):
        for path in _python_files(base):
            if path.name in {"__init__.py", "conftest.py"}:
                continue
            if not SNAKE_CASE_RE.fullmatch(path.stem):
                violations.append(("python_name", str(path)))

    for path in _python_files(chatrobot_root / "tests"):
        if path.name in {"__init__.py", "conftest.py"}:
            continue
        if path.parent.name == "support":
            if path.name.startswith("test_"):
                violations.append(("test_location", str(path)))
            continue
        if path.parent.name not in {"modules", "main_process"}:
            violations.append(("test_location", str(path)))
        elif not path.name.startswith("test_"):
            violations.append(("test_name", str(path)))

    docs_root = repository_root / "docs"
    for path in docs_root.glob("v*_plan.md") if docs_root.exists() else []:
        if not PLAN_NAME_RE.fullmatch(path.name):
            violations.append(("plan_name", str(path)))
    return violations


class TestArchitectureContracts(unittest.TestCase):
    def test_current_import_boundaries_are_clean(self) -> None:
        self.assertEqual(_architecture_import_violations(SRC_ROOT), [])

    def test_only_gemini_provider_may_import_google_genai(self) -> None:
        self.assertTrue((SRC_ROOT / ALLOWED_GOOGLE_GENAI_RELPATH).is_file())
        self.assertEqual(_google_genai_import_violations(SRC_ROOT), [])

    def test_adapters_never_import_core_brain(self) -> None:
        adapter_violations = [
            item
            for item in _architecture_import_violations(SRC_ROOT)
            if item[0] == "adapters_to_core_brain"
        ]
        self.assertEqual(adapter_violations, [])

    def test_google_genai_guard_detects_all_import_forms_and_allows_gemini_provider(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            src = root / "src"
            for package in ("core/llm_providers", "actions"):
                (src / package).mkdir(parents=True, exist_ok=True)
                (src / package / "__init__.py").write_text("", encoding="utf-8")
            (src / "core" / "__init__.py").write_text("", encoding="utf-8")
            (src / "core" / "llm_providers" / "gemini.py").write_text(
                "from google import genai\nfrom google.genai import types\n",
                encoding="utf-8",
            )
            (src / "core" / "leak_import.py").write_text(
                "import google.genai\n",
                encoding="utf-8",
            )
            (src / "core" / "leak_from.py").write_text(
                "from google import genai as sdk\n",
                encoding="utf-8",
            )
            (src / "actions" / "leak_types.py").write_text(
                "from google.genai import types\n",
                encoding="utf-8",
            )

            violations = _google_genai_import_violations(src)

        flagged_files = {Path(item[1]).name for item in violations}
        self.assertEqual(flagged_files, {"leak_import.py", "leak_from.py", "leak_types.py"})
        self.assertTrue(all(item[0] == "forbidden_google_genai_import" for item in violations))

    def test_adapter_brain_guard_detects_direct_from_and_relative_imports(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            src = root / "src"
            for package in ("core", "adapters/qq", "adapters/bilibili"):
                (src / package).mkdir(parents=True, exist_ok=True)
                (src / package / "__init__.py").write_text("", encoding="utf-8")
            (src / "adapters" / "__init__.py").write_text("", encoding="utf-8")
            (src / "adapters" / "qq" / "good.py").write_text(
                "from core.protocol import AdapterHostPort\n",
                encoding="utf-8",
            )
            (src / "adapters" / "qq" / "bad_direct.py").write_text(
                "from core.brain import BotBrain\n",
                encoding="utf-8",
            )
            (src / "adapters" / "bilibili" / "bad_from.py").write_text(
                "from core import brain\n",
                encoding="utf-8",
            )
            (src / "adapters" / "qq" / "bad_relative.py").write_text(
                "from ...core import brain\n",
                encoding="utf-8",
            )

            violations = [
                item
                for item in _architecture_import_violations(src)
                if item[0] == "adapters_to_core_brain"
            ]

        flagged_files = {Path(item[1]).name for item in violations}
        self.assertEqual(flagged_files, {"bad_direct.py", "bad_from.py", "bad_relative.py"})

    def test_current_model_literals_are_config_driven(self) -> None:
        self.assertEqual(_model_version_violations(CHATROBOT_ROOT), [])

    def test_current_prompt_and_persona_rules_are_clean(self) -> None:
        self.assertEqual(_prompt_violations(PROMPTS_ROOT, PERSONAS_ROOT), [])

    def test_current_names_and_test_ownership_are_clean(self) -> None:
        self.assertEqual(_repository_convention_violations(CHATROBOT_ROOT, REPOSITORY_ROOT), [])

    def test_relative_imports_and_forbidden_layers_are_detected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for package in (
                "core",
                "adapters/common",
                "adapters",
                "integrations",
                "integrations/common",
            ):
                (root / "src" / package).mkdir(parents=True, exist_ok=True)
                (root / "src" / package / "__init__.py").write_text("", encoding="utf-8")
            (root / "src" / "core" / "bad.py").write_text(
                "from ..integrations import api\nimport adapters.napcat\n", encoding="utf-8"
            )
            (root / "src" / "adapters" / "common" / "bad.py").write_text(
                "from ..napcat import Adapter\nfrom core.brain import BotBrain\n", encoding="utf-8"
            )
            (root / "src" / "integrations" / "bad.py").write_text(
                "from core.config import Settings\nfrom adapters.common import PollingRunner\n",
                encoding="utf-8",
            )
            (root / "src" / "integrations" / "common" / "bad.py").write_text(
                "from ..bilibili import client\n", encoding="utf-8"
            )

            violations = _architecture_import_violations(root / "src")

        kinds = {item[0] for item in violations}
        self.assertIn("core_to_integrations", kinds)
        self.assertIn("core_to_adapters", kinds)
        self.assertIn("common_to_platform_adapter", kinds)
        self.assertIn("common_to_core_brain", kinds)
        self.assertIn("integrations_to_core", kinds)
        self.assertIn("integrations_to_adapters", kinds)
        self.assertIn("integrations_common_to_platform", kinds)

    def test_model_version_scan_has_config_exception_and_rejects_business_literals(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src" / "core").mkdir(parents=True)
            (root / "tools").mkdir()
            (root / "src" / "core" / "config.py").write_text(
                'DEFAULT_MODEL = "gemini-2.5-flash"\n', encoding="utf-8"
            )
            (root / "src" / "worker.py").write_text(
                'MODEL = "gpt-4o-mini"\nSAFE = "gemini-helium"\n', encoding="utf-8"
            )
            (root / "tools" / "helper.py").write_text('MODEL = "deepseek-v3"\n', encoding="utf-8")

            violations = _model_version_violations(root)

        self.assertEqual(len(violations), 2)
        self.assertTrue(any("gpt-4o" in item[2] for item in violations))
        self.assertTrue(any("deepseek-v3" in item[2] for item in violations))

    def test_prompt_scan_allows_urls_slashes_and_placeholders(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            prompt_root = root / "prompts"
            prompt_root.mkdir()
            (prompt_root / "valid.md").write_text(
                "URL https://example.com/a//b\n普通文本 / 路径\n{{field_name}}\n",
                encoding="utf-8",
            )
            self.assertEqual(_prompt_violations(prompt_root), [])

    def test_prompt_scan_rejects_comments_words_and_json_examples(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            prompt_root = root / "prompts"
            prompt_root.mkdir()
            (prompt_root / "invalid.md").write_text(
                '自我\n  // comment\n{"field": 1}\n', encoding="utf-8"
            )

            violations = _prompt_violations(prompt_root)

        kinds = {item[2] for item in violations}
        self.assertEqual(kinds, {"forbidden-word", "line-comment", "json-example"})

    def test_naming_scan_honors_support_files_and_eval_data(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src").mkdir()
            (root / "tests" / "modules").mkdir(parents=True)
            (root / "tests" / "support").mkdir(parents=True)
            (root / "tests" / "eval").mkdir(parents=True)
            (root / "src" / "good_name.py").write_text("", encoding="utf-8")
            (root / "tests" / "modules" / "__init__.py").write_text("", encoding="utf-8")
            (root / "tests" / "modules" / "conftest.py").write_text("", encoding="utf-8")
            (root / "tests" / "support" / "env_factory.py").write_text("", encoding="utf-8")
            (root / "tests" / "eval" / "cases.json").write_text("{}", encoding="utf-8")
            (root / "src" / "BadName.py").write_text("", encoding="utf-8")
            (root / "tests" / "modules" / "helper.py").write_text("", encoding="utf-8")
            (root / "tests" / "support" / "test_wrong_place.py").write_text("", encoding="utf-8")
            (root / "tests" / "other_test.py").write_text("", encoding="utf-8")
            (root / "tests" / "eval" / "test_data.py").write_text("", encoding="utf-8")
            (root / "docs").mkdir()
            (root / "docs" / "v0.6.0-bad_plan.md").write_text("", encoding="utf-8")

            violations = _repository_convention_violations(root, root)

        kinds = {item[0] for item in violations}
        self.assertIn("python_name", kinds)
        self.assertIn("test_name", kinds)
        self.assertIn("test_location", kinds)
        self.assertIn("plan_name", kinds)
        flagged_paths = {Path(item[1]).name for item in violations}
        self.assertNotIn("env_factory.py", flagged_paths)
        self.assertIn("test_wrong_place.py", flagged_paths)


if __name__ == "__main__":
    unittest.main()
