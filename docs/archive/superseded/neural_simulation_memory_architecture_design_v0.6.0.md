> **[SUPERSEDED]** 已合并入 `docs/ROADMAP.md`，仅作历史参考；文中旧路径与排期不再有效，以 ROADMAP 为准。当前唯一路线图：[ROADMAP.md](../../ROADMAP.md)。

# MUAI 跨平台单一生命体神经仿真与记忆架构设计书

> **架构定位**：服务于 **MUAI（Multi-platform Unified Agent Interface）——基于 Google Gemini API 的单一生命体跨平台陪伴机器人**。\
> **文档性质**：全新统一的全局演进架构蓝图，当前施工聚焦高频兴趣 IM（QQ）与开放视频平台（B 站刷视频与发评论）。其他平台只在第三章未来平台扩展预留中保留契约。\
> **施工原则**：严格按 Phase 逐阶段交付；每阶段均可独立离线验收与一键回滚，不破坏现有确定性安全护栏与 `memory.db` 契约。\
> **创建日期**：2026-12-28

---

## 一、架构总纲：灵魂共享、策略分叉、社交圈隔离

过去将“拟人增强”局限在单一群聊管线、并用简单布尔值一刀切屏蔽公域的做法，会让多平台系统割裂为“QQ 拟人引擎 + 外挂视频脚本”。本架构的核心思想，是建立一套**与具体平台解耦的单一生命体内核**，通过三条铁律实现真正的跨平台统一：

1. **灵魂与底盘全局唯一（Shared Single Lifeform）**：全系统仅维护一套双时间尺度情绪与精力底盘（`StateEngine`）、一个全局注意力焦点（`AttentionState`）、一个共享的本地中文句向量底座（`OnnxSentenceEncoder`）以及统一的 P1 休眠巩固事务。当前施工覆盖 QQ 与 B 站，未来平台通过同一生命体内核接入。
2. **交互策略按渠道画像分叉（Forked by `ChannelProfile`）**：内核绝不写死平台名，而是由各平台 Adapter 注入不可变的 `ChannelProfile` 能力与风控画像。高频群聊、半开放熟人聊天、短视频内向消费、公域发评论共用同一条控制主干，但在节律模型、情绪阻尼、延迟区间与配额上自动分叉。
3. **社交圈与隐私实行单向膜隔离（Unidirectional Privacy Membrane）**：不同平台的社交关系、群聊记忆与前瞻小纸条按命名空间 `scope_id` 彻底物理隔离；**公域刷视频与发评产生的脱敏经历可单向滋养私域聊天，私域与主人信息绝不允许倒灌公域**。

### 四个永久停机边界（绝对不交给 MLP）

扩展到全局并不意味着万物皆模型。以下四类路径永久由确定性代码独占，神经打分层只做观察或直接短路：

* **显式指令与运维管理**：斜杠命令、静音开关、配置热重载、记忆撤回、数据库备份与迁移。
* **主人私聊的响应确定性**：主人发消息时，情绪与记忆模型正常参与理解与召回，但绝不由 `PacingScorer` 按概率随机已读不回。
* **复杂认知与语言生成**：本地 MLP 与纯 Reducer 只承担 0-Token 直觉分诊、情绪涟漪、节奏控制与候选排序；复杂推理、多步工具调用与高质量表达全权交由 Google Gemini API。
* **核心人设与最终落盘/发布**：只读 `id_snapshot.md` 核心 DNA、数据库原子事务、公域脱敏审查与 `PublishGate` 永远归确定性代码管辖。

---

## 二、全局五层运行时架构

