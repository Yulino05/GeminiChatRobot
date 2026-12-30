# AGENTS.md — MUAI 开发导航与硬红线

> 所有参与本仓库开发/审查的 Agent 在动手前必须通读本文档。细节清单与历史脉络不在本文堆砌，统一查对应真相源。

## 1. 工作入口与唯一真相源

- **Python 项目根目录**：`ChatRobot/`（命令与检索默认在此执行）。
- **首轮检索跳过**：`logs/`、`instances/`、`knowledge/`、`runtime/`、`stickers/`、`personas/`（运行数据与静态资源，非代码入口）。
- **四层架构骨架**：
  - `src/core/`：核心大脑、状态机、记忆与隐私膜、风控仿真内核、模型网关、公共协议（`core/protocol.py`）。
  - `src/integrations/`：第三方平台纯协议层（OneBot v11 / NapCat / B 站）。
  - `src/adapters/`：平台适配胶水层（`common/` 通用外设、`qq/`、`bilibili/`）。
  - `src/skills/` & `src/actions/`：跨平台技能与 Function Calling 动作。
  - `tools/`：独立常驻运维（Supervisor / IPC / CLI / MCP / `alpha_panel`）与离线开发工具。
- **唯一真相源**：
  - 当前模块、主线程关系与功能全景：`docs/ARCHITECTURE_AND_FEATURES.md`
  - 版本排期与 schema 归属：`docs/ROADMAP.md`（待施工计划与支线见 `docs/updatePlans/`）
  - 配置键与默认值：`ChatRobot/.env.example` 与 `src/core/config.py`
  - 数据库结构：`docs/DATABASE_SCHEMA.md`

## 2. 五条不可逾越的硬红线

1. **隐私与公域隔离**：公开渠道（`is_public_channel=True`）必须经 `PrivacyMembrane` 执行私域表零查询、零注入，并跳过斜杠指令、动作工具与拆泡；`relation_state` 物理禁止公域写入；`identity_links` 默认关闭且严禁自动推断；已入 `memory_tombstones` 的内容永不复活。
2. **安全与数据底线**：严禁将真实 QQ 号、群号、B 站 UID、API Key、Cookie 写入源码、测试或公开文档；SQLite 迁移与备份必须使用 `sqlite3.Connection.backup()`；已封存的 `instances/<id>/id_snapshot.md` 为只读快照，严禁直接改写（修订人设后走 `tools/reseal_persona.py`）。
3. **风控、防重发与零脏写**：B 站实弹发评仅限专用适配器，且必须同时满足人工审批、核心 `reduce_risk_state` + `scope_runtime_state` 决策与缺失仓库 fail-closed；实弹发评与主动分享均走 `outbound_intents` 防崩溃重发；后台 LLM 调用失败静默降级、严禁脏写业务状态；遥测与账本默认关闭且脱敏。
4. **前缀缓存与状态机边界**：主对话严格动静分离，`system_instruction` 固定前缀严禁混入当前时间、实时水位或动态事件；全局水位由 `StateEngine` 唯一管理，后台仅做窄字段原子更新，严禁整行覆写。
5. **架构单向依赖与外围隔离**：`core/` 严禁 import `adapters/` 或 `integrations/`；`integrations/` 严禁 import `core/`；`src/` 严禁 import `tools/`；新适配器必须在 `__init__` 末尾立即 `brain.register_adapter(self)`；`tools/muai_*`、`alpha_panel` 及未来 `Desktop/` 仅限 `127.0.0.1` 回环鉴权通信、严禁直连业务 SQLite，关闭面板不得停止后台进程。

> 注：统一命名空间 ID、平台字段隔离、`media_cache` 键契约、不硬编码模型名、模板禁词/`//` 注释/无手写 JSON 等细则已由自动化测试守卫兜底，以 `verify_offline.py` 结果为准。

## 3. 测试、文档与变更门禁

- **离线验收命令**（`ChatRobot/` 目录下，100% 离线，零真实网络/LLM/生产库）：
  - 定向与全量单测：`python -m unittest discover -s tests -v`（新增测试必须可被 `unittest` 发现）。
  - 统一离线门禁：`python tools/verify_offline.py`。
  - 增量静态检查：`python -m ruff check <changed.py>`、`python -m mypy --explicit-package-bases --follow-imports=skip <changed.py>`（工具未安装须明示，不得当作通过）。
- **防文档碎片化**：归档施工书与发布留证坚持**一版本一文件**（`docs/archive/vX.Y.Z_*.md`、`docs/release/vX.Y.Z/release_report.md`），不随手散落过程碎文件。
- **变更与提交门禁**：
  - 允许在每个小阶段验收通过后执行本地 `git commit`；**严禁**在未获明确指令前执行 `git push`。
  - 未获明确指令不修改 `docs/UPDATELOG.md` 版本号、不改写本地 `ChatRobot/.env`、不触碰生产实例数据库。

## 4. 协作节奏、多 Agent 并行与自主权

- **何时先对齐再动手**：仅在改动涉及核心状态机、风控、并发、数据库 schema 迁移或存在多种方案分歧时，先列目标、边界、文件清单与验收用例再落盘；常规明确指令直接高效落地。
- **分支决策必须向上汇报**：执行过程中凡遇关键分支决策（多方案权衡、需求歧义、边界取舍、契约冲突）或真实凭证/生产库风险，必须停下向上汇报选项与利弊，由维护者拍板，严禁擅自决定。
- **多 Agent 并行与跨模型编审分离**：
  - **跨模型编审分离**：中大型施工采用 **Gemini 与 GPT 分工交叉承担「编写」与「独立审查」**（写审异模型，避免同源盲区）；审查方仅做只读审计与证据核验，不直接混改编写方源码。
  - **写域互斥与热点串行**：并行施工前必须划清各自 `write_scopes`，严禁越界改写；`migrations.py`、`brain.py`、`config.py`、`.env.example`、`ROADMAP.md`、`UPDATELOG.md` 等共享枢纽文件禁止并行写入，须串行收口。
  - **证据交付与统一验收**：各 Agent 交付须附改动清单与定向测试结果，合入后统一通过 `python tools/verify_offline.py` 再做本地提交。
- **收敛与止损**：只锁定跨模块契约与验收结果，明确边界内的局部实现由 Agent 自主收敛，不为假想需求写空壳抽象。
