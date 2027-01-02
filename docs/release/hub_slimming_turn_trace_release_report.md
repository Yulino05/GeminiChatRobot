# 工程轨「中枢瘦身与单轮决策追踪（Hub Slimming & Turn Trace）」发布留证与合并验收报告（草案）

> - **状态**：🧪 **待维护者批准合并与指定版本号**（P0–P9 离线开发、双端模块瘦身、行数/AST 防回潮棘轮、单轮决策追踪闭环、架构/README 文档同步与双端全量离线门禁均已完成；`docs/UPDATELOG.md`、`docs/ROADMAP.md` 与 `docs/updatePlans/hub_slimming_turn_trace_plan.md` 按规范保留待签收态，待维护者指定版本号并批准合并后，再将本报告重命名为 `docs/release/vX.Y.Z_release_report.md` 并执行归档与合并收口）
> - **分支与基线**：独立 worktree `.worktrees/hub-slimming`（分支 `refactor/hub-slimming`）｜当前主干基线 `main@c1fed4b`（远端 `origin/main@0324ef6`，`merge-base main HEAD == c1fed4b`，已线性位于最新 `main` 之上，无未吸收热修）｜主库 `memory.db` 严格维持 **`schema_version = 10` 零迁移**｜新增 2 项单轮决策追踪热重载配置键（默认关闭）｜起草日期：2027-01-02
> - **零敏感信息核验**：本报告仅包含仓库相对路径、提交 SHA、模块符号、脱敏摘要与离线实测统计，不含任何真实 QQ 号、群号、B 站 UID、API Key、Cookie、宿主绝对路径或生产实例运行数据。

---

## 1. 执行摘要与核心交付（P0 – P9）

在严格遵守 `fixed_system_prefix` 字节级零漂移、`schema_version = 10` 零迁移、四层单向依赖架构、现有配置与持久化语义等价不变、群聊/公域物理隔离以及观察期 `main` 零干扰的前提下，本支线完成全部既定阶段交付：

1. **P0 — Python / Desktop 双端行数与 AST 防回潮棘轮（`acdfc3d`）**：
   - 新建 `ChatRobot/tests/modules/test_module_size_budget.py`，锁定所有 Python/TS/Rust 超 800 行遗留文件上限（只降不升）、新增代码文件 `<= 800` 行及 Python 新增函数 `<= 150` 行预算。
2. **P1 — `core/brain.py` 抽离桌面服务与活体记忆审批唯一路径（`9717df1`）**：
   - 抽离 `core/desktop_service.py`（`DesktopBridgeService`，窄依赖实现 `DesktopBridgePorts`，零 `core.brain` 耦合）与 `core/memory/approval_service.py`（`MemoryApprovalService`，作为主人私聊 `/记忆` 指令与 Desktop 审批共用唯一写入路径）。
   - 退役 17 个旧 `RuntimeContext` 兼容代理属性并同步迁移测试，`brain.py` 行数显著收敛。
3. **P2 — `core/config.py` 声明式表驱动重构（`7552727`）**：
   - 新建 `core/config_schema.py`（`EnvField` 声明表，唯一配置键/默认值/范围/热重载真相源）与黄金等价测试 `tests/modules/test_config_schema_equivalence.py`，锁定 `.env.example` 与 `config_schema.py` 键集合双向一致。
4. **P3 & P4 — `TurnScratch`、四段管线模块化、`PipelineDeps` 与组合根归位（`5a6cf10`、`a0ab109`、`60c3bb4`）**：
   - 落地每轮私有暂存 `core/pipeline/scratch.py`（`TurnScratch`），删除旧 4 组 `id()` 旁路字典及 10 个 `_track_*` / `_consume_*` 方法。
   - 按阶段拆出 `core/pipeline/{orchestrator,deps,perceive,plan,execute,delivery}.py` 与 `core/pipeline/cognition/{evolve,signals,lore_meme,dedup}.py`；原 `core/reply_pipeline.py` 收敛为 42 行重导出兼容壳并由 AST 守卫禁止 `src/` 新代码导入。
   - 将全量大脑组件装配迁入 `core/wiring.py`（`build_brain_components()`），使 `BotBrain.__init__` 收敛至 **79 行**（预算 `<= 80`）；开启 `core/pipeline/**` 与 `core/wiring.py` 零 `core.brain` / `._brain` AST 守卫。
