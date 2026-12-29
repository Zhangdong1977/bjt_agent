"""审查任务撞 Celery 软超时（SoftTimeLimitExceeded）后的终态回写（37 号 P1-2）.

billiard 的软限由父进程向 worker 子进程发一次 SIGUSR1，子进程的信号处理器在主线程的下一个
字节码边界抛 SoftTimeLimitExceeded。审查任务此时阻塞在事件循环的 select() 里：异常从循环里
抛出，asyncio.run 在 finally 里取消所有任务并注入 CancelledError（BaseException），
_run() 的 except Exception 接不到。修复前任务因此滞留 running，而 finally 已经结算过。

这里把"信号处理器从 select() 里抛出"的行为原样模拟（一次性替换事件循环的阻塞等待调用）。
在协程体里 raise 测不到这个缺口——那样异常会走 _run() 的 except Exception。
"""

import asyncio
import signal
from datetime import timedelta
from types import SimpleNamespace

import pytest
from celery.exceptions import SoftTimeLimitExceeded

from backend import celery_app as celery_app_module
from backend.services import task_lifecycle, usage_summary
from backend.tasks import review_tasks as rt
from backend.utils.time_utils import utc_now

TASK_NAME = "backend.tasks.review_tasks.run_review"
# signal.signal() 替身的返回值，代表"安装前原有的处理器"
ORIGINAL_HANDLER = object()


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def scalars(self):
        return self

    def all(self):
        return self._value


class _FakeSession:
    """按调用顺序吐出查询结果；多查一次直接报错，免得断言被"没走到"糊过去."""

    def __init__(self, results):
        self._results = list(results)
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def execute(self, stmt):
        assert self._results, "unexpected extra execute()"
        return _Result(self._results.pop(0))

    async def commit(self):
        self.commits += 1


class _FakeEngine:
    def __init__(self):
        self.disposed = 0

    async def dispose(self):
        self.disposed += 1


def _arm_soft_limit(loop, when):
    """让事件循环在 when() 为真后的第一次阻塞等待抛 SoftTimeLimitExceeded（一次性）.

    真实信号处理器也是在主线程从阻塞的 select() 返回时抛出。抛过之后等待调用恢复正常，
    asyncio.run 的收尾（取消任务、关闭 loop）才有可用的循环。两个事件循环实现的入口不同：
    selector 循环调 loop._selector.select()，proactor 循环（Windows 默认）调
    loop._proactor.select()。
    """
    waiter = getattr(loop, "_proactor", None) or loop._selector
    real_select = waiter.select
    state = {"fired": False}

    def select(*args, **kwargs):
        if not state["fired"] and when():
            state["fired"] = True
            raise SoftTimeLimitExceeded()
        return real_select(*args, **kwargs)

    waiter.select = select
    return state


@pytest.fixture
def harness(monkeypatch):
    """替身：PG 会话、Redis 取消标志、SSE 发布、结算/汇总、SIGTERM 处理器；返回记录器."""
    h = SimpleNamespace(
        task=SimpleNamespace(
            status="running",
            project_id="p1",
            max_concurrency=3,
            selected_rule_docs=[],
            started_at=utc_now() - timedelta(seconds=7000),
            error_message=None,
            completed_at=None,
            duration_seconds=None,
        ),
        project=SimpleNamespace(user_id="u1"),
        documents=[
            SimpleNamespace(
                doc_type="tender", status="parsed", parsed_markdown_path="t.md",
                parsed_html_path=None, original_filename="t.md",
            ),
            SimpleNamespace(
                doc_type="bid", status="parsed", parsed_markdown_path="b.md",
                parsed_html_path=None, original_filename="b.md",
            ),
        ],
        cancel_flag={"set": False},
        agent_started={"v": False},
        # 非 None 时第一个会话改吐这份结果（直调 _mark_review_soft_time_limit 的用例用）
        first_results=None,
        soft_limit=None,
        events=[],
        claimed=[],
        finalize_seen=[],
        refresh_seen=[],
        engines=[],
        sessions=[],
        signal_calls=[],
    )

    def fake_create_session_factory():
        index = len(h.engines)
        if index == 0:
            # _run() 的会话：此刻已在事件循环里，装上软限信号
            h.soft_limit = _arm_soft_limit(asyncio.get_running_loop(), lambda: h.agent_started["v"])
            results = h.first_results if h.first_results is not None else [h.project, h.documents]
        else:
            # 软超时收尾的会话
            results = [h.task]
        session = _FakeSession(results)
        h.sessions.append(session)
        engine = _FakeEngine()
        h.engines.append(engine)
        return (lambda: session), engine

    async def fake_run_agent_review(**kwargs):
        h.agent_started["v"] = True
        # master.run 在途。上限取 10 秒：软限信号没从循环里抛出时，测试会以断言失败收场而不是挂死
        await asyncio.sleep(10)

    async def fake_claim(db, *, task_kind, task_id):
        h.claimed.append((task_kind, task_id))
        return h.task

    async def fake_finalize(task_kind, task_id):
        h.finalize_seen.append((task_kind, task_id, h.task.status))

    async def fake_refresh(task_id, **kwargs):
        h.refresh_seen.append(h.task.status)

    def fake_signal(signum, handler):
        h.signal_calls.append((signum, handler))
        return ORIGINAL_HANDLER

    monkeypatch.setattr(rt, "create_session_factory", fake_create_session_factory)
    monkeypatch.setattr(rt, "_run_agent_review", fake_run_agent_review)
    monkeypatch.setattr(task_lifecycle, "claim_task_for_execution", fake_claim)
    monkeypatch.setattr(task_lifecycle, "finalize_task_usage", fake_finalize)
    monkeypatch.setattr(usage_summary, "refresh_task_summary", fake_refresh)
    monkeypatch.setattr(
        rt, "_publish_event",
        lambda task_id, event_type, data, session_factory=None: h.events.append(
            (task_id, event_type, data)
        ),
    )
    monkeypatch.setattr(rt, "is_task_cancelled", lambda task_id: h.cancel_flag["set"])
    monkeypatch.setattr(
        rt, "clear_task_cancelled", lambda task_id: h.cancel_flag.__setitem__("set", False)
    )
    monkeypatch.setattr(signal, "signal", fake_signal)
    return h


