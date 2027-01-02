"""Offline module/function size ratchets and AST boundary guards for hub slimming."""

from __future__ import annotations

import ast
import re
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path

CHATROBOT_ROOT = Path(__file__).resolve().parents[2]
REPOSITORY_ROOT = CHATROBOT_ROOT.parent
SRC_ROOT = CHATROBOT_ROOT / "src"
DESKTOP_ROOT = REPOSITORY_ROOT / "Desktop"

DEFAULT_MAX_FILE_LINES = 800
DEFAULT_MAX_PY_FUNCTION_LINES = 150
COGNITION_COLLECTOR_MAX_FILE_LINES = 300
PIPELINE_ORCHESTRATOR_MAX_FILE_LINES = 700
BRIDGE_SERVER_MAX_FILE_LINES = 700
LEARNING_SCHEDULER_MAX_FILE_LINES = 600
BRAIN_INIT_MAX_LINES = 80

# Existing files exceeding DEFAULT_MAX_FILE_LINES at baseline (v0.8.0 / c1fed4b).
# Ratchet invariant: budgets may only decrease as modules are slimmed, never increase.
LEGACY_PYTHON_FILE_LINE_BUDGETS: dict[str, int] = {
    "ChatRobot/src/adapters/bilibili/adapter.py": 2212,
    "ChatRobot/src/adapters/desktop/dto.py": 1083,
    "ChatRobot/src/core/brain.py": 874,
    "ChatRobot/src/core/cognition/expression.py": 809,
    "ChatRobot/src/core/config.py": 825,
    "ChatRobot/src/core/execution_guard.py": 876,
    "ChatRobot/src/core/knowledge/store.py": 921,
    "ChatRobot/src/core/llm.py": 986,
    "ChatRobot/src/core/memory/memory_production.py": 1275,
    "ChatRobot/src/core/perception/ocr.py": 803,
    "ChatRobot/src/core/persona/affect_flavors.py": 2048,
    "ChatRobot/src/core/persona/state.py": 1124,
    "ChatRobot/src/integrations/bilibili/client.py": 809,
}

LEGACY_DESKTOP_FILE_LINE_BUDGETS: dict[str, int] = {
    "Desktop/src/renderer/sprite_renderer.ts": 1468,
    "Desktop/src/types/manifest.ts": 914,
}

# Slimmed Desktop entry hubs locked to P6A target caps (must not regress in P6B+).
DESKTOP_HUB_FILE_LINE_BUDGETS: dict[str, int] = {
    "Desktop/src/windows/panel/panel_controller.ts": 450,
    "Desktop/src/windows/panel/panel_view.ts": 450,
    "Desktop/src/windows/pet/pet_view.ts": 650,
    "Desktop/src-tauri/src/lib.rs": 400,
}

# Existing Python functions/methods exceeding DEFAULT_MAX_PY_FUNCTION_LINES at baseline.
# Ratchet invariant: budgets and exemptions may only shrink, never grow.
LEGACY_PY_FUNCTION_LINE_BUDGETS: dict[tuple[str, str], int] = {
    ("adapters/bilibili/adapter.py", "_send_text_unlocked"): 188,
    ("adapters/bilibili/adapter.py", "approve_pending_comment"): 383,
    ("adapters/bilibili/adapter.py", "maybe_comment_on_browsed_video"): 177,
    ("adapters/bilibili/adapter.py", "poll_once"): 182,
    ("core/brain_dispatch.py", "dispatch_private_message"): 175,
    ("core/cognition/expression.py", "plan_expression"): 162,
    ("core/cognition/stages.py", "guard_expression_plan_for_execution"): 160,
    ("core/commands/bili_cmds.py", "_handle_bili_admin_commands"): 269,
    ("core/context_attention.py", "evaluate_activation"): 156,
    ("core/context_attention.py", "select"): 169,
    ("core/execution_guard.py", "execute"): 161,
    ("core/knowledge/store.py", "sync_index"): 179,
    ("core/llm_context.py", "build_chat_prompt"): 332,
    ("core/memory/privacy_membrane.py", "assemble"): 168,
    ("core/memory/token_budget_store.py", "reserve"): 165,
    ("core/perception/manifest.py", "verify_plugin_manifest"): 421,
    ("core/perception/runtime.py", "run"): 221,
    ("core/persona/affect_flavors.py", "apply_affect_stimuli"): 242,
    ("core/persona/affect_flavors.py", "extract_affect_stimuli"): 224,
    ("core/persona/lifecycle.py", "evaluate_and_maybe_send"): 285,
    ("core/simulation/reducer.py", "reduce_risk_state"): 215,
    ("core/simulation/sleep_consolidation.py", "run_sleep_consolidation_batch"): 200,
    ("core/trigger_policy.py", "decide_group_trigger"): 151,
    ("core/trigger_policy.py", "handle_group_incoming"): 252,
}