5. **P5 — 单轮决策追踪核心侧（唯一新增功能面 · `366ba0c`）**：
   - 落地 `core/pipeline/turn_trace.py`（`TurnTrace` 白名单 DTO、`TurnTraceBuilder`、关闭时零分配单例 `NULL_TURN_TRACE_BUILDER` 与纯内存环形缓冲 `TurnTraceRecorder`）。
   - 全出口覆盖（成功 / `PASS` / 结构化失败 / 模型失败 / 门禁拒绝 / 发送失败），严格满足**零正文、零原始 ID/凭证/路径、零 LLM/SQLite/写盘副作用、异常静默、公域零私域查询**与**管线只写不读**（AST 守卫锁定仅 `core/desktop_service.py` 可读）。
   - 新增 2 项热重载配置键并同步 `ChatRobot/.env.example` 与 `config_schema.py`：`ENABLE_TURN_TRACE=false`、`TURN_TRACE_MAX_ITEMS=50`（范围 `10–200`）；`DesktopStatePort` 新增 `get_desktop_turn_traces(limit)`。
6. **P6A & P6B — `Desktop/` 双端等价瘦身、`ws_hub` 轻拆与决策追踪可视化（`539a6ea`、`bd459c2`）**：
   - **Desktop 前端**：`panel_view.ts` 拆出 `ui_kit.ts` 与 `tabs/{interact,mood,memory,models,runtime,settings}_tab.ts`；`panel_controller.ts` 拆出 `panel_types.ts` 与 `actions/{memory,prefs,supervisor,trace}_actions.ts`；`pet_view.ts` 拆出 `bubble_view.ts`、`hud_controls.ts`、`pomo_pill.ts`、`pet_cues.ts`；新增独立只读 `tabs/trace_panel.ts` 挂入「⑤ 运行」页“决策追踪”子区。
   - **Desktop Rust 原生壳**：`lib.rs` 拆出 `state.rs`、`assets.rs`、`commands.rs`（23 条冻结 Tauri IPC 命令，含 `bridge_get_turn_traces`）；`window_win.rs` 拆为 `window_win/{mod,geometry,drag,stroll,win32}.rs`；`bridge_proxy.rs` 拆为 `bridge_proxy/{mod,discovery,redaction,ws,client}.rs`。
   - **Python 桌面桥接**：从 `adapters/desktop/bridge_server.py` 抽离 `adapters/desktop/ws_hub.py` 与 `adapters/desktop/http_codec.py`，扩展至 11 个 `/api/v1/*` 端点（新增 `GET /api/v1/trace/recent?limit=N`，Bearer 头鉴权且禁 query Token，关闭时返回 `{"enabled": false, "items": []}`），WS 新增仅含 4 个摘要字段（`trace_id` / `session_kind` / `send_outcome` / `total_ms`）的 `turn_traced` 事件。
7. **P7 — `living_memory_store.py` 按子仓库拆分（`d9c253f`、`5864e67`）**：
   - 拆入 `core/memory/living_memory/{models,tx,candidate_repo,deep_memory_repo,prospective_note_repo,relation_repo,tombstone_repo,repository}.py`，5 个子仓库共享 `LivingMemoryTxContext` 事务上下文，级联撤回由门面协调；原 `core/memory/living_memory_store.py` 收敛为 66 行重导出兼容壳并由 AST 守卫锁定 `src/` 禁导。
8. **P8 — `core/llm.py` 领域任务外移与改名 `ModelGateway`（`863f401`、`c6f2894`）**：
   - 将对话（请求组装/工具循环/结果解析三段）、总结、画像与主人记忆抽取、识图、联网搜索、结构化输出与向量化外移至 `core/llm_tasks/{protocol,chat,structured,summary,extraction,vision,web_search,embedding}.py`。
   - `GeminiLLM` 正式更名为 `ModelGateway`（`core/llm.py` 保留 `GeminiLLM = ModelGateway` 过渡别名至 `v0.9.0`，AST 守卫禁止 `src/` 引用旧名）；同期增强 `tools/verify_offline.py` 支持 `--lint-only` / `--skip-tests`。
9. **P8B — `content_assets.py` 与 `learning_scheduler.py` 按域拆分（`abdf6d4`）**：
   - `core/content_assets.py` 按域拆入 `core/assets/{lore,stickers,sticker_ocr,catchphrases,memes,foods}.py`，原文件收敛为 47 行重导出兼容壳并纳入 AST `src/` 禁导守卫。
   - `core/learning_scheduler.py` 将具体后台执行器拆入 `core/scheduler/{learning_tasks,video_learning,bili_browse,perception_maintenance}.py`（零 `core.brain` 耦合），自身收敛至 577 行聚焦节拍编排、2 态 Readiness Gate 与休眠追赶。