```text
[多端感官与内源入口]
  QQ 群/私聊  |  B 站刷视频与评论  |  定时时钟 (INTERNAL_TICK)
                                        │
                  (薄 Adapter 注入标准化 RuntimeEvent + ChannelProfile)
                                        ▼
[Layer 1: 全局前置硬门禁 (100% 确定性)]
  显式指令路由 / 黑白名单 / 平台风控熔断 (412·限流·验证码) / P1 休眠拦截 / 隐私分级
                                        │ (未短路)
                                        ▼
[Layer 2: 全局共享感知服务 (0-Token 本地底座)]
  PerceptionFrame (单次构建，向下游广播)
    ├── 清洗文本 + 词面统计
    ├── 可选 OnnxSentenceEncoder (配置与元数据声明维度 D, CPU 5-15ms)
    └── 当前 scope 关系快照 (公域置空) + 全局注意力负载 (attention_load)
                                        │
                                        ▼
[Layer 3: 可插拔局部神经打分层 (纯 NumPy，按 ChannelProfile 路由)]
  ├── AffectScorer (MLP-A，全局复用)
  │     ├── 快情绪/精力/社交电量受限增量 (按渠道施加不同阻尼限幅)
  │     ├── 语境分 (friendliness / provocation / heat) -> 公域高 provocation 一票否决
  │     └── 14 桶日常表情包概率 (仅 supports_stickers=True 消费)
  ├── PacingScorer 策略族 (按 interaction_mode 路由)
  │     ├── realtime_group / semi_open_im -> IM 节奏模型 (含可选有界残差)
  │     ├── public_comment               -> 公域发评节奏 (长停留、防秒评、禁残差)
  │     └── passive_consume              -> 浏览节律与兴趣匹配
  └── MemoryScorer (全局复用，仅在规则与隐私初筛之后执行重排)
                                        │
                                        ▼
[Layer 4: 单一生命体状态内核 (纯 Reducer，无副作用)]
  ├── 全局共享：StateEngine (快情绪 + 慢心境 + 迟滞资源态) + AttentionState (唯一焦点)
  └── 分域隔离：按 scope_id 隔离的监听/社交/安全/预算状态 + 单楼止损计数器
                                        │
                                        ▼ (若决策允许行动)
[Layer 5: 单向隐私膜 + 上下文装配 + 全局 PublishGate]
  固定保留项 + 权限内记忆重排 -> Gemini API 生成 (+ 出站配图) -> 脱敏与配额总闸
                                        │
                                        ▼
               发言 / 0-Token 纯表情 / 公域发评 / 继续浏览 / 静默等待

================================================================================
[离线循环：P1 休眠海马体巩固事务 (单事务批处理，零在线延迟影响)]
  脱敏埋点与分渠道隐式反馈 -> 候选记忆规则门控晋升 (memory_candidates -> deep_memories)
                          -> 记忆遗忘强化结算 + 过期前瞻小纸条归档
                          -> [可选 Phase 8] 仅允许渠道的有界分群残差微调
```

---

## 三、跨平台抽象契约：`ChannelProfile` 与命名空间隔离

### 3.1 `ChannelProfile` 能力与风控画像

`is_public_channel` 在过渡期继续作为兼容性的公共频道硬门禁，由各平台 Adapter 在入站时注入不可变 `ChannelProfile` 承接更细的能力画像，并在全部调用方迁移完成后逐步退场。核心层只认能力字段，不认平台名：

```python
from dataclasses import dataclass


@dataclass(frozen=True)
class ChannelProfile:
    interaction_mode: str              # "realtime_group" | "semi_open_im" | "semi_open_feed"
                                       # | "passive_consume" | "public_comment"
    risk_tier: str                     # "low" | "medium" | "strict"
    supports_stickers: bool            # 纯文本公开评论渠道为 False
    allow_proactive_interject: bool    # 是否允许主动插话或主动发评
    allow_online_residual: bool        # 半开放渠道与公域强制 False
    affect_mood_cap: float             # 单次快情绪注入硬上限（QQ、B 站公域分别配置）
    provocation_block_threshold: float # 高争议/引战直接静默熔断阈值 (公域更严格)
    delay_bounds: tuple[float, float]  # 响应延迟合法区间 (秒)
    max_thread_turns: int | None       # 单楼/单帖最大互动轮次 (公域止损，如 2；IM 可为 None)
    daily_action_cap: int              # 确定性日主动动作硬上限
    memory_read_scope: str             # "full_private" | "scope_only" | "public_readonly"
    memory_write_scope: str            # "full_private" | "scope_only" | "experience_only"
```

Adapter 只负责平台协议、签名、限速、风险事实检测和执行结果上报。核心 Reducer 与 `PublishGate` 统一负责冷却、平台日配额、`MAX_THREAD_TURNS` 单楼止损、风险状态和最终发布决策。

### 3.2 当前三类典型场景的能力映射矩阵

