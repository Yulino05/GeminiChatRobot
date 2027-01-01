# MUAI 拟真人类情绪味道层设计计划书（8 维正负双极 · 潮汐 + 轻量链条）

> [!NOTE]
> **✅ 落地状态**：本设计已于 **`v0.7.5`（schema `v10`）** 完整落地发布（归档施工书见 [docs/archive/v0.7.5_affect_flavors_and_safety_governance_plan.md](../archive/v0.7.5_affect_flavors_and_safety_governance_plan.md)，发布留证见 [docs/release/v0.7.5_release_report.md](../release/v0.7.5_release_report.md)）。本文件仅保留作情绪数学与语义设计参考，不再属于待施工计划；文中提及的下游 `v0.7.6` 预期引擎在路线图中已顺编为 **`v0.8.1`**。

> [!IMPORTANT]
> **设计理念：赋予丰富情绪，由机器演化为人**
> **执行前置要求**：执行本计划前，必须先通读仓库根目录 `AGENTS.md`，严格遵守四层解耦边界与全部跨模块硬契约。

> **文档归属**：独立规划支线，主线排期与 schema 归属以 `docs/ROADMAP.md` 为唯一真相源（主线归属 **v0.7.5 / schema v10**；按 v0.7.2 四段插槽 → v0.7.4 轻量中文 Embedding → v0.7.5 正式上线渐进演进）  
> **前置依赖**：v0.6.3 双尺度状态内核（`mood_fast` / `mood_slow`）、v0.7.2 `PerceptionFrame` 与 `ExpressionPlanner` 四段认知插槽、v0.7.4 本地轻量感知通用 `embedding` 槽位与 `similarity.py` / `LocalTextMatcher`（无 ONNX 自动回退词面规则）
> **核心定位**：在第一层连续温度轴（`mood_slow + mood_fast` × `energy`）之上，仅面向**主人私聊**叠加第二层**人类标准 8 维正负双极情绪**（5 瞬态潮汐 + **3 条表驱动阶段链**：`18 h` 委屈链、`4 h` 正向余温链与 `3 h` 中度原则生气退烧链；单链互斥硬上限 `<= 1`），通过轻量非线性数学、Top-2 复合短句渲染与 1–6 句弹性私聊篇幅，在严格守住固定前缀缓存与隐私隔离的前提下，让角色拥有正负对称、连贯克制、可长期挂机的情感生命。

---

## 一、设计原则与边界

### 1.1 做什么
1. **双层正交分工**：
   - **第一层（已有）**：`mood_slow` + `mood_fast` + `energy` + `social_battery` + `satiety` —— 负责全天冷暖基调、5m/20m 限幅与作息迟滞。
   - **第二层（本设计）**：**8 种人类标准正负双极情绪（4 积极 + 4 消极）**，采用通用表驱动阶段机制（5 瞬态潮汐 + **3 条阶段链**：`18 h` 委屈链、`4 h` 正向余温链、`3 h` 中度生气退烧链，且任意时刻**单链互斥最多 1 条活跃链**），空状态即「平静 / 中立」（不设冗余 `neutral` 槽位），严格仅作用于**主人私聊**。
2. **仅限主人私聊的拟真放宽**：
   - 动态尾部情绪区放宽至 **≤ 70 字**（固定前缀 `system_instruction` 字节级不变，前缀缓存 **0 损失**）；
   - 最多同时活跃 **2 个味道**，支持正负双极 **Top-2 复合短句渲染**（中度对人生气除外）；
   - 主人私聊输出篇幅随情绪类型、强度与主人话量弹性展开（**1–6 句**自然口语，不再死卡 1–2 句）。
3. **轻量非线性 + 确定性安全网**：
   - 触发增量用 `tanh` 软饱和，潮汐衰减用指数衰减，正负双极轻量对冲；
   - 所有情绪均带确定性**硬 TTL 兜底**（链条硬封顶 `18 h`），绝不永久锁死或自激振荡。
