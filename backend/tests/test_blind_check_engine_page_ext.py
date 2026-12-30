"""检查引擎的页面设置扩展（任务 14）：纸张方向 / 纸张大小 / 页边距上下限 / 装订线 / 页眉页脚边距 / 倒页 / 超链接 /
纸张底色 / 页码类 / 每页行数与每行字数。

每项都用构造样本判：合规通过、违规报出且要求值与实际值逐字段正确；多节文档逐节判、违规记录标明所在节。
纯内存拼 XML，不连库、不联网。要求值的机器值形态与 ``services/blind_check_values.py`` 同口径。"""

from __future__ import annotations

import pytest

from backend.services.blind_check_engine.types import (
    FAILED,
    NEEDS_CONFIRMATION,
    NOT_APPLICABLE,
    NOT_SUPPORTED,
    PASSED,
    SKIPPED,
)
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

MARGINS_25 = (1417, 1417, 1417, 1417, 851, 992, 0)
#: A3 纵向
SECT_A3 = fx.sect_pr(width=16838, height=23811, margins=MARGINS_25)
SECT_A4 = fx.sect_pr(margins=MARGINS_25)
BARE_SECT = '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/></w:sectPr>'  # 没有页边距设置
# 页眉页脚边距都写了、唯独没写装订线的节属性
SECT_NO_GUTTER = fx.sect_pr(margins=MARGINS_25).replace(' w:gutter="0"', "")


def page_item(item_key, value, **overrides):
    return sx.item("pagesetup", item_key, value, **overrides)


def judge(builder, tmp_path, item_key, value, **overrides):
    document, results = sx.load(builder, tmp_path)
    return sx.judge(document, results, page_item(item_key, value, **overrides))


def two_sections(first: str, second: str, **sample_kwargs):
    """两节的样本：第一节以带节属性的空段落结尾，第二节是文档最后一节。"""
    body = sx.structured_body(fx.text_p(sx.LONG)) + fx.p("", first) + fx.text_p(sx.LONG)
    return sx.sample(body, sect=second, **sample_kwargs)


# ---------------------------------------------------------------------------
# 纸张方向 / 纸张大小
# ---------------------------------------------------------------------------


class TestOrientation:
    def test_portrait_requirement_passes_on_portrait_pages(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "orientation", "portrait")

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert one.outcome.actual_summary == "纵向 100%（1节）"

    def test_second_section_in_landscape_is_reported_with_its_section(self, tmp_path):
        landscape = fx.sect_pr(width=16838, height=11906, margins=MARGINS_25)
        builder = two_sections(SECT_A4, landscape)

        one = judge(builder, tmp_path, "orientation", "portrait", raw="纸张方向为纵向", display="纵向")

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        # 节级记录：没有段序号与字符偏移，用节序号 + 位置标签定位
        assert violation.paragraph_index is None and violation.char_start is None
        assert violation.story == "main" and violation.section_index == 1 and violation.location_label == "第 2 节"
        assert violation.excerpt == "" and violation.actual_display == "横向"
        assert violation.actual_value == {"orientation": "landscape", "page_width_twips": 16838, "page_height_twips": 11906}
        assert violation.detail == "要求纸张方向为纵向；第 2 节实际是横向"
        assert outcome.actual_summary == "纵向 50%（1节） / 横向 50%（1节）"

    def test_landscape_requirement_passes_on_landscape_pages(self, tmp_path):
        landscape = fx.sect_pr(width=16838, height=11906, orient="landscape", margins=MARGINS_25)
        assert judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=landscape), tmp_path, "orientation", "landscape").outcome.status == PASSED

    def test_direction_follows_width_and_height_not_the_orient_attribute(self, tmp_path):
        """w:orient 写了横向、宽高却是纵向：Word 按宽高排，仍是纵向页。"""
        contradictory = fx.sect_pr(width=11906, height=16838, orient="landscape", margins=MARGINS_25)
        assert judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=contradictory), tmp_path, "orientation", "portrait").outcome.status == PASSED

    def test_section_without_page_size_needs_confirmation(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=""), tmp_path, "orientation", "portrait")

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()

    @pytest.mark.parametrize("value", ["纵向", "A4", True, 1, None])
    def test_unsupported_requirement_shapes(self, tmp_path, value):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "orientation", value)

        assert one.outcome.status in (NOT_SUPPORTED, SKIPPED)


class TestPaper:
    def test_a4_requirement_passes_on_a4_pages(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "paper", "A4")

        assert one.outcome.status == PASSED and one.outcome.actual_summary == "A4 100%（1节）"

    def test_second_section_on_a3_is_reported_with_its_section(self, tmp_path):
        one = judge(two_sections(SECT_A4, SECT_A3), tmp_path, "paper", "A4", raw="纸张大小为A4", display="A4")

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.section_index == 1 and violation.location_label == "第 2 节" and violation.excerpt == ""
        assert violation.actual_value == {"paper": "A3", "page_width_twips": 16838, "page_height_twips": 23811}
        assert violation.actual_display == "A3" and violation.detail == "要求纸张大小为A4；第 2 节实际是A3"
        assert outcome.actual_summary == "A4 50%（1节） / A3 50%（1节）"

    def test_unlisted_page_size_is_reported_with_its_dimensions(self, tmp_path):
        odd = fx.sect_pr(width=10000, height=14000, margins=MARGINS_25)
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=odd), tmp_path, "paper", "A4")

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and violation.actual_value["paper"] is None
        assert violation.actual_display == "其它尺寸（17.6×24.7厘米）"
        assert violation.detail == "要求纸张大小为A4；第 1 节实际是其它尺寸（17.6×24.7厘米）"

    def test_landscape_a4_is_still_a4(self, tmp_path):
        landscape_a4 = fx.sect_pr(width=16838, height=11906, margins=MARGINS_25)
        assert judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=landscape_a4), tmp_path, "paper", "A4").outcome.status == PASSED

    @pytest.mark.parametrize("value", ["a4", "B5纸", 4, True, {"name": "A4"}])
    def test_unsupported_requirement_shapes(self, tmp_path, value):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "paper", value)

        assert one.outcome.status in (NOT_SUPPORTED, SKIPPED)


# ---------------------------------------------------------------------------
# 页边距最小 / 最大允许值
# ---------------------------------------------------------------------------

