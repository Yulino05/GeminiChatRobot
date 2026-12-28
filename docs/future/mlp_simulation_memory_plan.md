# MUAI 本地 MLP、拟人仿真状态机与活体记忆架构计划

> **文档定位**：合并并取代原有 `legacy_mlp_plan.md`、`future_local_mlp_memory_plan.md` 与 `future_mlp_simulation_architecture_plan.md`，作为 MUAI 未来拟人化与准数字生命演进的唯一架构蓝图[cite: 1]。  
> **状态**：未来版本候选，按本文替换迁移方案严格逐 Phase 推进，一次仅交付一个 Phase，完成验收前保留可回退入口[cite: 1]。  
> **总纲优先级**：跨平台 `ChannelProfile`、单向隐私膜、平台 Adapter 与核心风控分工以《MUAI 跨平台单一生命体神经仿真与记忆架构设计书》为唯一事实来源。本计划保留状态、记忆和神经替换步骤，遇到跨平台细则冲突时按总纲执行。
> **修订日期**：2026-12-28

---

## 一、顶层定位与演进哲学

本计划的核心路线是**“以确定性工程稳态为骨架，以低成本高杠杆的活体机制为血肉”**——在保留纯 Reducer、确定性发布门禁、影子模式、全链路离线验收与零额外主模型 Token 成本的前提下，将 MUAI 从“阈值阶跃型规则机器人”演进为“有情绪惯性、有单一主体注意力、有关系亲疏与跨日惦记、并在相处中缓慢变默契的准数字生命”。

### 相比旧版三合一方案的关键升级

旧版方案在工程护栏上已经完整，但仍属于偏静态的“单步刺激—响应管线”；同时，若彻底推翻为全天候 LLM 驱动的自由生命循环，又会引入算力账单爆炸、黑盒不可调试与自我强化人格漂移。本修订版取二者工程最优交集，引入六项零 API 增耗、完全可单测的活体机制：

1. **共享感知帧（`PerceptionFrame`）**：单次文本清洗、单次可选 ONNX 句向量编码与关系快照读取，向下游三个 Scorer 广播，避免重复计算并统一语义视图。
2. **双时间尺度情绪与施密特迟滞**：将单一 `mood` 拆分为“分钟级快情绪 + 小时/天级慢心境”，并对 `ENERGETIC / TIRED / RESTING` 引入双阈值迟滞切换，消除数值瞬移与边界抖动。
3. **单一主体感与内源时钟**：保留分群状态机防串台优势，在其上叠加极轻量的全局 `AttentionState`（当前焦点会话与注意力带宽），并将低频 `INTERNAL_TICK` 纳入同一纯 Reducer，赋予生命体连续时间感而不引入并行触发链。
4. **关系滤镜与前瞻小纸条**：将分人关系向量（熟悉度、亲近度、近期摩擦）直接作为 MLP-A / MLP-B 的常规输入特征；在记忆体系中增加受控的 `prospective_notes`（前瞻记忆），实现高体感的跨日自然呼应。
5. **P1 休眠即“海马体睡眠巩固”**：把既有 P1 休眠期升级为结构化离线批处理事务，集中执行候选记忆结算、遗忘曲线更新、深层记忆晋升与过期清理，让“睡觉”具备真实认知功能。
6. **冻结主干 + 有界分群残差（可选 Phase 6）**：MLP-A/B 主干权重继续离线训练与严格校验，仅在输出端挂接严格限幅的分群在线残差偏置，在休眠期随隐式反馈极慢速更新，实现可控的长期默契成长与一键清零回滚。

### 不可逾越的红线（Non-Goals）

* **不接管硬风控**：公域隐私隔离（`is_public_channel=True`）、黑白名单、平台风险事件、P1 低精力休眠拦截、显式斜杠指令路由与 `PublishGate` 100% 归确定性代码管辖。公域进入 `neural/` 前必须短路私域读取、私密写入和未授权发布，但允许按 `ChannelProfile` 运行受限的 `PerceptionFrame`、MLP-A 兴趣匹配和 `provocation` 风险筛查；`public_comment` 的 MLP-B 只能由专用平台适配器显式启用。
* **不新增并行群聊触发链**：不另起与 `TriggerPolicy`、`ListeningWindowManager` 平行的状态或触发系统，仿真状态机只扩展既有链路的社交参与、注意力与动作预算能力。
* **不做无约束自由自我改写**：严禁自动修改只读 `id_snapshot.md` 核心人设，不引入高耗 Token 的后台自由意识流或无监督日记自我重写。
* **不污染运行时依赖与生产库**：`ChatRobot/` 线上推理仅允许依赖 `numpy`（必选）及 `onnxruntime` + `tokenizers`（可选扩展，缺失静默降级）；PyTorch 仅限 `tools/` 离线训练脚本；所有单测严禁触碰生产 `memory.db` 或发起真实外网/大模型请求[cite: 1]。

---

## 二、总体架构与现有模块映射

### 2.1 在线主链路与离线睡眠巩固双循环

