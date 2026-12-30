# v0.7.0 至 v0.7.3 说明与 Agent 分工

> 本文件负责说明版本关系、职责边界和交付格式。版本排期、schema 归属和最终范围仍以 [`ROADMAP.md`](ROADMAP.md) 为唯一真相源。它不授权提前修改生产代码，也不替代各版本施工计划。

## 1. 分工

| 角色 | 负责版本 | 主要交付 |
| --- | --- | --- |
| 主 Agent | v0.7.0 Soma | Phase 0 观察门禁、`shadow` 清理、`legacy` 清理、并发补测、迁移演练、离线汇总、契约同步和发布留证 |
| Agent A | v0.7.1 长跑与预算 | schema v9、Token 预算、重启连续性、只读 `doctor`、B 站 429 分类和路径收口 |
| Agent B | v0.7.2 模型故障切换 | Provider 组合层、能力矩阵、切换策略、结构化输出失败降级和可观测性边界 |
| Agent C | v0.7.3 上下文减法与活体记忆 | 候选生产、召回强化、`needs_approval` 有界队列、跨来源去重和 `ExpressionPlanner` 收口 |

三份后续版本计划已经完成准备。生产施工仍按依赖顺序推进，不能因为准备工作并行而跳过版本门禁。

## 2. 依赖和施工顺序

1. v0.7.0 先完成。当前 Phase 0 仍未通过，账号相关观察和自然运行窗口没有完成前，不开始删除动作。
2. v0.7.1 依赖 v0.7.0 收口，尤其依赖最终的运行态、离线验收和回滚约定。
3. v0.7.2 与 v0.7.3 都依赖 v0.7.1 的审查结果。两者可以在独立 worktree 中并行施工，但不能同时改动同一个文件。
4. 默认合并顺序是 v0.7.2 先收口 Provider 公共协议，再合并 v0.7.3 对上下文和记忆管线的改动。若文件审计证明没有交集，可以由主 Agent 明确批准并行合并。

## 3. 共同硬边界

- 先读根目录 `AGENTS.md`、`docs/ROADMAP.md`、当前活跃施工计划，再提交目标、边界、文件清单、禁止触碰范围和验收命令。
- 不修改用户 `.env`、生产数据库、`instances/`、`personas/`、`runtime/`、`logs/`、`prompts/`、`docs/UPDATELOG.md` 或 `docs/archive/`。
- 不把未来版本功能倒灌到 v0.7.0。账号恢复前只做离线、临时目录和脱敏证据准备。
- 所有新增测试必须能由 `python -m unittest discover -s tests -v` 发现，且不访问真实网络、LLM、WebSocket 或生产数据库。
- SQLite 迁移和备份使用 `sqlite3.Connection.backup()`。测试结束后清理临时目录，并恢复只读快照文件的写权限。
- 任何协议变化、跨文件施工、状态机变化或并发变化都要先停在当前阶段，报告影响和回滚方式。

## 4. 文件 ownership

### 主 Agent 的 v0.7.0

主 Agent 负责 `docs/v0.7.0_soma_cleanup_plan.md` 规定的 Phase 0–5。v0.7.0 施工期间，其他 Agent 只提交设计和审计结果，不改动 v0.7.0 正在施工的文件。

### Agent A 的 v0.7.1

优先范围是新建或明确归属的预算、doctor、重启连续性和 B 站错误分类模块及其测试。不得顺手改 Provider、活体记忆或 v0.7.0 的清理文件。

### Agent B 的 v0.7.2

优先范围是 `core/llm_providers/`、Provider 兼容门面、能力矩阵、错误报告和对应测试。不得把预算计数、记忆候选或发布门禁改造混入本版本。

### Agent C 的 v0.7.3

优先范围是活体记忆生产路径、候选维护、上下文去重、长度规划和对应测试。不得改迁移脚本、B 站公开发布路径、Provider 组合层或 v0.8 主人审批命令。

## 5. 统一交付格式

每个 Agent 交付时都要返回以下内容

1. 改动文件和每个文件的职责
2. 删除前与删除后的引用审计结果
3. 协议、配置和持久化影响
4. 定向测试、全量测试、Ruff 和改动文件 Mypy 结果
5. `git diff --name-only` 和未执行项
6. 已知限制、风险、回滚方式和下一阶段依赖

主 Agent 负责把三个版本的结果合并到总路线图和发布证据中。任何 Agent 都不能自行更新版本号、提交或推送。

## 6. 保留的计划书

- [v0.7.0 Soma 清理与发布门禁](v0.7.0_soma_cleanup_plan.md)
- [v0.7.1 长跑与预算](v0.7.1_long_run_budget_plan.md)
- [v0.7.2 Provider 故障切换](v0.7.2_provider_failover_plan.md)
- [v0.7.3 上下文减法与活体记忆](v0.7.3_context_reduction_memory_plan.md)

## 7. 交叉对比结论

### 7.1 计划书层级

`docs/` 根目录保留四份可施工计划和本说明文档。四份计划都包含 Phase、允许修改文件、禁止触碰范围、协议和验收门禁，实施时以对应版本计划为准。

