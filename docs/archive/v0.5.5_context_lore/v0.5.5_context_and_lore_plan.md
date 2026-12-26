# MUAI 语义与语境理解优化施工档案 & 分步对照测试方案

> **适用仓库**：`ChatRobot`（MUAI · 暮暮）\
> **施工目标**：解决当前群聊场景下语义/语境理解与 Agent Harness 方案（如 DeepSeek Harness + Surfcore）存在明显差距的问题，在不破坏现有隐私隔离、状态机、低成本特性及 114 个离线单元测试的前提下，系统性修复上下文断裂、Prompt 噪声过载与指令冲突，并通过可量化的分步对照测试验证每项改动的真实收益。

---

## 1. 问题诊断基线（基于真实请求 Payload 审计）

通过对线上实际发送给 `models/gemini-helium` 的 JSON Payload 审计，定位出导致语义理解退化的 **4 个核心根因**：

1. **上下文启发式重排撕裂因果链（最严重）**
   * `core/context_attention.py` 将历史消息强行拆分为「核心焦点上下文」与「近期群聊氛围背景」。
   * 实际案例：1 分钟前触发错字梗的前因短句（`不许qu` → `这个输入法要干嘛`）因信息密度低被降权打入“氛围背景”并附带“不要强行跨话题接话”警告；而 20 小时前同作者发的无关滑稽表情包却因“同作者+同媒体类型”被顶到“核心焦点”最前面。
   * `core/listening_window.py` 在 `DORMANT` 状态下仅保留 15 条微缓存，活跃群聊唤醒后极易丢失前置铺垫。
2. **推式硬塞无关信息 + 字符截断脏数据**
   * 无论当前聊什么，每轮顶部均全量灌入成员档案与多条关系网（例如聊输入法错字时硬塞 4 条《星际公民》开黑关系）。
   * `[顺嘴可提的近期记忆]` 在无语义关联时强行注入，且存在硬截断残句（如 `UP主“互联网即`）。
3. **System Prompt 过载与同轮微操指令互相打架**
   * `systemInstruction` 塞入约 1500 字固定桥段（小鱼干、姐妹梗、诗人背诗、7 组正反例），正文尾部又挂 13 个表情桶定义与 `[PASS]` 协议，严重稀释模型对群聊潜台词的注意力。
   * 同一轮内同时出现互斥指令：`极短插话（尽量 20 字以内、绝不展开）` + `倾向：1 句、留半截话头` 与 `多气泡习惯（表达 2~3 个短想法用换行分段）` 直接冲突。
4. **单轮扁平日志 + 浅层思考预算**
   * `contents` 仅有单条 `role: "user"` 文本日志，缺少暮暮自身历史回复的原生多轮对话轨迹（`user` / `model` 交替）；叠加 `gemini-helium` + `thinkingLevel: "LOW"`，复杂语境推理预算不足。
   * 细节异常：`systemInstruction` 对象中携带了 `"role": "user"`，需核查 SDK 封装规范。

---

## 2. 施工原则与工程红线（Antigravity 必读）

* **全开关化（Feature Flags）**：所有核心改动必须通过 `.env` 热开关控制，保留旧逻辑作为 Baseline，确保能零成本执行分步对照测试与秒级回滚。
* **零破坏性**：
  * 严禁破坏全平台白名单（Fail-Closed）与按群记忆隔离机制。
  * 严禁破坏 `instances/<id>/memory.db` 现有 Schema 与 `id_snapshot.md` 封存校验逻辑。
  * 施工完成后，原有全部单元测试（`python -m unittest discover -s tests -v`）必须 100% 通过，并补充新逻辑的单元测试。
* **不破坏前缀缓存（Prefix Caching）**：静态人设与动态上下文/指令保持清晰边界，避免每轮在固定前缀中插入动态变量。

---

## 3. 分阶段施工任务清单（Work Packages）

### WP-1：上下文时序重构与双区拆分退役

**涉及文件**：`src/core/context_attention.py`、`src/core/reply_pipeline.py`、`src/core/listening_window.py`、`src/core/config.py`