| 平台场景 | `interaction_mode` | MLP-A 职责与情绪限幅 | 节律策略与延迟 | 状态机与风控约束 | 记忆读写权限 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **QQ 群聊** | `realtime_group` | 全开（含 14 桶表情），`affect_mood_cap=6.0` | `IM_MLP-B` + 可选有界残差，延迟 $0.8\text{--}12\text{ s}$ | `WAIT_FOLLOWUP` + 群动作预算 | 读写本群上下文、关系、深层与前瞻记忆 |
| **B 站刷视频** | `passive_consume` | 语义兴趣共鸣 + 微幅情绪回流，`affect_mood_cap=2.0` | 浏览节奏控制，不占发评配额 | 消耗精力并抬高 `attention_load` | 仅写入脱敏个人观看经历 |
| **B 站发评论与回复** | `public_comment` | 兴趣共鸣 + **高 `provocation` 一票否决**，`affect_mood_cap=1.5` | `PublicCommentPacing`（禁用残差），停留 $20\text{--}180\text{ s}$ | 平台日配额 + 412/频控指数退避 + 单楼 $\le 2$ 轮止损 | **禁读一切私域/关系/前瞻记忆**；仅写去重审计与脱敏经历 |

### 3.3 全局命名空间 `scope_id` 规范

所有持久化表与状态快照的 `scope_id` 强制带平台与类型前缀，禁止任何隐式跨平台身份合并：

* `qq:group:<id>` / `qq:dm:<id>`
* `wx:group:<id>` / `wx:dm:<id>` / `wx:moments`（未来平台扩展预留）
* `bili:feed` / `bili:comment:<oid>`

### 3.4 未来平台扩展预留

微信、抖音和其他平台只在本节保留契约预留，不进入当前 Phase 0 – Phase 9 施工排期。未来 Adapter 需要复用 `ChannelProfile`、规范化 `scope_id`、核心 Reducer、能力门禁和 `PublishGate`，平台 DTO、认证、线程字段和风控事实仍留在各自 integration 与 Adapter。

预留示例：

* `wx:group:<id>` / `wx:dm:<id>` / `wx:moments`
* `dy:feed` / `dy:comment:<aweme_id>`

---

## 四、本地 0-Token 神经底座（`core/neural/`）

### 4.1 共享感知帧与协议契约（`src/core/neural/contracts.py`）

单条入站事件或视频消费事件仅构建一次 `PerceptionFrame`，向下游所有 Scorer 广播，杜绝重复编码并保证语义视图一致。跨模块严格使用不可变 `dataclass` 与 `Protocol`：

```python
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class RelationSnapshot:
    familiarity: float                     # [0.0, 1.0]
    affinity: float                        # [-1.0, 1.0]
    recent_friction: float                 # [0.0, 1.0]


@dataclass(frozen=True)
class PerceptionFrame:
    scope_id: str
    profile: ChannelProfile
    cleaned_text: str
    embedding: tuple[float, ...] | None    # 由配置与模型元数据声明的 D 维或 None (降级态)
    lexical_features: tuple[float, ...]
    relation: RelationSnapshot | None      # 公域强制为 None
    attention_load: float                  # [0.0, 1.0]
    encoder_version: str


@dataclass(frozen=True)
class AffectSignal:
    delta_mood: float                      # 经 tanh 与 profile.affect_mood_cap 双重限幅
    delta_energy: float                    # 硬限幅 [-3.0, 3.0]
    delta_social_battery: float            # 硬限幅 [-4.0, 4.0]
    friendliness: float                    # [0.0, 1.0]
    provocation: float                     # [0.0, 1.0]
    heat: float                            # [0.0, 1.0]
    sticker_bucket_scores: tuple[tuple[str, float], ...]
    source: str                            # "mlp" | "legacy"


@dataclass(frozen=True)
class PacingDecision:
    action_probability: float              # 回复概率或主动发评概率 [0.0, 1.0]
    delay_seconds: float                   # 受 profile.delay_bounds 裁剪
    pure_sticker_probability: float        # supports_stickers=False 时强制 0.0
    residual_applied: float                # 审计记录
    source: str                            # "mlp" | "legacy"


@dataclass(frozen=True)
class MemoryScore:
    relevance_score: float
    stability_score: float
    promotion_score: float
    conflict_score: float
    budget_hint: float
    source: str                            # "mlp" | "legacy"
```

### 4.2 三大 Scorer 的全局分工

