# AGENTS_PLAN_STANDARD.md — 版本计划书撰写标准

> 凡为本仓库起草中大型版本或新特性施工计划书，统一遵循本标准，确保计划书与根目录 `AGENTS.md` 完全一致、可直接交付执行 Agent 落地且便于独立审查。

## 1. 适用范围与轻重分级

- **轻量变更**（常规明确指令，不涉及核心状态机、风控、并发、数据库 schema 迁移或方案分歧）：无需建计划书文件，直接执行并跑对应验收。
- **正式计划书**（涉及跨层联动、核心状态机/风控/并发改造、schema 迁移、新增配置项或新子系统）：必须按本标准起草，完工后按一版本一文件归档。
- **默认检索排除**：起草与检索默认跳过 `logs/`、`instances/`、`knowledge/`、`runtime/`、`stickers/`、`personas/`；严禁把生产数据库、本地 `.env` 与只读 `id_snapshot.md` 纳入改动范围。

## 2. 文档存放与命名规范

- **文件名总则**：纯 ASCII，禁用中文与连字符；`docs/` 根目录稳定文档与 `docs/guides/` 用户指南使用 `UPPER_SNAKE_CASE.md`，其余计划/归档/留证/愿景文件统一使用小写 `snake_case.md`。
- **目录归属（防碎片化）**：
  - **用户指南**：`docs/guides/<TOPIC>.md`（面向初次部署与自定义用户，如 `FIRST_TIME_DEPLOY.md`、`PERSONA_AND_PROMPTS_GUIDE.md`）
  - **待施工主线计划**：`docs/updatePlans/v<主>.<次>.<修订>_<topic>_plan.md`
  - **独立支线计划**：`docs/updatePlans/<topic>_plan.md`（不依赖主线 schema，需在 `docs/ROADMAP.md` 双向索引）
  - **完工归档（一版本一文件）**：版本验收并更新 `docs/UPDATELOG.md` 后，将计划书合并/移动至 `docs/archive/v<主>.<次>.<修订>_<topic>_plan.md`（保留一级平铺）
  - **发布留证（一版本一文件）**：统一汇总至 `docs/release/v<主>.<次>.<修订>_release_report.md`（保留一级平铺），不建子目录、不散落过程碎文件
  - **远期愿景**：`docs/futureVision/<topic>.md`（仅存远期构想，不纳入排期真相源）
- **唯一真相源**：排期与 schema 归属唯一看 `docs/ROADMAP.md`；当前模块、主线程关系与功能全景看 `docs/ARCHITECTURE_AND_FEATURES.md`；重命名或移动文档前先全仓搜索并同步更新引用。

## 3. 自主实现与硬约束边界

- 计划书只锁定**目标、跨模块契约、配置键、持久化键、兼容边界、禁止触碰区与验收结果**；局部模块拆分、内部类名、算法细节与测试夹具留给执行 Agent 自主收敛，不为假想需求写空壳抽象。
- 停顿审查点用于把控阶段边界；同阶段内的等价实现无需逐项审批。执行中凡遇分支决策（多方案权衡、需求歧义或硬契约变更），必须立即停下向上汇报各选项影响、替代方案与回滚路径，由维护者拍板。
- **多 Agent 并行与跨模型编审分离**：涉及多 Agent 协同的计划书须为每个任务显式划清 `write_scopes`（`migrations.py`、`brain.py`、`config.py`、`.env.example`、`ROADMAP.md`、`UPDATELOG.md` 等共享枢纽文件串行收口），并安排 **Gemini 与 GPT 交叉承担「编写」与「独立只读审查」**，合入后统一跑 `verify_offline.py` 验收；同工作区并行时，各 Agent 仅允许执行 `git commit --only <自己写域内的文件>`（禁止 `git add -A`），真正并行改大量代码时优先用独立分支 / `git worktree` 隔离再合并。

## 4. 必备章节结构（正式计划书）

