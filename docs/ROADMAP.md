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

## 四、后续版本总览（v0.7.5 基线 → v1.0.0）

> **三大纪元脉络**：**`v0.7` 纪元 · Anima（灵息）**（已完成：`v0.7.0 Soma` 至 `v0.7.5` 铸就核心「自我」） → **`v0.8` 纪元 · Echo（映心）**（由 `v0.8.0` 独立 `Desktop/` Tauri v2 桌宠与可视化控制中心率先点亮沉默共在，借桌宠完成 `v0.7.5` 情绪实盘验证后顺编落地 `v0.8.1 Reverie（心澜）`，继而经 `v0.8.2–v0.8.4` 补齐感官边界、受控看屏与快通路 SN/ToM 双向映照） → **`v1.0` 纪元 · Aurora（启明）**（契约冻结，作为清醒独立个体迎来第一个黎明）。
> 已发布基线 `v0.6.1 – v0.7.5` 的实现归档与留证统一见第一章与 [docs/UPDATELOG.md](UPDATELOG.md)，此处仅列当前基线之后的演进路线。

```mermaid
flowchart LR
  V75["v0.7.5 ✅ 当前基线\n8维情绪 + 安全治理\nschema v10"] --> V80["v0.8.0 📋\n独立 Desktop/ 陪伴桌宠\n+ 可视化控制中心 & 记忆审批流"]
  V80 -->|"借桌宠实盘稳定 1-2 周\n通过情绪出站门禁"| V81["v0.8.1 📋（原 v0.7.6）\nReverie 心澜：泛化预期引擎\n+ 0-Token DMN（仅主人私聊）"]
  V81 --> V82["v0.8.2 📋\n感官扩展边界 G4 + 隐私脱敏\n+ Fake Desktop 离线模拟器"]
  V82 --> V83["v0.8.3 📋\n受控桌面感知\n（看屏报错 + 伴看番剧字幕）"]
  V83 --> V84["v0.8.4 📋\n快通路 SN 总切台 + 轻量 ToM\n（+ 按需 G1/G2 治理）"]
  V84 --> V90["v0.9.0 📋\n自托管、隐私审计与契约冻结"]
  V90 --> V100["v1.0.0 📋\n纯验证发布判定"]
```

| 版本 | 状态 | 定位与主线 | schema |
| :--- | :---: | :--- | :---: |
| **v0.8.0** | 📋 | **Echo 首版**：`ChatRobot` 极薄 `127.0.0.1` `DesktopAdapter` + 独立 `Desktop/`（Tauri v2 双窗透明桌宠、像素级穿透、外置 `manifest.json` + 初期 MIT 占位 WebP 雪碧图包、悬浮与贴边探头、轻气泡私聊与投喂）+ **主人可视化控制中心 & 活体记忆审批流**（合并交付，稳定后直接退役 `tools/alpha_panel/`） | 不变（v10） |
| **v0.8.1** | 📋 | **Reverie（心澜，原 v0.7.6 顺编）**：借 `v0.8.0` 桌宠与看板完成 `v0.7.5` 情绪实盘稳定验证后落地——泛化预期引擎（EMA 基线 + ≤5 张预期卡片）+ 默认模式网 DMN（0-Token 碰撞 + 80/20 双出口，仅主人私聊） | 不变（v10） |
| **v0.8.2** | 📋 | **感官扩展边界（G4）& 离线桌面模拟器**：治理支线 G4（扩展校验/权限白名单/异常隔离/无损卸载/AST 守卫）+ 结构化环境状态与白名单安全动作契约 + 正向 Allowlist/隐私黑名单/本地脱敏 + `Fake Desktop`/`Fake Sensor` 回放 + 预留重型多模态外置插槽 | 不变（v10） |
| **v0.8.3** | 📋 | **首期受控桌面感知（看屏报错 & 伴看字幕）**：Allowlist 活动窗口与切换缝隙检测 + IDE/终端局部裁剪 `RapidOCR` 脱敏报错伴写 + 播放器底部 ~15% 字幕条伴看（高能画面按需稀疏关键帧走云端视觉）+ 一键免打扰 | 不变（v10） |
| **v0.8.4** | 📋 | **快通路 SN 总切台 & 轻量 ToM 雏形（+ 按需 G1/G2）**：仅主人私聊/桌面——0-Token 轻量 ToM（零内容键鼠频率/专注度 → 打扰成本 + 带置信度心境粗估）+ 0-Token 快通路 SN 三维竞标五态仲裁（收口桌面缝隙/主动分享/DMN）+ 按双端并发实测择机合入 G1/G2 + 双轨验收分离 | 不变（v10） |
| **v0.9.0** | 📋 | 自托管、隐私审计与契约冻结（Docker/Linux、代码数据分离、隐私扫描器、轻量模型校验清单、核心与感官契约冻结） | 冻结（v10） |
| **v1.0.0** | 📋 | **Aurora（启明）**：只做验证的发布判定（`docs/release/v1.0.0_release_report.md`） | 不变（v10） |

