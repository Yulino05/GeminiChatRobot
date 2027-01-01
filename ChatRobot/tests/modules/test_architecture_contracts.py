"""Offline architecture guard tests for layer boundaries and repository conventions."""

from __future__ import annotations

import ast
import io
import re
import tempfile
import tokenize
import unittest
from pathlib import Path

CHATROBOT_ROOT = Path(__file__).resolve().parents[2]
REPOSITORY_ROOT = CHATROBOT_ROOT.parent
SRC_ROOT = CHATROBOT_ROOT / "src"
TOOLS_ROOT = CHATROBOT_ROOT / "tools"
PROMPTS_ROOT = CHATROBOT_ROOT / "prompts"
PERSONAS_ROOT = CHATROBOT_ROOT / "personas"
DOCS_ROOT = REPOSITORY_ROOT / "docs"
DESKTOP_ROOT = REPOSITORY_ROOT / "Desktop"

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

DESKTOP_SKIP_DIR_NAMES = frozenset({"node_modules", "dist", "target", "__pycache__"})
DESKTOP_BINARY_SUFFIXES = frozenset(
    {".png", ".ico", ".jpg", ".jpeg", ".webp", ".wav", ".mp3", ".ogg", ".pyc", ".pyo", ".exe"}
)
DESKTOP_SQLITE_FORBIDDEN_RE = re.compile(
    r"(?i)(?:\b(?:memory|knowledge)\.db\b"
    r"|\b(?:sqlite3|rusqlite|sqlx|better[-_]sqlite3|tauri[-_]plugin[-_]sql)\b)"
)
DESKTOP_ENV_ACCESS_RE = re.compile(
    r"(?i)(?:ChatRobot[/\\]\.env\b"
    r"|(?:[\"'`]|[/\\])\.env(?:\.[A-Za-z0-9_-]+)?(?=$|[\"'`\s,;)\]\}])"
    r"|\b(?:dotenv|dotenvy|python[-_]dotenv|load_dotenv)\b)"
)
_RUST_CFG_TEST_RE = re.compile(r"[ \t]*#\[\s*cfg\s*\(\s*test\s*\)\s*\]")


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


def _is_core_brain_target(target: str) -> bool:
    return target in {"core.brain", "src.core.brain"} or target.startswith(
        ("core.brain.", "src.core.brain.")
    )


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
            elif _is_core_brain_target(target):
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
            if _is_core_brain_target(target):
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


def _is_desktop_skipped_path(rel_parts: tuple[str, ...]) -> bool:
    if any(part in DESKTOP_SKIP_DIR_NAMES for part in rel_parts):
        return True
    for idx in range(len(rel_parts) - 1):
        if rel_parts[idx] == "assets" and rel_parts[idx + 1] == "packs":
            return True
    return False


def _desktop_guard_files(repository_root: Path) -> list[Path]:
    desktop_root = repository_root / "Desktop"
    if not desktop_root.exists():
        return []
    candidates: set[Path] = set()
    for rel_dir in (Path("src"), Path("src-tauri") / "src", Path("scripts")):
        scan_dir = desktop_root / rel_dir
        if not scan_dir.is_dir():
            continue
        for path in scan_dir.rglob("*"):
            if not path.is_file() or path.suffix.lower() in DESKTOP_BINARY_SUFFIXES:
                continue
            rel_parts = path.relative_to(desktop_root).parts
            if not _is_desktop_skipped_path(rel_parts):
                candidates.add(path)
    cargo_toml = desktop_root / "src-tauri" / "Cargo.toml"
    if cargo_toml.is_file():
        candidates.add(cargo_toml)
    return sorted(candidates)


def _is_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _match_rust_raw_string_start(text: str, pos: int) -> tuple[int, int] | None:
    """Match Rust raw string opener (`r`, `br`, `cr` + optional `#` + `"`) at `pos`."""
    n = len(text)
    if pos > 0 and _is_ident_char(text[pos - 1]):
        return None
    if text[pos] == "r":
        j = pos + 1
    elif pos + 1 < n and text[pos] in {"b", "c"} and text[pos + 1] == "r":
        j = pos + 2
    else:
        return None
    hashes = 0
    while j < n and text[j] == "#":
        hashes += 1
        j += 1
    if j < n and text[j] == '"':
        return j + 1, hashes
    return None


