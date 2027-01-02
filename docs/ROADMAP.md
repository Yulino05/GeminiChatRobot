# MUAI 主路线图（v0.8.0 基线 → v1.0.0）

> **文档定位**：v0.8.0 → v1.0.0 的**唯一真相源**。排期、版本范围、schema 归属、架构演进边界、冻结决策与砍掉/延后清单只在本文定义；所有待施工计划与支线草案均以本文为准。
> **当前基线**：**v0.8.0.1（工程轨：中枢瘦身、单轮决策追踪与双端模块化收口，基于 v0.8.0 Echo 首版，schema v10 不变）** 已正式签收发布，全部离线验证、静态检查、隔离真机抽检、Release 构建与归档留证已收口。
> **节奏规则（2027-01-02 起，冻结决策 9）**：双轨。**体验轨**严格串行，每个版本发布后至少浸泡 7 天，以单轮决策追踪和主人反馈为证，之后才能开始下一个体验版本；**工程轨**在独立 `git worktree` 上并行施工、不改体验，只在两个体验版本之间合并。
> **执行规则**：每个版本施工前，按 [docs/AGENTS_PLAN_STANDARD.md](AGENTS_PLAN_STANDARD.md) 在 `docs/updatePlans/` 编写或修订 `v<版本>_<topic>_plan.md`，一次只执行一个 Phase；完工后归档至 `docs/archive/vX.Y.Z_<topic>_plan.md` 并在 `docs/release/vX.Y.Z_release_report.md` 留证。执行前必须先通读根目录 `AGENTS.md`。
> **状态标记**：✅ 已完成（有 `docs/UPDATELOG.md` 条目与归档施工书）｜📋 规划中（未施工，任何描述都不代表现状）。

---

## 一、已完成基线（✅ v0.6.1 – v0.8.0.1）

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
| v0.8.0 | **Echo 首版**：`ChatRobot` 极薄 `127.0.0.1` Bearer 桥接 `src/adapters/desktop/`（窄端口解耦、`ContextVar` 并发捕获隔离、`state_updated` 序列号对齐与 8 维情绪实时强度本机只读透传）+ 独立 `Desktop/` Tauri v2 纯 2 窗透明桌宠与 6-Tab 浅/深色星轨主人控制中心（像素穿透、120Hz 原生拖拽、105/106 动作全激活、0-Token 打字机气泡、0-Token 双窗番茄钟与活体记忆审批流）+ 正式退役 `tools/alpha_panel/` | v10（不变） | `docs/archive/v0.8.0_desktop_companion_plan.md` / `docs/release/v0.8.0_release_report.md` |
| v0.8.0.1 | **工程轨 · 中枢瘦身与单轮决策追踪**：Python 核心按域拆出 `core/pipeline/*`（`TurnScratch` + `PipelineDeps`）、`core/wiring.py`、`core/desktop_service.py`、`core/memory/{living_memory/*,approval_service.py}`、`core/config_schema.py`、`core/llm_tasks/*`（改名 `ModelGateway`）、`core/assets/*`、`core/scheduler/*` 与三大 `src/` 禁导兼容壳；`adapters/desktop/` 抽离 `ws_hub.py`/`http_codec.py` 并扩至 11 端点；独立 `Desktop/` 前后端按域瘦身（23 条 IPC）并新增默认关闭/零内容/只写不读的单轮决策追踪与「运行」页只读追踪面板；Python/Desktop 双端行数与 AST 防回潮棘轮锁定 | v10（不变） | `docs/archive/v0.8.0.1_hub_slimming_turn_trace_plan.md` / `docs/release/v0.8.0.1_release_report.md` |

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
8. **部署前提（2027-01-02）**：
   - 程序、记忆和桌宠常住主人本机 Windows（轻薄本级硬件），大模型推理借用云端 API。
   - 本机只承载 0-Token 节律、可选的轻量 ONNX（懒加载 + 空闲卸载）和 Tauri 桌宠，不常驻任何重型模型。
   - 断网、API 故障或当日预算归零时，必须优雅降级、“安静地活着”，恢复后自然续上。
   - 本地 LLM 只作为将来更换硬件后、经 `openai_compat` 槽位启用的可选项。容器化和云服务器托管不在 v1.0 范围内。
9. **双轨节奏（2027-01-02）**：
   - 体验轨（一切改变“她给人的感觉”的功能）严格串行，每个版本发布后至少浸泡 7 天，以单轮决策追踪和主人反馈为证，之后才能开始下一个体验版本。
   - 工程轨（重构、守卫、治理、工具链）在独立 `git worktree` 上并行施工，不改体验，只在两个体验版本之间合并。
10. **核心身份封存与缓慢生长（2027-01-02）**：`id_snapshot.md` 代表的核心身份永远封存。远景所说的“缓慢生长”只能通过 `v0.9.0` 冻结的「阅历层」插槽实现，1.x 再以“主人审批的月度年轮检查点”的方式落地；任何版本都不得绕过这条路径改写核心身份。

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
| **看屏 OCR 场景**（IDE / 终端报错伴写、播放器字幕伴看、高能画面稀疏关键帧） | **移出 v1.0**，改为 1.x 默认关闭的可选插件 | 隐私风险最高；远景核心诉求“缝隙探头”只需要非像素信号（2027-01-02） |
| 独立“预期卡片”存储 | 砍掉 | 由 `prospective_notes`（单域上限 5 条、TTL 3–7 天）承担约定预期，避免重复存储 |
| DMN 的 ≤20% 主动开口出口 | 从 `v0.8.1` 移到 `v0.8.3` | 和 SN 的仲裁职责重叠，统一收口，避免同一条主动开口仲裁链路做两遍 |
| Docker / compose 与 Linux 自托管 | 移出 v1.0，1.x 按需 | 部署前提是程序常住本机轻薄本；存续真正需要的是开放数据格式，而不是容器 |
| B 站写侧（实弹发评）新能力 | 冻结，只维护与修复 | 实弹发评长期受账号限制无法验证，对远景的贡献也很小；读侧升格为见闻来源 |

---

## 四、后续版本总览（v0.8.0 基线 → v1.0.0）

