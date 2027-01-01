# MUAI 数据库结构与自动构建说明

> **免手动建表**：本项目所有 SQLite 数据库均由代码在首次启动时**自动建表并执行幂等迁移**（当前主库 `memory.db` 最新架构版本为 **`schema_version = 10`**；`v0.7.5` 仅向 `global_state` 幂等新增窄字段 `affect_flavors_json`，**`v0.8.0` 维持 `schema_version = 10` 零迁移**），无需手动导入 `.sql` 文件。
>
> 本文档整理了仓库中全部持久化存储的真实表结构，便于开源部署、备份迁移与二次开发查阅。

---

## 一、首次克隆部署：封存实例与自动建库

由于 `ChatRobot/instances/` 与 `ChatRobot/runtime/` 默认位于 `.gitignore`（不随 Git 提交个人记忆数据），新拉取仓库后只需先执行一次**人设蓝图封存**，再启动机器人即可自动初始化全部数据库：

```bash
cd ChatRobot
python tools/reseal_persona.py
```

封存完成后会生成只读快照 `ChatRobot/instances/mumu_main/id_snapshot.md`；随后启动机器人（`python src/main.py` 或 `start.bat`），系统会自动创建：
- `ChatRobot/instances/mumu_main/memory.db`（主记忆与 MUAI 状态库，WAL 模式）
- `ChatRobot/runtime/knowledge.db`（本地共享攻略 RAG 向量索引库，WAL 模式）

---

## 二、统一命名空间 ID 契约

主库中所有会话与用户主键均采用跨平台命名空间字符串（由 `core/identifiers.py` 规范化）：
- **群聊 / 频道**：`{platform}:group:{raw_id}`（例如 `qq:group:100001`）
- **私聊**：`{platform}:dm:{raw_id}`（例如 `qq:dm:10001`；启用 `ENABLE_DESKTOP_BRIDGE=true` 时桌面主人私聊固定为 `desktop:dm:owner`）
- **内容消费**：`{platform}:feed:{name}`（`name` 限 `[A-Za-z0-9_-]{1,64}`，例如 `bilibili:feed:auto_browse`）
- **公域线程**：`{platform}:thread:{opaque_key}`（`opaque_key` 限 `[A-Za-z0-9_-]{1,64}`，由适配器分配，不得为平台原生 ID 且不含冒号；`bilibili:group:<oid>` 为待迁移的历史格式，v0.6.2 起不再写入）
- **用户**：`{platform}:user:{raw_id}`（例如 `qq:user:10001`、`bilibili:user:100000001`；桌面端保留 `desktop:user:owner` / `desktop:user:self`）

---

## 三、主记忆库：`instances/<instance_id>/memory.db`

建表与迁移源码位置：
- 全量建表与有序增量迁移执行器：`ChatRobot/src/core/memory/migrations.py`（当前 `LATEST_SCHEMA_VERSION = 10`，`database.py` 仅管理连接与锁，不再承载 DDL）。
- **迁移与恢复机制（v0.6.1 起）**：按版本号严格递增逐步骤在独立 `BEGIN IMMEDIATE` 事务内执行，失败仅回滚当前步骤；已有库（`version >= 5`）存在待升级步骤时自动先通过 `sqlite3.Connection.backup()` 备份至同目录 `backups/`（最多保留最近 3 份）；数据库版本低于 v5 或高于当前代码版本时均拒绝启动，防止静默损坏。

### 1. 基础对话与记忆表（v2，v5 起 `messages.message_id` 为 `TEXT`）

| 表名 | 用途 | 主键 / 索引 |
| :--- | :--- | :--- |
| `messages` | 群聊与私聊消息流水（含文本化外部 `message_id`、图片 URL 列表与识图描述） | `id` 自增；索引 `(session_id, created_at DESC)`、`(session_id, id DESC)`、`(session_id, message_id)` |
| `session_meta` | 各会话成长提炼与主人记忆同步的水位线 | `session_id` |
| `user_profiles` | 按会话隔离的成员昵称、手动备注与自动提炼性格 | `(session_id, user_id)` |
| `user_relations` | 按会话隔离的群友两两关系网 | `(session_id, user_a, user_b)`；索引 `(session_id, updated_at DESC)` |
| `summaries` | `/总结` 生成的历史聊天总结归档（**v8 新增** `covered_start_id` / `covered_end_id` 覆盖消息 ID 区间，历史行保持 `NULL` 不回填） | `id` 自增；索引 `(session_id, created_at DESC)` |
| `image_cache` | 跨会话共享的图片/表情包 SHA-256 识图描述缓存 | `sha256` |
| `session_memes` | 按会话隔离的 `/学梗` 专属热梗词典 | `(session_id, keyword)` |
| `owner_memories` | 主人全局深层记忆胶囊（支持私密隔离与纪念日 `MM-DD`） | `id` 自增；索引 `(owner_id, share_in_group, updated_at DESC)` |