1. **MLP-A（`AffectScorer`，全平台通用）**：
   * 结构：`Linear(D+K+R, 64) -> ReLU -> 多任务头`，其中 `D` 由配置与模型元数据声明，纯 NumPy 前向。
   * 私域/半开放 IM 中提供情绪增量、语境分与 14 个日常表情包桶分布（遵守 `low_` $0.25\times$ 降权，不干涉 `_` 规则桶）。
   * 公域视频与评论中作为 **0-Token 兴趣共鸣 + 引战防御滤镜**：若 `provocation >= profile.provocation_block_threshold`，确定性门禁直接静默拦截，不消耗 Gemini Token 也不陷入对线；情绪增量受 `affect_mood_cap` 强阻尼，防止公域喷子污染私域心境。
2. **MLP-B（`PacingScorer` 策略族，按 `interaction_mode` 隔离）**：
   * `realtime_group` / `semi_open_im`：输入时段 $\sin/\cos$、距上次发言秒数、近 5 分钟消息密度、兴趣分、双尺度情绪与精力、是否主人、关系熟悉度、全局 `attention_load` 与 MLP-A 语境分，输出回复概率、对数正态抖动延迟与纯表情概率。
   * `public_comment`：独立策略实现（初期用确定性公式，攒够脱敏样本后可平滑替换为轻量 NumPy MLP），输入视频兴趣匹配度、热评友善/争议度、距上次发评分钟数、当日剩余配额与全局慢心境，输出发评概率与模拟观看停留延迟（$20\text{--}180\text{ s}$），彻底禁用表情桶与在线残差。
3. **`MemoryScorer`（全局复用，可选启用）**：
   * 仅在规则与隐私门控初筛之后，对候选记忆与摘要进行重排和稳定性/冲突/晋升评分，绝不直接写库或越过权限边界。

### 4.3 模型产物、运行依赖与灰度开关

* **运行时依赖红线**：线上仅依赖 `numpy`（必选）及 `onnxruntime` + `tokenizers`（可选依赖组 `neural`，缺失自动降级为 `legacy`）；PyTorch 仅限 `tools/` 离线训练脚本。ONNX 编码统一经 `asyncio.to_thread()` 卸载并设 $200\text{ ms}$ 超时降级。
* **产物强校验**：权重文件存放于不入 Git 的 `runtime/models/`，成对导出 `<name>.npz` 与 `<name>.meta.json`（含 `schema_version`、`feature_version`、`feature_names`、`clip_bounds`）。加载失败、维度不匹配或输出 NaN 时打印单条脱敏 `WARNING` 并无缝切回 `legacy`。
* **环境变量开关**（同步维护于 `.env.example` 与 `src/core/config.py`）：
  * `MLP_MODE=off|shadow|active`（默认 `off`）
  * `MLP_PACING_ENABLED=false` / `MLP_AFFECT_ENABLED=false` / `MLP_MEMORY_ENABLED=false`
  * `MLP_PUBLIC_COMMENT_SCORER_ENABLED=false` / `MLP_RESIDUAL_ENABLED=false`
  * `MLP_TELEMETRY_ENABLED=false`

---

## 五、单一生命体状态内核与纯 Reducer

### 5.1 双时间尺度情绪稳态方程（`state_math.py`）

废除单步数值加减带来的情绪跳变，将情绪拆分为**分钟级快情绪**与**小时/天级慢心境**：

1. **快情绪层** $E_{\text{fast}} \in [-20, 20]$（时间常数 $\tau_{\text{fast}} \approx 25\text{ min}$）：

   $$
   E_{\text{fast}}(t + \Delta t) = \text{clip}\!\left(E_{\text{fast}}(t)\,e^{-\Delta t / \tau_{\text{fast}}} + \Delta_{\text{fast}},\ -20,\ 20\right)
   $$

   其中 $\Delta_{\text{fast}}$ 已通过 `profile.affect_mood_cap` 限幅，且 `StateEngine` 强制施加 5 分钟滑动窗口总增量上限（$|\sum \Delta_{\text{fast}}| \le 12$），防止刷屏打穿情绪。
2. **慢心境层** $M_{\text{slow}} \in [0, 100]$（向人设基线 $M_0$ 回归的 Ornstein-Uhlenbeck 阻尼，$\tau_{\text{slow}} \approx 360\text{ min}$，耦合系数 $\alpha \in [0.15, 0.25]$）：

   $$
   M_{\text{slow}}(t + \Delta t) = \text{clip}\!\left(M_0 + \left(M_{\text{slow}}(t) - M_0\right)e^{-\Delta t / \tau_{\text{slow}}} + \alpha\,\bar{E}_{\text{fast}}\!\left(1 - e^{-\Delta t / \tau_{\text{slow}}}\right),\ 0,\ 100\right)
   $$