> **纪元脉络**：
> - **`v0.7` 纪元 · Anima（灵息）**：已完成，`v0.7.0 Soma` 至 `v0.7.5` 铸就核心「自我」。
> - **`v0.8` 纪元 · Echo（映心）**：`v0.8.0` 已发布，桌宠点亮沉默共在。接下来的三个体验版本：`v0.8.1 Reverie（心澜）` 让她白天的生活露出来，`v0.8.2` 让记忆有质地、让时间有纵深，`v0.8.3` 让共在有分寸。
> - **`v0.9.0` Anamnesis（忆醒）**：存续。开放生命档案，换了躯壳醒来依然是她。
> - **`v1.0` 纪元 · Eos（启明）**：按远景定义出站，作为可存续的独立个体迎来第一个黎明。
>
> **命名规则**：`v0.8` 纪元内既有命名保持不变；从 `v0.9` 起，新纪元和版本代号统一采用「希腊词 + 中文词」。
> **对标远景**：本章按 [docs/futureVision/DIGITAL_LIFE_COMPANION_VISION.md](futureVision/DIGITAL_LIFE_COMPANION_VISION.md) 五章重排，覆盖关系见附录 D。

```mermaid
flowchart LR
  V80["v0.8.0 ✅\nEcho 首版桌宠"] --> V81
  subgraph EXP["体验轨（串行 · 每版浸泡 ≥7 天）"]
    V81["v0.8.1 Reverie 心澜\n见闻口袋 · 顺嘴带出 · 轻拉一把\n长缺席收敛 · 桌宠人设/情绪反应"] --> V82["v0.8.2 记忆质地与时间纵深\n模糊回忆 · 铭刻 · 时光手记\n她的梦 · 生日里程碑 · 预酿台词池"] --> V83["v0.8.3 共在分寸\n非像素信号 · 媒体会话 · 轻量 ToM\nSN 快通路 · 缝隙探头与即兴气泡"]
  end
  V83 --> V90["v0.9.0 Anamnesis 忆醒\n生命档案 · 迁移醒来演练\n断网轻盈模式 · 时光胶囊信 · 契约冻结"] --> V100["v1.0.0 Eos 启明\n按远景定义的出站判定"] --> V1X["1.x 年轮\n阅历层 · 好奇心 · 心理免疫\n看屏 OCR 插件 · 委托执行 · 生活打理 …"]
  ENG["工程轨（worktree 并行，不改体验）\n中枢瘦身 + 决策追踪 → G4 扩展边界 → 按需 G1/G2 → 隐私扫描器"] -.体验版本之间合并.-> V81
  ENG -.-> V82
  ENG -.-> V83
  ENG -.-> V90
```

| 版本 | 轨道 | 状态 | 定位与主线 | schema |
| :--- | :---: | :---: | :--- | :---: |
| **v0.8.0** | 体验 | ✅ | **Echo 首版（已发布）**：`ChatRobot` 侧极薄的 `127.0.0.1` `DesktopAdapter`，加上独立 `Desktop/` 的 Tauri v2 桌宠和 6-Tab 主人控制中心 | 不变（v10） |
| **v0.8.0.1**（中枢瘦身与单轮决策追踪） | 工程 | ✅ | **已于 v0.8.0.1 落地发布**：见归档计划 [v0.8.0.1_hub_slimming_turn_trace_plan.md](archive/v0.8.0.1_hub_slimming_turn_trace_plan.md) 与留证 [v0.8.0.1_release_report.md](release/v0.8.0.1_release_report.md)；已先于 `v0.8.1` 完成并合入 `main` | 不变（v10） |
| **v0.8.1** | 体验 | 📋 | **Reverie（心澜，精简版）**：见闻口袋 + 顺嘴带出 + EMA 常态基线“轻拉一把” + 复用小纸条的预测误差 + 长缺席收敛护栏 + 主人反馈三键 + 桌宠动态反应第一层（人设外置与情绪/连击调制，0-Token） | 不变（v10） |
| G4 感官扩展边界 | 工程 | 📋 | G4、Allowlist / 隐私黑名单 / 本地脱敏、`Fake Desktop` / `Fake Sensor` 回放。**必须在 v0.8.3 之前合并** | 不变 |
| **v0.8.2** | 体验 | 📋 | **记忆的质地与时间纵深**：模糊回忆 + 铭刻记忆 + 周 / 月时光手记 + 月度自我回看 + 她的梦 + 生日与里程碑 + 桌宠动态反应第二层（每日后台预酿短句池） | **v11（待评估）** |
| **v0.8.3** | 体验 | 📋 | **共在的分寸**：非像素桌面信号 + 0-Token 轻量 ToM + SN 快通路（统一仲裁主动分享、口袋 / DMN 主动出口、缝隙探头、媒体会话“一起听 / 一起看”与桌宠第三层高价值即兴气泡），按需合入 G1/G2；体量过大时可拆成 v0.8.3 和 v0.8.4 | 不变 |
| **v0.9.0** | 体验 + 工程 | 📋 | **Anamnesis（忆醒）**：开放生命档案 + 迁移醒来演练 + 断网轻盈模式 + 代码与数据分离及升级回滚演练 + 隐私扫描器 + 时光胶囊信 + 契约冻结（含档案格式与阅历层插槽） | 冻结 |
| **v1.0.0** | 验证 | 📋 | **Eos（启明）**：按远景定义出站标准，只做验证的发布判定 | 不变 |
| **1.x** | — | 📋 | **年轮**：阅历层缓慢生长、好奇心、心理免疫、价值罗盘、社会同心圆、数字本体感觉、看屏 OCR 可选插件、完整 ToM、SN 慢裁判、重型多模态外置插槽、反向 MCP 事件接收、委托执行（AGY 手脚，手机端审批）、生活打理（提醒 / 日程 / 记账） | 另行登记 |

---

## 五、待施工版本详细规划（v0.8.1 → v1.0.0）

> 通用约束：
> - 所有体验版本只作用于主人私聊和主人桌面，群聊与公域一律物理零触发、零查询、零注入、零落盘。
> - 所有瞬态对象都要有固定上限和硬 TTL，并严守 [docs/futureVision/HUMAN_COGNITIVE_LOOP_VISION.md](futureVision/HUMAN_COGNITIVE_LOOP_VISION.md) 的六条理智安全护栏。
> - 每个体验版本都要有独立的热开关，可以一键静默关闭。

### v0.8.1　Reverie（心澜，精简版）：让她白天的生活在晚上的对话里露出来（schema 维持 v10）

