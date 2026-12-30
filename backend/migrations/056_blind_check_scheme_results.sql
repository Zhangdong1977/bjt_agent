-- 056: 暗标检查方案化流程的结果表——逐项结果与违规记录（幂等，可重复执行）
-- 背景（2026-12-17，doc/workspace/49-blind-check-web-scheme.md §4.1 / 决定 1，任务 07）：
-- 方案化流程（channel = web / plugin）由服务端检查引擎按方案快照逐项判定 docx。确定性检查项的
-- 每处违规直接落库成一条「违规记录」（要求值、实际值、位置、原文摘录、来源故事、等级），报告与
-- 批注文档按记录走；每个（任务 × 检测项）另有一行「逐项结果」（通过 / 不通过 / 需人工确认 /
-- 暂不支持 / 不适用 / 未设置或停用），带真实违规总数与覆盖说明。旧流程（plugin_legacy）的
-- 发现仍写 blind_check_findings，不碰这两张表。
-- 防撑爆：每个检测项最多存 500 条违规记录（violation_count 记真实总数，truncated 标记是否截断）。
-- 枚举（status / level / level_source）由代码维护、不加 CHECK 约束（同 052 / 054 的取舍）。
-- 新库由 SQLAlchemy create_all() 建表；本迁移面向存量环境。双审计列同 055。
-- 同族教训（023/040/041/043/044）：新代码引用的每一列必须有对应迁移，预发布
-- create_all 建出的列不代表生产 schema 就绪。
CREATE TABLE IF NOT EXISTS blind_check_item_results (
    id VARCHAR(36) NOT NULL PRIMARY KEY,
    task_id VARCHAR(36) NOT NULL,
    group_key VARCHAR(40) NOT NULL,
    item_key VARCHAR(80) NOT NULL,
    group_label VARCHAR(40) NOT NULL DEFAULT '',
    label VARCHAR(200) NOT NULL DEFAULT '',
    raw TEXT,
    expected_value JSONB,
    expected_display VARCHAR(500) NOT NULL DEFAULT '',
    level VARCHAR(10) NOT NULL,
    level_source VARCHAR(10) NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    status VARCHAR(20) NOT NULL,
    violation_count INTEGER NOT NULL DEFAULT 0,
    actual_summary VARCHAR(1000),
    coverage_note TEXT,
    truncated BOOLEAN NOT NULL DEFAULT FALSE,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT fk_blind_check_item_results_task FOREIGN KEY (task_id)
        REFERENCES blind_check_tasks(id) ON DELETE CASCADE,
    CONSTRAINT uq_blind_check_item_results_task_group_item UNIQUE (task_id, group_key, item_key)
);