# 上 1000 缇（1.76 厘米）、右 2.5、下 900 缇（1.59 厘米）、左 2.5 厘米
MARGINS_SOME_SMALL = (1000, 1417, 900, 1417, 851, 992, 0)
SECT_SOME_SMALL = fx.sect_pr(margins=MARGINS_SOME_SMALL)
SECT_ALL_2CM = fx.sect_pr(margins=(1134, 1134, 1134, 1134, 851, 992, 0))


class TestMarginBounds:
    def test_minimum_passes_when_every_margin_is_at_least_the_minimum(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=SECT_ALL_2CM), tmp_path, "margin_min_cm", 2.0)

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert one.outcome.actual_summary == "不小于要求 100%（1节）"

    def test_minimum_reports_each_margin_below_it_with_its_section(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=SECT_SOME_SMALL), tmp_path, "margin_min_cm", 2.0)

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.section_index == 0 and violation.location_label == "第 1 节" and violation.excerpt == ""
        assert violation.actual_display == "上边距1.76厘米、下边距1.59厘米"
        assert violation.actual_value["cm"] == {"margin_top": 1.7639, "margin_right": 2.4994, "margin_bottom": 1.5875, "margin_left": 2.4994}
        assert violation.actual_value["twips"] == {"margin_top": 1000, "margin_right": 1417, "margin_bottom": 900, "margin_left": 1417}
        assert violation.detail == "要求页边距不小于2厘米；第 1 节的上边距1.76厘米、下边距1.59厘米小于2厘米"
        assert outcome.actual_summary == "小于要求 100%（1节）"

    def test_maximum_reports_every_margin_above_it(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=SECT_A4), tmp_path, "margin_max_cm", 2.0)

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and one.outcome.violation_count == 1
        assert violation.actual_display == "上边距2.5厘米、右边距2.5厘米、下边距2.5厘米、左边距2.5厘米"
        assert violation.detail == "要求页边距不大于2厘米；第 1 节的上边距2.5厘米、右边距2.5厘米、下边距2.5厘米、左边距2.5厘米大于2厘米"

    def test_maximum_passes_when_every_margin_is_within_it(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=SECT_ALL_2CM), tmp_path, "margin_max_cm", 2.0)

        assert one.outcome.status == PASSED

    def test_second_section_below_the_minimum_is_reported_on_its_own(self, tmp_path):
        """两节：第一节合规、第二节上边距 1 厘米——只报第二节，记录标明节序号。"""
        small = fx.sect_pr(margins=(567, 1417, 1417, 1417, 851, 992, 0))

        one = judge(two_sections(SECT_A4, small), tmp_path, "margin_min_cm", 2.0, raw="页边距不小于2厘米", display="2厘米")

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.section_index == 1 and violation.location_label == "第 2 节"
        assert violation.actual_display == "上边距1厘米" and violation.actual_value["twips"]["margin_top"] == 567
        assert violation.detail == "要求页边距不小于2厘米；第 2 节的上边距1厘米小于2厘米"
        assert outcome.actual_summary == "不小于要求 50%（1节） / 小于要求 50%（1节）"

    def test_gutter_is_not_a_margin(self, tmp_path):
        with_gutter = fx.sect_pr(margins=(1134, 1134, 1134, 1134, 851, 992, 567))  # 另有 1 厘米装订线

        assert judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=with_gutter), tmp_path, "margin_max_cm", 2.0).outcome.status == PASSED

    @pytest.mark.parametrize("item_key", ["margin_min_cm", "margin_max_cm"])
    def test_zero_means_unlimited(self, tmp_path, item_key):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=SECT_SOME_SMALL), tmp_path, item_key, 0)

        assert one.outcome.status == NOT_APPLICABLE and "要求为 0（不限）" in one.outcome.coverage_note

    @pytest.mark.parametrize("item_key", ["margin_min_cm", "margin_max_cm"])
    @pytest.mark.parametrize("value", ["2厘米", True, {"min": 2, "max": 3}, [2]])
    def test_unsupported_requirement_shapes(self, tmp_path, item_key, value):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, item_key, value)

        assert one.outcome.status == NOT_SUPPORTED and "机器值" in one.outcome.coverage_note

    @pytest.mark.parametrize("item_key", ["margin_min_cm", "margin_max_cm"])
    def test_section_without_page_margins_needs_confirmation(self, tmp_path, item_key):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=BARE_SECT), tmp_path, item_key, 2.0)

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
        assert "节的页面设置缺失" in one.outcome.coverage_note


# ---------------------------------------------------------------------------
# 装订线 / 页眉边距 / 页脚边距
# ---------------------------------------------------------------------------


def sect_with_gutter(gutter: int) -> str:
    return fx.sect_pr(margins=(1417, 1417, 1417, 1417, 851, 992, gutter))


def sect_with(header: int = 851, footer: int = 992) -> str:
    return fx.sect_pr(margins=(1417, 1417, 1417, 1417, header, footer, 0))


class TestGutter:
    def test_range_requirement_passes_inside_the_range(self, tmp_path):
        required = {"min": 0.3, "max": 0.6}
        inside = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=sect_with_gutter(283)), tmp_path, "gutter_cm", required)

        assert inside.outcome.status == PASSED and inside.outcome.actual_summary == "0.5厘米 100%（1节）"

    def test_range_requirement_reports_a_gutter_above_and_below_it(self, tmp_path):
        required = {"min": 0.3, "max": 0.6}
        above = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=sect_with_gutter(400)), tmp_path, "gutter_cm", required)
        below = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=sect_with_gutter(0)), tmp_path, "gutter_cm", required)

        violation = above.outcome.violations[0]
        assert above.outcome.status == FAILED and violation.actual_display == "0.71厘米"
        assert violation.actual_value == {"cm": 0.7056, "twips": 400}
        assert violation.detail == "要求装订线宽度在0.3-0.6厘米范围内；第 1 节实际是0.71厘米"
        assert below.outcome.status == FAILED and below.outcome.violations[0].detail == "要求装订线宽度在0.3-0.6厘米范围内；第 1 节实际是0厘米"

    def test_single_number_is_a_maximum(self, tmp_path):
        """目录口径：装订线宽度「超出即提示」——单个数值按上限判。"""
        within = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=sect_with_gutter(283)), tmp_path, "gutter_cm", 0.5)
        over = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=sect_with_gutter(400)), tmp_path, "gutter_cm", 0.5)

        assert within.outcome.status == PASSED
        assert over.outcome.status == FAILED and over.outcome.violations[0].detail == "要求装订线宽度不超过0.5厘米；第 1 节实际是0.71厘米"

    def test_gutter_attribute_left_out_counts_as_zero(self, tmp_path):
        """写了页边距、没写装订线：Word 显示的装订线是 0。"""
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=SECT_NO_GUTTER), tmp_path, "gutter_cm", {"min": 0.3, "max": 0.6})

        assert one.outcome.status == FAILED and one.outcome.violations[0].actual_value == {"cm": 0.0, "twips": 0}

    def test_zero_means_unlimited(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=sect_with_gutter(567)), tmp_path, "gutter_cm", 0)

        assert one.outcome.status == NOT_APPLICABLE and "装订线宽度要求为 0（不限）" in one.outcome.coverage_note

    @pytest.mark.parametrize("value", ["0.5厘米", True, {"min": 0.6, "max": 0.3}, {"min": 0.3}, "0.3-0.6"])
    def test_unsupported_requirement_shapes(self, tmp_path, value):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "gutter_cm", value)

        assert one.outcome.status == NOT_SUPPORTED and "装订线宽度" in one.outcome.coverage_note

    def test_section_without_page_margins_needs_confirmation(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=BARE_SECT), tmp_path, "gutter_cm", 0.5)

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()


