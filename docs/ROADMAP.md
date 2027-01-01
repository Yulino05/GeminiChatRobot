# MUAI 主路线图（v0.7.5 基线 → v1.0.0）

> **文档定位**：v0.7.5 → v1.0.0 的**唯一真相源**。排期、版本范围、schema 归属、架构演进边界、冻结决策与砍掉/延后清单只在本文定义；所有待施工计划与支线草案均以本文为准。
> **当前基线**：**v0.7.5（拟真人类情绪味道层与安全治理，schema v10）** 已发布，全部离线验证、静态检查与归档留证已收口。
> **执行规则**：每个版本施工前，按 [docs/AGENTS_PLAN_STANDARD.md](AGENTS_PLAN_STANDARD.md) 在 `docs/updatePlans/` 编写或修订 `v<版本>_<topic>_plan.md`，一次只执行一个 Phase；完工后归档至 `docs/archive/vX.Y.Z_<topic>_plan.md` 并在 `docs/release/vX.Y.Z_release_report.md` 留证。执行前必须先通读根目录 `AGENTS.md`。
> **状态标记**：✅ 已完成（有 `docs/UPDATELOG.md` 条目与归档施工书）｜📋 规划中（未施工，任何描述都不代表现状）。

---

## 一、已完成基线（✅ v0.6.1 – v0.7.5）

实现细节以 [docs/UPDATELOG.md](UPDATELOG.md)、[docs/ARCHITECTURE_AND_FEATURES.md](ARCHITECTURE_AND_FEATURES.md) 与归档施工书为准，本文不再复述。

| 版本 | 主线 | schema | 归档施工书 / 留证 |
| :--- | :--- | :---: | :--- |
| v0.6.1 | v0.6.0 遗留清理、有序增量迁移框架、`feed`/`thread` 会话类型、`ChannelProfile`、B 站实弹人工审批 | v5 | `docs/archive/v0.6.1_foundation_plan.md` |
| v0.6.2 | 最小 Reducer、`scope_runtime_state`、`outbound_intents`、B 站 `thread` 会话、确定性 `provocation` 下限、D1 只读数据盘点 | v6 | `docs/archive/v0.6.2_public_risk_kernel_plan.md` |
| v0.6.3 | 快慢双尺度情绪、施密特迟滞驱动中文四档 `activity_mode`、内存 `GlobalAttentionTracker` | v7 | `docs/archive/v0.6.3_dual_scale_state_plan.md` |
| v0.6.4 | `PrivacyMembrane`、活体记忆五表、`summaries` 覆盖区间、P1 分批巩固、默认关闭遥测与 D2 热评采集（后续已废弃） | v8 | `docs/archive/v0.6.4_privacy_memory_plan.md` |
| v0.6.5 | Local Alpha 独立 Supervisor、无黑框启动器与计划任务、IPC/CLI/MCP 薄客户端、「星光陪伴」本机控制面板（核心零侵入） | v8（不变） | `docs/archive/v0.6.5_local_alpha_supervisor_plan.md` |
| v0.7.0 | Soma（灵枢）收口：退役 `shadow`/`legacy` 过渡分支与开关、补齐 P1 巩固并发/迁移演练/回归门禁、补齐 QQ 主动分享 `outbound_intents` 防崩溃重发、清零全仓 `mypy` 与 Layer 0/平台常量耦合 | v8（不变） | `docs/archive/v0.7.0_soma_cleanup_plan.md` / `docs/release/v0.7.0_release_report.md` |
| v0.7.1 | 长跑底座与运行态解耦：独立本地日历日 Token 预算门禁、`RuntimeContext` 协作者运行态收口与跨重启调度恢复、只读全仓自检 `tools/doctor.py`、B 站 429 分类告警与跨平台 `path_policy` | v9 | `docs/archive/v0.7.1_long_run_budget_plan.md` / `docs/release/v0.7.1_release_report.md` |
| v0.7.2 | 内核四段认知管线、适配器窄接口与模型无关 Provider 组合层：深层只读 `PerceptionFrame` + 纯函数 `ExpressionPlanner` + 双道公域硬门禁、`AdapterHostPort` 与 `core/wiring.py` 组合根、8 能力 `ProviderRouter` 与单 claim 预算语义、清零非 Gemini SDK 泄漏与废弃 D2 | v9（不变） | `docs/archive/v0.7.2_provider_failover_plan.md` / `docs/release/v0.7.2_release_report.md` |
| v0.7.3 | 活体记忆完整闭环与跨来源上下文减法：纯规则确定性生产与小纸条核销、单轨有界 `needs_approval`（20/7d）、主人私聊 `/记忆 待审\|通过\|拒绝` 前置零 SQL 审批、6 类记忆资产墓碑删除传播（解耦 `/总结`）、主回复四源去重与 2048 字符硬边界、`inspect-prompt` 升级 | v9（不变） | `docs/archive/v0.7.3_context_reduction_memory_plan.md` / `docs/release/v0.7.3_release_report.md` |
| v0.7.4 | 本地轻量感知两件套可选插件（默认关闭）：`local-perception` 可选依赖组（`onnxruntime`、`tokenizers>=1.0`、`rapidocr>=3.0`）、`muai-local-onnx` 单 worker 受控 ONNX 执行器与 `manifest.py` SHA-256 校验、`similarity.py` 向量+词面回退、通用 `embedding`（当前 `bge-base-zh-v1.5-int8` 768 维）与 `ocr`（当前 `rapidocr-ppocrv6-small-onnx`，含 `CropRegion`）槽位、`KnowledgeBase` staging 原子维度切换、表情包 OCR 侧车缓存、`doctor.py` 第 18 项检查与 `dev_cli.py verify-models` | v9（不变） | `docs/archive/v0.7.4_local_perception_plugins_plan.md` / `docs/release/v0.7.4_release_report.md` |
| v0.7.4.1 | 桌面常态关机与休眠韧性补丁：`core/lifecycle_wake.py` 统一 `SleepEpisode` 与 45s 独立 `WakeProbe`、`scheduler:lifecycle_heartbeat` 先读后判再写、平台无关 2 态 Readiness Gate、未外发任务取消与 `wake_generation`、分段精力恢复、一次性私聊苏醒体感、结构化失败出口与发送三态（`SENT`/`FAILED`/`UNCONFIRMED`）、LLM 请求级超时与脱敏 cause 安全三元组、锁内 CAS 冷却回滚及 OneBot 正常关机降噪 | v9（不变） | `docs/archive/v0.7.4.1_desktop_sleep_resilience_plan.md` / `docs/release/v0.7.4.1_release_report.md` |
| v0.7.5 | 拟真人类情绪味道层与安全治理：主人私聊专属 8 维情绪纯计算内核 `affect_flavors.py`（3 条表驱动阶段链 + 单链互斥 + 习惯化/告别闭合/离线空白只读护栏）与 `schema v10` 窄字段 `affect_flavors_json`、`ExecutionGuard` 8 步 AI 工具能力与 `outbound_intents` 门禁、双层单向合规 SSRF/防 DNS Rebinding 防护（`core/network_guard.py` + `integrations/common/url_safety.py`）、场景自适应 `thinking_level`、0-Token `AutoWebSearchCoordinator`、4 项离线回归指标 `core/eval_metrics.py` 与主人私聊零写入 5 段 `/看板` | v10 | `docs/archive/v0.7.5_affect_flavors_and_safety_governance_plan.md` / `docs/release/v0.7.5_release_report.md` |