1. **新增配置开关**：
   * `CONTEXT_MODE=chronological`（可选值：`chronological` | `legacy_split`，默认 `chronological`）。
   * `CONTEXT_WINDOW_SIZE=35`（纯时间序模式下默认拉取最近 35 条消息，含暮暮自己发送的消息）。
   * `CONTEXT_STALE_MEDIA_HOURS=4`（纯时间序模式下，超过该小时数且非连续对话的孤立表情包/图片消息直接过滤，防止隔夜表情包污染当前语境）。
   * `DORMANT_BUFFER_SIZE=35`（将 `listening_window.py` 静默环形微缓存上限从 15 条提升至可配置，默认 35 条）。
2. **重构上下文拼装逻辑**：
   * 当 `CONTEXT_MODE=chronological` 时，**完全取消**「核心焦点 / 氛围背景」双区拆分与启发式重排。
   * 严格按消息时间戳正序输出统一对话流：`[MM-DD HH:MM] 昵称(ID): 内容`，并明确标注暮暮自己的历史回复（例如 `[MM-DD HH:MM] 暮暮(你自己): ...`）。
   * 保留 `legacy_split` 分支供 A/B 对照测试使用。

---

### WP-2：记忆/档案按需门控、截断修复与指令去冲突

**涉及文件**：`src/core/trigger_policy.py`、`src/core/reply_pipeline.py`、`prompts/chat/llm_prompts.md`

1. **成员档案与关系网按需精简**：
   * 新增开关 `INJECT_PROFILES_MODE=minimal`（可选值：`minimal` | `full` | `off`）。
   * `minimal` 模式下：仅注入**当前触发者**以及**最近 10 条消息中出现过的活跃成员**的极简 1 句标签；关系网仅在双方均在最近 10 条消息中同时出现时注入，否则不注入。
2. **近期记忆（`[顺嘴可提的近期记忆]`）门控与截断修复**：
   * 增加相关性门控：仅当当前上下文关键词命中该记忆主题，或处于冷场主动挑话题场景时才注入；日常插话默认静默。
   * **修复硬截断 Bug**：任何摘要/记忆字段严禁按固定字符数粗暴切片（杜绝 `UP主“互联网即` 残句），改为在标点边界截断或限制为完整短句。
3. **消除同轮互斥指令**：
   * 在 `reply_pipeline.py` 与 `llm_prompts.md` 中做互斥路由：
     * 若本轮判定为「短插话」：仅注入简短自然引导（**取消“尽量 20 字以内”和“留半截话头”的双重死锁**，改为“像群友随口接一句或吐槽，简短自然即可”），**绝不注入**「多气泡 2\~3 段」指令。
     * 若本轮判定为「常规/热聊回复」：才允许注入「多气泡习惯」指令。
4. **SDK 规范检查**：
   * 检查 `src/core/llm.py` 中 `systemInstruction` 的构造方式，移除多余的 `"role": "user"` 字段，确保符合 `google-genai 3.x` 官方规范。

---

### WP-3：System Prompt 瘦身与人设彩蛋按需词典化

**涉及文件**：`personas/mumu/persona.md`（或新增精简模板）、`prompts/chat/llm_prompts.md`、`prompts/lexicon/`、`src/core/config.py`

1. **新增开关**：`PROMPT_PROFILE=slim`（可选值：`slim` | `full`）。
2. **构建 `slim` 版核心人设（目标压缩 60%，控制在 250\~350 字内）**：
   * 仅保留核心底色：猫娘「暮暮」的性格基调（乐天、机灵、偶尔傲娇/炸毛）、基本称呼分寸（主人称「主公」、自称「咱/本喵」）、核心表达原则（口语化、无客服腔、不复读、懂装不懂不瞎编）。
   * **剥离常驻剧本**：将「GPT 大姐头 / Claude 二姐 / 千问大小姐 / Grok 掐架 / 专属小鱼干罐子 / 前身诗人背诗 / 7 组长正反例」从常驻 `systemInstruction` 中移出。
   * **按需触发**：将上述姐妹梗、小鱼干、诗人彩蛋迁移至 `prompts/lexicon/` 的 0 Token 关键词触发词典中——群里聊到相关词时再动态注入对应设定，平时 0 Token 占位、0 注意力污染。