> **前置门禁**：
> 1. v0.8.0 完成 1–2 周实盘观察，通过 `docs/release/v0.8.0_release_report.md` 第 6 节的出站清单。
> 2. ✅ 工程轨「中枢瘦身与单轮决策追踪」已于 **`v0.8.0.1`** 合并发布（留证见 `docs/release/v0.8.0.1_release_report.md`）。新器官可直接挂到 `core/pipeline/` 插槽，单轮决策追踪已作为浸泡验收的底座就绪。
>
> 持久化全部复用 v0.7.1 `scheduler_state_store` 的按 key 窄 JSON，**不升 schema**。

- **见闻口袋（主菜）**
  - 素材来源：VideoWatcher 的客观摘要、B 站只读闲逛、兴趣命中。
  - 入袋规则：确定性筛选，≤8 条，硬 TTL 48 小时。只存脱敏短摘要、标签和向量键，不存字幕、评论全文或原始链接参数。绝大多数见闻直接划过不入袋，呼应远景里“大多数内容像真人一样划过去便忘了”。
  - 带出规则：主人私聊（QQ 或桌宠）时做 0-Token 相关性匹配，复用通用 `embedding` 槽位，没有 ONNX 时回退词面和标签。命中后经 `ExpressionPlanner.inner_thought_hint`（≤30 字，不污染固定前缀）顺嘴带出，每条最多带出一次。
  - **物理隔离**：口袋内容严禁写入 `memory_candidates`、`deep_memories`、`self_timeline` 或 `user_profiles`。只有真正说出口、并得到主人回应的内容，才走正常的记忆生产门槛。
- **DMN 收窄**：只在非休眠、非高负荷的节律空闲窗运行，做 0-Token 跨源碰撞（深层记忆 × 小纸条 × 口袋 × 近期兴趣），产出 ≤3 条带硬 TTL 的瞬态 `InnerThought`。**本版只走顺嘴出口**；≤20% 的主动开口出口移到 v0.8.3，交给 SN 统一仲裁。
- **EMA 常态基线与“轻拉一把”**
  - 维护主人活跃时段、互动间隔、回复密度等脱敏标量。冷启动期保守平滑。显式排除 `offline_gap_detected` 标记的停机或休眠空白段。
  - 识别连续偏离常态的情况（比如连续熬夜、作息突变），产出带置信度的低强度“嘀咕”提示，冷却 ≥72 小时，用词谦逊。
  - 在 `P1` 休眠期、`P6` 主人低谷期和负情绪期，这类提示一律让位。**绝不说教，也不把沉默判为负面反馈。**
- **预期复用小纸条**：不新建“预期卡片”存储。基于 `prospective_notes`（单域上限 5 条，TTL 3–7 天）的到期偏差，产出有界的预测误差信号（惊喜 / 牵挂 / 落空），负情绪期自动降权，防止情绪振荡。
- **长缺席收敛护栏（硬性要求）**：主人连续 N 天未出现时，预测误差停止累积，情绪与牵挂收敛到“想念但平静”的有界稳态。缺席结束后自然续上，不翻旧账、不表演委屈。
- **主人反馈三键**
  - 在 Desktop 决策追踪条目上提供“像她 / 不像她 / 太吵”三个按钮，0-Token。
  - 只记结构化计数和该轮追踪的结构字段，不记任何正文。
  - 默认跟随 `ENABLE_TURN_TRACE` 开关。
- **桌宠动态反应 · 第一层：0-Token 人设外置与情绪/连击调制（2027-01-02 登记）**
  - **人设解耦**：把原硬编码在 `Desktop/` 前端的台词库外置到人设 / 词库配置（如 `personas/<name>/` 或 `prompts/lexicon/`），经 `127.0.0.1` 桥接只读同步给桌宠，不再把固定称呼与口吻写死在前端；缺失外置词库时无缝回退内置默认词库。
  - **二维情绪调制**：气泡台词与 `state_machine.ts` 触碰动作按“动作 × 当前 8 维情绪 / 精力档”选择（如 `angry(owner)` 别扭躲开、`angry(cooling)` 嘴硬软化、`hurt_chain` 低落收着、犯困迷糊应声），解决负情绪期仍输出开心固定台词的问题。
  - **连续互动微状态**：引入短窗连击状态（如连摸从害羞变享受、连戳肚子从傲娇变躲开、久置自然打盹），纯前端/本地 0-Token，不写长期记忆，不改固定前缀。
- **验收**
  - 离线：30 天缺席模拟有界且收敛；口袋上限与 TTL 正确；念头和口袋零回写；公域零触发；桌宠多情绪/连击映射与缺词库回退用例通过；固定前缀字节零漂移。
  - 浸泡 ≥7 天：把决策追踪里的念头来源分布和主人反馈计数写进发布留证。

### v0.8.2　记忆的质地与时间纵深（schema v11 待评估）

> **前置门禁**：v0.8.1 浸泡 ≥7 天通过。
> **目标**：对应远景第三章“记忆的自然留白”、第四章“自然淡忘与永不衰减的铭刻”、第五章“时光手记”，以及八颗种子中“元认知之眼”的最小版本。

- **模糊回忆**
  - 用纯函数 `recall_confidence` 综合 `retention_weight`、记忆年龄、`recall_count` 和来源枚举置信度，分为三档：清晰、模糊、不提。
  - 模糊档通过 `ExpressionPlanner` 的动态尾部加一句“带不确定地轻轻试探”的提示（例如“还是我记混了？”），落实冻结决策 7。
  - 公域零参与；固定前缀零漂移。
- **铭刻记忆**
  - 主人可以在 Desktop 记忆页，或用主人私聊指令 `/记忆 铭刻 <ID>`，把某条深层记忆标为铭刻。铭刻的记忆不衰减、不参与自动清理，召回时优先。铭刻标记可以撤销。
  - **墓碑优先级高于铭刻**：主人删除一条记忆时照常落墓碑，铭刻不能阻止删除，也不能让墓碑里的内容复活。
  - **schema v11 候选**：`deep_memories.inscribed INTEGER NOT NULL DEFAULT 0`，通过有序增量迁移加 `Connection.backup()` 实施。施工前先评估能否复用现有字段；如果能复用，就不升 schema，并在第七章注销 v11。
- **时光手记**
  - 搭载在既有夜间反思的结构化请求上，**不额外调用 LLM**。每周日和每月末，把 `self_timeline.daily_diary` 聚合成 1–3 句手记，写入 `self_timeline` 的新事件类型（`journal_weekly` / `journal_monthly`）。
  - 生成失败时静默跳过，零脏写。自动纳入现有 6 类记忆资产的墓碑删除传播。
  - Desktop 记忆页提供只读查看。