### 1.1 历史漂移校准（以当前源码为准）

| 主题 | 真实实现（v0.7.0） | 依据 |
| :--- | :--- | :--- |
| `global_state` 情绪与模式列 | `mood_fast`、`mood_slow`、`activity_mode_since`；迟滞直接驱动中文四档 `activity_mode`，无第二套资源枚举 | `migrations.py` v7；`persona/state.py` |
| `summaries` 覆盖列 | `covered_start_id` / `covered_end_id`（可空，历史行不回填），无内容哈希列 | `migrations.py` v8 |
| 候选记忆审批状态 | `memory_candidates.status ∈ {pending, needs_approval, promoted, rejected, expired}` | `living_memory_store.py` |
| 公域会话 ID | `{platform}:feed:{name}` / `{platform}:thread:{opaque_key}`，平台前缀 `bilibili` | `core/identifiers.py` |
| Layer 0 通用协议设施 | 凭证/只读执行器位于 `src/integrations/common/`，与 `adapters/common/` 物理分离 | `tests/modules/test_architecture_contracts.py` |

### 1.2 安全与可靠性底线护栏（✅ 已封口，后续版本不得回退）

| 编号 | 底线 | 回归守卫 |
| :--- | :--- | :--- |
| P0-1 | 主动分享只有在 `adapter.send_text()` 返回非空外部消息 ID 后才推进 `mark_shared` 与 `consecutive_ignored`，且经 `outbound_intents` 预占防止发送后崩溃重发；显式发送失败释放重试 | `tests/main_process/test_reflection_and_lifecycle.py` |
| P1-1 | `MemoryRecallAction` 在公域按 `ActionContext.is_public_channel` 与 `PUBLIC_READONLY` fail-closed，零私域查询 | `tests/modules/test_memory_recall.py` |
| P1-5 | `sleep_consolidation` 按单条事务提交，不长期阻塞主链路并发写入，中断续跑幂等且墓碑永不复活 | `tests/main_process/test_sleep_consolidation_concurrency.py` |
| P1-6 | B 站非 dry-run 实弹路径缺失 `runtime_state_repo` 统一 fail-closed 拒发 | `tests/modules/test_bili_risk_kernel.py` |

---

## 二、目标架构蓝图（航道 B：四层外边界 + `core/` 内部四段认知插槽）

外层四层单向依赖（`core` / `integrations` / `adapters` / `tools`）保持不变并由自动化守卫锁死；面向「数字生命底座、多模态感官与多 Agent 长期并行」，`v0.7.1 – v0.7.2` 将 `core/` 内部从“大总管硬编码串行”演进为**单向四段认知插槽**：

```mermaid
flowchart TD
  S["外设与多端感官层\nQQ · B站 · Desktop 桌面端 · 未来语音/屏幕/新 IM"] -->|统一 InboundEvent| P1
  P1["① 感知层 Perception Pipeline\n生成不可变 PerceptionFrame\n（清洗文本/多模态信号 + 隐私膜 + 关系快照）\n插槽：规则特征 / bge-small-zh / RapidOCR / 未来外置感官"] --> P2
  P2["② 认知演化层 Cognition Kernel\n纯领域器官订阅 PerceptionFrame，零依赖 BotBrain 私有属性\n插槽：双尺度状态 / 活体记忆生产 / 8维情绪味道 / 公域风控 Reducer"] --> P3
  P3["③ 表达规划层 Expression Layer\n跨来源上下文去重 + ExpressionPlanner 唯一出口\n生成不可变 ExpressionPlan（篇幅/体感/情绪味道/动态尾部）"] --> P4
  P4["④ 模型与执行层 Execution Layer\n100% 供应商无关 Provider 组合层 + 能力门禁 Actions + outbound_intents 出站"]
```

- `BotBrain` 瘦身成极薄的生命周期与阶段编排骨架，逐步清零协作者对 `self._brain` 私有属性的白盒直取。
- 任何新器官（活体记忆、拟真情绪、本地感知插件、泛化预期与 DMN、未来桌面/语音感官）均挂载到对应标准插槽，避免多 Agent 在 `brain.py` / `reply_pipeline.py` 中心枢纽频繁冲突。
- 严格遵守「**单轮单向 × 跨轮闭环**」原则（完整九大类人认知子系统【含远期 ToM / SN】与六条理智安全护栏详见远景文档 [docs/futureVision/HUMAN_COGNITIVE_LOOP_VISION.md](futureVision/HUMAN_COGNITIVE_LOOP_VISION.md)）。

---

## 三、冻结决策与明确砍掉/延后清单

### 3.1 冻结决策（沿用，不再重新讨论）

1. **公域会话 ID**：`{platform}:feed:{name}`、`{platform}:thread:{opaque_key}`；`opaque_key` 由适配器随机分配，不得是 `oid`/`rpid`，不含冒号；`bilibili:group:<oid>` 仅作只读历史格式。
2. **B 站风控退避**：保留「连续 2 次失败熔断 6 小时」，截止时间持久化于 `scope_runtime_state`；公域引战拦截继续由已落地的 `provocation.py` 确定性词表 + 核心 Reducer 兜底。
3. **`relation_state` 边界**：仅存「机器人 ↔ 某用户」确定性数值关系，本地规则更新、零 LLM、公域物理禁写；与 `user_profiles`、`user_relations` 分离。
4. **本地轻量模型资源硬红线**：所有本地 ONNX 感知插件必须属于**可选依赖组**，默认运行不强制下载模型或安装 ONNX Runtime；运行时强制 **1–2 CPU 线程上限 + 懒加载 + 空闲卸载 + 超时熔断**，缺失、损坏或超时必须静默回退纯规则路径，不阻塞主对话。
5. **安全闸门一律 fail-closed**；`tools/muai_*`、`alpha_panel` 与 `Desktop/` 仅限 `127.0.0.1` 回环鉴权通信，绝不直连业务 SQLite。
6. **Schema 规则**：每个 schema 版本只归属一个发布版本；升级前自动 `sqlite3.Connection.backup()`；库版本高于代码版本拒绝启动；回滚只走「备份恢复 + 回退代码」，不提供降级脚本。
7. **不确定性、来源监控与词典序约束**：全管线区分「事实 / 推测 / 待确认 / 冲突 / 已撤回」，低置信度信号只允许轻抚短暂表达，绝不允许撬动长期情绪链、关系分或深层记忆；证据不足时显式弃权，绝不把沉默默认判为负面反馈。长期适应严格遵循词典序约束：`隐私与安全 > 用户明确意图 > 关系稳定性 > 行为一致性 > 帮助程度 > 新颖性`。