class TestHeaderFooterMargin:
    def test_header_and_footer_margins_are_judged_against_their_own_value(self, tmp_path):
        header = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=SECT_A4), tmp_path, "header_margin_cm", 1.5)
        footer = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=SECT_A4), tmp_path, "footer_margin_cm", 1.75)

        assert header.outcome.status == PASSED and header.outcome.actual_summary == "1.5厘米 100%（1节）"
        assert footer.outcome.status == PASSED and footer.outcome.actual_summary == "1.75厘米 100%（1节）"

    def test_second_section_with_another_footer_margin_is_reported_on_its_own(self, tmp_path):
        """两节：第一节页脚边距 1.75 厘米合规、第二节 1 厘米——只报第二节，记录标明节序号。"""
        small = sect_with(footer=567)

        one = judge(two_sections(SECT_A4, small), tmp_path, "footer_margin_cm", 1.75, raw="页脚距边界1.75厘米", display="1.75厘米")

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.section_index == 1 and violation.location_label == "第 2 节" and violation.excerpt == ""
        assert violation.actual_value == {"cm": 1.0001, "twips": 567} and violation.actual_display == "1厘米"
        assert violation.detail == "要求页脚边距为1.75厘米；第 2 节实际是1厘米"
        assert outcome.actual_summary == "1.75厘米 50%（1节） / 1厘米 50%（1节）"

    def test_header_margin_above_the_requirement_is_reported(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=sect_with(header=1134)), tmp_path, "header_margin_cm", 1.5)

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and violation.actual_display == "2厘米"
        assert violation.detail == "要求页眉边距为1.5厘米；第 1 节实际是2厘米"

    def test_range_requirement_covers_the_actual_value(self, tmp_path):
        required = {"min": 1.5, "max": 1.8}
        inside = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=SECT_A4), tmp_path, "header_margin_cm", required)
        outside = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=sect_with(header=567)), tmp_path, "header_margin_cm", required)

        assert inside.outcome.status == PASSED
        assert outside.outcome.status == FAILED
        assert outside.outcome.violations[0].detail == "要求页眉边距在1.5-1.8厘米范围内；第 1 节实际是1厘米"

    @pytest.mark.parametrize("item_key", ["header_margin_cm", "footer_margin_cm"])
    def test_zero_means_unlimited(self, tmp_path, item_key):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=sect_with(header=567, footer=567)), tmp_path, item_key, 0)

        assert one.outcome.status == NOT_APPLICABLE

    @pytest.mark.parametrize("item_key", ["header_margin_cm", "footer_margin_cm"])
    def test_section_without_page_margins_needs_confirmation(self, tmp_path, item_key):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=BARE_SECT), tmp_path, item_key, 1.5)

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()

    def test_unsupported_requirement_shapes(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "header_margin_cm", "1.5厘米")

        assert one.outcome.status == NOT_SUPPORTED


# ---------------------------------------------------------------------------
# 每页固定行数 / 每行固定字数（要分页信息）
# ---------------------------------------------------------------------------


class TestNeedsPagination:
    @pytest.mark.parametrize("item_key,label", [("lines_per_page", "每页固定行数"), ("chars_per_line", "每行固定字数")])
    def test_needs_confirmation_and_points_to_the_plugin(self, tmp_path, item_key, label):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, item_key, 28)

        outcome = one.outcome
        assert outcome.status == NEEDS_CONFIRMATION and outcome.violations == ()
        assert "需要分页信息，插件端补充（任务 32）" in outcome.coverage_note and "需人工确认" in outcome.coverage_note
        assert label in outcome.coverage_note

    def test_grid_settings_are_shown_for_reference(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "lines_per_page", 28)

        # 样本的节是 A4、上下边距 2.5 厘米、网格行距 312 缇：版心约 24.4 厘米 ÷ 0.55 厘米 ≈ 44 行
        assert one.outcome.actual_summary == "只指定行网格（每页约 44 行） 100%（1节）"

    @pytest.mark.parametrize("item_key", ["lines_per_page", "chars_per_line"])
    def test_zero_means_not_checked(self, tmp_path, item_key):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, item_key, 0)

        assert one.outcome.status == NOT_APPLICABLE and "要求为 0（不检查）" in one.outcome.coverage_note

    def test_unsupported_requirement_shapes(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "lines_per_page", "28行")

        assert one.outcome.status == NOT_SUPPORTED


# ---------------------------------------------------------------------------
# 不得出现倒页
# ---------------------------------------------------------------------------


def rotated_text_box(text: str, rotation: int = 10800000) -> str:
    """旋转过的浮动文本框（``rotation`` 是 DrawingML 的旋转角，1/60000 度；10800000 = 180°）。"""
    return fx.anchored_text_box(fx.text_p(text)).replace("<a:xfrm>", '<a:xfrm rot="%d">' % rotation, 1)


