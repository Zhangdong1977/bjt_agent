"""检查引擎的标题层级与分级格式（任务 15，checks_heading）：一至七级的字体 / 字号 / 对齐 / 缩进、标题通用对齐 / 缩进 / 行距、
标题级数与大纲级别、每章另起一页、标题空格、识别方式的开关，以及继承取值的解析。

每项都用构造样本判：合规通过、违规报出且要求值与实际值逐字段正确。纯内存拼 XML，不连库、不联网。
继承解析走引擎的正式口径（``runner.evaluate_item(..., items=同一方案的全部检查项)``）。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from backend.services.blind_check_engine import checks_heading as ch
from backend.services.blind_check_engine.types import (
    FAILED,
    NEEDS_CONFIRMATION,
    NOT_APPLICABLE,
    PASSED,
    SKIPPED,
    finalize,
)
from backend.services.blind_check_engine.runner import evaluate_item
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

#: 七级标题各自的东亚字体与字号（半磅）：互不相同，逐级断言时一眼能看出拿错了哪一级
LEVEL_FONTS = ("黑体", "宋体", "楷体", "黑体", "宋体", "楷体", "黑体")
LEVEL_SIZES = (32, 30, 28, 26, 24, 21, 18)
FONT_XML = {"黑体": sx.FONT_HEI, "宋体": sx.FONT_SONG, "楷体": sx.FONT_KAI}
#: 七级标题的文字（各 6 个字，不带编号，免得归类的手工编号线索插进来）
HEADING_TEXTS = ("项目总体概述", "项目背景说明", "建设目标概述", "总体目标说明", "任务分解说明", "需求调研说明", "现状梳理说明")
H = HEADING_TEXTS
LEVEL_NAMES = ("", "一级标题", "二级标题", "三级标题", "四级标题", "五级标题", "六级标题", "七级标题")


def sz(half_points: int) -> str:
    return '<w:sz w:val="%d"/><w:szCs w:val="%d"/>' % (half_points, half_points)


#: 标题 1–7 样式，各带自己的字体与字号
SEVEN_STYLES = "".join(sx.heading_style(level, run_props=FONT_XML[LEVEL_FONTS[level - 1]] + sz(LEVEL_SIZES[level - 1])) for level in range(1, 8))


def heading(level: int, text: str, run_props: str = "", para_props: str = "") -> str:
    return fx.text_run_p(text, run_props, '<w:pStyle w:val="Heading%d"/>%s' % (level, para_props))


def seven_level_body(*, levels=tuple(range(1, 8))) -> str:
    """每个级别的标题后面跟一段正文。"""
    return "".join(heading(level, H[level - 1]) + fx.text_p(sx.LONG) for level in levels)


def seven_level_document(tmp_path, **options):
    return sx.load(sx.sample(seven_level_body(**options), styles=SEVEN_STYLES), tmp_path)


def judge(document, results, item_key: str, value, *, items=None, **overrides):
    check_item = sx.item("heading", item_key, value, **overrides)
    all_items = [check_item] if items is None else list(items) + [check_item]
    return evaluate_item(document, results, check_item, warnings=document.warnings, items=all_items)


# ---------------------------------------------------------------------------
# 一至七级的覆盖设置：逐级验证字体与字号
# ---------------------------------------------------------------------------


class TestSevenLevels:
    def test_seven_heading_levels_are_all_recognised_with_their_own_level(self, tmp_path):
        document, results = seven_level_document(tmp_path)

        assert [c.level for c in results.main if c.category == "heading" and c.confidence != "low"] == list(range(1, 8))

    @pytest.mark.parametrize("level", range(1, 8))
    def test_each_level_passes_with_its_own_font(self, tmp_path, level):
        document, results = seven_level_document(tmp_path)

        one = judge(document, results, "lv%d_font" % level, [LEVEL_FONTS[level - 1]])

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert one.outcome.actual_summary == "%s 100%%（6字）" % LEVEL_FONTS[level - 1]

    @pytest.mark.parametrize("level", range(1, 8))
    def test_each_level_passes_with_its_own_size(self, tmp_path, level):
        document, results = seven_level_document(tmp_path)

        one = judge(document, results, "lv%d_size" % level, LEVEL_SIZES[level - 1])

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert one.outcome.actual_summary == "%s 100%%（6字）" % _size_label(LEVEL_SIZES[level - 1])

    @pytest.mark.parametrize("level", range(1, 8))
    def test_each_level_reports_a_font_that_belongs_to_another_level(self, tmp_path, level):
        """要求的是别的级别的字体：只报这一级的标题段，位置与实际值都对。"""
        document, results = seven_level_document(tmp_path)
        other = LEVEL_FONTS[level % 7]  # 下一级的字体；七级的下一级绕回一级，与本级相同时换成楷体
        if other == LEVEL_FONTS[level - 1]:
            other = "楷体"

        one = judge(document, results, "lv%d_font" % level, [other])

        outcome = one.outcome
        paragraph_index = 2 * level - 1  # 每级标题后面跟一段正文：N 级标题是第 2N−1 段
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.paragraph_index == paragraph_index and (violation.char_start, violation.char_end) == (0, 6)
        assert violation.location_label == "第 %d 段" % paragraph_index and violation.excerpt == H[level - 1]
        assert violation.actual_value == [{"font": LEVEL_FONTS[level - 1], "chars": 6, "spans": [[0, 6]]}]
        assert violation.detail == "要求%s用%s；本段有 6 个字不是：%s 6 字" % (LEVEL_NAMES[level], other, LEVEL_FONTS[level - 1])

    def test_a_level_that_the_document_does_not_have_is_not_applicable(self, tmp_path):
        document, results = seven_level_document(tmp_path, levels=(1, 2, 3))

        for key, value in (("lv4_font", ["黑体"]), ("lv7_size", 32), ("lv5_align", "left"), ("lv6_indent_chars", 0)):
            one = judge(document, results, key, value)
            assert one.outcome.status == NOT_APPLICABLE, key
            assert "没有可判定的" in one.outcome.coverage_note and "本项没有可检查的对象" in one.outcome.coverage_note

    def test_mixed_runs_inside_a_heading_are_reported_with_their_spans(self, tmp_path):
        body = heading(1, H[0]) + fx.p([fx.r(H[1][:2], sz(24)), fx.r(H[1][2:], sz(30))], '<w:pStyle w:val="Heading2"/>') + fx.text_p(sx.LONG)
        document, results = sx.load(sx.sample(body, styles=SEVEN_STYLES), tmp_path)

        one = judge(document, results, "lv2_size", 30)

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and one.outcome.violation_count == 1
        assert (violation.char_start, violation.char_end) == (0, 2)
        assert violation.actual_value == [{"half_points": 24, "chars": 2, "spans": [[0, 2]]}]
        assert violation.detail == "要求二级标题%s；本段有 2 个字不是：%s 2 字" % (_size_label(30), _size_label(24))


def _size_label(half_points: int) -> str:
    from backend.services.blind_check_engine.measure import size_label

    return size_label(half_points)


# ---------------------------------------------------------------------------
# 分级对齐与缩进（含样式继承）
# ---------------------------------------------------------------------------


class TestLevelAlignAndIndent:
    def test_level_alignment_from_direct_formatting_passes_and_fails(self, tmp_path):
        centered = heading(1, H[0], para_props='<w:jc w:val="center"/>') + fx.text_p(sx.LONG) + heading(2, H[1])
        document, results = sx.load(sx.sample(centered, styles=sx.HEADING_STYLES), tmp_path)

        assert judge(document, results, "lv1_align", "center").outcome.status == PASSED
        one = judge(document, results, "lv1_align", "left")
        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and one.outcome.violation_count == 1
        assert violation.paragraph_index == 1
        assert violation.actual_value == {"align": "center"} and violation.actual_display == "居中"
        assert violation.detail == "要求左对齐；本段实际是居中"

    def test_level_alignment_brought_by_the_style_counts(self, tmp_path):
        styles = (sx.heading_style(1, run_props=sx.FONT_HEI + sz(32)).replace(
            '<w:outlineLvl w:val="0"/>', '<w:jc w:val="center"/><w:outlineLvl w:val="0"/>')) + sx.heading_style(2)
        body = heading(1, H[0]) + fx.text_p(sx.LONG) + heading(2, H[1])
        document, results = sx.load(sx.sample(body, styles=styles), tmp_path)
        assert document.paragraphs[0].props.alignment == "center"  # 对齐来自样式，段落自己没写

        one = judge(document, results, "lv1_align", "left")

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and violation.actual_value == {"align": "center"}
        assert judge(document, results, "lv1_align", "center").outcome.status == PASSED

    def test_level_indent_accepts_the_catalog_option_string_and_a_number(self, tmp_path):
        indented = heading(2, H[1], para_props='<w:ind w:firstLineChars="200" w:firstLine="560"/>')
        body = heading(1, H[0]) + indented + fx.text_p(sx.LONG) + heading(3, H[2])
        document, results = sx.load(sx.sample(body, styles=SEVEN_STYLES), tmp_path)

        assert judge(document, results, "lv2_indent_chars", "2").outcome.status == PASSED
        assert judge(document, results, "lv2_indent_chars", 2).outcome.status == PASSED
        one = judge(document, results, "lv2_indent_chars", 0)
        assert one.outcome.status == FAILED and one.outcome.violation_count == 1
        violation = one.outcome.violations[0]
        assert violation.paragraph_index == 2
        assert violation.actual_value == {"chars": 2.0, "twips": 560, "basis": "chars", "hanging": False}
        assert violation.actual_display == "首行缩进 2字符"
        assert violation.detail == "要求二级标题首行缩进0字符；本段实际是首行缩进 2字符"
        # 没有缩进的三级标题不在本项范围内；一级标题没有缩进，要求 0 时通过
        assert judge(document, results, "lv1_indent_chars", 0).outcome.status == PASSED

    def test_an_unsupported_requirement_shape_is_not_supported(self, tmp_path):
        document, results = sx.load(sx.sample(heading(1, H[0]) + fx.text_p(sx.LONG) + heading(2, H[1])), tmp_path)

        assert judge(document, results, "lv1_align", "justify").outcome.status == "not_supported"
        assert judge(document, results, "lv1_font", "黑体").outcome.status == "not_supported"
        assert judge(document, results, "lv1_size", "三号").outcome.status == "not_supported"
        assert judge(document, results, "lv1_indent_chars", "2厘米").outcome.status == "not_supported"


# ---------------------------------------------------------------------------
# 标题通用项：对齐 / 缩进 / 行距
# ---------------------------------------------------------------------------


class TestGenericHeadingItems:
    def test_heading_align_covers_every_level(self, tmp_path):
        body = heading(1, H[0], para_props='<w:jc w:val="center"/>') + fx.text_p(sx.LONG) + heading(2, H[1])
        document, results = sx.load(sx.sample(body), tmp_path)

        one = judge(document, results, "align", "left")

        assert one.outcome.status == FAILED and one.outcome.violation_count == 1
        assert one.outcome.violations[0].paragraph_index == 1
        assert one.outcome.actual_summary == "居中 50%（1段） / 左对齐 50%（1段）"
        assert judge(document, results, "align", "center").outcome.status == FAILED  # 二级标题是左对齐

    def test_heading_indent_chars_accepts_a_range(self, tmp_path):
        body = heading(1, H[0], para_props='<w:ind w:firstLineChars="200" w:firstLine="560"/>') + fx.text_p(sx.LONG) + heading(2, H[1])
        document, results = sx.load(sx.sample(body), tmp_path)

        one = judge(document, results, "indent_chars", {"min": 1, "max": 2})

        assert one.outcome.status == FAILED and one.outcome.violation_count == 1
        assert one.outcome.violations[0].paragraph_index == 3
        assert one.outcome.violations[0].detail == "要求标题首行缩进1字符至2字符；本段实际是无首行缩进"
        assert judge(document, results, "indent_chars", "0").outcome.status == FAILED

    def test_heading_line_spacing_follows_the_effective_paragraph_format(self, tmp_path):
        spaced = heading(1, H[0], para_props=sx.LINE_SINGLE) + heading(2, H[1])
        document, results = sx.load(sx.sample(spaced + fx.text_p(sx.LONG)), tmp_path)

        one = judge(document, results, "line_spacing_pt", {"rule": "exact", "pt": 25.0})

        assert one.outcome.status == FAILED and one.outcome.violation_count == 1
        violation = one.outcome.violations[0]
        assert violation.paragraph_index == 1 and violation.actual_value == {"rule": "single"}
        assert violation.actual_display == "单倍行距"
        assert violation.detail == "要求标题固定值25磅；本段实际是单倍行距"
        assert judge(document, results, "line_spacing_pt", {"rule": "single"}).outcome.status == FAILED


# ---------------------------------------------------------------------------
# 继承取值的解析（引擎正式口径：runner.evaluate_item 带上同一方案的全部检查项）
# ---------------------------------------------------------------------------


def two_level_document(tmp_path):
    """一级标题黑体三号、二级标题宋体四号（文档默认字号）。"""
    body = heading(1, H[0]) + heading(2, H[1]) + fx.text_p(sx.LONG)
    return sx.load(sx.sample(body), tmp_path)


class TestInheritedValues:
    def test_inherit_is_resolved_from_the_generic_item_when_it_has_a_value(self, tmp_path):
        document, results = two_level_document(tmp_path)
        generic = sx.item("heading", "size_half_points", 28, label="标题通用字号")

        one = judge(document, results, "lv2_size", None, items=[generic], raw="（空）", display="继承通用设置",
                    inherit_from=["heading", "size_half_points"])

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert one.outcome.coverage_note == "取值按「标题·标题通用字号」"
        assert one.outcome.actual_summary == "四号（14磅） 100%（6字）"

    def test_the_resolved_value_is_what_gets_compared(self, tmp_path):
        document, results = two_level_document(tmp_path)
        generic = sx.item("heading", "size_half_points", 32, label="标题通用字号")

        one = judge(document, results, "lv2_size", None, items=[generic], inherit_from=["heading", "size_half_points"])

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and one.outcome.violation_count == 1
        assert violation.paragraph_index == 2
        assert violation.actual_value == [{"half_points": 28, "chars": 6, "spans": [[0, 6]]}]
        assert violation.detail == "要求二级标题三号（16磅）；本段有 6 个字不是：四号（14磅） 6 字"
        assert one.outcome.coverage_note == "取值按「标题·标题通用字号」"

    @pytest.mark.parametrize(
        "others, expected",
        [
            ([], "方案里没有"),
            ([sx.item("heading", "size_half_points", 28, enabled=False)], "已停用"),
            ([sx.item("heading", "size_half_points", None)], "自己也没有取值"),
        ],
        ids=["missing", "disabled", "empty"],
    )
    def test_an_inheritance_that_cannot_be_resolved_needs_confirmation_and_names_the_missing_item(self, tmp_path, others, expected):
        document, results = two_level_document(tmp_path)

        one = judge(document, results, "lv2_size", None, items=others, inherit_from=["heading", "size_half_points"])

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
        assert expected in one.outcome.coverage_note and "未检查，需人工确认" in one.outcome.coverage_note

    def test_without_the_other_items_an_inherited_item_is_treated_as_unset(self, tmp_path):
        document, results = two_level_document(tmp_path)

        one = judge(document, results, "lv2_size", None, inherit_from=["heading", "size_half_points"])

        assert one.outcome.status == NEEDS_CONFIRMATION and "方案里没有" in one.outcome.coverage_note

    def test_explicit_same_as_body_resolves_from_the_body_item(self, tmp_path):
        centered = heading(1, H[0]) + heading(2, H[1], para_props='<w:jc w:val="center"/>') + fx.text_p(sx.LONG)
        document, results = sx.load(sx.sample(centered), tmp_path)
        body_align = sx.item("body", "align", "left", label="正文对齐方式")

        one = judge(document, results, "lv2_align", None, items=[body_align], display="同正文", inherit_from=["body", "align"])

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and violation.actual_value == {"align": "center"}
        assert violation.detail == "要求左对齐；本段实际是居中"
        assert one.outcome.coverage_note == "取值按「正文·正文对齐方式」"


class TestInheritTarget:
    """``inherit_target`` 与调度器 ``resolve_inherited_value`` 的规则一致：「二级及以下标题按正文口径检测」开启后，
    二至七级的字号 / 字体 / 对齐留空时改按正文项，缩进不改向，一级不受影响。"""

    @staticmethod
    def _scheme(follows_body, enabled=True):
        return [{"group_key": "heading", "item_key": "sub_levels_follow_body", "value": follows_body, "enabled": enabled}]

    def _item(self, item_key, inherit_from):
        return sx.item("heading", item_key, None, inherit_from=list(inherit_from) if inherit_from else None)

    def test_switch_off_keeps_the_generic_item(self):
        item = self._item("lv2_size", ("heading", "size_half_points"))  # 规范化给留空的分级项写的就是这个目标
        assert ch.inherit_target(("heading", "lv2_size"), item, self._scheme(False)) == ("heading", "size_half_points")
        assert ch.inherit_target(("heading", "lv5_align"), self._item("lv5_align", ("heading", "align")), []) == ("heading", "align")

    def test_switch_on_sends_size_font_and_align_of_level_two_and_above_to_the_body_item(self):
        on = self._scheme(True)
        assert ch.inherit_target(("heading", "lv2_size"), self._item("lv2_size", ("heading", "size_half_points")), on) == ("body", "size_half_points")
        assert ch.inherit_target(("heading", "lv7_align"), self._item("lv7_align", ("heading", "align")), on) == ("body", "align")
        assert ch.inherit_target(("heading", "lv4_font"), self._item("lv4_font", ("heading", "font_names")), on) == ("body", "font_names")

    def test_switch_on_leaves_level_one_and_indent_on_the_generic_item(self):
        on = self._scheme(True)
        assert ch.inherit_target(("heading", "lv1_size"), self._item("lv1_size", ("heading", "size_half_points")), on) == ("heading", "size_half_points")
        assert ch.inherit_target(("heading", "lv3_indent_chars"), self._item("lv3_indent_chars", ("heading", "indent_chars")), on) == ("heading", "indent_chars")

    def test_a_same_as_body_target_written_on_the_item_is_kept_regardless_of_the_switch(self):
        item = self._item("lv1_align", ("body", "align"))
        assert ch.inherit_target(("heading", "lv1_align"), item, self._scheme(False)) == ("body", "align")

    def test_items_that_cannot_inherit_have_no_target_and_a_disabled_switch_does_not_count(self):
        assert ch.inherit_target(("heading", "lv1_must_bold"), self._item("lv1_must_bold", None), self._scheme(True)) is None
        assert ch.inherit_target(("heading", "align"), self._item("align", None), self._scheme(True)) is None
        off = self._scheme(True, enabled=False)
        assert ch.inherit_target(("heading", "lv2_size"), self._item("lv2_size", ("heading", "size_half_points")), off) == ("heading", "size_half_points")

    def test_the_runner_resolves_a_blank_level_item_from_the_body_item_when_the_switch_is_on(self, tmp_path):
        document, results = two_level_document(tmp_path)  # 二级标题宋体四号
        body_size = sx.item("body", "size_half_points", 32, label="正文字号")
        switch = sx.item("heading", "sub_levels_follow_body", True)
        blank = sx.item("heading", "lv2_size", None, display="继承通用设置", inherit_from=["heading", "size_half_points"])

        one = evaluate_item(document, results, blank, warnings=document.warnings, items=[switch, body_size, blank])

        assert one.outcome.status == FAILED and one.outcome.violations[0].actual_value == [{"half_points": 28, "chars": 6, "spans": [[0, 6]]}]
        assert one.outcome.coverage_note == "取值按「正文·正文字号」（二级及以下标题按正文口径）"


# ---------------------------------------------------------------------------
# 标题级数与大纲级别
# ---------------------------------------------------------------------------


class TestLevelsAndOutline:
    def test_max_levels_reports_every_heading_beyond_the_limit(self, tmp_path):
        document, results = seven_level_document(tmp_path)

        one = judge(document, results, "max_levels", 3)

        assert one.outcome.status == FAILED and one.outcome.violation_count == 4
        assert [violation.paragraph_index for violation in one.outcome.violations] == [7, 9, 11, 13]
        violation = one.outcome.violations[0]
        assert violation.actual_value == {"level": 4} and violation.actual_display == "四级标题"
        assert violation.detail == "要求标题不超过 3 级；本段是四级标题，超出 1 级"
        assert one.outcome.actual_summary == "文档里出现 1–7 级标题（共 7 段），超出 3 级的 4 段"

    def test_max_levels_passes_within_the_limit(self, tmp_path):
        document, results = seven_level_document(tmp_path)

        one = judge(document, results, "max_levels", 7)

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert judge(document, results, "max_levels", "三级").outcome.status == "not_supported"

    def test_outline_levels_pass_when_the_headings_carry_an_outline_level(self, tmp_path):
        document, results = seven_level_document(tmp_path)

        assert judge(document, results, "min_outline_levels", 2).outcome.status == PASSED
        assert judge(document, results, "min_outline_levels", 8).outcome.status == PASSED
        assert judge(document, results, "require_outline_level", True).outcome.status == PASSED
        assert judge(document, results, "min_outline_levels", 0).outcome.status == NOT_APPLICABLE
        assert judge(document, results, "require_outline_level", False).outcome.status == SKIPPED

    def test_a_heading_without_an_outline_level_is_reported(self, tmp_path):
        document, results = seven_level_document(tmp_path, levels=(1, 2))
        # 把第 2 段（正文）说成一级标题：它是可靠标题，但段落本身没有大纲级别
        crafted = replace(results, main=(results.main[0], replace(results.main[1], category="heading", level=1, confidence="high")) + results.main[2:])
        check_item = sx.item("heading", "min_outline_levels", 1)

        one = evaluate_item(document, crafted, check_item, items=[check_item])

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and one.outcome.violation_count == 1
        assert violation.paragraph_index == 2
        assert violation.actual_value == {"level": 1, "outline_level": None}
        assert violation.actual_display == "一级标题未设置大纲级别"
        assert violation.detail == "要求前 1 级标题设置大纲级别；本段是一级标题，没有设置大纲级别"
        # 只要求一级标题时，没有大纲级别的二级标题不在范围内
        crafted2 = replace(results, main=(results.main[0], replace(results.main[1], category="heading", level=2, confidence="high")) + results.main[2:])
        one2 = evaluate_item(document, crafted2, check_item, items=[check_item])
        assert one2.outcome.status == PASSED


# ---------------------------------------------------------------------------
# 识别方式的开关、每章另起一页、标题空格
# ---------------------------------------------------------------------------

BREAK_PARAGRAPH = fx.p(fx.run('<w:br w:type="page"/>'))


class TestSwitches:
    def test_no_word_heading_style_reports_paragraphs_marked_by_word(self, tmp_path):
        body = heading(1, H[0]) + fx.text_p(sx.LONG) + fx.text_run_p("带大纲级别的正文", "", '<w:outlineLvl w:val="2"/>') + heading(2, H[1])
        document, results = sx.load(sx.sample(body), tmp_path)

        one = judge(document, results, "no_word_heading_style", True)

        assert one.outcome.status == FAILED and one.outcome.violation_count == 3
        first = one.outcome.violations[0]
        assert first.paragraph_index == 1 and first.actual_value == {"word_heading_mark": True}
        assert first.actual_display == "套用了 Word 标题样式「heading 1」"
        assert first.detail == "要求不得用 Word 标题样式或大纲级别标记标题；本段套用了 Word 标题样式「heading 1」"
        assert one.outcome.violations[1].actual_display == "设置了 Word 大纲 3 级"
        assert one.outcome.actual_summary == "正文里共 4 段，用 Word 标题样式或大纲级别标记的 3 段"

    def test_no_word_heading_style_without_any_marked_paragraph_is_not_applicable(self, tmp_path):
        body = fx.text_p("第一章 总则") + fx.text_p(sx.LONG) + fx.text_p("1.1 项目概况") + fx.text_p(sx.LONG)
        document, results = sx.load(sx.sample(body, styles=""), tmp_path)

        one = judge(document, results, "no_word_heading_style", True)

        assert one.outcome.status == NOT_APPLICABLE and one.outcome.violations == ()
        assert "没有套用 Word 内置标题样式" in one.outcome.coverage_note and "共看了 4 段" in one.outcome.coverage_note
        assert judge(document, results, "no_word_heading_style", False).outcome.status == SKIPPED

    def test_detect_by_style_does_not_change_the_scope_and_is_not_applicable(self, tmp_path):
        document, results = two_level_document(tmp_path)

        one = judge(document, results, "detect_by_style", True)

        assert one.outcome.status == NOT_APPLICABLE
        assert "本开关开启后标题范围不变" in one.outcome.coverage_note and "认出 2 段" in one.outcome.coverage_note
        assert judge(document, results, "detect_by_style", False).outcome.status == SKIPPED

    def test_sub_levels_follow_body_only_explains_how_it_changes_inheritance(self, tmp_path):
        document, results = two_level_document(tmp_path)

        one = judge(document, results, "sub_levels_follow_body", True)

        assert one.outcome.status == NOT_APPLICABLE
        assert "按方案里「正文字号」「正文字体」「正文对齐方式」检测" in one.outcome.coverage_note
        assert "缩进不随正文" in one.outcome.coverage_note
        assert judge(document, results, "sub_levels_follow_body", False).outcome.status == SKIPPED

    def test_short_line_detect_flags_short_punctuation_free_body_lines_for_confirmation(self, tmp_path):
        body = heading(1, H[0]) + fx.text_p(sx.LONG) + fx.text_p("特此声明") + fx.text_p(sx.LONG) + heading(2, H[1])
        document, results = sx.load(sx.sample(body), tmp_path)

        one = judge(document, results, "short_line_detect", True)

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
        assert one.outcome.actual_summary == "正文里有 1 段像短行标题（未按标题检查）"
        assert "「特此声明」" in one.outcome.coverage_note and "需人工确认" in one.outcome.coverage_note
        # 只有符号、编号或一个字的短行不算线索
        assert ch._looks_like_short_heading("……") is False and ch._looks_like_short_heading("表-16") is False
        assert ch._looks_like_short_heading("特此声明") and ch._looks_like_short_heading("附件")

    def test_short_line_detect_without_candidates_is_not_applicable(self, tmp_path):
        document, results = two_level_document(tmp_path)

        one = judge(document, results, "short_line_detect", True)

        assert one.outcome.status == NOT_APPLICABLE and "没有疑似漏认的短行标题" in one.outcome.coverage_note
        assert judge(document, results, "short_line_detect", False).outcome.status == SKIPPED


class TestChapterNewPage:
    def test_a_break_before_each_chapter_passes(self, tmp_path):
        body = heading(1, "第一章 总则") + fx.text_p(sx.LONG) + BREAK_PARAGRAPH + heading(1, "第二章 范围", para_props="<w:pageBreakBefore/>")
        body += fx.text_p(sx.LONG) + BREAK_PARAGRAPH + fx.text_p("") + heading(1, "第三章 方法") + fx.text_p(sx.LONG) + heading(2, H[1])
        document, results = sx.load(sx.sample(body), tmp_path)

        one = judge(document, results, "chapter_new_page", True)

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert one.outcome.actual_summary == "共 3 个一级标题，没有另起一页的 0 个"

    def test_a_chapter_that_follows_text_directly_is_reported(self, tmp_path):
        body = heading(1, "第一章 总则") + fx.text_p(sx.LONG) + heading(1, "第二章 范围") + fx.text_p(sx.LONG) + heading(2, H[1])
        document, results = sx.load(sx.sample(body), tmp_path)

        one = judge(document, results, "chapter_new_page", True)

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and one.outcome.violation_count == 1
        assert violation.paragraph_index == 3
        assert violation.actual_value == {"page_break_before": False} and violation.actual_display == "没有另起一页"
        assert violation.detail == "要求每章另起一页；本章标题前没有分页符、分节符，也没有设置「段前分页」"
        assert one.outcome.actual_summary == "共 2 个一级标题，没有另起一页的 1 个"

    def test_a_chapter_after_a_section_break_passes_and_a_document_without_chapters_is_not_applicable(self, tmp_path):
        section_end = fx.p(fx.r("上一节最后一段"), sx.SECT_25)  # 段落级分节符：上一节到这段为止
        body = fx.text_p(sx.LONG) + section_end + heading(1, "第一章 总则") + fx.text_p(sx.LONG) + heading(2, H[1])
        document, results = sx.load(sx.sample(body), tmp_path)
        assert document.paragraphs[1].ends_section

        assert judge(document, results, "chapter_new_page", True).outcome.status == PASSED

        document, results = sx.load(sx.sample(heading(2, H[1]) + fx.text_p(sx.LONG) + heading(3, H[2]) + fx.text_p(sx.LONG), styles=SEVEN_STYLES), tmp_path)
        one = judge(document, results, "chapter_new_page", True)
        assert one.outcome.status == NOT_APPLICABLE and "没有可判定的一级标题" in one.outcome.coverage_note


class TestHeadingNoSpaces:
    def test_spaces_inside_a_heading_are_reported_with_their_spans(self, tmp_path):
        body = heading(1, "第一章  总则") + fx.text_p(sx.LONG) + heading(2, "第二节\u3000项目概况") + fx.text_p(sx.LONG) + heading(3, "无空格标题")
        document, results = sx.load(sx.sample(body, styles=SEVEN_STYLES), tmp_path)

        one = judge(document, results, "no_spaces", True)

        assert one.outcome.status == FAILED and one.outcome.violation_count == 2
        first, second = one.outcome.violations
        assert first.paragraph_index == 1 and (first.char_start, first.char_end) == (3, 5)
        assert first.actual_value == [{"kind": "半角空格", "char": " ", "chars": 2, "spans": [[3, 5]]}]
        assert first.actual_display == "半角空格 2 个"
        assert first.detail == "要求标题不得有空格；本段有 半角空格 2 个（共 1 处）"
        assert second.paragraph_index == 3 and second.actual_value == [{"kind": "全角空格", "char": "\u3000", "chars": 1, "spans": [[3, 4]]}]
        assert one.outcome.actual_summary == "有空格 67%（2段） / 无空格 33%（1段）"

    def test_headings_without_spaces_pass(self, tmp_path):
        document, results = two_level_document(tmp_path)

        one = judge(document, results, "no_spaces", True)

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert judge(document, results, "no_spaces", False).outcome.status == SKIPPED


# ---------------------------------------------------------------------------
# 降级：没有可靠标题、没有样式部件
# ---------------------------------------------------------------------------


class TestDegradation:
    @pytest.mark.parametrize("item_key, value", [("lv1_font", ["黑体"]), ("align", "left"), ("max_levels", 3), ("chapter_new_page", True)])
    def test_without_reliable_headings_heading_items_need_confirmation(self, tmp_path, item_key, value):
        manual = fx.text_p("第一章 总则") + fx.text_p(sx.LONG) + fx.text_p("1.1 项目概况") + fx.text_p(sx.LONG)
        document, results = sx.load(sx.sample(manual, styles=""), tmp_path)
        assert results.indices_of("heading") == ()

        one = judge(document, results, item_key, value)

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
        assert "标题类检查项需人工确认" in one.outcome.coverage_note

    def test_an_empty_document_never_passes_a_heading_item(self, tmp_path):
        document, results = sx.load(sx.sample(""), tmp_path)

        one = judge(document, results, "lv3_size", 24)

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.actual_summary == "未检查"

    def test_a_document_without_a_style_part_is_not_passed_even_without_violations(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.document(heading(1, "第一章 总则") + fx.text_p(sx.LONG) + fx.text_p("1.1 项目概况") + fx.sect_pr())
        document, results = sx.load(builder, tmp_path)
        assert any("没有样式部件" in warning for warning in document.warnings)

        one = judge(document, results, "no_word_heading_style", True)

        assert one.outcome.status != PASSED
