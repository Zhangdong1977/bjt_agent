"""检查结果的落库（services/blind_check_engine/persistence.py）：逐项结论 → 模型行 → 一个事务写进库。

前半是纯函数（``build_rows``），后半在内存 SQLite 上跑真 SQL（``tests/blind_check_engine_db.py``）：
写入、重放安全、执行期间任务被取消时不写、每项存储上限。不连预发布 PG。"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models import BlindCheckItemResult, BlindCheckTask, BlindCheckViolation
from backend.services.blind_check_engine.persistence import build_rows, persist_outcomes
from backend.services.blind_check_engine.types import (
    DETAIL_MAX_CHARS,
    DISPLAY_MAX_CHARS,
    EXCERPT_MAX_CHARS,
    LOCATION_MAX_CHARS,
    MAX_VIOLATIONS_PER_ITEM,
    FAILED,
    NEEDS_CONFIRMATION,
    NOT_SUPPORTED,
    PASSED,
    CheckResult,
    EvaluatedItem,
    Violation,
    finalize,
)
from backend.tests import blind_check_engine_db as db
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit


def violation(index: int, **overrides) -> Violation:
    values = {
        "paragraph_index": index,
        "char_start": 0,
        "char_end": 4,
        "story": "main",
        "section_index": 0,
        "location_label": "第 %d 段" % index,
        "excerpt": "本项目的工期十二个月。",
        "actual_value": [{"font": "黑体", "chars": 4, "spans": [[0, 4]]}],
        "actual_display": "黑体 4 字",
        "detail": "要求宋体；本段有 4 个字不是：黑体 4 字",
    }
    values.update(overrides)
    return Violation(**values)


def evaluated():
    """三个检查项：不通过（2 处）、通过、暂不支持。"""
    return [
        EvaluatedItem(
            sx.item("body", "font_names", ["宋体"], raw="正文采用宋体", display="宋体"),
            finalize(CheckResult(violations=(violation(3), violation(5)), actual_summary="宋体 95%（120字） / 黑体 5%（8字）")),
        ),
        EvaluatedItem(
            sx.item("pagesetup", "margin_top_cm", 2.5, raw="上边距 2.5 厘米", display="2.5厘米", level="normal"),
            finalize(CheckResult(actual_summary="2.5厘米 100%（2节）")),
        ),
        EvaluatedItem(
            sx.item("toc", "has_toc", True, raw="应有目录", level="info", enabled=False),
            finalize(CheckResult(unsupported="检查引擎尚未实现")),
        ),
    ]


# ---------------------------------------------------------------------------
# build_rows：纯函数
# ---------------------------------------------------------------------------


def test_build_rows_maps_each_item_and_its_violations():
    item_rows, violation_rows = build_rows("task-1", evaluated())

    assert [row.status for row in item_rows] == [FAILED, PASSED, NOT_SUPPORTED]
    assert [row.sort_order for row in item_rows] == [1, 2, 3]
    first = item_rows[0]
    assert (first.task_id, first.group_key, first.item_key) == ("task-1", "body", "font_names")
    assert (first.group_label, first.label, first.raw) == ("正文", "font_names", "正文采用宋体")
    # 要求值：机器值与规范写法都存
    assert first.expected_value == ["宋体"] and first.expected_display == "宋体"
    assert (first.level, first.level_source, first.enabled) == ("fatal", "official", True)
    assert first.violation_count == 2 and first.truncated is False
    assert first.actual_summary == "宋体 95%（120字） / 黑体 5%（8字）" and first.coverage_note is None
    assert item_rows[1].expected_value == 2.5 and item_rows[1].violation_count == 0
    # 第三个检查项停用：结果行照存，enabled 记 False
    assert item_rows[2].enabled is False

    assert len(violation_rows) == 2
    row = violation_rows[0]
    assert (row.task_id, row.item_result_id) == ("task-1", first.id)
    assert (row.group_key, row.item_key, row.level) == ("body", "font_names", "fatal")
    # 位置：段序号、字符偏移、来源故事、节序号、位置标签；原文摘录；实际值；说明
    assert (row.paragraph_index, row.char_start, row.char_end) == (3, 0, 4)
    assert (row.story, row.section_index, row.location_label) == ("main", 0, "第 3 段")
    assert row.excerpt == "本项目的工期十二个月。" and row.detail == "要求宋体；本段有 4 个字不是：黑体 4 字"
    assert row.actual_value == [{"font": "黑体", "chars": 4, "spans": [[0, 4]]}] and row.actual_display == "黑体 4 字"
    assert [row.paragraph_index for row in violation_rows] == [3, 5]
    # 通过的那一项没有违规记录
    assert {row.item_result_id for row in violation_rows} == {first.id}
    assert len({row.id for row in item_rows} | {row.id for row in violation_rows}) == 5


def test_display_strings_are_clipped_to_their_column_widths():
    long_violation = violation(
        7,
        location_label="段" * (LOCATION_MAX_CHARS + 30),
        excerpt="文" * (EXCERPT_MAX_CHARS + 400),
        actual_display="字" * (DISPLAY_MAX_CHARS + 10),
        detail="说" * (DETAIL_MAX_CHARS + 10),
    )
    outcome = finalize(
        CheckResult(violations=(long_violation,), notes=("注" * 3000,), actual_summary="概" * 1500)
    )
    item_rows, violation_rows = build_rows("task-1", [EvaluatedItem(sx.item("body", "font_names", ["宋体"]), outcome)])

    row = violation_rows[0]
    assert len(row.location_label) == LOCATION_MAX_CHARS and len(row.excerpt) == EXCERPT_MAX_CHARS
    assert len(row.actual_display) == DISPLAY_MAX_CHARS and len(row.detail) == DETAIL_MAX_CHARS
    assert len(item_rows[0].coverage_note) == 2000 and len(item_rows[0].actual_summary) == 1000


def test_not_supported_rows_explain_themselves_and_carry_no_violations():
    item_rows, violation_rows = build_rows("task-1", evaluated())

    third = item_rows[2]
    assert third.status == NOT_SUPPORTED and third.violation_count == 0 and third.truncated is False
    assert third.coverage_note == "检查引擎尚未实现" and third.actual_summary is None
    assert all(row.item_result_id != third.id for row in violation_rows)


# ---------------------------------------------------------------------------
# persist_outcomes：内存 SQLite 上跑真 SQL
# ---------------------------------------------------------------------------


@pytest.fixture
def store():
    """内存库 + 一个运行中的 web 任务。产出 (会话壳, 任务, 同步会话)。"""
    engine = db.memory_engine()
    with Session(engine) as session:
        task = BlindCheckTask(id="task-1", user_id="user-1", requirement_text="", channel="web", status="running")
        session.add(task)
        session.commit()
        session.refresh(task)
        yield db.AsyncSessionShim(session), task, session
    engine.dispose()


def _rows(session, model):
    return session.execute(select(model).order_by(model.id)).scalars().all()


async def test_persist_writes_everything_in_one_transaction_and_completes_the_task(store):
    shim, task, session = store

    assert await persist_outcomes(shim, task, evaluated()) is True

    assert task.status == "completed" and task.completed_at is not None
    assert task.summary == {
        "total_violations": 2,
        "by_level": {"fatal": 2, "normal": 0, "info": 0},
        "by_status": {"passed": 1, "failed": 1, "needs_confirmation": 0, "not_supported": 1, "not_applicable": 0, "skipped": 0},
    }
    items = session.execute(select(BlindCheckItemResult).order_by(BlindCheckItemResult.sort_order)).scalars().all()
    violations = _rows(session, BlindCheckViolation)
    assert [row.sort_order for row in items] == [1, 2, 3]
    assert len(violations) == 2
    # 违规记录挂在各自的逐项结果上，JSON 原样往返
    assert {row.item_result_id for row in violations} == {items[0].id}
    assert violations[0].actual_value == [{"font": "黑体", "chars": 4, "spans": [[0, 4]]}]
    assert items[1].expected_value == 2.5 and items[1].status == PASSED


async def test_persist_is_replay_safe(store):
    """同一个任务再写一遍（重放）：旧行清掉重写，不留重复。"""
    shim, task, session = store
    assert await persist_outcomes(shim, task, evaluated()) is True
    first_ids = {row.id for row in _rows(session, BlindCheckViolation)}

    task.status = "running"
    session.commit()
    assert await persist_outcomes(shim, task, evaluated()) is True

    assert len(_rows(session, BlindCheckItemResult)) == 3 and len(_rows(session, BlindCheckViolation)) == 2
    assert not first_ids & {row.id for row in _rows(session, BlindCheckViolation)}


async def test_persist_writes_nothing_once_the_task_is_no_longer_running(store):
    """执行期间接口把任务取消了：落库前在行锁上重读，状态不是 running 就什么都不写。"""
    shim, task, session = store
    # 接口先落库（另一个会话）：用户取消
    session.execute(
        BlindCheckTask.__table__.update().where(BlindCheckTask.id == "task-1").values(status="cancelled")
    )
    session.commit()

    assert await persist_outcomes(shim, task, evaluated()) is False

    session.expire_all()
    assert session.get(BlindCheckTask, "task-1").status == "cancelled"
    assert _rows(session, BlindCheckItemResult) == [] and _rows(session, BlindCheckViolation) == []
    assert session.get(BlindCheckTask, "task-1").summary is None


async def test_storage_cap_keeps_the_true_count_and_flags_truncation(store):
    """一个检查项的违规超过存储上限：只存上限那么多条，violation_count 仍是真实总数，truncated 为真、覆盖说明写明。"""
    shim, task, session = store
    many = finalize(
        CheckResult(
            violations=tuple(violation(index) for index in range(1, MAX_VIOLATIONS_PER_ITEM + 101)),
            actual_summary="宋体 99%（2400字） / 黑体 1%（2404字）",
        )
    )
    assert many.truncated is True and many.violation_count == MAX_VIOLATIONS_PER_ITEM + 100
    assert len(many.violations) == MAX_VIOLATIONS_PER_ITEM
    assert many.coverage_note == "违规记录只列前 %d 条，共 %d 处" % (MAX_VIOLATIONS_PER_ITEM, MAX_VIOLATIONS_PER_ITEM + 100)
    assert many.violations[-1].paragraph_index == MAX_VIOLATIONS_PER_ITEM

    assert await persist_outcomes(shim, task, [EvaluatedItem(sx.item("body", "font_names", ["宋体"]), many)]) is True

    stored = _rows(session, BlindCheckViolation)
    row = session.get(BlindCheckItemResult, _rows(session, BlindCheckItemResult)[0].id)
    assert len(stored) == MAX_VIOLATIONS_PER_ITEM
    assert row.violation_count == MAX_VIOLATIONS_PER_ITEM + 100 and row.truncated is True
    # 计数按真实总数
    assert task.summary["total_violations"] == MAX_VIOLATIONS_PER_ITEM + 100


# ---------------------------------------------------------------------------
# 迁移 056 与模型一致：两张表各按「迁移 SQL」与「模型」在内存库里建一次，比对结构
# ---------------------------------------------------------------------------

_AUDIT_COLUMNS = ("created_at", "updated_at")


def _columns(schema: dict) -> list[tuple]:
    """列（名字、类型、非空、主键）。``id`` 的类型按「定长与否不限」比：模型的主键是 ``Mapped[str]`` 推出来的
    不定长 ``VARCHAR``（Base 的通用写法），迁移按本仓惯例写 ``VARCHAR(36)``（同 055）——在 PG 上等价。"""
    rows = []
    for name, kind, not_null, primary in (column[:4] for column in schema["columns"]):
        if name == "id" and kind == "VARCHAR":
            kind = "VARCHAR(36)"
        rows.append((name, kind, not_null, primary))
    return sorted(rows)


def _defaults(schema: dict) -> dict[str, str]:
    """业务列的默认值（审计列不算）。"""
    return {column[0]: column[4] for column in schema["columns"] if column[0] not in _AUDIT_COLUMNS}


@pytest.mark.parametrize("table", db.RESULT_TABLES)
def test_migration_056_builds_the_same_tables_as_the_models(table):
    from_model_engine = db.memory_engine((BlindCheckItemResult.__table__, BlindCheckViolation.__table__))
    from_migration_engine = db.migration_engine()
    try:
        from_model = db.table_schema(from_model_engine, table)
        from_migration = db.table_schema(from_migration_engine, table)
    finally:
        from_model_engine.dispose()
        from_migration_engine.dispose()

        # 列：名字、类型、非空、主键逐一相同（列的先后次序不重要：查询都按名字，不按位置）
        assert _columns(from_model) == _columns(from_migration)
        # 默认值：业务列两边一致。审计列例外——模型靠 Python 侧默认值（Base 注入），迁移写的是 DEFAULT now()
        assert _defaults(from_model) == _defaults(from_migration)
        assert from_model["indexes"] == from_migration["indexes"]
        assert from_model["foreign_keys"] == from_migration["foreign_keys"]

    names = {column[0] for column in from_model["columns"]}
    # 双审计列与各自的业务列都在
    assert {"created_at", "updated_at"} <= names
    if table == "blind_check_item_results":
        assert {"task_id", "group_key", "item_key", "status", "violation_count", "truncated", "expected_value"} <= names
    else:
        assert {"item_result_id", "paragraph_index", "char_start", "char_end", "story", "section_index", "excerpt",
                "actual_value", "level"} <= names
    # 级联删除：删任务级联到两张表
    task_foreign_keys = {foreign_key[0]: (foreign_key[1], foreign_key[3]) for foreign_key in from_migration["foreign_keys"]}
    assert task_foreign_keys["task_id"] == ("blind_check_tasks", "CASCADE")


def test_migration_056_can_be_applied_twice():
    """幂等：全部 IF NOT EXISTS，重复执行不报错、结构不变。"""
    engine = db.migration_engine()
    try:
        before = [db.table_schema(engine, table) for table in db.RESULT_TABLES]
        statements = db.migration_statements(db.MIGRATION_056.read_text(encoding="utf-8"))
        assert statements and all(
            statement.upper().startswith(("CREATE TABLE IF NOT EXISTS", "CREATE INDEX IF NOT EXISTS"))
            for statement in statements
        )
        with engine.begin() as connection:
            for statement in statements:
                connection.exec_driver_sql(statement)
        assert [db.table_schema(engine, table) for table in db.RESULT_TABLES] == before
    finally:
        engine.dispose()