```text
入站消息 (群聊 / 私聊)                  低频时钟 (INTERNAL_TICK)
        │                                         │
        ▼                                         │
[硬门禁前置] 公域物理隔离 / 斜杠指令 / P1休眠 / 黑白名单
        │ (未短路)                                │
        ▼                                         │
[共享感知帧 PerceptionFrame]                      │
  ├── 清洗文本 + 词面统计                         │
  ├── 可选 OnnxSentenceEncoder (25MB INT8, 512d)  │
  └── 当前关系快照 (熟悉度/亲近度/摩擦) + 全局注意力负载
        │                                         │
        ├──→ [MLP-A: AffectScorer]                │
        │      ├── 快情绪/精力/电量受限增量 (tanh) │
        │      ├── 语境分 (友善/挑衅/热度)         │
        │      └── 14 桶日常表情包概率             │
        │               │                         │
        │               ▼                         │
        │    [StateEngine 双时间尺度结算]          │
        │      快情绪衰减 + 慢心境稳态回归          │
        │               │                         │
        ├──→ [MLP-B: PacingScorer + 有界分群残差]  │
        │      ├── reply_probability              │
        │      ├── delay_seconds (对数正态抖动)    │
        │      └── pure_sticker_probability       │
        │               │                         │
        └───────────────┴─────────────────────────┤
                                                  ▼
                      [分层群聊仿真状态机 (纯 Reducer)]
                        ├── 监听区域: DORMANT / RANDOM_WINDOW / ACTIVE_DIRECT
                        ├── 社交区域: OBSERVE / ENGAGE / WAIT_FOLLOWUP / COOLDOWN
                        ├── 安全区域: NORMAL / RATE_LIMITED / MUTED
                        ├── 资源区域: ENERGETIC / TIRED / RESTING (施密特迟滞)
                        └── 全局主体: AttentionState (焦点会话 + 剩余带宽)
                                                  │
                                                  ▼ (若允许行动)
                      [上下文换新与活体记忆召回]
                        ├── 固定保留项: 连发批次 / 引用提及 / 最小时间尾部 / 权限上下文
                        ├── 候选池: 滚动摘要 / 正式记忆 / 深层记忆 / 命中前瞻小纸条
                        ├── MemoryScorer 重排 (结合情绪强度与提取强化权重)
                        └── Token 预算确定性裁剪
                                                  │
                                                  ▼
                                   [确定性 PublishGate]
                                                  │
                                                  ▼
                           LLM 生成 (+ MLP-A 出站配图) / 0-Token 纯表情 / 静默等待

================================================================================
[离线循环：P1 休眠海马体巩固事务 (无实时延迟影响)]
  影子埋点与 120s 接话反馈 ──→ 候选记忆去重与规则门控晋升 (memory_candidates → deep_memories)
                            ──→ 遗忘衰减结算 + 过期前瞻小纸条清理
                            ──→ [可选 Phase 6] 分群有界残差微调 ([-0.15, +0.15])
```

### 2.2 与现有项目入口的对应关系

| 架构模块 | 当前项目入口 | 施工原则 |
| :--- | :--- | :--- |
| 监听窗口 | `core/listening_window.py` | 保留 `DORMANT`、`RANDOM_WINDOW`、`ACTIVE_DIRECT` |
| 触发仲裁 | `core/trigger_policy.py` | 接收 `PacingDecision` 与全局注意力软输入，保留确定性门禁 |
| 情绪与资源状态 | `core/persona/state.py`、`state_math.py` | 升级为双时间尺度情绪方程与迟滞边界；MLP-A 仅走受限增量入口 |
| 上下文与出站配图 | `core/reply_pipeline.py`、`reply_context.py` | 先规则初筛，再可选 `MemoryScorer` 重排；出站复用 `AffectScorer` 配图 |
| 持久化与睡眠巩固 | `core/memory/` | 扩展摘要、记忆、关系与前瞻表，不破坏现有 `memory.db` 契约 |
| 最终发布 | `core/protocol.py` (`PublishGate`) | 任何模型建议与动作意图均须通过发布门禁 |
| 神经推理底座 | 新增 `core/neural/` | 统一 `PerceptionFrame`、纯 NumPy 推理、版本校验、影子模式与 legacy 回退[cite: 1] |

---

## 三、本地神经推理底座（`core/neural/`）与契约

### 3.0 总纲优先与渠道策略分叉

`ChannelProfile` 是跨平台神经层的路由输入。`PerceptionFrame` 必须携带当前 `scope_id` 和经核心校验的渠道画像，或者携带等价的不可变投影。Adapter 只提供平台事件、能力画像和平台事实，核心层负责隐私过滤、风控决策、配额和最终发布门禁。

- MLP-A 跨平台复用，负责兴趣、语境和情绪信号。公域使用更强的情绪阻尼和 `affect_mood_cap`，高 `provocation` 只产生风险信号或确定性拦截，不能直接把公域情绪写入私域记忆。
- MLP-B 按 `interaction_mode` 分叉。`realtime_group`、`semi_open_im`、`passive_consume` 和 `public_comment` 不能共用未经隔离的节奏模型、残差和埋点。不同模式可以复用纯计算组件，但特征、配额、延迟边界、模型产物和回退状态必须可区分。
- `public_comment` 的节奏模型只能由对应平台 Adapter 在显式互动模式下调用。通用公开渠道不因拥有 `ChannelProfile` 就获得主动发评能力。
- 显式指令、运维命令、记忆撤回、数据库操作和主人私聊的响应确定性永久绕过 PacingScorer 的概率采样。主人私聊可以使用 MLP-A 做理解和情绪辅助，但不能被模型随机判定为已读不回。
- 公域的神经推理只允许处理公开输入和允许的公共状态。私域关系、主人记忆、前瞻记忆和未脱敏跨平台身份在进入神经层前都必须被物理阻断。

### 3.1 共享感知帧与三大 Scorer 规格

