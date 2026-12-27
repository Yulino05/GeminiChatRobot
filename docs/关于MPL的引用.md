# MUAI 本地双微型 MLP 拟人化增强计划书

> 本文档按 `AGENTS.md` 的版本计划书规范编写，承载阶段性架构设计、协议契约、文件清单、验收门禁与回滚步骤；实施时严格按 Phase 逐阶段交付，一次只执行一个 Phase[cite: 3]。

## 1. 背景、目标与硬边界

当前 MUAI 的群聊触发（`trigger_policy.py` / `listening_window.py`）、状态演算（`state_math.py`）和日常表情包路由主要依赖确定性规则，容易在边界阈值附近呈现出“阶跃感”和固定节奏[cite: 3]。本计划引入**本地 0 Token 的双微型 MLP 串联引擎**，在不增加主模型 API 费用、不破坏现有四层解耦架构的前提下，提升交互的**行为拟人感**与**情绪过渡平滑度**[cite: 3]。

### 核心目标
* **情绪与意图软感知（MLP-A）**：引入 `onnxruntime` + 25MB 级 INT8 中文句向量模型作为冻结语义前端，接微型 MLP 输出受限情绪增量与 14 个日常表情包桶分布。
* **插嘴与回复节奏拟人化（MLP-B）**：基于纯数值上下文特征，输出连续插嘴概率、带自然抖动的回复延迟与纯表情包互动倾向。
* **可验证、可观测、秒级回滚**：全链路支持影子模式（Shadow Mode）对比，任意组件缺权重、报错或关闭时无感退回既有 `legacy` 规则实现。

### 不可逾越的红线（Non-Goals）
* **不接管硬风控**：公域物理隔离（`is_public_channel=True`）、白名单、B 站 412 熔断、P1 低精力休眠拦截、显式斜杠指令路由继续 100% 归确定性代码管辖，公域渠道一律跳过 MLP-B 插嘴与私密状态写入。
* **不取代状态机主公式**：MLP-A 仅输出经 `tanh` 限幅的单次增量，自然恢复、衰减与边界截断仍由 `StateEngine` 与 `state_math.py` 统一结算。
* **不污染静态人设与生产库**：严禁改写只读 `id_snapshot.md`；离线特征埋点写入独立 JSONL 文件，单测严禁触碰生产 `memory.db` 或发起任何真实网络/磁盘大模型请求。
* **不引入重型训练依赖到运行时**：`ChatRobot/` 线上推理仅允许依赖 `numpy`（必选）及 `onnxruntime` + `tokenizers`（可选扩展，缺失时自动降级）；PyTorch 仅用于离线训练脚本[cite: 3]。

---

## 2. 总体架构：双微型 MLP 串联设计

```text
入站消息 (群聊 / 私聊)
   │
   ├─[硬门禁前置] 公开渠道 / 斜杠指令 / P1休眠 / 黑白名单 ──→ 按原逻辑直接路由或拦截
   │
   ▼
[本地语义前端] OnnxSentenceEncoder (冻结 bge-small-zh-v1.5 INT8, ~25MB, CPU 5~15ms)
   │  └─ 输出 512 维句向量 (不可用时平滑降级为 legacy 规则)
   ▼
[MLP-A: AffectScorer] (纯 NumPy 2层全连接: 512+K → 64 → 多任务头)
   ├─→ Δstate: (Δmood, Δenergy, Δsocial_battery) 经 tanh 限幅 → 交给 StateEngine
   ├─→ sticker_probs[14]: 14个日常情绪桶概率 (遵循 low_ 0.25x 降权，不干涉 `_` 规则桶)
   └─→ context_scores[3]: (友善度 / 挑衅度 / 互动热度)
             │
             ▼ (拼接时段、距上条间隔、消息密度、兴趣分、四维状态、是否主人等 15~20 维数值)
[MLP-B: PacingScorer] (纯 NumPy 2层全连接: D → 32 → 3头)
   ├─→ p_reply ∈ [0, 1]      → 送入 trigger_policy 伯努利采样仲裁
   ├─→ delay_sec > 0         → 叠加对数正态抖动，模拟思考与打字节奏
   └─→ p_sticker ∈ [0, 1]    → 决定是否 0 Token 纯表情包反应
   │
   ▼
[出站配图复用] 主 LLM 生成回复文本 → 复用 Encoder + MLP-A 挑最贴合语气的日常表情包
```

### 双模块输入输出明细

