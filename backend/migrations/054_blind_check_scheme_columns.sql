-- 054: blind_check_tasks 增加「来源 / 方案 / 待检文档 / 批注」相关列，工具会话改为可空（幂等，可重复执行）
-- 背景（2026-12-17，暗标检查方案化，工作区 doc/workspace/49 号任务 01）：
-- 暗标检查原先只有插件一条通道——页面在 Word 任务窗格里粘贴要求，任务强绑定 VSTO 工具会话，
-- 文档事实全部由插件只读采集。方案化流程新增 web 端入口（上传 docx、服务端引擎检查），
-- 插件端新流程也改为导出文档副本上传后走同一条检查链路：这两种任务都没有工具会话，
-- 而要挂上「用户确认过的检查方案」与「待检文档」。
-- channel：plugin_legacy = 旧流程（存量行全部回填为此值，行为不变）/ plugin = 插件新流程 / web = web 端。
-- tool_session_id 改为可空：旧流程照旧必填（由创建接口校验），新流程不建工具会话。
-- scheme_id / document_id 不加外键：预设表由后续迁移建；document_id 指向 documents.id，
-- 删文档时由代码置空，任务与报告保留。不加 CHECK 约束，枚举由代码（models/blind_check_task.py）维护，
-- 与 052 的取舍一致。
-- 同族教训（023/040/041/043/044）：新代码引用的每一列必须有对应迁移，预发布
-- create_all 建出的列不代表生产 schema 就绪。
ALTER TABLE blind_check_tasks ADD COLUMN IF NOT EXISTS channel VARCHAR(20);
ALTER TABLE blind_check_tasks ADD COLUMN IF NOT EXISTS scheme_id VARCHAR(36);
ALTER TABLE blind_check_tasks ADD COLUMN IF NOT EXISTS scheme_name VARCHAR(255);
ALTER TABLE blind_check_tasks ADD COLUMN IF NOT EXISTS scheme_snapshot JSONB;
ALTER TABLE blind_check_tasks ADD COLUMN IF NOT EXISTS document_id VARCHAR(36);
ALTER TABLE blind_check_tasks ADD COLUMN IF NOT EXISTS annotated_file_path VARCHAR(500);
ALTER TABLE blind_check_tasks ADD COLUMN IF NOT EXISTS annotated_generated_at TIMESTAMPTZ;

-- 存量行回填为旧流程，再固化默认值与非空（分三步是为了重复执行时结果不变）
UPDATE blind_check_tasks SET channel = 'plugin_legacy' WHERE channel IS NULL;
ALTER TABLE blind_check_tasks ALTER COLUMN channel SET DEFAULT 'plugin_legacy';
ALTER TABLE blind_check_tasks ALTER COLUMN channel SET NOT NULL;

ALTER TABLE blind_check_tasks ALTER COLUMN tool_session_id DROP NOT NULL;

CREATE INDEX IF NOT EXISTS ix_blind_check_tasks_document_id ON blind_check_tasks(document_id);

COMMENT ON TABLE blind_check_tasks IS '暗标检查任务：旧流程（插件粘贴要求 + 本机只读工具）与方案化流程（服务端引擎按检查方案判定）共用，按 channel 区分';
COMMENT ON COLUMN blind_check_tasks.channel IS '任务来源：plugin_legacy=旧流程（Word 任务窗格粘贴要求，存量行）/ plugin=插件新流程（导出文档副本上传）/ web=web 端上传';
COMMENT ON COLUMN blind_check_tasks.tool_session_id IS 'VSTO 工具会话；仅旧流程有值，方案化流程为 NULL';
COMMENT ON COLUMN blind_check_tasks.scheme_id IS '所用预设方案的 ID；粘贴 / 上传要求解析出的方案为 NULL';
COMMENT ON COLUMN blind_check_tasks.scheme_name IS '方案名称（平台模板名或用户填写的名称），历史列表的「规则名称」列';
COMMENT ON COLUMN blind_check_tasks.scheme_snapshot IS '用户确认后的检查方案快照：[{group_key, item_key, label, value, level, enabled}]；只存快照，预设更新不影响已发起的检查';
COMMENT ON COLUMN blind_check_tasks.document_id IS '待检文档 documents.id（方案化流程）；文档被删除后置空，任务与报告保留';
COMMENT ON COLUMN blind_check_tasks.annotated_file_path IS '带批注的文档副本路径；NULL = 尚未生成或已归档下线';
COMMENT ON COLUMN blind_check_tasks.annotated_generated_at IS '批注文档生成时间';