| 组件 | 规模与运行时 | 核心输入 | 输出与硬限幅 |
| :--- | :--- | :--- | :--- |
| **`OnnxSentenceEncoder`** | 使用配置指定并由产物元数据校验的冻结句向量模型（经 `asyncio.to_thread` 设 200ms 超时） | 清洗后文本（截断 ≤128 token） | 按模型元数据声明的维度输出 L2 归一化向量；缺失或超时降级为空向量触发 legacy |
| **`PerceptionFrame`** | 纯内存不可变快照（每条消息构建一次） | 入站事件 + Encoder 向量 + K 维词面统计 + `(scope, user)` 关系快照 + 全局注意力负载 | 向 MLP-A、MLP-B、`MemoryScorer` 广播统一特征视图 |
| **MLP-A (`AffectScorer`)** | 纯 NumPy `Linear(D+K+R, 64) → ReLU → 多任务头`，其中 `D` 由句向量模型元数据声明 | `D` 维句向量 + 词面统计（长度、标点、是否 `@`、互动词）+ 关系亲近/摩擦分 | `Δfast_mood ∈ [-6, 6]`、`Δenergy ∈ [-3, 3]`、`Δsocial_battery ∈ [-4, 4]`；3 维语境分 `[0, 1]`；14 个日常表情包桶 Softmax（遵循 `low_` 0.25x 降权，不干涉 `_` 规则桶） |
| **MLP-B (`PacingScorer`)** | 纯 NumPy `Linear(D, 32) → ReLU → 3头` + 可选有界群残差 | 18–24 维纯数值（小时 $\sin/\cos$、距上次发言秒数、近 5 分钟消息密度、兴趣命中分、双尺度情绪与四维状态、是否主人、关系熟悉度、全局注意力占用度、MLP-A 3 维语境分） | `reply_probability ∈ [0, 1]`、`delay_seconds ∈ [0.8, 12.0]`（叠加对数正态抖动）、`pure_sticker_probability ∈ [0, 1]` |
| **`MemoryScorer`** | 纯 NumPy 轻量打分网络（可选启用） | 时间距离、跨日跨度、出现次数、`recall_count`、`affect_intensity`、查询词法/语义相关度、引用与同话题信号、冲突数、范围权限 | `relevance_score`、`stability_score`、`promotion_score`、`conflict_score`、`budget_hint`（全为软建议值）[cite: 1] |

### 3.2 跨模块协议（`src/core/neural/contracts.py`）

跨模块严格使用不可变 `dataclass` 与 `Protocol`，禁止裸 `dict` 穿透核心链路[cite: 1]：

```python
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class RelationSnapshot:
    familiarity: float             # [0.0, 1.0] 熟悉度
    affinity: float                # [-1.0, 1.0] 亲近/好感倾向
    recent_friction: float         # [0.0, 1.0] 近期摩擦衰减值


@dataclass(frozen=True)
class PerceptionFrame:
    scope_id: str
    profile: ChannelProfile
    cleaned_text: str
    embedding: tuple[float, ...] | None   # 模型元数据声明的维度，或 None（降级态）
    lexical_features: tuple[float, ...]
    relation: RelationSnapshot | None      # 公域强制为 None
    attention_load: float                 # [0.0, 1.0] 全局注意力占用率
    encoder_version: str


@dataclass(frozen=True)
class AffectSignal:
    delta_mood: float              # 硬限幅 [-6.0, 6.0]，注入快情绪层
    delta_energy: float            # 硬限幅 [-3.0, 3.0]
    delta_social_battery: float    # 硬限幅 [-4.0, 4.0]
    friendliness: float            # [0.0, 1.0]
    provocation: float             # [0.0, 1.0]
    heat: float                    # [0.0, 1.0]
    sticker_bucket_scores: tuple[tuple[str, float], ...]
    source: str                    # "mlp" | "legacy"


@dataclass(frozen=True)
class PacingDecision:
    reply_probability: float       # [0.0, 1.0]
    delay_seconds: float           # [0.8, 12.0]
    pure_sticker_probability: float
    residual_applied: float        # 本次生效的分群残差幅值（审计用）
    source: str                    # "mlp" | "legacy"


@dataclass(frozen=True)
class MemoryScore:
    relevance_score: float         # [0.0, 1.0]
    stability_score: float         # [0.0, 1.0]
    promotion_score: float         # [0.0, 1.0]
    conflict_score: float          # [0.0, 1.0]
    budget_hint: float             # [0.0, 1.0]
    source: str                    # "mlp" | "legacy"


class TextEncoder(Protocol):
    @property
    def dim(self) -> int: ...
    def encode(self, text: str) -> tuple[float, ...]: ...


class AffectScorer(Protocol):
    def score(self, frame: PerceptionFrame) -> AffectSignal: ...


class PacingScorer(Protocol):
    def decide(self, features: tuple[float, ...], group_residual: tuple[float, float] = (0.0, 0.0)) -> PacingDecision: ...


class MemoryScorer(Protocol):
    def score_candidate(self, features: tuple[float, ...]) -> MemoryScore: ...
```

### 3.3 产物契约与环境变量（`ChatRobot/.env.example` / `src/core/config.py`）

* **权重产物规范**：存放于不入 Git 的 `runtime/models/`；每个模型成对导出 `<name>.npz`（`W1, b1, W2, b2, feat_mean, feat_std`）与 `<name>.meta.json`（含 `schema_version`、`feature_version`、`feature_names` 严格顺序、`label_names`、`clip_bounds`、训练时间戳与验证指标）。启动加载时强制校验维度、顺序、版本与 `isfinite`，失败仅打单条 `WARNING` 并回退对应 `Legacy*Scorer`[cite: 1]。
* **独立灰度开关**：
  * `MLP_MODE=off|shadow|active`（默认 `off`）
  * `MLP_PACING_ENABLED=false`
  * `MLP_AFFECT_ENABLED=false`
  * `MLP_MEMORY_ENABLED=false`
  * `MLP_PUBLIC_COMMENT_SCORER_ENABLED=false`（仅专用平台 Adapter 的 `public_comment` 模式可读取）
  * `MLP_RESIDUAL_ENABLED=false`（Phase 6 分群有界残差独立开关）
  * `MLP_TELEMETRY_ENABLED=false`
  * `MLP_MODEL_DIR=runtime/models`
  * `MLP_ENCODER_MODEL_PATH=runtime/models/bge_small_zh_int8/model.onnx`
  * `MLP_ENCODER_TOKENIZER_PATH=runtime/models/bge_small_zh_int8/tokenizer.json`[cite: 1]

---

## 四、双时间尺度情绪与分层仿真状态机

### 4.1 双时间尺度稳态方程（`state_math.py`）

所有情绪增量均通过 `StateEngine` 的受限入口结算，用**快情绪（分钟级涟漪）+ 慢心境（小时至天级惯性）**替代单一数值加减：

