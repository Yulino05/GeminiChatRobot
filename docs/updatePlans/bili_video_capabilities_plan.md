# B 站视频能力支线计划（bili_video_capabilities_plan）

> **文档定位**：独立支线计划，不依赖主线 schema，可插在任意两个主线版本之间交付。排期、schema 归属与冻结决策以 [`docs/ROADMAP.md`](../ROADMAP.md) 为唯一真相源（见其第六章索引）。
> **2027-01-02 重新定位**（见 ROADMAP 附录 D）：
> - **读侧优先**：闲逛、看视频、AI 摘要、字幕、章节是她看世界的窗口，也是 `v0.8.1` 见闻口袋的主要来源。
> - **写侧冻结**：实弹发评只维护不加新能力；评论雷达等写侧相关条目暂缓。
> - `adapter.py` 的拆分仍归本支线。
>
> **基线**：v0.6.4（schema v8）。施工时另起 `docs/updatePlans/v<版本>_<topic>_plan.md`，一次只执行一个 Phase，执行前先通读根目录 `AGENTS.md`。
> **已移出本文的条目**：B 站 `doctor` 诊断并入 ROADMAP v0.7.1 的统一 `doctor`；B 站人工审批、线程会话、持久化熔断与出站幂等已在 v0.6.1 – v0.6.2 完成（见 `docs/UPDATELOG.md`）。

---

## 一、当前代码基线（v0.6.4）

- `skills/video_watcher/reader.py` 执行缓存读取、视频详情、字幕、评论、关键帧与客观摘要生成；客观摘要成功后才写入 `media_cache` 与 `watched_video`；v0.6.4 起可选复用已拉取热评做 D2 被动采集（零额外请求）。
- `skills/video_watcher/models.py` 的 `VideoReport.cache_key` 固定为 `video:bili:<bvid>`，时间线 `source_ref_id` 直接保存该键。
- `integrations/bilibili/client.py` 提供视频详情、字幕、评论与 WBI 请求，读取请求共用一个只读执行器。
- `adapters/bilibili/adapter.py` 的公开评论路径已接入核心 Reducer、`scope_runtime_state`、`outbound_intents`、人工审批与 412 熔断。官方摘要读取不得复用这条发布路径。

## 二、固定契约

内部类名、文件拆分、缓存序列化与调度算法由施工 Agent 自定，以下契约固定：

- B 站接口字段（`aid`、`cid`、`up_mid`、`stid` 等）只留在 `integrations/bilibili/` 的 DTO 或 B 站专属嵌套 payload 中；`VideoReport`、时间线、消息协议与核心持久化只接收平台无关字段。
- `media_cache` 键继续为 `video:bili:<bvid>`，读取方不得重复拼接前缀。
- 官方摘要读取（只读）与 `publish_bili_comment`（专用 Adapter、核心 Reducer 与 `PublishGate` 决策）是两个独立能力。
- 按接口熔断只是读取侧的传输层护栏，不得另建日配额、单楼轮次或跨平台冷却状态。
- 任何失败都不得推进分享标记、时间线水位、已处理状态或业务退避计数。
- 不新增状态表、记忆表或会话 ID 规则；若确需新表，先在 ROADMAP 第十二章登记 schema 归属。

## 三、B0 – B4：官方 AI 摘要与章节时间轴

### 3.1 已确认接口

```text
GET https://api.bilibili.com/x/web-interface/view/conclusion/get
```

请求参数：`bvid` 或 `aid`、`cid`、可选 `up_mid`、WBI 参数 `w_rid`/`wts`、Cookie `SESSDATA`。响应 `data.model_result` 可能包含 `summary`、`result_type`、`outline[]`（`title`、`timestamp`、`part_outline[].timestamp/content`）与 `subtitle[]`（`part_subtitle[].start_timestamp/end_timestamp/content`）。

结果状态：`result_type=1` 仅摘要；`result_type=2` 摘要 + 章节；`data.code=1` 暂无摘要（排队或无语音）；`data.code=-1` 不支持或失败。该接口来自社区整理资料，未列入 B 站开放平台公开文档，只能作为网页端兼容能力候选，不视为稳定 SLA。