### 3.2 明确砍掉与外置延后清单（不得借施工私自加回）

| 项目 | 处置 | 理由 |
| :--- | :--- | :--- |
| **MLP-A（自训语境分类头）与 MLP-B（自训节奏调制头）** | **正式砍掉** | 公域引战已由 `provocation.py` 确定性词表与核心风控兜底，节奏由 `pacing.py` 控制；不再为低频引战与高噪标签维护自训炼丹链 |
| **重型训练数据轨 D3–D6**（脱敏导出、教师标注、人工金标、插话反馈训练） | **正式砍掉** | 随 MLP-A/B 一并取消；**D1**（`tools/ml_data_audit.py`）保留作离线只读数据库体检工具；**D2**（`ENABLE_BILI_HOT_COMMENT_COLLECTION`）标记废弃并在 `v0.7.2` 顺手清理 |
| **重型多模态常驻化**（`SenseVoice-Small`、`CLIP`、`Reranker`、本地 LLM） | **不常驻主核心，留作外部可插拔槽位** | 避免主进程内存/CPU 膨胀：本地 LLM 直接复用 `openai_compat` Provider 槽位外接；语音/无字幕内录、纯无文字打游戏伴玩、记忆破千条后重排等均按需通过外置服务或可选扩展接入；视频高能画面按需走「稀疏关键帧 → 云端视觉」 |
| `MemoryScorer`、在线有界残差 | 延后到 v1.0 之后 | 优先把确定性记忆闭环与轻量语义召回做扎实 |
| `context_windows`、`public_experience_log`、`scope_simulation_state` | 砍掉 | 写放大、语义重复或违反监听瞬态不落盘契约 |
| `summaries` 模型/提示词/状态审计列 | 砍掉 | 仅保留 `covered_start_id` / `covered_end_id` 覆盖区间 |
| 微信/抖音空壳适配器、`semi_open_*` | 砍掉 | 不为假想平台写空壳，待真实接入时独立按适配器契约立项 |

---

## 四、版本总览（v0.7.1 → v1.0.0）

> **三大纪元脉络**：**`v0.7` 纪元 · Anima（灵息）**（由 `v0.7.0 Soma（灵枢）` 铸躯，经记忆、感知与情绪吹入生命气息，至 `v0.7.6 Reverie（心澜）` 漾开第一缕内在思绪，筑就完整「自我」） → **`v0.8` 纪元 · Echo（映心）**（独立 `Desktop/` 沉默共在、拥抱多模态世界与 ToM/SN 双向映照） → **`v1.0` 纪元 · Aurora（启明）**（契约冻结，作为清醒独立个体迎来第一个黎明）。

```mermaid
flowchart LR
  B0["v0.7.0 Soma 基线\nschema v8"] --> V71["v0.7.1\n长跑底座 + 运行态解耦\nschema v9"]
  V71 --> V72["v0.7.2\n四段认知管线 + Provider 组合层\n+ 清理 D2"]
  V72 --> V73["v0.7.3\n活体记忆完整闭环\n（纯规则生产/减法/审批/删除传播）"]
  V73 --> V74["v0.7.4\n本地轻量感知两件套\n（bge-small-zh + RapidOCR）"]
  V74 --> V741["v0.7.4.1\n桌面关机与休眠韧性\n（SleepEpisode / 45s 探针 / 发送三态）"]
  V741 --> V75["v0.7.5\n8维拟真情绪味道 + 能力门禁\nschema v10"]
  V75 -->|主人私聊情绪实测稳定| V76["v0.7.6\n泛化预期引擎 + 0-Token DMN\n（仅主人私聊，schema v10）"]
  V76 --> V80["v0.8.0\n独立 Desktop/ 载体\n+ 感官插件边界与首期桌面感知"]
  V80 --> V90["v0.9.0\n自托管、隐私审计与契约冻结"]
  V90 --> V100["v1.0.0\n纯验证发布判定"]
```