1. **快情绪层 $E_{\text{fast}} \in [-20, 20]$**：表达即时的开心、惊讶或轻微烦躁，随时间步长 $\Delta t$（分钟）按时间常数 $\tau_{\text{fast}} \approx 25\text{ min}$ 指数衰减，再吸收经 `tanh` 与滑动窗口总幅值限幅后的 `MLP-A` 增量 $\Delta_{\text{fast}} \in [-6, 6]$：
   $$E_{\text{fast}}(t + \Delta t) = \text{clip}\!\left(E_{\text{fast}}(t)\,e^{-\Delta t / \tau_{\text{fast}}} + \Delta_{\text{fast}},\ -20,\ 20\right)$$
2. **慢心境层 $M_{\text{slow}} \in [0, 100]$**：具备向人设基线 $M_0$ 回归的 Ornstein-Uhlenbeck 稳态阻尼（$\tau_{\text{slow}} \approx 360\text{ min}$），仅缓慢吸收快情绪的累积方向（耦合系数 $\alpha \in [0.15, 0.25]$），防止单条梗图或单句杠精把整天心境瞬间打翻：
   $$M_{\text{slow}}(t + \Delta t) = \text{clip}\!\left(M_0 + \left(M_{\text{slow}}(t) - M_0\right)e^{-\Delta t / \tau_{\text{slow}}} + \alpha\,\bar{E}_{\text{fast}}\!\left(1 - e^{-\Delta t / \tau_{\text{slow}}}\right),\ 0,\ 100\right)$$
3. **对外有效心境与防刷屏护栏**：综合心境 $M_{\text{eff}} = \text{clip}(M_{\text{slow}} + E_{\text{fast}}, 0, 100)$ 供 `PacingScorer` 和回复风格调制消费；同时在 `StateEngine` 内保留 5 分钟滑动窗口总增量上限（如 $|\sum \Delta_{\text{fast}}| \le 12$），防止群聊连续刷屏把情绪打穿。
4. **去演出化原则**：情绪与精力数值只用于调制响应门槛、延迟、注意力宽度与语气倾向，不在 Prompt 中机械播报自身数值。

### 4.2 正交状态区域与施密特迟滞边界

单群仿真状态机保持四个正交区域，避免状态组合爆炸[cite: 1]：

```text
监听区域 (Listening)   : DORMANT / RANDOM_WINDOW / ACTIVE_DIRECT
社交区域 (Social)      : OBSERVE / ENGAGE / WAIT_FOLLOWUP / COOLDOWN
安全区域 (Safety)      : NORMAL / RATE_LIMITED / MUTED
资源区域 (Resource)    : ENERGETIC / TIRED / RESTING
```

为消除精力在临界值附近来回抖动造成的机械感，**资源区域强制采用施密特迟滞（Hysteresis）双阈值**：

| 当前资源状态 | 转移条件（基于 `energy`） | 目标资源状态 |
| :--- | :--- | :--- |
| `ENERGETIC` | `energy < 35` | `TIRED` |
| `TIRED` | `energy > 55` | `ENERGETIC` |
| `TIRED` | `energy < 15` | `RESTING` |
| `RESTING` | `energy > 30` 且满足最小休眠时长 | `TIRED` |

### 4.3 单一主体全局注意力（`AttentionState`）

在分群隔离的 `GroupSimulationState` 之上，内存中维护唯一轻量对象 `AttentionState`（不跨群泄露聊天内容，只传递标量负载）：

* `focused_session_id`：当前正处于 `ACTIVE_DIRECT` 或 `WAIT_FOLLOWUP` 的主焦点会话。
* `attention_load` $\in [0.0, 1.0]$：随近期多群并发回复次数或后台浏览任务升高，随 `INTERNAL_TICK` 自然衰减。
* **效果**：当她在 A 群聊得正热时，B 群收到的 `PerceptionFrame.attention_load` 偏高，MLP-B 自动拉长 `delay_seconds` 并小幅压低非直接点名的插嘴意愿，呈现“同一时间只能专心聊一边”的单一主体活人感，且重启后可无损重置。

### 4.4 纯 Reducer 与统一事件集

状态演化严格收口为无副作用纯函数[cite: 1]：

```python
new_group_state, new_attention, decision = reduce_simulation_state(
    group_state=current_group_state,
    attention=current_attention,
    event=event,
    now_monotonic=now,
)
```

事件集在原计划基础上纳入低频内源心跳 `INTERNAL_TICK`（仅推进时间衰减、窗口/冷却到期与 P1 休眠巩固触发，**不直接发起 LLM 调用**）：

```text
MESSAGE_RECEIVED / DIRECT_MENTIONED / BOT_REPLIED / FOLLOWUP_RECEIVED
WINDOW_EXPIRED / COOLDOWN_EXPIRED / QUOTA_EXHAUSTED
ADMIN_MUTED / ADMIN_ACTIVATED / ENERGY_CHANGED / INTERNAL_TICK
```

* `OBSERVE`：读取有限上下文，等待话题命中或直接呼叫。
* `ENGAGE`：允许进入回复管线。
* `WAIT_FOLLOWUP`：回复后保留短暂连续对话窗口，降低接续门槛。
* `COOLDOWN`：受额度、风控、发送失败或过度活跃触发，暂缓主动行为。
* `MUTED`：静音期间仅保留确定性管理路径[cite: 1]。

---

## 五、上下文换新、活体记忆与 P1 睡眠巩固

### 5.1 上下文换新流水线

维持 Token 上限、连续轮数上限与冷场缓存时限三道定量门槛，候选构造顺序固定为[cite: 1]：

```text
[固定保留项，严禁 MLP 删除]
  当前连发批次 → 引用与直接提及 → 权限范围系统上下文 → 最小时间尾部
        ↓
[可选重排池]
  滚动摘要 + 正式记忆 + 深层记忆 + 命中的前瞻小纸条
        ↓
  MemoryScorer 重排（结合遗忘强化权重） → Token 预算确定性裁剪
```

### 5.2 四层活体记忆体系

