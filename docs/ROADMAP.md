# MUAI 主路线图（v0.6.5 基线 → v1.0.0）

> **文档定位**：v0.7.0 → v1.0.0 的**唯一真相源**。排期、版本范围、schema 归属、冻结决策、修订依据与延后/砍掉清单只在本文定义；独立支线计划与历史草案均以本文为准。R1–R5、中文 Encoder/N-gram/GBDT 方案及两个版本接缝均已在本文记录。
> **基线**：**v0.6.5（schema v8，v0.6.4 核心 + 挂机前 P0-1 / P1-1 / P1-6 补丁 + Local Alpha 本地常驻与本机控制面板外围工具层）**，2026-12-29。
> **执行规则**：每个版本施工前，按 `docs/AGENTS_PLAN_STANDARD.md` 另起 `docs/v<版本>_<topic>_plan.md`，一次只执行一个 Phase；完工后归档至 `docs/archive/`。执行前必须先通读根目录 `AGENTS.md`。
> **状态标记**：✅ 已完成（有 `docs/UPDATELOG.md` 条目与归档施工书）｜🔭 当前实机观察门禁｜📋 规划中（未施工，任何描述都不代表现状）。

---

## 一、已完成基线（✅ v0.6.1 – v0.6.5）

实现细节以 `docs/UPDATELOG.md` 与归档施工书为准，本文不再复述。

| 版本 | 主线 | schema | 归档施工书 |
| :--- | :--- | :--- | :--- |
| v0.6.1 | v0.6.0 遗留问题、有序增量迁移框架、`feed`/`thread` 会话类型、`ChannelProfile`、B 站实弹人工审批 | v5 | `docs/archive/v0.6.1_foundation_plan.md` |
| v0.6.2 | 最小 Reducer、`scope_runtime_state`、`outbound_intents`、B 站切换 `thread` 会话、确定性 provocation 下限、数据轨 D1 | v6 | `docs/archive/v0.6.2_public_risk_kernel_plan.md` |
| v0.6.3 | 快慢双尺度情绪、施密特迟滞驱动中文四档 `activity_mode`、内存 `GlobalAttentionTracker` | v7 | `docs/archive/v0.6.3_dual_scale_state_plan.md` |
| v0.6.4 | `PrivacyMembrane`、活体记忆五表、`summaries` 覆盖区间、P1 分批巩固、默认关闭遥测与 D2 热评被动采集 | v8 | `docs/archive/v0.6.4_privacy_memory_plan.md` |
| v0.6.5 | Local Alpha 独立 Supervisor、无黑框启动器与计划任务、可复用 IPC/CLI/MCP 薄客户端、「星光陪伴」本机控制面板与全链路演练（纯外围工具层，核心零侵入） | v8（不变） | `docs/archive/v0.6.5_local_alpha_supervisor_plan.md` |

### 1.1 历史漂移校准（以当前源码为准）

旧草案中的以下写法与实际实现不符，全仓以本节为准：

| 主题 | 旧草案写法 | 真实实现（v0.6.4） | 依据 |
| :--- | :--- | :--- | :--- |
| `global_state` v7 新增列 | `mood_fast`、`mood_slow`、`resource_mode`、`resource_mode_since` | 仅 `mood_fast`、`mood_slow`、`activity_mode_since`；迟滞直接驱动中文四档 `activity_mode`，不存在第二套资源枚举 | `migrations.py` v7 步骤；`persona/state.py` |
| `summaries` v8 变更 | 水位、模型、提示词、内容哈希、状态等审计列 | 仅新增 `covered_start_id` / `covered_end_id`（可空，历史行不回填），**无内容哈希列** | `migrations.py` v8 步骤 |
| 候选记忆审批状态 | `pending_review` | `needs_approval`（`memory_candidates.status ∈ {pending, needs_approval, promoted, rejected, expired}`） | `migrations.py`；`living_memory_store.py`；`sleep_consolidation.py` |
| 公域会话 ID | `bili:feed` / `bili:comment` | `{platform}:feed:{name}` / `{platform}:thread:{opaque_key}`，平台前缀 `bilibili` | `core/identifiers.py` |
| 数据轨排期 | D3–D5 排在 v0.6.3 – v0.7.0 之前 | D3–D5 不阻塞 v0.7.0，作为 v0.7.4 开训前的独立离线数据轨（见第七章） | 本文 |

### 1.2 挂机前安全/可靠性补丁护栏（✅ 已封口，后续版本不得回退）

| 编号 | 底线 | 回归测试 |
| :--- | :--- | :--- |
| P0-1 | 主动分享只有在 `adapter.send_text()` 成功返回非空外部消息 ID 后，才推进 `mark_shared`、写入 `proactive_share`、递增 `consecutive_ignored`；发送失败或异常时素材保持可重试 | `tests/main_process/test_reflection_and_lifecycle.py` |
| P1-1 | `MemoryRecallAction` 在入口按 `ActionContext.is_public_channel` 与 `derive_channel_profile()` / `PUBLIC_READONLY` 口径 fail-closed，`recall_member` / `search_memory` / `search_knowledge` 在公域零私域查询 | `tests/modules/test_memory_recall.py` |
| P1-6 | B 站所有 `BILI_DRY_RUN=false` 实弹发评路径中，若缺失 `runtime_state_repo`，发布门禁与审批发评路径统一 fail-closed 强制拒绝调用 `post_comment`（不回退临时内存状态、不跳过 `outbound_intents` 预占） | `tests/modules/test_bili_risk_kernel.py` |