def _match_rust_char_literal_end(text: str, pos: int) -> int | None:
    """Match Rust char/byte literal (`'x'`, `'\\''`, `'{'`, `'}'`, `'"'`, `b'{'`, `'\\u{...}'`)."""
    n = len(text)
    if text[pos] == "b":
        if pos > 0 and _is_ident_char(text[pos - 1]):
            return None
        if pos + 1 >= n or text[pos + 1] != "'":
            return None
        q = pos + 1
    elif text[pos] == "'":
        q = pos
    else:
        return None

    j = q + 1
    if j >= n or text[j] in {"\n", "'"}:
        return None
    if text[j] == "\\":
        j += 1
        if j >= n or text[j] == "\n":
            return None
        if text[j] == "x":
            j += 3
        elif text[j] == "u" and j + 1 < n and text[j + 1] == "{":
            close_brace = text.find("}", j + 2)
            if close_brace == -1 or "\n" in text[j + 2 : close_brace]:
                return None
            j = close_brace + 1
        else:
            j += 1
    else:
        j += 1
    if j < n and text[j] == "'":
        return j + 1
    return None


def _strip_c_style_comments(text: str, *, rust_mode: bool = False) -> str:
    """Strip `//` and `/* */` comments while respecting string literals and preserving line numbers."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch == "/" and nxt == "*":
            out.extend((" ", " "))
            i += 2
            while i < n:
                if text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    out.extend((" ", " "))
                    i += 2
                    break
                out.append("\n" if text[i] == "\n" else " ")
                i += 1
            continue
        if rust_mode:
            raw_match = _match_rust_raw_string_start(text, i)
            if raw_match is not None:
                after_quote, hashes = raw_match
                out.append(text[i:after_quote])
                i = after_quote
                closing = '"' + ("#" * hashes)
                end_idx = text.find(closing, i)
                if end_idx == -1:
                    out.append(text[i:])
                    break
                out.append(text[i : end_idx + len(closing)])
                i = end_idx + len(closing)
                continue
            char_end = _match_rust_char_literal_end(text, i)
            if char_end is not None:
                out.append(text[i:char_end])
                i = char_end
                continue
        if ch == '"' or (not rust_mode and ch in {"'", "`"}):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                c = text[i]
                out.append(c)
                i += 1
                if c == "\\" and i < n:
                    out.append(text[i])
                    i += 1
                elif c == quote:
                    break
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_rust_cfg_test_blocks(comment_stripped_rust: str) -> str:
    """Blank out Rust `#[cfg(test)]` items while tracking normal, raw, and char literals."""
    lines = comment_stripped_rust.splitlines(keepends=True)
    out_lines: list[str] = []
    pending_cfg_test = False
    brace_depth = 0
    in_string = False
    raw_hashes: int | None = None

    for line in lines:
        chars: list[str] = []
        i = 0
        if not pending_cfg_test and brace_depth == 0:
            m = _RUST_CFG_TEST_RE.match(line, 0)
            if m is None:
                out_lines.append(line)
                continue
            pending_cfg_test = True
            chars.append(" " * m.end())
            i = m.end()

        # Inside a `#[cfg(test)]` header or body: track braces outside string/raw/char literals.
        n = len(line)
        while i < n:
            ch = line[i]
            if ch == "\n":
                chars.append("\n")
                i += 1
                continue
            if raw_hashes is not None:
                if ch == '"' and line[i + 1 : i + 1 + raw_hashes] == ("#" * raw_hashes):
                    consume = 1 + raw_hashes
                    chars.append(" " * consume)
                    i += consume
                    raw_hashes = None
                    continue
                chars.append(" ")
                i += 1
                continue
            if in_string:
                chars.append(" ")
                if ch == "\\" and i + 1 < n and line[i + 1] != "\n":
                    chars.append(" ")
                    i += 2
                    continue
                if ch == '"':
                    in_string = False
                i += 1
                continue
            raw_match = _match_rust_raw_string_start(line, i)
            if raw_match is not None:
                after_quote, hashes = raw_match
                chars.append(" " * (after_quote - i))
                i = after_quote
                raw_hashes = hashes
                continue
            char_end = _match_rust_char_literal_end(line, i)
            if char_end is not None:
                chars.append(" " * (char_end - i))
                i = char_end
                continue
            if ch == '"':
                in_string = True
                chars.append(" ")
                i += 1
                continue
            if ch == "{":
                brace_depth += 1
                pending_cfg_test = False
                chars.append(" ")
                i += 1
                continue
            if ch == "}" and brace_depth > 0:
                brace_depth -= 1
                chars.append(" ")
                i += 1
                if brace_depth == 0:
                    m_next = _RUST_CFG_TEST_RE.match(line, i)
                    if m_next is not None:
                        pending_cfg_test = True
                        chars.append(" " * (m_next.end() - i))
                        i = m_next.end()
                        continue
                    # Keep any remaining production code on the same line after closing `}`.
                    chars.append(line[i:])
                    break
                continue
            if ch == ";" and pending_cfg_test and brace_depth == 0:
                pending_cfg_test = False
                chars.append(" ")
                i += 1
                m_next = _RUST_CFG_TEST_RE.match(line, i)
                if m_next is not None:
                    pending_cfg_test = True
                    chars.append(" " * (m_next.end() - i))
                    i = m_next.end()
                    continue
                chars.append(line[i:])
                break
            chars.append(" ")
            i += 1
        out_lines.append("".join(chars))
    return "".join(out_lines)


def _strip_hash_comments_python(text: str) -> str:
    lines = text.splitlines(keepends=True)
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, IndentationError):
        return "\n".join(line.split("#", 1)[0] for line in text.splitlines())
    mutable = [list(line) for line in lines]
    for tok in tokens:
        if tok.type != tokenize.COMMENT:
            continue
        row, start_col = tok.start
        _, end_col = tok.end
        if 1 <= row <= len(mutable):
            line_chars = mutable[row - 1]
            for col in range(start_col, min(end_col, len(line_chars))):
                if line_chars[col] != "\n":
                    line_chars[col] = " "
    return "".join("".join(chars) for chars in mutable)


def _strip_hash_comments_toml(text: str) -> str:
    out_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        quote: str | None = None
        i = 0
        n = len(line)
        chars: list[str] = []
        while i < n:
            ch = line[i]
            if quote is not None:
                chars.append(ch)
                if quote == '"' and ch == "\\" and i + 1 < n:
                    chars.append(line[i + 1])
                    i += 2
                    continue
                if ch == quote:
                    quote = None
                i += 1
                continue
            if ch in {'"', "'"}:
                quote = ch
                chars.append(ch)
                i += 1
                continue
            if ch == "#":
                ending = "\n" if line.endswith("\n") else ""
                chars.append(" " * (n - i - len(ending)) + ending)
                break
            chars.append(ch)
            i += 1
        out_lines.append("".join(chars))
    return "".join(out_lines)


def _strip_non_code_for_env_scan(path: Path, text: str) -> str:
    suffix = path.suffix.lower()
    if suffix == ".rs":
        no_comments = _strip_c_style_comments(text, rust_mode=True)
        return _strip_rust_cfg_test_blocks(no_comments)
    if suffix in {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".css"}:
        return _strip_c_style_comments(text, rust_mode=False)
    if suffix == ".py":
        return _strip_hash_comments_python(text)
    if suffix == ".toml":
        return _strip_hash_comments_toml(text)
    return text


def _desktop_sqlite_violations(repository_root: Path) -> list[tuple[str, str, int, str]]:
    """Enforce zero business SQLite access across Desktop frontend, Rust host, Cargo.toml, and scripts."""
    violations: list[tuple[str, str, int, str]] = []
    for path in _desktop_guard_files(repository_root):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for line_number, line in enumerate(text.splitlines(), 1):
            for match in DESKTOP_SQLITE_FORBIDDEN_RE.finditer(line):
                violations.append(("desktop_sqlite_access", str(path), line_number, match.group(0)))
    return violations


def _desktop_env_access_violations(repository_root: Path) -> list[tuple[str, str, int, str]]:
    """Enforce zero direct `.env` file reading/writing or dotenv usage in Desktop sources/scripts."""
    violations: list[tuple[str, str, int, str]] = []
    for path in _desktop_guard_files(repository_root):
        try:
            raw_text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        cleaned = _strip_non_code_for_env_scan(path, raw_text)
        for line_number, line in enumerate(cleaned.splitlines(), 1):
            for match in DESKTOP_ENV_ACCESS_RE.finditer(line):
                violations.append(("desktop_env_access", str(path), line_number, match.group(0)))
    return violations


def _alpha_panel_retirement_violations(chatrobot_root: Path) -> list[tuple[str, str, int, str]]:
    """Enforce that retired `tools/alpha_panel` is absent and unimported by `src/` and `tools/`."""
    violations: list[tuple[str, str, int, str]] = []
    alpha_panel_dir = chatrobot_root / "tools" / "alpha_panel"
    if alpha_panel_dir.exists():
        violations.append(("alpha_panel_dir_exists", str(alpha_panel_dir), 0, "tools/alpha_panel"))
    for base in (chatrobot_root / "src", chatrobot_root / "tools"):
        for path in _python_files(base):
            for target, line in _import_targets(path, base):
                if "alpha_panel" in target.split("."):
                    violations.append(("alpha_panel_import", str(path), line, target))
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

    def test_desktop_never_accesses_business_sqlite(self) -> None:
        self.assertTrue(DESKTOP_ROOT.is_dir())
        scanned = _desktop_guard_files(REPOSITORY_ROOT)
        self.assertTrue(any(p.name == "Cargo.toml" for p in scanned))
        self.assertTrue(any(p.suffix == ".ts" for p in scanned))
        self.assertTrue(any(p.suffix == ".rs" for p in scanned))
        self.assertTrue(any(p.suffix == ".py" for p in scanned))
        self.assertEqual(_desktop_sqlite_violations(REPOSITORY_ROOT), [])

    def test_desktop_sqlite_guard_detects_violations_and_skips_build_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir)
            for rel in (
                "Desktop/src",
                "Desktop/src-tauri/src",
                "Desktop/scripts",
                "Desktop/node_modules/pkg",
                "Desktop/dist",
                "Desktop/src-tauri/target/debug",
                "Desktop/assets/packs/demo",
            ):
                (repo / rel).mkdir(parents=True, exist_ok=True)
            (repo / "Desktop/src/good.ts").write_text("export const ok = true;\n", encoding="utf-8")
            (repo / "Desktop/src/bad.ts").write_text(
                'import Database from "better-sqlite3";\nconst db = "memory.db";\n',
                encoding="utf-8",
            )
            (repo / "Desktop/src-tauri/Cargo.toml").write_text(
                '[dependencies]\nrusqlite = "0.31"\ntauri-plugin-sql = "2"\n',
                encoding="utf-8",
            )
            (repo / "Desktop/src-tauri/src/bad.rs").write_text(
                'use sqlx::SqlitePool;\nconst DB: &str = "knowledge.db";\n',
                encoding="utf-8",
            )
            (repo / "Desktop/scripts/bad.py").write_text("import sqlite3\n", encoding="utf-8")
            # Build/third-party/pack directories must be skipped
            (repo / "Desktop/node_modules/pkg/index.js").write_text("sqlite3", encoding="utf-8")
            (repo / "Desktop/dist/bundle.js").write_text("memory.db", encoding="utf-8")
            (repo / "Desktop/src-tauri/target/debug/out.rs").write_text(
                "rusqlite", encoding="utf-8"
            )
            (repo / "Desktop/assets/packs/demo/meta.json").write_text(
                "knowledge.db", encoding="utf-8"
            )

            violations = _desktop_sqlite_violations(repo)

        flagged_names = {Path(item[1]).name for item in violations}
        self.assertEqual(flagged_names, {"bad.ts", "Cargo.toml", "bad.rs", "bad.py"})
        tokens = {item[3].lower() for item in violations}
        self.assertTrue(
            {
                "better-sqlite3",
                "memory.db",
                "rusqlite",
                "tauri-plugin-sql",
                "sqlx",
                "knowledge.db",
                "sqlite3",
            }.issubset(tokens)
        )

    def test_desktop_never_directly_accesses_env_files(self) -> None:
        self.assertTrue(DESKTOP_ROOT.is_dir())
        self.assertEqual(_desktop_env_access_violations(REPOSITORY_ROOT), [])

    def test_desktop_env_guard_catches_real_access_and_allows_comments_and_tests(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir)
            for rel in ("Desktop/src", "Desktop/src-tauri/src", "Desktop/scripts"):
                (repo / rel).mkdir(parents=True, exist_ok=True)
            (repo / "Desktop/src/ok.ts").write_text(
                "// Never touches ChatRobot/.env\n"
                "/* also ignores .env in block comments */\n"
                "export const isDev = Boolean(import.meta.env?.DEV);\n",
                encoding="utf-8",
            )
            (repo / "Desktop/src/bad.ts").write_text(
                'const p = "../ChatRobot/.env";\n',
                encoding="utf-8",
            )
            (repo / "Desktop/src-tauri/src/ok.rs").write_text(
                "/// Never touches `ChatRobot/.env` directly.\n"
                'pub fn home() -> Option<String> { std::env::var("HOME").ok() }\n'
                "#[cfg(test)]\n"
                "mod tests {\n"
                "    #[test]\n"
                "    fn redact_test() {\n"
                '        let sample = "/home/user/.env";\n'
                "        assert!(!sample.is_empty());\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            (repo / "Desktop/src-tauri/src/bad_after_test.rs").write_text(
                "#[cfg(test)]\n"
                "mod tests {\n"
                '    fn ok_fixture() { let _ = "/tmp/.env"; }\n'
                "}\n"
                'pub fn leak() { let _ = std::fs::read_to_string(".env"); }\n',
                encoding="utf-8",
            )
            (repo / "Desktop/src-tauri/Cargo.toml").write_text(
                '# comment about .env\n[dependencies]\ndotenvy = "0.15"\n',
                encoding="utf-8",
            )
            (repo / "Desktop/scripts/bad.py").write_text(
                "# safe comment about .env\n"
                "from dotenv import load_dotenv\n"
                'text = open(".env").read()\n',
                encoding="utf-8",
            )
            (repo / "Desktop/scripts/ok.py").write_text(
                "# never reads ChatRobot/.env\nimport os\nVAL = os.environ.get('PATH', '')\n",
                encoding="utf-8",
            )

            violations = _desktop_env_access_violations(repo)

        flagged_names = {Path(item[1]).name for item in violations}
        self.assertEqual(flagged_names, {"bad.ts", "bad_after_test.rs", "Cargo.toml", "bad.py"})

    def test_rust_cfg_test_stripper_handles_raw_strings_and_char_literals(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir)
            rs_dir = repo / "Desktop" / "src-tauri" / "src"
            rs_dir.mkdir(parents=True, exist_ok=True)
            (rs_dir / "tricky_cfg_test.rs").write_text(
                "#[cfg(test)]\n"
                "mod tests {\n"
                "    #[test]\n"
                "    fn unbalanced_literals() {\n"
                '        let a = r#"\n'
                "            {{{ unbalanced open braces\n"
                "            }}} unbalanced close braces\n"
                "            /tmp/.env\n"
                '        "#;\n'
                '        let b = br##"\n'
                '            "# fake close with }}} and {{\n'
                "            ChatRobot/.env\n"
                '        "##;\n'
                '        let c = cr#"}}} // not a comment"#;\n'
                "        let d: char = '}';\n"
                "        let e: char = '{';\n"
                "        let f: char = '\"';\n"
                "        let g: u8 = b'{';\n"
                "        let h: u8 = b'}';\n"
                "        let _ = (a, b, c, d, e, f, g, h);\n"
                "    }\n"
                "}\n"
                'pub fn prod_leak() { let _ = std::fs::read_to_string("../ChatRobot/.env"); }\n',
                encoding="utf-8",
            )

            violations = _desktop_env_access_violations(repo)

        self.assertGreaterEqual(len(violations), 1)
        self.assertTrue(all(Path(item[1]).name == "tricky_cfg_test.rs" for item in violations))
        # Must pinpoint the exact production line (line 23), not lines inside #[cfg(test)]
        self.assertTrue(all(item[2] == 23 for item in violations))

    def test_rust_cfg_test_stripper_handles_same_line_blocks_and_trailing_prod_code(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir)
            rs_dir = repo / "Desktop" / "src-tauri" / "src"
            rs_dir.mkdir(parents=True, exist_ok=True)
            (rs_dir / "inline_cfg_test.rs").write_text(
                '#[cfg(test)] mod tests { const OK: &str = "../ChatRobot/.env"; } '
                'const PROD: &str = "../ChatRobot/.env";\n',
                encoding="utf-8",
            )
            (rs_dir / "same_line_open.rs").write_text(
                "#[cfg(test)] mod tests {\n"
                '    const OK: &str = "../ChatRobot/.env";\n'
                "}\n"
                'const PROD2: &str = "../ChatRobot/.env";\n',
                encoding="utf-8",
            )

            violations = _desktop_env_access_violations(repo)

        by_file: dict[str, set[int]] = {}
        for _, file_path, line_no, _ in violations:
            by_file.setdefault(Path(file_path).name, set()).add(line_no)
        self.assertEqual(by_file, {"inline_cfg_test.rs": {1}, "same_line_open.rs": {4}})

    def test_desktop_adapter_never_imports_core_brain(self) -> None:
        desktop_adapter_root = SRC_ROOT / "adapters" / "desktop"
        self.assertTrue(desktop_adapter_root.is_dir())
        self.assertGreater(len(_python_files(desktop_adapter_root)), 0)
        desktop_violations = [
            item
            for item in _architecture_import_violations(SRC_ROOT)
            if item[0] == "adapters_to_core_brain"
            and Path(item[1]).resolve().is_relative_to(desktop_adapter_root.resolve())
        ]
        self.assertEqual(desktop_violations, [])

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            src = root / "src"
            for package in ("core", "adapters/desktop"):
                (src / package).mkdir(parents=True, exist_ok=True)
                (src / package / "__init__.py").write_text("", encoding="utf-8")
            (src / "adapters" / "__init__.py").write_text("", encoding="utf-8")
            (src / "adapters" / "desktop" / "good.py").write_text(
                "from core.protocol import DesktopHostPort\n", encoding="utf-8"
            )
            (src / "adapters" / "desktop" / "bad_core.py").write_text(
                "import core.brain\n", encoding="utf-8"
            )
            (src / "adapters" / "desktop" / "bad_from_core.py").write_text(
                "from core.brain import BotBrain\n", encoding="utf-8"
            )
            (src / "adapters" / "desktop" / "bad_src_core.py").write_text(
                "from src.core.brain import BotBrain\n", encoding="utf-8"
            )
            (src / "adapters" / "desktop" / "bad_src_from.py").write_text(
                "from src.core import brain\n", encoding="utf-8"
            )
            (src / "adapters" / "desktop" / "bad_rel.py").write_text(
                "from ...core import brain\n", encoding="utf-8"
            )

            violations = [
                item
                for item in _architecture_import_violations(src)
                if item[0] == "adapters_to_core_brain"
            ]

        flagged_files = {Path(item[1]).name for item in violations}
        self.assertEqual(
            flagged_files,
            {
                "bad_core.py",
                "bad_from_core.py",
                "bad_src_core.py",
                "bad_src_from.py",
                "bad_rel.py",
            },
        )

    def test_alpha_panel_is_retired_and_unreferenced(self) -> None:
        self.assertFalse((TOOLS_ROOT / "alpha_panel").exists())
        self.assertEqual(_alpha_panel_retirement_violations(CHATROBOT_ROOT), [])

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src").mkdir()
            (root / "tools" / "alpha_panel").mkdir(parents=True)
            (root / "src" / "leak_src.py").write_text(
                "from tools.alpha_panel.server import AlphaPanelServer\n", encoding="utf-8"
            )
            (root / "tools" / "leak_tool.py").write_text("import alpha_panel\n", encoding="utf-8")

            violations = _alpha_panel_retirement_violations(root)

        kinds = {item[0] for item in violations}
        self.assertEqual(kinds, {"alpha_panel_dir_exists", "alpha_panel_import"})
        flagged_names = {Path(item[1]).name for item in violations}
        self.assertEqual(flagged_names, {"alpha_panel", "leak_src.py", "leak_tool.py"})

    def test_model_version_guard_covers_desktop_adapter_and_tools(self) -> None:
        desktop_adapter_root = SRC_ROOT / "adapters" / "desktop"
        self.assertGreater(len(_python_files(desktop_adapter_root)), 0)
        self.assertEqual(_model_version_violations(CHATROBOT_ROOT), [])

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src" / "adapters" / "desktop").mkdir(parents=True)
            (root / "tools").mkdir()
            (root / "src" / "adapters" / "desktop" / "bad_desktop.py").write_text(
                'DEFAULT = "gemini-2.5-flash"\n', encoding="utf-8"
            )
            (root / "tools" / "bad_tool.py").write_text(
                'MODEL = "claude-3.5-sonnet"\n', encoding="utf-8"
            )

            violations = _model_version_violations(root)

        flagged_names = {Path(item[0]).name for item in violations}
        self.assertEqual(flagged_names, {"bad_desktop.py", "bad_tool.py"})


if __name__ == "__main__":
    unittest.main()
