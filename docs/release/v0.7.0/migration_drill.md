# v0.7.0 迁移演练记录

本阶段复核既有迁移测试，未修改 `src/core/memory/migrations.py`，也未接触生产数据库。

| 演练 | 覆盖用例 | 结果 |
| --- | --- | --- |
| v5 → v8 升级、备份与恢复 | `modules.test_migrations.TestIncrementalMigrations.test_v060_v5_sample_db_upgrades_to_v8_with_backup_matches_fresh_v8_and_restores_to_v5` | PASS |
| v6 → v8 升级、mood 回填、备份与恢复 | `modules.test_migrations.TestIncrementalMigrations.test_v062_v6_sample_db_upgrades_to_v8_backfills_mood_idempotently_and_restores_to_v6` | PASS |
| v7 → v8 升级、约束、备份与恢复 | `modules.test_migrations.TestIncrementalMigrations.test_v063_v7_sample_db_upgrades_to_v8_with_backup_checks_constraints_and_restores_to_v7` | PASS |
| 高于代码版本拒绝启动 | `modules.test_migrations.TestIncrementalMigrations.test_higher_schema_version_than_code_is_rejected_on_startup` | PASS |
| 迁移失败回滚与备份恢复 | `modules.test_migrations.TestIncrementalMigrations.test_partial_upgrade_failure_rolls_back_only_failing_step_and_restores_from_backup` | PASS |
| 备份恢复后再次迁移幂等 | 由上述升级、恢复与 fresh-v8 schema 对比组合覆盖 | PASS |

本次全量离线单测共 474 项通过（Phase 2 退役 4 项 `legacy` 专属用例后对账）。测试使用临时目录和 `sqlite3.Connection.backup()`，不写入生产实例。