| 模块 | 网络规模 | 输入特征 | 输出与硬限幅 | 介入点 |
| :--- | :--- | :--- | :--- | :--- |
| **OnnxSentenceEncoder** | 冻结预训练 INT8 ONNX（约 25MB） | 清洗后单条中文文本（截断 ≤128 token） | L2 归一化 512 维向量 `list[float]` / `ndarray` | `core/neural/` 公共基础设施 |
| **MLP-A (`AffectScorer`)** | `Linear(512+K, 64) → ReLU → Linear` | 512 维句向量 + K 维词面统计（长度、标点密度、是否 `@`、互动词命中） | `Δmood ∈ [-6, 6]`、`Δenergy ∈ [-3, 3]`、`Δsocial_battery ∈ [-4, 4]`；14 桶 Softmax；3 维语境分 | 入站状态评估、`reply_pipeline.py` 出站配图 |
| **MLP-B (`PacingScorer`)** | `Linear(D, 32) → ReLU → Linear` | 15～20 维数值（小时正余弦、距上次发言秒数、近 5 分钟消息密度、兴趣命中分、四维状态、是否主人、MLP-A 3 维语境分） | `p_reply ∈ [0.0, 1.0]`、`delay_sec ∈ [0.8, 12.0]`、`p_sticker ∈ [0.0, 1.0]` | `trigger_policy.py`、`listening_window.py`[cite: 3] |

---

## 3. 跨模块协议、配置与模型产物契约

### 3.1 公共协议与值对象（收口至 `core/protocol.py` 或 `core/neural/contracts.py`）
跨模块严格使用不可变 `dataclass` 与 `Protocol`，禁止裸 `dict` 穿透核心链路[cite: 3]：

```python
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class AffectSignal:
    delta_mood: float              # 硬限幅 [-6.0, 6.0]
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
    source: str                    # "mlp" | "legacy"


class TextEncoder(Protocol):
    @property
    def dim(self) -> int: ...
    def encode(self, text: str) -> list[float]: ...


class AffectScorer(Protocol):
    def score(self, text: str, lexical_features: tuple[float, ...]) -> AffectSignal: ...


class PacingScorer(Protocol):
    def decide(self, features: tuple[float, ...]) -> PacingDecision: ...
```

### 3.2 环境变量与配置键（唯一事实来源：`ChatRobot/.env.example` 与 `src/core/config.py`）
* `MLP_MODE`：`off`（默认，纯 `legacy`）/ `shadow`（影子对比仅落日志）/ `active`（实弹生效）。
* `MLP_PACING_ENABLED`：`false`（独立开关 MLP-B，便于分阶段灰度）。
* `MLP_AFFECT_ENABLED`：`false`（独立开关 MLP-A）。
* `MLP_TELEMETRY_ENABLED`：`false`（是否采集离线特征与接话反馈样本）。
* `MLP_MODEL_DIR`：默认 `runtime/models`（存放 `.npz`、`meta.json` 与 `.onnx` 文件，已由 `runtime/` 纳入 `.gitignore`，绝不入库）。
* `MLP_ENCODER_MODEL_PATH`：默认 `runtime/models/bge_small_zh_int8/model.onnx`。
* `MLP_ENCODER_TOKENIZER_PATH`：默认 `runtime/models/bge_small_zh_int8/tokenizer.json`[cite: 3]。

### 3.3 权重文件产物规范（`runtime/models/`）
* 每个 MLP 导出为一对文件：`<name>.npz`（仅含 `W1, b1, W2, b2, feat_mean, feat_std` 浮点数组）+ `<name>.meta.json`（记录 `schema_version`、`feature_names` 严格顺序、`label_names`、`clip_bounds`、训练时间戳与验证集指标）。
* 加载器启动时强制校验 `schema_version`、`feature_names` 与矩阵维度；任何不匹配或文件缺失时打印单条 `WARNING` 并自动回退至 `LegacyAffectScorer` / `LegacyPacingScorer`，绝不阻断机器人启动。

---

## 4. 拟定目录与文件清单

按 `AGENTS.md` 单文件 ~500 行上限与「纯计算 / I/O 分离」约束拆分[cite: 3]：