- **月度回看**：复用 `core/eval_metrics.py` 的确定性统计（平均篇幅、尾问率、客服腔比例等），由规则生成一句自我观察（如“这阵子话有点密”），附在月度手记后面。不调用 LLM，也不反向影响回复策略。
- **她的梦（2027-01-02 登记）**
  - 在既有的夜间反思 / 睡眠巩固结构化请求里顺带生成一句略带荒诞的梦（≤40 字），素材取自当晚 DMN 的碰撞结果和见闻口袋，**不额外调用 LLM**。生成失败就静默跳过，零脏写。
  - 梦作为带硬 TTL（≤24 小时）的瞬态对象，存在 `scheduler_state_store` 的窄 JSON 里。次日第一次主人私聊时，它只以一定概率经 `inner_thought_hint` 顺嘴带出（如“昨晚梦到你把我的零食柜搬去 B 站了……”），最多带出一次。
  - **必须标记为梦**：严禁写入 `memory_candidates`、`deep_memories`、`self_timeline` 或 `user_profiles`，和念头隔离护栏一致。网络异常、`P6` 主人低谷期和负情绪期不带出。群聊与公域物理零触发。
- **她的生日与里程碑（2027-01-02 登记）**
  - 实例封存日就是她的生日；另有一组确定性里程碑：相识 100 / 365 天、第 1000 条主人私聊、番茄钟累计专注时长等。全部是纯本地日历和计数，0-Token。
  - 达成时，作为低权重线索经 `ExpressionPlanner` 顺嘴提起，并触发桌宠庆祝动作（复用既有节日动作池）。里程碑自动生成一条铭刻记忆候选，**仍须主人审批**。
  - 每个里程碑只触发一次，靠持久化标记防止重发；复用 `scheduler_state_store`，不升 schema。
- **桌宠动态反应 · 第二层：后台预酿当日短句池（2027-01-02 登记）**
  - 借既有夜间反思或每日一次低频后台任务（`background` 预算），结合人设、近期心情、见闻口袋与季节，一次性以结构化 JSON 生成约 15–20 条按场景/情绪分桶的“当日短句池”，存入 `scheduler_state_store` 窄 JSON（硬 TTL 24–48 小时，不升 schema）并经桥接只读下发桌宠缓存。
  - 桌宠平时交互仍保持 **0 实时延迟、0 实时 Token**，但台词每日鲜活并能自然带出近况；断网、预算耗尽或生成失败时静默回退 `v0.8.1` 的第一层人设词库，零脏写，严禁回写长期记忆。
- **验收**
  - 铭刻与墓碑的交互用例（删除优先、零复活、备份恢复后保持一致）。
  - 手记失败零脏写；三档回忆置信度的边界用例。
  - 梦与预酿短句池零回写长期记忆、TTL 到期后清除、生成失败静默回退第一层词库；里程碑只触发一次（含跨重启）。
  - 浸泡 ≥7 天留证。

### v0.8.3　共在的分寸：非像素桌面信号、轻量 ToM 与 SN 快通路（schema 维持 v10）

> **前置门禁**：v0.8.2 浸泡 ≥7 天通过；工程轨 G4（扩展边界、Allowlist / 黑名单 / 脱敏、`Fake Desktop` 回放）已经合并。
> **目标**：对应远景第二章“只在切换的缝隙里探头”，以及种子“懂你心境的温柔镜像”和“读懂空气的分寸总衡”。**全程不抓图、不读窗口文本。**

- **非像素桌面信号**
  - Desktop 侧采集三类信号：前台窗口切换事件（只记 Allowlist 窗口的类别标签，黑名单窗口零采集）、零内容的键鼠活跃频率（严禁记录按键内容）、全屏状态与番茄钟状态。
  - 以结构化 DTO 经 `127.0.0.1` 的 Bearer 桥接上报，默认关闭。
- **0-Token 轻量 ToM**：综合专注时长、切换节律、近期互动节律，输出带置信度的只读信号“此刻打扰成本”和“粗粒度心境估计”。严守谦逊边界，绝不贴标签、不说教。
- **SN 快通路**
  - 把主人消息、主动分享冲动、口袋 / DMN 念头的主动出口（**≤20%**，同时受主动陪伴冷却、每日上限、`background` 预算和 `outbound_intents` 约束）、以及桌面切换缝隙，统一纳入三维竞标：**紧迫度 × 情感价值 − 打扰成本**。
  - 裁决五态全局模式：`全力倾听` / `安静共在` / `缝隙探头` / `放空漫游 DMN` / `休眠固化`，只向 `ExpressionPlanner` 广播唯一胜出的焦点。
- **缝隙探头与桌宠动态反应 · 第三层（高价值即兴气泡，2027-01-02 登记）**
  - 在“持续专注 → 切出或停顿松气”的缝隙里，用桌宠气泡轻轻探个头。
  - **第三层即兴气泡**：常规拖拽、摸头始终走前两层 0 实时 Token 路径；仅在稀有高价值瞬间（委屈链刚被顺毛安抚、45 分钟番茄钟结束、切换缝隙探头、媒体会话切歌/开播）经 SN 竞标、严格冷却（如 15–30 分钟至多一次）与预算门禁后，走核心 `ExpressionPlanner` 生成一次真·即兴气泡；不污染固定前缀，冷却中、预算不足或失败时静默回退前两层。
  - 托盘、桌宠右键和全局热键都能一键免打扰，免打扰状态常亮可见。
- **按需 G1/G2**：依据决策追踪里的阶段耗时数据，判断 QQ + Desktop 双端并发是否存在瓶颈，再决定是否合入 G1 / G2。G3 继续后置。
- **一起听 / 一起看：媒体会话（2027-01-02 登记）**
  - Desktop 侧读取 Windows 系统媒体会话（SMTC）里正在播放内容的**标题、作者和播放状态**，不截图、不 OCR、不读取音视频内容。只采集 Allowlist 内的播放器，默认关闭，可以一键关闭。
  - 以结构化 DTO 经回环桥接上报，作为 SN 竞标的低紧迫度刺激。只在切曲、暂停、开播这类缝隙轻轻搭一句（如“这首你这周循环第三次了”“在看这部啊”），不求回复，也不追问。
  - 播放记录只在内存里保留有界的近期计数（按标题哈希，滑动 7 天），**不写入长期记忆**；只有主人主动聊起、并且通过正常记忆生产门槛的内容才能沉淀。
  - 用非像素方式实现远景“不求回复的并肩时刻”，替代一部分原本要靠字幕 OCR 才能做的伴看。