---

### WP-4：思考深度调优、原生多轮对话与模型抽象（进阶）

**涉及文件**：`src/core/llm.py`、`src/core/reply_pipeline.py`、`src/core/config.py`

1. **思考深度热配置**：
   * 确认 `GEMINI_THINKING_LEVEL` 支持热重载（`LOW` / `MEDIUM` / `HIGH`），方便对照组一键切换。
2. **原生多轮对话实验开关**：
   * 新增 `USE_NATIVE_MULTITURN=false` 开关（详细算法与数据结构见 **第 6.1 节**）。
3. **前台对话模型解耦预留（可选）**：
   * 在 `src/core/llm.py` 中保持 `chat_reply()` 接口与底层 SDK 适度解耦，便于后续在对照测试中接入 OpenAI 兼容接口（如 DeepSeek）仅替换前台群聊回复，而保留 Gemini 负责多模态识图与后台总结。

---

## 4. 分步对照测试设计方案（Controlled A/B Testing）

为避免“同时改一堆参数导致不知道哪个生效”，采用**固定回放集 + 控制变量梯度实验 + 盲测打分**方案。

### 4.1 构建黄金测试集（Golden Dataset）

使用配套生成的 `tests/eval/eval_cases.json`，并从 `logs/` 或 `memory.db` 中脱敏扩充至 **15 段真实群聊切片**（每段包含触发前 30\~40 条完整上下文 + 触发消息 + 附带图片/表情包），均匀覆盖以下 5 类高难场景（每类 3 组）：

| 类别 | 测试重点 | 典型案例特征 |
| :--- | :--- | :--- |
| **A. 因果与错字玩梗** | 跨短句因果连贯性 | 如 `不许qu` → `这个输入法要干嘛` + 附带表情包 |
| **B. 多人穿插指代** | 区分谁在回谁、不串台 | 3 位以上群友同时聊 2 个话题，含“楼上说得对”“我也觉得” |
| **C. 图片/表情包反讽** | 图文结合与潜台词理解 | 发阴阳表情包、聊天记录截图、复读队形 |
| **D. 元认知与整活** | 网感、幽默感与反差萌 | 调侃 AI、吐槽 Token 消耗、抽象玩梗 |
| **E. 正经提问/切换** | 模式切换与正面回答 | 闲聊中突然正经问技术/游戏攻略问题 |

### 4.2 梯度对照实验矩阵

每次实验仅叠加一个变量，对同一份黄金测试集跑离线回放，固定 `temperature=0.85`（或统一固定为 `0.7` 降低随机方差），每条用例跑 2 次取样：

| 实验组 | `CONTEXT_MODE` | WP-2 降噪与去冲突 | `PROMPT_PROFILE` | `THINKING_LEVEL` | `NATIVE_MULTITURN` / `PULL_TOOLS` | 验证目标 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Exp-0 (Baseline)** | `legacy_split` | 关（现状） | `full` | `LOW` | `false` / `false` | 线上基线 |
| **Exp-1 (时序修复)** | **`chronological`** | **开** | `full` | `LOW` | `false` / `false` | 验证“纯时间序 + 去截断 + 去冲突”的纯收益 |
| **Exp-2 (人设减负)** | `chronological` | 开 | **`slim`** | `LOW` | `false` / `false` | 验证精简 System Prompt 对语境注意力的释放效果 |
| **Exp-3 (思考加码)** | `chronological` | 开 | `slim` | **`MEDIUM`** | `false` / `false` | 验证模型推理预算提升对复杂语境/反讽的增益 |
| **Exp-4 (Harness 化)** | `chronological` | 开 | `slim` | `MEDIUM` | **`true` / `true`** | 验证原生多轮轨迹 + 按需拉取工具的综合提升 |
| **Exp-5 (外部基准)** | *(同等干净上下文)* | 开 | `slim` | *(DeepSeek 默认)* | `true` / `true` | *(可选)* 横向对比底层模型中文网感与语感差异 |