CREATE TABLE IF NOT EXISTS blind_check_violations (
    id VARCHAR(36) NOT NULL PRIMARY KEY,
    task_id VARCHAR(36) NOT NULL,
    item_result_id VARCHAR(36) NOT NULL,
    group_key VARCHAR(40) NOT NULL,
    item_key VARCHAR(80) NOT NULL,
    level VARCHAR(10) NOT NULL,
    paragraph_index INTEGER,
    char_start INTEGER,
    char_end INTEGER,
    story VARCHAR(40) NOT NULL DEFAULT 'main',
    section_index INTEGER,
    location_label VARCHAR(200) NOT NULL DEFAULT '',
    excerpt VARCHAR(500),
    actual_value JSONB,
    actual_display VARCHAR(500) NOT NULL DEFAULT '',
    detail VARCHAR(1000) NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT fk_blind_check_violations_task FOREIGN KEY (task_id)
        REFERENCES blind_check_tasks(id) ON DELETE CASCADE,
    CONSTRAINT fk_blind_check_violations_item_result FOREIGN KEY (item_result_id)
        REFERENCES blind_check_item_results(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_blind_check_violations_task_group_item
    ON blind_check_violations(task_id, group_key, item_key);
CREATE INDEX IF NOT EXISTS ix_blind_check_violations_item_result
    ON blind_check_violations(item_result_id);

COMMENT ON TABLE blind_check_item_results IS '暗标检查（方案化流程）的逐项结果：每个（任务 × 检测项）一行，状态为通过 / 不通过 / 需人工确认 / 暂不支持 / 不适用 / 未设置或停用；「不适用」「需人工确认」都不算通过';
COMMENT ON COLUMN blind_check_item_results.task_id IS '暗标检查任务 blind_check_tasks.id，删任务级联';
COMMENT ON COLUMN blind_check_item_results.group_key IS '检测项目录的分组 key（pagesetup / toc / heading / body / paragraph / figure / content / other）';
COMMENT ON COLUMN blind_check_item_results.item_key IS '检测项目录里该分组的检测项 key（如 font_names / size_half_points / margin_top_cm）';
COMMENT ON COLUMN blind_check_item_results.raw IS '要求原文（方案快照里的 raw）';
COMMENT ON COLUMN blind_check_item_results.expected_value IS '服务端规范化的要求机器值：字号是半磅值、行距 {rule, pt | multiple}、数值是数字或 {min, max}、开关是 bool、字体是列表';
COMMENT ON COLUMN blind_check_item_results.expected_display IS '要求机器值的规范写法（如「四号（14磅）」「固定值25磅」）';
COMMENT ON COLUMN blind_check_item_results.level IS '等级：fatal=废标项 / normal=一般项 / info=信息（沿用方案快照）';
COMMENT ON COLUMN blind_check_item_results.level_source IS '等级来源：official / default / user（沿用方案快照）';
COMMENT ON COLUMN blind_check_item_results.enabled IS '方案快照里是否启用；停用项落 skipped';
COMMENT ON COLUMN blind_check_item_results.status IS 'passed=通过 / failed=不通过 / needs_confirmation=需人工确认 / not_supported=暂不支持 / not_applicable=不适用（文档里没有这类对象）/ skipped=未设置或停用';
COMMENT ON COLUMN blind_check_item_results.violation_count IS '违规真实总数（不受每项 500 条的存储上限影响）';
COMMENT ON COLUMN blind_check_item_results.actual_summary IS '实际值概况，如「宋体 95% / 黑体 5%」';
COMMENT ON COLUMN blind_check_item_results.coverage_note IS '覆盖说明：为什么是需人工确认 / 不适用 / 暂不支持 / 未检查，查了什么没查什么';
COMMENT ON COLUMN blind_check_item_results.truncated IS '违规记录是否只存了前一部分（每项最多 500 条）';
COMMENT ON COLUMN blind_check_item_results.sort_order IS '在方案快照里的顺序，从 1 起；报告按它排';
COMMENT ON TABLE blind_check_violations IS '暗标检查（方案化流程）的违规记录：每处违规一行，报告与批注文档按它走；每个检测项最多存 500 条';
COMMENT ON COLUMN blind_check_violations.item_result_id IS '所属逐项结果 blind_check_item_results.id，级联删除';
COMMENT ON COLUMN blind_check_violations.level IS '沿用所属检测项的等级：fatal / normal / info';
COMMENT ON COLUMN blind_check_violations.paragraph_index IS '正文段序号（1 起，含表格内段落，同 Word 正文故事）；页眉页脚、节级记录为 NULL';
COMMENT ON COLUMN blind_check_violations.char_start IS '违规文字在段落文本里的起始字符偏移（半开区间，按码点计）；段级 / 节级记录为 NULL';
COMMENT ON COLUMN blind_check_violations.char_end IS '违规文字在段落文本里的结束字符偏移（不含）';
COMMENT ON COLUMN blind_check_violations.story IS '来源故事：main=正文 / header-N=页眉 / footer-N=页脚 / textbox-N=文本框';
COMMENT ON COLUMN blind_check_violations.section_index IS '所属节序号，0 起（同文档模型 Section.index）；展示时 +1；不在节里为 NULL';
COMMENT ON COLUMN blind_check_violations.location_label IS '给人看的位置：「第 123 段」「第 2 节」「页眉（第 1 节）」';
COMMENT ON COLUMN blind_check_violations.excerpt IS '原文摘录，截到 500 字';
COMMENT ON COLUMN blind_check_violations.actual_value IS '实际值的机器形态（字体分布 / 字号分布 / 颜色 / 行距 / 边距 twip 与厘米 / 页眉页脚部件）';
COMMENT ON COLUMN blind_check_violations.actual_display IS '实际值的展示串';
COMMENT ON COLUMN blind_check_violations.detail IS '一句话说明：要求什么、实际什么';
