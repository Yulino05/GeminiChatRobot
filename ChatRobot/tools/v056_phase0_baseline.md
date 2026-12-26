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

## Phase 3 configuration split result record

The first Phase 3 subphase extracted pure `.env` parsing and frozen path,
LLM, platform, memory, and safety configuration snapshots into
`src/core/config_values.py`. `Settings` remains the hot-reload and atomic
write-back entry point. `tools/eval_replay.py` now reuses the same parser while
keeping its `read_env()` compatibility wrapper. Targeted configuration and
replay tests passed, the full offline suite passed 160 tests, and the changed
file gate passed ruff and mypy.

## Phase 3 reply pipeline split result record

The second Phase 3 subphase moved pure history formatting, native multiturn
content folding, reply opener extraction, anti-repetition hints, sticker
filtering, and related text helpers into `src/core/reply_context.py`.
`core.reply_pipeline` continues to re-export the existing helper names and
retains the `ReplyPipeline` orchestration path. Targeted compatibility tests
passed, the full offline suite passed 161 tests, and the changed-file gate
passed ruff and mypy.

## Phase 3 LLM and persona state split result record

The third Phase 3 subphase moved prompt assembly, response extraction, text
formatting, and thinking-budget helpers into `src/core/llm_context.py`.
`GeminiLLM` remains the client, tool-round, error-reporting, and background
orchestration entry point. Pure state constants, `PhysicalSignal`, time and
satiety calculations, and signal delta calculations now live in
`src/core/persona/state_math.py`. `StateEngine` retains SQLite persistence,
window clamps, gates, and lifecycle coordination while re-exporting its
previous public state symbols.

The compatibility and state/LLM targeted tests passed. The full offline suite
passed 162 tests. Ruff passed on the changed Python files, mypy passed on the
four changed production modules, and `tools/verify_offline.py` passed its ruff,
mypy, and offline unittest gates.

## Phase 3 BotBrain split result record

The fourth Phase 3 subphase extracted the shared no-platform runtime ledger into
`src/core/brain_runtime.py`. It now owns event de-duplication, session locks,
background task tracking, cancellation, and bot-sent external message ID
normalization. `src/core/brain_dispatch.py` now owns the private-message
dispatch branch, including command routing, local actions, state observation,
and debounced reply scheduling. `BotBrain` keeps the public entry points,
collaborator assembly, adapter registration, group delegation, and shutdown
orchestration.

Compatibility and runtime integration tests passed. The full offline suite
passed 163 tests. Ruff and mypy passed for the changed production modules and
compatibility test, and the workspace contains no changes under protected
configuration, instance, persona, log, or runtime paths.

## Phase 3 runtime contracts result record

The fifth Phase 3 subphase added the protocol contracts `SessionScope`,
`ExecutionResult`, `PublishGate`, `TaskSchedule`, and `ChannelAdapter`.
`PlatformAdapter` remains the concrete compatibility base class and now also
satisfies the structural channel adapter protocol. `PublishGate` is used by
the reply pipeline for public-channel and skill bubble-splitting decisions.
`TaskSchedule` is used by the long-running proactive sharing loop, while
`IncomingMessage.scope_for()` supplies the session boundary snapshot.

Protocol boundary, compatibility, reply pipeline, listening window, and Brain
runtime tests passed. The full offline suite passed 164 tests. Ruff and mypy
passed for the changed production modules and compatibility test, and no
protected configuration, instance, persona, log, or runtime path changed.

## Phase 4 and Phase 5 handoff review record

This review records the v0.5.6 handoff boundary for QQ/NapCat and Bilibili.
It does not create future-version source directories, adapters, integrations,
configuration keys, credentials, logs, or platform interaction entry points.

### QQ/NapCat handoff to v0.5.8

The current compatibility entry points remain `src/adapters/napcat.py` and
`src/adapters/napcat_parser.py`. `NapCatAdapter` still owns the existing
OneBot v11 WebSocket lifecycle and standard message conversion path. The
current `core.protocol` adapter contract and external message ID normalization
remain the shared boundary.

