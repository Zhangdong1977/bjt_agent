"""方案化流程（web / 插件新流程）的任务生命周期：取消、失败、重启恢复、用量收尾与结算——都沿用现有路径。

对象是 ``tasks/blind_check_tasks.py::_run_blind_check`` 的分流分支、``services/task_lifecycle.py`` 的认领与收尾、
``main.py`` 的重启清理。任务行放在内存 SQLite 里跑真 SQL（``tests/blind_check_engine_db.py``）；
Redis 信号、SSE 发布、用量写入、agent 类全部打桩。不连预发布 PG、不联网、不起 Celery。

口径：引擎不调模型、不调 OCR，任务名下零用量 → 结算为 0 积分（决定 8）。这里不改计费代码（任务 35），
只证明新流程不会多扣、不会把任务卡在 running。"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session

from backend.models import BlindCheckItemResult, BlindCheckTask, BlindCheckViolation
from backend.models.blind_check_task import CHANNEL_WEB
from backend.services import billing as billing_module
from backend.services import task_lifecycle as lifecycle_module
from backend.services import usage_context as usage_context_module
from backend.services import usage_recorder as usage_recorder_module
from backend.services.blind_check_cancel import SESSION_CLOSED, USER, USER_CANCELLED_MESSAGE, cancelled_task_payload
from backend.services.blind_check_engine import SchemeCheckCancelled, SchemeCheckError
from backend.tasks import blind_check_tasks as tasks_module
from backend.tasks.blind_check_tasks import SIGNAL_CANCEL, SIGNAL_STOP
from backend.tests import blind_check_engine_db as db
from backend.tests.test_blind_check_scheme_start import _SettlementDb, _billable_row

pytestmark = pytest.mark.unit

TASK_ID = "task-1"
USER_ID = "user-1"


def _async_value(value):
    async def _value(*_args, **_kwargs):
        return value

    return _value


class _DbFactory:
    def __init__(self, session_shim):
        self.session_shim = session_shim

    def __call__(self):
        shim = self

        class _Context:
            async def __aenter__(self):
                return shim.session_shim

            async def __aexit__(self, *_args):
                return False

        return _Context()


def current_task(session) -> BlindCheckTask:
    session.expire_all()
    return session.get(BlindCheckTask, TASK_ID)


@pytest.fixture
def env(monkeypatch):
    """内存库里一个运行中的 web 任务 + 跑 _run_blind_check 要的假件。"""
    engine = db.memory_engine()
    session = Session(engine)
    task = BlindCheckTask(id=TASK_ID, user_id=USER_ID, requirement_text="", channel=CHANNEL_WEB, status="running")
    session.add(task)
    session.commit()
    session.refresh(task)
    shim = db.AsyncSessionShim(session)
    signals: dict[str, str] = {}
    published: list = []
    finalized: list = []
    cleared: list = []
    monkeypatch.setattr(tasks_module, "_new_session_factory", lambda: (_DbFactory(shim), SimpleNamespace(dispose=_async_value(None))))
    monkeypatch.setattr(tasks_module, "_publish", lambda task_id, event_type, data: published.append((task_id, event_type, data)))
    monkeypatch.setattr(tasks_module, "is_blind_check_cancelled", lambda task_id: task_id in signals)
    monkeypatch.setattr(tasks_module, "_read_signal", lambda task_id: signals.get(task_id))
    monkeypatch.setattr(tasks_module, "clear_blind_check_cancelled", lambda task_id: cleared.append(task_id))

    async def _finalize(task_kind, task_id):
        finalized.append((task_kind, task_id))
        return True

    monkeypatch.setattr(lifecycle_module, "finalize_task_usage", _finalize)

    def _no_usage(*_args, **_kwargs):
        raise AssertionError("方案化分支不应产生任何用量")

    monkeypatch.setattr(usage_recorder_module, "_spawn", _no_usage)
    monkeypatch.setattr(usage_recorder_module, "_write_one", _no_usage)
    monkeypatch.setattr(usage_context_module, "set_usage_context", _no_usage)

    class _NoAgent:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError("方案化分支不应构造旧流程的 agent")

    monkeypatch.setattr(tasks_module, "BlindCheckAgent", _NoAgent)
    yield SimpleNamespace(
        db=shim, session=session, task=task, signals=signals, published=published, finalized=finalized, cleared=cleared
    )
    session.close()
    engine.dispose()


def use_engine(monkeypatch, env, body):
    """认领到内存库里的那个任务；引擎换成 ``body(task, db, publish)``。"""
    async def _claim(db, *, task_kind, task_id):
        assert task_kind == "blind_check" and task_id == TASK_ID
        return env.task

    async def _engine(received_task, db, *, cancel_event, publish):
        assert received_task is env.task and db is env.db and cancel_event is not None
        return await body(received_task, db, publish)

    monkeypatch.setattr(lifecycle_module, "claim_task_for_execution", _claim)
    # _run_scheme_task 在调用时才从包里取 run_scheme_check：改包属性即可
    monkeypatch.setattr("backend.services.blind_check_engine.run_scheme_check", _engine)


# ---------------------------------------------------------------------------
# 取消：走与旧流程同一个 _finish_cancelled
# ---------------------------------------------------------------------------


async def test_user_cancel_during_the_run_settles_as_user_cancelled(env, monkeypatch):
    async def body(_task, _db, publish):
        publish("status", {"status": "running", "phase": "engine_started"})
        env.signals[TASK_ID] = SIGNAL_CANCEL
        raise SchemeCheckCancelled()

    use_engine(monkeypatch, env, body)

    result = await tasks_module._run_blind_check(TASK_ID)

    assert result == {"status": "cancelled"}
    task = current_task(env.session)
    assert task.status == "cancelled" and task.cancel_reason == USER
    assert task.error_message == USER_CANCELLED_MESSAGE and task.completed_at is not None
    # 页面收到取消的载荷（带原因与文案）；没有任何结果行；照常收尾
    assert env.published == [
        ("task-1", "status", {"status": "running", "phase": "engine_started"}),
        ("task-1", "status", cancelled_task_payload(task)),
    ]
    assert env.session.query(BlindCheckItemResult).count() == 0 and env.session.query(BlindCheckViolation).count() == 0
    assert env.finalized == [("blind_check", TASK_ID)] and env.cleared == [TASK_ID]


async def test_stop_signal_keeps_what_the_api_already_wrote(env, monkeypatch):
    """页面关闭等非用户原因：接口已先落库 cancelled + 原因，worker 停手后原样保留、不记到用户头上。"""
    env.task.status = "cancelled"
    env.task.cancel_reason = SESSION_CLOSED
    env.task.error_message = "Word 页面已关闭，检查已取消"
    env.session.commit()

    async def body(_task, _db, _publish):
        env.signals[TASK_ID] = SIGNAL_STOP
        return {"status": "cancelled"}

    use_engine(monkeypatch, env, body)

    result = await tasks_module._run_blind_check(TASK_ID)

    assert result == {"status": "cancelled"}
    task = current_task(env.session)
    assert task.cancel_reason == SESSION_CLOSED and task.error_message == "Word 页面已关闭，检查已取消"
    assert env.published == [("task-1", "status", cancelled_task_payload(task))]
    assert env.finalized == [("blind_check", TASK_ID)]


async def test_stop_signal_without_an_api_write_falls_back_to_session_closed(env, monkeypatch):
    async def body(_task, _db, _publish):
        env.signals[TASK_ID] = SIGNAL_STOP
        return {"status": "cancelled"}

    use_engine(monkeypatch, env, body)

    result = await tasks_module._run_blind_check(TASK_ID)

    assert result == {"status": "cancelled"}
    task = current_task(env.session)
    assert task.status == "cancelled" and task.cancel_reason == SESSION_CLOSED and task.cancel_reason != USER
    assert task.completed_at is not None and env.finalized == [("blind_check", TASK_ID)]


# ---------------------------------------------------------------------------
# 失败：可读文案、任务不滞留 running
# ---------------------------------------------------------------------------


async def test_engine_error_marks_the_task_failed_with_the_readable_message(env, monkeypatch):
    message = "待检文档文件已不存在，本次检查未执行；请重新上传后再发起检查"

    async def body(_task, _db, publish):
        publish("status", {"status": "running", "phase": "engine_started"})
        raise SchemeCheckError(message)

    use_engine(monkeypatch, env, body)

    result = await tasks_module._run_blind_check(TASK_ID)

    assert result == {"status": "error", "message": message}
    task = current_task(env.session)
    assert task.status == "failed" and task.error_message == message and task.completed_at is not None
    assert env.published[-2:] == [("task-1", "error", {"message": message}), ("task-1", "status", {"status": "failed"})]
    assert env.finalized == [("blind_check", TASK_ID)] and env.cleared == [TASK_ID]


async def test_engine_error_after_the_api_cancelled_keeps_the_cancel(env, monkeypatch):
    env.session.execute(BlindCheckTask.__table__.update().where(BlindCheckTask.id == TASK_ID).values(status="cancelled"))

    async def body(_task, _db, publish):
        publish("status", {"status": "running", "phase": "engine_started"})
        env.session.commit()
        raise SchemeCheckError("待检文档文件已不存在，本次检查未执行；请重新上传后再发起检查")

    use_engine(monkeypatch, env, body)

    result = await tasks_module._run_blind_check(TASK_ID)

    assert result == {"status": "cancelled"}
    assert current_task(env.session).status == "cancelled"
    assert not any(event_type == "error" for _task_id, event_type, _data in env.published)
    assert env.finalized == [("blind_check", TASK_ID)]


async def test_unexpected_exception_fails_the_task_and_still_finalizes(env, monkeypatch):
    async def body(_task, _db, _publish):
        raise RuntimeError("boom")

    use_engine(monkeypatch, env, body)

    result = await tasks_module._run_blind_check(TASK_ID)

    assert result == {"status": "error", "message": "boom"}
    task = current_task(env.session)
    assert task.status == "failed" and task.error_message == "boom" and task.completed_at is not None
    assert ("task-1", "status", {"status": "failed"}) in env.published
    assert env.finalized == [("blind_check", TASK_ID)] and env.cleared == [TASK_ID]


# ---------------------------------------------------------------------------
# 认领与重启恢复：web 任务与旧流程同一套，不另写
# ---------------------------------------------------------------------------


async def test_claim_marks_a_created_web_task_running_and_only_once(env):
    env.task.status = "created"
    env.session.commit()

    first = await lifecycle_module.claim_task_for_execution(env.db, task_kind="blind_check", task_id=TASK_ID)
    again = await lifecycle_module.claim_task_for_execution(env.db, task_kind="blind_check", task_id=TASK_ID)

    assert first is not None and first.status == "running" and first.started_at is not None
    assert again is None  # 已认领：重放 / 别的 worker 拿不到，不会重复执行
    assert current_task(env.session).status == "running"


@pytest.mark.parametrize("status", ["cancelled", "completed", "failed"])
async def test_ended_tasks_are_not_claimed(env, status):
    env.task.status = status
    env.session.commit()

    assert await lifecycle_module.claim_task_for_execution(env.db, task_kind="blind_check", task_id=TASK_ID) is None
    assert current_task(env.session).status == status


class _Rows(list):
    def all(self):
        return list(self)


class _Result:
    def __init__(self, value):
        self.value = value

    def scalars(self):
        return _Rows(self.value)


class _RestartDb(db.AsyncSessionShim):
    """重启清理还会查审查任务表：那张表不建，回答空。"""

    async def execute(self, statement):
        if "from review_tasks" in str(statement).lower():
            return _Result([])
        return await super().execute(statement)


def _restart_env(monkeypatch, env):
    import backend.celery_app as celery_app_module
    import backend.main as main_module
    import backend.models as models_module
    import backend.tasks.billing_tasks as billing_tasks_module

    env.task.celery_task_id = "celery-1"
    env.task.billing_status = "pending"
    env.session.commit()
    monkeypatch.setattr(models_module, "async_session_factory", _DbFactory(_RestartDb(env.session)))
    monkeypatch.setattr(
        main_module, "settings", SimpleNamespace(usage_sync_api_key="secret", billing_orphan_finalize_grace_seconds=7)
    )
    revoked: list = []
    monkeypatch.setattr(celery_app_module.celery_app.control, "revoke", lambda *args, **kwargs: revoked.append((args, kwargs)))
    scheduled: list = []
    monkeypatch.setattr(billing_tasks_module.reconcile_task_billing, "apply_async", lambda **kwargs: scheduled.append(kwargs))
    return main_module, revoked, scheduled


async def test_restart_cleanup_fails_in_progress_web_tasks_and_schedules_settlement(env, monkeypatch):
    """服务重启：进行中的 web 任务标失败（可读文案）、保持待结算，并排一次结算对账——不按来源筛。"""
    main_module, revoked, scheduled = _restart_env(monkeypatch, env)

    response = await main_module.cleanup_tasks_on_restart(x_internal_key="secret")

    assert response == {"cleaned_tasks": 1}
    task = current_task(env.session)
    assert task.status == "failed" and task.error_message == "服务正在重启，任务已自动结束，请重新发起"
    assert task.completed_at is not None and task.billing_status == "pending"
    assert revoked == [(("celery-1",), {"terminate": True})]
    assert scheduled == [{"countdown": 7}]


async def test_restart_cleanup_needs_the_internal_key(env, monkeypatch):
    main_module, revoked, scheduled = _restart_env(monkeypatch, env)

    with pytest.raises(HTTPException) as excinfo:
        await main_module.cleanup_tasks_on_restart(x_internal_key="wrong")
    with pytest.raises(HTTPException):
        await main_module.cleanup_tasks_on_restart(x_internal_key=None)

    assert excinfo.value.status_code == 401
    assert current_task(env.session).status == "running" and revoked == [] and scheduled == []


# ---------------------------------------------------------------------------
# 不多扣：完成的方案化任务零用量，结算出 0 积分、不滞留 pending
# ---------------------------------------------------------------------------


async def test_completed_scheme_task_settles_at_zero_charge(monkeypatch):
    row = _billable_row(status="completed")
    settlement_db = _SettlementDb(row)
    allocate_calls: list = []

    async def _fake_allocate(_db, _wallet, **kwargs):
        allocate_calls.append(kwargs)
        return {
            "gift_used": Decimal("0"), "recharge_used": Decimal("0"), "earned_loyalty": 0,
            "before_recharge": Decimal("100"), "before_gift": Decimal("0"),
            "after_recharge": Decimal("100"), "after_gift": Decimal("0"),
            "folded_income": Decimal("0"), "weighted_unit_value": Decimal("0"),
        }

    monkeypatch.setattr(billing_module, "async_session_factory", _DbFactory(settlement_db))
    monkeypatch.setattr(billing_module, "allocate_consumption", _fake_allocate)
    monkeypatch.setattr(
        billing_module, "get_sales_config",
        _async_value(SimpleNamespace(sales_multiplier=Decimal("4"), ocr_multiplier=Decimal("2"))),
    )

    record = await billing_module.settle_task_consumption("blind_check", TASK_ID)

    assert record is not None
    assert record.cost_cny == Decimal("0") and record.cost_points == Decimal("0.000000")
    assert record.sales_points == Decimal("0") and record.consumed_wen == 0
    assert len(allocate_calls) == 1 and allocate_calls[0]["sales_points"] == Decimal("0")
    # 结算完毕：不滞留 pending / retry，不占账号的并发名额
    assert row.billing_status == "settled" and row.billing_error is None
    assert row.channel == CHANNEL_WEB


# ---------------------------------------------------------------------------
# 含模型检查项的方案（任务 19）：执行期间设置用量上下文，模型用量记在暗标任务名下；全确定性方案照旧零用量
# ---------------------------------------------------------------------------


def _snapshot(*items, mode: str = "paid") -> dict:
    """方案快照：检查项各带 source（与发起接口落库的形态一致）。"""
    return {
        "name": "示例", "source_kind": "paste", "official_scheme_id": None, "requirement_text": "不得出现投标人名称",
        "billing": {"mode": mode},
        "items": [{**vars(item), "source": {"kind": "paste"}} for item in items],
    }


def _scheme_item(group_key: str, item_key: str, value, *, raw: str, enabled: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        group_key=group_key, item_key=item_key, group_label="内容检查" if group_key == "content" else "正文",
        label=item_key, raw=raw, value=value, display=raw, level="fatal", level_source="official", enabled=enabled,
    )


def _model_item(**overrides) -> SimpleNamespace:
    return _scheme_item("content", "no_bidder_name", True, **{"raw": "是", **overrides})


def _plain_item() -> SimpleNamespace:
    return _scheme_item("body", "font_names", ["宋体"], raw="正文宋体")


@pytest.fixture
def users_table(env):
    """给 env 的内存库补上用户表，放一个用户。"""
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateTable

    from backend.models import User

    ddl = str(CreateTable(User.__table__).compile(dialect=postgresql.dialect())).strip()
    ddl = ddl.replace("JSONB", "TEXT").replace("TIMESTAMP WITH TIME ZONE", "TIMESTAMP").replace("TIMESTAMPTZ", "TIMESTAMP")
    with env.session.bind.begin() as connection:
        connection.exec_driver_sql(ddl)
    env.session.add(
        User(id=USER_ID, username="tester", email="tester@example.com", password_hash="x", external_user_id=7, enterprise_name="某某科技有限公司")
    )
    env.session.commit()
    return env


def _completed(*_args) -> dict:
    return {"status": "completed", "summary": {"total_violations": 0}, "violation_count": 0}


def test_scheme_has_model_items_reads_the_snapshot_and_the_registry():
    """只有「启用、要求不为空、登记了模型协程」的检查项才算；关键词项是确定性匹配，不算。"""
    assert tasks_module._scheme_has_model_items(SimpleNamespace(scheme_snapshot=_snapshot(_model_item()))) is True
    assert tasks_module._scheme_has_model_items(
        SimpleNamespace(scheme_snapshot=_snapshot(_plain_item(), _model_item(enabled=False), _model_item(raw="  ")))
    ) is False
    keywords = _scheme_item("content", "extra_keywords", ["某某科技"], raw="某某科技")
    assert tasks_module._scheme_has_model_items(SimpleNamespace(scheme_snapshot=_snapshot(_plain_item(), keywords))) is False
    assert tasks_module._scheme_has_model_items(SimpleNamespace(scheme_snapshot=None)) is False
    assert tasks_module._scheme_has_model_items(SimpleNamespace(scheme_snapshot={"items": "写坏了"})) is False


async def test_scheme_with_a_model_item_sets_the_usage_context_and_usage_lands_on_the_task(monkeypatch, users_table):
    """含模型检查项的方案：执行期间有归属到暗标任务的用量上下文，模型用量流水记在任务名下；收尾沿用现有的 finalize。"""
    env = users_table
    env.task.scheme_snapshot = _snapshot(_model_item(), _plain_item())
    env.session.commit()
    contexts: list = []
    resets: list = []

    def _set(context):
        contexts.append(context)
        return usage_context_module._current.set(context)  # 真的设进上下文变量：引擎里读得到

    def _reset(token):
        resets.append(token)
        usage_context_module._current.reset(token)

    monkeypatch.setattr(usage_context_module, "set_usage_context", _set)
    monkeypatch.setattr(usage_context_module, "reset_usage_context", _reset)
    records: list = []
    monkeypatch.setattr(usage_recorder_module, "_spawn", records.append)  # env 里的「不应产生用量」断言换成记账

    async def body(_task, _db, _publish):
        context = usage_context_module.get_usage_context()
        assert context is not None and context.task_id == TASK_ID and context.local_user_id == USER_ID
        # 模型检查项的用量写入点：归属取当前用量上下文
        usage_recorder_module.record_llm_usage(
            response=SimpleNamespace(usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20, total_tokens=120)),
            latency_ms=5,
            status="success",
        )
        return _completed()

    use_engine(monkeypatch, env, body)

    result = await tasks_module._run_blind_check(TASK_ID)

    assert result["status"] == "completed"
    assert len(contexts) == 1
    context = contexts[0]
    assert (context.task_id, context.project_id, context.todo_id) == (TASK_ID, None, None)
    assert (context.local_user_id, context.user_name, context.external_user_id) == (USER_ID, "tester", 7)
    assert (context.enterprise_name, context.interior_user) == ("某某科技有限公司", False)
    assert len(records) == 1 and (records[0].task_id, records[0].usage_type, records[0].prompt_tokens) == (TASK_ID, "llm", 100)
    assert len(resets) == 1 and usage_context_module.get_usage_context() is None  # 跑完恢复，不串到别的任务
    assert env.finalized == [("blind_check", TASK_ID)]


async def test_scheme_with_only_deterministic_items_never_sets_the_usage_context(monkeypatch, env):
    """全确定性方案（模型项停用或要求为空也一样）：不设置用量上下文、不产生用量——env 里那几条「不应产生用量」的断言原样生效。"""
    env.task.scheme_snapshot = _snapshot(_plain_item(), _model_item(enabled=False), _model_item(raw="   "))
    env.session.commit()
    seen: list = []

    async def body(_task, _db, _publish):
        seen.append(usage_context_module.get_usage_context())
        return _completed()

    use_engine(monkeypatch, env, body)

    result = await tasks_module._run_blind_check(TASK_ID)

    assert result["status"] == "completed" and seen == [None] and env.finalized == [("blind_check", TASK_ID)]


async def test_scheme_usage_context_is_reset_when_the_engine_fails(monkeypatch, users_table):
    env = users_table
    env.task.scheme_snapshot = _snapshot(_model_item())
    env.session.commit()
    resets: list = []
    monkeypatch.setattr(usage_context_module, "set_usage_context", lambda ctx: "token-1")
    monkeypatch.setattr(usage_context_module, "reset_usage_context", resets.append)

    async def body(_task, _db, _publish):
        raise RuntimeError("boom")

    use_engine(monkeypatch, env, body)

    result = await tasks_module._run_blind_check(TASK_ID)

    assert result == {"status": "error", "message": "boom"}
    assert resets == ["token-1"] and usage_context_module.get_usage_context() is None


async def test_paid_scheme_task_settles_by_the_usage_recorded_under_it(monkeypatch):
    """含模型检查项的任务按任务名下的用量结算（与「全确定性结算 0 积分」对照）：成本 0.5 元 → 销售点数大于 0。"""
    row = _billable_row(status="completed", scheme_snapshot={"billing": {"mode": "paid"}})
    from backend.models import ConsumptionRecord
    from backend.tests.test_blind_check_scheme_start import _Result as _ScalarResult

    class _UsageDb(_SettlementDb):
        async def execute(self, statement):
            text = str(statement).lower()
            if "ai_usage_records" in text:
                return _ScalarResult(Decimal("0") if "usage_type" in text else Decimal("0.5"))  # OCR 小计 0；总成本 0.5
            return await super().execute(statement)

    db = _UsageDb(row)

    async def _fake_allocate(_db, _wallet, **_kwargs):
        return {
            "gift_used": Decimal("0"), "recharge_used": Decimal("0"), "earned_loyalty": 0,
            "before_recharge": Decimal("100"), "before_gift": Decimal("0"),
            "after_recharge": Decimal("100"), "after_gift": Decimal("0"),
            "folded_income": Decimal("0"), "weighted_unit_value": Decimal("0"),
        }

    monkeypatch.setattr(billing_module, "async_session_factory", _DbFactory(db))
    monkeypatch.setattr(billing_module, "allocate_consumption", _fake_allocate)
    monkeypatch.setattr(
        billing_module, "get_sales_config",
        _async_value(SimpleNamespace(sales_multiplier=Decimal("4"), ocr_multiplier=Decimal("2"))),
    )

    record = await billing_module.settle_task_consumption("blind_check", TASK_ID)

    assert record is not None and record.cost_cny == Decimal("0.5")
    assert record.sales_points == billing_module.split_sales_points(Decimal("0.5"), Decimal("0"), Decimal("4"), Decimal("2"))
    assert record.sales_points > 0 and record.consumed_wen > 0
    assert sum(isinstance(added, ConsumptionRecord) for added in db.added) == 1
    assert row.billing_status == "settled" and row.billing_error is None