10. **P9 — 合并前文档收口与全量门禁复验（本轮提交）**：
    - 核验分支已线性基于 `main@c1fed4b`（无需变基冲突处理）；同步更新 `docs/ARCHITECTURE_AND_FEATURES.md`、`README.md` 与 `ChatRobot/README.md` 目录骨架（含 `core/assets/*`、`core/scheduler/*` 与三大重导出兼容壳说明）；完成本单文件发布留证草案与全量双端离线验收。

---

## 2. 枢纽瘦身量化前后对照（`main@c1fed4b` → `refactor/hub-slimming`）

| 模块 / 枢纽文件 | 瘦身前（行） | 瘦身后（行） | 计划目标 / 棘轮上限 | 拆分去向 / 兼容处置 |
| :--- | ---: | ---: | :---: | :--- |
| `ChatRobot/src/core/brain.py` | 2,007 | **856** | `<= 900`（`__init__` **79** `<= 80`） | 抽离 `desktop_service.py`、`approval_service.py`、`wiring.py` |
| `ChatRobot/src/core/reply_pipeline.py` | 2,349 | **42** | 兼容壳（`orchestrator.py` **454** `<= 700`） | 拆入 `core/pipeline/*`（14 文件）；原文件留兼容壳且 `src/` 禁导 |
| `ChatRobot/src/core/config.py` | 1,852 | **824** | `<= 1,100`（棘轮 `825`） | 表驱动拆入 `core/config_schema.py`（682 行） |
| `ChatRobot/src/core/memory/living_memory_store.py` | 2,001 | **66** | 兼容壳（门面 `repository.py` **494**） | 拆入 `core/memory/living_memory/*`（9 文件）；原文件留兼容壳且 `src/` 禁导 |
| `ChatRobot/src/core/llm.py` | 1,722 | **986** | `<= 1,000`（棘轮 `986`） | 改名 `ModelGateway`，领域任务拆入 `core/llm_tasks/*`（9 文件） |
| `ChatRobot/src/core/content_assets.py` | 1,376 | **47** | 兼容壳 | 拆入 `core/assets/*`（7 文件）；原文件留兼容壳且 `src/` 禁导 |
| `ChatRobot/src/core/learning_scheduler.py` | 1,111 | **577** | `<= 600` | 执行器拆入 `core/scheduler/*`（5 文件，零 `core.brain` 耦合） |
| `ChatRobot/src/adapters/desktop/bridge_server.py` | 1,167 | **630** | `<= 700` | 抽离 `ws_hub.py`（416 行）与 `http_codec.py`（303 行） |
| `Desktop/src/windows/panel/panel_view.ts` | 2,410 | **439** | `<= 450` | 拆入 `ui_kit.ts` + `tabs/*`（7 文件，含只读 `trace_panel.ts`） |
| `Desktop/src/windows/panel/panel_controller.ts` | 1,254 | **425** | `<= 450` | 拆入 `panel_types.ts` + `actions/*`（4 文件） |
| `Desktop/src/windows/pet/pet_view.ts` | 1,625 | **645** | `<= 650` | 拆入 `bubble_view.ts`、`hud_controls.ts`、`pomo_pill.ts`、`pet_cues.ts` |
| `Desktop/src-tauri/src/lib.rs` | 1,728 | **327** | `<= 400` | 拆入 `state.rs`、`assets.rs`、`commands.rs`（23 条 IPC） |
| `Desktop/src-tauri/src/window_win.rs` | 1,706 | *拆为目录* | 单文件 `<= 800` | 拆入 `window_win/{mod,geometry,drag,stroll,win32}.rs`（5 文件，最大 599 行） |
| `Desktop/src-tauri/src/bridge_proxy.rs` | 1,736 | *拆为目录* | 单文件 `<= 800` | 拆入 `bridge_proxy/{mod,discovery,redaction,ws,client}.rs`（5 文件，最大 726 行） |

---

## 3. 分支提交链（`main@c1fed4b .. refactor/hub-slimming`）

> 全程仅在独立 worktree `.worktrees/hub-slimming` 执行本地 `git commit`，**未修改 `main`，未执行 `git push`**。

