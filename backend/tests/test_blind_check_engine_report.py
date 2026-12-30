"""方案化流程的报告（services/blind_check_engine/report.py 与两个接口）：

- ``build_report`` 等纯函数：按分组与检测项聚合数量；
- 三条查询在内存 SQLite 上跑真 SQL（窗口函数取每项前 N 条、按文档位置分页）；
- ``GET /blind-check/tasks/{id}/report`` 与 ``/violations``：状态码、字段、分页边界、truncated 标志、
  任务不存在 / 无权访问 / 还没跑完时的返回（FastAPI TestClient + 同一个内存库）。

不连预发布 PG、不联网。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from backend.api import deps
from backend.api.blind_check import router as blind_check_router
from backend.models import BlindCheckItemResult, BlindCheckTask, BlindCheckViolation
from backend.models.blind_check_task import CHANNEL_PLUGIN_LEGACY, CHANNEL_WEB
from backend.services.blind_check_engine import report as engine_report
from backend.services.blind_check_engine.persistence import build_rows
from backend.services.blind_check_engine.types import (
    FAILED,
    NEEDS_CONFIRMATION,
    NOT_SUPPORTED,
    PASSED,
    EvaluatedItem,
    ItemOutcome,
    Violation,
)
from backend.tests import blind_check_engine_db as db
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

TASK_ID = "task-1"
OTHER_USER_TASK_ID = "task-2"
USER_ID = "user-1"
GROUPS = ("pagesetup", "toc", "heading", "body", "paragraph", "figure", "content", "other")


def text_violation(index: int, value=21) -> Violation:
    return Violation(
        paragraph_index=index, char_start=0, char_end=2, story="main", section_index=0, location_label="第 %d 段" % index,
        excerpt="本项目的", actual_value=[{"half_points": value, "chars": 2, "spans": [[0, 2]]}],
        actual_display="五号（10.5磅） 2 字", detail="要求四号（14磅）；本段有 2 个字不是：五号（10.5磅） 2 字",
    )


def section_violation(index: int = 1) -> Violation:
    return Violation(
        story="main", section_index=index, location_label="第 %d 节" % (index + 1), excerpt="",
        actual_value={"cm": 2.54, "twips": 1440}, actual_display="2.54厘米", detail="要求上边距2.5厘米；第 2 节实际是2.54厘米",
    )


def evaluated(count: int = 12) -> list[EvaluatedItem]:
    """四个检查项：正文字号不通过（count 处，按段序号）、页上边距不通过（1 处，节级）、标题字体需人工确认、目录暂不支持。"""
    return [
        EvaluatedItem(
            sx.item("body", "size_half_points", 28, label="正文字号"),
            ItemOutcome(status=FAILED, violation_count=count, violations=tuple(text_violation(n) for n in range(1, count + 1)),
                        actual_summary="五号（10.5磅） 100%"),
        ),
        EvaluatedItem(
            sx.item("pagesetup", "margin_top_cm", 2.5, label="页上边距", level="normal", level_source="default"),
            ItemOutcome(status=FAILED, violation_count=1, violations=(section_violation(),), actual_summary="2.54厘米 100%（1节）"),
        ),
        EvaluatedItem(
            sx.item("heading", "font_names", ["黑体"], label="标题通用字体"),
            ItemOutcome(status=NEEDS_CONFIRMATION, coverage_note="全文没有用标题样式或大纲级别标记的段落"),
        ),
        EvaluatedItem(
            sx.item("toc", "has_toc", True, label="目录", level="info", enabled=False),
            ItemOutcome(status=NOT_SUPPORTED, coverage_note="检查引擎尚未实现「目录·目录」，未检查"),
        ),
    ]


def seed(session: Session, task_id: str = TASK_ID, *, status: str = "completed", channel: str = CHANNEL_WEB,
         user_id: str = USER_ID, rows=None) -> None:
    """一个任务 + 它的逐项结果与违规记录（默认 12 / 1 / 0 / 0）。"""
    session.execute(BlindCheckTask.__table__.delete())
    session.execute(BlindCheckItemResult.__table__.delete())
    session.execute(BlindCheckViolation.__table__.delete())
    task = BlindCheckTask(
        id=task_id, user_id=user_id, requirement_text="", channel=channel, status=status, summary={"total_violations": 13}
    )
    session.add(task)
    session.flush()
    if rows is None:
        item_rows, violation_rows = build_rows(task_id, evaluated())
        session.add_all(item_rows)
        session.flush()
        session.add_all(violation_rows)
    else:
        session.add_all(rows)
    session.commit()
    session.expire_all()


# ---------------------------------------------------------------------------
# build_report：纯函数
# ---------------------------------------------------------------------------


def test_build_report_aggregates_per_group_and_per_item():
    item_rows, violation_rows = build_rows(TASK_ID, evaluated())
    top = engine_report.group_violations(violation_rows[:5])

    payload = engine_report.build_report(TASK_ID, "completed", item_rows, violation_rows[:5])

    assert payload["task_id"] == TASK_ID and payload["status"] == "completed"
    assert payload["summary"] == {
        "total_violations": 13,
        "by_level": {"fatal": 12, "normal": 1, "info": 0},
        "by_status": {"passed": 0, "failed": 2, "needs_confirmation": 1, "not_supported": 1, "not_applicable": 0, "skipped": 0},
    }
    # 8 个分组都给、按目录顺序；没有检查项的分组是空壳
    assert [group["group_key"] for group in payload["groups"]] == list(GROUPS)
    empty = next(group for group in payload["groups"] if group["group_key"] == "figure")
    assert empty == {
        "group_key": "figure", "group_label": "图表", "item_count": 0, "violation_count": 0,
        "by_status": {status: 0 for status in empty["by_status"]}, "items": [],
    }
    body = next(group for group in payload["groups"] if group["group_key"] == "body")
    assert body["group_label"] == "正文" and body["item_count"] == 1 and body["violation_count"] == 12
    assert body["by_status"]["failed"] == 1
    assert [entry["item"].item_key for entry in body["items"]] == ["size_half_points"]
    # 每项带出的违规记录按所属逐项结果归堆
    expected = [[row for row in violation_rows[:5] if row.item_key == "size_half_points"]]
    assert [entry["violations"] for entry in body["items"]] == expected
    assert set(top) == {item_rows[0].id}


def test_build_report_puts_groups_outside_the_catalog_last_and_keeps_their_label():
    item_rows, _violation_rows = build_rows(TASK_ID, [EvaluatedItem(
        sx.item("custom", "thing", True, label="自定义项", group_label="自定义分组"), ItemOutcome(status=PASSED)
    )])

    payload = engine_report.build_report(TASK_ID, "completed", item_rows, [])

    keys = [group["group_key"] for group in payload["groups"]]
    assert keys == list(GROUPS) + ["custom"]
    assert payload["groups"][-1]["group_label"] == "自定义分组" and payload["groups"][-1]["item_count"] == 1
    assert payload["summary"]["by_status"]["passed"] == 1


# ---------------------------------------------------------------------------
# 三条查询：内存 SQLite 上跑真 SQL
# ---------------------------------------------------------------------------


@pytest.fixture
def store():
    engine = db.memory_engine()
    with Session(engine) as session:
        seed(session)
        yield session
    engine.dispose()


class TestReportQueries:
    def test_report_query_keeps_the_snapshot_order_and_the_first_n_of_each_item(self, store):
        rows = store.execute(engine_report.report_violations_query(TASK_ID, 3)).scalars().all()

        # 先按检查项在方案里的顺序，项内按文档位置；页上边距只有 1 条节级记录（没有段序号）
        assert [(row.item_key, row.paragraph_index) for row in rows] == [
            ("size_half_points", 1), ("size_half_points", 2), ("size_half_points", 3), ("margin_top_cm", None),
        ]

    def test_report_query_with_a_large_limit_returns_every_stored_row(self, store):
        rows = store.execute(engine_report.report_violations_query(TASK_ID, 500)).scalars().all()

        assert len(rows) == 13

    def test_records_without_a_paragraph_position_sort_last_inside_their_item(self, store):
        item = store.execute(engine_report.item_results_query(TASK_ID)).scalars().first()
        store.add_all([
            BlindCheckViolation(
                id="odd-%d" % n, task_id=TASK_ID, item_result_id=item.id, group_key="body", item_key="size_half_points",
                level="fatal", story="header-1", actual_display="x",
            )
            for n in (2, 1)
        ])
        store.commit()

        rows = [row for row in store.execute(engine_report.report_violations_query(TASK_ID, 50)).scalars().all()
                if row.item_key == "size_half_points"]

        assert [row.paragraph_index for row in rows] == list(range(1, 13)) + [None, None]
        assert [row.id for row in rows[-2:]] == ["odd-1", "odd-2"]  # 位置相同的按 id 兜底：分页稳定

    def test_items_query_orders_by_sort_order(self, store):
        rows = store.execute(engine_report.item_results_query(TASK_ID)).scalars().all()

        assert [(row.sort_order, row.item_key) for row in rows] == [
            (1, "size_half_points"), (2, "margin_top_cm"), (3, "font_names"), (4, "has_toc"),
        ]

    def test_page_query_filters_by_item_and_pages_by_position(self, store):
        total = store.execute(engine_report.violations_count_query(TASK_ID, item_key="size_half_points")).scalar_one()
        pages = [
            store.execute(engine_report.violations_page_query(TASK_ID, item_key="size_half_points", offset=offset, limit=5)).scalars().all()
            for offset in (0, 5, 10)
        ]

        assert total == 12
        assert [[row.paragraph_index for row in page] for page in pages] == [[1, 2, 3, 4, 5], [6, 7, 8, 9, 10], [11, 12]]

    def test_filters_by_group_item_and_level_combine(self, store):
        def total(**filters):
            return store.execute(engine_report.violations_count_query(TASK_ID, **filters)).scalar_one()

        rows = store.execute(engine_report.violations_page_query(TASK_ID, level="normal")).scalars().all()

        assert total(group_key="pagesetup") == 1 and total(level="normal") == 1 and total(group_key="body", level="normal") == 0
        assert total(group_key="heading") == 0
        assert total(group_key="body", item_key="margin_top_cm") == 0  # 分组与检测项要同时对上
        assert total() == 13
        assert [row.item_key for row in rows] == ["margin_top_cm"]


# ---------------------------------------------------------------------------
# 接口：TestClient + 同一个内存库（SQL 真跑）
# ---------------------------------------------------------------------------

ITEM_FIELDS = {
    "id", "task_id", "group_key", "item_key", "group_label", "label", "raw", "expected_value", "expected_display",
    "level", "level_source", "enabled", "status", "violation_count", "actual_summary", "coverage_note", "truncated",
    "sort_order", "violations",
}
VIOLATION_FIELDS = {
    "id", "item_result_id", "group_key", "item_key", "level", "paragraph_index", "char_start", "char_end", "story",
    "section_index", "location_label", "excerpt", "actual_value", "actual_display", "detail",
}
REPORT = "/api/blind-check/tasks/%s/report" % TASK_ID
VIOLATIONS = "/api/blind-check/tasks/%s/violations" % TASK_ID


def client(session, *, user_id: str = USER_ID) -> TestClient:
    app = FastAPI()
    app.include_router(blind_check_router, prefix="/api")
    shim = db.AsyncSessionShim(session)
    app.dependency_overrides[deps.get_db_session] = lambda: shim
    app.dependency_overrides[deps.get_current_active_user] = lambda: SimpleNamespace(id=user_id)
    return TestClient(app)


class TestReportEndpoint:
    def test_report_groups_items_and_attaches_the_first_ten_violations_of_each(self, store):
        response = client(store).get(REPORT)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["task_id"] == TASK_ID and body["status"] == "completed"
        assert body["summary"] == {
            "total_violations": 13,
            "by_level": {"fatal": 12, "normal": 1, "info": 0},
            "by_status": {"passed": 0, "failed": 2, "needs_confirmation": 1, "not_supported": 1, "not_applicable": 0, "skipped": 0},
        }
        groups = {group["group_key"]: group for group in body["groups"]}
        assert list(groups) == list(GROUPS)  # 8 个分组、目录顺序
        assert groups["figure"]["items"] == [] and groups["figure"]["item_count"] == 0

        size = groups["body"]["items"][0]
        assert set(size) == ITEM_FIELDS
        assert (size["group_label"], size["label"], size["group_key"], size["item_key"]) == ("正文", "正文字号", "body", "size_half_points")
        assert size["expected_value"] == 28 and size["expected_display"] == "28" and size["raw"] == "示例要求"
        assert (size["level"], size["level_source"], size["enabled"], size["sort_order"]) == ("fatal", "official", True, 1)
        assert size["status"] == "failed" and size["violation_count"] == 12 and size["truncated"] is False
        assert size["actual_summary"] == "五号（10.5磅） 100%" and size["coverage_note"] is None
        assert len(size["violations"]) == 10  # 默认前 10 条；其余用 /violations 分页取
        violation = size["violations"][0]
        assert set(violation) == VIOLATION_FIELDS
        assert (violation["paragraph_index"], violation["char_start"], violation["char_end"]) == (1, 0, 2)
        assert (violation["story"], violation["section_index"], violation["location_label"]) == ("main", 0, "第 1 段")
        assert violation["excerpt"] == "本项目的" and violation["level"] == "fatal" and violation["item_result_id"] == size["id"]
        assert violation["actual_value"] == [{"half_points": 21, "chars": 2, "spans": [[0, 2]]}]
        assert violation["actual_display"] == "五号（10.5磅） 2 字"
        assert violation["detail"] == "要求四号（14磅）；本段有 2 个字不是：五号（10.5磅） 2 字"

        margin = groups["pagesetup"]["items"][0]
        assert margin["status"] == "failed" and len(margin["violations"]) == 1
        assert margin["violations"][0]["paragraph_index"] is None and margin["violations"][0]["section_index"] == 1
        assert margin["violations"][0]["location_label"] == "第 2 节" and margin["violations"][0]["level"] == "normal"
        heading = groups["heading"]["items"][0]
        assert heading["status"] == "needs_confirmation" and heading["violations"] == [] and heading["violation_count"] == 0
        assert heading["coverage_note"] == "全文没有用标题样式或大纲级别标记的段落"
        assert groups["toc"]["items"][0]["status"] == "not_supported" and groups["toc"]["items"][0]["enabled"] is False

    @pytest.mark.parametrize("limit,expected", [(1, 1), (3, 3), (10, 10), (100, 12)])
    def test_limit_decides_how_many_violations_each_item_carries(self, store, limit, expected):
        response = client(store).get(REPORT, params={"limit": limit})

        assert response.status_code == 200, response.text
        size = next(group for group in response.json()["groups"] if group["group_key"] == "body")["items"][0]
        assert len(size["violations"]) == expected and size["violation_count"] == 12

    @pytest.mark.parametrize("query", ["limit=0", "limit=101", "limit=-1", "limit=abc"])
    def test_limit_out_of_range_is_rejected(self, store, query):
        response = client(store).get(REPORT + "?" + query)

        assert response.status_code == 422


class TestViolationsEndpoint:
    def test_default_page_lists_every_record_in_document_order(self, store):
        response = client(store).get(VIOLATIONS)

        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {"total", "offset", "limit", "items"}
        assert (body["total"], body["offset"], body["limit"]) == (13, 0, 50)
        # 先按检查项在方案里的顺序，项内按段序号；没有段序号的（节级）排在项内最后
        assert [(item["item_key"], item["paragraph_index"]) for item in body["items"]] == (
            [("size_half_points", n) for n in range(1, 13)] + [("margin_top_cm", None)]
        )
        assert set(body["items"][0]) == VIOLATION_FIELDS

    def test_filters_by_group_item_and_level(self, store):
        http = client(store)

        by_item = http.get(VIOLATIONS, params={"group_key": "body", "item_key": "size_half_points"}).json()
        by_level = http.get(VIOLATIONS, params={"level": "normal"}).json()
        empty = http.get(VIOLATIONS, params={"group_key": "heading"}).json()
        mismatch = http.get(VIOLATIONS, params={"group_key": "body", "item_key": "margin_top_cm"}).json()

        assert by_item["total"] == 12 and len(by_item["items"]) == 12
        assert by_level["total"] == 1 and [item["item_key"] for item in by_level["items"]] == ["margin_top_cm"]
        assert empty == {"total": 0, "offset": 0, "limit": 50, "items": []}
        assert mismatch["total"] == 0 and mismatch["items"] == []

    def test_pages_do_not_overlap_and_echo_offset_and_limit(self, store):
        http = client(store)
        pages = [
            http.get(VIOLATIONS, params={"item_key": "size_half_points", "offset": offset, "limit": 5}).json()
            for offset in (0, 5, 10)
        ]

        assert [page["offset"] for page in pages] == [0, 5, 10] and [page["limit"] for page in pages] == [5, 5, 5]
        assert [page["total"] for page in pages] == [12, 12, 12]
        seen = [item["id"] for page in pages for item in page["items"]]
        assert len(seen) == 12 and len(set(seen)) == 12  # 不重不漏
        assert [item["paragraph_index"] for item in pages[-1]["items"]] == [11, 12]

    def test_offsets_around_the_end(self, store):
        http = client(store)

        last_row = http.get(VIOLATIONS, params={"offset": 12, "limit": 50}).json()
        past = http.get(VIOLATIONS, params={"offset": 13, "limit": 50}).json()
        far = http.get(VIOLATIONS, params={"offset": 100, "limit": 20}).json()

        assert len(last_row["items"]) == 1 and last_row["items"][0]["item_key"] == "margin_top_cm"
        assert past["items"] == [] and far == {"total": 13, "offset": 100, "limit": 20, "items": []}

    @pytest.mark.parametrize("query", ["limit=0", "limit=501", "offset=-1", "level=bogus", "group_key=" + "x" * 41, "item_key=" + "y" * 81])
    def test_out_of_range_parameters_are_rejected(self, store, query):
        response = client(store).get(VIOLATIONS + "?" + query)

        assert response.status_code == 422

    def test_truncated_item_keeps_the_true_count_and_the_flag(self, store):
        """600 处违规只存了前 500 条：报告给真实总数与截断标志；分页接口翻的是存下来的那 500 条。"""
        outcome = ItemOutcome(
            status=FAILED, violation_count=600, truncated=True, violations=tuple(text_violation(n) for n in range(1, 501))
        )
        item_rows, violation_rows = build_rows(
            TASK_ID, [EvaluatedItem(sx.item("body", "size_half_points", 28, label="正文字号"), outcome)]
        )
        seed(store, rows=item_rows + violation_rows)
        http = client(store)

        size = next(group for group in http.get(REPORT).json()["groups"] if group["group_key"] == "body")["items"][0]
        assert size["violation_count"] == 600 and size["truncated"] is True and len(size["violations"]) == 10
        page = http.get(VIOLATIONS).json()
        assert page["total"] == 500 and len(page["items"]) == 50


class TestTaskState:
    def test_unknown_task_is_404_on_both_endpoints(self, store):
        http = client(store)

        for path in ("/api/blind-check/tasks/nope/report", "/api/blind-check/tasks/nope/violations"):
            response = http.get(path)
            assert response.status_code == 404 and response.json() == {"detail": "暗标检查任务不存在或无权访问"}

    def test_someone_elses_task_is_404(self, store):
        seed(store, OTHER_USER_TASK_ID, user_id="user-2")
        http = client(store)

        assert http.get(REPORT.replace(TASK_ID, OTHER_USER_TASK_ID)).status_code == 404
        assert http.get(VIOLATIONS.replace(TASK_ID, OTHER_USER_TASK_ID)).status_code == 404

    @pytest.mark.parametrize("status,channel", [
        ("running", CHANNEL_WEB), ("created", CHANNEL_WEB), ("completed", CHANNEL_PLUGIN_LEGACY),
    ], ids=["running", "not-started", "legacy-task"])
    def test_tasks_without_scheme_results_get_an_empty_report_not_an_error(self, store, status, channel):
        seed(store, status=status, channel=channel, rows=[])
        http = client(store)

        report = http.get(REPORT)
        violations = http.get(VIOLATIONS)

        assert report.status_code == 200, report.text
        body = report.json()
        assert body["status"] == status and body["task_id"] == TASK_ID
        assert [group["group_key"] for group in body["groups"]] == list(GROUPS)
        assert all(group["items"] == [] and group["item_count"] == 0 and group["violation_count"] == 0 for group in body["groups"])
        assert body["summary"] == {
            "total_violations": 0, "by_level": {"fatal": 0, "normal": 0, "info": 0},
            "by_status": {"passed": 0, "failed": 0, "needs_confirmation": 0, "not_supported": 0, "not_applicable": 0, "skipped": 0},
        }
        assert violations.status_code == 200
        assert violations.json() == {"total": 0, "offset": 0, "limit": 50, "items": []}