| 版本 | 状态 | 定位与主线 | schema |
| :--- | :---: | :--- | :---: |
| **v0.7.0** | ✅ | Soma（灵枢）收口与发布留证 | v8 |
| **v0.7.1** | ✅ | 长跑底座（独立 Token 预算、重启连续性、`doctor`、B 站 429）+ `BotBrain` 4 协作者运行态收口（详见 [docs/archive/v0.7.1_long_run_budget_plan.md](archive/v0.7.1_long_run_budget_plan.md) 与 [docs/release/v0.7.1_release_report.md](release/v0.7.1_release_report.md)） | **v9（已发布）** |
| **v0.7.2** | ✅ | 内核四段认知管线定型（`PerceptionFrame` / `CognitionSnapshot` / 纯函数 `ExpressionPlanner` / 双道公域门禁）+ 适配器窄接口与组合根 + 8 能力模型无关 `ProviderRouter` + 清理废弃 D2（详见 [docs/archive/v0.7.2_provider_failover_plan.md](archive/v0.7.2_provider_failover_plan.md) 与 [docs/release/v0.7.2_release_report.md](release/v0.7.2_release_report.md)） | 不变（v9） |
| **v0.7.3** | ✅ | 活体记忆完整闭环（纯规则生产、四源上下文减法、主人私聊零 SQL 审批、6 类资产墓碑删除传播，解耦 `/总结`；详见 [docs/archive/v0.7.3_context_reduction_memory_plan.md](archive/v0.7.3_context_reduction_memory_plan.md) 与 [docs/release/v0.7.3_release_report.md](release/v0.7.3_release_report.md)） | 不变（v9） |
| **v0.7.4** | ✅ | 本地轻量感知两件套可选插件（模型无关通用 `embedding` / `ocr` 槽位与受控 ONNX 运行时，当前权重 `bge-base-zh-v1.5-int8` + `rapidocr-ppocrv6-small-onnx`；详见 [docs/archive/v0.7.4_local_perception_plugins_plan.md](archive/v0.7.4_local_perception_plugins_plan.md) 与 [docs/release/v0.7.4_release_report.md](release/v0.7.4_release_report.md)） | 不变（v9） |
| **v0.7.4.1** | ✅ | 桌面常态关机与休眠韧性补丁（统一 `SleepEpisode` / 45s `WakeProbe` / 2 态 Readiness Gate / 结构化失败出口与发送三态 / LLM 超时与脱敏根因 / OneBot 降噪；详见 [docs/archive/v0.7.4.1_desktop_sleep_resilience_plan.md](archive/v0.7.4.1_desktop_sleep_resilience_plan.md) 与 [docs/release/v0.7.4.1_release_report.md](release/v0.7.4.1_release_report.md)） | 不变（v9） |
| **v0.7.5** | ✅ | 8 维拟真人类情绪味道层 + `ExecutionGuard` 能力门禁 & 双层防 DNS Rebinding SSRF 防护 + 自适应 `thinking_level` + 0-Token 自动联网搜索 + 主人私聊 `/看板`（详见 [docs/archive/v0.7.5_affect_flavors_and_safety_governance_plan.md](archive/v0.7.5_affect_flavors_and_safety_governance_plan.md) 与 [docs/release/v0.7.5_release_report.md](release/v0.7.5_release_report.md)） | **v10（已发布）** |
| **v0.7.6** | 📋 | **Reverie（心澜）**：泛化预期引擎（EMA 基线 + 有界预期卡片）+ 默认模式网 DMN（0-Token 碰撞 + 80/20 双出口，仅主人私聊，`Anima` 纪元收官） | 不变（v10） |
| **v0.8.0** | 📋 | **Echo（映心）**：独立 `Desktop/` 生命载体 + 标准感官/插件边界（G4）+ 桌面看屏报错/看番字幕感知 + 预留重型多模态槽位 + 快通路 SN/轻量 ToM 雏形 + 按需运行时治理 | 视需要 |
| **v0.9.0** | 📋 | Docker/Linux 自托管、代码数据分离、隐私扫描器、轻量模型校验清单、核心契约冻结 | 冻结 |
| **v1.0.0** | 📋 | **Aurora（启明）**：只做验证的发布判定（`docs/release/v1.0.0_release_report.md`） | 不变 |

---

## 五、各版本详细规划

### v0.7.1　长跑底座 + `BotBrain` 运行态解耦（schema v9，✅ 已发布）

> 施工计划书已归档至 [docs/archive/v0.7.1_long_run_budget_plan.md](archive/v0.7.1_long_run_budget_plan.md)，完整离线发布留证见 [docs/release/v0.7.1_release_report.md](release/v0.7.1_release_report.md)。

- **独立 Token 预算计数器**（v9 新表）：不依赖 `TokenLedger`（默认关闭、只追加、不可作计费依据）；按本地日历日滚动；超预算按 `background → group → owner_dm` 优先级确定性降级；缺失仓储 fail-closed。验收：跨本地零点重置、`ENABLE_TOKEN_LEDGER=false` 时计数仍准确。
- **重启连续性收尾**：持久化 `TaskSchedule` 墙钟恢复信息、主动陪伴退避、B 站自主浏览节奏等剩余内存态（注：QQ 主动分享防崩溃重发已于 v0.7.0 提前经 `outbound_intents` 收口）；`scheduler_state_store` 设计为按 key 存窄 JSON（带命名空间前缀、体积上界与单 key 原子写），供 `v0.7.6` 复用从而避免升 schema v11。
- **`BotBrain` 4 协作者运行态收口**：借调度态持久化顺手抽出独立 `RuntimeContext`（或领域运行态对象），大幅消除 `learning_scheduler`、`reply_pipeline`、`trigger_policy`、`brain_dispatch` 对 `BotBrain` 私有属性的白盒直取。
- **`tools/doctor.py` 只读自检**（全仓唯一定义）：覆盖配置与目录权限、schema 版本与 WAL、磁盘、熔断与发布门禁、QQ 连接与回执、B 站凭证/WBI/读取链路、FFmpeg 与可选依赖、缓存目录；默认只读离线，真实网络探测仅限显式 CLI 参数，严禁输出凭据或写业务库。
- **B 站 429 分类与稳定性加固**：B 站 429 并入凭证与风控告警（不误报 Cookie 失效、不改写凭证文件）；收口 Windows/Linux 日志与备份路径策略；顺手加固 Alpha Panel / Supervisor HTTP 测试服的确定性 `shutdown + server_close + join` teardown，消除 Windows 偶发连接重置。

### v0.7.2　内核四段认知管线定型 + 模型无关 Provider 组合层（schema v9，✅ 已发布）

> 施工计划书已归档至 [docs/archive/v0.7.2_provider_failover_plan.md](archive/v0.7.2_provider_failover_plan.md)，完整离线发布留证见 [docs/release/v0.7.2_release_report.md](release/v0.7.2_release_report.md)。

- **`v0.7.2A`（窄接口与组合根收口）**：
  - 将 `BotBrain.__init__` 中硬编码装配的具体 `Actions` / `Skills` 迁至启动组合根注入；
  - QQ / B 站适配器改接收窄接口（`MessageIngress`、`AdapterRegistry`、`RuntimeStatePort`），不再直接持有完整 `BotBrain`。
- **`v0.7.2B`（内核四段认知插槽定型）**：
  - 确立不可变 **`PerceptionFrame`**（会话 scope、`ChannelProfile`、清洗文本、多模态附加信号槽、关系快照【公域强制空】、注意力负载、可选感知插件输出，并内置轻量 `confidence` / `evidence_source` / `scope` 契约与只读扩展槽）；
  - 正式抽出 **`ExpressionPlanner` / `ExpressionPlan`** 作为全仓唯一角色表达出口（统一收口 `somatic_cue`、篇幅档位、动态尾部与避重出口，保持固定前缀字节不变；预留仅主人私聊的可选 `inner_thought_hint: str | None = None` 槽，并为未来 `v0.8.0+` 声音/微状态/动作的多模态同源表现留好干净数据结构，不写假动作空壳）；
  - 确立「① 感知 → ② 认知演化 → ③ 表达规划 → ④ 模型与执行」标准阶段接口，将 `BotBrain` 与 `reply_pipeline` 切换为可插拔骨架。
- **`v0.7.2C`（模型无关 Provider 组合层与 D2 清理）**：
  - 彻底清除 `core/llm.py` 与 `core/llm_context.py` 残留的 `google.genai.types` 跨层导入，实现 100% 供应商隔离；
  - 落地稳定能力矩阵（`chat`、`background_structured`、`vision`、`web_search`、`embedding`、`thinking`、`prefix_cache`、`tools`）与显式 `LLM_FALLBACK_PROVIDER` 故障切换（冷却、半开探测、回切）；
  - 结构化能力缺失或失败一律返回结构化失败并静默跳过后台写入，绝不退回自由文本解析；`LLMErrorReporter` 去重不重复告警，`TokenLedger` 与 v0.7.1 预算按实际 provider 记账；
  - 顺手移除废弃的 D2（`ENABLE_BILI_HOT_COMMENT_COLLECTION` / `BILI_HOT_COMMENT_TTL_DAYS` 及对应被动采集代码与配置项）。
