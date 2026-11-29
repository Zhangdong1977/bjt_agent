"""AI编标「未充值用户免费试用」的唯一定义处（2026-11-29 用户决策）。

用户决策：付费墙从未充值用户的第一步（解读）后移到「生成大纲」之前。此前零余额用户在
AI 编标第一步就被 402 拦住——近 30 天 25 个流失用户里 6 个（24%）停在这一步；解读与问卷
两步成本约每人 0.21 元。

本模块只放**常量与纯函数**（不 import 模型/DB/Redis），供授权层（task_lifecycle）、计费层
（billing）与测试引用，避免各处各写一份字面量（同 services/blind_check_cancel.py）。

归类原则：**生成大纲之前**用户必需的步骤免费；**大纲及之后**、以及拿不准的 action 一律付费。
没列进 FREE_TRIAL_ACTIONS 的 action 都按付费处理（task_lifecycle.authorize_wizard_qa_start），
新增 action 时默认是安全的。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

# 免费试用的同步微任务（bid_wizard_qa_tasks.action）：
#   tender_analysis  解读招标文件（POST /wizards/{id}/analysis）
#   questionnaire    生成问卷 + 问卷追问轮（POST /questionnaire、/questionnaire/round 同一 action）
#   qa_ask           侧栏追问（POST /qa/ask）：只在「需求确认」阶段出现，服务于问卷/需求阶段，
#                    读招标要素 + 已确认需求 + 素材索引作答，轻交互（120s）
FREE_TRIAL_ACTIONS: frozenset[str] = frozenset({"tender_analysis", "questionnaire", "qa_ask"})

# 付费的同步微任务（action 全集的另一半；测试据此核对归类不漏）：
#   spec_generate    生成大纲——付费墙所在
#   spec_revise      AI 修改大纲（整份重写，大额 LLM）
#   capability       应答口径建议：不是进入大纲的必需步骤（可选按钮），基于素材索引逐项判断，
#                    属大额调用；用户决策只点名「解读 + 问卷」→ 拿不准的归付费
PAID_ACTIONS: frozenset[str] = frozenset({"spec_generate", "spec_revise", "capability"})

# 与改前 _run_qa_task 调 authorize_billable_task_start 时的 operation_name 一致（日志/文案口径不变）
WIZARD_QA_OPERATION_NAME = "标书生成问答"

# 零余额用户点付费动作时的 402 文案（detail.code 仍是 INSUFFICIENT_BALANCE，前端据此弹充值提示）
PAYWALL_MESSAGE = "解读与问卷免费试用，生成大纲起需要点数，请先充值"
# capability 在大纲之前、但不在免费范围：文案单列，免得说成「生成大纲起」
PAYWALL_MESSAGES_BY_ACTION: dict[str, str] = {
    "capability": "解读与问卷免费试用；AI 生成应答口径建议需要点数，请先充值",
}
# 免费次数用完（detail.code = FREE_TRIAL_LIMIT_REACHED）
FREE_TRIAL_LIMIT_CODE = "FREE_TRIAL_LIMIT_REACHED"
FREE_TRIAL_LIMIT_MESSAGE = "今日免费试用次数已用完，充值后可继续"

# 减免流水标记（consumption_records.note）：对账、巡检按它筛出「零扣点但有成本」的行。
# 与暗标减免（billing.WAIVED_NOTE）同口径——不扣钱包、不建 allocation、成本两列照记；
# 文案分开：把「成功跑完的免费试用」记成「系统原因中止」会误导对账。两类都以「不计费」结尾，
# note LIKE '%不计费' 可一并筛出。
FREE_TRIAL_NOTE = "未充值用户免费试用，不计费"

_BEIJING = timezone(timedelta(hours=8))


def beijing_day_start(now: datetime) -> datetime:
    """``now`` 所在北京时间自然日的零点，返回带时区的 UTC 时刻（可直接与 TIMESTAMPTZ 列比较）。

    用固定 +8 而不是 ZoneInfo("Asia/Shanghai")：中国不实行夏令时，且 Windows 上没装 tzdata 时
    ZoneInfo 会在调用期抛 ZoneInfoNotFoundError。
    """
    local = now.astimezone(timezone.utc) + timedelta(hours=8)
    midnight_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight_local.replace(tzinfo=_BEIJING).astimezone(timezone.utc)


def paywall_message_for(action: str) -> str:
    return PAYWALL_MESSAGES_BY_ACTION.get(action, PAYWALL_MESSAGE)


def is_free_trial_task(task: Any) -> bool:
    """任务行是否「发起时按免费试用放行」。

    只认行上的标记，不读钱包现值——钱包在任务发起到结算之间会变（用户可能刚充值）。
    迁移前的历史行 / 测试替身没有该属性：getattr 兜底按付费处理。
    """
    return getattr(task, "free_trial", False) is True
