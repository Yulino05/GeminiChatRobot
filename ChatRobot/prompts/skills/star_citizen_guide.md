# 星际公民攻略技能提示词与文案配置（热加载，保存即生效，无需重启）
# 说明：
# - 本文件定义 `star_citizen_guide` 技能的命令别名、采样参数、RAG 注入抬头与交互提示文案。
# - 如需改成其他游戏或知识领域攻略技能，可直接修改本文件及 `knowledge/` 目录下的文档。

name: star_citizen_guide
display_name: 星际公民攻略
commands: /查攻略, /攻略, /查资料, /知识库
admin_commands: /更新知识库, /重载知识库
temperature: 0.6
min_output_tokens: 600

## [context_header]
【参考星际公民攻略知识库（请优先依据以下资料准确回答，资料没写到的不要乱编数值）】

## [answer_guidance]
【字数控制：攻略问答】群友正在问星际公民攻略，请把关键步骤、位置或数值讲清楚（简洁有条理，约 2~5 句话，保持自然口语不要太死板；严禁使用 `**`、`#` 等 Markdown 粗体或标题标记）。

## [help_hint]
{prefix}/查攻略 <问题> — 检索星际公民攻略

## [usage_reply]
用法：{prefix}/查攻略 <星际公民问题>，例如：{prefix}/查攻略 秃鹫号打捞怎么卖货

## [empty_kb_reply]
知识库里还是空的呢~ 请管理员先把星际公民攻略放进 knowledge 文件夹再发 {prefix}/更新知识库 喵！

## [no_match_reply]
翻遍了星际公民攻略库也没找到「{query}」相关内容捏，可以换个关键词再问咱~

## [sync_start_reply]
收到！正在扫描 knowledge 目录并增量更新星际公民攻略索引...

## [sync_done_reply]
攻略知识库同步完成啦喵~ 本次新增/更新 {updated_files} 个文档，清理 {removed_files} 个旧文档；当前共 {total_files} 个文档、{total_chunks} 条知识片段。
