-- 053: bid_wizard_qa_tasks 补 free_trial 一列（幂等，可重复执行）
-- 背景（2026-11-29 用户决策「付费墙后移」）：未充值用户放开「解读招标文件 + 问卷」两步，
-- 放开到生成大纲之前。可用余额 ≤ 0 的用户发起解读 / 问卷 / 追问时，授权层
-- （services/task_lifecycle.authorize_wizard_qa_start）按「发起时」的余额判定本次免费，
-- 把结果写进本列；结算（services/billing.settle_task_consumption）只认本列、不读钱包现值
-- ——钱包在任务发起到结算之间会变（用户可能刚充值），读现值会让同一次免费试用被扣点。
-- True  = 免费试用：consumption_records.sales_points = 0、成本两列照记、不建 allocation
--         （note =「未充值用户免费试用，不计费」，与暗标减免同口径）；
-- FALSE = 照常计费（含迁移前的全部历史行，NULL 语义不存在——NOT NULL DEFAULT FALSE）。
-- 为什么不复用 result / billing_multiplier=0：result 的含义是任务产物，把计费判定藏进去，
-- 以后谁真往里写结果就会把标记冲掉、零余额用户被扣成负数；billing_multiplier=0 与运营配置的
-- 「零倍率免费功能」分不开，每日免费次数也数不出来。
-- 每日免费次数按 user_id + free_trial + started_at 统计，user_id 上已有索引，不另建。
-- 对旧代码无害：旧代码的 INSERT 不带本列，取默认值 FALSE；SELECT 不读本列。
-- ⚠️ 发布顺序：本迁移必须先于新代码生效——新代码 INSERT 会写本列，列不存在则 AI 编标的
-- 全部问答微任务（含付费用户的解读/大纲）500。同族教训（023/040/041/043/044）。
ALTER TABLE bid_wizard_qa_tasks ADD COLUMN IF NOT EXISTS free_trial BOOLEAN NOT NULL DEFAULT FALSE;

COMMENT ON COLUMN bid_wizard_qa_tasks.free_trial IS '未充值用户免费试用（2026-11-29）：TRUE=发起时可用余额<=0、按免费试用放行，结算不扣点（成本照记）；FALSE=照常计费';
