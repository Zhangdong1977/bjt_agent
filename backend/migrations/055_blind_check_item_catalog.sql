-- 055: 暗标检测项目录 blind_check_item_catalog（幂等，可重复执行）
-- 背景（2026-12-17，doc/workspace/49-blind-check-web-scheme.md §4.1，任务 02）：
-- 方案化检查按「检测项目录」逐项判定。目录 = 官方方案库
-- docs/blind_check_rules/catalog/platform_rule_schema.json 的 214 个检测项定义
-- （分组 / key / 中文名 / 类型 / 默认等级 / 取值选项 / 别名），外加本项维护的两列：
-- support_mode（按什么方式判定）与 implemented（检查引擎是否已实现）。
-- 导入脚本 backend/scripts/import_blind_check_catalog.py 按 (group_key, item_key) 幂等 upsert，
-- 唯一索引就是它的 ON CONFLICT 目标。
-- 新库由 SQLAlchemy create_all() 建表；本迁移面向存量环境，写法同 050：
-- 双审计列由 Base 注入、updated_at 在 ORM 侧维护（models/base.py），库里只给 DEFAULT now()。
-- JSON 列类型与模型的 JSON 一致（同 040 / 045）。
CREATE TABLE IF NOT EXISTS blind_check_item_catalog (
    id VARCHAR(36) NOT NULL PRIMARY KEY,
    group_key VARCHAR(20) NOT NULL,
    item_key VARCHAR(60) NOT NULL,
    label VARCHAR(100) NOT NULL,
    field_type VARCHAR(20) NOT NULL,
    unit VARCHAR(20),
    default_level VARCHAR(10) NOT NULL,
    default_value TEXT,
    options JSON,
    aliases JSON,
    support_mode VARCHAR(20) NOT NULL,
    implemented BOOLEAN NOT NULL DEFAULT FALSE,
    extra JSON,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_blind_check_item_catalog_group_item
    ON blind_check_item_catalog(group_key, item_key);
CREATE INDEX IF NOT EXISTS ix_blind_check_item_catalog_group_key
    ON blind_check_item_catalog(group_key);