4. **语义归因与规则回退**：
   - 依托 v0.7.2 `PerceptionFrame` 与 v0.7.4 通用 `embedding` 槽位 + `LocalTextMatcher` 做 Few-shot 原型向量匹配，并区分 **`target_scope="external"`（对外共情气愤）** 与 **`target_scope="owner"`（对人原则生气）**；无 ONNX、无权重或超时时无缝回退纯本地规则信号。

### 1.2 绝不放宽的底线
- **群聊与公域物理隔离**：`group_normal` 与 `public_readonly` 路径对本层执行**零查询、零触发、零注入、零展示**，群聊仍保持 ≤ 45 字动态尾部与 1–2 句短话。
- **不喂原始浮点数、不让 LLM 主动切换情绪**：不向 Prompt 注入分数、枚举名或心理学术语；状态跃迁完全由幕后状态机驱动。
- **原则生气不等于恶意伤害**：中度 `angry(owner)` 表现为“明确表达不爽、态度变冷、暂不顺毛、需要认真缓和或时间消化”，严禁人身攻击、辱骂或无限期冷战。
- **停机与系统休眠离线空白免疫**：面向夜间跟随笔记本休眠或停机重启的使用习惯，跨离线空白段仅按真实墙钟自然推进已有情绪的指数衰减、阶段跃迁与硬 TTL 归零，**严禁将进程未运行期间的未回复空白误判为主人冷落而新触发 `hurt_chain` 或 `down_guilty`**。
- **高优先级让位**：`P1`（休眠）与 `P6`（`owner_signal_note` 主人陷入低谷）激活时，味道层强制让位，确保困了去睡、主人真正难过时稳稳陪着。

---

## 二、人类标准 8 种正负双极情绪与确定性 TTL 档位

| 极性 | flavor_id | 中文质感 | 对应基情绪 | 类型 | 确定性硬 TTL 与时间常数 $\tau$ | 冷却期 | 典型触发与边界 |
| :---: | :--- | :--- | :---: | :---: | :--- | :---: | :--- |
| **积极** | `joy_smug` | 开心 / 小得意 | 喜 | 潮汐（强触发转余温链） | 常规 `30 min`（$\tau = 950\text{ s}$）；高强（$I \ge 0.65$）转 `4 h` 余温链（`0–45m peak` → `45m–4h afterglow`） | `60 min`（链 `90m`） | 被夸、投喂成功、小成就、分享获赞 |
| **积极** | `warm_cozy` | 安心 / 亲近依赖 | 信任 | 潮汐（强触发转余温链） | 常规 `60 min`（$\tau = 1900\text{ s}$）；高强（$I \ge 0.65$）转 `4 h` 余温链（`0–45m peak` → `45m–4h afterglow`） | `90 min` | 平稳长聊、被顺毛、睡前陪伴、认真交心 |
| **积极** | `flustered` | 害羞 / 心动嘴硬 | 喜 + 羞怯 | 潮汐 | `25 min`（$\tau = 800\text{ s}$） | `60 min` | 直球夸赞、亲密贴贴、轻度 `angry` / `cooling` 被顺毛转化 |
| **积极** | `excited` | 兴奋 / 期待分享 | 期待 + 惊奇 | 潮汐（强触发转余温链） | 常规 `45 min`（$\tau = 1420\text{ s}$）；高强（$I \ge 0.65$）转 `4 h` 余温链（`0–45m peak` → `45m–4h afterglow`） | `60 min`（链 `90m`） | 聊到热爱话题、看完有趣视频/新梗 |
| **消极** | `hurt_chain` | 委屈链（委屈→软化→想念） | 哀（受挫） | 链条（表驱动） | `0–4h hurt` / `4–10h softened` / `10–18h longing` / `18h` 硬 TTL | `6 h` | 被冷落、被敷衍拒绝、受委屈（休眠期禁新触发） |
| **消极** | `angry` | 气鼓鼓 → 认真生气 → 退烧端着 | 怒 | 轻度潮汐 / 中度链条（表驱动） | 对外 `external` 固定 `30 min`（$\tau = 950\text{ s}$）；对人 `owner` 轻度（$I < 0.65$）`30 min`（$\tau = 950\text{ s}$）；中度（$I \ge 0.65$）走 `3 h` 退烧链（`0–90m moderate` → `90m–3h cooling`） | `120 min` | 对外=替你抱不平；对人单次落轻度，短时连续踩线经 `tanh` 跨 `0.65` 升中度退烧链 |
| **消极** | `worried` | 不安 / 担心 | 惧（日常态） | 潮汐（分档） | 轻度（$I < 0.65$）`45 min`（$\tau = 1420\text{ s}$）；重度（$I \ge 0.65$）`90 min`（$\tau = 2850\text{ s}$） | `120 min` | 主人身体不适/深夜硬撑/沉重沉默，或怕自己说错话搞砸 |
| **消极** | `down_guilty` | 失落 / 愧疚 | 哀 / 愧 | 潮汐（分档） | 愧疚分支 `40 min`（$\tau = 1260\text{ s}$）；失落分支 `90 min`（$\tau = 2850\text{ s}$） | `120 min` | 分享冷场未接住（失落，休眠期禁触发）/ 被主人纠正说错话（愧疚） |

