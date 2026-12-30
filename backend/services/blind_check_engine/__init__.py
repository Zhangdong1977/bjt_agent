"""暗标检查方案化流程的服务端检查引擎（任务 07，doc/workspace/49 §4.3、决定 1、2）。

任务执行时按**方案快照**逐项判定 docx：加载文档模型（任务 03）→ 段落归类（任务 04）→ 对每个启用的检查项
按 ``(group_key, item_key)`` 找检查函数判定 → 违规记录与逐项结果一个事务落库。**旧流程（插件粘贴要求 +
本机只读工具）不经过这里，代码路径不变。**

    from backend.services.blind_check_engine import run_scheme_check, SchemeCheckCancelled, SchemeCheckError

    result = await run_scheme_check(task, db, cancel_event=event, publish=_publish)   # db 是调用方的 AsyncSession

口径：

- **首批 8 项**（登记表 ``registry.CHECKS``，key 见 ``docs/blind_check_rules/_catalog_reference.md``）：正文字体 /
  正文字号 / 正文颜色（纯黑）/ 标题通用字体 / 标题通用字号 / 行距 / 页边距（上、下、左、右各一项）/
  不允许插入页眉页脚。不在登记表的检测项落「暂不支持」，不得判通过。
- **范围**取自归类：正文 = 归 ``body`` 且高 / 中置信的段落；标题 = 归 ``heading`` 且高 / 中置信的段落；页边距按节；
  页眉页脚看各节生效的页眉 / 页脚部件。
- **降级**：``checks_available`` 给出说明时（空文档、归不出正文、文档没有可靠标题）该项落「需人工确认」并把说明写进
  覆盖说明；文档模型的 warnings 里影响该项判定的（没有样式部件、页眉页脚部件缺失、末节没有节属性、有没读进来的内容块）
  同样转需人工确认；字体 / 字号 / 颜色解析不出来的文字、没写页面设置的节算「判不准」——**归不出类、判不准都不等于合规**。
- **违规记录**：一段一条，但每处都报——``actual_value`` 按不合规的取值分列，每个取值带字数和它的每一处区间（``spans``）。
- **存储上限**：每个检测项最多存 5000 条违规记录，``violation_count`` 记真实总数、``truncated`` 标记是否截断。
- **计费**：首批 8 项不调模型、不调 OCR，任务名下零用量，结算沿现有路径（结算为 0）。

包结构（入口路径 ``backend.services.blind_check_engine``）：

- types.py         状态与常量、Violation / CheckResult / ItemOutcome / EvaluatedItem、finalize、计数
- measure.py       实际值的测量与展示（东亚字体归属、字号 / 颜色 / 行距展示、占比概况）
- scope.py         检查范围（正文 / 标题段落）与位置文案
- checks_text.py   文字类检查（纯函数）
- checks_page.py   页面类检查（纯函数）
- registry.py      (分组, 检测项) → 检查函数、依赖的归类类别、受影响的 warnings
- runner.py        evaluate_item / evaluate_document（同步）与 run_scheme_check（Celery 调用的异步入口）
- persistence.py   逐项结论 → 模型行、落库（调用方的会话）
- report.py        报告聚合与查询（报告接口用）
"""

from __future__ import annotations

from backend.services.blind_check_engine.checks_page import (
    MARGIN_ITEMS,
    check_margin_bottom,
    check_margin_left,
    check_margin_right,
    check_margin_top,
    check_no_header_footer,
)
from backend.services.blind_check_engine.checks_text import (
    check_body_color,
    check_body_font,
    check_body_size,
    check_heading_font,
    check_heading_size,
    check_line_spacing,
)
from backend.services.blind_check_engine.persistence import build_rows, lock_running_task, persist_outcomes
from backend.services.blind_check_engine.registry import CHECKS, CheckSpec, check_spec, implemented_keys
from backend.services.blind_check_engine.runner import (
    SchemeCheckCancelled,
    SchemeCheckError,
    evaluate_document,
    evaluate_item,
    run_scheme_check,
    snapshot_of,
)
from backend.services.blind_check_engine.types import (
    FAILED,
    ITEM_STATUSES,
    LEVELS,
    MAX_VIOLATIONS_PER_ITEM,
    NEEDS_CONFIRMATION,
    NOT_APPLICABLE,
    NOT_SUPPORTED,
    PASSED,
    SKIPPED,
    CheckResult,
    EvaluatedItem,
    ItemOutcome,
    Violation,
    finalize,
    summarize,
    summarize_counts,
)

__all__ = [
    "CHECKS",
    "CheckResult",
    "CheckSpec",
    "EvaluatedItem",
    "FAILED",
    "ITEM_STATUSES",
    "ItemOutcome",
    "LEVELS",
    "MARGIN_ITEMS",
    "MAX_VIOLATIONS_PER_ITEM",
    "NEEDS_CONFIRMATION",
    "NOT_APPLICABLE",
    "NOT_SUPPORTED",
    "PASSED",
    "SKIPPED",
    "SchemeCheckCancelled",
    "SchemeCheckError",
    "Violation",
    "build_rows",
    "check_body_color",
    "check_body_font",
    "check_body_size",
    "check_heading_font",
    "check_heading_size",
    "check_line_spacing",
    "check_margin_bottom",
    "check_margin_left",
    "check_margin_right",
    "check_margin_top",
    "check_no_header_footer",
    "check_spec",
    "evaluate_document",
    "evaluate_item",
    "finalize",
    "implemented_keys",
    "lock_running_task",
    "persist_outcomes",
    "run_scheme_check",
    "snapshot_of",
    "summarize",
    "summarize_counts",
]