---

## 二、冻结决策与延后/砍掉清单

### 2.1 冻结决策（沿用，不再重新讨论）

1. **公域会话 ID**：`{platform}:feed:{name}`、`{platform}:thread:{opaque_key}`；`opaque_key` 由适配器随机分配，不得是 `oid`/`rpid`，不含冒号；`bilibili:group:<oid>` 为只读历史格式。
2. **B 站风控退避**：保留「连续 2 次失败熔断 6 小时」，截止时间持久化于 `scope_runtime_state`。
3. **`relation_state` 边界**：只存「机器人 ↔ 某用户」确定性数值关系，本地规则更新、不调用 LLM、公域物理禁写；与 `user_profiles`（LLM 文本档案）、`user_relations`（群友间文本关系）分开。
4. **MLP 不是 Soma 的前置条件**：先用规则跑通内核，模型等数据与评测就绪再上；MLP-A 开训不以「线上遥测攒够条数」为门槛。
5. **新实现先转发、观察一个版本后再删旧实现**；安全闸门一律 fail-closed。
6. **schema 规则**：每个 schema 版本只属于一个发布版本；升级前自动 `backup()`；库版本高于代码版本拒绝启动；回滚只走「备份恢复 + 回退代码」，不提供降级脚本。

### 2.2 延后与砍掉清单（不得借合并或施工加回）

| 项目 | 处理 | 理由 |
| :--- | :--- | :--- |
| MLP-B（本地节奏调制头） | v0.7.5 受控试验，默认关闭 | 标签噪声较高，必须有界调制、规则回退和 shadow 观察 |
| `MemoryScorer`、在线有界残差 | 延后到 v1.0 之后 | 依赖 MLP 体系与长期反馈数据 |
| `context_windows` 表 | 砍掉（改 debug 日志或采样） | 写放大、无消费方 |
| `public_experience_log` | 砍掉 | 与 `self_timeline` 及 B 站线程存储重复 |
| 监听窗口与社交瞬态落盘（含 `scope_simulation_state`） | 砍掉 | 现有契约规定监听状态不落盘 |
| `summaries` 模型/提示词/状态审计列 | 砍掉（只保留覆盖区间两列；内容哈希仅在 v0.8.0 评估） | 自动滚动摘要不存在 |
| 正交四区域、15 个事件枚举 | 收缩为 Reducer 最小集合 | 监听与安全区域已有实现 |
| 微信/抖音空壳适配器、`semi_open_*`、Adapter 模板预留 | 等对应平台单独立项 | 不为假想平台写空壳 |
| Web 看板 | 改为可选（只绑回环地址并强制鉴权） | 避免公网暴露 |

---

## 三、版本总览

```mermaid
flowchart LR
  B0["v0.6.5 基线 schema v8"] --> OBS["实机观察门禁"]
  OBS --> E["v0.7.0 Soma 发布门禁"]
  E --> F["v0.7.1 长跑与预算 schema v9"]
  F --> G["v0.7.2 模型故障切换"]
  F --> H["v0.7.3 活体记忆闭环 + 上下文减法"]
  H --> I["v0.7.4 MLP-A + 中文 Encoder"]
  I --> M["v0.7.5 MLP-B 节奏试验"]
  DT["数据轨 D3-D5 离线并行"] -.开训前置.-> I
  D6["数据轨 D6"] -.训练前置.-> M
  G --> J["v0.8.0 主人治理与防注入"]
  H --> J
  M --> J
  J --> K["v0.9.0 自托管与契约冻结"]
  K --> L["v1.0.0 发布判定"]
```

| 版本 | 状态 | 主线 | schema |
| :--- | :--- | :--- | :--- |
| v0.6.5 → v0.7.0 | ✅ | 受控真机观察与留证（`docs/release/v0.7.0/observation_gate.md`；B 站实弹观察例外项登记于 `bili_observation_exception.md`） | v8（不变） |
| v0.7.0 | ✅ | Soma（灵枢）：已退役 `shadow`/`legacy` 过渡分支与对应配置键，完成并发补测、迁移演练、回归门禁与离线留证（归档施工书 `docs/archive/v0.7.0_soma_cleanup_plan.md`） | v8（不变） |
| v0.7.1 | 📋 | 重启连续性收尾、独立 Token 预算、`doctor`、B 站 429 分类 | **v9** |
| v0.7.2 | 📋 | Provider 组合层与能力矩阵 | 不变 |
| v0.7.3 | 📋 | 活体记忆生产闭环、needs_approval 有界候选、跨来源上下文去重、情绪与篇幅联动 | 不变 |
| v0.7.4 | 📋 | MLP-A 训练、影子运行与转正、可选中文 Encoder、Linear + 字符 N-gram 降级层 | 不变 |
| v0.7.5 | 📋 | 本地 MLP-B 节奏调制试验、D6 反馈评测、LightGBM 离线对照 | 不变 |
| v0.8.0 | 📋 | 主人看板、删除传播、防注入与能力门禁、自动联网搜索、回归指标 | 视需要 **v10** |
| v0.9.0 | 📋 | Docker/Linux 部署、代码与数据分离、备份恢复回滚、核心契约冻结 | 不变（冻结） |
| v1.0.0 | 📋 | 只做验证的发布判定 | 不变 |