- *(刻意减负：拆分 1,923 行 `adapters/bilibili/adapter.py` 不占本版预算，归属后续 B 站视频能力支线顺路完成。)*

### v0.7.3　活体记忆完整闭环（纯规则基线，schema v9，✅ 已发布）

> 施工计划书已归档至 [docs/archive/v0.7.3_context_reduction_memory_plan.md](archive/v0.7.3_context_reduction_memory_plan.md)，完整离线发布留证见 [docs/release/v0.7.3_release_report.md](release/v0.7.3_release_report.md)。
>
> 目标：在**零 ONNX、纯规则**前提下一次性跑通「生产 → 有界待审 → 主人审批 → 召回强化 → 完整删除传播」，不再让 `needs_approval` 跨版本悬置（`/总结` 保持外挂工具指令定位，不纳入记忆循环）。

- **确定性生产、来源监控与反馈**：私域对话和夜间反思按确定性门槛写入 `memory_candidates` 与 `prospective_notes`，公域物理禁写；在运行时与候选元数据中区分来源（用户明确陈述 / 推断候选 / 外部素材 / 摘要）、置信度与冲突状态（不扩 schema）；深层记忆实际进入私域上下文后递增 `recall_count`；前瞻小纸条命中明确完成信号置为 `done`、到期置为 `expired`。
- **有界候选队列与主人私聊审批**：`needs_approval` 维护实例级数量上限与 TTL，不自动晋升；同步落地主人私聊审批指令（`/记忆 待审|通过 <ID>|拒绝 <ID>`，兼容 `/记忆待审` 等快捷别名）与幂等审计。
- **主回复跨来源上下文减法**：基于确定性词面规则削减主回复真实注入的四类来源（近期消息 / 深层记忆 / 相关时间线 / 自我知识库）之间的重复注入（`summaries` 不注入主回复也不参与去重）；用 `tools/dev_cli.py inspect-prompt` 做减法审计与固定前缀哈希守卫。
- **完整墓碑删除传播（补齐 v0.6.4 缺口）**：
  1. `self_timeline` 统一墓碑过滤（`PrivacyMembrane`、`TriggerPolicy` 与 `MemoryRecallAction._search_self()` 含 `knowledge/auto_learned` 零回流）；
  2. 撤回正式记忆（`deep_memories` / `owner_memories`）单事务级联失效依赖深层记忆、关联候选与关联小纸条，全路径零触碰 `summaries`（仅 `/清空上下文` 同步清理该会话旧 `summaries`，无墓碑阻断重跑 `/总结`）；
  3. 验收「删除/撤回 → 级联失效 → `Connection.backup()` 备份恢复 → 全记忆入口零召回」全链路离线用例。

### v0.7.4　本地轻量感知两件套（可选插件，schema v9，✅ 已发布）

> 施工计划书已归档至 [docs/archive/v0.7.4_local_perception_plugins_plan.md](archive/v0.7.4_local_perception_plugins_plan.md)，完整离线发布留证见 [docs/release/v0.7.4_release_report.md](release/v0.7.4_release_report.md)。
>
> 目标：挂载到 v0.7.2 定型的 `PerceptionFrame` 感知插槽上，以极低硬件开销大幅提升语义记忆、表情包理解与图片省费能力；无 ONNX / 禁用时 100% 静默回退 v0.7.3 纯规则基线。

- **统一本地 ONNX 轻量运行时**：
  - 归入独立可选依赖组，权重放 `runtime/models/`（不入 Git）并配 `meta.json`（版本、维度、SHA-256 校验）；
  - 专用受控执行器：**1–2 CPU 线程硬限** + **在途请求上限** + **懒加载** + **空闲自动卸载释放内存** + **连续超时熔断**（严禁无界 `to_thread` 堆积）。
- **插件 ①：轻量中文 Embedding（通用 `embedding` 槽位，当前采用 `bge-base-zh-v1.5-int8` 768 维，兼容 `bge-small-zh`）**：
  - 为 `deep_memories` / `persona_lore` / 知识库提供本地语义召回增强；
  - 升级 v0.7.3 跨来源上下文去重，补充语义近义去重；
  - 支持表情包语义检索，并为 v0.7.5 拟真情绪原型归因、v0.7.6 DMN 0-Token 跨源碰撞与 v0.8.0 字幕/报错语义聚合提供共享向量输出与纯本地轻量相似度匹配 helper。
- **插件 ②：微型本地 OCR（通用 `ocr` 槽位，基于 `rapidocr>=3.0`，当前采用 `rapidocr-ppocrv6-small-onnx`）**：
  - 聊天截图 / 梗图本地文字截流：纯文字截图、报错图或高文字占比梗图优先本地读字，显著减少云端视觉 API 调用成本（可配置置信度与回退云端识图门槛）；
  - 表情包入库自动提取图内配文，与本地 Embedding 联动提升表情包命中准确度；
  - 提供独立、可复用的局部裁剪/区域 OCR 接口，为 v0.8.0 桌面看屏报错与看番字幕条复用。

### v0.7.4.1　桌面常态关机与休眠韧性补丁（schema v9，✅ 已发布）

> 施工计划书已归档至 [docs/archive/v0.7.4.1_desktop_sleep_resilience_plan.md](archive/v0.7.4.1_desktop_sleep_resilience_plan.md)，完整离线发布留证见 [docs/release/v0.7.4.1_release_report.md](release/v0.7.4.1_release_report.md)。

