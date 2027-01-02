"""Run the repository's offline validation gates from the ChatRobot directory.

The command discovers changed Python files for incremental ruff and mypy checks,
then always runs the complete offline unittest suite. It never contacts external
services or loads production databases.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

CHATROBOT_ROOT = Path(__file__).resolve().parents[1]
REPOSITORY_ROOT = CHATROBOT_ROOT.parent
# This historical module keeps its established layout. A pure formatting pass
# belongs in a separate style-only change and must not block functional CI.
_RUFF_FORMAT_EXCLUDED_FILES = frozenset({"src/core/persona/state.py"})
_LOOPBACK_NO_PROXY_HOSTS = ("127.0.0.1", "localhost", "::1")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str
    returncode: int = 0
    detail: str = ""


def _merge_loopback_no_proxy(existing: str | None) -> str:
    """Return a deduplicated NO_PROXY list containing local loopback hosts."""
    items: list[str] = []
    seen: set[str] = set()
    for raw in (existing or "").split(","):
        entry = raw.strip()
        if entry and entry.lower() not in seen:
            items.append(entry)
            seen.add(entry.lower())
    for host in _LOOPBACK_NO_PROXY_HOSTS:
        if host.lower() not in seen:
            items.append(host)
            seen.add(host.lower())
    return ",".join(items)


def _build_offline_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Ensure offline subprocesses bypass host proxies for loopback traffic."""
    env = dict(os.environ if base_env is None else base_env)
    existing_parts = [
        value for key, value in env.items() if key.lower() == "no_proxy" and value.strip()
    ]
    merged = _merge_loopback_no_proxy(",".join(existing_parts))
    for key in [k for k in env if k.lower() == "no_proxy"]:
        del env[key]
    env["NO_PROXY"] = merged
    if os.name != "nt":
        env["no_proxy"] = merged
    return env


def _run_command(
    name: str,
    command: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
) -> CheckResult:
    subprocess_env = _build_offline_env() if env is None else dict(env)
    try:
        completed = subprocess.run(
            command,
            cwd=CHATROBOT_ROOT,
            env=subprocess_env,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
        )
    except FileNotFoundError:
        return CheckResult(name, "NOT INSTALLED", detail=f"executable not found: {command[0]}")

    output = "\n".join(part for part in (completed.stdout, completed.stderr) if part)
    if completed.returncode == 0:
        return CheckResult(name, "PASS", detail=output)
    return CheckResult(name, "FAIL", completed.returncode, output)


def _module_is_installed(module_name: str) -> bool:
    return importlib.util.find_spec(module_name) is not None


def _resolve_git_commit(ref: str) -> str | None:
    """Resolve a git ref to a commit SHA, or return None if unavailable."""
    candidate = ref.strip()
    if not candidate:
        return None
    try:
        completed = subprocess.run(
            ("git", "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"),
            cwd=REPOSITORY_ROOT,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
        )
    except FileNotFoundError:
        return None
    if completed.returncode != 0:
        return None
    resolved = completed.stdout.strip()
    return resolved or None


def _git_paths(command: Sequence[str]) -> list[Path]:
    try:
        completed = subprocess.run(
            command,
            cwd=REPOSITORY_ROOT,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
        )
    except FileNotFoundError:
        return []
    if completed.returncode != 0:
        return []
    return [REPOSITORY_ROOT / line for line in completed.stdout.splitlines() if line]


def _ci_changed_paths() -> list[Path]:
    """Return the Python paths changed by the current GitHub Actions revision."""
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    head_sha = os.environ.get("GITHUB_SHA", "HEAD")
    ranges: list[tuple[str, ...]] = []

    if event_name == "pull_request":
        base_sha = os.environ.get("GITHUB_BASE_SHA", "")
        if base_sha:
            ranges.append(
                ("git", "diff", "--name-only", "--diff-filter=ACMR", f"{base_sha}...{head_sha}")
            )
        base_ref = os.environ.get("GITHUB_BASE_REF", "")
        if base_ref:
            ranges.append(
                (
                    "git",
                    "diff",
                    "--name-only",
                    "--diff-filter=ACMR",
                    f"origin/{base_ref}...{head_sha}",
                )
            )
    elif event_name == "push":
        before_sha = os.environ.get("GITHUB_EVENT_BEFORE", "")
        if before_sha and not set(before_sha) == {"0"}:
            ranges.append(
                ("git", "diff", "--name-only", "--diff-filter=ACMR", f"{before_sha}...{head_sha}")
            )
        else:
            ranges.append(
                ("git", "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", head_sha)
            )

    for command in ranges:
        paths = _git_paths(command)
        if paths:
            return paths
    return []


def _changed_python_files(
    explicit_files: Sequence[str] | None,
    *,
    base_ref: str | None = None,
) -> list[Path]:
    if explicit_files is not None:
        candidates = [CHATROBOT_ROOT / filename for filename in explicit_files]
    else:
        candidates = _git_paths(("git", "diff", "--name-only", "--diff-filter=ACMR", "HEAD"))
        candidates.extend(_git_paths(("git", "ls-files", "--others", "--exclude-standard")))
        if base_ref is not None:
            candidates.extend(
                _git_paths(
                    ("git", "diff", "--name-only", "--diff-filter=ACMR", f"{base_ref}...HEAD")
                )
            )
        else:
            candidates.extend(_ci_changed_paths())

    result: set[Path] = set()
    for candidate in candidates:
        path = candidate.resolve()
        try:
            path.relative_to(CHATROBOT_ROOT)
        except ValueError:
            continue
        if path.suffix == ".py" and path.is_file():
            result.add(path)
    return sorted(result)