参考：[B 站开放平台文档](https://open.bilibili.com/doc/)、[视频 AI 总结字段整理](https://goooler.github.io/bilibili-API-collect/docs/video/summary.html)。

### 3.2 链路与来源优先级

两段式视频理解保持不变：integration 层读取官方摘要、字幕、简介 → `VideoWatcherReader` 生成中立 `VideoReport` → `BotBrain` 主观表达。官方摘要只作为客观阶段的辅助证据，不直接注入角色提示词。

默认来源顺序：官方摘要与章节 → 字幕或 AI 字幕 → 简介 → 现有降级路径。缺失、排队、拒绝或失败时静默回退，不污染 `media_cache`。

### 3.3 缓存设计

官方摘要存于 B 站专属嵌套 payload：来源类型、获取时间、摘要状态、章节与字幕数组、原始响应哈希（避免重复写入）；时间戳统一为非负秒数；官方摘要与本地客观汇总分别保留来源标记。

### 3.4 施工顺序

1. **B0 契约冻结**：确定摘要状态、章节、字幕、来源时间与响应哈希字段；缓存版本与旧缓存补取规则；配置键同步写入 `.env.example` 与 `src/core/config.py`。
2. **B1 集成层接入**：WBI 组装、响应校验、DTO 归一化；403、412、429、超时、格式变化与无摘要使用不同错误类别。
3. **B2 中立化转换**：`VideoWatcherReader` 把官方 DTO 转为平台无关来源证据，按字段优先级合并并校验时间戳。
4. **B3 缓存迁移**：缓存命中时检查缓存版本与来源完整度；旧缓存继续可用，不改写历史时间线引用；写缓存与时间线只在客观摘要成功后执行。
5. **B4 受控切换**：离线 Mock 与受控样本先行；观察窗口内保留旧链路作为显式回退入口，禁止两条路径同时写同一业务结果；达标后移除临时开关。

### 3.5 施工前置条件

1. 维护者接受该接口属于网页端兼容能力，并允许使用现有 B 站登录态。
2. 在受控账号上验证公开视频、多 P 视频与无摘要视频各至少一个。
3. 确认 WBI key 获取、Cookie 生命周期与 403/412/429 处理方式。
4. 明确排队状态是否允许有限轮询，以及轮询是否计入读取限流。
5. 取得覆盖摘要、章节、AI 字幕、无语音与不支持场景的脱敏响应样本。

## 四、后续候选能力（按建议顺序）

1. **字幕游标分页**：`overview`、`cursor`、`at_time`、`query` 等读取方式，按时间窗口与关键词局部取字幕，降低 Token。
2. **热门与最新评论雷达**：置顶、热门、最新分页与热门子回复展开；只读，不自动发评。
3. **HTTP Range Seek 按需媒体读取**：按时间点取关键帧、storyboard 或音频；`ffmpeg`、大小、时长与远程 URL 安全校验沿用现有媒体边界。
4. **按接口熔断与额度统计**：视频详情、字幕、官方摘要、评论、媒体读取分别维护请求/失败计数、最近错误、冷却截止与并发额度；单接口异常只暂停对应能力。
5. **分级取材调度器**：缓存 → 官方摘要与章节 → 字幕与简介 → 评论 → 关键帧/媒体；上一级足够时不调用下一级；每级独立超时、大小限制与降级；同缓存版本不重复请求已成功来源。

参考项目（仅借鉴设计，复制代码或资源前单独核对许可证）：[HFZL4444/agy-bili](https://github.com/HFZL4444/agy-bili)、[LeisureLake/agy-hakimipara](https://github.com/LeisureLake/agy-hakimipara)（PolyForm Noncommercial 1.0.0）。

## 五、明确不做

- 不调用点赞、点踩、评论等写接口；不通过评论区召唤摘要；不绕过验证码、风控或权限。
- 不复制参考项目的登录态文件格式、MCP 封装、侧边栏或 Obsidian 导出；不强制直连或关闭系统代理。
- 不把 `aid`、`cid`、`up_mid` 扩散到通用视频协议；不让官方摘要覆盖 `VideoReport.cache_key` 契约。
- 不在源码、测试和文档中写入真实 `SESSDATA`、API Key、账号或视频隐私数据。

## 六、兼容、回滚与清理

- 回滚只切换读取入口与配置，不删除 `media_cache`、时间线或凭证文件；回滚期间不重新写入旧格式。
- 缓存解析兼容迁移前版本，无法解析按未命中处理。
- 旧编排入口只有在新调度器成为唯一正式入口、且无生产/测试/迁移调用时才删除；被复用的 `get_video_info`、字幕与评论底层函数保留。
- 临时回退开关在一个完整受控观察窗口、两次离线回放与一次缓存迁移恢复验收后移除；删除前记录文件清单、引用搜索结果与回滚点。

## 七、验收

- WBI 参数组装与签名输入规范化；`result_type=1/2` 归一化；`data.code=1/-1` 静默降级。
- 章节与要点时间戳边界、AI 字幕起止排序；多 P `cid` 选择与缓存键稳定、不重复拼接前缀。
- 403、412、429、超时分类处理且零脏写；官方摘要读取不调用评论发布接口。
- 缓存迁移、回滚与旧缓存读取在临时 SQLite 中可重复验证。
- `python -m unittest discover -s tests -v`、`python tools/verify_offline.py` 与本轮修改文件的 ruff、mypy 通过；工具未安装时明确记录未执行。真实接口回归只在受控本地环境运行，不进公共 CI，不使用生产实例数据库。