### 2. MUAI 生命体与跨平台资产表（v3、v4、v5、v6、v7、v8、v9 & v10）

| 表名 | 用途 | 主键 / 索引 |
| :--- | :--- | :--- |
| `schema_version` | 幂等迁移版本记录表（当前最新 `version = 10`） | `version` |
| `global_state` | 全局单一状态机槽位（严格约束 `id = 1`）：情绪/精力/社交电量/作息模式/夜间反思校准 + **v4 饱食度 4 字段** + **v7 双尺度情绪与迟滞 3 字段**（`mood_fast`、`mood_slow`、`activity_mode_since`；v6→v7 迁移无损回填 `mood_slow = mood, mood_fast = 0.0`）+ **v10 8 维拟真情绪味道窄字段**（`affect_flavors_json TEXT NOT NULL DEFAULT '{}'`，仅限主人私聊消费，窄字段原子 `UPDATE` 绝不覆写其他水位列或 `updated_at`，`offline_gap_detected` 为运行期只读事实严禁落盘） | `id CHECK (id = 1)` |
| `self_timeline` | 脱敏后的第一人称近期经历（`daily_diary`、`watched_video`、`fed_snack`、`drift_note` 等） | `id` 自增；索引 `(timestamp DESC, id DESC)`、`(event_type, timestamp DESC)` |
| `interests` | 可培养兴趣与反回音室来源记录（含 7 天衰减与唤醒词导出） | `topic`；索引 `(score DESC, updated_at DESC)` |
| `media_cache` | 跨平台共享媒体 JSON 缓存（B 站视频客观摘要键固定为 `video:bili:<bvid>`，视频学习去重键为 `learned_video:<ref>`） | `cache_key` |
| `identity_links` | **v5 新增**：默认关闭的跨平台身份映射表（仅通过独立 `IdentityLinkRepository` 访问，支持显式验证与保留历史撤销） | `link_id` 自增；部分唯一索引 `(platform, user_id) WHERE revoked_at IS NULL`；索引 `(identity_id, updated_at DESC)`、`(platform, user_id, revoked_at)` |
| `scope_runtime_state` | **v6 新增**：跨重启公域风控运行态（UTC 墙钟秒冷却/熔断截止、连续失败计数、本地日历日配额、单线程止损轮次，单事务双行原子写回） | `session_id`（`{platform}:feed:risk_global` / `{platform}:thread:{opaque_key}`） |
| `outbound_intents` | **v6 新增**：实弹出站幂等预占与崩溃防重发日志（`pending`/`sent`/`failed`/`aborted`，重启遗留 `pending` 自动转 `aborted` 不可重发） | `intent_key`；索引 `(platform, status, created_at DESC)`、`(session_id, created_at DESC)` |
| `memory_candidates` | **v8 新增**：候选深层记忆暂存队列（支持多证据合并、墓碑前置拦截与 P1 休眠期分批晋升/审批分流） | `id` 自增；索引 `(session_id, status, updated_at DESC)` |
| `deep_memories` | **v8 新增**：可追溯、可撤回的深层记忆（含 `subject_user_id`、`recall_count`、`retention_weight` 动态衰减权重） | `id` 自增；索引 `(session_id, status, retention_weight DESC)`、`(subject_user_id, status)` |
| `prospective_notes` | **v8 新增**：按 `session_id` 严格隔离的前瞻小纸条（单域活跃上限 5 条、TTL 3–7 天、单次提及归档 `done`） | `id` 自增；索引 `(session_id, status, expires_at ASC)` |
| `relation_state` | **v8 新增**：机器人 ↔ 某用户的纯本地确定性数值关系（`familiarity` / `affinity` / `recent_friction`，0 LLM、公域物理禁写） | `(session_id, user_id)` |
| `memory_tombstones` | **v8 新增**：撤回/删除防复活墓碑（含归一化 `content_hash`，查询/候选入队/休眠巩固均自动过滤） | `id` 自增；索引 `(target_table, target_id)`、`(content_hash)` |
| `token_budget_daily` | **v9 新增**：按本机本地日历日 `YYYY-MM-DD` 惰性建行的独立 Token 预算聚合计数（`used_tokens`、`reserved_tokens`，不依赖 `TokenLedger`，不含计费字段） | `local_date` |
| `token_budget_claims` | **v9 新增**：单次模型调用的持久化预算预留单（幂等 `claim_id`、`background`/`group`/`owner_dm` 优先级、`reserved`/`settled`/`released`/`aborted` 状态机，重启遗留 `reserved` 自动转 `aborted` 释放预留） | `claim_id`；索引 `(local_date, status)`、`(status, created_at ASC)` |
| `scheduler_runtime_state` | **v9 新增**：按命名空间 `state_key`（当前 `scheduler:*` 含 `scheduler:proactive`、`scheduler:bili_browse` 与 **v0.7.4.1 新增** `scheduler:lifecycle_heartbeat` 纯墙钟心跳；`cognitive:*` 含 `cognitive:memory_candidate_meta` 并预留 v0.7.6 复用）存取窄 JSON 对象的通用调度运行态表（单 key 原子 upsert、UTF-8 8192 字节上限、禁存敏感键与 `monotonic` 绝对值；未知遗留键保持惰性不迁移不消费） | `state_key` |

