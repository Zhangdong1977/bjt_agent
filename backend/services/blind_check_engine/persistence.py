"""检查结果的落库（任务 07）：逐项结论 → ``blind_check_item_results`` / ``blind_check_violations`` 的行。

- :func:`build_rows` 是纯函数：把逐项结论变成模型行（不碰会话），单测直接断言 add 了什么。
- :func:`persist_outcomes` 在**调用方的会话**里、一个事务内写完并提交：先锁住任务行核对它还在运行
  （执行期间接口可能已经把它取消——那时不写结果），清掉同任务的旧行（重放安全），再写逐项结果与违规记录、
  ``task.summary`` 与完成状态。Celery 任务里做会话 IO 一律把 ``AsyncSession`` 顺着调用链传进来，
  不经 ``inspect(obj).session``（会抛 MissingGreenlet，见 49 号 §八）。
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from sqlalchemy import delete, select

from backend.models import BlindCheckItemResult, BlindCheckTask, BlindCheckViolation
from backend.utils.time_utils import utc_now

from backend.services.blind_check_engine.types import (
    DETAIL_MAX_CHARS,
    DISPLAY_MAX_CHARS,
    EXCERPT_MAX_CHARS,
    LOCATION_MAX_CHARS,
    SUMMARY_MAX_CHARS,
    EvaluatedItem,
    Violation,
    clip,
    item_field,
    summarize,
)

RUNNING = "running"


def item_result_kwargs(task_id: str, sort_order: int, item: Any, outcome) -> dict[str, Any]:
    """逐项结果行的列值（顺序同方案快照，``sort_order`` 从 1 起）。"""
    return {
        "id": str(uuid4()),
        "task_id": task_id,
        "group_key": item_field(item, "group_key"),
        "item_key": item_field(item, "item_key"),
        "group_label": clip(item_field(item, "group_label"), 40),
        "label": clip(item_field(item, "label"), 200),
        "raw": item_field(item, "raw"),
        "expected_value": item_field(item, "value"),
        "expected_display": clip(item_field(item, "display"), 500),
        "level": item_field(item, "level"),
        "level_source": item_field(item, "level_source"),
        "enabled": item_field(item, "enabled", True) is not False,
        "status": outcome.status,
        "violation_count": outcome.violation_count,
        "actual_summary": clip(outcome.actual_summary, SUMMARY_MAX_CHARS) or None,
        "coverage_note": clip(outcome.coverage_note, 2000) or None,
        "truncated": outcome.truncated,
        "sort_order": sort_order,
    }


def violation_kwargs(task_id: str, item_result_id: str, item: Any, violation: Violation) -> dict[str, Any]:
    """违规记录行的列值（展示串按列宽再截一次，检查函数已经截过）。"""
    return {
        "id": str(uuid4()),
        "task_id": task_id,
        "item_result_id": item_result_id,
        "group_key": item_field(item, "group_key"),
        "item_key": item_field(item, "item_key"),
        "level": item_field(item, "level"),
        "paragraph_index": violation.paragraph_index,
        "char_start": violation.char_start,
        "char_end": violation.char_end,
        "story": violation.story or "main",
        "section_index": violation.section_index,
        "location_label": clip(violation.location_label, LOCATION_MAX_CHARS),
        "excerpt": clip(violation.excerpt, EXCERPT_MAX_CHARS) or None,
        "actual_value": violation.actual_value,
        "actual_display": clip(violation.actual_display, DISPLAY_MAX_CHARS),
        "detail": clip(violation.detail, DETAIL_MAX_CHARS),
    }


def build_rows(task_id: str, evaluated: list[EvaluatedItem]) -> tuple[list[BlindCheckItemResult], list[BlindCheckViolation]]:
    """逐项结论 → (逐项结果行, 违规记录行)。违规记录挂在各自逐项结果的 id 上。"""
    item_rows: list[BlindCheckItemResult] = []
    violation_rows: list[BlindCheckViolation] = []
    for sort_order, one in enumerate(evaluated, start=1):
        outcome = one.outcome
        fields = item_result_kwargs(task_id, sort_order, one.item, outcome)
        item_rows.append(BlindCheckItemResult(**fields))
        for violation in outcome.violations:
            violation_rows.append(
                BlindCheckViolation(**violation_kwargs(task_id, fields["id"], one.item, violation))
            )
    return item_rows, violation_rows


async def lock_running_task(db: Any, task_id: str):
    """锁住任务行并刷新它的当前状态（``FOR UPDATE`` + populate_existing）。

    执行期间接口可能已经把任务取消：落库前必须在行锁上重读，不能用执行开始时拿到的旧对象。
    返回任务行（可能是任务对象本身，属性已刷新）；任务不存在返回 None。调用方用完要 commit 或 rollback
    结束这个事务。
    """
    statement = (
        select(BlindCheckTask)
        .where(BlindCheckTask.id == task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return (await db.execute(statement)).scalar_one_or_none()


async def persist_outcomes(db: Any, task: Any, evaluated: list[EvaluatedItem]) -> bool:
    """一个事务落库：逐项结果、违规记录、``task.summary``、完成状态。任务已不在运行返回 False（什么也不写）。"""
    task_id = task.id
    current = await lock_running_task(db, task_id)
    if current is None or current.status != RUNNING:
        # 行锁随事务结束释放；不动库
        await db.rollback()
        return False
    await db.execute(
        delete(BlindCheckViolation).where(BlindCheckViolation.task_id == task_id).execution_options(synchronize_session=False)
    )
    await db.execute(
        delete(BlindCheckItemResult)
        .where(BlindCheckItemResult.task_id == task_id)
        .execution_options(synchronize_session=False)
    )
    item_rows, violation_rows = build_rows(task_id, evaluated)
    db.add_all(item_rows)
    db.add_all(violation_rows)
    task.summary = summarize(evaluated)
    task.status = "completed"
    task.completed_at = task.completed_at or utc_now()
    await db.commit()
    return True


__all__ = ["RUNNING", "build_rows", "item_result_kwargs", "lock_running_task", "persist_outcomes", "violation_kwargs"]