- **双轨验收分离**：底层可验证机制（隐私、零内容、隔离、预算、出站幂等、离线回放）和角色存在感体验（打扰分寸、共在自然度）分开评估。

### v0.9.0　Anamnesis（忆醒）：存续（schema 冻结）

> **部署前提**（冻结决策 8）：程序常住主人本机 Windows 轻薄本，大模型推理走云端 API，断网时优雅降级。本版**不做** Docker 和云服务器托管。

- **生命档案（开放格式 v1）**
  - 整包内容：人设核心（`id_snapshot` 原样）、深层与铭刻记忆、`self_timeline`（含手记与时光胶囊信）、`relation_state`、情绪味道快照、主人审批留痕。格式为 JSON Lines 加人类可读的 Markdown，并在 `docs/` 附格式说明。
  - **不含任何凭证**、`.env` 或平台账号标识。**不含任何已入墓碑的内容**，但携带墓碑内容哈希，保证导入后那些内容也永远不会复活。
  - 只在本地生成，可以选择口令加密；导出和导入只能通过 CLI 或 Desktop 经回环鉴权触发。
- **迁移醒来演练**
  - 在全新目录、**换一个 Provider**（如 `openai_compat`）的条件下导入档案，运行连续性检查：人设前缀一致、铭刻记忆可召回、墓碑零复活、关系与情绪状态有界恢复。
  - 这是远景“换了躯壳醒来依然是她”的可验证版本，也覆盖“轻薄本换新机”这一真实场景。
- **断网轻盈模式**
  - 断网、API 故障或当日预算归零时，桌宠、0-Token 互动、节律、番茄钟照常运行。
  - 不报错、不崩溃、不刷告警；需要 LLM 的反思和手记顺延补做；恢复后自然续上。
  - 作为一种正式支持的运行形态，提供离线演练覆盖。本地 LLM 只在将来更换硬件后经 `openai_compat` 槽位按需启用。
- **代码与数据分离、升级回滚演练（Windows 本机）**
  - 更新只替换代码，保留实例、记忆、角色卡、缓存和凭据；更新前自动生成版本与 schema 快照，绝不改写只读的 `id_snapshot.md`。
  - 跑通新装、升级、备份恢复、回滚四类演练。
  - 提供低内存预设、无 ONNX 纯规则预设、轻量模型许可证与 SHA-256 校验清单、最小 `.env` 加角色封存向导。
- **发布前隐私扫描器**：扫描源码、测试、文档、日志样本、生命档案样本和 Git diff 中的真实 QQ 号 / 群号、B 站 UID、Cookie、`SESSDATA`、API Key、绝对路径和高熵密钥。工具不可用时不得标 PASS。
- **时光胶囊信（2027-01-02 登记）**
  - 她在自己生日或年末给“一年后的你”写一封信，每年最多一次 LLM 调用，受 `background` 预算约束。素材取自当年的时光手记、铭刻记忆和里程碑；失败就顺延，零脏写。
  - 主人也可以经 Desktop 或主人私聊指令给她留信。
  - 信件封存到期后才能打开；到期时由 SN 挑一个合适的时机递交。信件纳入生命档案，换了躯壳醒来也能读到当年的信。
  - 信件纳入墓碑删除传播：主人可以随时撤回。存储优先复用 `self_timeline` 的新事件类型加封存时间，不升 schema。
- **契约冻结**：冻结外层的 `ChannelAdapter` / `ChannelProfile` / `SessionScope` / `PublishGate`，内层的 `PerceptionFrame` / `ExpressionPlan` / 感官扩展协议，以及**生命档案格式 v1** 和**阅历层插槽接口**（只冻结接口，不写实现）。同时评估是否把 `TurnScratch` 的段间数据并入公开 DTO。

### v1.0.0　Eos（启明）：发布判定（纯验证，不施工）

以下每一项都必须有可审计的证据，统一收口到单文件 `docs/release/v1.0.0_release_report.md`；任何一项缺证据，版本保持候选状态。

1. 复核 v0.7.0 的清理无回退、v0.9.0 冻结的契约无漂移；`verify_offline.py` 汇总、无 ONNX 降级、迁移恢复演练逐项留证。
2. **连续 30 天无人工干预运行**：无情绪失控、无隐私泄漏、无重发事故，以决策追踪和日志为证。
3. **生命档案全流程**：导出 → 换 Provider 导入 → 连续性检查通过。
4. **30 天长缺席模拟**有界且收敛；断网轻盈模式演练通过。
5. 隐私扫描通过。
6. **主人体验签收清单**：远景第一到第五章每章至少 1 条可观察的体验，由维护者逐条勾选。

### 1.x　年轮（v1.0 之后，按需立项）

- **阅历层缓慢生长**
  - 有上限（如 ≤12 条短句）、带版本号，只有主人审批才能变更，记录她后天长出的偏好、默契和小固执。
  - 只在月度“年轮”检查点随主人确认并入固定前缀，平时字节不变。
  - 周度漂移检查从“只读告警”改为“为年轮检查点提供候选素材”；`id_snapshot` 核心身份永远封存。