### 3. 核心表完整 DDL 参考

```sql
-- 全局单一状态机（含 v4 饱食度、v7 双尺度情绪/迟滞 与 v10 8 维情绪味道窄字段）
CREATE TABLE IF NOT EXISTS global_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mood REAL NOT NULL DEFAULT 60.0,
    energy REAL NOT NULL DEFAULT 80.0,
    social_battery REAL NOT NULL DEFAULT 80.0,
    activity_mode TEXT NOT NULL DEFAULT '活跃',
    last_active_ts INTEGER NOT NULL DEFAULT 0,
    tomorrow_mood_bias REAL NOT NULL DEFAULT 0.0,
    last_cue_id TEXT NOT NULL DEFAULT '',
    owner_signal_note TEXT,
    owner_signal_expires_ts INTEGER NOT NULL DEFAULT 0,
    consecutive_ignored INTEGER NOT NULL DEFAULT 0,
    last_proactive_ts INTEGER NOT NULL DEFAULT 0,
    last_reflection_ts INTEGER NOT NULL DEFAULT 0,
    last_drift_check_ts INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0,
    satiety REAL NOT NULL DEFAULT 70.0,
    last_fed_at INTEGER NOT NULL DEFAULT 0,
    last_food TEXT NOT NULL DEFAULT '',
    satiety_updated_at INTEGER NOT NULL DEFAULT 0,
    mood_fast REAL NOT NULL DEFAULT 0.0,
    mood_slow REAL NOT NULL DEFAULT 60.0,
    activity_mode_since INTEGER NOT NULL DEFAULT 0,
    affect_flavors_json TEXT NOT NULL DEFAULT '{}'
);
```

> **v10 `global_state.affect_flavors_json` 窄字段持久化与只读契约**：
> - **幂等增列与回滚**：`v10_affect_flavors_column` 仅在 `PRAGMA table_info(global_state)` 不含 `affect_flavors_json` 时执行 `ALTER TABLE global_state ADD COLUMN affect_flavors_json TEXT NOT NULL DEFAULT '{}'`，升级前经 `sqlite3.Connection.backup()` 自动备份至 `backups/`；不提供降级 DDL，回滚统一通过 `restore_database_backup()` 恢复升级前 v9 快照。
> - **窄字段原子更新红线**：`StateEngine.save_affect_flavors_json()` / `save_affect_flavors()` 仅执行 `UPDATE global_state SET affect_flavors_json = ? WHERE id = 1`（UTF-8 上限 `8192` 字节，超限或非法 JSON 拒绝落盘），**严禁覆写 `mood`/`mood_fast`/`mood_slow`/`energy`/`social_battery`/`satiety`/`updated_at` 等其他水位列**；常规 `StateEngine.save_state()` 亦严禁覆写 `affect_flavors_json`。读取遇损坏 JSON 时静默降级为空 `FlavorStateSnapshot()`。
> - **`offline_gap_detected` 严禁落盘契约**：停机/OS 休眠离线空白判定结果 `offline_gap_detected` 由 `LifecycleRuntimeState` 在运行期实时注入并只读透传至 `AffectReadonlySummary`（供本版看板与 v0.8.1 Reverie EMA 常态基线剔除离线空白样本），**绝不序列化或持久化写入 `affect_flavors_json`**。