1. **滚动摘要（`summaries`）**：记录覆盖消息 ID 区间、Token 估算、来源哈希与模型版本；摘要写入失败时保留原始消息且不推进水位[cite: 1]。
2. **正式记忆 + 关系滤镜（`user_profiles` / `user_relations`）**：保存可追溯事实（成员资料、群规、黑话、偏好），并维护按 `(scope_id, user_id)` 隔离的轻量关系标量（`familiarity`、`affinity`、`recent_friction`）。关系标量通过确定性滑动统计更新，为 `MLP-A` 和 `MLP-B` 提供“熟人调侃 vs 陌生人冒犯”的上下文区分。
3. **前瞻小纸条（`prospective_notes`）**：极简、高杠杆的跨日呼应机制——仅记录具体可验证的轻量待提事项（如“某群友周三答辩，下次见他顺口问一句”），受以下确定性规则硬约束：
   * 仅在明确语境满足规则或人工审核/高置信抽取时写入，严禁自由发散臆造；
   * 每群活跃条数设硬上限（如 ≤5 条），强制附带 `expires_at`（默认 3–7 天）与 `triggered_count`（最多自然提及 1 次即归档为 `done`）；
   * 严禁跨群、跨 owner/public 边界召回。
4. **深层记忆（`deep_memories`）与情绪/提取加权衰减**：保存跨时间稳定的群体模式或成员沟通习惯；引入 `affect_intensity`（写入时情绪强度）与 `recall_count`（有效召回次数），计算动态记忆保持权重：
   $$w_{\text{mem}} = \exp\!\left(-\frac{\Delta t_{\text{days}}}{H_0 \cdot \left(1 + \beta\ln(1 + c_{\text{recall}})\right)\cdot\left(1 + \gamma\,a_{\text{affect}}\right)}\right)$$
   被反复印证或情绪显著的经历自然延长半衰期，无人在意的琐事平滑淡化。晋升仍严格满足多来源、跨日跨度、重复确认、冲突检查与隐私门控——**单次玩笑、单次争论或模型推测绝不直接升级**[cite: 1]。

### 5.3 P1 休眠期 = 海马体批量巩固事务

复用既有 P1 休眠窗口，将其升级为离线单事务批处理任务（不影响在线响应延迟，单测可独立触发）：

1. **候选结算**：扫描 `memory_candidates`，对满足跨日/多源规则门控且无冲突的条目提交审批队列或（在人工放开后）晋升至 `deep_memories`。
2. **记忆代谢**：批量更新记忆衰减分、归档过期的 `prospective_notes`、对已撤回正式记忆关联的深层记忆执行联级降权或失效标记。
3. **隐式反馈与可选有界残差微调（Phase 6，默认关闭）**：若开启 `MLP_RESIDUAL_ENABLED=true`，汇总当日该群满足样本门槛（如有效发言 $N \ge 5$）的 120 秒接话正负反馈均值 $\bar{y}_g \in [-1, 1]$，按极小步长更新该群专属残差 $r_g = (r_{\text{reply}}, r_{\text{sticker}})$：
   $$r_g \leftarrow \text{clip}\!\left((1 - \lambda)\,r_g + \eta\,\bar{y}_g,\ -0.15,\ +0.15\right) \quad (\lambda=0.05,\ \eta=0.02)$$
   任何时候关闭开关或执行重置命令即可将 $r_g$ 清零回退。

---

## 六、数据库 Schema 扩展与目录清单

### 6.1 SQLite 扩展与新增表（保持现有 `memory.db` 契约兼容）

| 表名 | 类型 | 核心字段 | 用途与边界 |
| :--- | :--- | :--- | :--- |
| `summaries` | 扩展 | `covered_start_id`, `covered_end_id`, `estimated_tokens`, `model_name`, `model_version`, `prompt_version`, `source_hash`, `status` (`active`/`superseded`/`failed`) | 摘要水位与幂等审计 |
| `context_windows` | 新增 | `id`, `session_id`, `start_message_id`, `end_message_id`, `input_token_estimate`, `selected_message_ids`, `selected_summary_ids`, `ranker_name`, `ranker_version`, `created_at` | 上下文选择审计（不存未脱敏全量 Prompt） |
| `memory_candidates` | 新增 | `id`, `session_id`, `user_id`, `category`, `content`, `source_message_ids`, `source_memory_ids`, `confidence`, `affect_intensity`, `stability_score`, `promotion_score`, `conflict_score`, `model_name`, `model_version`, `feature_version`, `status`, `expires_at`, `created_at`, `updated_at` | 深层记忆晋升暂存队列 |
| `deep_memories` | 新增 | `id`, `scope_id`, `category`, `content`, `source_memory_ids`, `affect_intensity`, `recall_count`, `stability_score`, `last_confirmed_at`, `model_name`, `model_version`, `feature_version`, `status`, `expires_at`, `created_at`, `updated_at` | 可追溯、可撤回的跨时间深层记忆 |
| `prospective_notes` | 新增 | `id`, `scope_id`, `target_user_id`, `topic_hint`, `content`, `source_message_id`, `status` (`pending`/`done`/`expired`/`retracted`), `expires_at`, `created_at`, `updated_at` | 受控前瞻小纸条（按群隔离、自动过期） |
| `relation_state` | 新增/扩展 | `scope_id`, `user_id`, `familiarity`, `affinity`, `recent_friction`, `interaction_count`, `last_interacted_at`, `updated_at` | 分人关系标量（供 MLP-A/B 感知亲疏） |
| `group_simulation_state` | 新增 | `scope_id`, `listening_mode`, `social_mode`, `safety_mode`, `resource_mode`, `action_budget`, `cooldown_until`, `residual_reply`, `residual_sticker`, `state_version`, `updated_at` | 分群状态快照与有界残差持久化（静默环形缓存仍仅驻内存）[cite: 1] |

### 6.2 拟定目录与文件清单

严格遵循单文件 ~500 行上限与「纯计算 / I/O 分离」规范[cite: 1]：