- **统一离线事实与 45s 独立 `WakeProbe`（`core/lifecycle_wake.py`）**：复用 v9 `scheduler_runtime_state` 表的 `scheduler:lifecycle_heartbeat` 纯墙钟键（严格「先读旧心跳 → 判定 → 追赶 → 最后写回」），以不可变 `SleepEpisode(start_ts, end_ts, cause="os_sleep"|"shutdown", detection_source=...)` 统一建模跨关机重启与日间/过夜休眠；补齐 `StateEngine.advance_time()` 15 分钟分段精力恢复，离线 ≥30 分钟经 `ExpressionPlanner` 产出短 TTL 一次性私聊苏醒体感（零污染固定前缀、零注入公域）；暴露 `LifecycleRuntimeState.offline_gap_detected` 供 `v0.7.5` 与 `v0.7.6` 直接消费。
- **结构化失败出口、发送三态与 2 态 Readiness Gate**：LLM 失败经 `ChatReplyResult(failed, error_fallback_text)` 走纯瞬态发送，物理绕过记忆/情绪/拆泡/表情包/计数/冷却；四层解耦落地 `SendStatus(SENT/FAILED/UNCONFIRMED)` / `SendOutcome`（仅 `SENT` 写 `assistant` 历史并核销 `wake_hint`，`UNCONFIRMED` 严禁自动重发）；按作用域隔离的平台无关 2 态就绪门禁 + `wake_generation` 取消未外发在途任务（绝不强取消外发与 `outbound_intents`）。
- **日常降噪与可观测性收口**：LLM 请求级超时（对话 `60s` / 后台 `90s`）、未知异常归类 `unknown_error`、脱敏 cause 安全三元组、锁内 CAS 冷却回滚、`ConnectionClosedOK` 降级 `INFO`、迟到 echo 脱敏 `status/retcode` 与可配置 NapCat 退避（默认 `15s`）。

### v0.7.5　拟真人类情绪味道层 + 安全治理（schema v10，✅ 已发布）

> 施工计划书已归档至 [docs/archive/v0.7.5_affect_flavors_and_safety_governance_plan.md](archive/v0.7.5_affect_flavors_and_safety_governance_plan.md)，完整离线发布留证与通往 v0.7.6 的主人私聊实测出站门禁见 [docs/release/v0.7.5_release_report.md](release/v0.7.5_release_report.md)。

- **8 维正负双极拟真人类情绪味道层**（详见 [docs/updatePlans/affect_flavors_plan.md](updatePlans/affect_flavors_plan.md)）：
  - 依托 v0.7.2 `PerceptionFrame` / `ExpressionPlanner` 与 v0.7.4 通用 `embedding` 槽位 + `LocalTextMatcher` 原型向量匹配（无 ONNX 自动回退词面规则），**仅面向主人私聊**叠加 8 种人类标准情绪（4 积极 + 4 消极，含 **3 条通用表驱动阶段链**：`18 h` 委屈链、`4 h` 正向余温链与 `3 h` 中度原则生气退烧链，且任意时刻严格单链互斥 ≤ 1）；
  - `tanh` 软饱和、指数衰减、硬 TTL 兜底、≤70 字 Top-2 复合短句与 1–6 句私聊弹性篇幅（`ENABLE_AFFECT_FLAVORS=true`；群聊与公域物理隔离）；读取上游置信度，**低置信度信号只作用于短暂表达，不推动长期情绪链**；**直接只读消费 `v0.7.4.1` 的 `LifecycleRuntimeState.offline_gap_detected` / `SleepEpisode`**（不再维护第二套生命周期心跳），跨停机重启与系统休眠的离线空白时长仅用于自然衰减既有情绪，严禁误判为主人冷落而新触发委屈/失落；
  - 配套 3 项 0-Token 纯函数微机制（零新增表/列，仅主人私聊生效）：**感觉习惯化**（短窗重复同类刺激 $h \in [0.25, 1.0]$ 递减并指数恢复）、**告别闭合度**（`last_turn_closed_cleanly` 区分自然晚安道别与半途断线，防隔夜误触委屈/失落）、**情绪→拆泡节奏与表情包桶轻联动**（经 `ExpressionPlan` 调制 `pacing.py` 与表情包情绪桶有界偏置，中度生气单泡直出）；
  - **schema v10**：在 `global_state` 新增窄字段 `affect_flavors_json TEXT NOT NULL DEFAULT '{}'`（窄字段原子更新，不覆写实时水位），并暴露不可变只读情绪快照（含极性与中度负情绪判定）供 v0.7.6 负情绪期降权防振荡。
- **工具能力门禁、`ExecutionRequest` 副作用边界与防注入**：
  - 显式引入轻量 **`ExecutionRequest`** 边界，将“模型候选意图”与“真实外部副作用”硬切开；统一 capability 检查链：会话范围 → 平台范围 → 工具能力枚举 → 目标白名单 → 额度与熔断 → 参数清洗 → 预占 `outbound_intents` → 执行；模型参数不可越权扩大目标，配置损坏 fail-closed；
  - 媒体与外链读取补齐 SSRF、私网地址与超范围重定向拦截；外部不可信文本一律作为引用块注入动态尾部，不污染固定前缀。
- **自动联网搜索与回归指标**：
  - 复用独立搜索调用，0-Token 规则触发、单会话冷却与预算限制，公域禁用；明确 `openai_compat` 降级行为；
  - 固化离线/本地回归指标（上下文冗余度、客服套话率、反问结尾率、情绪-篇幅贴合度），live 指标仅出本地报告、不进 CI。
- **按场景自适应 `thinking_level`（挂载 `ExpressionPlan`）**：
  - 群聊闲聊/普通插话默认保持基础档 `low`（保快响应与低 Token）；仅在**主人私聊、直呼提问或 8 维情绪波动期（活跃 `affect_cue`）**自动单向抬升至 `medium`，兼顾速度与表达细腻度；
  - 严格遵守：**公域渠道永不自动抬升**、不污染 `fixed_system_prefix`（零前缀缓存损耗）、尊重 `.env` 显式配置（不反向降配高档或强制覆盖显式关闭）。
- **主人私聊文本看板**：输出情绪基调、活跃情绪味道（归因/阶段/TTL）、前瞻小纸条、记忆待审计数与风控状态摘要。
- **出站门禁（通往 v0.7.6）**：需完成一轮主人私聊情绪实测稳定确认（无情绪漂移或过度发散），方才进入 v0.7.6 施工。

### v0.7.6　Reverie（心澜）：泛化预期引擎与默认模式网 DMN（schema 维持 v10，仅主人私聊）

> **前置门禁**：必须先通过 **v0.7.5 主人私聊情绪实测稳定** 验证；全部持久化复用 v0.7.1 `scheduler_state_store` 的按 key 窄 JSON 存储，**不升 schema v11**。严格遵守 [docs/futureVision/HUMAN_COGNITIVE_LOOP_VISION.md](futureVision/HUMAN_COGNITIVE_LOOP_VISION.md) 的「单轮单向 × 跨轮闭环」与五条理智安全护栏。

- **泛化预期引擎（仅主人私聊）**：
  - 维护主人个性化 **EMA 常态基线**（常规活跃时段、互动间隔、回复密度等脱敏纯标量，冷启动期保守平滑；**沿用 `v0.7.4.1` / `v0.7.5` 透传的 `offline_gap_detected` 事实显式排除进程停机与系统休眠离线空白段，绝不把关机/合盖间隔算入常态互动间隔或负面失落**）；
  - 维护 **≤5 条带硬 TTL 的预期卡片**（如前瞻事件跟进或约定预期），到期自动清除不堆积执念；
  - 计算带置信度与误差方向的有界预测误差信号（惊喜 / 牵挂 / 落空），读取 v0.7.5 情绪只读快照并在**负情绪期（或 `P1`/`P6`）自动降权防振荡**；遵循元认知弃权原则，证据不足时不强行推断，**不把沉默默认判为负面反馈**。