| 阶段 | 提交 SHA | 提交摘要 |
| :---: | :---: | :--- |
| P0 | `acdfc3d` | `chore(refactor): P0 add Python and Desktop module size ratchets and update slimming plan` |
| P1 | `9717df1` | `refactor(core): P1 extract DesktopBridgeService and MemoryApprovalService from brain` |
| P2 | `7552727` | `refactor(core): P2 replace Settings.reload_if_changed with declarative config_schema` |
| P3 | `5a6cf10` | `refactor(pipeline): P3 replace id() side-channel dicts with TurnScratch` |
| P4 | `a0ab109` | `refactor(pipeline): P4 modularize reply pipeline, PipelineDeps, and wiring composition root` |
| P4 Fix | `60c3bb4` | `fix(tests): satisfy mypy --base main on _plan_expression patch and assert BotBrain.__init__ guard` |
| Plan Sync | `7d2b2e2` | `docs(plan): expand hub slimming plan for panel_controller, ws_hub, and P8B` |
| P5 | `366ba0c` | `feat(pipeline): P5 add read-only zero-content TurnTrace recorder, config keys, and write-only guard` |
| P6A | `539a6ea` | `refactor(desktop): P6A split TS panel/pet views and Rust Tauri host modules` |
| P6B | `bd459c2` | `feat(desktop): P6B extract ws_hub, expose Turn Trace bridge/WS, and add read-only trace panel` |
| P7 | `d9c253f` | `refactor(memory): P7 split living_memory_store into sub-repositories and compat shell` |
| P7 Fix | `5864e67` | `fix(tests): narrow cand_id before promote_candidate_to_deep_memory for mypy --base main` |
| Tooling | `c6f2894` | `feat(tools): add --lint-only/--skip-tests to verify_offline and require --base main before commit` |
| P8 | `863f401` | `refactor(llm): P8 extract core/llm_tasks and rename GeminiLLM to ModelGateway` |
| P8B | `abdf6d4` | `refactor(core): P8B split content_assets into core/assets and learning_scheduler into core/scheduler` |
| P9 | *本轮提交* | `docs(refactor): P9 sync architecture/README skeletons and draft release report` |

---

## 4. 全量离线验收门禁实测留证

### 4.1 Python 核心侧（`.worktrees/hub-slimming/ChatRobot/`）

1. **统一远端对齐离线门禁**：`python tools/verify_offline.py --base origin/main`（退出码 `0`）
   - `[PASS] ruff`：`All checks passed!`
   - `[PASS] ruff format`：`117 files already formatted`
   - `[PASS] mypy`：`Success: no issues found in 117 source files`
   - `[PASS] offline unittest`：**`Ran 931 tests — OK`**（较 `v0.8.0` 基线 897 项新增 **+34 项**单测，覆盖双端行数/AST 棘轮、配置 Schema 黄金等价、Turn Trace 零内容/全出口/只写不读守卫、活体记忆子仓库、LLM 领域任务、`core/assets` 与 `core/scheduler`）
   - **`[SUMMARY] PASS=4 FAIL=0 SKIPPED=0 NOT_INSTALLED=0 RESULT=PASSED`**
2. **全仓源码类型检查**：`python -m mypy src`（退出码 `0`，**`Success: no issues found in 195 source files`**，0 错误）
3. **固定系统前缀零漂移核验**：`python tools/dev_cli.py inspect-prompt`（3 场景退出码均为 `0`）
   - 基线指纹（`v0.8.0`）：`662f619605f5819a3dddfd790d00c54e3f1cabc97903779499058b6545a600aa`
   - `group_normal`：`fixed_prefix_sha256 = 662f619605f5819a3dddfd790d00c54e3f1cabc97903779499058b6545a600aa`（**字节级零漂移**），`thinking_level = "low"`，`affect_cue_chars = 0`，`dynamic_tail_chars = 182`（`within_cap = true`），`privacy_check.ok = true`
   - `owner_dm_low_battery`：`fixed_prefix_sha256 = 662f619605f5819a3dddfd790d00c54e3f1cabc97903779499058b6545a600aa`（**字节级零漂移**），`thinking_level = "medium"`，`affect_cue_chars = 0`，`dynamic_tail_chars = 182`（`within_cap = true`），`privacy_check.ok = true`
   - `public_bili`：`fixed_prefix_sha256 = 662f619605f5819a3dddfd790d00c54e3f1cabc97903779499058b6545a600aa`（**字节级零漂移**），`thinking_level = "low"`，`affect_cue_chars = 0`，`dynamic_tail_chars = 82`（`within_cap = true`），`deep_memories = 0`，`self_knowledge_notes = 0`，`privacy_check.ok = true`