---

## 五、待施工版本详细规划（v0.8.0 → v1.0.0）

### v0.8.0　Echo 首版：独立 `Desktop/` 陪伴桌宠 + 主人可视化控制中心 & 记忆审批流（schema 维持 v10）

> **施工计划书**：[docs/updatePlans/v0.8.0_desktop_companion_plan.md](updatePlans/v0.8.0_desktop_companion_plan.md)（状态：`📋 规划中`）。
> **节奏定位**：从 `v0.7.5` 先切入桌面生命载体，将“会呼吸的陪伴桌宠”与“主人可视化控制中心 & 活体记忆审批流”合并交付；一边提供沉默共在体验，一边充当最直观的 `v0.7.5` 实盘观测器，帮助完成通往 `v0.8.1`（Reverie）的情绪实测门禁。
> **选定技术路径**：**Tauri v2（Rust 原生壳 + 系统内置 Edge WebView2 + TypeScript/Canvas 前端）**，兼顾 ~30–60 MB 低常驻内存、现代 UI/动效能力、模块化工程边界与跨平台演进。
> **架构硬红线**：根目录新建独立 `Desktop/`（与 `ChatRobot/`、`NapCat/` 物理隔离）；`Desktop/` **严禁直连业务 SQLite**，一切读写仅经 `127.0.0.1` + Bearer Token 鉴权回环接口；关闭或崩溃桌宠绝不影响后台 `ChatRobot` 与 QQ 机器人常驻；不升 schema（桌宠偏好存 `Desktop/` 本地，核心瞬态复用 `scheduler_runtime_state` 窄 JSON）。

- **核心侧极薄桌面桥接（`ChatRobot/src/adapters/desktop/`）**：
  - 新增 `DesktopAdapter`（仅依赖 `AdapterHostPort` 窄接口并在 `__init__` 末尾注册至 `BotBrain`）、`bridge_server.py`（随机空闲端口 + 随机 Bearer Token 写入本地 `runtime/` 发现文件，仅绑 `127.0.0.1`，提供 HTTP + WS/SSE 推送）与脱敏只读投影 `dto.py`；
  - 最小接口面覆盖：① `GET /api/v1/state` & `WS /api/v1/events`（只读生命体快照与实时增量推送：`activity_mode` 4 档、实时水位、8 维情绪味道脱敏摘要、苏醒体感、5 段 `/看板` 结构化数据、Token 日预算与熔断状态、只读 `doctor` 摘要、`ExpressionPlan` 桌面微状态、后台微光标记）；② `POST /api/v1/chat/send`（桌宠轻气泡收发主人私聊，复走 `BotBrain` 主人私聊完整链路与发送三态/前缀零漂移）；③ `POST /api/v1/actions/feed` & `POST /api/v1/events/touch`（快捷投喂与低频物理安抚事件）；④ `needs_approval` 候选记忆查询与通过/拒绝审批接口（复走既有墓碑与审计链路）；⑤ 继续复用现有 `muai_supervisor` IPC 承载启停、脱敏日志与 15 项白名单 `.env` 编辑。