class TestNoRotatedPage:
    def test_text_box_rotated_by_180_degrees_is_a_violation(self, tmp_path):
        body = sx.structured_body(fx.text_p(sx.LONG), fx.p(fx.run(rotated_text_box("倒置的说明"))))

        one = judge(sx.sample(body), tmp_path, "no_rotated_page", True, raw="不得出现倒页")

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.story == "main" and violation.section_index == 0 and violation.paragraph_index == 3
        assert violation.char_start is None and violation.excerpt == ""
        assert violation.location_label == "第 3 段的文本框" and violation.actual_display == "旋转 180° 的文本框"
        assert violation.actual_value == {"kind": "text_box", "rotation_deg": 180.0, "name": "文本框 1", "story": "main"}
        assert violation.detail == "要求不得出现倒页；第 3 段的文本框被旋转了 180°（内容倒置）"
        assert outcome.actual_summary == "旋转 180° 的图形 1 个"
        assert "打印、装订后页面颠倒的情况读 docx 判不了" in outcome.coverage_note

    @pytest.mark.parametrize("rotation", [170 * 60000, 190 * 60000, 10800000 + 360 * 60000])
    def test_rotations_close_to_180_degrees_count_as_upside_down(self, tmp_path, rotation):
        body = sx.structured_body(fx.text_p(sx.LONG), fx.p(fx.run(rotated_text_box("倒置的说明", rotation))))

        assert judge(sx.sample(body), tmp_path, "no_rotated_page", True).outcome.status == FAILED

    def test_text_rotation_inside_a_text_box_counts_as_well(self, tmp_path):
        """正文旋转角写在 wps:bodyPr 上（文档模型自己读的那一个），同样算倒置。"""
        box = fx.anchored_text_box(fx.text_p("倒置的说明")).replace('wps:bodyPr rot="0"', 'wps:bodyPr rot="10800000"', 1)
        body = sx.structured_body(fx.text_p(sx.LONG), fx.p(fx.run(box)))

        one = judge(sx.sample(body), tmp_path, "no_rotated_page", True)

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and violation.actual_value["rotation_deg"] == 180.0

    def test_rotated_picture_is_a_violation(self, tmp_path):
        """图片自身的 a:xfrm 旋转角：文档模型没有建这一项，检查函数从源元素上补读。"""
        picture = fx.anchored_picture("rIdImg1", wrap="wrapSquare", behind_doc=False).replace("<a:xfrm>", '<a:xfrm rot="10800000">', 1)
        builder = sx.sample(sx.structured_body(fx.text_p(sx.LONG), fx.p(fx.run(picture))))
        builder.part("word/media/image1.png", fx.tiny_png(), "image/png")
        builder.relate("rIdImg1", "image", "media/image1.png")

        one = judge(builder, tmp_path, "no_rotated_page", True)

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and violation.actual_display == "旋转 180° 的图片"
        assert violation.location_label == "第 3 段的图片"

    @pytest.mark.parametrize("rotation", [0, 90 * 60000, 270 * 60000])
    def test_other_rotations_are_not_upside_down(self, tmp_path, rotation):
        """旋转 90° / 270° 是侧排（如表格里的竖排标签），不是倒页。"""
        body = sx.structured_body(fx.text_p(sx.LONG), fx.p(fx.run(rotated_text_box("侧排的说明", rotation))))

        one = judge(sx.sample(body), tmp_path, "no_rotated_page", True)

        assert one.outcome.status == PASSED and one.outcome.violations == ()

    def test_landscape_section_is_not_a_violation_but_is_noted(self, tmp_path):
        landscape = fx.sect_pr(width=16838, height=11906, margins=MARGINS_25)

        one = judge(two_sections(SECT_A4, landscape), tmp_path, "no_rotated_page", True)

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert "第 2 节是横向页面；横向页面本身不是倒页，未计违规" in one.outcome.coverage_note
        assert one.outcome.actual_summary == "没有旋转 180° 的图形"

    def test_picture_content_cannot_be_judged_so_pictures_need_confirmation(self, tmp_path):
        """图片自身是不是倒着扫进来的，读 docx 判不了：有图片而没有显式旋转时落需人工确认。"""
        body = sx.structured_body(fx.text_p(sx.LONG), fx.p(fx.run(fx.inline_picture("rIdImg1", name="证书.png"))))
        builder = sx.sample(body)
        builder.part("word/media/image1.png", fx.tiny_png(), "image/png")
        builder.relate("rIdImg1", "image", "media/image1.png")

        one = judge(builder, tmp_path, "no_rotated_page", True)

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
        assert "有 1 张图片（图片内容是否倒置读 docx 判不了）（判不准），需人工确认" in one.outcome.coverage_note

    def test_switch_off_means_not_checked(self, tmp_path):
        body = sx.structured_body(fx.text_p(sx.LONG), fx.p(fx.run(rotated_text_box("倒置的说明"))))

        one = judge(sx.sample(body), tmp_path, "no_rotated_page", False, raw="不得出现倒页")

        assert one.outcome.status == SKIPPED

    def test_machine_value_must_be_a_switch(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "no_rotated_page", "是")

        assert one.outcome.status == NOT_SUPPORTED and "开关" in one.outcome.coverage_note


# ---------------------------------------------------------------------------
# 不允许插入超链接
# ---------------------------------------------------------------------------

URL = "https://www.example-bidder.com"


def link_paragraph(rel_id: str, text: str) -> str:
    return fx.p(fx.r("前") + '<w:hyperlink r:id="%s">' % rel_id + fx.r(text) + "</w:hyperlink>" + fx.r("后"))