- `docs/future/` 下本轮生成的同主题准备稿和 Agent 提示词不作为施工依据，已从本组版本材料中移除。

### 7.2 与路线图和硬契约的对齐

| 项目 | 交叉结果 |
| --- | --- |
| 版本顺序 | 与 `docs/ROADMAP.md` 一致，v0.7.0 → v0.7.1 → v0.7.2 / v0.7.3 |
| schema | v0.7.1 进入 v9，v0.7.2 和 v0.7.3 沿用 v9，不再新增 schema |
| v0.7.2 边界 | 只改 Provider 中性协议、组合层、门面和可观测性，不接入预算或活体记忆 |
| v0.7.3 边界 | 只改私域记忆生产、候选维护、上下文去重和 ExpressionPlan，不改 Provider、迁移和公域发评 |
| 失败语义 | 三份计划都保留后台失败静默降级和业务状态不脏写 |
| 隐私边界 | 三份计划都保留 `PrivacyMembrane`、`PUBLIC_READONLY` 和发布门禁，不通过新模块绕过隔离 |
| 计划状态 | v0.7.0 Phase 0 仍未通过，三份后续计划当前只能停在审计、设计和离线夹具阶段 |

交叉审计发现准备稿曾把 v0.7.3 写成 schema v8。该表述已统一修正为沿用 v0.7.1 的 schema v9，v0.7.3 不新增迁移。

### 7.3 已确认的文件交集和施工顺序

| 交集 | 具体文件 | 处理方式 |
| --- | --- | --- |
| v0.7.1 ↔ v0.7.2 | `src/core/llm.py`、`src/core/config.py`、`src/core/config_values.py` | v0.7.1 先完成预算接线，再由 v0.7.2 做 Provider 组合层接线 |
| v0.7.1 ↔ v0.7.3 | `src/core/learning_scheduler.py` | v0.7.1 先完成运行态持久化，再由 v0.7.3 接入召回和巩固反馈 |
| v0.7.2 ↔ v0.7.3 | `src/core/llm.py`、`src/core/llm_context.py` | 默认先合并 v0.7.2，完成中性 Provider 协议后再合并 v0.7.3 的 ExpressionPlan 接线 |
| v0.7.0 ↔ 后续版本 | `tools/verify_offline.py` | v0.7.0 先完成最终汇总行。后续版本只能在自己的收尾 Phase 接入新增测试，不能并行改写同一段逻辑 |

因此，v0.7.2 和 v0.7.3 只能并行做设计、审计和互不重叠的离线夹具。生产施工即使使用独立 worktree，也必须遵守 v0.7.2 先于 v0.7.3 的合并顺序。

### 7.4 已定事项

1. v0.7.1 schema v9 固定使用 `token_budget_daily`、`token_budget_claims` 和 `scheduler_runtime_state` 三张新增表。预算表记录预算水位和 claim，调度表只记录无敏感信息的墙钟运行态。三张表的索引、幂等迁移和备份恢复遵循 v0.7.1 施工计划。
2. 预算仓储不可用或 claim 状态无法确认时统一 `budget_unavailable`，所有 Provider 调用 fail-closed，不为主人私聊设置绕过路径。
3. `tools/doctor.py` 是独立只读 CLI。默认离线，只读打开 SQLite。`--live` 只允许显式网络读取，QQ 探针发送必须同时提供 `--probe-send`、目标和 `--confirm-send`。它不被 `src/` 反向导入，也不改造 `tools/muai_*` 或 `alpha_panel/`。
4. v0.7.2 的核心稳定能力名使用 `web_search`。路线图中的 `google_search` 只在 Gemini Provider 内作为上游工具名。`prefix_cache` 只表达请求结构和能力声明，不承诺上游命中率。
5. v0.7.3 固定 `MAX_NEEDS_APPROVAL_CANDIDATES=20`、`NEEDS_APPROVAL_TTL_SECONDS=604800` 和动态尾部 2048 字符上限。这些是代码常量，不新增配置键。v0.7.3 至 v0.7.5 不自动晋升候选。
6. `ExpressionPlan` 只携带纯值和裁剪结果。固定 `system_instruction` 继续由现有提示词装配路径维护，Provider 对象、数据库连接、消息正文和凭据不得进入计划对象或 `inspect-prompt` 报告。

### 7.5 当前门禁

v0.7.0 已于 2026-12-30 收口归档（见 `docs/archive/v0.7.0_soma_cleanup_plan.md` 与 `docs/release/v0.7.0_release_report.md`）。后续进入 v0.7.1–v0.7.3 前以最新 `docs/ROADMAP.md` 与维护者排期指令为准。

## 8. 目录结构

本组待施工材料现统一位于 `docs/updatePlans/`（v0.7.0 已归档至 `docs/archive/`）：

```text
docs/
├── archive/
│   └── v0.7.0_soma_cleanup_plan.md
├── release/
│   └── v0.7.0_release_report.md
└── updatePlans/
    ├── v0.7.1_long_run_budget_plan.md
    ├── v0.7.2_provider_failover_plan.md
    ├── v0.7.3_context_reduction_memory_plan.md
    └── V0_7_0_TO_V0_7_3_AGENT_COORDINATION.md
```