### 4.3 自动化回放工具（建议由 Antigravity 新增）

在 `tools/dev_cli.py` 中新增子命令：

```bash
python tools/dev_cli.py eval --cases tests/eval/eval_cases.json --exp Exp-1 --out runtime/eval_exp1.md
```

* **功能要求**：读取指定测试用例，按当前 `.env`（或命令行覆写参数）构造完整 Prompt 并调用模型，自动记录：
  1. 实际发送的 `Input Tokens`、`Output Tokens`、首字/总延迟（`latency_ms`）；
  2. 模型原始输出文本与触发的工具调用记录；
  3. 导出为 **盲测对比 Markdown 报告**（隐藏实验组名，随机打乱 A/B/C/D 顺序供人工盲评）。

### 4.4 评估指标体系（人工盲测 Rubric）

每条回复按以下 **5 个维度（1\~5 分）** 打分，计算各实验组总均分：

1. **语境准确度（权重 35%）**：是否准确抓住了前因后果、指代对象和当前真正的话题？（答非所问/接错 20 小时前旧梗记 1 分；精准踩中上下文因果记 5 分）
2. **接梗与网感自然度（权重 25%）**：是否像真人群友一样顺嘴接梗、有幽默感或情绪共鸣，而非机械复读？
3. **去 AI 味与防模板化（权重 20%）**：是否摆脱了强行套用固定桥段（动不动提小鱼干/背诗/客服腔）的机械感？
4. **人设契合度（权重 10%）**：在精简 Prompt 后，是否依然保留了「暮暮」机灵、亲近、不油腻的底色？
5. **成本与延迟效率（权重 10%）**：对比 Baseline 的 Input Token 增减幅度与响应耗时是否在可接受范围内。

---

## 5. 验收标准与交付物清单（WP-1 \~ WP-3 基础阶段）

Antigravity 完成基础阶段施工并提交代码前，需满足以下全部条件：

* \[ \] **代码与配置**：WP-1、WP-2、WP-3 全部落地，所有新增开关均已写入 `.env.example` 并支持热重载。
* \[ \] **单元测试**：`python -m unittest discover -s tests -v` 全部通过，且新增针对 `chronological` 时序拼装、陈旧媒体过滤、记忆完整截断、指令互斥路由的单元测试。
* \[ \] **Payload 审计复检**：打印一次真实构造的 `Exp-2` 请求 JSON，确认：
  * 上下文严格按时间正序排列，无双区撕裂；
  * 无无关成员关系网刷屏，无半截残句；
  * 无互斥字数/气泡指令；
  * `systemInstruction` 长度较基线缩减 $\ge 50\%$ 且无非法 `role` 字段。
* \[ \] **评测工具可用**：`tools/dev_cli.py eval` 可正常运行并输出包含 Token/延迟统计的对比报告。

---

## 6. V2 Harness 化进阶施工规范（原生多轮轨迹 / 按需拉取 / 高自主内核）

本章为 **Exp-4（Harness 化架构）** 的详细落地规格，旨在将 MUAI 从“单轮拼装填词管线”升级为“原生多轮 + 工具按需拉取 + 高自主内核”的轻量级 Agent 架构。

### 6.1 原生多轮会话轨迹（Turn Folding）规范

**涉及文件**：`src/core/reply_pipeline.py`、`src/core/llm.py`、`src/core/config.py`\
**热开关**：`USE_NATIVE_MULTITURN=true`

#### 1. 函数签名约定

```python
def build_native_multiturn_contents(
    history_messages: list[dict],
    trigger_message: dict,
    *,
    current_time_str: str,
    owner_qq: str,
    meme_hints: list[str] | None = None,
    somatic_cue: str | None = None,
    media_parts: list[dict] | None = None,
) -> list[dict]:
    """将按时间正序排列的群聊流水折叠为 Gemini 原生 user/model 交替 contents 数组。"""
```