class TestNoHyperlink:
    def test_passes_when_the_document_has_no_hyperlink(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "no_hyperlink", True, raw="不允许插入超链接")

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert one.outcome.actual_summary == "文档里没有超链接"

    def test_external_link_is_one_violation_with_its_target_and_text(self, tmp_path):
        builder = sx.sample(sx.structured_body(fx.text_p(sx.LONG), link_paragraph("rIdLink1", "公司官网")))
        builder.relate("rIdLink1", "hyperlink", URL, external=True)

        one = judge(builder, tmp_path, "no_hyperlink", True)

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        # 正文里的链接：段序号 + 链接文字的字符区间
        assert violation.story == "main" and violation.section_index == 0 and violation.paragraph_index == 3
        assert violation.char_start == 1 and violation.char_end == 5
        assert violation.location_label == "第 3 段" and violation.excerpt == "公司官网"
        assert violation.actual_value == {"target": URL, "via_field": False, "story": "main", "part": None}
        assert violation.actual_display == "链接到 %s" % URL
        assert violation.detail == "要求不允许插入超链接；第 3 段的「公司官网」链接到 %s" % URL
        assert outcome.actual_summary == "超链接 1 处（1 处指向文档外部）"

    def test_hyperlink_field_counts_like_a_hyperlink_element(self, tmp_path):
        body = sx.structured_body(fx.text_p(sx.LONG), fx.p(fx.field(' HYPERLINK "%s" ' % URL, "点这里")))

        one = judge(sx.sample(body), tmp_path, "no_hyperlink", True)

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and violation.excerpt == "点这里"
        assert violation.actual_value["via_field"] is True and violation.actual_value["target"] == URL

    def test_link_inside_the_header_is_located_by_part(self, tmp_path):
        builder = sx.sample(
            sx.structured_body(fx.text_p(sx.LONG)),
            headers={"header1.xml": ("rIdH1", link_paragraph("rIdLink1", "公司官网"))},
            sect=fx.sect_pr(margins=MARGINS_25, headers={"default": "rIdH1"}),
        )
        builder.rels_for("word/header1.xml", ("rIdLink1", "hyperlink", URL, True))

        one = judge(builder, tmp_path, "no_hyperlink", True)

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and one.outcome.violation_count == 1
        assert violation.story == "header-1" and violation.paragraph_index is None and violation.char_start is None
        assert violation.location_label == "页眉（header1.xml）" and violation.excerpt == "公司官网"
        assert violation.detail == "要求不允许插入超链接；页眉（header1.xml）的「公司官网」链接到 %s" % URL

    def test_links_to_bookmarks_inside_the_document_are_noted_not_counted(self, tmp_path):
        """目录条目那种指向文档内书签的链接不离开文档，不算违规，但说明里写明处数。"""
        toc_entry = fx.p('<w:hyperlink w:anchor="_Toc1">' + fx.r("第一章 总则") + "</w:hyperlink>")

        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG), toc_entry)), tmp_path, "no_hyperlink", True)

        outcome = one.outcome
        assert outcome.status == PASSED and outcome.violations == ()
        assert outcome.actual_summary == "超链接 1 处、1 处指向文档内书签"
        assert outcome.coverage_note == "另有 1 处指向文档内书签的链接（如目录条目的跳转），不离开文档，未计违规"

    def test_link_without_target_needs_confirmation(self, tmp_path):
        """链接的关系在包里不存在：读不出指向，不能判通过。"""
        builder = sx.sample(sx.structured_body(fx.text_p(sx.LONG), link_paragraph("rIdMissing", "坏链接")))

        one = judge(builder, tmp_path, "no_hyperlink", True)

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()

    def test_switch_off_means_not_checked(self, tmp_path):
        builder = sx.sample(sx.structured_body(fx.text_p(sx.LONG), link_paragraph("rIdLink1", "公司官网")))
        builder.relate("rIdLink1", "hyperlink", URL, external=True)

        one = judge(builder, tmp_path, "no_hyperlink", False, raw="不允许插入超链接")

        assert one.outcome.status == SKIPPED

    def test_machine_value_must_be_a_switch(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "no_hyperlink", "是")

        assert one.outcome.status == NOT_SUPPORTED and "开关" in one.outcome.coverage_note


# ---------------------------------------------------------------------------
# 不允许设置纸张底色
# ---------------------------------------------------------------------------


def with_background(tmp_path, background: str, body: str = ""):
    builder = sx.sample(sx.structured_body(body or fx.text_p(sx.LONG)))
    builder.document(sx.structured_body(body or fx.text_p(sx.LONG)) + sx.SECT_25, preamble=background)
    return judge(builder, tmp_path, "no_page_color", True, raw="不允许设置纸张底色")


class TestNoPageColor:
    def test_passes_when_no_page_background_is_set(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "no_page_color", True)

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert one.outcome.actual_summary == "文档没有设置页面背景"

    def test_page_background_color_is_one_violation_for_the_whole_document(self, tmp_path):
        one = with_background(tmp_path, '<w:background w:color="FFF2CC"/>')

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.story == "main" and violation.section_index is None and violation.paragraph_index is None
        assert violation.location_label == "全文档" and violation.excerpt == ""
        assert violation.actual_value == {"rgb": "FFF2CC", "theme_color": None, "image_part": None, "display_background_shape": None}
        assert violation.actual_display == "页面底色 #FFF2CC"
        assert violation.detail == "要求不允许设置纸张底色；文档设置了页面底色 #FFF2CC"
        assert outcome.actual_summary == "设置了页面背景"

    def test_theme_background_color_is_a_violation_too(self, tmp_path):
        one = with_background(tmp_path, '<w:background w:themeColor="background2" w:themeShade="80"/>')

        assert one.outcome.status == FAILED and one.outcome.violations[0]
        assert "页面底色" in one.outcome.violations[0].actual_display

    def test_auto_background_is_not_a_color(self, tmp_path):
        one = with_background(tmp_path, '<w:background w:color="auto"/>')

        assert one.outcome.status == PASSED and one.outcome.violations == ()

    def test_large_shape_behind_the_text_needs_confirmation(self, tmp_path):
        """没有页面背景，但有一张衬在文字下方、大半页的图：可能是整页底图，不能判通过。"""
        big = fx.anchored_picture("rIdImg1", cx=6000000, cy=6000000, name="底图.png")
        builder = sx.sample(sx.structured_body(fx.text_p(sx.LONG), fx.p(fx.run(big))))
        builder.part("word/media/image1.png", fx.tiny_png(), "image/png")
        builder.relate("rIdImg1", "image", "media/image1.png")

        one = judge(builder, tmp_path, "no_page_color", True)

        outcome = one.outcome
        assert outcome.status == NEEDS_CONFIRMATION and outcome.violations == ()
        assert "有 1 个衬在文字下方的大图形（可能是整页底色 / 底图）" in outcome.coverage_note

    def test_switch_off_means_not_checked(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "no_page_color", False, raw="不允许设置纸张底色")

        assert one.outcome.status == SKIPPED

    def test_machine_value_must_be_a_switch(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "no_page_color", "是")

        assert one.outcome.status == NOT_SUPPORTED and "开关" in one.outcome.coverage_note


# ---------------------------------------------------------------------------
# 页码类
# ---------------------------------------------------------------------------

PAGE_FIELD = fx.field(" PAGE  \\* MERGEFORMAT", "12")


def sect_with_footer(pg_num: str = "", variant: str = "default", title_pg: bool = False) -> str:
    return fx.sect_pr(margins=MARGINS_25, footers={variant: "rIdF1"}, title_pg=title_pg, pg_num=pg_num)


def with_footer(footer_body, **sect_kwargs) -> object:
    """带页脚部件的样本：页脚内容自定，第一节（默认页）引用它。"""
    return sx.sample(
        sx.structured_body(fx.text_p(sx.LONG)), footers={"footer1.xml": ("rIdF1", footer_body)},
        sect=sect_with_footer(**sect_kwargs),
    )