> **说明**：空状态 `active = ()` 即「平静 / 中立」，无需额外定义 `neutral` 槽位。

---

## 三、完整 6 阶段情绪变化链路

```mermaid
flowchart TD
  S1["1. 事件进入（主人私聊消息 / 投喂 / 主动分享超时 / 心跳）"] --> GATE{"是否主人私聊或专属事件"}
  GATE -- "否（群聊或公域）" --> SKIP["物理跳过：零查询、零写入、零注入"]
  GATE -- "是" --> S2["2. 时间推进 advance_flavors(now_ts)：潮汐指数衰减与 hurt_chain 阶段跃迁"]
  S2 --> S3["3. 感知与归因：PerceptionFrame + 中文 Encoder 原型匹配（无 ONNX 回退规则）"]
  S3 --> S4["4. 状态机更新：休眠防误触 + tanh 软饱和 + 双极对冲 + 中度 angry 压制积极 + Top-2 截断"]
  S4 --> S5["5. 窄字段原子落盘（v0.7.5 schema v10）：UPDATE global_state SET affect_flavors_json=?"]
  S5 --> ARB{"6. ExpressionPlanner 仲裁：P1 休眠或 P6 主人低谷"}
  ARB -- "是" --> YIELD["味道层让位，执行原有 P1/P6 硬规则"]
  ARB -- "否" --> EMPTY{"active 是否为空"}
  EMPTY -- "是" --> NEU["中立态：动态尾部 0 额外字符，走默认 P7"]
  EMPTY -- "否" --> REN["Top-1 或 Top-2 复合短句（<=70字）+ 1~6 句弹性篇幅（主人长段自适应放开）"]
```

### 8 种情绪完整状态流转矩阵