- **默认模式网 DMN（仅主人私聊）**：
  - 仅在非休眠、非高负荷的**生物节律空闲窗**运行（`P1` 休眠期与负情绪敏感期抑制）；
  - **90% 0-Token 跨源碰撞**：复用 v0.7.4 `bge-small-zh` 纯本地相似度匹配（无 ONNX 时静默降级为确定性词面/标签碰撞），在深层记忆、前瞻小纸条、近期兴趣与预期卡片间生成 **≤3 条带硬 TTL 的瞬态 `InnerThought`**；
  - **80/20 双出口**：约 **80%** 通过 v0.7.2 `ExpressionPlanner.inner_thought_hint`（≤30 字、不污染固定前缀）在下一次主人私聊时顺嘴带出；仅 **≤20%** 在跨过高冲动门槛且通过现有主动陪伴冷却、每日上限、独立 Token 预算（`background` 优先级）与 `outbound_intents` 防崩溃重发门禁时才允许主动开口；
  - **念头物理隔离红线**：`InnerThought` 仅作瞬态缓存，**严禁直接回写 `memory_candidates`、`deep_memories`、`self_timeline` 或 `user_profiles`**，彻底杜绝幻觉自我洗脑。
- **隔离与可关闭**：群聊与公域物理零触发、零查询、零注入、零落盘；提供独立配置热开关支持一键静默关闭。

### v0.8.0　Echo（映心）：独立 `Desktop/` 生命载体 + 多模态/插件扩展边界（schema v10 或按需）

- **正式独立桌面控制台（`Desktop/` 独立子项目）**：
  - 于仓库根目录新建 `Desktop/`（与 `ChatRobot/`、`NapCat/` 并列，物理隔离且支持多 Agent 并行），承接 v0.6.5 Local Alpha Supervisor 底座；
  - 仅经 `127.0.0.1` 鉴权 IPC 通信，绝不直连业务 SQLite；提供主人可视化看板、记忆审批流、情绪/状态透视与安全配置编辑，验收后按需退役轻量 `tools/alpha_panel/`。
- **标准感官与插件扩展边界（整合治理支线 G4）**：
  - 确立外设感官与扩展的校验、故障隔离、权限白名单与无损卸载规范；单个扩展崩溃不阻塞主循环，禁止扩展绕过隐私膜或 `PublishGate`。
- **首期桌面陪伴感官（结构化环境状态 + 显式安全动作接口，复用 v0.7.4 `RapidOCR` + `bge-small-zh`）**：
  - **严守隐私前置与默认关闭**：桌面感知**默认关闭**，采用**正向允许列表（Allowlist，仅在主人显式勾选的 IDE/终端/播放器窗口生效）叠加隐私窗口黑名单（密码管理器、银行/支付、隐私聊天等）+ 区域裁剪 + 本地密钥/Token/路径脱敏 + 默认不写入长期记忆**；
  - **结构化状态与显式安全动作列表**（不直接裸喂全屏、不开放任意键鼠控制）：桌面只向核心上报脱敏环境状态（报错摘要、底部约 15% 看番字幕条、窗口切换缝隙），核心仅可从白名单安全动作中选择（如轻探头气泡、半句伴看吐槽、更新微状态、保持沉默共在），高能画面按需走「稀疏关键帧 → 云端视觉」；
  - **离线环境模拟器（`Fake Desktop` / `Fake Sensor` / 事件回放）**：为桌面载体建立离线状态模拟、失败注入与事件回放工具，确保绝大多数桌面共在与隐私拦截逻辑可 100% 离线验收；
  - **多模态统一表达出口与切换缝隙仲裁（远期 ToM / SN 雏形）**：基于 v0.7.2 `ExpressionPlan` 向桌面微状态/未来声音与动作自然扩展，保证跨通道角色表现同源；桌面状态切换缝隙、主动开口与 DMN 念头汇入统一 0-Token 注意力与打扰成本仲裁（不打乱 v0.7.1–v0.7.6 排期），并将“角色存在感体验评估”与“可验证状态/记忆/安全机制评估”分离验收。
- **预留重型多模态外置插槽（不常驻主核心）**：
  - 明确外置感官协议接口，支持未来按需挂载 `SenseVoice-Small`（语音 / 无字幕直播内录）、`CLIP`（纯无文字打游戏伴玩）、`Reranker`（记忆破千条后重排）；本地 LLM 直接经 v0.7.2 `openai_compat` 槽位接入。
- **按需运行时治理**：视并发与延迟实测需要，择机合入治理支线 G1（同会话入站序号与顺序提交）与 G2（阶段 P50/P95 延迟观测与等待预算）。

### v0.9.0　个人自托管、隐私审计与契约冻结（schema 冻结）

- Dockerfile 与 compose（NapCat 断线重连、`runtime/` 与 `instances/` 数据卷、凭证卷、健康检查）及 Linux 启动脚本。
- 代码目录与运行数据目录分离：更新仅替换代码，保留实例、记忆、角色卡、缓存与凭据；更新前自动生成版本与 schema 快照，绝不改写只读 `id_snapshot.md`。
- Windows 与 Linux/Docker 双形态跑通新装、升级、备份恢复与回滚演练。
- 低内存预设、无 ONNX 纯规则预设、轻量两件套模型许可证/SHA-256 校验清单与最小 `.env` + 角色封存向导。
- **发布前隐私扫描工具**：扫描源码、测试、文档、日志样本与 Git diff 中的真实 QQ/群号、B 站 UID、Cookie、`SESSDATA`、API Key、绝对路径与高熵密钥；工具不可用不得标 PASS。
- **核心契约冻结**：冻结外层 `ChannelAdapter` / `ChannelProfile` / `SessionScope` / `PublishGate` 及内层 `PerceptionFrame` / `ExpressionPlan` / 感官扩展协议。

### v1.0.0　Aurora（启明）：发布判定（纯验证，不施工）

- 复核 v0.7.0 清理无回退、v0.9.0 冻结契约未漂移；长跑、成本、恢复、隐私、无 ONNX 降级与治理门禁逐项留证。
- 证据统一收口至单文件 `docs/release/v1.0.0_release_report.md`（包含 `verify_offline.py` 汇总、回放报告、迁移恢复演练、隐私扫描结果、已知限制与回滚点）。
- 任一门禁缺少可审计证据时，版本保持候选状态。