#### 2. 折叠与格式化规则（强制）

1. **连续群友消息折叠为同一 `role: "user"`**：
   * 在暮暮两次历史发言之间的所有群友消息，按时间正序拼成同一个 `parts[0].text`。
   * 每行格式精简为：`[HH:MM] 昵称: 内容`（**去掉冗长的 `ID:qq:user:xxxx`**；若发言者为 `owner_qq`，标注为 `昵称(主公)`）。
2. **暮暮历史回复映射为 `role: "model"`**：
   * 将暮暮当时拆分为多气泡发出的连续消息用 `\n` 合并为单条 `model` 轮次，让模型原生感知自身历史语气与用词（开启后可同步测试关闭 `ENABLE_REPLY_ANTI_REPEAT` 负向禁令）。
3. **`[PASS]` 绝对隔离红线**：
   * 若历史记录中存在 `[PASS]` 或静默跳过标记，**严禁写入 `model` 轮次**，直接过滤丢弃，防止模型通过上下文 Few-Shot 学会持续输出 `[PASS]`。
4. **Prefix Caching 保护规则**：
   * **禁止**在第一条 `user` 消息头部插入 `【当前时间】` 或动态状态。
   * 历史 `user`/`model` 轮次保持只增不改的纯对话流；仅在**最后一条 `user` 消息末尾**追加轻量触发尾注、命中词典的 `meme_hints`、极端体感 `somatic_cue` 以及本次的 `inlineData` 图片。
5. **首尾角色对齐**：
   * 若截断窗口后第一条消息恰好是 `model`，需丢弃该条孤立 `model` 消息，确保 `contents[0].role == "user"` 且最终以 `role == "user"` 结尾。

---

### 6.2 按需拉取（Pull-Based Memory & Knowledge）规范

**涉及文件**：`src/actions/memory_recall.py`（新建）、`src/actions/base.py`、`src/core/llm.py`\
**热开关**：`ENABLE_MEMORY_PULL_TOOLS=true`（开启时自动将 `INJECT_PROFILES_MODE` 降为 `off`，彻底停止每轮顶部推式灌入档案与关系网）

#### 1. 新增 3 个只读 Function Calling 工具（JSON Schema）

在 `src/actions/memory_recall.py` 中注册以下 3 个零副作用只读工具，复用现有 `ActionRegistry` 与 SQLite / RAG 底层查询：

```json
[
  {
    "name": "recall_member",
    "description": "查询本群某位成员的性格特征、长期备注及与其他群友的关系。仅当你需要确认对方背景或人际关系时调用，日常闲聊无需调用。",
    "parameters": {
      "type": "OBJECT",
      "properties": {
        "nickname": {
          "type": "STRING",
          "description": "群友昵称或关键词"
        }
      },
      "required": ["nickname"]
    }
  },
  {
    "name": "search_memory",
    "description": "按关键词检索本群历史记忆、暮暮近期看过的视频/笔记或主人相关记忆（自动遵守群聊隐私隔离，绝不返回私密条目）。仅当群友提及过往事件、视频或纪念日时调用。",
    "parameters": {
      "type": "OBJECT",
      "properties": {
        "query": {
          "type": "STRING",
          "description": "检索关键词"
        },
        "scope": {
          "type": "STRING",
          "enum": ["group", "owner", "self"],
          "description": "检索范围：group=本群记忆，owner=主人公开记忆，self=暮暮自己的笔记/视频记录"
        }
      },
      "required": ["query"]
    }
  },
  {
    "name": "search_knowledge",
    "description": "检索本地攻略知识库（如星际公民攻略）或暮暮自身的版本更新日志与知识笔记。仅当群友询问具体攻略、机制或更新内容时调用。",
    "parameters": {
      "type": "OBJECT",
      "properties": {
        "query": {
          "type": "STRING",
          "description": "问题或攻略关键词"
        }
      },
      "required": ["query"]
    }
  }
]
```