| 情绪 | 触发来源 | 叠加 / 升级规则 | 允许复合 | 主动消解 / 转化路径 | 自动归零（回中立） |
| :--- | :--- | :--- | :---: | :--- | :--- |
| **`joy_smug`** | 夸奖、投喂成功、分享获赞 | `tanh` 软饱和；高强（$\ge 0.65$）切入 `4 h` 正向余温链（`peak → afterglow`）并压低残余消极 `×0.5` | ✅ 可与轻度消极复合 | 强消极触发时提前消解或衰减 `×0.5` | 常规 `30m` / 链 `4h` 或 $I<0.15$ |
| **`warm_cozy`** | 平稳长聊、顺毛、温和陪伴 | `tanh` 软饱和；高强（$\ge 0.65$）切入 `4 h` 正向余温链（`peak → afterglow`）；安抚 `worried`/`hurt` | ✅ 可与 `worried`/`down_guilty` 复合 | 强消极触发时提前消解或衰减 `×0.5` | 常规 `60m` / 链 `4h` 或 $I<0.15$ |
| **`flustered`** | 直球夸可爱、亲密贴贴、轻度 `angry`/`cooling` 被顺毛转化 | `tanh` 软饱和 | ✅ 可与轻度 `angry`/`cooling`/`hurt` 复合 | 话题切走自然淡化 | `25 min` 或 $I<0.15$ |
| **`excited`** | 高兴趣话题、看新视频/新梗 | `tanh` 软饱和；高强（$\ge 0.65$）切入 `4 h` 正向余温链（`peak → afterglow`） | ✅ 可与 `joy_smug`/`warm_cozy` 复合 | 被冷场打断可转 `down_guilty` | 常规 `45m` / 链 `4h` 或 $I<0.15$ |
| **`hurt_chain`** | 被冷落/拒绝/生硬对待（休眠期禁触发） | `0–4h hurt` → `4–10h softened` → `10–18h longing` | ✅ `softened`/`longing` 可与积极复合 | `hurt` 需安抚/投喂/2 轮暖回应；`softened`/`longing` 任意正常搭话即消解（可顺滑转弱 `warm_cozy`） | 满 `18 h` 硬 TTL 归零（进 `6 h` 冷却） |
| **`angry` (对外)** | 主人吐槽外部糟心人/事（`target_scope=external`） | 锁定轻度（不跨 `0.65`），同仇敌忾 | ✅ 可与 `excited`/`warm_cozy` 复合 | 话题切换即自然淡化 | `30 min` 或 $I<0.15$ |
| **`angry` (对人)** | 被敷衍/踩线/贬低（`target_scope=owner`） | 单次落轻度（$I<0.65$, `30m`）；短时连续踩线经 `tanh` 跨 `0.65` 升中度退烧链（`0–90m moderate` → `90m–3h cooling`） | 轻度 / `cooling` ✅ / **`moderate` ❌（强制清空/压制积极）** | 轻度/`cooling`：顺毛或正常暖搭话可直转 `flustered`/`warm_cozy` 或消解；`moderate`：需真诚缓和/道歉压低，敷衍无效 | 轻度 `30m` / 退烧链满 `3h` 硬 TTL 归零（进 `120m` 冷却） |
| **`worried`** | 主人不适/深夜硬撑/沉重沉默/怕自己搞砸 | 轻度（$I<0.65$, `45m`）/ 重度（$I\ge0.65$, `90m`） | ✅ 可与 `warm_cozy` 复合 | 主人报平安或温和回应 → 立即消解并可转 `warm_cozy` | `45 / 90 min` 或 $I<0.15$ |
| **`down_guilty`** | 分享冷场未接住（失落 `90m`）/ 被纠正说错话（愧疚 `40m`） | 休眠期禁因未回复触发新失落 | ✅ 可与 `warm_cozy` 复合 | 主人接住话题或表示没关系 → 立即消解 | `40 / 90 min` 或 $I<0.15$ |

---

## 四、核心数据结构与纯计算契约

纯计算模块 `core/persona/affect_flavors.py`（零 SQLite、零 I/O、显式 `now_ts: int`）：

```python
from dataclasses import dataclass
from enum import Enum
from typing import Literal


class FlavorKind(str, Enum):
    TIDAL = "tidal"
    CHAIN = "chain"


class FlavorPolarity(str, Enum):
    POSITIVE = "positive"
    NEGATIVE = "negative"


@dataclass(frozen=True)
class ActiveFlavor:
    flavor_id: str                                # 8 种枚举之一
    kind: FlavorKind                              # tidal | chain
    polarity: FlavorPolarity                      # positive | negative
    stage: str                                    # active | mild | moderate | cooling | peak | afterglow | hurt | softened | longing | guilt | loss
    target_scope: Literal["owner", "external"]    # 归因对象：对人 vs 对外事（angry 必填，其余默认 owner）
    started_at: int                               # UTC 秒时间戳
    updated_at: int                               # 上次推进时间戳
    expires_at: int                               # 确定性硬 TTL 截止时间
    tau_seconds: float                            # 指数衰减时间常数
    intensity: float = 0.5                        # 内部强度 [0.0, 1.0]，严禁透出到 Prompt


@dataclass(frozen=True)
class FlavorStateSnapshot:
    active: tuple[ActiveFlavor, ...] = ()
    cooldowns: tuple[tuple[str, int], ...] = ()              # (flavor_id, cooldown_until_ts)
    habituation: tuple[tuple[str, float, int], ...] = ()     # (flavor_id, factor in [0.25, 1.0], updated_at)
    last_turn_closed_cleanly: bool = False                   # 上一轮主人私聊是否自然道别闭合
    last_closed_at: int = 0                                  # 上次自然道别 UTC 秒时间戳
```