```text
ChatRobot/
├── runtime/
│   ├── models/                          # [本地产物，不入 Git] ONNX 与 .npz/.meta.json
│   └── telemetry/                       # [本地产物，不入 Git] 特征与隐式反馈 JSONL
├── src/core/neural/                     # 新增纯核心子包（零 integrations/adapters 依赖）
│   ├── __init__.py
│   ├── contracts.py                     # AffectSignal / PacingDecision / Protocol 定义
│   ├── numpy_mlp.py                     # 纯 NumPy 前向推理、标准化、tanh/softmax、schema 校验
│   ├── features.py                      # 纯函数特征提取器（唯一事实来源，训练/线上共用）
│   ├── onnx_encoder.py                  # 可选 onnxruntime + tokenizers 封装与超时/异常降级
│   ├── affect_scorer.py                 # MlpAffectScorer + LegacyAffectScorer
│   ├── pacing_scorer.py                 # MlpPacingScorer + LegacyPacingScorer + 抖动采样
│   └── telemetry.py                     # 异步安全 JSONL 特征埋点与 2 分钟接话反馈回填
├── tools/
│   ├── ml_export_samples.py             # 从 memory.db 备份副本抽取冷启动历史样本（只读）
│   ├── ml_train_pacing.py               # 离线 PyTorch 训练 MLP-B 并导出 .npz + meta.json
│   ├── ml_train_affect.py               # 离线编码 + PyTorch 多任务训练 MLP-A 并导出
│   └── ml_eval_shadow.py                # 分析影子日志，输出规则 vs MLP 分布对比报告
└── tests/modules/
    ├── test_numpy_mlp.py                # 内存微型权重前向、越界限幅、schema 损坏回退
    ├── test_neural_features.py          # 特征维度、归一化边界、训练/线上一致性
    ├── test_affect_pacing_scorers.py    # 影子模式、公域跳过、ONNX 缺失静默降级
    └── test_neural_telemetry.py         # 临时目录埋点与接话标注回填（零生产库接触）
```

---

## 5. 分阶段施工计划（Phase 0 ~ Phase 3）

严格遵循逐阶段交付：每个 Phase 独立提交验收，完成前不跨入下一阶段[cite: 3]。

### Phase 0：特征契约、纯 NumPy 推理底座与埋点采集
* **目标**：建立 `core/neural/` 纯计算底座与开关配置，开启低侵入特征埋点，开始沉淀真实群聊数据，**不改变机器人任何现有发言行为**。
* **改动范围**：新增 `src/core/neural/{__init__,contracts,numpy_mlp,features,telemetry}.py`、`tools/ml_export_samples.py`；最小化更新 `.env.example`、`config_values.py`、`config.py` 及 `trigger_policy.py`（仅在 `MLP_TELEMETRY_ENABLED=true` 时记录特征与 2 分钟接话反馈）；新增对应 `tests/modules/` 单测。
* **禁止触碰**：`StateEngine` 计算公式、`reply_pipeline.py` 主逻辑、`instances/`、`personas/`、`docs/UPDATELOG.md`。
* **验收命令**：
  * `python -m unittest discover -s tests -v`
  * `python -m ruff check <changed_files>`
  * `python -m mypy --explicit-package-bases --follow-imports=skip <changed_files>`
* **回滚策略**：设置 `MLP_TELEMETRY_ENABLED=false` 即完全关闭埋点，零业务影响[cite: 3]。

### Phase 1：落地 MLP-B（群聊插嘴与回复节奏控制）
* **目标**：率先跑通「离线训练 → 导出 `.npz` → 纯 NumPy 线上推理 → 影子对比 → 开关切流」完整闭环。
* **改动范围**：新增 `src/core/neural/pacing_scorer.py`、`tools/ml_train_pacing.py`、`tools/ml_eval_shadow.py`；在 `trigger_policy.py`、`listening_window.py` 与 `brain.py` 装配 `PacingScorer`（默认 `LegacyPacingScorer`），接入 `shadow` 对比日志；补充 `tests/modules/` 与 `tests/main_process/` 串联测试（验证 `is_public_channel=True`、P1 休眠、斜杠指令 100% 绕过 MLP-B）。
* **禁止触碰**：B 站适配器、`StateEngine`、`stickers/` 规则桶、`id_snapshot.md`。
* **验收指标**：
  * 全部离线单测与静态检查通过；
  * 影子模式挂机 3～5 天后，运行 `ml_eval_shadow.py` 确认：`p_reply` 分布平滑无全 0/全 1 坍缩、群聊插嘴总频率波动控制在既有基线的 ±25% 内、单次推理 P99 < 2ms。
* **回滚策略**：`.env` 设置 `MLP_PACING_ENABLED=false` 或 `MLP_MODE=off`（支持热重载），立即退回 `LegacyPacingScorer`[cite: 3]。

### Phase 2：引入本地 ONNX 句向量与 MLP-A（情绪驱动与表情包路由）
* **目标**：部署 25MB INT8 中文句向量前端，上线多任务 MLP-A，实现 0 Token 本地情绪微调与 14 日常桶表情包路由（含入站反应与出站配图）。
* **改动范围**：新增 `src/core/neural/onnx_encoder.py`、`src/core/neural/affect_scorer.py`、`tools/ml_train_affect.py`；在 `brain.py` / `reply_pipeline.py` 注入 `AffectScorer`；通过 `StateEngine` 新增受限增量接收入口（严禁绕过 `advance_time` 与自然恢复边界）；更新 `pyproject.toml` 新增可选依赖组 `[project.optional-dependencies] neural = ["numpy", "onnxruntime", "tokenizers"]`；补充离线单测（Mock 向量输出，同时覆盖 `onnxruntime` 未安装或模型损坏时的降级路径）。
* **禁止触碰**：`_` 前缀 0 Token 规则桶、`low_` 降权算法、`owner_signal_note` 私密隔离规则、两段式 `video_watcher` 链路。
* **验收指标**：
  * 离线单测在「无模型文件」与「无 `onnxruntime`」环境下均 100% 通过；
  * 本地压测：单句编码 + MLP-A 前向总耗时 P99 < 25ms，进程常驻内存增量 < 220MB；
  * 7 天状态仿真：确认叠加 `Δstate` 后状态机无长期锁死低电量或频繁误入 P1 休眠现象。
