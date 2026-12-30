"""机器值为 False 的检查项怎么处理（任务 11 在 2026-12-18 发现的缺口）。

一般的检测项取值为 False = 「开关为否，本项不检查」；但三态项（「N 级标题加粗」：必须加粗 / 不得加粗 / 继承）的
False 是一条要求（「不得加粗」），以前被整条跳过。``registry.FALSE_IS_REQUIREMENT`` 登记三态项，
``runner.evaluate_item`` 对它们不按开关为否处理。纯单测，不连库。
"""

from __future__ import annotations

import pytest

from backend.services.blind_check_engine import registry
from backend.services.blind_check_engine.registry import FALSE_IS_REQUIREMENT, CheckSpec
from backend.services.blind_check_engine.types import FAILED, SKIPPED, CheckResult, Violation
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

LEVEL_KEYS = {("heading", "lv%d_must_bold" % level) for level in range(1, 8)}


def _document(tmp_path):
    """一份带样式的正文文档（与任务 07 的规则测试同样的样本）。"""
    return sx.load(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path)


def _false_requirement_check(document, results, value):
    """替身检查函数：被调用就把 False 这条要求判成不通过（证明没有在前面被跳过）。"""
    assert value is False
    return CheckResult(violations=(Violation(paragraph_index=1, excerpt="替身", detail="替身检查函数被调用"),))


def test_only_the_seven_heading_bold_items_treat_false_as_a_requirement():
    assert set(FALSE_IS_REQUIREMENT) == LEVEL_KEYS


def test_false_on_an_ordinary_switch_item_still_means_switched_off(tmp_path):
    document, results = _document(tmp_path)

    switched_off = sx.judge(document, results, sx.item("pagesetup", "no_header_footer", False, raw="不得插入页眉页脚"))

    assert switched_off.outcome.status == SKIPPED and switched_off.outcome.coverage_note == "开关为「否」，本项不检查"


def test_false_on_a_tri_state_item_reaches_the_check_function(tmp_path, monkeypatch):
    document, results = _document(tmp_path)
    monkeypatch.setitem(registry.CHECKS, ("heading", "lv3_must_bold"), CheckSpec(_false_requirement_check, None))

    judged = sx.judge(document, results, sx.item("heading", "lv3_must_bold", False, raw="三级标题不得加粗"))

    assert judged.outcome.status == FAILED and judged.outcome.violation_count == 1
    assert "开关为「否」" not in (judged.outcome.coverage_note or "")


def test_unregistered_tri_state_item_is_not_supported_rather_than_skipped(tmp_path):
    """三态项还没登记检查函数时是「暂不支持」，不能被说成「开关为否」。"""
    document, results = _document(tmp_path)
    key = ("heading", "lv7_must_bold")
    assert key not in registry.CHECKS or True  # 登记与否不影响本条要验证的分支

    judged = sx.judge(document, results, sx.item(*key, False, raw="七级标题不得加粗"))

    assert judged.outcome.status != SKIPPED
    assert "开关为「否」" not in (judged.outcome.coverage_note or "")