数据轨 D3–D5 与 v0.7.1 – v0.7.3 并行，D6 与 v0.7.1–v0.7.5 并行，只新增离线工具和脱敏遥测字段，不改既有 schema。独立支线（第十一章）不依赖新 schema，但必须遵守本文登记的依赖窗口。

---

## 四、✅ 实机观察门禁（v0.6.5 → v0.7.0，已留证）

v0.7.0 删除过渡分支前的观察门禁记录已归档至 `docs/release/v0.7.0/observation_gate.md`（B 站实弹观察例外项见 `docs/release/v0.7.0/bili_observation_exception.md`）。本门禁**不以 MLP 遥测条数为门槛**。

| 观察项 | 最终核验与处置 | 结果 |
| :--- | :--- | :--- |
| 风控内核单轨化 | 核心 `reduce_risk_state` + `scope_runtime_state` 成为唯一共享风控决策源；离线闭环与 412 跨重启熔断全部通过，真实 B 站账号实弹观察受条件限制以书面例外登记于 `bili_observation_exception.md` | ✅（含书面例外） |
| 双尺度状态内核 | 完整昼夜、`sleep_consolidation` 巩固与 `activity_mode` 迟滞零抖动验证通过，`dual_scale` 成为唯一状态内核 | ✅ |
| 挂机前补丁 | P0-1 / P1-1 / P1-6（含非 dry-run 缺仓库统一 fail-closed）无回退（见 1.2） | ✅ |

---

## 五、✅ v0.7.0　Soma（灵枢）发布门禁（已完成清理与留证）

**只清理和验证，不加新功能。** 归档施工书见 `docs/archive/v0.7.0_soma_cleanup_plan.md`，发布证据见 `docs/release/v0.7.0/`。

### 5.1 精准清理结果

| 文件 | 已清理内容 | 保留与最终语义 |
| :--- | :--- | :--- |
| `ChatRobot/src/adapters/bilibili/adapter.py` | 退役 `shadow` 平行比对、影子计数及旧 `CircuitBreaker`/`RateLimiter` 共享维度判定路径 | 核心 Reducer 唯一决策 + 细粒度附加护栏 + 传输层快速熔断；所有非 dry-run 缺 `runtime_state_repo` 路径统一 fail-closed |
| `ChatRobot/src/core/persona/state.py`、`state_math.py` | 退役 `legacy` 单变量方程、`state_kernel_mode` 切换接口与 `MOOD_REBOUND_HALF_LIFE_SECONDS` | `dual_scale` 唯一方程与施密特迟滞；`mood` 派生缓存列由 `StateEngine` 唯一写入 |
| `ChatRobot/src/core/config_values.py`、`ChatRobot/src/core/config.py`、`ChatRobot/.env.example` | 整体删除 `RISK_KERNEL_MODE` 与 `STATE_KERNEL_MODE` 读取、校验、热重载及示例条目 | 用户本地 `.env` 残留键按现有加载机制静默忽略，不告警、不自动改写 `.env` |
| 连带引用方 | `core/commands/bili_cmds.py` 模式枚举展示、`core/brain.py` 注入/热同步、`core/trigger_policy.py` 门控、`tools/simulate_state.py` 双核对比参数与 `schema_version: 2` 输出 | `simulate_state.py` 常规 `schema_version: 1` 输出结构不变 |
| `docs/DATABASE_SCHEMA.md`、`AGENTS.md` | 同步 `AGENTS.md` 契约 6/7 与目录导航，复核契约 3/12/14 与 `docs/DATABASE_SCHEMA.md` schema v8 一致 | 无过渡开关表述残留 |

### 5.2 补测与验收（✅ 已留证于 `docs/release/v0.7.0/`）

1. **P1 巩固并发测试（体检 P1-5）**：已落地 `tests/main_process/test_sleep_consolidation_concurrency.py`，覆盖单条提交后主链路并发写入、单批阻塞上界、首条/中段/末条中断续跑幂等与墓碑候选不复活。
2. **离线门禁留证**：`tools/verify_offline.py` 已补齐机器可读 `[SUMMARY]` 最终汇总行（`NOT INSTALLED` 返回 `INCOMPLETE` 且退出码 `2`），留证于 `docs/release/v0.7.0/verify_offline_summary.txt`。
3. **迁移演练**：v5→v8 升级、`backups/` 恢复、二次迁移幂等与高版本拒启已核验，留证于 `docs/release/v0.7.0/migration_drill.md`。
4. **回归门禁**：P0-1 主动分享失败零脏写、B 站审批「发送后、标记前崩溃」不重发（QQ 主动分享边界记录于 `known_limitations.md`）、审批重复点击幂等、412 熔断跨重启拦截、非 dry-run 缺仓库统一 fail-closed（P1-6）、公域 `MemoryRecallAction` 零私域查询（P1-1）已登记于 `docs/release/v0.7.0/regression_matrix.md`。
5. `python -m unittest discover -s tests -v`、`python tools/eval_replay.py --dry-run`（留证于 `docs/release/v0.7.0/eval_replay_dry_run.txt`）与 `python tools/verify_offline.py` 全部通过。