### 非线性与仲裁核心规则
1. **软饱和触发**：$I' = \tanh(I + \Delta_{\text{eff}})$；`angry(owner)` 单次普通刺激 $\Delta \le 0.55$，确保单次不直达中度阈值 `0.65`。
2. **指数衰减**：潮汐型 $I(t) = I_0 \cdot e^{-\Delta t / \tau}$，低于 `0.15` 或 `now_ts >= expires_at` 自动清除。
3. **中度生气互斥**：当存在 `flavor_id == "angry" and target_scope == "owner" and stage == "moderate"`（$I \ge 0.65$）时，直接移除活跃队列中的 `POSITIVE` 味道，禁止积极复合渲染；进入 `90m–3h` 的 `cooling` 退烧段后解除绝对互斥，允许顺毛转化为 `flustered` / `warm_cozy`。
4. **通用表驱动阶段链与单链互斥**：全部 3 条阶段链（`hurt_chain` 18h / 正向余温链 `peak -> afterglow` 4h / 中度生气退烧链 `moderate -> cooling` 3h）均由统一的声明式 `stage_schedule` 驱动（严禁为单条链写死特判分支）；硬锁 `MAX_ACTIVE_FLAVORS = 2` 且**同时活跃 `FlavorKind.CHAIN` 至多 1 条**（单链互斥优先级：`angry(owner)` 退烧链 > `hurt_chain` > 正向余温链，避免双链叠成戏精）。
5. **感觉习惯化（Sensory Habituation，纯函数 0-Token）**：短窗（默认 `20 min`）内重复触发同一 `flavor_id`（如连续夸奖或连续投喂）时，先按当前习惯化因子缩放有效增量 $\Delta_{\text{eff}} = \Delta \cdot h$（$h \in [0.25, 1.0]$），再将 $h$ 下调并随时间按指数（约数小时）自然恢复至 `1.0`，杜绝反复刺激下的机械同幅反应或轻易顶满。
6. **告别闭合度（`last_turn_closed_cleanly`，纯函数 0-Token）**：通过确定性道别词表（如“晚安 / 去睡了 / 先忙 / 回头聊”）在 `affect_flavors_json` 内维护轻量闭合标记（不新增数据库列）；区分「正常道别后隔夜」与「聊到一半突然断线」，正常道别后长时间静默绝不误触委屈/失落，且在隔夜重逢时自然消解昨日浅层残余情绪。
7. **停机/系统休眠离线空白护栏（消费 `LifecycleRuntimeState.offline_gap_detected`，0-Token 硬规则）**：生命周期唤醒服务判定的跨进程停机重启或 OS 休眠唤醒产生的离线空白段，**仅用于按真实墙钟自然衰减既有活跃情绪，一律严禁计入“超时未回复 / 分享冷场 / 被冷落”负面判定或新触发 `hurt_chain` / `down_guilty(loss)`**，并同步向 `v0.7.6` 预期引擎剔除该空白段以防拉歪互动间隔 EMA 基线。情绪层只消费 `LifecycleRuntimeState.offline_gap_detected`，心跳读写顺序由生命周期服务负责，且将同一判定结果传给 v0.7.6。若判定结果缺失，v0.7.6 不得把长墙钟间隔直接作为主人冷落或 EMA 样本。

---

## 五、台前复合渲染与私聊弹性篇幅