def test_soft_time_limit_marks_task_failed_and_settles_after_terminal_state(harness):
    h = harness
    result = rt.run_review("task-soft-1")

    assert h.soft_limit is not None and h.soft_limit["fired"], "模拟的软限信号没有从事件循环里抛出"
    assert h.claimed == [("review", "task-soft-1")]
    assert result == {"status": "error", "message": rt.ERROR_SOFT_TIME_LIMIT}

    # PG 终态与用户可见文案
    assert h.task.status == "failed"
    assert h.task.error_message == rt.ERROR_SOFT_TIME_LIMIT
    assert h.task.completed_at is not None
    assert 6900 <= h.task.duration_seconds <= 7200
    assert h.sessions[1].commits == 1

    # SSE：没有 complete，最后一条是超时错误
    assert [ev for _, ev, _ in h.events] == ["status", "progress", "error"]
    assert h.events[-1] == ("task-soft-1", "error", {"message": rt.ERROR_SOFT_TIME_LIMIT})

    # 结算顺序：_run() 的 finally 在 running 态结算过一次（对非终态任务是空操作），
    # 终态落库之后才再来一次——这次才标记可结算
    assert h.finalize_seen == [
        ("review", "task-soft-1", "running"),
        ("review", "task-soft-1", "failed"),
    ]
    assert h.refresh_seen == ["failed"]

    # 连接、SIGTERM 处理器、取消标志都收尾
    assert [e.disposed for e in h.engines] == [1, 1]
    assert h.signal_calls[-1] == (signal.SIGTERM, ORIGINAL_HANDLER)
    assert h.cancel_flag["set"] is False


def test_soft_time_limit_records_cancelled_when_user_already_cancelled(harness):
    h = harness
    h.cancel_flag["set"] = True

    result = rt.run_review("task-soft-2")

    assert h.soft_limit["fired"]
    assert result == {"status": "error", "message": rt.ERROR_SOFT_TIME_LIMIT}
    assert h.task.status == "cancelled"
    assert h.task.error_message == rt.ERROR_SOFT_TIME_LIMIT
    assert [status for _, _, status in h.finalize_seen] == ["running", "cancelled"]
    assert h.refresh_seen == ["cancelled"]
    assert h.cancel_flag["set"] is False


def test_mark_terminal_does_not_overwrite_finished_task(harness):
    h = harness
    h.task.status = "completed"
    h.task.error_message = None
    h.first_results = [h.task]

    marked = asyncio.run(rt._mark_review_soft_time_limit("task-soft-3", cancelled=False))

    assert marked is False
    assert h.task.status == "completed"
    assert h.task.error_message is None
    assert h.sessions[0].commits == 0
    assert h.finalize_seen == []
    assert h.refresh_seen == []
    assert h.engines[0].disposed == 1


def test_mark_terminal_returns_false_for_missing_task(harness):
    h = harness
    h.first_results = [None]

    marked = asyncio.run(rt._mark_review_soft_time_limit("task-missing", cancelled=True))

    assert marked is False
    assert h.sessions[0].commits == 0
    assert h.finalize_seen == []
    assert h.refresh_seen == []
    assert h.engines[0].disposed == 1


@pytest.mark.parametrize(
    "agent_total_timeout, expected",
    [(100, 100), (21600, 6900), (99999, 6900)],
)
def test_agent_total_timeout_stays_below_celery_soft_limit(monkeypatch, agent_total_timeout, expected):
    monkeypatch.setattr(
        rt, "get_settings", lambda: SimpleNamespace(agent_total_timeout=agent_total_timeout)
    )

    assert rt.review_agent_total_timeout() == expected


def test_review_annotations_match_constants_and_keep_backstop_order():
    annotations = celery_app_module.celery_app.conf.task_annotations

    review = annotations[TASK_NAME]
    assert review["soft_time_limit"] == celery_app_module.REVIEW_SOFT_TIME_LIMIT
    assert review["time_limit"] == celery_app_module.REVIEW_TIME_LIMIT
    # 应用层超时 → 软限 → 硬限，逐级兜底；留白要留得下取消子代理与失败回写
    assert 0 < celery_app_module.REVIEW_SOFT_LIMIT_GRACE < celery_app_module.REVIEW_SOFT_TIME_LIMIT
    assert celery_app_module.REVIEW_SOFT_TIME_LIMIT < celery_app_module.REVIEW_TIME_LIMIT
    # 查重不随审查放宽
    assert annotations["backend.tasks.duplicate_tasks.run_duplicate_check"] == {
        "time_limit": 6000,
        "soft_time_limit": 5700,
    }
