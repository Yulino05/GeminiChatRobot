# v0.5.6 Phase 0 baseline

Measured before Phase 0 changes in the `ChatRobot/` directory.

- `python -m ruff check src tests`: 148 diagnostics, command failed.
- `python -m mypy --explicit-package-bases --follow-imports=skip src`: 232 diagnostics, command failed.
- `python -m unittest discover -s tests -v`: 153 tests, all passed.

The ruff and mypy counts are an informational baseline. Later phases use the
changed-file list for incremental gates and do not treat historical diagnostics
as new failures.

## Phase 1 scope record

The previous-batch Python files checked in Phase 1 were

```text
src/adapters/bilibili/adapter.py
src/adapters/napcat.py
src/core/brain.py
src/core/learning_scheduler.py
src/integrations/bilibili/client.py
src/main.py
src/skills/video_watcher/models.py
src/skills/video_watcher/reader.py
tests/test_bili_adapter.py
tests/test_config.py
tests/test_eval_replay.py
tests/test_phase4_and_commands.py
tests/test_runtime_hardening.py
tests/test_video_watcher.py
tools/eval_replay.py
```

Phase 1 finished with zero ruff and mypy diagnostics on this list. The full
offline suite passed with 153 tests.

## Phase 2 result record

Phase 2 added the schema v5 identity-link repository, external message ID
normalization, adapter and pipeline protocol updates, and opt-in configuration.
The v4 to v5 migration was exercised in a temporary SQLite database, including
failure recovery from a `Connection.backup()` copy. The final changed-file gate
passed ruff and mypy, and the full offline suite passed with 159 tests.

## Phase 3A result record

Root-level test files were moved into `tests/modules/` and
`tests/main_process/`. The mixed architecture test was split so its action and
lock checks remain in the module suite while its BotBrain chain check belongs to
the main-process suite. The module discover command passed 140 tests, the main
process discover command passed 19 tests, and the root discover command passed
159 tests without duplication. The final changed-file gate passed ruff and
mypy on 66 Python files.