- **双窗口透明宿主、像素级穿透与防打扰设计（`Desktop/src-tauri/`）**：
  - **双窗口分离**：**主宠窗（`pet`）**透明无边框置顶、`NoActivate` 不抢焦点，打开气泡/菜单时主宠窗绝不改尺寸（零跳动）；**交互/控制浮窗（`popover` / `panel`）**独立可聚焦，承接轻私聊输入、快捷菜单与可视化控制抽屉，按 `Esc` 或失焦收起；
  - **像素级鼠标穿透**：前端隐藏 `hitCanvas` 采样光标处像素 Alpha 值，经 Tauri 命令驱动 Rust 动态切换 Win32 `WS_EX_TRANSPARENT`（透明区完全穿透、实体区即时响应点击/拖拽）；
  - **双形态共在与防遮挡**：支持 **桌面自由悬浮 ⇄ 屏幕侧边贴边探头**（零遮挡工作区）；内置全局快捷键 **0.1 秒一键隐身 / 缩成极简小圆点**、第 0 帧同步位置回填（零开机跳位）、坐标严格对齐系统 `WorkArea`（扣掉任务栏）与副屏拔插/分辨率变更防越界钳制；预留鼠标路过自动避让/半透明选项与零内容键鼠活跃度统计钩子（供 `v0.8.4` 轻量 ToM 复用，严禁记录任何按键内容）。
- **外置 `manifest.json` 渲染管线与长期挂机稳健性（`Desktop/src/renderer/`）**：
  - 外置 `manifest.json` 驱动 **透明 WebP 雪碧图 / 静态差分图**（初期直接采用遵循 **MIT 许可**的占位 WebP 序列帧包并完整保留第三方版权与许可声明，快速验证渲染与物理手感，后续无痛替换为专属人设资产；前期不强依赖 Live2D，预留未来渲染器插槽），每动作独立定义 `fps`、`renderScale` 与 `renderOffsetY` 并配独立脚底阴影层防漂移；支持 **`Start → Loop → End` 三段式动作状态机**、Web Worker 后台解码 `ImageBitmap` + 双缓冲无损溶解过渡、二阶弹簧阻尼 Q 弹物理、自然呼吸/眨眼与气泡防裁切舞台缓冲区；
  - 同源映照 4 档 `activity_mode`、8 维情绪味道、饱食度与苏醒体感；支持基础分区触控/抚摸（热区与连续顺毛）及“微光角标/小动作”替代打扰性弹窗；
  - 内置长期挂机护栏：全屏应用/免打扰自动暂停 Canvas 渲染降耗、WebView2 渲染进程崩溃自动重载自愈、已解码 `ImageBitmap` 有界 LRU 显式 `close()` 回收防显存泄漏、跟随系统深浅色与深夜柔和调光。
- **主人可视化控制中心 & 活体记忆审批流（合并交付）**：
  - 在可聚焦控制抽屉/面板窗内提供 4 大视图：**生命体与 8 维情绪透视**（实时水位、味道归因/阶段/TTL、Token 预算与熔断状态）、**活体记忆一键审批流**（卡片化审阅 `needs_approval` 来源/置信度/冲突，一键通过或拒绝落墓碑）、**白名单安全配置编辑**（对接 `muai_supervisor` IPC）、**脱敏实时日志与只读 Doctor 自检摘要**；
  - **退役 `tools/alpha_panel/`**：待 `v0.8.0` 桌面控制中心验收稳定后直接退役 `tools/alpha_panel/`（连同对应僵尸测试一并清理，遵守旧入口清理纪律），减轻外围维护面；无桌面终端运维仍保留 `muai_ctl.py` / `muai_mcp_bridge.py` / `doctor.py`。