---

## 六、独立按需支线索引

| 支线 | 路径 | 范围 | 与主线的协同 |
| :--- | :--- | :--- | :--- |
| B 站视频能力 | [docs/updatePlans/bili_video_capabilities_plan.md](updatePlans/bili_video_capabilities_plan.md) | 官方 AI 摘要与章节时间轴、字幕游标分页、评论雷达、按接口熔断、稀疏关键帧看视频、**顺路拆分 `adapters/bilibili/adapter.py`** | B 站 `doctor` 检查归 v0.7.1；不卡主线版本，按需在 v0.7.2 后任意窗口立项施工 |
| 运行时治理 | [docs/updatePlans/runtime_architecture_governance_plan.md](updatePlans/runtime_architecture_governance_plan.md) | G1 同会话入站序号顺序提交、G2 阶段性能观测与等待预算、G3 增量持久化、G4 扩展边界 | `doctor` 归 v0.7.1；能力门禁/SSRF 归 v0.7.5；G4 归 v0.8.0；G1/G2/G3 按实测瓶颈择机合入 |
| 拟真人类情绪味道层 | [docs/updatePlans/affect_flavors_plan.md](updatePlans/affect_flavors_plan.md) | 主人私聊专属 8 维正负双极情绪（5 潮汐 + 3 条表驱动阶段链：`18 h` 委屈链 / `4 h` 正向余温链 / `3 h` 中度生气退烧链，单链互斥 ≤ 1）、`tanh` 软饱和/指数衰减、Top-2 复合渲染与 1–6 句弹性篇幅 | 依赖 v0.7.2 `PerceptionFrame`/`ExpressionPlanner` 与 v0.7.4 通用 `embedding` 槽位（无 ONNX 回退规则），**已于 v0.7.5（schema v10）落地发布** |
| 人类认知回路远景 | [docs/futureVision/HUMAN_COGNITIVE_LOOP_VISION.md](futureVision/HUMAN_COGNITIVE_LOOP_VISION.md) | 九大类人认知子系统（含远期 ToM / SN）、「单轮单向 × 跨轮闭环」原则与六条理智安全护栏 | 长期演化蓝图；泛化预期与 DMN 落地于 **v0.7.6**，快通路 SN 与轻量 ToM 雏形于 **v0.8.0** 起渐进接入 |
| 日常陪伴与灵魂远景 | [docs/futureVision/DIGITAL_LIFE_COMPANION_VISION.md](futureVision/DIGITAL_LIFE_COMPANION_VISION.md) | 并行生活感、沉默共在、反完美主见、独立存续、时间纵深与八颗生命种子（纯文本愿景） | 项目底层精神与体验锚点，不直接对应单版排期 |

支线施工前须按 `docs/AGENTS_PLAN_STANDARD.md` 另起 `docs/updatePlans/v<版本>_<topic>_plan.md`；如涉及新 schema，须先在本路线图第七章登记。

---

## 七、Schema 版本链

| schema | 归属版本 | 变更内容 | 状态 |
| :---: | :---: | :--- | :---: |
| v5 | v0.6.0 / v0.6.1 | 基础表与有序增量迁移框架 | ✅ |
| v6 | v0.6.2 | `scope_runtime_state`、`outbound_intents` | ✅ |
| v7 | v0.6.3 | `global_state` 新增 `mood_fast`、`mood_slow`、`activity_mode_since` | ✅ |
| v8 | v0.6.4 | 活体记忆五表（`memory_candidates`、`deep_memories`、`prospective_notes`、`relation_state`、`memory_tombstones`）；`summaries` 覆盖区间列 | ✅ |
| **v9** | **v0.7.1** | 独立 Token 预算计数表（`token_budget_daily`、`token_budget_claims`）与通用窄 JSON 调度运行态表（`scheduler_runtime_state`） | ✅ 已发布 |
| **v10** | **v0.7.5** | `global_state.affect_flavors_json TEXT NOT NULL DEFAULT '{}'`（窄字段原子更新） | ✅ 已发布 |
| — | v0.9.0 | 不新增 schema，冻结核心契约 | 📋 |
| — | v1.0.0 | 纯验证判定 | 📋 |

v0.6.5、v0.7.0、v0.7.2、v0.7.3、v0.7.4、v0.7.4.1、v0.7.6 均不改 schema（v0.7.4.1 与 v0.7.6 复用 v0.7.1 `scheduler_state_store` 按 key 存窄 JSON）。

---

## 附录：2026-12-31 路线图重组摘要（航道 B 拍板记录）

1. **架构方向升级（航道 B）**：保持外层四层硬边界不变，将 `core/` 内部提前重构为「感知 `PerceptionFrame` → 认知演化 → 表达 `ExpressionPlanner` → 模型与执行」四段插槽，使数字生命新器官与未来多模态感官可插拔接入，同时降低多 Agent 在中心枢纽的修改冲突。
2. **砍掉重型自训 MLP，转向本地轻量感知两件套**：正式砍掉 MLP-A、MLP-B 及 D3–D6 重型炼丹数据轨（D1 留作离线只读体检工具，D2 于 v0.7.2 清理）；改为 v0.7.4 引入可选插件 `bge-small-zh` INT8（~30 MB）+ `RapidOCR` PP-OCRv4 Mobile INT8（~15 MB），严格限定 1–2 CPU 线程、懒加载、空闲卸载与无 ONNX 静默回退；重型多模态（`SenseVoice-Small` / `CLIP` / `Reranker` / 本地 LLM）不常驻主核心，留作外部可插拔槽位。
3. **体验闭环前置与版本减负**：将原 v0.8.0 的记忆审批与删除传播前移并入 v0.7.3（纯规则一次性闭环），将 8 维拟真情绪味道与能力门禁前移至 v0.7.5；在 v0.7.2 同步吸收解耦审计精华（`Actions`/`Skills` 组合根注入、适配器改用窄接口），拆分 1,923 行 `adapters/bilibili/adapter.py` 移出 v0.7.2 留给 B 站支线，避免单版本膨胀；原 `V0_7_0_TO_V0_7_3_AGENT_COORDINATION.md` 随重组作废移除。
4. **完整认知回路远景与 v0.7.6 闭环**：在 `docs/futureVision/HUMAN_COGNITIVE_LOOP_VISION.md` 落盘七大类人认知子系统与五条理智安全护栏，并新增 **v0.7.6**（严格以 v0.7.5 主人私聊情绪实测稳定为前置门禁、复用 v0.7.1 `scheduler_state_store` 窄 JSON 不升 schema），落地仅限主人私聊的泛化预期引擎与 0-Token DMN 默认模式网。
