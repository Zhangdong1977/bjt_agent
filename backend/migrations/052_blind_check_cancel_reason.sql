-- 052: blind_check_tasks 补 cancel_reason 一列（幂等，可重复执行）
-- 背景（2026-11-28，批次一 1.1「暗标“用户取消”误记与误扣费」，32 号复盘 §四）：
-- 用户点取消、关闭 Word 任务窗格、插件因快照失效/文档切换判工具失败，三条链路
-- 此前共用同一个取消标志，一律落库 status=cancelled +「用户取消了暗标检查」并扣费；
-- 复盘窗口内 45 个「用户取消」没有一个是用户点的。
-- 新列记录真实原因：user / session_closed / snapshot_stale / document_switched，
-- 非用户原因结算时减免（billing.settle_task_consumption(waived=True)）。
-- 不加 CHECK 约束：该表此前没有任何约束，且枚举由代码（services/blind_check_cancel.py）
-- 统一维护，加约束会让后续增补原因必须再发一条迁移。
-- NULL = 历史行，读取与结算均按「用户原因」处理，旧数据不需要回填。
-- 同族教训（023/040/041/043/044）：新代码引用的每一列必须有对应迁移，预发布
-- create_all 建出的列不代表生产 schema 就绪。
ALTER TABLE blind_check_tasks ADD COLUMN IF NOT EXISTS cancel_reason VARCHAR(32);

COMMENT ON COLUMN blind_check_tasks.cancel_reason IS '取消原因：user=用户点取消 / session_closed=Word 页面已关闭 / snapshot_stale=文档快照失效 / document_switched=活动文档已切换；NULL=历史行，按用户原因处理';