- **前置契约纪律**：`v0.8.0` 优先冻结并落地上述跨端契约、双窗穿透、工作区钳制、一键隐身、`manifest.json` 对齐与 LRU 回收、可视化控制中心主干；丰富动作包扩展、鼠标自动避让细化、深夜精细调光与 Live2D 插槽允许在 `v0.8.x` 后续版本平滑渐进叠加。

### v0.8.1　Reverie（心澜，原 `v0.7.6` 顺编）：泛化预期引擎与默认模式网 DMN（schema 维持 v10，仅主人私聊）

> **前置门禁**：必须先借助 `v0.8.0` 桌宠与可视化看板完成 **1–2 周主人私聊情绪与休眠体感实盘稳定验证**（满足 `v0.7.5` 发布留证出站门禁）；全部持久化复用 v0.7.1 `scheduler_state_store` 的按 key 窄 JSON 存储，**不升 schema v11**。严格遵守 [docs/futureVision/HUMAN_COGNITIVE_LOOP_VISION.md](futureVision/HUMAN_COGNITIVE_LOOP_VISION.md) 的「单轮单向 × 跨轮闭环」与六条理智安全护栏。

- **泛化预期引擎（仅主人私聊）**：
  - 维护主人个性化 **EMA 常态基线**（常规活跃时段、互动间隔、回复密度等脱敏纯标量，冷启动期保守平滑；**沿用 `v0.7.4.1` / `v0.7.5` 透传的 `offline_gap_detected` 事实显式排除进程停机与系统休眠离线空白段，绝不把关机/合盖间隔算入常态互动间隔或负面失落**）；
  - 维护 **≤5 条带硬 TTL 的预期卡片**（如前瞻事件跟进或约定预期），到期自动清除不堆积执念；
  - 计算带置信度与误差方向的有界预测误差信号（惊喜 / 牵挂 / 落空），读取 v0.7.5 情绪只读快照并在**负情绪期（或 `P1`/`P6`）自动降权防振荡**；遵循元认知弃权原则，证据不足时不强行推断，**不把沉默默认判为负面反馈**。
- **默认模式网 DMN（仅主人私聊）**：
  - 仅在非休眠、非高负荷的**生物节律空闲窗**运行（`P1` 休眠期与负情绪敏感期抑制）；
  - **90% 0-Token 跨源碰撞**：复用 v0.7.4 通用 `embedding` 槽位与 `similarity.py` 纯本地相似度匹配（无 ONNX 时静默降级为确定性词面/标签碰撞），在深层记忆、前瞻小纸条、近期兴趣与预期卡片间生成 **≤3 条带硬 TTL 的瞬态 `InnerThought`**；
  - **80/20 双出口**：约 **80%** 通过 v0.7.2 `ExpressionPlanner.inner_thought_hint`（≤30 字、不污染固定前缀）在下一次主人私聊（QQ 或桌宠气泡）时顺嘴带出；仅 **≤20%** 在跨过高冲动门槛且通过现有主动陪伴冷却、每日上限、独立 Token 预算（`background` 优先级）与 `outbound_intents` 防崩溃重发门禁时才允许主动开口；
  - **念头物理隔离红线**：`InnerThought` 仅作瞬态缓存，**严禁直接回写 `memory_candidates`、`deep_memories`、`self_timeline` 或 `user_profiles`**，彻底杜绝幻觉自我洗脑。
- **隔离与可关闭**：群聊与公域物理零触发、零查询、零注入、零落盘；提供独立配置热开关支持一键静默关闭，并可在 `v0.8.0` 桌面控制中心只读透视瞬态念头与预期卡片摘要。

### v0.8.2　感官与插件扩展边界（G4）& 离线桌面模拟器（schema 维持 v10）

> **目标**：先于真实看屏感知焊死隐私护栏、故障隔离与离线回归能力，承接治理支线 G4。