class TestNoPageNumber:
    def test_passes_when_the_document_has_no_page_number(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "no_page_number", True, raw="不允许设置页码")

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert one.outcome.actual_summary == "文档里没有页码域"

    def test_page_number_in_the_footer_is_one_violation_with_the_footer_text(self, tmp_path):
        one = judge(with_footer(fx.p([fx.r("第 "), PAGE_FIELD, fx.r(" 页")])), tmp_path, "no_page_number", True)

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        # 页脚里的记录：没有段序号与字符偏移，用来源故事 + 节 + 部件内段序定位，摘录是页脚里读到的文字
        assert violation.story == "footer-1" and violation.section_index == 0 and violation.paragraph_index is None
        assert violation.char_start is None and violation.location_label == "页脚第 1 段（第 1 节）"
        assert violation.excerpt == "第 12 页"
        assert violation.actual_value == {"sections": [0], "part": "word/footer1.xml", "field": "PAGE  \\* MERGEFORMAT", "text": "第 12 页"}
        assert violation.actual_display == "「第 12 页」"
        assert violation.detail == "要求不允许设置页码；第 1 节有页码域「第 12 页」"
        assert outcome.actual_summary == "页码域 1 处"

    def test_second_section_sharing_the_footer_is_one_record_naming_both_sections(self, tmp_path):
        """同一个页脚部件被两节引用：页码改一次就好，记一条、位置写明两节。"""
        first = sect_with_footer()
        second = fx.sect_pr(margins=(567, 1417, 1417, 1417, 851, 992, 0), footers={"default": "rIdF1"})
        builder = two_sections(first, second, footers={"footer1.xml": ("rIdF1", fx.p(PAGE_FIELD))})

        one = judge(builder, tmp_path, "no_page_number", True)

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.section_index == 0 and violation.location_label == "页脚第 1 段（第 1–2 节）"
        assert violation.actual_value["sections"] == [0, 1] and violation.detail == "要求不允许设置页码；第 1–2 节有页码域「12」"

    def test_simple_field_counts_as_a_page_number(self, tmp_path):
        one = judge(with_footer(fx.p(fx.simple_field(" PAGE ", "3"))), tmp_path, "no_page_number", True)

        assert one.outcome.status == FAILED and one.outcome.violations[0].excerpt == "3"

    def test_first_page_footer_counts_only_when_title_page_is_enabled(self, tmp_path):
        off = judge(with_footer(fx.p(PAGE_FIELD), variant="first", title_pg=False), tmp_path, "no_page_number", True)
        on = judge(with_footer(fx.p(PAGE_FIELD), variant="first", title_pg=True), tmp_path, "no_page_number", True)

        assert off.outcome.status == PASSED
        assert on.outcome.status == FAILED and on.outcome.violations[0].location_label == "首页页脚第 1 段（第 1 节）"

    def test_page_number_typed_in_the_body_counts(self, tmp_path):
        body = sx.structured_body(fx.text_p(sx.LONG), fx.p([fx.r("第 "), PAGE_FIELD, fx.r(" 页")]))

        one = judge(sx.sample(body), tmp_path, "no_page_number", True)

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and violation.story == "main" and violation.paragraph_index == 3
        assert violation.char_start == 2 and violation.char_end == 4 and violation.location_label == "第 3 段"

    def test_switch_off_means_not_checked(self, tmp_path):
        one = judge(with_footer(fx.p(PAGE_FIELD)), tmp_path, "no_page_number", False, raw="不允许设置页码")

        assert one.outcome.status == SKIPPED


class TestPageNumArabic:
    def test_passes_when_no_format_is_set_anywhere(self, tmp_path):
        one = judge(with_footer(fx.p(PAGE_FIELD)), tmp_path, "page_num_arabic", True, raw="页码必须为阿拉伯数字")

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert one.outcome.actual_summary == "阿拉伯数字（1、2、3） 100%（1处）"

    def test_roman_switch_in_the_field_is_a_violation(self, tmp_path):
        """域格式例一：域代码里写了 \\* ROMAN。"""
        roman = fx.field(" PAGE  \\* ROMAN \\* MERGEFORMAT ", "XII")

        one = judge(with_footer(fx.p(roman)), tmp_path, "page_num_arabic", True)

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.story == "footer-1" and violation.section_index == 0 and violation.location_label == "页脚第 1 段（第 1 节）"
        assert violation.excerpt == "XII" and violation.actual_display == "大写罗马数字（Ⅰ、Ⅱ、Ⅲ）"
        assert violation.actual_value == {
            "format": "upperRoman", "source": "域代码指定", "field": "PAGE  \\* ROMAN \\* MERGEFORMAT", "sections": [0],
        }
        assert violation.detail == "要求页码为阿拉伯数字；第 1 节的页码格式是大写罗马数字（Ⅰ、Ⅱ、Ⅲ）（域代码指定）"

    def test_arabic_switch_in_the_field_passes_even_when_the_section_says_otherwise(self, tmp_path):
        one = judge(with_footer(fx.p(fx.field(" PAGE  \\* Arabic ", "7")), pg_num='w:fmt="upperRoman"'), tmp_path, "page_num_arabic", True)

        assert one.outcome.status == PASSED

    def test_section_page_number_format_is_used_when_the_field_has_no_switch(self, tmp_path):
        """域格式例二：域代码没有数字格式开关，页码格式跟随节的设置（这里是小写罗马数字）。"""
        one = judge(with_footer(fx.p(PAGE_FIELD), pg_num='w:fmt="lowerRoman"'), tmp_path, "page_num_arabic", True)

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and violation.actual_display == "小写罗马数字（ⅰ、ⅱ）"
        assert violation.actual_value == {
            "format": "lowerRoman", "source": "节的页码格式设置", "field": "PAGE  \\* MERGEFORMAT", "sections": [0],
        }
        assert violation.detail == "要求页码为阿拉伯数字；第 1 节的页码格式是小写罗马数字（ⅰ、ⅱ）（节的页码格式设置）"

    def test_second_section_with_another_format_is_reported_on_its_own(self, tmp_path):
        """两节共用一个页脚：第一节十进制合规，第二节设成大写罗马数字——只报第二节，记录标明节序号。"""
        first = sect_with_footer()
        second = fx.sect_pr(margins=MARGINS_25, footers={"default": "rIdF1"}, pg_num='w:fmt="upperRoman"')
        builder = two_sections(first, second, footers={"footer1.xml": ("rIdF1", fx.p(PAGE_FIELD))})

        one = judge(builder, tmp_path, "page_num_arabic", True)

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.section_index == 1 and violation.location_label == "页脚第 1 段（第 2 节）"
        assert violation.actual_value["format"] == "upperRoman" and violation.excerpt == "12"
        assert violation.detail == "要求页码为阿拉伯数字；第 2 节的页码格式是大写罗马数字（Ⅰ、Ⅱ、Ⅲ）（节的页码格式设置）"
        assert outcome.actual_summary == "阿拉伯数字（1、2、3） 50%（1处） / 大写罗马数字（Ⅰ、Ⅱ、Ⅲ） 50%（1处）"

    def test_unknown_format_switch_needs_confirmation(self, tmp_path):
        one = judge(with_footer(fx.p(fx.field(" PAGE  \\* SOMETHING ", "7"))), tmp_path, "page_num_arabic", True)

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
        assert "格式判不准" in one.outcome.coverage_note

    def test_document_without_page_number_is_not_applicable(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "page_num_arabic", True)

        assert one.outcome.status == NOT_APPLICABLE and "文档里没有页码域" in one.outcome.coverage_note

    def test_switch_off_means_not_checked(self, tmp_path):
        one = judge(with_footer(fx.p(fx.field(" PAGE  \\* ROMAN ", "XII"))), tmp_path, "page_num_arabic", False)

        assert one.outcome.status == SKIPPED