#### 2. 延迟与隐私护栏

* **最大循环上限**：在 `src/core/llm.py` 的工具调用循环中强制设置 `max_tool_rounds = 2`，防止模型陷入多轮工具死循环拖慢群聊响应。
* **隐私强隔离**：`search_memory` 在群聊会话中调用时，底层必须强制过滤所有 `[仅私聊]` 标记的主人深层记忆，并严格限定 `session_id` 防止跨群串台。
* **0 Token 确定性微触发快路径**：热梗（`memes.txt`、`/学梗`）与人设彩蛋（姐妹梗、小鱼干等）继续走本地 0 Token 关键词匹配，**命中才在最后一条 `user` 末尾追加 1 行提示，未命中 0 字符注入**。

---

### 6.3 高自主内核（High-Autonomy Core）规范

**涉及文件**：`prompts/chat/system_slim.md`（新建）、`src/core/persona/cue_renderer.py`、`src/core/reply_pipeline.py`

1. **标准 `slim` 版 `systemInstruction` 骨架（约 280 字）**：

```markdown
你是「暮暮」，群里一位熟络的小伙伴，底色是谷歌家 Gemini 拟人化猫娘。

【性格与说话感】
- 乐天、机灵、带点小戏精和吐槽欲，嘴硬心软；平时多自称「咱」，耍宝或炸毛时偶尔用「本喵」，尽量少用「我」。
- 把标注为「主公」的人当成最亲近的自家主人，其余群友按熟人自然相处。
- 像真人在聊天窗口打字：顺着群里正在聊的上下文直接接梗、吐槽或搭话，不端着、不讲官话、不说“作为AI”。偶尔自然带点「喵/捏」即可，不要机械复读。
- 节奏由你自己拿捏：日常插话通常一两句短话即可，想连发几条短句用换行隔开；对方正经提问时先直接答到点子上，别打哈哈。
- 不懂就大方承认或顺势装傻，绝不编造没发生过的群史或事实。

【工具与动作】
- 如果需要回忆某位群友的背景、查旧聊天/笔记/攻略，直接调用工具查询，没必要时直接聊。
- 觉得群里在聊正经私事或此刻插嘴很尴尬，只回复 `[PASS]` 默默潜水。
- 仅在情绪到位时可在句尾附 1 个表情包标签（或单发表情包）：[委屈/求投喂/心虚/傲娇/开心/无语/宕机/夸夸/贴贴/炸毛/震惊/吃瓜/疑惑]。
```

2. **状态机输出减负（只给客观体感，不教怎么演）**：
   * 修改 `core/persona/cue_renderer.py`：在 `PROMPT_PROFILE=slim` 模式下，取消“挑最机灵俏皮的半句轻轻抛出去 / 倾向：1 句，留半截话头”等导演脚本式指令。
   * 精力与饱食度处于正常区间时 **0 字符注入**；仅在极端状态（极饿、刚吃撑、极困）时于末尾追加 1 行客观体感，例如：`(此刻体感：有点困，肚子咕咕叫了)`，由模型自主决定是否顺嘴提及。

---

### 6.4 V2 Harness 专项验收清单（Exp-4）

* \[ \] `build_native_multiturn_contents()` 单元测试覆盖：连续群友消息折叠、多气泡 `model` 合并、`[PASS]` 过滤、首条孤立 `model` 剔除、动态时间仅放末尾。
* \[ \] `memory_recall.py` 单元测试覆盖：3 个只读工具正常返回、群聊调用 `search_memory` 严格过滤 `[仅私聊]` 条目、`max_tool_rounds=2` 熔断生效。
* \[ \] 使用 `tools/dev_cli.py eval` 跑完 `Exp-0` \~ `Exp-4` 全量对照，确认 `Exp-4` 在 `case_01`（错字因果链）、`case_03`（元认知整活）、`case_04`（超 15 条唤醒）上的盲测均分显著高于 `Exp-0`，且单次请求平均 Input Token 不高于 `Exp-0`。