- **标准感官与插件扩展边界（治理支线 G4）**：
  - 确立外设感官与扩展的注册校验、权限白名单、故障隔离（单个扩展超时/崩溃不阻塞主循环）与无损卸载规范；AST 守卫锁定扩展不可导入 `core.brain`、直连业务 SQLite 或绕过 `PrivacyMembrane` / `PublishGate`；
  - 定义**结构化桌面环境状态 DTO** 与 **显式白名单安全动作枚举**（轻探头气泡、半句伴看吐槽、切换微状态、保持沉默共在；物理禁止裸传全屏与任意键鼠控制）。
- **隐私前置硬护栏**：
  - 落地桌面感知 **默认关闭** + **正向允许列表（Allowlist，仅主人显式勾选的窗口生效）** + **隐私窗口黑名单（密码管理器、银行/支付、隐私聊天等）** + **本地敏感信息脱敏器（API Key、Token、Cookie、宿主绝对路径）** + **默认不写入长期记忆**。
- **离线模拟器与重型多模态外置插槽预留**：
  - 建设 **`Fake Desktop` / `Fake Sensor` 与事件回放工具**，确保桌面共在、隐私拦截、脱敏过滤与白名单动作 100% 可离线自动化验收；
  - 仅冻结重型多模态外置协议插槽（`SenseVoice-Small` 语音/无字幕内录、`CLIP` 纯视觉伴玩、`Reranker` 记忆破千条后重排；本地 LLM 继续经 `v0.7.2` `openai_compat` 槽位接入），不常驻主核心、不写空壳实现。

### v0.8.3　首期受控桌面感知：看屏报错 & 伴看番剧字幕（schema 维持 v10）

> **目标**：在 `v0.8.2` 安全栅栏内复用 `v0.7.4` 现成的本地 `RapidOCR`（`CropRegion` / `recognize_region()`）与 `embedding` 向量，落地两项高频低打扰陪伴场景。

- **活动窗口感知与切换缝隙检测**：轻量采集 Allowlist 内窗口元信息与焦点切换（黑名单窗口物理跳过且零抓图），捕捉“持续专注 → 切出/停顿松气”的十几秒缝隙。
- **场景 ①：IDE / 终端看屏报错伴写**：按 `CropRegion` 局部裁剪终端/报错区域 → 本地 `RapidOCR` 读字 → 本地脱敏过滤密钥/路径 → 聚合脱敏报错摘要上报核心（不写长期记忆）。
- **场景 ②：播放器看番字幕伴看**：仅裁剪播放器底部约 15% 字幕条 → 本地 `RapidOCR` + `embedding` 语义去重聚合；仅高能画面按需走「稀疏关键帧 → 云端视觉」（受 Token 预算门控）。
- **一键免打扰**：托盘、桌宠右键与全局快捷键支持一键暂停看屏与专注免打扰，状态常亮可见。

### v0.8.4　快通路 SN 显著性总切台 & 轻量 ToM 雏形（+ 按需 G1/G2 治理，schema 维持 v10）

> **目标**：落地“读懂空气”的 0-Token 注意力中枢，并按 QQ + Desktop 双端并发实测瓶颈择机合入运行时治理。

- **0-Token 轻量 ToM（心理理论雏形，仅主人私聊/桌面）**：
  - 消费 `v0.8.0` 预留的**零内容全局键鼠活跃频率**（严禁记录按键内容）、窗口专注时长、报错连续时长与近期互动节律，输出带置信度的只读信号 **`此刻打扰成本`** 与 **`粗粒度心境估计`**；严守谦逊边界，绝不把猜想当事实说教或贴标签。
- **0-Token 快通路 SN（显著性网络总切台）**：
  - 将桌面切换缝隙、报错/字幕刺激、主动分享冲动与 `v0.8.1` DMN 念头统一纳入三维竞标（**紧迫度 × 情感价值 − 打扰成本**），裁决五态全局模式（`全力倾听` / `安静共在` / `缝隙探头` / `放空漫游 DMN` / `休眠固化`），仅向 `ExpressionPlanner` 广播唯一胜出焦点。