```text
ChatRobot/
├── runtime/
│   ├── models/                          # [本地产物，.gitignore] ONNX 与 .npz/.meta.json
│   └── telemetry/                       # [本地产物，.gitignore] 脱敏特征与隐式反馈 JSONL
├── src/core/neural/                     # 纯核心神经推理子包（零 integrations/adapters 依赖）
│   ├── __init__.py
│   ├── contracts.py                     # PerceptionFrame / AffectSignal / PacingDecision / MemoryScore
│   ├── numpy_mlp.py                     # 纯 NumPy 前向、标准化、tanh/softmax、schema 强校验
│   ├── features.py                      # 唯一事实来源特征提取器（训练与线上共用）
│   ├── onnx_encoder.py                  # 可选 onnxruntime + tokenizers 封装与 200ms 超时降级
│   ├── perception.py                    # 单次构建 PerceptionFrame 入口
│   ├── affect_scorer.py                 # MlpAffectScorer + LegacyAffectScorer
│   ├── pacing_scorer.py                 # MlpPacingScorer + LegacyPacingScorer + 抖动采样与残差叠加
│   ├── memory_scorer.py                 # MlpMemoryScorer + LegacyMemoryScorer + 衰减强化基线
│   └── telemetry.py                     # 异步安全脱敏 JSONL 埋点与 120s 接话反馈回填
├── src/core/simulation/                 # 纯仿真状态机与睡眠巩固编排
│   ├── reducer.py                       # 纯函数 reduce_simulation_state (含迟滞与全局注意力)
│   └── sleep_consolidation.py           # P1 休眠期单事务批量巩固逻辑
├── tools/
│   ├── ml_export_samples.py             # 使用 sqlite3.Connection.backup() 从只读副本导出冷启动样本
│   ├── ml_train_pacing.py               # 离线 PyTorch 训练 MLP-B 并导出 .npz + meta.json
│   ├── ml_train_affect.py               # 离线编码 + PyTorch 多任务训练 MLP-A 并导出
│   ├── ml_train_memory.py               # 离线训练 MemoryScorer 并导出
│   └── ml_eval_shadow.py                # 影子日志分布对比与离线回放报告工具
└── tests/modules/
    ├── test_numpy_mlp.py                # 内存微型权重、限幅、NaN/schema 损坏回退
    ├── test_neural_features.py          # 特征维度、归一化与训练/线上一致性
    ├── test_affect_pacing_scorers.py    # 影子模式、公域隐私隔离与模式分叉、ONNX 缺失静默降级、残差限幅
    ├── test_dual_timescale_state.py     # 快慢情绪稳态收敛、防刷屏窗口、施密特迟滞防抖动
    ├── test_simulation_reducer.py       # 纯 Reducer 状态转移、全局注意力、INTERNAL_TICK、重放幂等
    ├── test_memory_scorer_sleep.py      # 固定保留项、前瞻小纸条门控、P1 睡眠巩固原子事务
    └── test_neural_telemetry.py         # 临时目录埋点与接话回填（零生产库接触）
```

---

## 七、数据制备、降级链与风险防线

### 7.1 数据制备与防过拟合

* **只读冷启动抽取**：`tools/ml_export_samples.py` 强制通过 `sqlite3.Connection.backup()` 拷贝临时只读副本提取历史样本，绝不锁写生产 `memory.db`。
* **MLP-B 样本（500–1500 条隐式反馈 + 50 条边界精标）**：以“机器人发言后 120 秒内是否产生群友自然接话或互动”为正负隐式标签；严禁直接拿旧规则 `if/else` 的输出当标签拟合，避免复制僵硬规则。
* **MLP-A 样本（250–400 条精标多任务样本）**：覆盖夸奖哄人、玩梗互动、求助分享、吐槽抱怨、轻度调侃、踩雷冒犯与 14 个日常表情包桶，依托 512 维中文句向量先验，每类 20–30 条高质量样本即可稳健泛化。
* **过拟合与特征漂移约束**：隐藏层锁定宽度（32 / 64），启用 `Dropout(0.2–0.3)` + `Weight Decay(1e-2)` + 5 折交叉验证早停；所有 `tools/ml_train_*.py` 必须直接导入 `src/core/neural/features.py`，确保训练与线上特征 100% 一致[cite: 1]。

### 7.2 降级链与隐私边界

```text
MLP 可用且版本/维度匹配       → 规则初筛 + MLP 软建议 (+ 可选有界残差)
MLP 超时 / 异常 / NaN / 错配  → 对应 Legacy 规则评分器（打印脱敏降级原因）
模型文件缺失或 ONNX 未安装    → 既有规则与确定性状态机（进程正常启动）
数据库事务写入失败            → 保留原始消息，回滚事务，不推进摘要与记忆水位[cite: 1]
```

* **隐私铁律**：群聊深层记忆、关系标量与前瞻小纸条严格按规范化 `scope_id` 隔离（如 `qq:group:`、`qq:dm:`、`wx:group:`、`wx:dm:`）；owner 记忆遵循既有 owner/public 隔离；MLP 不得创建或推断跨平台身份映射；公域经历只能经脱敏后单向回流私域；核心人设 `id_snapshot.md` 永远只读；Cookie、API Key 与未脱敏私密文本禁止进入特征埋点与审计表；删除或撤回正式记忆时同步使依赖它的深层记忆失效[cite: 1]。

### 7.3 风险与应对矩阵

| 风险项 | 触发后果 | 工程防线 |
| :--- | :--- | :--- |
| **连续刷屏打穿情绪** | 状态瞬时跌停或误入 P1 休眠 | 单次 `tanh` 硬限幅 + 5 分钟总增量滑窗上限 + 慢心境低通惯性 |
| **精力临界值反复横跳** | 在正常与疲惫间频繁抽搐 | 资源区域施密特迟滞双阈值（`<35` 进疲惫，`>55` 恢复） |
| **ONNX 编码阻塞主循环** | 并发消息拖慢心跳与收发 | 统一经 `asyncio.to_thread()` 卸载，设 200ms 超时即回退 legacy |
| **长期在线适应跑偏** | 机器人变得过吵、高冷或话风失真 | 主干权重冻结 + 分群残差硬限幅 `[-0.15, 0.15]` + L2 回归衰减 + 一键清零 |
| **前瞻小纸条过度打扰** | 像机器人闹钟一样反复念叨 | 每群上限 ≤5 条、强制 TTL、单次触发即归档、仅在相关对象/语境出现时唤起 |
| **公域误触发或隐私串台** | B 站或抖音评论区出现异常私密回复 | `is_public_channel=True` 物理阻断私域读取和写入，允许的 MLP-A / `public_comment` 路径只消费公开输入并经过核心门禁 |