3. **对外有效心境**：$M_{\text{eff}} = \text{clip}(M_{\text{slow}} + E_{\text{fast}}, 0, 100)$，在兼容期同步映射给旧版 `mood` 只读接口，保持单一事实来源。数值仅用于调制阈值、延迟与语气，绝不在 Prompt 中机械播报。

### 5.2 正交状态区域与施密特迟滞边界

每个 `scope_id` 维护四个正交区域，避免状态组合爆炸：

```text
监听区域 (Listening) : DORMANT / RANDOM_WINDOW / ACTIVE_DIRECT
社交区域 (Social)    : OBSERVE / ENGAGE / WAIT_FOLLOWUP / COOLDOWN
安全区域 (Safety)    : NORMAL / RATE_LIMITED / MUTED
资源区域 (Resource)  : ENERGETIC / TIRED / RESTING (全局共享，带迟滞边界)
```

资源区域强制采用**施密特迟滞（Hysteresis）双阈值**消除临界抖动：

* `ENERGETIC -> TIRED`：当 `energy < 35`
* `TIRED -> ENERGETIC`：当 `energy > 55`
* `TIRED -> RESTING`：当 `energy < 15`
* `RESTING -> TIRED`：当 `energy > 30` 且满足最小休眠时长

### 5.3 全局单一注意力与纯 Reducer

在分域状态之上，内存维护唯一的 `AttentionState`（记录当前 `focused_scope_id` 与全局标量 `attention_load` $\in [0.0, 1.0]$）。当她在 A 群热聊或正忙于刷视频时，B 群收到的 `attention_load` 升高，自动拉长回复延迟并降低非点名插话意愿，呈现单一主体感而不跨群泄露任何内容。

状态转换收口为无副作用纯函数：

```python
new_scope_state, new_attention, decision = reduce_simulation_state(
    scope_state=current_scope_state,
    attention=current_attention,
    profile=channel_profile,
    event=event,
    now_monotonic=now,
)
```

统一事件枚举覆盖多平台与内源时钟：

```text
MESSAGE_RECEIVED / DIRECT_MENTIONED / BOT_REPLIED / FOLLOWUP_RECEIVED
CONTENT_CONSUMED / PUBLIC_REPLY_RECEIVED / COMMENT_POSTED / COMMENT_RISK_BLOCKED
WINDOW_EXPIRED / COOLDOWN_EXPIRED / QUOTA_EXHAUSTED
ADMIN_MUTED / ADMIN_ACTIVATED / ENERGY_CHANGED / INTERNAL_TICK
```

* **公域风控熔断**：收到 `COMMENT_RISK_BLOCKED`（412/限流/验证码）立即切入 `RATE_LIMITED` 或 `MUTED` 并执行指数退避（30 分钟 -> 2 小时 -> 当日暂停主动发评）。
* **公域单楼止损**：在 `public_comment` 模式下，同一评论楼层互动达到 `profile.max_thread_turns`（默认 2 轮）后强制切入该帖 `COOLDOWN`，杜绝长楼对线。

---

## 六、单向隐私膜、活体记忆与 P1 睡眠巩固

### 6.1 单向隐私膜与上下文换新

* **私域 / 半开放 IM 读取**：固定保留项（当前连发批次、引用提及、权限上下文、最小时间尾部）永不被删除；候选池（滚动摘要、本域正式记忆、本域深层记忆、命中的前瞻小纸条、**以及公域脱敏个人经历线索**）经 `MemoryScorer` 重排后按 Token 预算确定性裁剪。
* **公域发评读取**：仅允许读取不可变核心人设、公开兴趣标签、全局慢心境（只读）与当前视频/评论楼文本；物理禁止读取任何私聊/群聊、主人记忆、`relation_state`、`prospective_notes` 与 `deep_memories`。
* **公域出站审查**：`PublishGate` 对当前开放平台草稿执行确定性脱敏门禁，拦截包含主人称呼、私密群名或违禁词的文本。

### 6.2 四层活体记忆与动态遗忘强化