---

## 六、📋 v0.7.1 – v0.7.3

### v0.7.1　长跑与预算（schema v9）
- **独立 Token 预算计数器**（v9 新表，表名由施工书确定）：不依赖 `TokenLedger`（默认关闭、只追加、不可作计费依据）；按本地日历日滚动；超预算按任务优先级确定性降级（后台任务先停，主人私聊最后停）。验收：跨本地零点重置；`ENABLE_TOKEN_LEDGER=false` 时计数依旧正确。
- **重启连续性收尾**：`TaskSchedule` 上次运行时间、主动陪伴退避等剩余内存状态持久化。
- **`doctor` 只读自检**（全仓唯一定义，吸收原两份支线计划中的 doctor 设计）：配置与运行目录权限、schema 版本与 WAL、磁盘、熔断状态与 capability/发布门禁状态；QQ 连接与发送回执；B 站 Cookie/refresh token 有效期、WBI 密钥、视频详情/字幕/评论读取、FFmpeg 与可选依赖、缓存目录。每项返回状态、脱敏错误类别与建议动作；默认只读，真实网络探测只能由显式 CLI 参数触发；不写业务状态、不输出凭据。
- **B 站 429 分类**并入现有凭证与风控告警。
- Windows 与 Linux 的日志、备份路径差异收口。

### v0.7.2　模型故障切换
- **能力矩阵**：主对话、后台结构化输出、识图、搜索（`google_search`）、embedding、thinking、前缀缓存在 `gemini` 与 `openai_compat` 上的支持与降级方式。
- **Provider 组合层**：定义触发切换的错误类别、冷却、半开探测与回切条件；结构化能力缺失时后台任务静默跳过，不退回自由文本解析。
- 明确 `LLMErrorReporter` 不重复告警，`TokenLedger` 与 v0.7.1 预算计数按实际使用的 provider 记账。
- 验收：切换不改变隐私膜与发布门禁；切换后后台任务零脏写。

### v0.7.3　上下文减法
- 私域对话和夜间反思按确定性门槛接入 `memory_candidates` 与 `prospective_notes`，公域物理禁止写入；深层记忆命中时更新召回次数，小纸条兑现或明确完成后置为 `done`。
- `needs_approval` 仅作为有界候选队列保留，必须有数量上限和 TTL，超过上限时停止新增或降级为 `pending`。v0.7.3–v0.7.5 期间不得自动晋升，不得绕过主人审批。
- 近期记录、摘要（利用 `covered_start_id` / `covered_end_id` 判断已覆盖消息）、时间线、自我知识库之间的重复注入去重；用 `tools/dev_cli.py inspect-prompt` 做减法审计。此阶段只使用关键词和确定性规则，不依赖 Encoder、ONNX 或 MLP。
- 在 `resolve_reply_length_profile` 上叠加情绪与篇幅联动，抽出 `ExpressionPlanner` / `ExpressionPlan` 将 `somatic_cue`、动态尾部与篇幅档位收口为单一出口，不破坏固定前缀与必保上下文项。

### v0.7.3 → v0.8.0 工程接缝
- v0.7.3 负责生产候选和维护有界 `needs_approval` 队列。
- v0.8.0 负责主人私聊审批指令（如 `/记忆待审`、`/记忆通过 <ID>`、`/记忆拒绝 <ID>`）、审批审计和删除传播。
- 期间不自动晋升候选，不因跨版本积累而改变审批语义。

---

## 七、📋 v0.7.4　MLP-A 训练与转正 + 数据轨 D1–D6

### 7.1 数据轨（只新增 `tools/` 离线工具，不改运行时）

| 步骤 | 内容 | 状态 | 时机 |
| :--- | :--- | :--- | :--- |
| D1 | 只读盘点：`tools/ml_data_audit.py`（`mode=ro` + `backup()`，零正文/昵称/ID） | ✅ 已落地（v0.6.2） | — |
| D2 | B 站热评被动采集：`skills/video_watcher/reader.py` 复用已拉取的最多 8 条热评，经 `core/telemetry.py` 脱敏落盘 `runtime/datasets/`；`ENABLE_BILI_HOT_COMMENT_COLLECTION=false`、`BILI_HOT_COMMENT_TTL_DAYS=30`，零额外请求 | ✅ 已落地（v0.6.4，默认关闭） | 观察期起按需开启积累 |
| D3 | 脱敏导出与划分：只取 `group` 会话中用户发送的消息，排除 `dm`、机器人发言与主人记忆；替换昵称、QQ 号、@、链接；按会话和时间段划分 train/val/test；开源语料导入与格式统一 | 📋 未开始 | 与 v0.7.1 – v0.7.3 并行 |
| D4 | 教师标注：维护者本地 `--live`，原生 Structured Outputs 输出三个语境分；断点续跑与 Token 预算上限；被安全过滤拦截的样本标记「待人工标注」，**不得丢弃** | 📋 未开始 | 同上 |
| D5 | 人工金标集：建议约 600 条（QQ 与 B 站各约一半），对 B 站与教师高 provocation 样本过采样，provocation 正样本 ≥60 条；**只用于评测** | 📋 未开始 | 同上（B 站部分依赖 D2 积累） |
| D6 | MLP-B 插话后窗口反馈：仅保存后续回复、@、话题延续等脱敏标量和分桶特征，不保存正文或原始身份 | 📋 未开始 | 与 v0.7.1–v0.7.5 并行 |