---

## 八、分阶段施工顺序与离线验收门禁

### 8.1 分阶段施工路线（Phase 0 ~ Phase 6）

* **Phase 0：统一神经推理底座与共享感知帧**
  * 新增 `src/core/neural/{__init__,contracts,numpy_mlp,features,perception,telemetry}.py`、`tools/ml_export_samples.py` 与 `.env` 配置项。
  * 开启低侵入脱敏埋点，沉淀真实样本与 legacy 基线，**零业务行为变更**。
* **Phase 1：MLP-B 节奏模型与影子闭环**
  * 落地 `pacing_scorer.py`、`ml_train_pacing.py`、`ml_eval_shadow.py`，接入 `trigger_policy.py` 与 `listening_window.py`。
  * 跑通「导出 → 训练 → 导出 `.npz` → 影子挂机 3–5 天 → 分布评估」全闭环，确认 `p_reply` 无坍缩、触发频率波动在基线 ±25% 内且推理 P99 < 2ms[cite: 1]。
* **Phase 2：ONNX 句向量、MLP-A 与双时间尺度情绪**
  * 落地 `onnx_encoder.py`、`affect_scorer.py`、`ml_train_affect.py`，更新 `pyproject.toml` 可选依赖组 `neural`；在 `state_math.py` 实现快慢双尺度情绪公式与受限增量入口。
  * 验证无 `onnxruntime` / 无模型文件环境 100% 通过单测，编码+前向 P99 < 25ms、常驻内存增量 < 220MB、7 天状态仿真无锁死[cite: 1]。
* **Phase 3：分层仿真状态机增强（迟滞 + 全局注意力 + `INTERNAL_TICK`）**
  * 落地 `core/simulation/reducer.py` 与 `group_simulation_state` 持久化；引入 `WAIT_FOLLOWUP`、`COOLDOWN`、每群动作预算、施密特迟滞阈值、全局 `AttentionState` 与低频 `INTERNAL_TICK`。
  * 保持既有监听窗口硬门禁不变，补齐状态转换审计。
* **Phase 4：上下文换新审计与 `MemoryScorer`**
  * 扩展 `summaries` 字段并新增 `context_windows` 审计表；接入 `MemoryScorer` 影子评分与动态遗忘强化基线。
  * 经离线回放验证固定保留项零丢失后，按开关开启规则门控后的上下文候选重排。
* **Phase 5：活体记忆闭环与 P1 睡眠巩固**
  * 新增 `relation_state`、`prospective_notes`、`memory_candidates`、`deep_memories` 表及 `sleep_consolidation.py`。
  * 将关系标量接入 `PerceptionFrame`；P1 休眠期先以“候选生成 + 人工确认”模式运行，确认无噪声后再放开受控自动晋升；建立冲突、过期、撤回与来源追踪。
* **Phase 6：分步实弹放量与可选有界分群残差**
  * 严格按风险由低到高切流：**1. MLP-A 出站配图 → 2. MLP-B 回复延迟与插嘴概率 → 3. MLP-A 驱动双尺度情绪增量 → 4. `MemoryScorer` 重排与前瞻呼应 → 5. 开启 `MLP_RESIDUAL_ENABLED` 慢速分群适应**。
  * 将实测边界样本（反话调侃、深夜冷场、多人连发、跨天呼应）固化为离线回归集。

### 8.2 离线验收清单与标准命令

所有测试必须使用固定输入、内存假模型与临时 SQLite 数据库，严禁访问真实外网、LLM、WebSocket 或生产实例库[cite: 1]。

* **神经推理验收**：模型缺失、损坏、超时、版本/特征不匹配、NaN 输出 100% 回退 legacy；输出与残差严格在硬边界内；训练与线上特征维度、顺序、归一化一致；影子模式零行为副作用；`PerceptionFrame` 单条消息仅编码一次。
* **情绪与状态机验收**：快情绪指数衰减、慢心境稳态收敛且 5 分钟刷屏无法打穿边界；施密特迟滞双阈值在临界震荡输入下零抖动；重复事件幂等不重发；发送失败不推进“已回复”状态；多群并发正确反映 `AttentionState` 负载且重启不跨群串状态；公域、低精力、休眠、静音、额度耗尽均保持硬门禁。
* **上下文与活体记忆验收**：固定保留项绝不被重排删除；摘要失败时原始消息保留且水位不推进；单次玩笑不得进入 `deep_memories`；前瞻小纸条遵守数量上限、TTL、单次触发归档与群间隔离；撤回正式记忆联级失效关联深层记忆；owner/public 隔离在规则与 MLP 两条路径下均成立；P1 睡眠巩固事务中断后无半条脏数据。

标准门禁命令（工具未安装时须明确记录为未执行，不得标为通过）[cite: 1]：

```bash
python -m unittest discover -s tests -v
python -m ruff check <本轮修改的 Python 文件>
python -m mypy --explicit-package-bases --follow-imports=skip <本轮修改的 Python 文件>
```

实施过程中，任何单个 Phase 的代码改动与配置变更均以本文档的模块边界、硬门禁、降级链与离线验收项为最终准绳；若某阶段影子指标未达预期，优先通过独立 `.env` 开关回退至 `legacy` 并在离线回归集上调优后再切流。

---

## 九、现有功能替换、兼容与旧实现清理

### 9.1 替换目标与当前基线

本计划进入施工后，当前规则型状态、节奏和上下文功能是迁移基线。目标是逐步替换其内部决策实现，保留跨模块调用契约和确定性安全边界。

当前基线包括：

