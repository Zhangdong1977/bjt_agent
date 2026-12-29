"""标书审查汇总层 — 整体修改清单 + 预估评分表（doc/workspace/29）.

汇总发生在"总体报告生成"这一步（report_agent.generate_overall_report）：
子代理循环、review_results 落库、反馈、Open API 的语义都不变。

包结构（入口路径 ``backend.services.review_consolidation``）：
- common.py          检查项包索引、清单行结构、行键、排序与统计；越界页码置空（doc 33 的 3.5）
- llm.py             LLM 调用封装（超时、计量、并行上限、阶段预算）
- atomize.py         A 原子化：每个大类一次调用 → 代码校验 → 逐级兜底
- grouping.py        B 归组：跨大类重复报出的事项只标记不删除
- conflicts.py       D 跨子代理矛盾调和：同一事实的相反结论（doc 33 的 3.2）；图片取证完整性门禁
- severity_tables.py 严重度判定表：按「规则 + 检查项」把问题措辞映射到固定等级（doc 33 的 3.3）
- scoring.py         C 评分表：招标文件评分办法台账 + 逐项对账

pipeline.py 按上面的顺序编排：A ∥ C1 →（B → 判定表 → D ∥ C2 ∥ 总体报告 LLM）→ 收尾。
废标风险等级由代码按清单判定（report_agent.rejection_level_from_items，doc 33 的 3.4）。

本文件对外只暴露入口函数；纯函数便于单测，编排见 build_consolidation。
"""

from __future__ import annotations

from backend.services.review_consolidation.common import (
    CHECKLIST_MODES,
    REJECTION_RULE_DOC_CODES,
    ROW_ORIGINS,
    SCORE_RULE_DOC_CODES,
    SEVERITY_LABELS,
    SEVERITY_ORDER,
    CheckItemPack,
    build_check_item_rows,
    index_check_item_packs,
)

__all__ = [
    "CHECKLIST_MODES",
    "REJECTION_RULE_DOC_CODES",
    "ROW_ORIGINS",
    "SCORE_RULE_DOC_CODES",
    "SEVERITY_LABELS",
    "SEVERITY_ORDER",
    "CheckItemPack",
    "build_check_item_rows",
    "index_check_item_packs",
]