The following v0.5.8 locations are intentionally absent and must be created
only by the v0.5.8 implementation phases:

- `src/adapters/qq/`
- `src/integrations/onebot_v11/`
- `src/integrations/napcat/`
- `tests/modules/test_onebot_gateway.py`
- `tests/modules/test_qq_adapter.py`
- `tests/main_process/test_qq_adapter_lifecycle.py`

The planned ownership boundary is recorded for the next version. OneBot DTOs,
events, parser logic, API echo handling, heartbeat and transport belong under
`integrations/onebot_v11/` and `integrations/napcat/`. `QQGateway` is the
adapter-facing facade. A future `adapters/qq/` implementation owns conversion
between OneBot DTOs and `IncomingMessage`, capability declarations, and QQ
send operations. `main.py` will remain the lifecycle assembly point. The
legacy NapCat entry points and QQ namespace IDs must remain available during
the migration and rollback window.

No QQ or NapCat production file, configuration, WebSocket behavior, or test
logic changed during this handoff review.

### Bilibili handoff to v0.5.7

The existing read-only components remain in place. They are
`src/adapters/bilibili/adapter.py`, `src/integrations/bilibili/`,
`src/skills/video_watcher/`, `src/core/learning_scheduler.py`,
`src/core/brain.py`, `src/core/config.py`, and
`src/core/commands/bili_cmds.py`. Existing tests remain under
`tests/modules/test_bili_adapter.py` and `tests/modules/test_video_watcher.py`.

The future `src/adapters/bilibili/thread_store.py` file is intentionally absent.
No public comment, road-user reply, `reply_and_at` thread implementation,
credential renewal flow, owner notification flow, or new Bilibili log file was
added by v0.5.6.

The v0.5.7 boundary is recorded as follows. Bilibili integration owns platform
credentials, thread storage, Bilibili-specific identifiers, and client DTOs.
The video skill consumes injected platform-neutral protocols such as
`VideoSourceClient` and `browse_once()`. The scheduler consumes the public
browse port instead of adapter internals. Generic video reports, timelines,
media cache metadata, and core protocols continue to use platform-neutral
source fields. Existing `video:bili:<bvid>` cache keys and `watched_video`
source references remain unchanged.

The v0.5.7 public interaction gate remains a future-version concern. It must
require explicit comment mode, a whitelist, thread ownership, healthy limits,
an open 412 breaker, and an approved `BILI_DRY_RUN=false` window. The common
public-channel reply path remains isolated from this future Bilibili-specific
entry point.

No Bilibili adapter, integration, video skill, credential, log, local `.env`,
or test logic changed during this handoff review.

### Handoff acceptance

The expected future directories and test placeholders are absent. Existing
legacy compatibility entries and current read-only Bilibili paths are present.
The three offline discovery commands passed with 142 module tests, 22 main
process tests, and 164 root tests. No protected path changed, and no real QQ,
NapCat, Bilibili, HTTP, WebSocket, credential, or LLM operation was used.

## Phase 6 release closure result record

The final offline gate completed successfully. `tools/verify_offline.py` passed
the offline unittest suite with 164 tests. Its incremental ruff and mypy step
reported no changed Python files because this phase changed documentation only.
The preceding Phase 3 production and compatibility files already passed the
incremental ruff and mypy gate.

The read-only review confirmed that identity links remain opt-in and repository
isolated, public-channel owner memory remains blocked, the v4 to v5 migration
keeps its backup and rollback path, and no future QQ/NapCat or Bilibili public
interaction placeholder was created. The protected path scan remained empty.

`AGENTS.md` now records the stable core protocol contracts and the split core
module map. `docs/UPDATELOG.md` now contains the v0.5.6 release entry. The
completed v0.5.6 plan is archived under `docs/archive/` and the active v0.5.7
plan now points to that archived prerequisite.