D3–D5 **不阻塞 v0.7.0**，只是 v0.7.4 的开训前置。导出样本须定义字段白名单、TTL 与「禁止原文进入仓库」守卫；一切取数经 `backup()` 只读副本。

### 7.2 开源语料冷启动边界
- 允许引入开源中文冒犯/毒性数据集（如 COLD、ToxiCN）作为 `provocation` 训练集冷启动补充，导入前核实上游版本与许可证，并在模型 `meta.json` 中注明来源。
- 开源样本必须经 D4 教师模型**重新标注**，与本地口径对齐后才能入训；混训比例设上限（施工书确定，按来源分层报告指标），避免外域分布主导。
- **开源样本严禁进入 D5 人工金标集**，金标集保持 100% QQ + B 站域内样本。
- 许可证：带 NC/ND 限制的数据集（如 ToxiCN 的 CC BY-NC-ND 4.0）只用于维护者本地训练与评测；用其训练的权重不得公开发布。若未来公开发布模型权重，只能使用许可证允许演绎与再分发的数据（如 COLD，Apache-2.0）重训。

### 7.3 工程约束
- **`PerceptionFrame`**：每个事件只构建一次的不可变感知帧（会话 scope、`ChannelProfile`、清洗文本、可选 embedding、词法特征、关系快照（公域强制为空）、注意力负载、encoder 版本），广播给各 Scorer。
- **唯一特征来源**：线上与训练共用同一个特征模块，训练工具直接 import，不复制逻辑；`feature_version` 开训前冻结。
- **中文语义底座**：提供可选的轻量级中文 Encoder INT8 ONNX 接口，供 MLP-A 文本特征、`deep_memories` / `persona_lore` 语义召回和跨来源语义去重使用。普通安装不强制下载模型或安装 ONNX Runtime。
- **无 ONNX 降级层**：使用纯 NumPy 的 Linear + 字符 N-gram Scorer，和 ONNX 路径共享 `PerceptionFrame`、标签定义、裁剪边界与 `meta.json`。无 ONNX、无权重或推理失败时回退该层和确定性规则。
- **模型产物**：放 `runtime/models/`（不入 Git），权重与 `meta.json`（schema_version、feature_version、有序特征名、标签名、裁剪边界、验证指标）成对导出；加载时强校验维度、顺序、版本与 `isfinite`，失败打一条脱敏 WARNING 并回退规则。
- **推理执行**：纯 NumPy 前向；encoder（ONNX）归入可选依赖组，缺失即降级规则；**专用 Executor + 在途上限**（超上限直接走规则）、冷启动预热、连续超时熔断一段时间，不使用会堆积线程的 `to_thread` + 超时。
- **运行模式**：`off | shadow | active`（默认 `off`，配置键由施工书写入 `.env.example` 与 `config.py`）；影子结果零业务写入。
- **训练范围**：首版只训练 `provocation`、`friendliness`、`heat` 三个语境头；情绪增量继续用确定性规则；表情包选择延后。

### 7.4 门槛
- **开训**：D3、D4 完成；D5 达到规模；教师标注与金标一致率达标；encoder 与 `feature_version` 冻结。
- **转正**：在金标集上，固定精确率下的 provocation 召回率显著高于规则基线（QQ 与 B 站分别出指标）；影子运行满一个观察窗口无异常。公域判定始终是「规则下限 ∨ 模型」，任一方判为引战即拦截；模型缺失、损坏、超时或版本错配时公域发评为 0；转正前人工审批不放宽。
- **上线后**：用 v0.6.4 遥测（`ENABLE_INTERACTION_TELEMETRY`）监测线上与训练分布漂移，超阈值自动回退规则并提醒主人。

### 7.5 v0.7.5 本地 MLP-B 节奏调制试验
- 输出限制为 `interject_propensity ∈ [0, 1]` 与 `tempo_multiplier ∈ [0.6, 1.6]`，只能有界调制 `pacing.py`，不得输出绝对等待时间。
- 不得突破冷却、P1 休眠、监听窗口、`BotPeerBreaker` 或公域风控门禁。推理不可用、超时、损坏或版本不匹配时回退 `pacing.py`。
- 使用 D6 特征和同一份金标集进行 NumPy MLP-B 与 LightGBM 的离线对照。LightGBM 只用于训练和评测，不进入运行时依赖，不维护双线上引擎。
- MLP-B 默认 `off`。只有在分层金标评测和至少一个 shadow 周期中稳定优于 `pacing.py` 基线时，才允许评估 `active`；否则保持 `off` 或 `shadow`。

---

## 八、📋 v0.8.0　主人治理与防注入（视需要 schema v10）

### 8.1 主人看板与独立桌面控制台（`Desktop/`）
- 先做主人私聊文本看板：情绪曲线摘要、活跃瞬态情绪味道（归因/阶段/TTL）、前瞻小纸条、巩固结果、风控状态。
- Web 看板可选：默认只绑定 `127.0.0.1`，强制鉴权；写操作和导出二次确认并留审计；导出默认去除第三方 `user_id` 与昵称；看板故障不阻塞主对话。
- **正式桌面控制台（`Desktop/` 独立子项目）**：承接 v0.6.5 Local Alpha 底座，于仓库根目录新建 `Desktop/`（与 `ChatRobot/`、`NapCat/` 并列，实现目录级物理隔离与多 Agent 并行开发写域解耦），仅经本机 IPC / 协议与 Supervisor 交互、绝不直连业务 SQLite；独立立项验收后再决定是否打包 `.exe`，届时 `ChatRobot/tools/alpha_panel/` 轻量 Alpha 面板按需退役。