```sql

-- 脱敏自我时间线
CREATE TABLE IF NOT EXISTS self_timeline (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp INTEGER NOT NULL,
    sanitized_source_platform TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL,
    first_person_summary TEXT NOT NULL,
    source_ref_id TEXT NOT NULL DEFAULT '',
    mood_tag TEXT NOT NULL DEFAULT '',
    shared_at INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);

-- 可培养兴趣
CREATE TABLE IF NOT EXISTS interests (
    topic TEXT PRIMARY KEY,
    score REAL NOT NULL DEFAULT 50.0,
    origin_type TEXT NOT NULL DEFAULT 'group_chat',
    origin_note TEXT NOT NULL DEFAULT '',
    stance_note TEXT NOT NULL DEFAULT '',
    last_mentioned_ts INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);

-- 跨平台通用媒体缓存
CREATE TABLE IF NOT EXISTS media_cache (
    cache_key TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

-- 跨平台身份映射预留表（schema_version=5，默认关闭）
CREATE TABLE IF NOT EXISTS identity_links (
    link_id INTEGER PRIMARY KEY AUTOINCREMENT,
    identity_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    user_id TEXT NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0 CHECK (verified IN (0, 1)),
    source TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    revoked_at INTEGER
);

CREATE UNIQUE INDEX IF NOT EXISTS identity_links_active_user_uq
    ON identity_links (platform, user_id)
    WHERE revoked_at IS NULL;

CREATE INDEX IF NOT EXISTS identity_links_identity_idx
    ON identity_links (identity_id, updated_at DESC);

CREATE INDEX IF NOT EXISTS identity_links_lookup_idx
    ON identity_links (platform, user_id, revoked_at);

-- 独立本地 Token 预算日聚合表（schema_version=9）
CREATE TABLE IF NOT EXISTS token_budget_daily (
    local_date TEXT PRIMARY KEY,
    used_tokens INTEGER NOT NULL DEFAULT 0 CHECK (used_tokens >= 0),
    reserved_tokens INTEGER NOT NULL DEFAULT 0 CHECK (reserved_tokens >= 0),
    updated_at INTEGER NOT NULL
);

-- Token 预算单次调用预留单（schema_version=9）
CREATE TABLE IF NOT EXISTS token_budget_claims (
    claim_id TEXT PRIMARY KEY,
    local_date TEXT NOT NULL,
    priority TEXT NOT NULL CHECK (priority IN ('background', 'group', 'owner_dm')),
    task_type TEXT NOT NULL,
    reserved_tokens INTEGER NOT NULL CHECK (reserved_tokens >= 0),
    actual_tokens INTEGER NOT NULL DEFAULT 0 CHECK (actual_tokens >= 0),
    status TEXT NOT NULL CHECK (status IN ('reserved', 'settled', 'released', 'aborted')),
    created_at INTEGER NOT NULL,
    settled_at INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_token_budget_claims_date_status
    ON token_budget_claims (local_date, status);

CREATE INDEX IF NOT EXISTS idx_token_budget_claims_status_created
    ON token_budget_claims (status, created_at ASC);

-- 通用窄 JSON 调度运行态表（schema_version=9）
CREATE TABLE IF NOT EXISTS scheduler_runtime_state (
    state_key TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
```

---

## 四、本地 RAG 向量库：`runtime/knowledge.db`

建表源码位置：`ChatRobot/src/core/knowledge/store.py`（自动按 `ChatRobot/knowledge/` 下 `.md` / `.txt` / `.pdf` 文档增量计算 SHA-256 与向量；独立于主记忆库 `memory.db`，不改写主库 `schema_version = 10`）。

- **向量提供方优先级（v0.7.4）**：本地 Embedding 槽位（当前使用 `bge-base-zh-v1.5-int8`，768 维；亦支持 512 维等任意合法维度）启用且校验可用时优先 0-Token 本地向量化；不可用时自动回退云端 `llm.embed_texts`（默认 768 维）或纯离线关键词检索。
- **`kb_index_meta` 与 staging 原子切换（v0.7.4）**：幂等新增 `kb_index_meta` 表记录 `embedding_signature`（如 `local:bge-base-zh-v1.5-int8:768` / `cloud:<model>:768` / `lexical:none:0`）与 `index_state`（`ready` / `rebuilding`）。当检测到签名/维度变更或上次重建遗留 `rebuilding` 时，`sync_index()` 先将全量切片与新维度向量写入临时表 `kb_files_staging` / `kb_chunks_staging`，全部完成后在**单个 SQLite 事务内原子替换**正式表并写入新签名与 `ready`；若中途失败或中断则丢弃 staging 表并完整保留既有可读索引，杜绝混合维度与空表窗口。