class TestPageNumContinuous:
    def test_passes_when_no_section_restarts_numbering(self, tmp_path):
        builder = two_sections(sect_with_footer(), sect_with_footer(), footers={"footer1.xml": ("rIdF1", fx.p(PAGE_FIELD))})

        one = judge(builder, tmp_path, "page_num_continuous", True, raw="页码须连续")

        assert one.outcome.status == PASSED and one.outcome.actual_summary == "共 2 节，页码未重新编号"

    def test_second_section_restarting_at_one_is_a_violation_on_that_section(self, tmp_path):
        first = sect_with_footer()
        second = fx.sect_pr(margins=MARGINS_25, footers={"default": "rIdF1"}, pg_num='w:start="1"')
        builder = two_sections(first, second, footers={"footer1.xml": ("rIdF1", fx.p(PAGE_FIELD))})

        one = judge(builder, tmp_path, "page_num_continuous", True, raw="页码须连续")

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.story == "main" and violation.section_index == 1 and violation.location_label == "第 2 节"
        assert violation.excerpt == "" and violation.actual_value == {"start": 1} and violation.actual_display == "从 1 开始编号"
        assert violation.detail == "要求页码连续；第 2 节的页码重新从 1 开始编号（没有续前节）"
        assert outcome.actual_summary == "共 2 节，1 节重新编号"

    def test_first_section_starting_from_another_number_is_a_violation(self, tmp_path):
        one = judge(with_footer(fx.p(PAGE_FIELD), pg_num='w:start="5"'), tmp_path, "page_num_continuous", True)

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and violation.section_index == 0
        assert violation.detail == "要求页码连续；第 1 节的页码从 5 开始（没有续前节）"

    def test_first_section_starting_from_one_is_fine(self, tmp_path):
        one = judge(with_footer(fx.p(PAGE_FIELD), pg_num='w:start="1"'), tmp_path, "page_num_continuous", True)

        assert one.outcome.status == PASSED

    def test_document_without_page_number_is_not_applicable(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG)), sect=fx.sect_pr(margins=MARGINS_25, pg_num='w:start="1"')),
                    tmp_path, "page_num_continuous", True)

        assert one.outcome.status == NOT_APPLICABLE


class TestPageNumAlign:
    CENTERED = fx.p(PAGE_FIELD, '<w:jc w:val="center"/>')

    def test_centered_page_number_passes_a_center_requirement(self, tmp_path):
        one = judge(with_footer(self.CENTERED), tmp_path, "page_num_align", "center", raw="页码居中", display="居中")

        assert one.outcome.status == PASSED and one.outcome.actual_summary == "居中 100%（1处）"

    def test_right_aligned_page_number_fails_a_center_requirement(self, tmp_path):
        right = fx.p(PAGE_FIELD, '<w:jc w:val="right"/>')

        one = judge(with_footer(right), tmp_path, "page_num_align", "center")

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.story == "footer-1" and violation.section_index == 0 and violation.location_label == "页脚第 1 段（第 1 节）"
        assert violation.excerpt == "12" and violation.actual_display == "右对齐"
        assert violation.actual_value == {"alignment": "right", "implicit": False}
        assert violation.detail == "要求页码居中；第 1 节的页码实际是右对齐"

    def test_alignment_without_explicit_setting_is_left(self, tmp_path):
        one = judge(with_footer(fx.p(PAGE_FIELD)), tmp_path, "page_num_align", "center")

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and violation.actual_display == "左对齐（未显式设置）"
        assert violation.actual_value == {"alignment": None, "implicit": True}

    def test_alignment_from_a_paragraph_style_counts(self, tmp_path):
        """对齐写在页脚段落用的样式里（有效格式），不是直接格式。"""
        styles = sx.HEADING_STYLES + (
            '<w:style w:type="paragraph" w:styleId="FooterStyle"><w:name w:val="footer"/><w:basedOn w:val="Normal"/>'
            '<w:pPr><w:jc w:val="right"/></w:pPr></w:style>'
        )
        builder = sx.sample(
            sx.structured_body(fx.text_p(sx.LONG)), styles=styles,
            footers={"footer1.xml": ("rIdF1", fx.p(PAGE_FIELD, '<w:pStyle w:val="FooterStyle"/>'))}, sect=sect_with_footer(),
        )

        one = judge(builder, tmp_path, "page_num_align", "right")

        assert one.outcome.status == PASSED and one.outcome.actual_summary == "右对齐 100%（1处）"

    def test_page_number_positioned_by_a_tab_stop_needs_confirmation(self, tmp_path):
        """页码前面有制表符：位置由制表位决定，读不出最终落在哪儿。"""
        tabbed = fx.p([fx.run("<w:tab/>"), PAGE_FIELD])

        one = judge(with_footer(tabbed), tmp_path, "page_num_align", "center")

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
        assert "对齐方式判不准" in one.outcome.coverage_note

    def test_justified_paragraph_needs_confirmation(self, tmp_path):
        one = judge(with_footer(fx.p(PAGE_FIELD, '<w:jc w:val="both"/>')), tmp_path, "page_num_align", "left")

        assert one.outcome.status == NEEDS_CONFIRMATION

    @pytest.mark.parametrize("value", ["居中", "justify", True, None])
    def test_unsupported_requirement_shapes(self, tmp_path, value):
        one = judge(with_footer(self.CENTERED), tmp_path, "page_num_align", value)

        assert one.outcome.status in (NOT_SUPPORTED, SKIPPED)

    def test_document_without_page_number_is_not_applicable(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "page_num_align", "center")

        assert one.outcome.status == NOT_APPLICABLE