4. **5 场景全链路离线演练**：`python tools/muai_alpha_drill.py`（退出码 `0`，**5/5 场景 `PASS`**，零泄露 `PASS`）
5. **只读全仓诊断**：`python tools/doctor.py --json`（退出码 `0`，`schema_version = 1`，`mode = "offline"`，隔离 worktree 下 `pass = 6, warn = 5, fail = 0, skipped = 7`，零写入零失败）

### 4.2 独立 `Desktop/` 前端与 Rust 侧（`.worktrees/hub-slimming/Desktop/`）

> 本机工具链：`rustc 1.101.0 (4fe83d837 2026-12-22)` / `cargo 1.101.0 (6b5fa4792 2026-12-16)` + VS 2022 MSVC Build Tools（`vcvars64.bat`）。

| 检查命令 | 实测关键输出 | 退出码 |
| :--- | :--- | :---: |
| `npm.cmd --prefix Desktop run check` | `tsc --noEmit`：0 错误；`vitest run`（`v3.2.7`）：**`Test Files 11 passed (11)`，`Tests 58 passed (58)`**；`vite build`（`v6.4.6`）：54 modules transformed | `0` |
| `cargo check --manifest-path Desktop/src-tauri/Cargo.toml --offline` | 0 错误、0 警告 | `0` |
| `cargo test --manifest-path Desktop/src-tauri/Cargo.toml --offline` | 0 错误、0 警告；**`test result: ok. 34 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out`** | `0` |

### 4.3 Git 卫生与禁碰红线核验

| 核验项 | 实测结果 |
| :--- | :--- |
| **与最新 `main` 对齐** | `git merge-base main HEAD == c1fed4b == git rev-parse main`，线性零分叉、无待吸收热修 |
| **空白/格式检查** | `git diff --check main..HEAD` 与 `git diff --check` 均退出码 `0`（0 警告） |
| **全局禁止触碰清单** | `core/memory/migrations.py`、`ChatRobot/.env`、`ChatRobot/instances/**`、`docs/UPDATELOG.md`、`ChatRobot/prompts/**`、`ChatRobot/personas/**`、`adapters/bilibili/**`、`integrations/**`、`core/persona/affect_flavors.py` 相对 `main` **全部 0 改动** |
| **待签收版本文档保护** | `docs/UPDATELOG.md`、`docs/ROADMAP.md` 与 `docs/updatePlans/hub_slimming_turn_trace_plan.md` 未提前改版本号或归档；主工作区 `main` 保持干净；全程未执行 `git push` |

---

## 5. 未执行项诚实声明（不得视为已通过）

1. **Worktree 产物 Windows 真机桌面 GUI 联调**：本轮全量离线门禁已通过 Python 单测/契约测试/桥接集成测试、Vitest `panel_control_center.test.ts`（含 `trace_panel` 渲染与开关状态）及 Cargo 34 项单测；但尚未在隔离 worktree 产物上执行 `cargo build --release` 并人工开启 `ENABLE_TURN_TRACE=true` 跑一轮真实 QQ 私聊/群聊 + 桌宠「运行」页实时查看（不干扰观察期主干常驻实例）。如需在合并前抽检，可在维护者确认窗口下于 worktree 独立试跑。
2. **合并 `main` 与远端推送**：按 P9 停顿审查点与 `AGENTS.md` 门禁，尚未合并至 `main`，亦未执行 `git push`。

---

## 6. 维护者批准合并与签收后收口清单

请维护者审阅本报告、架构与 README 更新及全量离线验收结果；批准合并并**指定版本号**（如 `v0.8.0.x` 或其他指定版本）后，按序执行以下收口动作：

- [ ] 将本报告重命名为 `docs/release/<指定版本>_release_report.md` 并将顶部状态翻为 `✅ 已签收 / 已发布`；
- [ ] 更新 `docs/UPDATELOG.md` 登记该正式版本条目；
- [ ] 将 `docs/updatePlans/hub_slimming_turn_trace_plan.md` 归档迁移至 `docs/archive/<指定版本>_hub_slimming_turn_trace_plan.md`；
- [ ] 更新 `docs/ROADMAP.md` 将工程轨「中枢瘦身与单轮决策追踪」状态翻绿为 `✅`；
- [ ] 合并 `refactor/hub-slimming` 至 `main`，再次跑通 `verify_offline.py --base origin/main`，获明确批准后执行 `git push`。
