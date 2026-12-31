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

## 3. 自主实现、契约先行与写域隔离

- **契约锁定、局部自主**：计划书只锁定**目标、跨模块契约、配置键、持久化键、兼容边界、禁止触碰区与验收结果**；局部模块拆分、内部类名、算法细节与测试夹具留给执行 Agent 自主收敛，不为假想需求写空壳抽象。
- **基线与契约冻结先行**：正式开工前先记录基线提交、schema 版本与离线测试数；纯 DTO、协议、状态机与单测优先冻结，**不提前触碰共享枢纽**。
- **分支决策与跨域变更停顿**：停顿审查点用于把控阶段边界，同阶段内等价实现无需逐项审批；凡遇分支决策、需求歧义或需修改写域外契约时，必须立即停下向上汇报选项影响与回滚路径，严禁“顺手改”越界。
- **多 Agent 并行与跨模型编审分离**：每个任务必须显式登记 `write_scopes`、`forbidden_scopes`、前置依赖与验收命令；纯契约模块可并行，`migrations.py`、`brain.py`、`reply_pipeline.py`、`llm.py`、`config.py`、`.env.example`、`ROADMAP.md`、`UPDATELOG.md` 等共享枢纽必须串行收口。安排 **Gemini 与 GPT 交叉承担「编写」与「独立只读审查」**；同工作区提交仅允许 `git commit --only <自己写域内的文件>`（禁止 `git add -A`），大规模并行优先用独立分支 / `git worktree` 隔离再合并。
- **Phase 交接摘要**：每个 Phase 完工后回传简明交接摘要，列清已冻结接口、测试结果、已知限制与**下一阶段禁止重新设计的部分**，杜绝后续 Agent 推翻既有契约。

## 4. 必备章节结构（正式计划书）

1. **头部元信息与基线**：目标版本号、架构归属、前置基线（提交/schema/测试数）与一句话定位；开头醒目注明「执行前必须通读仓库根目录 `AGENTS.md`」。
2. **设计原则与边界**：明确“做什么 / 绝不做什么”、四层解耦边界与本版本明确不触碰范围（Out of Scope）。
3. **核心模型、数据与契约**：
   - 数据结构、状态流转、持久化表/字段、写入方、删除传播顺序、幂等迁移（`schema_version`）与 `Connection.backup()` 回滚方案；
   - 涉及记忆/隐私/公域时，明确查询、注入、写入与删除传播的物理门禁；
   - 若涉及 LLM / Prompt：写明模型配置键、推理档位、原生 Structured Outputs Schema、固定前缀缓存零影响与失败零脏写策略；
   - 若涉及新增 CLI / 评测工具：明确输入/输出格式、退出码与脱敏校验。
4. **配置项与热重载**：表格列出所有新增/变更/移除的 `.env` 键（`变量名 | 默认值 | 取值范围 | 热重载 | 说明`），高风险或外部写功能默认 `false` 或演练模式 `true`，同步维护 `ChatRobot/.env.example`。
5. **分步施工清单（Phase 拆解）**：
   - 每 Phase 写明：**前置依赖**、**`write_scopes`（允许修改）**、**`forbidden_scopes`（禁止触碰）**、**核心动作**、**验收标准与交接摘要**、**停顿审查点**；
   - 清理旧符号/配置前必须以当前代码实测审计为准，不得凭印象列删除清单；
   - **提交门禁**：每个小阶段验收通过后**允许执行本地 `git commit --only <本阶段写域>`**；**严禁未经明确指令执行 `git push`**。
6. **分层验收与发布收口**：
   - **防测试膨胀纪律**：全部单测 100% 离线，优先复用 `tests/support/`（如 `make_test_env` / `StubChannelAdapter`）；按**模块职责**命名（禁止再建 `test_v07x_*` / `test_phaseX_*` 杂物箱）；单测试精简单一职责；退役旧功能时同步清理僵尸测试；
   - **分层验收顺序**：① 改动模块定向单测 + 增量 `ruff` / `mypy` → ② 真实临时 SQLite 跨模块串联用例（覆盖权限、失败、幂等与零脏写）→ ③ 阶段验收 `python tools/verify_offline.py` → ④ 封板与获批 `git push` 前执行 `python tools/verify_offline.py --base origin/main`、`mypy src` 与 `git diff --check`。验收失败必须保留失败输出并修复，严禁靠跳过测试掩盖；
   - **三态一致收口**：版本严格按 **`规划中`**（位于 `updatePlans/`、`ROADMAP` 为 `📋`）→ **`待签收`**（核对未触碰 `.env`/生产库/`id_snapshot.md`，产出单文件 `docs/release/<ver>_release_report.md` 并如实记录未执行的真实外部测试）→ **`已发布`**（获维护者签收后依次更新 `docs/UPDATELOG.md`、归档计划书至 `docs/archive/`、`docs/ROADMAP.md` 翻 `✅`，获明确指令后 `git push`），避免文档间状态矛盾；
   - **随版本同步维护的文档清单（按变更触发）**：
     - `ChatRobot/.env.example`：配置键增删改时同步；
     - `docs/DATABASE_SCHEMA.md`：schema 迁移或运行时持久化目录变更时同步；
     - `docs/ARCHITECTURE_AND_FEATURES.md`：模块增删、主线程/并发模型或核心功能变化时同步；
     - `README.md`、`ChatRobot/README.md` & `docs/guides/`：启动方式、初次部署、目录骨架、核心特性或基线指标变化时同步；
     - `docs/ROADMAP.md`：版本收口后更新状态与后续衔接；
     - `AGENTS.md`：仅在硬红线、四层骨架或开发门禁变化时同步。

## 5. 撰写自检清单

- [ ] 开头是否注明「执行前先通读 `AGENTS.md`」，且完全遵守 5 条硬红线、零敏感信息？
- [ ] 是否放在 `docs/updatePlans/` 并与 `docs/ROADMAP.md` 对齐版本与 schema 归属？
- [ ] 是否先冻结基线与跨模块契约，避免向 `brain.py` / `reply_pipeline.py` / `trigger_policy.py` 堆砌逻辑？
- [ ] 每个 Phase 是否明确了前置依赖、`write_scopes`、`forbidden_scopes`、交接摘要与停顿审查点？
- [ ] 验收是否覆盖定向单测、真实临时 SQLite 串联与最终 `verify_offline.py --base origin/main`？
- [ ] 清理旧符号/配置是否基于当前源码实测审计，并计划同步清理僵尸测试？
- [ ] 收尾阶段是否按触发条件纳入相关文档同步，且遵循「规划中 → 待签收 → 已发布」三态收口？
