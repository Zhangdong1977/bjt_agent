"""「同正文 / 继承通用设置」的检查项在检查时按被继承项的取值解析（任务 15 提出缺口，PM 2026-12-18 在调度器里统一实现）。

规范化后这类项机器值为空、只有 ``inherit_from = [分组, 检测项]``；``runner.evaluate_item`` 以前把机器值为空的项
直接当「要求未设置」跳过，继承在真实任务里不会生效。现在把同一方案的全部检查项传进来，在调度器里解析。
纯单测，不连库。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.services.blind_check_engine import runner
from backend.services.blind_check_engine.registry import CheckSpec
from backend.services.blind_check_engine.types import (
    FAILED,
    NEEDS_CONFIRMATION,
    PASSED,
    SKIPPED,
    CheckResult,
    Violation,
)
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx


def _document(tmp_path):
    """一份带样式的正文文档（与任务 07 的规则测试同样的样本）。"""
    return sx.load(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path)

pytestmark = pytest.mark.unit

SOURCE = ("body", "font_names")


def _items(*, source_value="宋体", source_enabled=True, with_source=True):
    inherited = sx.item("figure", "caption_font_names", None, raw="同正文")
    inherited.inherit_from = list(SOURCE)
    source = sx.item(*SOURCE, source_value, raw="正文宋体", label="正文字体", enabled=source_enabled)
    return (inherited, source) if with_source else (inherited,)


def _capture_check(document, results, value):
    """替身检查函数：记下拿到的机器值；拿到取值就按合规处理。"""
    _capture_check.seen.append(value)
    return CheckResult(actual_summary=str(value))


_capture_check.seen = []


@pytest.fixture
def registered(monkeypatch):
    monkeypatch.setitem(
        runner.CHECKS, ("figure", "caption_font_names"), CheckSpec(_capture_check, None)
    )
    _capture_check.seen.clear()
    return _capture_check


def test_inherited_value_is_taken_from_the_source_item(tmp_path, registered):
    document, results = _document(tmp_path)
    inherited, source = _items()

    judged = runner.evaluate_item(document, results, inherited, items=(inherited, source))

    assert registered.seen == ["宋体"]
    assert judged.outcome.status == PASSED
    assert "取值按「正文·正文字体」" in judged.outcome.coverage_note


@pytest.mark.parametrize(
    "items, expected_note",
    [
        (_items(with_source=False), "方案里没有「font_names」这一项"),
        (_items(source_enabled=False), "被继承的「正文·正文字体」已停用"),
        (_items(source_value=None), "被继承的「正文·正文字体」自己也没有取值"),
        (_items(source_value="  "), "被继承的「正文·正文字体」自己也没有取值"),
    ],
    ids=["missing", "disabled", "unset", "blank"],
)
def test_unresolvable_inheritance_needs_confirmation(tmp_path, registered, items, expected_note):
    document, results = _document(tmp_path)

    judged = runner.evaluate_item(document, results, items[0], items=items)

    assert judged.outcome.status == NEEDS_CONFIRMATION and expected_note in judged.outcome.coverage_note
    assert registered.seen == []


def test_inherited_item_without_siblings_needs_confirmation(tmp_path, registered):
    """拿不到同一方案的检查项（解析不了继承）时不当作「未设置」跳过：写明了继承却解析不出来，需人工确认。"""
    document, results = _document(tmp_path)
    inherited, _source = _items()

    judged = runner.evaluate_item(document, results, inherited)

    assert judged.outcome.status == NEEDS_CONFIRMATION and registered.seen == []


def test_plain_unset_item_is_still_skipped(tmp_path, registered):
    document, results = _document(tmp_path)
    plain = sx.item("figure", "caption_font_names", None, raw="   ")

    judged = runner.evaluate_item(document, results, plain, items=(plain,))

    assert judged.outcome.status == SKIPPED and judged.outcome.coverage_note == "要求未设置，未检查"


def test_resolved_value_is_what_the_check_compares(tmp_path, monkeypatch):
    """检查函数拿到的是解析后的取值，而不是空值：它比较和写进违规记录的都是被继承项的取值。"""
    document, results = _document(tmp_path)
    inherited, source = _items(source_value="黑体")

    def _only_song(_document, _results, value):
        if value == "宋体":
            return CheckResult(actual_summary="宋体")
        return CheckResult(
            violations=(Violation(paragraph_index=1, excerpt="示例", detail="要求 宋体，实际 %s" % value),),
            actual_summary=str(value),
        )

    monkeypatch.setitem(runner.CHECKS, ("figure", "caption_font_names"), CheckSpec(_only_song, None))

    judged = runner.evaluate_item(document, results, inherited, items=(inherited, source))

    assert judged.outcome.status == FAILED and "实际 黑体" in judged.outcome.violations[0].detail
    assert "取值按「正文·正文字体」" in judged.outcome.coverage_note


def test_document_evaluation_passes_all_items(tmp_path, registered, monkeypatch):
    document, results = _document(tmp_path)
    inherited, source = _items()
    plain = sx.item("figure", "legacy_skip_font_size", True, raw="是")
    monkeypatch.setitem(runner.CHECKS, ("figure", "legacy_skip_font_size"), CheckSpec(_capture_check, None))

    evaluated = runner.evaluate_document(document, (inherited, source, plain))

    assert [one.outcome.status for one in evaluated[:1]] == [PASSED]
    assert "宋体" in registered.seen
    assert FAILED not in [one.outcome.status for one in evaluated]


def test_resolve_inherited_value_reads_list_or_tuple_and_only_one_level():
    item = SimpleNamespace(group_key="heading", item_key="lv2_size", label="二级标题字号", group_label="标题",
                           inherit_from=["heading", "size_half_points"], value=None)
    source = SimpleNamespace(group_key="heading", item_key="size_half_points", label="标题通用字号", group_label="标题",
                             value=None, enabled=True, inherit_from=["body", "size_half_points"])

    value, note = runner.resolve_inherited_value(item, (item, source))

    assert value is None and note == "被继承的「标题·标题通用字号」自己也没有取值"
    assert runner.resolve_inherited_value(SimpleNamespace(inherit_from=None, value=None), ()) == (None, "")


def _sub_level_scheme(switch_value):
    """「二级及以下标题按正文口径检测」= switch_value 的方案：二级标题字号写「继承通用设置」，
    标题通用字号是三号、正文字号是四号。"""
    lv2 = sx.item("heading", "lv2_size", None, raw="继承通用设置", label="二级标题字号")
    lv2.inherit_from = ["heading", "size_half_points"]
    generic = sx.item("heading", "size_half_points", 32, raw="三号", label="标题通用字号")
    body = sx.item("body", "size_half_points", 28, raw="四号", label="正文字号")
    switch = sx.item("heading", "sub_levels_follow_body", switch_value, raw="是", label="二级及以下标题按正文口径检测")
    return lv2, generic, body, switch


@pytest.mark.parametrize("switch_value, expected, note", [(True, 28, "正文字号"), (False, 32, "标题通用字号")])
def test_sub_levels_follow_body_retargets_sub_level_items_to_the_body_item(switch_value, expected, note):
    lv2, generic, body, switch = _sub_level_scheme(switch_value)

    value, resolved_note = runner.resolve_inherited_value(lv2, (lv2, generic, body, switch))

    assert value == expected and note in resolved_note
    assert ("二级及以下标题按正文口径" in resolved_note) is switch_value


def test_level_one_items_keep_inheriting_from_the_heading_generic_item():
    lv1 = sx.item("heading", "lv1_size", None, raw="继承通用设置", label="一级标题字号")
    lv1.inherit_from = ["heading", "size_half_points"]
    _lv2, generic, body, switch = _sub_level_scheme(True)

    value, note = runner.resolve_inherited_value(lv1, (lv1, generic, body, switch))

    assert value == 32 and "标题通用字号" in note


def test_sub_levels_follow_body_switch_itself_is_disabled_or_off():
    lv2, generic, body, switch = _sub_level_scheme(True)
    switch.enabled = False

    assert runner.resolve_inherited_value(lv2, (lv2, generic, body, switch))[0] == 32