### 8.1a `needs_approval` 主人审批
- 提供主人私聊审批指令和候选审计，承接 v0.7.3–v0.7.5 期间产生的有界候选。
- 审批通过、拒绝、过期和重复操作均需幂等，未审批候选不得自动晋升。

### 8.1b 拟真人类情绪味道层（仅主人私聊，schema v10）
- 详见独立支线设计 [docs/future/affect_flavors_plan.md](future/affect_flavors_plan.md)（设计理念：赋予丰富情绪，由机器演化为人）。
- 依托 v0.7.3 `ExpressionPlanner` 与 v0.7.4 `PerceptionFrame`/中文 Encoder（无 ONNX 自动回退规则），仅在主人私聊落地 8 种人类标准正负双极情绪（含轻重两档原则生气、对外共情区分、不安/担心与 `18 h` 委屈链）、`tanh` 软饱和/指数衰减、≤70 字 Top-2 复合短句与 1–6 句弹性篇幅（`ENABLE_AFFECT_FLAVORS=true`，群聊与公域物理隔离）；随 schema v10 在 `global_state` 新增窄字段 `affect_flavors_json`。

### 8.2 删除传播（补齐 v0.6.4 墓碑缺口）
v0.6.4 的 `memory_tombstones(target_table, target_id, content_hash, ...)` 已接入活体记忆查询、候选入队与 P1 巩固，以下派生路径仍未覆盖：

1. **`self_timeline` 墓碑过滤（体检 P1-2）**：在 `TimelineRepository` 提供统一的墓碑过滤查询，`PrivacyMembrane` 的时间线读取与 `MemoryRecallAction._search_self()` 必须改走该查询，防止已删经历经上下文或召回工具回流；`_search_self()` 同时读取的 `knowledge/auto_learned` 一并纳入。
2. **`summaries` 删除传播（体检 P1-3）**：基于 v0.6.4 只有覆盖区间、无内容哈希的现状，采用「按覆盖区间整段失效」：被墓碑标记的消息落在某行 `[covered_start_id, covered_end_id]`（同 `session_id`）内时，该摘要整行失效（以 `target_table='summaries'` 写入墓碑，夜间反思等读取方过滤），需要时经 `/总结` 重建；覆盖区间为空的历史行按 `session_id` + `start_time`/`end_time` 时间窗保守失效。内容哈希列只在区间策略被证明不够用时才评估，并归入 v10。
3. 墓碑同时传播到遥测、D2 数据集、D3 导出样本与训练产物登记；撤回正式记忆时级联失效依赖它的深层记忆（级联源表在施工书中定义）。
4. **验收**：「删除消息 → 摘要失效 → 从备份恢复 → 依旧不召回」全链路离线用例；时间线与召回工具零回流。

### 8.3 防注入与能力门禁
- 工具调用先经 capability 检查：会话范围 → 平台范围 → 工具能力 → 目标白名单 → 额度与熔断 → 参数清洗 → 执行。能力名为稳定枚举（如 `read_message`、`read_bili_video`、`read_bili_comments`、`send_private`、`send_group`、`send_public`、`publish_bili_comment`）；模型参数不能扩大目标范围；能力配置损坏时默认拒绝高风险动作。
- 媒体与外链读取补 SSRF、私网地址与超范围重定向拦截。
- 外部内容一律作为不可信引用块注入动态尾部，不进入固定前缀。

### 8.4 自动联网搜索与回归指标
- 复用现有独立搜索调用，先用 0-Token 规则判定触发，单会话冷却、单轮上限与任务预算，公域禁用；实测对前缀缓存的影响并定义 `openai_compat` 下的行为。
- 回归指标（上下文冗余度、AI 客服套话率、反问结尾率、情绪-篇幅贴合度）逐项写清公式、数据来源（dry-run / live）、词表位置与阈值；live 指标只出本地报告，不进 CI。

---

## 九、📋 v0.9.0　个人自托管与契约冻结

- Dockerfile 与 compose（NapCat 容器联网与断线重连、`runtime/` 与 `instances/` 数据卷、凭证卷、健康检查）以及 Linux 启动脚本。
- 代码目录与运行数据目录分离：更新只替换代码，保留实例、记忆、角色卡、缓存与凭据；更新前生成版本与 schema 快照；不得改写只读 `id_snapshot.md`。
- Windows 与 Linux/Docker 两种形态都跑通新装、升级、备份恢复、回滚演练。
- 低内存预设与无 ONNX 预设（无 ONNX 时相关 Scorer 降级规则；零 API Token 不等于零资源消耗）。
- 开源权重只允许使用可再分发数据训练；随 Release 提供许可证清单、`meta.json`、SHA-256 校验和 `feature_version` 说明。MLP-A 与 MLP-B 均保留无权重纯规则运行路径。
- 提供最小 `.env` 配置清单、角色创建与封存向导，以及无 ONNX、无权重、无外网时的离线启动说明。
- 发布前隐私扫描工具：源码、测试、文档、日志样本与 Git 差异中的 QQ 号、群号、B 站 UID、Cookie、`SESSDATA`、API Key、绝对路径与高熵字符串；扫描工具不可用时不得标记通过。
- **在此冻结一次**核心契约：`ChannelAdapter`、`ChannelProfile`、`SessionScope`、Reducer、`PublishGate`。