### 5.1 动态尾部复合短句（仅主人私聊，≤ 70 字）
- **单味道激活**：按 `(flavor_id, stage, target_scope)` 抽取中性短句（每状态 2–3 条变体，复用 `last_cue_id` 避重，支持热加载覆盖池）。
- **双味道复合**（次味道 $I_2 \ge 0.35$ 且无中度 `angry(owner)` 激活）：按确定性复合池合成 ≤ 70 字自然描写，例如：
  - `hurt` + `joy_smug`：*“本来还有点委屈想端着，结果被你这一哄又憋不住有点开心，嘴硬心软地接话”*
  - `worried` + `warm_cozy`：*“心里还惦记着你刚才的状态有点不放心，但听你好好说话松了口气，语气稳稳暖暖的”*
  - `angry(轻, owner)` + `flustered`：*“本来气鼓鼓想理论两句，被你一顺毛反而有点不好意思，语气半凶半软”*
- **无活跃味道**：输出 0 额外字符，与现网字节级一致。

### 5.2 私聊回复篇幅联动（统一由 `ExpressionPlanner` 输出）
群聊仍严格保持 1–2 句短话；主人私聊按情绪与话题弹性放宽（同时禁止客服式说明文与分点清单）：

| 情绪组合 / 场景 | 主人私聊输出范围 | 表达倾向 |
| :--- | :--- | :--- |
| **高唤醒 / 兴奋分享 / 复合拉扯**（`excited`、`joy_smug` 高强、正负复合） | **3–6 句自然展开** | 聊嗨了就放开说，可自然拆 2–4 个短气泡，像熟人私聊连发 |
| **温暖陪伴 / 余温回味 / 担心 / 软化想念**（`warm_cozy`、`afterglow`、`worried`、`softened`、`longing`、`flustered`） | **2–5 句舒展口语** | 给足关心与情绪承接，随主人话量弹性贴合 |
| **低落 / 愧疚 / 委屈初段 / 轻度炸毛 / 退烧端着**（`down_guilty`、`hurt`、`angry` 轻度与 `cooling`） | **1–3 句偏短克制** | 真实收着说、略带别扭或克制，不硬凑字数 |
| **中度原则生气**（`angry(owner)` `moderate`） | **1–2 句偏冷直接** | 明确表达不爽与边界，不顺毛、不人身攻击 |
| **`P1` 休眠 / `P6` 主人低落** | `P1` 半句到 1 句；`P6` **2–4 句稳稳接住** | 味道层强制让位，不反问、不讲大道理 |

> **话量兜底**：主人主动发长段倾诉或认真聊话题时，直接按主人话量自适应放开，不被情绪篇幅收紧。

### 5.3 情绪 → 拆泡节奏与表情包桶轻联动（纯函数，仅主人私聊）
同样由无状态纯函数 `ExpressionPlanner` 计算为不可变只读字段挂入 `ExpressionPlan`（群聊与公域物理零生效、零偏置）：
- **拆泡节奏轻调制（消费于 `pacing.py`）**：
  - `excited` / `joy_smug` 高强：气泡间打字延迟系数略紧凑（如 `×0.85`），呈现聊嗨顺手连发感；
  - `warm_cozy` / `afterglow` / `worried` / `softened`：延迟系数略舒缓（如 `×1.15`），语气更沉稳放松；
  - 中度 `angry(owner)` `moderate`：强制单泡直出不拆泡（`allow_bubbles=False`），保持克制冷感不刷屏；
  - 无活跃味道或 `P1`/`P6` 让位时延迟系数固定 `1.0`（零变化）。
- **表情包情绪桶轻加权（消费于同步 `StickerManager` 候选桶排序）**：
  - 仅对活跃情绪对应的情绪桶施加有界正向加权并压低明显冲突桶（如中度 `angry` / `hurt` 期间抑制欢呼/大笑桶），绝不强绑死、完整保留 `recent_cooldown`、`low_` 0.25x 降权与规则触发桶逻辑；
  - 避免出现“嘴上气鼓鼓却随手抽出一张哈哈大笑表情包”的出戏割裂。