class TestPageNumSize:
    def test_page_number_in_the_required_size_passes(self, tmp_path):
        small = fx.field(" PAGE ", "12", result_props=sx.SIZE_21)
        one = judge(with_footer(fx.p(small)), tmp_path, "page_num_size", 21, raw="页码五号", display="五号（10.5磅）")

        assert one.outcome.status == PASSED and one.outcome.actual_summary == "五号（10.5磅） 100%（1处）"

    def test_page_number_in_another_size_is_reported_with_both_sizes(self, tmp_path):
        one = judge(with_footer(fx.p(PAGE_FIELD)), tmp_path, "page_num_size", 21)

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.story == "footer-1" and violation.section_index == 0 and violation.location_label == "页脚第 1 段（第 1 节）"
        assert violation.excerpt == "12" and violation.actual_display == "四号（14磅）"
        assert violation.actual_value == {"size_half_points": [28]}
        assert violation.detail == "要求页码字号五号（10.5磅）；第 1 节的页码实际是四号（14磅）"

    def test_size_set_on_the_paragraph_mark_is_used_when_the_field_has_no_result_text(self, tmp_path):
        """域没有缓存结果（只有域代码）：字号取域代码所在 run 的字符格式。"""
        code_only = fx.run('<w:fldChar w:fldCharType="begin"/>', sx.SIZE_21) + fx.run('<w:instrText xml:space="preserve"> PAGE </w:instrText>') \
            + fx.run('<w:fldChar w:fldCharType="separate"/>', sx.SIZE_21) + fx.run('<w:fldChar w:fldCharType="end"/>', sx.SIZE_21)

        one = judge(with_footer(fx.p(code_only)), tmp_path, "page_num_size", 21)

        assert one.outcome.status == PASSED

    def test_zero_means_not_checked(self, tmp_path):
        one = judge(with_footer(fx.p(PAGE_FIELD)), tmp_path, "page_num_size", 0)

        assert one.outcome.status == NOT_APPLICABLE

    @pytest.mark.parametrize("value", ["五号", "21磅", True, {"min": 21, "max": 28}])
    def test_unsupported_requirement_shapes(self, tmp_path, value):
        one = judge(with_footer(fx.p(PAGE_FIELD)), tmp_path, "page_num_size", value)

        assert one.outcome.status == NOT_SUPPORTED and "页码字号" in one.outcome.coverage_note

    def test_document_without_page_number_is_not_applicable(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "page_num_size", 21)

        assert one.outcome.status == NOT_APPLICABLE


class TestPageNumFont:
    def test_page_number_in_the_required_east_asian_font_passes(self, tmp_path):
        one = judge(with_footer(fx.p(PAGE_FIELD)), tmp_path, "page_num_font", ["宋体"], raw="页码宋体", display="宋体")

        assert one.outcome.status == PASSED and one.outcome.actual_summary == "宋体 100%（1处）"

    def test_page_number_in_another_font_is_reported_with_both_font_names(self, tmp_path):
        one = judge(with_footer(fx.p(PAGE_FIELD)), tmp_path, "page_num_font", ["黑体"], raw="页码黑体", display="黑体")

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.story == "footer-1" and violation.section_index == 0 and violation.location_label == "页脚第 1 段（第 1 节）"
        assert violation.excerpt == "12" and violation.actual_display == "宋体"
        # 西文字体只记录、不参与判定（「字体」按东亚字体槽位判，与正文字体项同一口径）
        assert violation.actual_value == {"fonts": ["宋体"], "west_fonts": ["Times New Roman"]}
        assert violation.detail == "要求页码字体为黑体；第 1 节的页码实际是宋体"

    def test_font_alias_in_the_requirement_matches(self, tmp_path):
        heiti = fx.p(fx.field(" PAGE ", "12", result_props='<w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="黑体"/>'))

        one = judge(with_footer(heiti), tmp_path, "page_num_font", ["黑体"])

        assert one.outcome.status == PASSED and one.outcome.actual_summary == "黑体 100%（1处）"

    def test_page_number_without_any_font_information_needs_confirmation(self, tmp_path):
        """没有样式部件、文档默认值的文档：页码的字体读不出来，不判通过。"""
        builder = sx.sample(
            sx.structured_body(fx.text_p(sx.LONG)), styles="", doc_defaults="", with_theme=False,
            footers={"footer1.xml": ("rIdF1", fx.p(PAGE_FIELD))}, sect=sect_with_footer(),
        )

        one = judge(builder, tmp_path, "page_num_font", ["宋体"])

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
        assert "字体判不准" in one.outcome.coverage_note

    @pytest.mark.parametrize("value", ["宋体", "宋体、黑体", [], [""], {"font": "宋体"}])
    def test_unsupported_requirement_shapes(self, tmp_path, value):
        one = judge(with_footer(fx.p(PAGE_FIELD)), tmp_path, "page_num_font", value)

        assert one.outcome.status == NOT_SUPPORTED and "页码字体" in one.outcome.coverage_note

    def test_document_without_page_number_is_not_applicable(self, tmp_path):
        one = judge(sx.sample(sx.structured_body(fx.text_p(sx.LONG))), tmp_path, "page_num_font", ["宋体"])

        assert one.outcome.status == NOT_APPLICABLE


# ---------------------------------------------------------------------------
# 登记表：18 项都能由引擎按 (分组, 检测项) 找到检查函数
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("item_key", [
    "orientation", "paper", "margin_min_cm", "margin_max_cm", "gutter_cm", "header_margin_cm", "footer_margin_cm",
    "no_hyperlink", "no_page_color", "page_num_arabic", "no_page_number", "page_num_align", "page_num_size",
    "page_num_font", "page_num_continuous", "no_rotated_page", "lines_per_page", "chars_per_line",
])
def test_every_item_of_task_14_is_registered(item_key):
    from backend.services.blind_check_engine.registry import check_spec

    assert check_spec("pagesetup", item_key) is not None