1. **滚动摘要（`summaries`）**：记录消息区间、Token 估算、来源哈希与版本；写入失败不推进水位。
2. **正式记忆 + 关系滤镜（`relation_state`）**：在既有事实与文本关系外，按 `(scope_id, user_id)` 维护确定性滑动更新的 `familiarity`、`affinity`、`recent_friction`（公域禁止写入）。
3. **前瞻小纸条（`prospective_notes`）**：记录明确可验证的跨日轻量待提事项（如某人周三答辩），强制每域上限 $\le 5$ 条、TTL 3–7 天、自然提及 1 次即归档 `done`，严禁跨域召回。
4. **深层记忆（`deep_memories`）**：引入写入情绪强度 $a_{\text{affect}}$ 与有效召回次数 $c_{\text{recall}}$ 计算动态保持权重：

   $$
   w_{\text{mem}} = \exp\!\left(-\frac{\Delta t_{\text{days}}}{H_0 \cdot \left(1 + \beta\ln(1 + c_{\text{recall}})\right)\cdot\left(1 + \gamma\,a_{\text{affect}}\right)}\right)
   $$

   晋升必须满足多来源、跨日跨度、重复确认、冲突检查与隐私门控；单次玩笑、单次争论或模型推测绝不升级。

### 6.3 P1 休眠期 = 海马体批量巩固事务

复用既有 P1 休眠窗口，执行离线单事务批处理：

1. **候选结算**：扫描 `memory_candidates`，对通过规则门控的条目提交人工审批或受控晋升至 `deep_memories`。
2. **记忆代谢**：更新记忆保持权重、归档过期 `prospective_notes`、联级失效依赖已撤回正式记忆的深层记忆。
3. **可选有界残差微调（Phase 8，默认关闭）**：仅对 `profile.allow_online_residual=True` 且当日有效样本 $N \ge 5$ 的渠道，按隐式反馈均值 $\bar{y}_g \in [-1, 1]$ 极慢速更新专属残差：

   $$
   r_g \leftarrow \text{clip}\!\left((1 - \lambda)\,r_g + \eta\,\bar{y}_g,\ -0.15,\ +0.15\right) \quad (\lambda=0.05,\ \eta=0.02)
   $$

---

## 七、数据库 Schema 扩展与目录结构

### 7.1 SQLite 扩展表（兼容现有 `memory.db` schema v5）

| 表名 | 类型 | 核心字段 | 用途与边界 |
| :--- | :--- | :--- | :--- |
| `summaries` | 扩展 | `covered_start_id`, `covered_end_id`, `estimated_tokens`, `model_name`, `model_version`, `prompt_version`, `source_hash`, `status` | 摘要水位与幂等审计 |
| `context_windows` | 新增 | `id`, `scope_id`, `start_message_id`, `end_message_id`, `input_token_estimate`, `selected_message_ids`, `selected_summary_ids`, `ranker_name`, `ranker_version`, `created_at` | 上下文选择审计（不含未脱敏全量 Prompt） |
| `memory_candidates` | 新增 | `id`, `scope_id`, `user_id`, `category`, `content`, `source_message_ids`, `source_memory_ids`, `confidence`, `affect_intensity`, `stability_score`, `promotion_score`, `conflict_score`, `model_name`, `model_version`, `feature_version`, `status`, `expires_at`, `created_at`, `updated_at` | 深层记忆晋升暂存队列 |
| `deep_memories` | 新增 | `id`, `scope_id`, `category`, `content`, `source_memory_ids`, `affect_intensity`, `recall_count`, `stability_score`, `last_confirmed_at`, `model_name`, `model_version`, `feature_version`, `status`, `expires_at`, `created_at`, `updated_at` | 可追溯、可撤回的深层记忆 |
| `prospective_notes` | 新增 | `id`, `scope_id`, `target_user_id`, `topic_hint`, `content`, `source_message_id`, `status`, `expires_at`, `created_at`, `updated_at` | 按域隔离、自动过期的前瞻小纸条 |
| `relation_state` | 新增 | `scope_id`, `user_id`, `familiarity`, `affinity`, `recent_friction`, `interaction_count`, `last_interacted_at`, `updated_at` | 分人数值关系滤镜（公域禁写） |
| `public_experience_log` | 新增 | `id`, `platform`, `target_id`, `summary`, `affect_tag`, `thread_turns`, `risk_status`, `expires_at`, `created_at` | 公域发评去重止损与脱敏经历（单向滋养私域） |
| `scope_simulation_state` | 新增 | `scope_id`, `listening_mode`, `social_mode`, `safety_mode`, `resource_mode`, `action_budget`, `cooldown_until`, `residual_reply`, `residual_sticker`, `state_version`, `updated_at` | 分域状态快照与有界残差持久化 |