def _line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def _desktop_source_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    ts_root = repo_root / "Desktop" / "src"
    if ts_root.is_dir():
        files.extend(sorted(ts_root.rglob("*.ts")))
    rs_root = repo_root / "Desktop" / "src-tauri" / "src"
    if rs_root.is_dir():
        files.extend(sorted(rs_root.rglob("*.rs")))
    return files


def _resolve_import_module(path: Path, source_root: Path, module: str | None, level: int) -> str:
    if level == 0:
        return module or ""
    relative = path.relative_to(source_root).with_suffix("")
    package_parts = relative.parts[:-1]
    trim = level - 1
    base = package_parts[: len(package_parts) - trim] if trim <= len(package_parts) else ()
    suffix = tuple(module.split(".")) if module else ()
    return ".".join((*base, *suffix))


def _import_targets(path: Path, source_root: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    targets: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            resolved = _resolve_import_module(path, source_root, node.module, node.level)
            if resolved:
                targets.append(resolved)
            for alias in node.names:
                if alias.name == "*":
                    continue
                targets.append(f"{resolved}.{alias.name}" if resolved else alias.name)
    return targets


def _matches_module(target: str, module_name: str) -> bool:
    return target in {module_name, f"src.{module_name}"} or target.startswith(
        (f"{module_name}.", f"src.{module_name}.")
    )


def _forbidden_brain_coupling_violations(paths: Sequence[Path], source_root: Path) -> list[str]:
    violations: list[str] = []
    for path in paths:
        if not path.is_file():
            continue
        rel = path.relative_to(source_root).as_posix()
        for target in _import_targets(path, source_root):
            if _matches_module(target, "core.brain"):
                violations.append(f"{rel}: forbidden import {target}")
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "_brain":
                violations.append(f"{rel}: attribute ._brain")
    return violations


def _legacy_reply_pipeline_import_violations(source_root: Path) -> list[str]:
    violations: list[str] = []
    shell_path = (source_root / "core" / "reply_pipeline.py").resolve()
    for path in sorted(source_root.rglob("*.py")):
        if path.resolve() == shell_path:
            continue
        rel = path.relative_to(source_root).as_posix()
        for target in _import_targets(path, source_root):
            if _matches_module(target, "core.reply_pipeline"):
                violations.append(f"{rel}: legacy import {target}")
    return violations


def _legacy_living_memory_store_import_violations(source_root: Path) -> list[str]:
    violations: list[str] = []
    shell_path = (source_root / "core" / "memory" / "living_memory_store.py").resolve()
    for path in sorted(source_root.rglob("*.py")):
        if path.resolve() == shell_path:
            continue
        rel = path.relative_to(source_root).as_posix()
        for target in _import_targets(path, source_root):
            if _matches_module(target, "core.memory.living_memory_store"):
                violations.append(f"{rel}: legacy import {target}")
    return violations


def _legacy_content_assets_import_violations(source_root: Path) -> list[str]:
    violations: list[str] = []
    shell_path = (source_root / "core" / "content_assets.py").resolve()
    for path in sorted(source_root.rglob("*.py")):
        if path.resolve() == shell_path:
            continue
        rel = path.relative_to(source_root).as_posix()
        for target in _import_targets(path, source_root):
            if _matches_module(target, "core.content_assets"):
                violations.append(f"{rel}: legacy import {target}")
    return violations


_LEGACY_GEMINI_LLM_RE = re.compile(r"\bGeminiLLM\b")


def _is_allowed_gemini_llm_alias_stmt(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        target = stmt.targets[0]
        if isinstance(target, ast.Name) and target.id == "GeminiLLM":
            return isinstance(stmt.value, ast.Name) and stmt.value.id == "ModelGateway"
        if (
            isinstance(target, ast.Name)
            and target.id == "__all__"
            and isinstance(stmt.value, (ast.List, ast.Tuple))
            and all(
                isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                for elt in stmt.value.elts
            )
        ):
            return True
    if isinstance(stmt, ast.AnnAssign):
        if isinstance(stmt.target, ast.Name) and stmt.target.id == "GeminiLLM":
            return isinstance(stmt.value, ast.Name) and stmt.value.id == "ModelGateway"
    return False


def _iter_annotation_nodes(root: ast.AST) -> list[ast.AST]:
    annotations: list[ast.AST] = []
    for node in ast.walk(root):
        if isinstance(node, ast.AnnAssign) and node.annotation is not None:
            annotations.append(node.annotation)
        elif isinstance(node, ast.arg) and node.annotation is not None:
            annotations.append(node.annotation)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.returns is not None:
            annotations.append(node.returns)
    return annotations


def _legacy_gemini_llm_reference_violations(source_root: Path) -> list[str]:
    """Enforce that `src/` never references `GeminiLLM` except the compat alias in `core/llm.py`."""
    violations: list[str] = []
    llm_path = (source_root / "core" / "llm.py").resolve()
    for path in sorted(source_root.rglob("*.py")):
        rel = path.relative_to(source_root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        is_llm_module = path.resolve() == llm_path
        roots: list[ast.AST] = (
            [stmt for stmt in tree.body if not _is_allowed_gemini_llm_alias_stmt(stmt)]
            if is_llm_module
            else [tree]
        )
        for root in roots:
            for node in ast.walk(root):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if "GeminiLLM" in alias.name.split(".") or alias.asname == "GeminiLLM":
                            violations.append(f"{rel}: legacy import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        if alias.name == "GeminiLLM" or alias.asname == "GeminiLLM":
                            violations.append(f"{rel}: legacy import-from {alias.name}")
                elif isinstance(node, ast.ClassDef) and node.name == "GeminiLLM":
                    violations.append(f"{rel}: legacy class def GeminiLLM")
                elif isinstance(node, ast.Name) and node.id == "GeminiLLM":
                    violations.append(f"{rel}: legacy name GeminiLLM")
                elif isinstance(node, ast.Attribute) and node.attr == "GeminiLLM":
                    violations.append(f"{rel}: legacy attribute .GeminiLLM")
            for ann in _iter_annotation_nodes(root):
                for node in ast.walk(ann):
                    if (
                        isinstance(node, ast.Constant)
                        and isinstance(node.value, str)
                        and _LEGACY_GEMINI_LLM_RE.search(node.value)
                    ):
                        violations.append(f"{rel}: legacy string annotation {node.value!r}")
    return violations


_TURN_TRACE_READ_ALLOWED_FILES: frozenset[str] = frozenset(
    {
        "core/desktop_service.py",
        "core/pipeline/turn_trace.py",
    }
)
_TURN_TRACE_LISTENER_ALLOWED_FILES: frozenset[str] = frozenset(
    {
        "core/pipeline/turn_trace.py",
    }
)
_TURN_TRACE_PORT_ALLOWED_PREFIXES: tuple[str, ...] = (
    "core/desktop_service.py",
    "core/brain.py",
    "core/protocol.py",
    "adapters/desktop/",
)


def _turn_trace_write_only_violations(source_root: Path) -> list[str]:
    """Enforce TurnTrace write-only boundary across `src/` (reads & summary listeners)."""
    violations: list[str] = []
    for path in sorted(source_root.rglob("*.py")):
        rel = path.relative_to(source_root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                if node.attr == "get_recent_traces" and rel not in _TURN_TRACE_READ_ALLOWED_FILES:
                    violations.append(f"{rel}: forbidden read attribute .{node.attr}")
                elif node.attr == "get_desktop_turn_traces" and not (
                    rel in _TURN_TRACE_PORT_ALLOWED_PREFIXES or rel.startswith("adapters/desktop/")
                ):
                    violations.append(f"{rel}: forbidden port read .{node.attr}")
                elif node.attr == "add_summary_listener" and not (
                    rel in _TURN_TRACE_LISTENER_ALLOWED_FILES or rel.startswith("adapters/desktop/")
                ):
                    violations.append(f"{rel}: forbidden summary listener .{node.attr}")
                elif node.attr == "_ring" and rel != "core/pipeline/turn_trace.py":
                    violations.append(f"{rel}: forbidden ring buffer access ._ring")
            elif isinstance(node, ast.Name):
                if node.id == "get_recent_traces" and rel not in _TURN_TRACE_READ_ALLOWED_FILES:
                    violations.append(f"{rel}: forbidden read symbol {node.id}")
                elif node.id == "add_summary_listener" and not (
                    rel in _TURN_TRACE_LISTENER_ALLOWED_FILES or rel.startswith("adapters/desktop/")
                ):
                    violations.append(f"{rel}: forbidden listener symbol {node.id}")
    return violations


class ModuleSizeBudgetTests(unittest.TestCase):
    def test_python_src_file_line_budgets(self) -> None:
        violations: list[str] = []
        for path in sorted(SRC_ROOT.rglob("*.py")):
            rel = path.relative_to(REPOSITORY_ROOT).as_posix()
            budget = LEGACY_PYTHON_FILE_LINE_BUDGETS.get(rel, DEFAULT_MAX_FILE_LINES)
            actual = _line_count(path)
            if actual > budget:
                violations.append(f"{rel}: {actual} lines > budget {budget}")
        self.assertEqual(
            violations, [], "Python file size budget exceeded:\n" + "\n".join(violations)
        )

    def test_pipeline_cognition_and_brain_init_structural_budgets(self) -> None:
        violations: list[str] = []
        cognition_dir = SRC_ROOT / "core" / "pipeline" / "cognition"
        for path in sorted(cognition_dir.rglob("*.py")):
            actual = _line_count(path)
            if actual > COGNITION_COLLECTOR_MAX_FILE_LINES:
                rel = path.relative_to(SRC_ROOT).as_posix()
                violations.append(
                    f"{rel}: {actual} lines > cognition budget {COGNITION_COLLECTOR_MAX_FILE_LINES}"
                )
        orchestrator_path = SRC_ROOT / "core" / "pipeline" / "orchestrator.py"
        orchestrator_lines = _line_count(orchestrator_path)
        if orchestrator_lines > PIPELINE_ORCHESTRATOR_MAX_FILE_LINES:
            violations.append(
                f"core/pipeline/orchestrator.py: {orchestrator_lines} lines > budget "
                f"{PIPELINE_ORCHESTRATOR_MAX_FILE_LINES}"
            )
        bridge_server_path = SRC_ROOT / "adapters" / "desktop" / "bridge_server.py"
        bridge_server_lines = _line_count(bridge_server_path)
        if bridge_server_lines > BRIDGE_SERVER_MAX_FILE_LINES:
            violations.append(
                f"adapters/desktop/bridge_server.py: {bridge_server_lines} lines > budget "
                f"{BRIDGE_SERVER_MAX_FILE_LINES}"
            )
        learning_scheduler_path = SRC_ROOT / "core" / "learning_scheduler.py"
        learning_scheduler_lines = _line_count(learning_scheduler_path)
        if learning_scheduler_lines > LEARNING_SCHEDULER_MAX_FILE_LINES:
            violations.append(
                f"core/learning_scheduler.py: {learning_scheduler_lines} lines > budget "
                f"{LEARNING_SCHEDULER_MAX_FILE_LINES}"
            )
        brain_path = SRC_ROOT / "core" / "brain.py"
        brain_tree = ast.parse(brain_path.read_text(encoding="utf-8"), filename=str(brain_path))
        found_brain_init = False
        for node in ast.walk(brain_tree):
            if isinstance(node, ast.ClassDef) and node.name == "BotBrain":
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name == "__init__":
                        found_brain_init = True
                        span = (item.end_lineno or item.lineno) - item.lineno + 1
                        if span > BRAIN_INIT_MAX_LINES:
                            violations.append(
                                f"core/brain.py:BotBrain.__init__: {span} lines > budget "
                                f"{BRAIN_INIT_MAX_LINES}"
                            )
        self.assertTrue(found_brain_init, "BotBrain.__init__ not found in core/brain.py")
        self.assertEqual(violations, [], "Structural budget exceeded:\n" + "\n".join(violations))

    def test_desktop_source_file_line_budgets(self) -> None:
        violations: list[str] = []
        seen: set[str] = set()
        for path in _desktop_source_files(REPOSITORY_ROOT):
            rel = path.relative_to(REPOSITORY_ROOT).as_posix()
            seen.add(rel)
            budget = DESKTOP_HUB_FILE_LINE_BUDGETS.get(
                rel,
                LEGACY_DESKTOP_FILE_LINE_BUDGETS.get(rel, DEFAULT_MAX_FILE_LINES),
            )
            actual = _line_count(path)
            if actual > budget:
                violations.append(f"{rel}: {actual} lines > budget {budget}")
        missing_hubs = sorted(set(DESKTOP_HUB_FILE_LINE_BUDGETS) - seen)
        for rel in missing_hubs:
            violations.append(f"{rel}: expected Desktop hub file missing")
        self.assertEqual(
            violations, [], "Desktop file size budget exceeded:\n" + "\n".join(violations)
        )

    def test_python_function_line_budgets(self) -> None:
        violations: list[str] = []
        for path in sorted(SRC_ROOT.rglob("*.py")):
            rel = path.relative_to(SRC_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                span = (node.end_lineno or node.lineno) - node.lineno + 1
                budget = LEGACY_PY_FUNCTION_LINE_BUDGETS.get(
                    (rel, node.name), DEFAULT_MAX_PY_FUNCTION_LINES
                )
                if span > budget:
                    violations.append(f"{rel}:{node.name}: {span} lines > budget {budget}")
        self.assertEqual(
            violations, [], "Python function size budget exceeded:\n" + "\n".join(violations)
        )

    def test_extracted_services_never_import_core_brain(self) -> None:
        service_files = (
            SRC_ROOT / "core" / "desktop_service.py",
            SRC_ROOT / "core" / "memory" / "approval_service.py",
        )
        violations = _forbidden_brain_coupling_violations(service_files, SRC_ROOT)
        self.assertEqual(violations, [], "Forbidden core.brain coupling:\n" + "\n".join(violations))

    def test_pipeline_and_wiring_never_import_core_brain_or_compat_shell(self) -> None:
        pipeline_files = list(sorted((SRC_ROOT / "core" / "pipeline").rglob("*.py")))
        scheduler_files = list(sorted((SRC_ROOT / "core" / "scheduler").rglob("*.py")))
        wiring_file = SRC_ROOT / "core" / "wiring.py"
        violations = _forbidden_brain_coupling_violations(
            [*pipeline_files, *scheduler_files, wiring_file], SRC_ROOT
        )
        violations.extend(_legacy_reply_pipeline_import_violations(SRC_ROOT))
        violations.extend(_legacy_living_memory_store_import_violations(SRC_ROOT))
        violations.extend(_legacy_content_assets_import_violations(SRC_ROOT))
        self.assertEqual(
            violations,
            [],
            "Pipeline/wiring/compat-shell boundary violated:\n" + "\n".join(violations),
        )

    def test_turn_trace_recorder_is_write_only_outside_desktop_service(self) -> None:
        violations = _turn_trace_write_only_violations(SRC_ROOT)
        self.assertEqual(
            violations, [], "TurnTrace write-only boundary violated:\n" + "\n".join(violations)
        )

    def test_src_never_references_legacy_gemini_llm_outside_alias(self) -> None:
        violations = _legacy_gemini_llm_reference_violations(SRC_ROOT)
        self.assertEqual(
            violations, [], "Legacy GeminiLLM reference in src/:\n" + "\n".join(violations)
        )

    def test_gemini_llm_ast_guard_catches_all_reference_forms_and_allows_alias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            (src / "core").mkdir(parents=True)
            (src / "core" / "__init__.py").write_text("", encoding="utf-8")
            (src / "core" / "llm.py").write_text(
                "class ModelGateway:\n    pass\n\n"
                "GeminiLLM = ModelGateway\n"
                '__all__ = ["ModelGateway", "GeminiLLM"]\n',
                encoding="utf-8",
            )
            (src / "core" / "good.py").write_text(
                "from core.llm import ModelGateway\n\ndef f(g: ModelGateway) -> None:\n    pass\n",
                encoding="utf-8",
            )
            (src / "core" / "bad_from.py").write_text(
                "from core.llm import GeminiLLM\n", encoding="utf-8"
            )
            (src / "core" / "bad_rel.py").write_text(
                "from .llm import GeminiLLM as Gateway\n", encoding="utf-8"
            )
            (src / "core" / "bad_attr.py").write_text(
                "import core.llm\ncls = core.llm.GeminiLLM\n", encoding="utf-8"
            )
            (src / "core" / "bad_ann.py").write_text(
                "def f(x: GeminiLLM) -> None:\n    pass\n", encoding="utf-8"
            )
            (src / "core" / "bad_str_ann.py").write_text(
                'def f(x: "GeminiLLM | None") -> None:\n    pass\n', encoding="utf-8"
            )
            violations = _legacy_gemini_llm_reference_violations(src)

        self.assertEqual(
            {v.split(":", 1)[0] for v in violations},
            {
                "core/bad_from.py",
                "core/bad_rel.py",
                "core/bad_attr.py",
                "core/bad_ann.py",
                "core/bad_str_ann.py",
            },
        )

        with tempfile.TemporaryDirectory() as tmp_bad_llm:
            src_bad = Path(tmp_bad_llm) / "src"
            (src_bad / "core").mkdir(parents=True)
            (src_bad / "core" / "llm.py").write_text(
                "class GeminiLLM:\n    pass\n", encoding="utf-8"
            )
            bad_llm_violations = _legacy_gemini_llm_reference_violations(src_bad)
        self.assertEqual(
            {v.split(":", 1)[0] for v in bad_llm_violations},
            {"core/llm.py"},
        )

    def test_turn_trace_write_only_ast_guard_catches_pipeline_reads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            (src / "core" / "pipeline").mkdir(parents=True)
            (src / "core" / "cognition").mkdir(parents=True)
            (src / "adapters" / "desktop").mkdir(parents=True)
            (src / "core" / "desktop_service.py").write_text(
                "def ok(r):\n    return r.get_recent_traces(10)\n", encoding="utf-8"
            )
            (src / "adapters" / "desktop" / "adapter.py").write_text(
                "def ok(r, cb):\n    r.add_summary_listener(cb)\n", encoding="utf-8"
            )
            (src / "core" / "pipeline" / "bad_read.py").write_text(
                "def bad(r):\n    return r.get_recent_traces(5)\n", encoding="utf-8"
            )
            (src / "core" / "cognition" / "bad_port.py").write_text(
                "def bad(h):\n    return h.get_desktop_turn_traces(5)\n", encoding="utf-8"
            )
            (src / "core" / "pipeline" / "bad_ring.py").write_text(
                "def bad(r):\n    return list(r._ring)\n", encoding="utf-8"
            )
            (src / "core" / "pipeline" / "bad_listener.py").write_text(
                "def bad(r, cb):\n    r.add_summary_listener(cb)\n", encoding="utf-8"
            )
            violations = _turn_trace_write_only_violations(src)
        self.assertEqual(
            {v.split(":", 1)[0] for v in violations},
            {
                "core/pipeline/bad_read.py",
                "core/cognition/bad_port.py",
                "core/pipeline/bad_ring.py",
                "core/pipeline/bad_listener.py",
            },
        )

    def test_ast_guards_catch_direct_from_relative_and_attr_violations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            (src / "core" / "pipeline").mkdir(parents=True)
            (src / "core" / "__init__.py").write_text("", encoding="utf-8")
            (src / "core" / "reply_pipeline.py").write_text(
                "from core.pipeline import ReplyPipeline\n", encoding="utf-8"
            )
            bad_files = {
                "bad_import.py": "import core.brain\n",
                "bad_from_mod.py": "from core import brain\n",
                "bad_relative.py": "from .. import brain\n",
                "bad_attr.py": "def f(x):\n    return x._brain\n",
                "bad_legacy_from.py": "from core.reply_pipeline import ReplyPipeline\n",
                "bad_legacy_mod.py": "from core import reply_pipeline\n",
                "bad_legacy_rel.py": "from .. import reply_pipeline\n",
            }
            created: list[Path] = []
            for name, content in bad_files.items():
                p = src / "core" / "pipeline" / name
                p.write_text(content, encoding="utf-8")
                created.append(p)

            brain_violations = _forbidden_brain_coupling_violations(created, src)
            legacy_violations = _legacy_reply_pipeline_import_violations(src)

            (src / "core" / "memory").mkdir(parents=True)
            (src / "core" / "memory" / "__init__.py").write_text("", encoding="utf-8")
            (src / "core" / "memory" / "living_memory_store.py").write_text(
                "from core.memory.living_memory import LivingMemoryRepository\n", encoding="utf-8"
            )
            (src / "core" / "memory" / "bad_lm_rel.py").write_text(
                "from . import living_memory_store\n", encoding="utf-8"
            )
            (src / "core" / "bad_lm_from.py").write_text(
                "from core.memory.living_memory_store import LivingMemoryRepository\n",
                encoding="utf-8",
            )
            lm_legacy_violations = _legacy_living_memory_store_import_violations(src)

            (src / "core" / "content_assets.py").write_text(
                "from core.assets import StickerManager\n", encoding="utf-8"
            )
            (src / "core" / "bad_assets_from.py").write_text(
                "from core.content_assets import StickerManager\n", encoding="utf-8"
            )
            (src / "core" / "bad_assets_mod.py").write_text(
                "from core import content_assets\n", encoding="utf-8"
            )
            (src / "core" / "bad_assets_rel.py").write_text(
                "from . import content_assets\n", encoding="utf-8"
            )
            assets_legacy_violations = _legacy_content_assets_import_violations(src)

        self.assertEqual(
            {v.split(":", 1)[0] for v in brain_violations},
            {
                "core/pipeline/bad_import.py",
                "core/pipeline/bad_from_mod.py",
                "core/pipeline/bad_relative.py",
                "core/pipeline/bad_attr.py",
            },
        )
        self.assertEqual(
            {v.split(":", 1)[0] for v in legacy_violations},
            {
                "core/pipeline/bad_legacy_from.py",
                "core/pipeline/bad_legacy_mod.py",
                "core/pipeline/bad_legacy_rel.py",
            },
        )
        self.assertEqual(
            {v.split(":", 1)[0] for v in lm_legacy_violations},
            {
                "core/memory/bad_lm_rel.py",
                "core/bad_lm_from.py",
            },
        )
        self.assertEqual(
            {v.split(":", 1)[0] for v in assets_legacy_violations},
            {
                "core/bad_assets_from.py",
                "core/bad_assets_mod.py",
                "core/bad_assets_rel.py",
            },
        )


if __name__ == "__main__":
    unittest.main()