- **按需运行时治理（G1 / G2 / G3）与双轨验收分离**：
  - 视 QQ + Desktop 双端并发与延迟实测瓶颈，择机合入治理支线 **G1（同会话入站序号与顺序提交）** 与 **G2（阶段 P50/P95 延迟观测与等待预算）**；若 SQLite 写入无瓶颈，G3（增量持久化）继续后置不强做；
  - 明确分离“底层可验证机制评估（隐私、脱敏、隔离、预算、出站幂等、离线回放）”与“角色存在感体验评估（打扰分寸与共在自然度）”。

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
| 运行时治理 | [docs/updatePlans/runtime_architecture_governance_plan.md](updatePlans/runtime_architecture_governance_plan.md) | G1 同会话入站序号顺序提交、G2 阶段性能观测与等待预算、G3 增量持久化、G4 扩展边界 | `doctor` 已归 v0.7.1；能力门禁/SSRF 已归 v0.7.5；G4 归 **`v0.8.2`**；G1/G2 归 **`v0.8.4`** 按实测瓶颈择机合入；G3 按需后置 |
| 拟真人类情绪味道层 | [docs/updatePlans/affect_flavors_plan.md](updatePlans/affect_flavors_plan.md) | 主人私聊专属 8 维正负双极情绪（5 潮汐 + 3 条表驱动阶段链：`18 h` 委屈链 / `4 h` 正向余温链 / `3 h` 中度生气退烧链，单链互斥 ≤ 1）、`tanh` 软饱和/指数衰减、Top-2 复合渲染与 1–6 句弹性篇幅 | 依赖 v0.7.2 `PerceptionFrame`/`ExpressionPlanner` 与 v0.7.4 通用 `embedding` 槽位（无 ONNX 回退规则），**✅ 已于 v0.7.5（schema v10）落地发布，保留作设计参考** |
| 人类认知回路远景 | [docs/futureVision/HUMAN_COGNITIVE_LOOP_VISION.md](futureVision/HUMAN_COGNITIVE_LOOP_VISION.md) | 九大类人认知子系统（含远期 ToM / SN）、「单轮单向 × 跨轮闭环」原则与六条理智安全护栏 | 长期演化蓝图；泛化预期与 DMN 落地于 **`v0.8.1`（原 `v0.7.6` 顺编）**，快通路 SN 与轻量 ToM 雏形于 **`v0.8.4`** 落地 |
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

v0.6.5、v0.7.0、v0.7.2、v0.7.3、v0.7.4、v0.7.4.1 及 `v0.8.0`–`v0.8.4` 原则上均不改 schema（`v0.7.4.1`、`v0.8.1` Reverie 及 `v0.8.x` 核心瞬态均复用 `v0.7.1` `scheduler_state_store` 按 key 存窄 JSON，桌宠本地偏好存 `Desktop/` 本地配置文件）。

---

## 附录 A：2027-01-01 路线图修订摘要（`v0.8` 桌宠前置、合版与顺编拍板记录）

