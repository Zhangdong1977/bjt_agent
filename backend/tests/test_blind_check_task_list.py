"""历史列表接口 ``GET /api/blind-check/tasks``（任务 21，doc/workspace/49 §4.4）。

纯单测：TestClient + 覆盖依赖的假会话 / 假用户（做法同 test_blind_check_scheme_start.py）。假会话只认这个接口
会发的三条语句——总数、一页任务、这一页的违规数聚合——并从编译后的 SQL 里读出筛选条件、翻页参数和参与聚合的
任务 id；接口发了别的语句即测试失败。不连库、不连 Redis、不碰 Celery。
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api import blind_check as blind_check_api
from backend.api import deps
from backend.services.blind_check_engine.types import summarize_counts

pytestmark = pytest.mark.unit

USER_ID = "user-1"
OTHER_USER_ID = "user-2"
T0 = "2026-12-17T10:00:00+08:00"


# ---------------------------------------------------------------------------
# 假件
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar_one(self):
        return self.value

    def scalars(self):
        return self

    def all(self):
        return list(self.value)


def _compile(statement) -> str:
    return " ".join(str(statement.compile(compile_kwargs={"literal_binds": True})).lower().split())


class _ListDb:
    """假会话：``all_tasks`` 里混着几个用户的任务。语句里带了 ``user_id = '…'`` 才按用户筛——没带就全部返回，
    这样接口漏了归属筛选时测试会红，而不是因为假数据只有一个人的而碰巧通过。"""

    def __init__(self, all_tasks, item_counts):
        # item_counts: {task_id: [(等级, 状态, violation_count), …]}；没有键 = 这个任务没有逐项结果
        self.all_tasks = all_tasks
        self.item_counts = item_counts
        self.statements: list[str] = []

    async def execute(self, statement):
        sql = _compile(statement)
        self.statements.append(sql)
        if "from blind_check_item_results" in sql:
            ids = re.findall(r"'([^']+)'", sql.split(" in (", 1)[1].split(")", 1)[0])
            rows = [(task_id, sum(count for _level, _status, count in self.item_counts[task_id])) for task_id in ids if task_id in self.item_counts]
            return _Result(rows)
        if "from blind_check_tasks" not in sql:
            raise AssertionError(f"列表接口不该发这条语句: {sql[:160]}")
        owner = re.search(r"blind_check_tasks\.user_id = '([^']+)'", sql)
        tasks = [task for task in self.all_tasks if owner is None or task.user_id == owner.group(1)]
        if "count(" in sql:
            return _Result(len(tasks))
        limit = int(re.search(r"limit (\d+)", sql).group(1))
        offset_match = re.search(r"offset (\d+)", sql)
        offset = int(offset_match.group(1)) if offset_match else 0
        return _Result(tasks[offset : offset + limit])


def _task(task_id, *, user_id=USER_ID, status="completed", channel="web", **overrides):
    values = {
        "id": task_id,
        "user_id": user_id,
        "document_name": f"{task_id}.docx",
        "created_at": T0,
        "started_at": None,
        "completed_at": None if status != "completed" else T0,
        "scheme_name": None if channel == "plugin_legacy" else f"方案-{task_id}",
        "channel": channel,
        "status": status,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _client(db, *, user_id: str = USER_ID) -> TestClient:
    app = FastAPI()
    app.include_router(blind_check_api.router, prefix="/api")
    app.dependency_overrides[deps.get_db_session] = lambda: db
    app.dependency_overrides[deps.get_current_active_user] = lambda: SimpleNamespace(id=user_id)
    return TestClient(app)


def _list(client, **params):
    return client.get("/api/blind-check/tasks", params=params)


@pytest.fixture
def five_tasks():
    """当前用户的 5 个任务，创建时间一个比一个晚（t5 最新）；另有别人的 2 个。"""
    mine = [
        _task(f"t{index}", created_at=f"2026-12-17T10:0{index}:00+08:00")
        for index in range(1, 6)
    ]
    theirs = [_task("o1", user_id=OTHER_USER_ID), _task("o2", user_id=OTHER_USER_ID)]
    return _ListDb(mine + theirs, {})


# ---------------------------------------------------------------------------
# 1. 一页任务 + 总数
# ---------------------------------------------------------------------------


def test_list_returns_the_newest_tasks_first_with_the_total(five_tasks):
    response = _list(_client(five_tasks), offset=0, limit=2)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 5 and body["offset"] == 0 and body["limit"] == 2
    # 假会话按传入的次序返回；接口的语句要求按创建时间倒序、同刻按 id 兜底
    assert [item["id"] for item in body["items"]] == ["t1", "t2"]
    page_sql = next(sql for sql in five_tasks.statements if "order by" in sql)
    assert "order by blind_check_tasks.created_at desc, blind_check_tasks.id desc" in page_sql


def test_list_item_has_exactly_the_documented_fields(five_tasks):
    item = _list(_client(five_tasks), limit=1).json()["items"][0]

    assert set(item) == {
        "id", "document_name", "created_at", "started_at", "completed_at",
        "scheme_name", "channel", "status", "violation_total", "has_annotated",
    }
    assert item["id"] == "t1" and item["document_name"] == "t1.docx"
    assert item["scheme_name"] == "方案-t1" and item["channel"] == "web" and item["status"] == "completed"
    assert item["created_at"].startswith("2026-12-17T10:01:00") and item["completed_at"].startswith("2026-12-17T10:00:00")
    assert item["started_at"] is None


# ---------------------------------------------------------------------------
# 2. 分页边界
# ---------------------------------------------------------------------------


def test_list_last_page_and_offset_past_the_end(five_tasks):
    client = _client(five_tasks)

    last = _list(client, offset=4, limit=2).json()
    assert [item["id"] for item in last["items"]] == ["t5"] and last["total"] == 5 and last["offset"] == 4

    # 越过末尾：没有任务，但总数照给，前端据此知道已经取完
    five_tasks.statements.clear()
    beyond = _list(client, offset=5, limit=2).json()
    assert beyond["items"] == [] and beyond["total"] == 5
    far = _list(client, offset=500, limit=100).json()
    assert far["items"] == [] and far["total"] == 5
    # 这一页没有任务：不该再发聚合查询
    assert not any("blind_check_item_results" in sql for sql in five_tasks.statements)


def test_list_default_limit_is_20(five_tasks):
    body = _list(_client(five_tasks)).json()

    assert body["limit"] == 20 and body["offset"] == 0 and len(body["items"]) == 5


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": -1},
        {"limit": 101},
        {"offset": -1},
        {"limit": "abc"},
        {"offset": "1.5"},
    ],
)
def test_list_rejects_out_of_range_paging(params):
    response = _list(_client(_ListDb([], {})), **params)

    assert response.status_code == 422, response.text


def test_list_accepts_the_largest_limit(five_tasks):
    body = _list(_client(five_tasks), limit=100).json()

    assert body["limit"] == 100 and len(body["items"]) == 5


# ---------------------------------------------------------------------------
# 3. 只返回本人的任务
# ---------------------------------------------------------------------------


def test_list_returns_only_the_current_users_tasks(five_tasks):
    body = _list(_client(five_tasks), limit=100).json()

    assert body["total"] == 5
    assert sorted(item["id"] for item in body["items"]) == ["t1", "t2", "t3", "t4", "t5"]
    # 总数与取页两条语句都按当前用户筛选（假会话对没带筛选的语句会返回所有人的任务）
    task_statements = [sql for sql in five_tasks.statements if "from blind_check_tasks" in sql]
    assert len(task_statements) == 2
    assert all("where blind_check_tasks.user_id = 'user-1'" in sql for sql in task_statements)
    # 聚合只针对这一页的任务
    aggregate = next(sql for sql in five_tasks.statements if "from blind_check_item_results" in sql)
    assert set(re.findall(r"'([^']+)'", aggregate)) == {"t1", "t2", "t3", "t4", "t5"}


def test_list_for_another_user_sees_only_their_tasks(five_tasks):
    body = _list(_client(five_tasks, user_id=OTHER_USER_ID)).json()

    assert body["total"] == 2
    assert sorted(item["id"] for item in body["items"]) == ["o1", "o2"]


def test_list_of_a_user_without_tasks_is_empty():
    body = _list(_client(_ListDb([_task("o1", user_id=OTHER_USER_ID)], {}))).json()

    assert body == {"total": 0, "offset": 0, "limit": 20, "items": []}


# ---------------------------------------------------------------------------
# 4. 问题数量：与报告页同一口径；旧流程与没跑完的任务为 null
# ---------------------------------------------------------------------------

# 一个方案化任务的逐项结果：两项不通过（其中一项违规记录被截断、只存了一部分，计数仍是真实总数）、
# 一项需人工确认、一项通过
DONE_ITEMS = [
    ("fatal", "failed", 12),
    ("normal", "failed", 603),
    ("normal", "needs_confirmation", 0),
    ("info", "passed", 0),
]


ZERO_ITEMS = [("fatal", "passed", 0), ("normal", "not_applicable", 0)]


@pytest.fixture
def mixed_tasks():
    """当前用户的 6 个任务：方案化的已完成（有问题 / 没问题）、进行中、失败、已取消，加一个旧流程的已完成任务。"""
    all_tasks = [
        _task("new-done"),
        _task("new-zero"),
        # 还在跑 / 失败 / 已取消：引擎在全部判定完才落逐项结果，这些任务没有结果
        _task("new-running", status="running", completed_at=None),
        _task("new-failed", status="failed", completed_at=None),
        _task("new-cancelled", status="cancelled", completed_at=None),
        # 旧流程（插件里粘贴要求发起）：发现写在 blind_check_findings，没有逐项结果
        _task("legacy-done", channel="plugin_legacy"),
    ]
    return _ListDb(all_tasks, {"new-done": DONE_ITEMS, "new-zero": ZERO_ITEMS})


def _items(db) -> dict[str, dict]:
    return {item["id"]: item for item in _list(_client(db), limit=100).json()["items"]}


def test_violation_total_is_the_sum_over_every_item_row_like_the_report(mixed_tasks):
    """口径 = services/blind_check_engine/types.py 的 summarize_counts：逐项结果每一行的 violation_count 相加，
    不看状态与等级；被截断未落库的部分算在计数里。"""
    done = _items(mixed_tasks)["new-done"]

    # 12 + 603（后一项的违规记录被截断，计数仍是真实总数）
    assert done["violation_total"] == 615
    assert done["violation_total"] == summarize_counts(DONE_ITEMS)["total_violations"]


def test_violation_total_is_null_when_a_task_has_no_item_results(mixed_tasks):
    items = _items(mixed_tasks)

    # 旧流程：没有方案，也没有逐项结果
    assert items["legacy-done"]["channel"] == "plugin_legacy" and items["legacy-done"]["scheme_name"] is None
    assert items["legacy-done"]["violation_total"] is None
    # 方案化但还没跑完 / 失败 / 取消：同样没有逐项结果，不给一个会误导的 0
    for task_id in ("new-running", "new-failed", "new-cancelled"):
        assert items[task_id]["scheme_name"] == f"方案-{task_id}"
        assert items[task_id]["violation_total"] is None, task_id
        assert items[task_id]["completed_at"] is None


def test_violation_total_is_zero_not_null_when_the_check_found_nothing(mixed_tasks):
    zero = _items(mixed_tasks)["new-zero"]

    assert zero["status"] == "completed" and zero["violation_total"] == 0


def test_has_annotated_only_for_completed_tasks_with_problems(mixed_tasks):
    items = _items(mixed_tasks)

    assert items["new-done"]["has_annotated"] is True
    for task_id in ("new-zero", "new-running", "new-failed", "new-cancelled", "legacy-done"):
        assert items[task_id]["has_annotated"] is False, task_id


# ---------------------------------------------------------------------------
# 5. 聚合查询：整页一条，按任务分组，只针对这一页的任务
# ---------------------------------------------------------------------------


def test_violation_totals_come_from_one_grouped_query_for_the_page(mixed_tasks):
    _list(_client(mixed_tasks), offset=1, limit=3)

    aggregates = [sql for sql in mixed_tasks.statements if "from blind_check_item_results" in sql]
    assert len(aggregates) == 1
    sql = aggregates[0]
    assert "sum(blind_check_item_results.violation_count)" in sql
    assert sql.rstrip().endswith("group by blind_check_item_results.task_id")
    # 只有这一页的三个任务参与聚合，不是这个用户的全部任务
    assert set(re.findall(r"'([^']+)'", sql)) == {"new-zero", "new-running", "new-failed"}
    # 不带检测项明细、不带违规记录表：列表不读报告
    assert "blind_check_violations" not in " ".join(mixed_tasks.statements)