1. **头部元信息**：目标版本号、架构归属、前置依赖与一句话定位；开头醒目注明「执行前必须通读仓库根目录 `AGENTS.md`」。
2. **设计原则与边界**：明确“做什么 / 绝不做什么”、四层解耦边界与本版本明确不触碰范围（Out of Scope）。
3. **核心模型、数据与契约**：
   - 数据结构、状态流转、持久化表/字段、幂等迁移（`schema_version`）与 `Connection.backup()` 回滚方案；
   - 若涉及 LLM / Prompt：写明模型配置键、推理档位、原生 Structured Outputs Schema、固定前缀缓存零影响与失败零脏写策略；
   - 若涉及新增 CLI / 评测工具：明确输入/输出格式、退出码与脱敏校验。
4. **配置项与热重载**：表格列出所有新增 `.env` 键（`变量名 | 默认值 | 取值范围 | 热重载 | 说明`），高风险或外部写功能默认 `false` 或演练模式 `true`，同步维护 `ChatRobot/.env.example`。
5. **分步施工清单（Phase 拆解）**：
   - 每 Phase 写明：**允许修改文件**、**禁止触碰范围**、**核心动作**、**本步验收标准**、**停顿审查点**；
   - 清理旧符号/配置前必须以当前代码实测审计为准，不得凭印象列删除清单；
   - **提交门禁**：每个小阶段验收通过后**允许执行本地 `git commit`**；**严禁未经明确指令执行 `git push`**。
6. **测试与发布收尾**：
   - 全部单测 100% 离线（`unittest` + `tempfile.TemporaryDirectory` + Mock 外部 I/O），至少包含 1 条真实临时 SQLite 跨模块串联用例；
   - **防测试膨胀纪律**：新增测试优先复用 `tests/support/`（如 `make_test_env` / `StubChannelAdapter`）减少样板复制；按**模块职责**命名（禁止再建 `test_v07x_*` / `test_phaseX_*` 杂物箱）；单测试方法保持精简单一职责；退役旧功能时同步清理僵尸测试；
   - 阶段验收执行 `python tools/verify_offline.py` 及改动文件增量 `ruff` / `mypy`；版本封板与获批 `git push` 前，统一执行 `python tools/verify_offline.py --base origin/main` 对齐远端 CI 检查范围；
   - 收尾核对 `git diff --name-only`（未触及 `.env`、生产库与 `id_snapshot.md`）→ 写入 `docs/release/<ver>_release_report.md` → 归档计划书至 `docs/archive/` → 获明确指令后更新 `docs/UPDATELOG.md`；
   - **随版本同步维护的文档清单（按变更触发，避免文档滞后）**：
     - `ChatRobot/.env.example`：新增/修改/删除配置键时同步（保持多级模块分类与安全默认值）；
     - `docs/DATABASE_SCHEMA.md`：发生 schema 迁移或表/列变更时同步；
     - `docs/ARCHITECTURE_AND_FEATURES.md`：模块增删、主线程/并发模型或主要功能变化时同步；
     - `README.md`、`ChatRobot/README.md` & `docs/guides/`：启动方式、初次部署步骤、目录骨架、核心特性、指令列表或基线指标变化时同步；
     - `docs/ROADMAP.md`：版本收口后更新状态标记与后续排期衔接；
     - `AGENTS.md`：仅在硬红线、四层骨架或开发门禁变化时同步。

## 5. 撰写自检清单

- [ ] 开头是否注明「执行前先通读 `AGENTS.md`」，且完全遵守 5 条硬红线？
- [ ] 文件是否放在 `docs/updatePlans/`，并在 `docs/ROADMAP.md` 中对齐了版本与 schema 归属？
- [ ] 是否避免向高热点文件（`brain.py`、`trigger_policy.py`、`reply_pipeline.py`）堆砌逻辑，优先抽离独立纯本地模块？
- [ ] 每个 Phase 是否明确了修改范围、禁止触碰区、离线验收标准与停顿审查点？
- [ ] 收尾阶段是否已按触发条件纳入 `.env.example`、`DATABASE_SCHEMA.md`、`ARCHITECTURE_AND_FEATURES.md`、`README.md` 与 `ROADMAP.md` 的文档同步维护？
- [ ] 文档中是否零敏感信息（无真实 QQ、群号、UID、API Key、Cookie）？
