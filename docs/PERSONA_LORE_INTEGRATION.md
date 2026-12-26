# MUAI 人设内核瘦身与 0 Token 彩蛋池（Lorebook）接入说明

> 本文档作为 `MUAI_CONTEXT_OPTIMIZATION_SPEC.md`（WP-3）的落地细则，供 **Antigravity** 直接施工。

## 1. 交付文件与落盘路径

| 交付文件 | 仓库目标路径 | 用途说明 |
| :--- | :--- | :--- |
| `persona_core.md` | `personas/mumu/persona.md` | 瘦身后的常驻核心人格（~480 字），替代原 ~1500 字强微操剧本；**原文件建议先备份为 `personas/mumu/persona_full_legacy.md`** |
| `persona_lore.txt` | `prompts/lexicon/persona_lore.txt` | 抽离出的 8 条高频私设彩蛋池，走 0 Token 本地词典热加载，命中才按需注入 |

> **重要提醒（封存校验）**：修改 `personas/mumu/persona.md` 后，务必执行内置无损重封存脚本刷新 `instances/mumu_main/id_snapshot.md` 与 SHA-256 指纹（不会改动 `memory.db`）：
> ```bash
> python tools/reseal_persona.py --dry-run
> python tools/reseal_persona.py
> ```

---

## 2. 新增配置项（`.env` 热重载）

在 `src/core/config.py` 与 `.env.example` 中补充以下配置（均支持运行时热修改）：

```env
# 0 Token 人设彩蛋池（Lorebook）按需注入开关
ENABLE_PERSONA_LORE=true
# 单轮最多注入的彩蛋条数（硬上限，防再次膨胀）
PERSONA_LORE_MAX_ITEMS=2
# 向上扫描的非机器人历史消息条数（不含当前触发消息）
PERSONA_LORE_SCAN_MESSAGES=3
# 纯时段触发型词条的同会话冷却秒数（防深夜每轮刷屏）
PERSONA_LORE_TIME_COOLDOWN_SEC=1800
```

---

## 3. 代码改造清单

### 3.1 `src/core/content_assets.py`：热加载 `persona_lore.txt`

复用现有 `memes.txt` / `foods.txt` 的文件 `mtime` 热重载机制，新增数据模型与加载函数：

```python
@dataclass(frozen=True)
class PersonaLoreEntry:
    keywords: tuple[str, ...]          # 小写化后的关键词列表
    time_window: tuple[int, int] | None # 如 (23, 5)，None 表示全天可触发
    content: str                        # 注入给模型的设定片段
```

**解析规则**：
1. 按行读取 `prompts/lexicon/persona_lore.txt`（UTF-8），忽略空行与 `#` 开头注释行。
2. 按第一个 `|` 分割为 `left, right`，去除首尾空白；若缺少 `|` 或 `right` 为空则跳过并记录 warning 日志。
3. 将 `left` 按中文/英文逗号拆分：
   * 若 token 匹配 `^\[TIME:(\d{1,2})-(\d{1,2})\]$`，解析为 `time_window = (start_hour, end_hour)`；
   * 其余非空 token 统一 `.lower()` 加入 `keywords`。
4. **跨零点时段判断函数**：
   ```python
   def in_time_window(hour: int, window: tuple[int, int]) -> bool:
       start, end = window
       if start <= end:
           return start <= hour < end
       return hour >= start or hour < end
   ```

### 3.2 新增匹配器：`match_persona_lore(...)`

建议放在 `src/core/content_assets.py` 或 `src/core/trigger_policy.py` 中：

```python
def match_persona_lore(
    trigger_text: str,
    recent_user_texts: list[str],
    entries: list[PersonaLoreEntry],
    now_hour: int,
    max_items: int = 2,
) -> list[str]:
    ...
```

**匹配与防污染规则（严格执行）**：
1. **只扫描人类消息**：`recent_user_texts` 必须过滤掉机器人自己的历史发言，防止机器人提了一句“小鱼干”后下一轮又自触发。
2. **时段门控**：
   * 若条目同时包含 `time_window` 和 `keywords`：必须**同时满足** `in_time_window(now_hour, time_window)` 且命中任一关键词；
   * 若条目仅有 `keywords`：全天命中关键词即可触发；
   * 若条目仅有 `time_window`（无关键词）：默认不触发，或仅在超过 `PERSONA_LORE_TIME_COOLDOWN_SEC` 后作为最低优先级候选。
3. **优先级排序**：
   * 优先级 1：命中 `trigger_text`（当前触发消息）的条目；
   * 优先级 2：命中 `recent_user_texts`（最近 3 条非机器人消息）的条目；
   * 同优先级按文件声明顺序稳定截断，**最多返回 `max_items`（默认 2）条**。
4. **未命中返回空列表**：未命中时 **0 字符注入**。

### 3.3 `src/core/reply_pipeline.py`：尾部轻量注入（不破坏前缀缓存）

* **绝对不要**把命中的彩蛋拼进 `systemInstruction` 或历史多轮消息里（会击穿 Gemini Prefix Caching）。
* 仅当 `matched_lore` 非空且 `ENABLE_PERSONA_LORE=true` 时，将其拼在**最后一条 `user` 消息的动态尾注区**：

```text
[可自然呼应的个人小设定（仅贴合当下语境时顺嘴用，不贴合请忽略）]
- <matched_lore[0]>
- <matched_lore[1]>
```

---

## 4. 单元测试要求（`tests/test_persona_lore.py`）

Antigravity 施工完成后需补充并跑通以下离线单元测试（不依赖外网与 API Key）：

1. **解析测试**：正确解析注释、空行、全天关键词、跨零点 `[TIME:23-05]` 与非法行容错。
2. **0 污染测试**：输入日常无关消息（如 `"这个输入法要干嘛"`），断言返回 `[]`（0 字符注入）。
3. **优先级与上限测试**：单条消息同时触发 4 个设定时，仅返回最多 `max_items=2` 条，且当前触发消息命中的条目排在历史消息之前。
4. **时段门控测试**：`[TIME:23-05]` 条目在 16:00 输入 `"好困"` 时不触发，在 01:00 输入 `"好困"` 时正常触发。
5. **防自触发测试**：确保机器人自己历史回复中出现 `"Grok"` 或 `"小鱼干"` 不会被纳入 `recent_user_texts` 引发连续自触发。
6. **热重载测试**：修改临时 `persona_lore.txt` 后无需重启即可加载最新词条。