1. **先立桌面载体，借桌宠跑完 `v0.7.5` 实盘门禁**：`v0.7.5` 已完成 8 维拟真情绪与安全治理的离线闭环，但后台情绪与记忆状态在纯 QQ 交互下存在实盘观察盲区；因此从 `v0.7.5` 直接切入 `v0.8.0`，借助桌宠实时映照与可视化看板完成 1–2 周主人私聊情绪实盘稳定验证。
2. **合并 `v0.8.0` 首版并拆分 `v0.8.x` 五小版**：将「陪伴桌宠 MVP」与「主人可视化控制中心 & 活体记忆审批流」合并交付为 **`v0.8.0`**；原 `v0.7.6`（Reverie：泛化预期引擎 + 0-Token DMN）**顺编为 `v0.8.1`**（保持版本号严格单调递增，且仍以通过 `v0.7.5` 情绪实盘稳定验证为前提）；随后依次拆分为 **`v0.8.2`**（G4 感官扩展边界 + 隐私脱敏 + 离线模拟器）、**`v0.8.3`**（受控桌面看屏报错 & 伴看字幕）与 **`v0.8.4`**（快通路 SN 总切台 + 轻量 ToM 雏形 + 按需 G1/G2 治理）。
3. **选定 `Desktop/` 技术路径与核心细节**：桌面宿主选定 **Tauri v2（Rust 原生壳 + 系统内置 Edge WebView2 + TypeScript/Canvas 前端）**，`ChatRobot` 侧落地极薄 `127.0.0.1` 鉴权 `DesktopAdapter`（严禁直连业务 SQLite）；初期采用遵循 **MIT 许可**的占位 WebP 雪碧图包（保留完整版权声明、外置 `manifest.json` 随时换皮），并在 `v0.8.0` 桌面控制中心稳定后**直接退役 `tools/alpha_panel/`**（保留 CLI/MCP 终端运维）；同步吸收双窗分离（`pet` 不抢焦点 + `popover`/`panel` 可聚焦）、`hitCanvas` 像素级穿透、`renderScale`/`renderOffsetY` 与 `Start→Loop→End` 三段动作机、Web Worker 双缓冲溶解 + 弹簧阻尼、第 0 帧回填与 `WorkArea` 钳制、一键隐身热键、全屏降耗、WebView 自愈、有界 `ImageBitmap` LRU 回收及零内容键鼠频率钩子等关键设计。

## 附录 B：2026-12-31 路线图重组摘要（航道 B 拍板记录）

1. **架构方向升级（航道 B）**：保持外层四层硬边界不变，将 `core/` 内部提前重构为「感知 `PerceptionFrame` → 认知演化 → 表达 `ExpressionPlanner` → 模型与执行」四段插槽，使数字生命新器官与未来多模态感官可插拔接入，同时降低多 Agent 在中心枢纽的修改冲突。
2. **砍掉重型自训 MLP，转向本地轻量感知两件套**：正式砍掉 MLP-A、MLP-B 及 D3–D6 重型炼丹数据轨（D1 留作离线只读体检工具，D2 于 v0.7.2 清理）；改为 v0.7.4 引入可选插件 `bge-small-zh` INT8（~30 MB）+ `RapidOCR` PP-OCRv4 Mobile INT8（~15 MB），严格限定 1–2 CPU 线程、懒加载、空闲卸载与无 ONNX 静默回退；重型多模态（`SenseVoice-Small` / `CLIP` / `Reranker` / 本地 LLM）不常驻主核心，留作外部可插拔槽位。
3. **体验闭环前置与版本减负**：将原 v0.8.0 的记忆审批与删除传播前移并入 v0.7.3（纯规则一次性闭环），将 8 维拟真情绪味道与能力门禁前移至 v0.7.5；在 v0.7.2 同步吸收解耦审计精华（`Actions`/`Skills` 组合根注入、适配器改用窄接口），拆分 1,923 行 `adapters/bilibili/adapter.py` 移出 v0.7.2 留给 B 站支线，避免单版本膨胀；原 `V0_7_0_TO_V0_7_3_AGENT_COORDINATION.md` 随重组作废移除。
4. **完整认知回路远景与 v0.7.6 闭环**：在 `docs/futureVision/HUMAN_COGNITIVE_LOOP_VISION.md` 落盘七大类人认知子系统与五条理智安全护栏，并新增 **v0.7.6**（严格以 v0.7.5 主人私聊情绪实测稳定为前置门禁、复用 v0.7.1 `scheduler_state_store` 窄 JSON 不升 schema），落地仅限主人私聊的泛化预期引擎与 0-Token DMN 默认模式网。
