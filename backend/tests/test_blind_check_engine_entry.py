"""检查引擎的异步入口（services/blind_check_engine/runner.py::run_scheme_check）与同步版 evaluate_document。

Celery 任务调的就是 ``run_scheme_check``：读待检文档 → 归类 → 逐项判（发进度、看取消）→ 一个事务落库。
这里在内存 SQLite 上跑真 SQL（``tests/blind_check_engine_db.py``；待检文档表不建，只回答 ``file_path``），
文档是构造样本落盘的 docx。不连预发布 PG、不联网、不起 Celery。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models import BlindCheckItemResult, BlindCheckTask, BlindCheckViolation
from backend.schemas.blind_check_scheme import CheckItem, CheckItemSource, SchemeSnapshot
from backend.services.blind_check_catalog import GROUP_LABELS
from backend.services.blind_check_engine.runner import (
    SchemeCheckCancelled,
    SchemeCheckError,
    evaluate_document,
    run_scheme_check,
    snapshot_of,
    summarize,
    task_document_path,
)
from backend.services.blind_check_engine.types import FAILED, NOT_SUPPORTED, PASSED, SKIPPED
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_db as db
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

TASK_ID = "task-1"
DOCUMENT_ID = "0195a5b6-5f0a-7e6e-9c4a-2f1f6f0f8a11"
# 一份正文：标题 1 + 两个正文段（第二段是五号）+ 标题 2 收尾，共 4 段
SAMPLE_BODY = sx.structured_body(fx.text_p(sx.LONG), fx.text_run_p(sx.LONG, sx.SIZE_21))


def check_item(group_key: str, item_key: str, label: str, value, display: str = "", **overrides) -> CheckItem:
    """一条检查项（与发起接口落进方案快照的同构）。"""
    values = dict(
        group_key=group_key, item_key=item_key, group_label=GROUP_LABELS[group_key], label=label,
        raw="示例要求", value=value, display=display or str(value), level="fatal", level_source="official", enabled=True,
        source=CheckItemSource(kind="official", scheme_id="smoke-1", quote="示例要求", where="第 1 页"),
    )
    values.update(overrides)
    return CheckItem(**values)


THREE_ITEMS = [
    check_item("body", "font_names", "正文字体", ["宋体"], "宋体"),
    check_item("body", "size_half_points", "正文字号", 28, "四号（14磅）"),
    check_item("pagesetup", "no_header_footer", "不允许插入页眉页脚", True, "是"),
]


class _Result:
    def __init__(self, value) -> None:
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class EntryDb(db.AsyncSessionShim):
    """内存 SQLite 的会话壳；待检文档那一查询由 ``document_row`` 回答。"""

    document_row = None

    async def execute(self, statement):
        if "from documents" in str(statement).lower():
            return _Result(self.document_row)
        return await super().execute(statement)


@pytest.fixture
def store():
    engine = db.memory_engine()
    with Session(engine) as session:
        yield EntryDb(session)
    engine.dispose()


def seed(store, tmp_path, items=THREE_ITEMS, *, builder=None, status="running", **task_overrides) -> BlindCheckTask:
    path = (builder or sx.sample(SAMPLE_BODY)).save(tmp_path / "bid.docx")
    snapshot = SchemeSnapshot(name="示例方案", source_kind="official", items=items)
    values = dict(
        id=TASK_ID, user_id="user-1", requirement_text="", channel="web", status=status, document_id=DOCUMENT_ID,
        scheme_snapshot=snapshot.model_dump(mode="json"),
    )
    values.update(task_overrides)
    # 同一个测试里重复播种：先用核心语句清掉上一次的任务行（不走 ORM 级联，免得牵出别的表）
    store.session.rollback()
    store.session.execute(BlindCheckTask.__table__.delete())
    store.session.expire_all()
    task = BlindCheckTask(**values)
    store.session.add(task)
    store.session.commit()
    store.session.refresh(task)
    store.document_row = SimpleNamespace(file_path=str(path))
    return task


def item_rows(store):
    return store.session.execute(
        select(BlindCheckItemResult).order_by(BlindCheckItemResult.sort_order)
    ).scalars().all()


def violation_rows(store):
    return store.session.execute(select(BlindCheckViolation)).scalars().all()


def checked(index: int, item: CheckItem, status: str, count: int) -> tuple:
    return (
        "status",
        {
            "status": "running", "phase": "item_checked", "checked_count": index, "total": 3,
            "group_key": item.group_key, "item_key": item.item_key,
            "label": "%s·%s" % (item.group_label, item.label), "item_status": status, "violation_count": count,
        },
    )


# ---------------------------------------------------------------------------
# 正常跑完：事件序列、落库、返回值
# ---------------------------------------------------------------------------


async def test_run_emits_progress_for_every_item_then_persists_the_results(store, tmp_path):
    task = seed(store, tmp_path)
    events: list[tuple[str, dict]] = []

    result = await run_scheme_check(task, store, publish=lambda event_type, data: events.append((event_type, data)))

    assert result["status"] == "completed" and result["violation_count"] == 1
    assert result["summary"] == {
        "total_violations": 1,
        "by_level": {"fatal": 1, "normal": 0, "info": 0},
        "by_status": {"passed": 2, "failed": 1, "needs_confirmation": 0, "not_supported": 0, "not_applicable": 0, "skipped": 0},
    }
    assert isinstance(result["elapsed_seconds"], float) and result["elapsed_seconds"] >= 0
    # 进度事件：事件名沿用旧流程的 status，phase 区分阶段；每判完一项发一条
    assert events == [
        ("status", {"status": "running", "phase": "engine_started"}),
        ("status", {"status": "running", "phase": "document_loaded", "paragraph_count": 4, "section_count": 1}),
        ("status", {"status": "running", "phase": "classified", "body_paragraphs": 2, "heading_paragraphs": 2}),
        checked(1, THREE_ITEMS[0], PASSED, 0),
        checked(2, THREE_ITEMS[1], FAILED, 1),
        checked(3, THREE_ITEMS[2], PASSED, 0),
    ]
    # 落库：任务完成、逐项结果按方案顺序、违规记录挂在对应项上
    assert task.status == "completed" and task.summary == result["summary"]
    rows = item_rows(store)
    assert [(row.group_key, row.item_key, row.status, row.violation_count) for row in rows] == [
        ("body", "font_names", PASSED, 0),
        ("body", "size_half_points", FAILED, 1),
        ("pagesetup", "no_header_footer", PASSED, 0),
    ]
    assert (rows[0].label, rows[0].group_label, rows[0].level, rows[0].raw) == ("正文字体", "正文", "fatal", "示例要求")
    violations = violation_rows(store)
    assert len(violations) == 1 and violations[0].item_result_id == rows[1].id
    assert violations[0].paragraph_index == 3 and violations[0].actual_display == "五号（10.5磅） %d 字" % len(sx.LONG)


async def test_items_keep_the_snapshot_order_and_every_status_lands_in_the_database(store, tmp_path):
    items = [
        check_item("pagesetup", "margin_top_cm", "页上边距", 2.5, "2.5厘米", level="normal", level_source="default"),
        check_item("heading", "size_half_points", "标题通用字号", 32, "三号（16磅）"),
        check_item("body", "align", "正文对齐方式", "justify", "两端对齐"),  # 目录里有、引擎没登记
        check_item("paragraph", "line_spacing", "行距", {"rule": "single"}, "单倍行距", enabled=False),
    ]
    task = seed(store, tmp_path, items)

    result = await run_scheme_check(task, store)

    rows = item_rows(store)
    # 标题字号：一级标题是三号、收尾的二级标题是四号 → 不合规 1 处；行距那项被停用，不检查
    assert [(row.item_key, row.status, row.violation_count, row.enabled, row.truncated) for row in rows] == [
        ("margin_top_cm", PASSED, 0, True, False),
        ("size_half_points", FAILED, 1, True, False),
        ("align", NOT_SUPPORTED, 0, True, False),
        ("line_spacing", SKIPPED, 0, False, False),
    ]
    assert result["summary"] == {
        "total_violations": 1,
        "by_level": {"fatal": 1, "normal": 0, "info": 0},
        "by_status": {"passed": 1, "failed": 1, "needs_confirmation": 0, "not_supported": 1, "not_applicable": 0, "skipped": 1},
    }
    assert task.summary == result["summary"] and task.status == "completed"
    assert rows[1].level == "fatal" and rows[0].level == "normal" and rows[0].level_source == "default"


# ---------------------------------------------------------------------------
# 取消：不落任何结果（落库与通知由调用方走现有的取消路径）
# ---------------------------------------------------------------------------


async def test_cancelled_before_the_run_raises_and_writes_nothing(store, tmp_path):
    task = seed(store, tmp_path)
    events: list = []
    cancel = asyncio.Event()
    cancel.set()

    with pytest.raises(SchemeCheckCancelled):
        await run_scheme_check(task, store, cancel_event=cancel, publish=lambda event_type, data: events.append((event_type, data)))

    assert events == [] and item_rows(store) == [] and violation_rows(store) == []
    # 引擎不动任务状态：取消的落库是调用方（Celery 分支）的事
    store.session.refresh(task)
    assert task.status == "running"


async def test_cancel_signal_between_items_stops_at_the_next_item(store, tmp_path):
    task = seed(store, tmp_path)
    seen: list = []
    cancel = asyncio.Event()

    def publish(event_type, data):
        seen.append(data.get("phase"))
        if data.get("phase") == "item_checked":
            cancel.set()

    with pytest.raises(SchemeCheckCancelled):
        await run_scheme_check(task, store, cancel_event=cancel, publish=publish)

    # 判完第一项收到取消：第二项不再判，什么都没写
    assert seen == ["engine_started", "document_loaded", "classified", "item_checked"]
    assert item_rows(store) == [] and violation_rows(store) == []
    store.session.refresh(task)
    assert task.status == "running"


async def test_task_cancelled_by_the_api_during_the_run_returns_cancelled(store, tmp_path):
    """执行期间接口先把任务落成 cancelled：落库前在行锁上重读，发现不在运行就返回 cancelled、不写结果。"""
    task = seed(store, tmp_path)

    def publish(_event_type, data):
        if data.get("phase") == "document_loaded":
            store.session.execute(
                BlindCheckTask.__table__.update().where(BlindCheckTask.id == TASK_ID).values(status="cancelled")
            )
            store.session.commit()

    result = await run_scheme_check(task, store, publish=publish)

    assert result == {"status": "cancelled"}
    assert item_rows(store) == [] and violation_rows(store) == []
    store.session.expire_all()
    assert store.session.get(BlindCheckTask, TASK_ID).status == "cancelled"


# ---------------------------------------------------------------------------
# 跑不起来：给用户看的可读错误（任务不动，调用方落 failed）
# ---------------------------------------------------------------------------


async def test_task_without_a_linked_document_is_a_readable_error(store, tmp_path):
    task = seed(store, tmp_path, document_id=None)

    with pytest.raises(SchemeCheckError) as excinfo:
        await run_scheme_check(task, store)

    assert excinfo.value.message == "任务没有关联待检文档，本次检查未执行；请重新上传后再发起检查"
    assert item_rows(store) == [] and task.status == "running"


@pytest.mark.parametrize("row_exists", [True, False], ids=["file-gone", "document-row-gone"])
async def test_document_that_is_no_longer_there_is_a_readable_error(store, tmp_path, row_exists):
    task = seed(store, tmp_path)
    if row_exists:
        store.document_row.file_path = str(tmp_path / "gone.docx")
    else:
        store.document_row = None

    with pytest.raises(SchemeCheckError) as excinfo:
        await run_scheme_check(task, store)

    assert excinfo.value.message == "待检文档文件已不存在，本次检查未执行；请重新上传后再发起检查"


@pytest.mark.parametrize("content", [b"PK\x03\x04content", b"not a zip at all"], ids=["truncated-zip", "not-a-zip"])
async def test_document_that_cannot_be_opened_is_a_readable_error(store, tmp_path, content):
    task = seed(store, tmp_path)
    (tmp_path / "bid.docx").write_bytes(content)
    events: list = []

    with pytest.raises(SchemeCheckError) as excinfo:
        await run_scheme_check(task, store, publish=lambda event_type, data: events.append((event_type, data)))

    assert excinfo.value.message and task.status == "running" and item_rows(store) == []
    # 进度只发到「开始读文档」
    assert [data.get("phase") for _event_type, data in events] == ["engine_started"]


@pytest.mark.parametrize("broken", [None, {"name": "示例方案"}, {"name": "示例方案", "source_kind": "official", "items": []}], ids=["none", "no-items", "empty-items"])
async def test_task_with_an_unreadable_snapshot_is_a_readable_error(store, tmp_path, broken):
    task = seed(store, tmp_path, scheme_snapshot=broken)

    with pytest.raises(SchemeCheckError) as excinfo:
        await run_scheme_check(task, store)

    assert "检查方案快照" in excinfo.value.message and excinfo.value.message.endswith("请重新发起检查")
    assert snapshot_of(seed(store, tmp_path)).name == "示例方案"


async def test_task_document_path_resolves_the_file_and_gives_the_connection_back(store, tmp_path):
    task = seed(store, tmp_path)

    path = await task_document_path(store, task)

    assert path == str(tmp_path / "bid.docx") and Path(path).is_file()


# ---------------------------------------------------------------------------
# 同步版 evaluate_document：冒烟脚本与单测用
# ---------------------------------------------------------------------------


def test_evaluate_document_reports_progress_after_each_item(tmp_path):
    document, results = sx.load(sx.sample(SAMPLE_BODY), tmp_path)
    items = [
        check_item("body", "font_names", "正文字体", ["宋体"], "宋体"),
        check_item("body", "size_half_points", "正文字号", 28, "四号（14磅）"),
        check_item("paragraph", "line_spacing", "行距", {"rule": "single"}, "单倍行距", enabled=False),
        check_item("body", "align", "正文对齐方式", "justify", "两端对齐"),
    ]
    progress: list = []

    evaluated = evaluate_document(document, items, on_progress=lambda index, total, one: progress.append((index, total, one.outcome.status)))

    assert [one.outcome.status for one in evaluated] == [PASSED, FAILED, SKIPPED, NOT_SUPPORTED]
    assert progress == [(1, 4, PASSED), (2, 4, FAILED), (3, 4, SKIPPED), (4, 4, NOT_SUPPORTED)]
    assert summarize(evaluated)["by_status"] == {
        "passed": 1, "failed": 1, "needs_confirmation": 0, "not_supported": 1, "not_applicable": 0, "skipped": 1,
    }


def test_evaluate_document_stops_when_the_cancel_event_is_set(tmp_path):
    document, _results = sx.load(sx.sample(SAMPLE_BODY), tmp_path)
    cancel = asyncio.Event()

    def on_progress(index, _total, _one):
        if index == 2:
            cancel.set()

    with pytest.raises(SchemeCheckCancelled):
        evaluate_document(document, THREE_ITEMS, cancel_event=cancel, on_progress=on_progress)