* **回滚策略**：`.env` 设置 `MLP_AFFECT_ENABLED=false` 即切回 `LegacyAffectScorer`，状态机与表情包立即恢复既有逻辑[cite: 3]。

### Phase 3：影子实测调优与灰度放量
* **目标**：基于真实群聊影子日志完成一轮人工复盘与小样本纠偏微调，分步切换实弹。
* **切换顺序**：
  1. 仅放开 **MLP-A 出站配图**（风险最低，肉眼最直观）；
  2. 放开 **MLP-B 回复延迟抖动与插嘴概率**（观察 3 天群聊体感，防变话痨或高冷）；
  3. 最后放开 **MLP-A 驱动 `StateEngine` 受限情绪增量**（同步核对 `bot.log` 中四维状态曲线）[cite: 3]。
* **固化资产**：将实测中暴露出的典型边界场景（如反话调侃、深夜冷场、多人连发刷屏）沉淀为固定回归集，供后续重新训练权重前自动验证。

---

## 6. 数据制备与防过拟合策略

小参数 MLP 效果成败 80% 在数据质量，不在堆层数：

* **MLP-B 训练集（500～1500 条隐式反馈 + 50 条边界精标）**：
  * 通过 `tools/ml_export_samples.py` 使用 `sqlite3.Connection.backup()` 拷贝生产 `memory.db` 到临时只读副本再提取特征（绝不锁写生产库）[cite: 3]。
  * **隐式标签**：机器人发言后 120 秒内有群友自然接话或互动标为正例，发言后冷场或被无视标为负例；同时结合 Phase 0 埋点日志。
  * **严禁直接拟合旧规则**：不拿旧 `if/else` 的触发结果当标签去训模型，否则只是复制出更难调的规则副本。
* **MLP-A 训练集（250～400 条人工精标，多任务共享底座）**：
  * 从真实历史消息抽样覆盖 6 类典型互动（哄人夸奖、轻松玩梗、求助分享、吐槽抱怨、轻度调侃、踩雷冒犯）及 14 个日常表情包桶，人工标注期望的 `(Δmood, Δenergy, Δsocial_battery)` 档位与最匹配的 1～2 个表情包桶。
  * 因前端 512 维句向量已自带强中文语义先验，每类 20～30 条高质量样本即可获得稳健泛化。
* **训练防过拟合约束**：
  * 固定隐藏层宽度（32 / 64），启用 `Dropout(0.2~0.3)` + `Weight Decay (1e-2)` + 5 折交叉验证早停；
  * `tools/ml_train_*.py` 必须直接调用 `src/core/neural/features.py` 生成训练特征，严格遵守单一事实来源，杜绝训练与线上特征漂移[cite: 3]。

---

## 7. 风险与应对矩阵

| 风险项 | 触发后果 | 工程防线 |
| :--- | :--- | :--- |
| **连续刷屏把情绪打穿** | 状态机短时间跌停或爆表 | 单次输出经 `tanh` 硬限幅，叠加 `StateEngine` 滑动窗口总变化上限与冷却衰减 |
| **ONNX 推理阻塞事件循环** | 并发消息时拖慢 QQ/B 站心跳 | 编码调用统一经 `asyncio.to_thread()` 卸载至线程池，并设 200ms 超时降级 |
| **模型文件损坏或版本错配** | 机器人启动崩溃或输出 NaN | 加载期强制校验 `schema_version`、`feature_names` 与 `isfinite`，失败静默切 `legacy` |
| **冷启动群聊过吵或过冷** | 拟人感不升反降 | 强制先跑 3～5 天 `shadow` 模式，通过 `ml_eval_shadow.py` 核对触发率后再放量 |
| **公域误触发或隐私串台** | B 站评论区出现异常行为 | `is_public_channel=True` 在进入 `neural/` 前直接物理短路跳过[cite: 3] |

---

这份计划书可以直接存为仓库里的 `docs/MLP_ANTHROPOMORPHISM_PLAN.md`。你打算先从 **Phase 0** 开始让我帮你写一份可以直接丢给 Coding Agent 执行的施工提示词，还是想先细化一下 **15～20 维具体特征列表** 或 **14 个表情包桶的标注模板**？