---

## 十、📋 v1.0.0　发布判定

- 只验证，不施工：复核 v0.7.0 清理无回退、v0.9.0 冻结契约未漂移；长跑、成本、恢复、隐私、治理门禁逐项给出证据。
- 验证 MLP-A 与 MLP-B 的 `feature_version`、权重元数据、规则回退、shadow 记录和开源权重许可证证据。MLP-B 未达到门槛时保持 `off` 或 `shadow`，不阻塞无模型规则路径的可用性。
- 证据统一存放于 `docs/release/v1.0.0/`：`verify_offline.py` 汇总与退出码、回放报告、迁移恢复日志、隐私扫描结果、已知限制与回滚点。
- 任一门禁缺少可审计证据时，版本保持候选状态。

---

## 十一、独立支线计划（双向索引）

| 支线 | 路径 | 范围 | 与主线的接口 |
| :--- | :--- | :--- | :--- |
| B 站视频能力 | `docs/future/bili_video_capabilities_plan.md` | 官方 AI 摘要与章节时间轴、字幕游标分页、评论雷达、Range Seek、按接口熔断、分级取材调度 | B 站相关 `doctor` 检查项归 v0.7.1；按接口熔断不得另建日配额或单楼轮次 |
| 运行时治理 | `docs/future/runtime_architecture_governance_plan.md` | 同会话入站序号与顺序提交、阶段性能观测与等待预算、增量持久化、扩展边界 | `doctor` 归 v0.7.1；能力门禁与 SSRF 归 v0.8.0；代码与数据分离、隐私扫描归 v0.9.0 |
| 拟真人类情绪味道层 | `docs/future/affect_flavors_plan.md` | 仅主人私聊的 8 维正负双极情绪（潮汐 + 18h 委屈链）、`tanh` 软饱和/指数衰减、Top-2 复合渲染与 1–6 句弹性篇幅 | `ExpressionPlanner` 出口收口归 v0.7.3；语义感知复用 v0.7.4 `PerceptionFrame`/中文 Encoder；正式落地与 `global_state.affect_flavors_json` 归 v0.8.0（schema v10） |

支线施工时另起 `docs/v<版本>_<topic>_plan.md`。若支线需要新 schema，必须先在本文第十二章登记 schema 归属。

---

## 十二、Schema 版本链

| schema | 版本 | 内容 | 状态 |
| :--- | :--- | :--- | :--- |
| v5 | v0.6.0 / v0.6.1 | 基础表；v0.6.1 只替换迁移机制 | ✅ |
| v6 | v0.6.2 | `scope_runtime_state`、`outbound_intents` | ✅ |
| v7 | v0.6.3 | `global_state` 新增 `mood_fast`、`mood_slow`、`activity_mode_since` | ✅ |
| v8 | v0.6.4 | `memory_candidates`、`deep_memories`、`prospective_notes`、`relation_state`、`memory_tombstones`；`summaries` 新增 `covered_start_id`、`covered_end_id` | ✅ 当前 |
| v9 | v0.7.1 | 独立 Token 预算计数 | 📋 |
| v10 | v0.8.0 | 治理与拟真情绪相关（`global_state.affect_flavors_json`；导出审计；`summaries` 内容哈希仅在区间策略不足时） | 📋 |
| — | v0.9.0 | 不新增 schema，冻结核心契约 | 📋 |
| — | v1.0.0 | 纯验证判定 | 📋 |

v0.6.5（Local Alpha 纯外围工具层）、v0.6.5 → v0.7.0 观察期、v0.7.0、v0.7.2 – v0.7.5 均不改 schema。

---

## 附录：文档收口映射（2026-12-29）

| 旧路径 | 新路径 / 处理 |
| :--- | :--- |
| `docs/version_roadmap_v2.md` | 合并入本文；原文移至 `docs/archive/superseded/version_roadmap_v2_v0.6.0.md` |
| `docs/future/muai_version_roadmap_v0.6.1_to_v1.0.md` | 合并入本文；原文移至 `docs/archive/superseded/muai_version_roadmap_final_v0.6.0.md` |
| `docs/future/muai-跨平台单一生命体神经仿真与记忆架构设计书.md` | 移至 `docs/archive/superseded/neural_simulation_memory_architecture_design_v0.6.0.md` |
| `docs/future/v0.7.0后/long_term_roadmap_draft_v0.7_to_v1.0.md` | 移至 `docs/archive/superseded/long_term_roadmap_draft_v0.6.0.md`；空目录已删除 |
| `docs/future/mlp_simulation_memory_plan.md` | MLP-A 有效约束并入第七章；原文移至 `docs/archive/superseded/mlp_simulation_memory_plan_v0.6.0.md` |
| `docs/design_review.md`、`docs/roadmap_review.md` | 未关闭评审项并入本文；原文移至 `docs/archive/superseded/design_review_v0.6.0.md`、`roadmap_review_v0.6.0.md` |
| `docs/future/畅想与假设(…)/muai-数字生命演化架构愿景.md` | 移至 `docs/archive/superseded/digital_life_evolution_vision_v0.6.0.md`（远期愿景，不纳入排期）；空目录已删除 |
| `docs/archive/v0.6.0问题收集.md` | 移至 `docs/archive/superseded/issue_collection_v0.6.0.md`（已在 v0.6.1 收口） |
| `docs/future/bili_video_capabilities_plan.md`、`docs/future/runtime_architecture_governance_plan.md` | 保留，精简到 v0.6.4 基线并去除与本文重复的条目 |