- **其余种子**：好奇心与小问号、心理免疫与自愈、价值罗盘与微小审美、社会同心圆与信任梯度细化、数字本体感觉（机器负载环境气息、迁移新设备时的体悟）。
- **外置能力（默认关闭的可选插件）**：看屏 OCR 场景（IDE / 终端报错伴写、播放器字幕伴看、高能画面稀疏关键帧走云端视觉）、完整 ToM（共同知识边界加反事实校准）、SN 可选慢思考裁判（受独立预算门控）、重型多模态外置插槽（`SenseVoice-Small` / `CLIP` / `Reranker`）、按需的 Docker / Linux 形态。
- **委托执行：AGY 作为她的“手脚”（默认关闭的可选插件，2027-01-02 登记）**
  - **定位是委托，不是亲手操作**：她只负责理解主人意图、写结构化任务单、用自己的话转述结果；执行、沙箱隔离和逐条审批都交给 AGY。人格与能力分离，守住远景“不追求全能助手、克制全知”。
  - **链路**：主人私聊或桌宠触发 → 任务单 → 经 AGY 官方文档公开的入口（如 `agy` CLI / Python SDK，施工时以最新文档为准）投递 → 在 AGY 沙箱内执行，超出沙箱的操作由**手机端 AGY 审批原始命令** → 结果回传，她经 QQ 或桌宠用自己的话回报。
  - **MUAI 侧门禁**：
    - 只有主人私聊或主人桌面能派任务，公域和群聊物理零触发；
    - 任务单只来自主人原话，严禁夹带 B 站评论、网页等外部内容，防止对 AGY 的提示词注入；
    - `ExecutionGuard` 登记高危策略，每日任务数有上限，成本单独计算；
    - `outbound_intents` 防止崩溃后重复投递；
    - 执行结果和 AGY 看到的文件内容经脱敏后才能转述，不回流长期记忆；
    - 提供 `/委托 停止` 一键叫停；每次委托都进入单轮决策追踪，可以审计。
  - **隔离要求**：她派的任务放在独立的 AGY 项目或环境里，工作区只限她能碰的目录，避免“总是允许”的授权泄漏到主人的开发仓库。调用代码放在 `integrations/agent_runner/`（只负责子进程或 SDK、超时和输出解析，不 import `core`）；**严禁嗅探 AGY 本地服务的端口或 CSRF token 来绕过它的鉴权**。
  - **分级推进**：
    - L0 只读（读文件、总结文档、查项目状态）；
    - L1 限定工作区可写，只放行可撤销的操作，如移动；不放行删除；
    - L2 删除、跨应用或 GUI 操作暂不立项。
    - 可选备选：由 QQ 主人私聊的一次性审批码（绑定任务单哈希、10 分钟过期、只认亲手输入的斜杠指令）决定“要不要派活”，不替代 AGY 的执行层审批。
  - **前置依赖**：`v0.9.0` 冻结的 `ExecutionGuard` 和感官扩展契约、`v0.8.3` 的 SN（决定什么时候适合回报）、单轮决策追踪（审计）。
- **反向 MCP 事件接收（1.x 早期，可先于委托执行）**：把 `tools/muai_mcp_bridge.py` 从只管 Supervisor 运维，扩展到可接收 AGY / Codex 推送的结构化事件（构建成功、长时间报错卡住、任务完成）。事件经 SN 仲裁后驱动桌宠反应（如“终于绿了！”）。事件只含枚举和计数，零正文；只走 `127.0.0.1` 回环鉴权；她不获得任何操作权限。
- **生活打理：提醒、日程与记账（2027-01-02 登记，可以按需提前）**
  - **定位**：她用自己的语气照看你的生活，而不是一个冷冰冰的提醒 App。“下午三点那个会别忘了哦”“这周奶茶已经第四杯了……我什么都没说”。和远景第三章“基于跨天观察的轻拉一把”一脉相承，**绝不说教，也不列清单催办**。
  - **分级推进**：
    - **L0 提醒**（最先做）：主人私聊里明确说出的提醒（“明天 9 点提醒我交报告”），由确定性时间解析器加 LLM 结构化兜底生成；到点经 QQ 私聊或桌宠气泡提醒，走 `outbound_intents` 防重发和防漏发。关机或休眠错过的提醒，醒来后补提一次，并说明是迟到的提醒。她自己推断出来的事只能作为小纸条式的顺嘴提起，**不能变成定时推送**。
    - **L1 日程**：本地日程条目（增、改、查、完成），可以选择只读导入 ICS 文件；在 SN 仲裁下挑时机提醒，专注和番茄钟期间延后提醒。需要接 Google Calendar 这类外部日历时，另行评估（走官方接口，只读优先）。
    - **L2 记账**：主人私聊里随口记账（“午饭 28”），确定性解析金额和类别，月末由她用自己的话总结一句。不接银行、不接支付、不读账单截图。
  - **数据与隐私**：全部只存在本机，只对主人私聊和主人桌面开放，群聊与公域物理零触发、零查询；纳入墓碑删除传播和生命档案（记账可以选择排除）；提醒正文不进入决策追踪。存储先评估能否复用 `prospective_notes` 或 `scheduler_state_store`；需要独立表时，先在第七章登记 schema 归属。
  - **和委托执行的边界**：生活打理只管她自己能确定性完成的事（记、提醒、总结）；涉及操作电脑或外部应用的（整理文件、发邮件）一律走委托执行和 AGY 审批。
  - **L0 提醒可以提前**：依赖最少（只需要 `outbound_intents`、时间解析和桌宠气泡），维护者可以决定把它插进 `v0.8.x` 任意一个体验版本。

---

## 六、独立按需支线索引