```text
ChatRobot/
├── runtime/
│   ├── models/                          # [本地产物，.gitignore] ONNX 与 .npz/.meta.json
│   └── telemetry/                       # [本地产物，.gitignore] 按 interaction_mode 分桶的脱敏 JSONL
├── src/core/neural/                     # 零 integrations/adapters 依赖的纯核心子包
│   ├── __init__.py
│   ├── contracts.py                     # ChannelProfile / PerceptionFrame / Scorer 协议
│   ├── numpy_mlp.py                     # 纯 NumPy 前向、标准化、限幅与 schema 强校验
│   ├── features.py                      # 训练与线上共用的唯一事实来源特征提取器
│   ├── onnx_encoder.py                  # 可选 ONNX 句向量前端与 200ms 超时降级
│   ├── perception.py                    # 单次构建 PerceptionFrame 入口
│   ├── affect_scorer.py                 # MlpAffectScorer + LegacyAffectScorer
│   ├── pacing_scorer.py                 # Pacing 策略路由 (IM / PublicComment / Legacy)
│   ├── memory_scorer.py                 # MlpMemoryScorer + LegacyMemoryScorer
│   └── telemetry.py                     # 按渠道分桶的异步脱敏埋点与隐式反馈回填
├── src/core/simulation/
│   ├── reducer.py                       # 纯函数 reduce_simulation_state (迟滞 / 注意力 / 公域止损)
│   └── sleep_consolidation.py           # P1 休眠期单事务批量巩固
├── tools/
│   ├── ml_export_samples.py             # 经 sqlite3.Connection.backup() 从只读副本抽取样本
│   ├── ml_train_pacing.py               # 离线 PyTorch 训练并导出 (按 interaction_mode 隔离)
│   ├── ml_train_affect.py               # 离线多任务训练 MLP-A 并导出
│   ├── ml_train_memory.py               # 离线训练 MemoryScorer 并导出
│   └── ml_eval_shadow.py                # 影子分布对比与离线回放报告工具
└── tests/modules/                       # 全离线单测（固定输入、假模型、临时 SQLite）
```

---

## 八、分阶段施工、替换清理与离线验收

### 8.1 统一施工路线（Phase 0 – Phase 9，仅 QQ + B 站）

完整跨平台细则收口于本总纲。当前施工只安排 QQ 与 B 站，微信、抖音和其他平台不建立实施 Phase，仅保留 ChannelProfile、scope_id 和 Adapter 扩展约定。

### 8.1.1 发布版本切分

当前 Phase 0 – Phase 9 收敛为三个维护版本，暂不增加更多版本：

* **v0.6.1**：Phase 0 – Phase 3，完成协议与基线冻结、Reducer 最小门禁、顺序提交与迁移底座、B 站官方摘要读取及 `media_cache` 迁移。
* **v0.6.2**：Phase 4 – Phase 6，完成 B 站评论安全骨架、神经底座与 MLP-A、双尺度状态内核和公域止损扩展。
* **v0.6.3**：Phase 7 – Phase 9，完成 QQ/B 站策略分叉、记忆与睡眠巩固迁移、兼容门面收敛及旧实现清理。
* **v0.7.0**：仅在上述三个版本完成并通过完整离线验收后使用发布代号 **Soma（中文代号“灵枢”）**。该代号不用于 v0.6.x 的施工版本或中间提交。

* **Phase 0：协议与基线冻结**
  * 固定 `ChannelProfile`、`scope_id`、能力枚举、标准化平台风险事件、单向隐私膜和 `id_snapshot.md` 只读规则。
  * 建立乱序、取消、超时、公共频道和数据库异常的离线回放。
* **Phase 1：运行时门禁与 Reducer 最小骨架**
  * 建立 `core/simulation/reducer.py` 最小实现，先支持冷却、日配额、风险状态和 `MAX_THREAD_TURNS` 单楼止损。
  * Adapter 只上报平台事实，核心 Reducer 与 `PublishGate` 负责风控决策。
* **Phase 2：顺序提交与迁移底座**
  * 建立入站序号、有序提交、等待预算、取消释放、SQLite backup 和迁移恢复框架。
  * 只迁移本阶段运行时状态表 `scope_simulation_state`，不提前迁移 `media_cache` 或新记忆表。
