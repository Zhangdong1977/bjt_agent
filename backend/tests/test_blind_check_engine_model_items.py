"""需要模型研判的检查项在引擎里的走法（任务 19 的前置，PM 2026-12-18 实现）。

``CheckSpec.model_func`` 登记一个协程；``runner.run_scheme_check`` 对这类项走 ``evaluate_model_item``：
前置检查与同步路径相同（停用 / 未设置 / 未登记 / 开关为否 / 归类不可靠），检查函数拿到的是解析过继承的要求值和一个
上下文（取消信号、同一方案的全部检查项、任务 id）。同步路径（``evaluate_item``）对这类项只得到占位的「暂不支持」。
全部用假的模型函数，不调模型、不连库。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.services.blind_check_engine import runner
from backend.services.blind_check_engine.registry import CheckSpec, needs_model
from backend.services.blind_check_engine.types import FAILED, NOT_SUPPORTED, SKIPPED, CheckResult, Violation
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

KEY = ("content", "no_bidder_name")


def _document(tmp_path):
    return sx.load(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path)


def _model_item(value=True, **overrides):
    return sx.item(KEY[0], KEY[1], value, **{"raw": "是", **overrides})


@pytest.fixture
def model_check(monkeypatch):
    calls: list = []

    async def _model(document, results, value, context):
        calls.append((value, context.task_id, len(context.items), context.cancel_event is not None))
        return CheckResult(
            violations=(Violation(paragraph_index=1, excerpt="某某建设有限公司", detail="出现投标人名称"),),
            actual_summary="发现 1 处身份线索",
        )

    monkeypatch.setitem(runner.CHECKS, KEY, CheckSpec(needs_model, None, (), _model))
    return calls


async def test_model_item_calls_the_model_function_with_context(tmp_path, model_check):
    document, results = _document(tmp_path)
    item = _model_item()
    cancel = asyncio_event()

    judged = await runner.evaluate_model_item(
        document, results, item, items=(item,), cancel_event=cancel, task_id="task-9"
    )

    assert model_check == [(True, "task-9", 1, True)]
    assert judged.outcome.status == FAILED and judged.outcome.violation_count == 1


async def test_model_item_passes_the_inherited_requirement_value(tmp_path, model_check, monkeypatch):
    """要求值是「同正文」时，模型函数拿到的也是解析后的取值。"""
    document, results = _document(tmp_path)
    inherited = sx.item("figure", "caption_font_names", None, raw="同正文")
    inherited.inherit_from = ["body", "font_names"]
    source = sx.item("body", "font_names", ["宋体"], raw="正文宋体", label="正文字体")

    async def _anything(document, results, value, context):
        model_check.append(value)
        return CheckResult(actual_summary=str(value))

    monkeypatch.setitem(runner.CHECKS, ("figure", "caption_font_names"), CheckSpec(needs_model, None, (), _anything))
    judged = await runner.evaluate_model_item(document, results, inherited, items=(inherited, source), task_id="t")

    assert model_check[-1] == ["宋体"]
    assert "取值按「正文·正文字体」" in judged.outcome.coverage_note


@pytest.mark.parametrize(
    "item, expected",
    [
        (_model_item(enabled=False), SKIPPED),
        (_model_item(raw="   "), SKIPPED),
        (_model_item(False), SKIPPED),
    ],
    ids=["disabled", "blank", "switched-off"],
)
async def test_model_items_keep_the_same_preconditions_as_sync_items(tmp_path, model_check, item, expected):
    document, results = _document(tmp_path)

    judged = await runner.evaluate_model_item(document, results, item, items=(item,), task_id="t")

    assert judged.outcome.status == expected and model_check == []


def test_sync_path_reports_model_items_as_not_executed(tmp_path, model_check):
    """同步调用（例如单测里逐项判）不会悄悄判通过：落「暂不支持」，也不调模型。"""
    document, results = _document(tmp_path)
    item = _model_item()

    judged = runner.evaluate_item(document, results, item, items=(item,))

    assert judged.outcome.status == NOT_SUPPORTED and model_check == []


async def test_run_scheme_check_takes_the_model_path(tmp_path, model_check, monkeypatch):
    document, results = _document(tmp_path)
    monkeypatch.setattr(runner, "task_document_path", _async(tmp_path / "doc.docx"))
    monkeypatch.setattr(runner, "load_docx", lambda _path: document)
    monkeypatch.setattr(runner, "classify_document", lambda _document: results)
    persisted: list = []

    async def _persist(_db, _task, evaluated):
        persisted.append(list(evaluated))
        return True

    monkeypatch.setattr(runner, "persist_outcomes", _persist)
    plain = sx.item("body", "font_names", ["宋体"], raw="正文宋体")
    item = _model_item()
    task = SimpleNamespace(
        id="task-9",
        scheme_snapshot={
            "name": "示例",
            "source_kind": "paste",
            "official_scheme_id": None,
            "requirement_text": "不得出现投标人名称",
            "billing": {"mode": "paid"},
            "items": [
                {**vars(plain), "source": {"kind": "paste"}},
                {**vars(item), "source": {"kind": "paste"}},
            ],
        },
    )
    events: list = []

    outcome = await runner.run_scheme_check(
        task, SimpleNamespace(), cancel_event=asyncio_event(), publish=lambda kind, data: events.append((kind, data))
    )

    assert outcome["status"] == "completed" and outcome["violation_count"] == 1
    assert model_check == [(True, "task-9", 2, True)]
    assert persisted[0][1].outcome.status == FAILED
    checked = [data for kind, data in events if kind == "status" and data.get("phase") == "item_checked"]
    assert len(checked) == 2 and checked[1]["item_status"] == FAILED and checked[1]["violation_count"] == 1


def _async(value):
    async def _get(*_args, **_kwargs):
        return value

    return _get


def asyncio_event():
    import asyncio

    return asyncio.Event()