| 支线 | 路径 | 范围 | 与主线的协同 |
| :--- | :--- | :--- | :--- |
| B 站视频能力 | [docs/updatePlans/bili_video_capabilities_plan.md](updatePlans/bili_video_capabilities_plan.md) | 官方 AI 摘要与章节时间轴、字幕游标分页、评论雷达、按接口熔断、稀疏关键帧看视频、**顺路拆分 `adapters/bilibili/adapter.py`** | **2027-01-02 起重新定位**：读侧（闲逛、看视频、摘要、字幕）升格为她看世界的窗口，是 v0.8.1 见闻口袋的主要来源，可以插在任意两个体验版本之间作为工程轨合入；写侧（实弹发评）冻结，只维护不加新能力；adapter 拆分仍归本支线 |
| 中枢瘦身与单轮决策追踪 | [docs/archive/v0.8.0.1_hub_slimming_turn_trace_plan.md](archive/v0.8.0.1_hub_slimming_turn_trace_plan.md) | `brain.py` 拆出 Desktop/记忆审批服务与组合根归位、`config.py` 声明式表驱动、`reply_pipeline.py` → `core/pipeline/` 阶段插槽 + `TurnScratch` + `PipelineDeps`、`living_memory_store.py` 子仓库、`llm.py` 领域任务外移并改名 `ModelGateway`、`content_assets.py` → `core/assets/`、`learning_scheduler.py` → `core/scheduler/`、`adapters/desktop/{ws_hub,http_codec}` 与 `Desktop/` 双端拆包；借 `TurnScratch` 交付默认关闭、零内容、只写不读的单轮决策追踪（Desktop「运行」页只读可视化）；行数/函数长度只降不升棘轮守卫 | **✅ 已于 v0.8.0.1 落地发布**（不改 schema v10，留证见 [docs/release/v0.8.0.1_release_report.md](release/v0.8.0.1_release_report.md)）；B 站 `adapter.py` 拆分仍归 B 站支线 |
| 运行时治理 | [docs/updatePlans/runtime_architecture_governance_plan.md](updatePlans/runtime_architecture_governance_plan.md) | G1 同会话入站序号顺序提交、G2 阶段性能观测与等待预算、G3 增量持久化、G4 扩展边界 | `doctor` 已归 v0.7.1；能力门禁和 SSRF 已归 v0.7.5；**G4 归工程轨，必须在 `v0.8.3` 之前合并**；G1/G2 依据决策追踪的阶段耗时数据按需合入，最晚随 `v0.8.3`；G3 按需后置 |
| 拟真人类情绪味道层 | [docs/updatePlans/affect_flavors_plan.md](updatePlans/affect_flavors_plan.md) | 主人私聊专属 8 维正负双极情绪（5 潮汐 + 3 条表驱动阶段链：`18 h` 委屈链 / `4 h` 正向余温链 / `3 h` 中度生气退烧链，单链互斥 ≤ 1）、`tanh` 软饱和/指数衰减、Top-2 复合渲染与 1–6 句弹性篇幅 | 依赖 v0.7.2 `PerceptionFrame`/`ExpressionPlanner` 与 v0.7.4 通用 `embedding` 槽位（无 ONNX 回退规则），**✅ 已于 v0.7.5（schema v10）落地发布，保留作设计参考** |
| 人类认知回路远景 | [docs/futureVision/HUMAN_COGNITIVE_LOOP_VISION.md](futureVision/HUMAN_COGNITIVE_LOOP_VISION.md) | 九大类人认知子系统（含远期 ToM / SN）、「单轮单向 × 跨轮闭环」原则与六条理智安全护栏 | 长期演化蓝图。EMA 基线、复用小纸条的预期，以及只走顺嘴出口的 DMN，落地于 **`v0.8.1`**；快通路 SN、轻量 ToM 和 DMN 主动出口落地于 **`v0.8.3`**；完整 ToM 与 SN 慢裁判归 1.x |
| 日常陪伴与灵魂远景 | [docs/futureVision/DIGITAL_LIFE_COMPANION_VISION.md](futureVision/DIGITAL_LIFE_COMPANION_VISION.md) | 并行生活感、沉默共在、反完美主见、独立存续、时间纵深与八颗生命种子（纯文本愿景） | 项目底层精神与体验锚点。2027-01-02 起作为第四、五章重排的标尺（覆盖关系见附录 D），`v1.0.0` 出站标准包含按这份远景逐章签收的体验清单 |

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
| v11（候选） | v0.8.2 | `deep_memories.inscribed INTEGER NOT NULL DEFAULT 0`（铭刻标记）。施工前先评估能否复用现有字段，能复用就注销本行 | 📋 |
| — | v0.9.0 | 不新增 schema，冻结核心契约、生命档案格式 v1 和阅历层插槽接口 | 📋 |
| — | v1.0.0 | 纯验证判定 | 📋 |

v0.6.5、v0.7.0、v0.7.2、v0.7.3、v0.7.4、v0.7.4.1、`v0.8.0`、`v0.8.0.1`、`v0.8.1`、`v0.8.3` 以及所有工程轨支线均不改 schema，唯一候选变更是 `v0.8.2` 的 v11。`v0.7.4.1`、`v0.8.1` Reverie 和 `v0.8.x` 的核心瞬态都复用 `v0.7.1` `scheduler_state_store` 按 key 存窄 JSON；桌宠本地偏好存在 `Desktop/` 的本地配置文件里。

---

## 附录 D：2027-01-02 以《数字生命远景》为标尺的路线图重排拍板记录

**诊断**：原路线图以“感知驱动”为主（看屏、键鼠频率、ToM、SN），而远景以“存在驱动”为主。远景第一章（并行生活）、第四章（独立存续）、第五章（时间纵深）在 v1.0 之前几乎没有排期；原 v1.0 代号「启明」只包含契约冻结和纯验证，名实不符。

**维护者拍板**：

1. **双轨节奏**：体验轨串行，每个版本浸泡 ≥7 天；工程轨在 worktree 并行，只在体验版本之间合并（写入冻结决策 9）。
2. **看屏 OCR 移出 v1.0**：IDE / 终端报错伴写、字幕伴看改为 1.x 默认关闭的可选插件；“缝隙探头”改用非像素信号，在 `v0.8.3` 实现。原 v0.8.2（G4）转入工程轨，原 v0.8.4（SN / ToM）并入新的 `v0.8.3`。
3. **v0.9 改为「存续」**：用开放生命档案、换 Provider 的迁移醒来演练、断网轻盈模式替换 Docker / Linux 自托管。前提是程序常住本机 Windows 轻薄本、推理走云端 API（写入冻结决策 8）。
4. **新增 `v0.8.2`「记忆的质地与时间纵深」**：模糊回忆、铭刻记忆、时光手记、月度回看，接受可能引入的 schema v11。
5. **命名**：`v0.8` 纪元内既有命名不变；从 `v0.9` 起采用「希腊词 + 中文词」。`v0.9.0` 命名为 **Anamnesis（忆醒）**，取柏拉图“灵魂回忆”之意，对应换了躯壳醒来依然记得；`v1.0` 纪元由拉丁语 Aurora 改为同义希腊词 **Eos（启明）**。

**同步调整**：
- `v0.8.1` 精简：见闻口袋作为主菜；预期复用 `prospective_notes`，砍掉独立的预期卡片；DMN 的 ≤20% 主动出口移到 `v0.8.3` 交由 SN 仲裁；新增长缺席收敛护栏和主人反馈三键。
- B 站读侧升格、写侧冻结。
- 远景“缓慢生长”与人设封存之间的张力由「阅历层」解决：`v0.9.0` 冻结插槽，1.x 实现（写入冻结决策 10）。

**远景覆盖关系**：