---

## 附录 B：路线图修订依据与已确认决策（2026-12-29）

本附录记录路线图修订依据，不另行形成排期真相源。项目定位为开源陪伴机器人，远期目标为数字生命；发布节奏不以尽快达到 `v1.0.0` 为首要约束，双 MLP 的交付以可验证、可回退和可再分发为前提。

### B.1 R1–R5 决策总览

| 序号 | 修订项 | 涉及版本 | 已确认决策 |
| :--- | :--- | :--- | :--- |
| R1 | 活体记忆生产与审批闭环 | `v0.7.3` / `v0.8.0` | `v0.7.3` 接入候选入队、小纸条写入/核销和召回强化，维护有界、带 TTL 的 `needs_approval` 候选；`v0.8.0` 接入主人审批、审计和删除传播。 |
| R2 | `MLP-B` 节奏直觉头 | `v0.7.5` | 收敛为对 `pacing.py` 的有界调制，使用 D6 隐式反馈和金标评测；LightGBM 仅作离线对照，运行时默认 `off`。 |
| R3 | 双 MLP 数据积累 | 观察期 / `v0.7.1` | 仓库默认保持遥测关闭；维护者自用实例在观察门禁通过后显式开启，补齐插话后窗口的脱敏标量反馈。 |
| R4 | 开源权重与新人上手 | `v0.7.4` / `v0.7.5` / `v0.9.0` | 权重必须满足许可证、`feature_version`、`meta.json` 和 SHA-256 可审计要求；无 ONNX、无权重时仍可纯规则运行；`v0.9.0` 补齐最小配置清单和角色创建向导。 |
| R5 | 独立支线插入窗口 | 第十一章 | B 站视频支线与运行时治理支线按前置依赖拆段插入，观察期冻结变量，高风险并发重构按需延后。 |

### B.2 R1 活体记忆闭环的修订依据

v0.6.4 已具备活体记忆表和仓储基础，但候选入队、前瞻小纸条、召回强化等写入/反馈路径需要在后续版本接通。为避免表结构空转，`v0.7.3` 负责生产和维护有界候选，`v0.8.0` 负责主人审批。跨越 `v0.7.4` 和 `v0.7.5` 时不得自动晋升候选，也不得改变审批语义。

### B.3 R2–R3 MLP 方案的修订依据

将 `MLP-B` 从“直接替代节奏规则”改为“有界调制 + 隐式反馈监督”后，具备受控试验条件，但标签噪声和数据周期仍然较高。因此：

- `interject_propensity` 限于 `[0, 1]`，`tempo_multiplier` 限于 `[0.6, 1.6]`，不得输出绝对等待时间；
- 不得突破冷却、休眠、监听窗口、`BotPeerBreaker` 和公域风控门禁；
- NumPy MLP-B 与 LightGBM 使用同一 D6 特征和金标集离线对照，LightGBM 不进入运行时依赖；
- 金标和 shadow 观察未稳定优于 `pacing.py` 时，保持 `off` 或 `shadow`；
- D6 仅保存后续回复、@、话题延续等脱敏标量或分桶特征，不保存正文、昵称或原始身份。

### B.4 R4 开源发布边界

公开权重只能使用允许再分发的训练数据。带 `NC` / `ND` 限制的数据集不得用于公开权重训练。权重与 `meta.json` 不入 Git，随 Release 提供许可证清单、下载地址和 SHA-256 校验，并始终保留无模型纯规则回退路径。

### B.5 R5 独立支线窗口

- B 站视频能力支线前段可放在 `v0.7.1` 之后、`v0.7.4` 之前。涉及 Range Seek、远程媒体分片和外链安全的后段放在 `v0.8.0` 之后，或按需延后到 `v1.0.0` 之后。
- 运行时治理支线 G2 可放在 `v0.7.3` 之后观测推理延迟，G1 放在 `v0.7.5` 之后再处理会话顺序提交，G4 在 `v0.8.0` 之后、`v0.9.0` 契约冻结之前完成。G3 增量持久化只有在实测出现瓶颈后再立项。
- 两条支线均不得插入 `v0.6.4 → v0.7.0` 实机观察期。

### B.6 已确认实施门槛

1. `needs_approval` 必须有界、带 TTL、不可自动晋升。
2. MLP-B 未在分层金标和至少一个 shadow 周期中稳定优于 `pacing.py` 时，保持 `off` 或 `shadow`。
3. 中文 Encoder、ONNX 权重和 LightGBM 不得成为默认安装或运行时必需依赖。
4. 开源权重必须具备许可证、`feature_version`、`meta.json` 和 SHA-256 可审计信息。
