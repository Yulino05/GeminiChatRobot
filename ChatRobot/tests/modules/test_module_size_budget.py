"""Offline module and function size ratchet guards for hub slimming."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

CHATROBOT_ROOT = Path(__file__).resolve().parents[2]
REPOSITORY_ROOT = CHATROBOT_ROOT.parent
SRC_ROOT = CHATROBOT_ROOT / "src"
DESKTOP_ROOT = REPOSITORY_ROOT / "Desktop"

DEFAULT_MAX_FILE_LINES = 800
DEFAULT_MAX_PY_FUNCTION_LINES = 150

# Existing files exceeding DEFAULT_MAX_FILE_LINES at baseline (v0.8.0 / c1fed4b).
# Ratchet invariant: budgets may only decrease as modules are slimmed, never increase.
LEGACY_PYTHON_FILE_LINE_BUDGETS: dict[str, int] = {
    "ChatRobot/src/adapters/bilibili/adapter.py": 2212,
    "ChatRobot/src/adapters/desktop/bridge_server.py": 1167,
    "ChatRobot/src/adapters/desktop/dto.py": 1083,
    "ChatRobot/src/core/brain.py": 1190,
    "ChatRobot/src/core/cognition/expression.py": 809,
    "ChatRobot/src/core/config.py": 1852,
    "ChatRobot/src/core/content_assets.py": 1376,
    "ChatRobot/src/core/execution_guard.py": 876,
    "ChatRobot/src/core/knowledge/store.py": 921,
    "ChatRobot/src/core/learning_scheduler.py": 1111,
    "ChatRobot/src/core/llm.py": 1722,
    "ChatRobot/src/core/memory/living_memory_store.py": 2001,
    "ChatRobot/src/core/memory/memory_production.py": 1275,
    "ChatRobot/src/core/perception/ocr.py": 803,
    "ChatRobot/src/core/persona/affect_flavors.py": 2048,
    "ChatRobot/src/core/persona/state.py": 1124,
    "ChatRobot/src/core/reply_pipeline.py": 2349,
    "ChatRobot/src/integrations/bilibili/client.py": 809,
}

LEGACY_DESKTOP_FILE_LINE_BUDGETS: dict[str, int] = {
    "Desktop/src/renderer/sprite_renderer.ts": 1468,
    "Desktop/src/types/manifest.ts": 914,
    "Desktop/src/windows/panel/panel_controller.ts": 1254,
    "Desktop/src/windows/panel/panel_view.ts": 2410,
    "Desktop/src/windows/pet/pet_view.ts": 1625,
    "Desktop/src-tauri/src/bridge_proxy.rs": 1736,
    "Desktop/src-tauri/src/lib.rs": 1728,
    "Desktop/src-tauri/src/window_win.rs": 1706,
}

# Existing Python functions/methods exceeding DEFAULT_MAX_PY_FUNCTION_LINES at baseline.
# Ratchet invariant: budgets and exemptions may only shrink, never grow.
LEGACY_PY_FUNCTION_LINE_BUDGETS: dict[tuple[str, str], int] = {
    ("adapters/bilibili/adapter.py", "_send_text_unlocked"): 188,
    ("adapters/bilibili/adapter.py", "approve_pending_comment"): 383,
    ("adapters/bilibili/adapter.py", "maybe_comment_on_browsed_video"): 177,
    ("adapters/bilibili/adapter.py", "poll_once"): 182,
    ("core/brain.py", "__init__"): 259,
    ("core/brain_dispatch.py", "dispatch_private_message"): 175,
    ("core/cognition/expression.py", "plan_expression"): 162,
    ("core/cognition/stages.py", "guard_expression_plan_for_execution"): 160,
    ("core/commands/bili_cmds.py", "_handle_bili_admin_commands"): 269,
    ("core/config.py", "reload_if_changed"): 1009,
    ("core/context_attention.py", "evaluate_activation"): 156,
    ("core/context_attention.py", "select"): 169,
    ("core/execution_guard.py", "execute"): 161,
    ("core/knowledge/store.py", "sync_index"): 179,
    ("core/learning_scheduler.py", "run_bili_auto_browse_tick"): 183,
    ("core/learning_scheduler.py", "run_learning_tick"): 174,
    ("core/llm.py", "chat_reply_with_tools"): 261,
    ("core/llm_context.py", "build_chat_prompt"): 332,
    ("core/memory/privacy_membrane.py", "assemble"): 168,
    ("core/memory/token_budget_store.py", "reserve"): 165,
    ("core/perception/manifest.py", "verify_plugin_manifest"): 421,
    ("core/perception/runtime.py", "run"): 221,
    ("core/persona/affect_flavors.py", "apply_affect_stimuli"): 242,
    ("core/persona/affect_flavors.py", "extract_affect_stimuli"): 224,
    ("core/persona/lifecycle.py", "evaluate_and_maybe_send"): 285,
    ("core/reply_pipeline.py", "_evolve_cognition"): 453,
    ("core/reply_pipeline.py", "_execute_expression_plan"): 341,
    ("core/reply_pipeline.py", "_perceive_burst"): 220,
    ("core/reply_pipeline.py", "_plan_expression"): 175,
    ("core/reply_pipeline.py", "deliver_reply_and_record"): 231,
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

    def test_desktop_source_file_line_budgets(self) -> None:
        violations: list[str] = []
        for path in _desktop_source_files(REPOSITORY_ROOT):
            rel = path.relative_to(REPOSITORY_ROOT).as_posix()
            budget = LEGACY_DESKTOP_FILE_LINE_BUDGETS.get(rel, DEFAULT_MAX_FILE_LINES)
            actual = _line_count(path)
            if actual > budget:
                violations.append(f"{rel}: {actual} lines > budget {budget}")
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
        violations: list[str] = []
        for path in service_files:
            if not path.is_file():
                continue
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "core.brain" or alias.name.startswith("core.brain."):
                            violations.append(f"{path.name}: import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if mod == "core.brain" or mod.startswith("core.brain."):
                        violations.append(f"{path.name}: from {mod} import ...")
                elif isinstance(node, ast.Attribute) and node.attr == "_brain":
                    violations.append(f"{path.name}: attribute ._brain")
        self.assertEqual(violations, [], "Forbidden core.brain coupling:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