```sql
CREATE TABLE IF NOT EXISTS kb_files (
    rel_path TEXT PRIMARY KEY,
    file_sha256 TEXT NOT NULL,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS kb_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rel_path TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    heading TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    embedding BLOB
);

CREATE INDEX IF NOT EXISTS idx_kb_chunks_path
    ON kb_chunks (rel_path);

CREATE TABLE IF NOT EXISTS kb_index_meta (
    meta_key TEXT PRIMARY KEY,
    meta_value TEXT NOT NULL
);
```

---

## 五、其他运行时持久化文件（`ChatRobot/runtime/`）

以下文件/目录均位于运行期目录并已加入 `.gitignore`（不随 Git 提交个人数据或大模型权重）：
- `bot.lock`：OS 级单实例进程锁，防止误双开重复回复。
- `desktop_bridge.json`（**v0.8.0 新增**）：`ENABLE_DESKTOP_BRIDGE=true` 时由 `DesktopBridgeServer` 启动原子写入、关闭时校验 `boot_id` 清理的本机回环发现文件（含 `protocol_version`、`boot_id`、`pid`、`host=127.0.0.1`、随机/指定 `port` 与随机 32 字节 Bearer Token），仅由独立 `Desktop/` Rust 壳（`bridge_proxy.rs`）读取并统一以 `Authorization: Bearer <token>` 请求头鉴权，前端 WebView 永不接触 Token 或文件路径。
- `supervisor_ipc.json`：`tools/muai_supervisor.py` 启动时原子写入的本机回环 JSON-RPC 发现文件（含 `host`、`port`、`token`、`pid`），供 `muai_ctl.py`、`muai_mcp_bridge.py` 与 `Desktop/` 控制中心经 Rust 壳代理复用（启停核心、脱敏日志与 15 项白名单 `.env` 编辑）。
- `bili_credentials.json`：B 站独立小号登录凭证（JSON，由 `tools/bili_login.py` 原子写入或手动配置）。
- `bili_processed.json`：外设跨重启已处理事件防重表（JSON，由 `adapters/common/dedup.py` 维护，默认保留最近 10,000 条）。
- `models/<plugin_id>/`（**v0.7.4 可选本地轻量感知通用模型槽位目录**，默认由 `LOCAL_MODELS_DIR=runtime/models` 指向）：包含 `embedding/`（当前使用 `bge-base-zh-v1.5-int8` 768 维）与 `ocr/`（当前使用 `rapidocr-ppocrv6-small-onnx`）两个模型无关槽位及各自 `meta.json`（`schema_version = 1`）安全清单；运行时绝不自动联网下载，须通过 `manifest.py` 资源上限、防路径穿越及逐文件 SHA-256 校验（可用 `python tools/dev_cli.py verify-models` 离线核验）。
- `cache/sticker_ocr_index.json`（**v0.7.4 表情包 OCR 配文侧车缓存**）：由 `StickerOcrCache` 按表情包相对 POSIX 路径 + 文件 SHA-256 增量维护（含 `schema_version`、`ocr_model_version` 与 `items`），通过进程内 `threading.Lock` 串行协调与 `tempfile + fsync + os.replace` 原子写盘；绝不修改 `stickers/` 原始图片、绝不写入私域对话文本或向量，损坏时安全忽略并重建为空表。
- `telemetry/`（默认关闭不创建）：启用 `ENABLE_INTERACTION_TELEMETRY=true` 后按 UTC 日期分片保存脱敏标量遥测 `telemetry_YYYY-MM-DD.jsonl` 与本地随机盐 `.salt`（按 `TELEMETRY_TTL_DAYS` 自动清理）。

### 独立 `Desktop/` 本地偏好与零直连 SQLite 边界（v0.8.0）

- **OS 本地偏好文件 `prefs.json`**：独立 `Desktop/` 桌宠自身的窗口坐标、缩放、贴边方向、一键隐身热键、静音、全屏自动暂停、深浅主题与素材包 ID，仅由 Rust 壳（`Desktop/src-tauri/src/prefs.rs`）原子持久化于操作系统本地应用配置目录的 `prefs.json`，**绝不写入 `ChatRobot/.env` 或业务数据库**。
- **物理禁止直连业务 SQLite**：`Desktop/` 全部代码（前端 TypeScript、Tauri Rust 宿主及离线脚本）**绝不直接打开 `memory.db` 或 `knowledge.db`**，亦不直接读写 `ChatRobot/.env`；所有业务状态、活体记忆审批与配置编辑均经本机 `127.0.0.1` Bearer Token 回环桥接完成（已由 `ChatRobot/tests/modules/test_architecture_contracts.py` 自动化守卫锁死）。