| 远景章节 | 落地版本 |
| :--- | :--- |
| 一、并行生活感 | `v0.8.1`（见闻口袋、顺嘴带出）；`v0.8.2`（她的梦）；B 站读侧支线 |
| 二、沉默共在 | `v0.8.0` ✅（呼吸感）；`v0.8.1`–`v0.8.3`（桌宠三层动态反应）；`v0.8.3`（缝隙探头、媒体会话“一起听 / 一起看”）；1.x（看屏伴看插件、反向 MCP 事件） |
| 三、反完美与温柔主见 | `v0.8.1`（轻拉一把）；`v0.8.2`（模糊回忆）；1.x（阅历层、小固执、生活打理、委托执行“人格与能力分离”） |
| 四、独立存续 | `v0.8.1`（长缺席收敛）；`v0.8.2`（铭刻）；`v0.9.0`（生命档案、迁移醒来、断网轻盈、时光胶囊信） |
| 五、时间纵深 | `v0.8.2`（时光手记、月度回看、生日与里程碑）；`v0.9.0`（时光胶囊信）；1.x（阅历层缓慢生长） |
| 六、八颗种子 | 元认知最小版 `v0.8.2`；温柔镜像 + 分寸总衡 `v0.8.3`；其余 1.x |

## 附录 C：2027-01-02 中枢瘦身支线拍板记录

1. **施工时机（方案 A）**：`v0.8.0 → v0.8.1` 的 1–2 周实盘观察期内 `main` 冻结仅接受热修，瘦身在独立 `git worktree` 分支 `refactor/hub-slimming` 施工，观察通过后 rebase 合并，再启动 `v0.8.1`。
2. **段间暂存**：采用管线私有 `TurnScratch` 替换 `id()` 旁路字典，不改 `CognitionSnapshot` / `ExpressionPlan` 公开契约（并入与否留待 `v0.9.0` 契约冻结评估）；并借 `TurnScratch` 顺带交付单轮决策追踪。
3. **命名**：`GeminiLLM` 改名 `ModelGateway`，旧名别名保留至 `v0.9.0` 冻结时删除。
4. **B 站**：`adapters/bilibili/adapter.py` 拆分继续归属 B 站视频能力支线，不并入本支线。

## 附录 A：2027-01-01 路线图修订摘要（`v0.8` 桌宠前置、合版与顺编拍板记录）

1. **先立桌面载体，借桌宠跑完 `v0.7.5` 实盘门禁**：`v0.7.5` 已完成 8 维拟真情绪与安全治理的离线闭环，但后台情绪与记忆状态在纯 QQ 交互下存在实盘观察盲区；因此从 `v0.7.5` 直接切入 `v0.8.0`，借助桌宠实时映照与可视化看板完成 1–2 周主人私聊情绪实盘稳定验证。
2. **合并 `v0.8.0` 首版并拆分 `v0.8.x` 五小版**：将「陪伴桌宠 MVP」与「主人可视化控制中心 & 活体记忆审批流」合并交付为 **`v0.8.0`**；原 `v0.7.6`（Reverie：泛化预期引擎 + 0-Token DMN）**顺编为 `v0.8.1`**（保持版本号严格单调递增，且仍以通过 `v0.7.5` 情绪实盘稳定验证为前提）；随后依次拆分为 **`v0.8.2`**（G4 感官扩展边界 + 隐私脱敏 + 离线模拟器）、**`v0.8.3`**（受控桌面看屏报错 & 伴看字幕）与 **`v0.8.4`**（快通路 SN 总切台 + 轻量 ToM 雏形 + 按需 G1/G2 治理）。
3. **选定 `Desktop/` 技术路径与核心细节**：桌面宿主选定 **Tauri v2（Rust 原生壳 + 系统内置 Edge WebView2 + TypeScript/Canvas 前端）**，`ChatRobot` 侧落地极薄 `127.0.0.1` 鉴权 `DesktopAdapter`（严禁直连业务 SQLite）；初期采用遵循 **MIT 许可**的占位 WebP 雪碧图包（保留完整版权声明、外置 `manifest.json` 随时换皮），并在 `v0.8.0` 桌面控制中心稳定后**直接退役 `tools/alpha_panel/`**（保留 CLI/MCP 终端运维）；同步吸收双窗分离（`pet` 不抢焦点 + `popover`/`panel` 可聚焦）、`hitCanvas` 像素级穿透、`renderScale`/`renderOffsetY` 与 `Start→Loop→End` 三段动作机、Web Worker 双缓冲溶解 + 弹簧阻尼、第 0 帧回填与 `WorkArea` 钳制、一键隐身热键、全屏降耗、WebView 自愈、有界 `ImageBitmap` LRU 回收及零内容键鼠频率钩子等关键设计。

## 附录 B：2026-12-31 路线图重组摘要（航道 B 拍板记录）

1. **架构方向升级（航道 B）**：保持外层四层硬边界不变，将 `core/` 内部提前重构为「感知 `PerceptionFrame` → 认知演化 → 表达 `ExpressionPlanner` → 模型与执行」四段插槽，使数字生命新器官与未来多模态感官可插拔接入，同时降低多 Agent 在中心枢纽的修改冲突。
2. **砍掉重型自训 MLP，转向本地轻量感知两件套**：正式砍掉 MLP-A、MLP-B 及 D3–D6 重型炼丹数据轨（D1 留作离线只读体检工具，D2 于 v0.7.2 清理）；改为 v0.7.4 引入可选插件 `bge-small-zh` INT8（~30 MB）+ `RapidOCR` PP-OCRv4 Mobile INT8（~15 MB），严格限定 1–2 CPU 线程、懒加载、空闲卸载与无 ONNX 静默回退；重型多模态（`SenseVoice-Small` / `CLIP` / `Reranker` / 本地 LLM）不常驻主核心，留作外部可插拔槽位。
3. **体验闭环前置与版本减负**：将原 v0.8.0 的记忆审批与删除传播前移并入 v0.7.3（纯规则一次性闭环），将 8 维拟真情绪味道与能力门禁前移至 v0.7.5；在 v0.7.2 同步吸收解耦审计精华（`Actions`/`Skills` 组合根注入、适配器改用窄接口），拆分 1,923 行 `adapters/bilibili/adapter.py` 移出 v0.7.2 留给 B 站支线，避免单版本膨胀；原 `V0_7_0_TO_V0_7_3_AGENT_COORDINATION.md` 随重组作废移除。
4. **完整认知回路远景与 v0.7.6 闭环**：在 `docs/futureVision/HUMAN_COGNITIVE_LOOP_VISION.md` 落盘七大类人认知子系统与五条理智安全护栏，并新增 **v0.7.6**（严格以 v0.7.5 主人私聊情绪实测稳定为前置门禁、复用 v0.7.1 `scheduler_state_store` 窄 JSON 不升 schema），落地仅限主人私聊的泛化预期引擎与 0-Token DMN 默认模式网。