* **Phase 3：B 站官方摘要读取与 `media_cache` 迁移**
  * 接入官方摘要、章节和字幕来源，转换为中立 `VideoReport`。
  * 仅在本阶段迁移 `media_cache`，保持 `video:bili:<bvid>` 契约。
* **Phase 4：B 站评论能力安全骨架**
  * 接入评论检测、线程归属、dry-run、人工审批、严格白名单和标准化风险事件。
  * 在 Phase 5 的 `provocation` 与 Phase 7 的 `public_comment` 就位前，发评只能使用 dry-run、人工审批或严格白名单。
  * 追加公域事件和核心止损状态，不让 Adapter 自行维护业务冷却。
  * 建立 `public_experience_log` 的最小评论去重、线程止损和风险审计记录，正式脱敏经历回流放到 Phase 8。
* **Phase 5：神经底座与 MLP-A**
  * 接入 `PerceptionFrame`、配置驱动的句向量编码、MLP-A 和 `provocation` 风险信号。
  * B 站公域使用强情绪阻尼，物理阻断私域记忆、关系和主人信息。
* **Phase 6：状态内核扩展**
  * 在最小 Reducer 上追加双时间尺度情绪、施密特迟滞、全局 `AttentionState` 和 `INTERNAL_TICK`。
  * 本阶段验收后清理被替换的旧状态写入分支。
* **Phase 7：策略分叉与 B 站公域发评**
  * 依次启用 `realtime_group`（QQ）、`passive_consume`（B 站）和 `public_comment`（B 站）。
  * 本阶段验收后清理被替换的旧节奏写入分支。
* **Phase 8：记忆与 P1 睡眠巩固**
  * 统一迁移 `relation_state`、`context_windows`、`memory_candidates`、`deep_memories`、`prospective_notes` 和 `public_experience_log`。
  * 本阶段验收后清理被替换的旧记忆写入分支。
* **Phase 9：最终兼容门面与废弃项清理**
  * 收敛兼容入口，删除无引用旧函数、旧写入路径、重复能力判断和废弃配置。
  * 保留历史数据库读取和迁移所需的兼容代码，完成最终离线回放和备份恢复验收。

### 8.2 旧实现替换、清理与回滚纪律

* **单一事实来源与兼容门面**：`StateEngine`、`ContextAttentionEngine` 与 `pacing.py` 保持跨模块公共门面，内部逐步转发至新 Reducer 与 Scorer；旧 `mood` 字段由快慢情绪按固定公式派生，严禁双写。
* **三步清理顺序**：严格执行**转发期 -> 停用期（静态搜索 + 离线回放验证） -> 删除期**；清理前必须保存代码版本、配置快照、数据库 `backup()` 副本与回放报告。
* **秒级回滚**：模型异常/损坏/超时自动降级 `legacy`；关闭 `.env` 开关即可停止新策略写入；数据库迁移异常时从最近完整备份恢复，绝不通过删除 `memory.db` 回滚。

### 8.3 离线验收清单与标准命令

所有验收必须使用固定输入、内存假模型与临时 SQLite 数据库，严禁访问外网、真实 Gemini API、WebSocket 或生产库：

* **契约与降级**：模型缺失、损坏、超时、版本错配、NaN 输出 100% 回退 `legacy`；`PerceptionFrame` 单事件仅编码一次；`ChannelProfile` 正确隔离各平台延迟、表情、残差与情绪上限。
* **状态机与公域防线**：快慢情绪稳态收敛且 5 分钟刷屏不打穿边界；施密特迟滞零抖动；公域高 `provocation` 稳定拦截、`COMMENT_RISK_BLOCKED` 正确触发指数退避、单楼满轮次强制 `COOLDOWN`；主人通道与显式指令不被 `PacingScorer` 拦截。
* **隐私膜与记忆事务**：公域路径物理无法读取私域/主人/关系/前瞻表；公域脱敏经历可单向注入私域上下文；固定保留项不被删除；单次玩笑不进 `deep_memories`；P1 睡眠巩固事务中断无半条脏数据。

标准验证命令（工具未安装时须如实记录未执行）：

```bash
python -m unittest discover -s tests -v
python tools/verify_offline.py
python -m ruff check <本轮修改的 Python 文件>
python -m mypy --explicit-package-bases --follow-imports=skip <本轮修改的 Python 文件>
```
