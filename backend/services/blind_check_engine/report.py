"""报告的聚合与查询（任务 07）：``GET /blind-check/tasks/{id}/report`` 与 ``/violations`` 用。

- 报告按 8 个分组给（目录顺序：页面设置 / 目录 / 标题 / 正文 / 段落 / 图表 / 内容检查 / 其他检查），每组含逐项结果，
  每项带**前 N 条**违规记录（``?limit=``，默认 10）；其余用 ``/violations`` 分页取。
- ``summary`` 与 ``task.summary`` 同一个函数（``types.summarize_counts``）从逐项结果算出来。
- 违规记录的次序：先按检查项在方案里的顺序，项内按文档位置（段序号 → 字符偏移 → 节序号），没有位置的排最后，
  最后按 id 兜底——保证分页稳定。
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable, Optional

from sqlalchemy import Select, case, func, select

from backend.models import BlindCheckItemResult, BlindCheckViolation
from backend.services.blind_check_catalog import GROUP_LABELS

from backend.services.blind_check_engine.types import ITEM_STATUSES, summarize_counts

#: 报告里分组的顺序（目录的 8 个分组）
GROUP_ORDER: tuple[str, ...] = tuple(GROUP_LABELS)

#: 违规记录在检查项内的次序：段序号 → 字符偏移 → 节序号（None 排最后）
POSITION_ORDER: tuple[Any, ...] = (
    case((BlindCheckViolation.paragraph_index.is_(None), 1), else_=0),
    BlindCheckViolation.paragraph_index,
    case((BlindCheckViolation.char_start.is_(None), 1), else_=0),
    BlindCheckViolation.char_start,
    case((BlindCheckViolation.section_index.is_(None), 1), else_=0),
    BlindCheckViolation.section_index,
    BlindCheckViolation.id,
)


def item_results_query(task_id: str) -> Select:
    """任务的逐项结果，按方案里的顺序。"""
    return select(BlindCheckItemResult).where(BlindCheckItemResult.task_id == task_id).order_by(BlindCheckItemResult.sort_order)


def _violation_filters(task_id: str, group_key: Optional[str], item_key: Optional[str], level: Optional[str]) -> list[Any]:
    conditions = [BlindCheckViolation.task_id == task_id]
    if group_key:
        conditions.append(BlindCheckViolation.group_key == group_key)
    if item_key:
        conditions.append(BlindCheckViolation.item_key == item_key)
    if level:
        conditions.append(BlindCheckViolation.level == level)
    return conditions


def report_violations_query(task_id: str, limit: int) -> Select:
    """报告用的违规记录：每个检查项的前 ``limit`` 条（窗口函数按项编号），按检查项顺序、项内按文档位置。"""
    ranked = (
        select(
            BlindCheckViolation.id.label("id"),
            func.row_number()
            .over(partition_by=BlindCheckViolation.item_result_id, order_by=POSITION_ORDER)
            .label("rank"),
        )
        .where(BlindCheckViolation.task_id == task_id)
        .subquery()
    )
    return (
        select(BlindCheckViolation)
        .join(ranked, BlindCheckViolation.id == ranked.c.id)
        .join(BlindCheckItemResult, BlindCheckItemResult.id == BlindCheckViolation.item_result_id)
        .where(ranked.c.rank <= limit)
        .order_by(BlindCheckItemResult.sort_order, *POSITION_ORDER)
    )


def violations_page_query(
    task_id: str, *, group_key: Optional[str] = None, item_key: Optional[str] = None, level: Optional[str] = None,
    offset: int = 0, limit: int = 50,
) -> Select:
    """某个检测项（或某个等级）的违规记录，按文档位置分页。"""
    return (
        select(BlindCheckViolation)
        .where(*_violation_filters(task_id, group_key, item_key, level))
        .order_by(*POSITION_ORDER)
        .offset(offset)
        .limit(limit)
    )


def violations_count_query(
    task_id: str, *, group_key: Optional[str] = None, item_key: Optional[str] = None, level: Optional[str] = None
) -> Select:
    """同一组筛选下的总数。"""
    return select(func.count()).select_from(BlindCheckViolation).where(*_violation_filters(task_id, group_key, item_key, level))


def group_violations(rows: Iterable[Any]) -> dict[str, list[Any]]:
    """违规记录按所属逐项结果的 id 归堆（保持查询给的次序）。"""
    grouped: dict[str, list[Any]] = defaultdict(list)
    for row in rows:
        grouped[row.item_result_id].append(row)
    return grouped


def build_report(task_id: str, status: str, item_rows: list[Any], violations: Iterable[Any]) -> dict[str, Any]:
    """报告载荷（纯函数）：``{task_id, status, summary, groups}``。"""

    def count_by(rows: list[Any]) -> dict[str, int]:
        counts = {name: 0 for name in ITEM_STATUSES}
        for row in rows:
            counts[row.status] = counts.get(row.status, 0) + 1
        return counts

    by_item = group_violations(violations)
    summary = summarize_counts((row.level, row.status, row.violation_count) for row in item_rows)
    keys = list(GROUP_ORDER) + sorted({row.group_key for row in item_rows} - set(GROUP_ORDER))
    groups = []
    for key in keys:
        rows = [row for row in item_rows if row.group_key == key]
        groups.append(
            {
                "group_key": key,
                "group_label": rows[0].group_label if rows and rows[0].group_label else GROUP_LABELS.get(key, key),
                "item_count": len(rows),
                "violation_count": sum(row.violation_count or 0 for row in rows),
                "by_status": count_by(rows),
                "items": [
                    {"item": row, "violations": by_item.get(row.id, [])} for row in rows
                ],
            }
        )
    return {"task_id": task_id, "status": status, "summary": summary, "groups": groups}


__all__ = [
    "GROUP_ORDER",
    "POSITION_ORDER",
    "build_report",
    "group_violations",
    "item_results_query",
    "report_violations_query",
    "violations_count_query",
    "violations_page_query",
]