def _format_command_result(result: CheckResult) -> str:
    summary = f"[{result.status}] {result.name}"
    if result.detail:
        return f"{summary}\n{result.detail.rstrip()}"
    return summary


def _format_summary(results: Sequence[CheckResult]) -> str:
    """Return the stable machine-readable final summary required by v0.7.0."""
    counts = Counter(result.status for result in results)
    passed = counts.get("PASS", 0)
    failed = counts.get("FAIL", 0)
    skipped = counts.get("SKIPPED", 0)
    unavailable = counts.get("NOT INSTALLED", 0)
    if failed:
        outcome = "FAILED"
    elif unavailable:
        outcome = "INCOMPLETE"
    else:
        outcome = "PASSED"
    return (
        f"[SUMMARY] PASS={passed} FAIL={failed} SKIPPED={skipped} "
        f"NOT_INSTALLED={unavailable} RESULT={outcome}"
    )


def run_validation(
    explicit_files: Sequence[str] | None = None,
    *,
    base_ref: str | None = None,
    skip_tests: bool = False,
) -> int:
    resolved_base: str | None = None
    if base_ref is not None:
        resolved_base = _resolve_git_commit(base_ref)
        if resolved_base is None:
            error_result = CheckResult(
                "git base ref",
                "FAIL",
                returncode=2,
                detail=f"unable to resolve git commit ref: {base_ref!r}",
            )
            print(_format_command_result(error_result))
            print(_format_summary([error_result]))
            return 2

    if resolved_base is not None:
        changed_files = _changed_python_files(explicit_files, base_ref=resolved_base)
    else:
        changed_files = _changed_python_files(explicit_files)
    results: list[CheckResult] = []
    if not changed_files:
        results.append(
            CheckResult("incremental static checks", "SKIPPED", detail="no changed Python files")
        )
    else:
        relative_files = [str(path.relative_to(CHATROBOT_ROOT)) for path in changed_files]
        if _module_is_installed("ruff"):
            results.append(
                _run_command(
                    "ruff",
                    (sys.executable, "-m", "ruff", "check", *relative_files),
                )
            )
            format_files = [
                filename
                for filename in relative_files
                if filename.replace("\\", "/") not in _RUFF_FORMAT_EXCLUDED_FILES
            ]
            if format_files:
                results.append(
                    _run_command(
                        "ruff format",
                        (sys.executable, "-m", "ruff", "format", "--check", *format_files),
                    )
                )
            else:
                results.append(
                    CheckResult(
                        "ruff format",
                        "SKIPPED",
                        detail="historical formatting baseline excluded",
                    )
                )
        else:
            results.append(
                CheckResult("ruff", "NOT INSTALLED", detail="python module ruff is unavailable")
            )

        if _module_is_installed("mypy"):
            results.append(
                _run_command(
                    "mypy",
                    (
                        sys.executable,
                        "-m",
                        "mypy",
                        "--explicit-package-bases",
                        "--follow-imports=skip",
                        *relative_files,
                    ),
                )
            )
        else:
            results.append(
                CheckResult("mypy", "NOT INSTALLED", detail="python module mypy is unavailable")
            )

    if skip_tests:
        results.append(
            CheckResult(
                "offline unittest",
                "SKIPPED",
                detail="skipped via --lint-only / --skip-tests",
            )
        )
    else:
        results.append(
            _run_command(
                "offline unittest",
                (sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"),
            )
        )

    for result in results:
        print(_format_command_result(result))
    print(_format_summary(results))

    failed = [result for result in results if result.status == "FAIL"]
    unavailable = [result for result in results if result.status == "NOT INSTALLED"]
    if failed:
        return max(result.returncode or 1 for result in failed)
    if unavailable:
        return 2
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    scope_group = parser.add_mutually_exclusive_group()
    scope_group.add_argument(
        "--changed",
        nargs="*",
        metavar="PATH",
        help="Python files relative to ChatRobot to check instead of Git-discovered changes",
    )
    scope_group.add_argument(
        "--base",
        metavar="REF",
        help=(
            "Git base ref (e.g. origin/main) to compare against HEAD via REF...HEAD "
            "in addition to uncommitted working-tree changes"
        ),
    )
    parser.add_argument(
        "--lint-only",
        "--skip-tests",
        dest="skip_tests",
        action="store_true",
        help=(
            "Run incremental ruff/format/mypy checks only and skip the full offline "
            "unittest suite (fast local iteration; do not replace full gate before commit)"
        ),
    )
    args = parser.parse_args(argv)
    return run_validation(args.changed, base_ref=args.base, skip_tests=args.skip_tests)


if __name__ == "__main__":
    raise SystemExit(main())