- `core/persona/state.py` 维护 `global_state id=1`，并提供时间推进、信号观察和响应门禁。
- `core/persona/state_math.py` 提供规则型物理信号和阈值计算。
- `core/context_attention.py` 已经负责上下文关注度和历史选择。
- `core/pacing.py` 已经负责消息合并、群聊冷却和动态插话跟踪。
- `core/persona/lifecycle.py` 已经负责睡眠、精力和主动行为门禁。
- `core/memory/database.py` 与 `core/memory/migrations.py` 的当前数据库基线是 schema v5。

这些模块不能被当作空白入口。施工前要为每个旧入口建立调用清单、返回值清单和测试清单。

### 9.2 单一事实来源与兼容门面

替换后仍然只保留一套有效状态和一套有效决策结果：

- `StateEngine` 继续作为跨模块公共门面，内部实现可以改为 reducer、快慢情绪和 MLP 组合。
- MLP、仿真 reducer 和睡眠巩固不得直接写 `global_state`、记忆表或时间线。
- `mood` 在兼容期继续可读。其值由快情绪、慢心境和现有边界规则按固定公式派生，不能出现两个独立写入来源。
- `ContextAttentionEngine` 和 `pacing.py` 的公共调用入口在切换完成前继续有效，内部可以转发到新 scorer。
- `PublishGate`、公开频道物理隔离、显式指令路由、P1 低精力门禁和 owner/public 隔离继续由确定性代码负责。

内部类名、文件拆分、模型推理库、特征缓存方式和 reducer 的局部数据结构由施工 Agent 自主选择。固定内容只有公共契约、状态语义、持久化边界、隐私边界和验收结果。

### 9.3 状态和数据库迁移

1. 从现有 `global_state` 读取单一 `mood`，初始化快情绪和慢心境。初始化公式由施工 Agent 选择，但必须记录并能在离线回放中复现。
2. 保留旧字段读取能力，新增字段使用明确默认值，禁止用 NULL 语义替代状态含义。
3. 由运行时治理计划统一定义 schema v5 到目标版本的迁移编号、备份和恢复流程。本文只约定新增表和字段的语义，不重复实现迁移器。
4. 迁移必须使用 `sqlite3.Connection.backup()`，测试只能使用临时数据库。
5. `relation_state` 保存熟悉度、亲近度和近期摩擦等数值状态。现有 `user_relations` 继续保存文本关系或关系说明，两者必须有明确读写归属。
6. `prospective_notes`、`deep_memories`、`memory_candidates` 和 `context_windows` 都需要来源、状态、时间范围和撤回或过期字段，避免产生无法清理的永久记忆。
7. 迁移失败时恢复到最后一个完整事务，不推进摘要、记忆或状态水位，也不改写 `id_snapshot.md`。

### 9.4 替换切换与临时开关

现有 Phase 0 到 Phase 6 保持原有方向，增加以下切换规则：

- Phase 0 到 Phase 4 允许记录影子结果，但影子结果不能写业务状态。
- Phase 1 的节奏替换先只影响内部评分，达到回放门槛后再替换触发建议。
- Phase 2 的双时间情绪先通过 `StateEngine` 兼容入口提供有效情绪，再替换旧的规则增量计算。
- Phase 3 的 `AttentionState` 和 reducer 先接管状态转移，再移除重复的旧转移分支。
- Phase 4 和 Phase 5 的记忆评分、睡眠巩固必须先完成迁移和事务验收，之后才允许进入正式写入路径。
- Phase 6 的残差开关只作为受控放量和回滚工具，不得成为新的隐式策略输入。

开关名称和配置结构由施工 Agent 选择，但每个开关必须同时存在于 `.env.example` 和 `src/core/config.py`，必须写明默认值、读取位置、回滚效果和最终清理条件。开关不能决定公共频道硬门禁，也不能让模型绕过 `PublishGate`。

### 9.5 旧函数、代码和接口的清理

旧实现的删除遵循“先转发、再停用、最后删除”的顺序：

1. **转发期**
   - 保留 `StateEngine.advance_time`、`observe_signal`、现有上下文选择和节奏控制的公共入口。
   - 入口内部转发到新 reducer 或 scorer，保留参数和返回值兼容。
2. **停用期**
   - 通过静态引用搜索确认旧规则函数只剩兼容包装、迁移读取或测试专用引用。
   - 通过离线回放确认新路径覆盖正常消息、群聊静默、休眠、主人私聊、公共频道和后台 tick。
   - 停止旧路径写入，只保留必要的读取兼容。
3. **删除期**
   - 删除无调用的旧规则函数、旧评分器、重复的状态转移分支和已弃用配置键。
   - 保留历史数据库读取所需的迁移代码，删除旧数据库写入格式。
   - 更新测试名称和文档引用，确保没有通过动态导入或工具脚本继续调用旧入口。

清理前必须保存本 Phase 的代码版本、模型产物、配置快照、数据库备份和离线回放报告。清理后重新运行全量单测、迁移测试、状态回放和公共频道隔离测试。

### 9.6 回滚规则

- 状态或 scorer 异常时，关闭对应临时开关，继续使用 legacy 评分或兼容门面。
- 数据库迁移异常时恢复最后一个完整备份，不通过删除 `memory.db` 回滚。
- 模型文件损坏、版本不匹配、NaN、超时或依赖缺失时回退到确定性规则路径。
- 回滚不撤销已经成功写入的历史消息，只恢复未来的决策和写入路径。
- 回滚期间禁止新旧路径同时写入同一状态、同一摘要或同一记忆记录。

### 9.7 替换完成条件与离线验收

一个 Phase 只有同时满足以下条件才算完成：

- 新路径已成为唯一正式写入路径。
- 旧入口只剩兼容读取，或者已经完成无引用删除。
- 同一输入在固定回放中得到可解释且可复现的结果。
- 公共频道、低精力、休眠、静音、额度和 owner/public 隔离与现有基线一致。
- 失败、取消、发送失败和数据库事务中断都不会推进错误水位。
- 迁移、备份、恢复和撤回测试通过。
- `python -m unittest discover -s tests -v`、`python tools/verify_offline.py` 以及本轮修改文件的 ruff 和 mypy 检查通过。工具未安装时明确记录未执行。