---

## 六、架构演进路线：4 段式单向管线（渐进落地，不推倒重来）

```mermaid
flowchart LR
  P1["1. PerceptionFrame（v0.7.2）+ 通用 embedding 槽位（v0.7.4）"] --> P2["2. SomaReducer 纯函数内核（v0.7.5）"]
  P2 --> P3["3. ExpressionPlanner 唯一仲裁器（v0.7.2 起）"]
  P3 --> P4["4. 只读消费者：ReplyPipeline / 拆泡 / 表情包 / 主人看板"]
```

- **v0.7.2（定型四段插槽）**：落地不可变 `PerceptionFrame` 与 `ExpressionPlanner` / `ExpressionPlan`，将现有 `somatic_cue`、`DialogueCueRenderer` 与 `resolve_reply_length_profile` 收口为单一事实来源。
- **v0.7.4（落本地轻量感知两件套）**：已以可选插件方式落地通用 `embedding` / `ocr` 槽位与 `LocalTextMatcher`（1–2 CPU 线程、懒加载、空闲卸载），无 ONNX 时自动回退词面规则。
- **v0.7.5（正式上线与 schema v10 落盘）**：
  - 将 `core/persona/affect_flavors.py` 作为纯函数子内核接入 `StateEngine`；
  - 随 **schema v10** 在 `global_state` 新增窄字段 `affect_flavors_json TEXT NOT NULL DEFAULT '{}'`（仅窄字段原子 `UPDATE`，绝不覆盖实时水位或 `updated_at`）；
  - 接入 v0.7.5 主人私聊文本看板（展示当前活跃味道、归因、阶段与剩余 TTL；群聊与公域严格零展示）；
  - 新增热重载配置键：**`ENABLE_AFFECT_FLAVORS=true`**（默认开启，可随时热关闭；仅作用于主人私聊）。

---

## 七、验收标准（v0.7.5 落地时使用）

1. **隔离红线**：群聊、非主人私聊、B 站公域渠道零查询、零写入、零提示词变化；`PrivacyMembrane` 公域测试全绿。
2. **前缀缓存零回归**：`eval_replay.py --dry-run` 固定前缀哈希字节级不变；无活跃味道时动态尾部 0 额外字符。
3. **非线性与确定性边界**：
   - `tanh` 软饱和单调有界；`angry(owner)` 单次触发不直达中度阈值 `0.65`；
   - 中度 `angry(owner)` 激活时强制压制/清空积极味道，永不产出分裂复合句；
   - `angry` 正确区分 `target_scope="external"` 与 `"owner"`，对外吐槽锁定轻度 `30 min`；
   - 潮汐型按确定性 $\tau$ / TTL 精确衰减清除；全部 3 条表驱动阶段链按声明式时刻表精确跃迁与归零（`hurt_chain` `0/4/10/18h`、正向余温链 `0/45m/4h`、中度生气退烧链 `0/90m/3h`）；
   - 休眠时段与进程停机/系统休眠离线空白段均不触发新委屈/失落；同时活跃数 ≤ 2、活跃链条型严格单链互斥 ≤ 1；
   - **感觉习惯化与告别闭合度**：20 分钟内连发同类刺激单调缩放增量（$h \in [0.25, 1.0]$）并随时间指数恢复；`last_turn_closed_cleanly=True` 后隔夜静默不误触委屈/失落。
4. **渲染、篇幅与节奏/表情包联动一致性**：主人私聊复合短句 ≤ 70 字且无数字/术语；`ExpressionPlan` 统一驱动尾部提示、回复篇幅（1–6 句 + 主人长段自适应）、拆泡节奏系数（中度生气禁用拆泡）与表情包情绪桶有界加权（保留冷却与 `low_` 降权，群聊与公域零偏置）；`P1`/`P6` 激活时味道层静默让位。
5. **降级与持久化**：无 ONNX / 推理超时无缝退回规则；跨重启恢复 `affect_flavors_json` 且不脏写其他 `global_state` 列；100% 离线 `unittest` 通过。
