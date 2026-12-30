"""检查引擎的标题类检查（正文字体 / 正文字号之外的另两项文字类：标题通用字体、标题通用字号）。

范围 = 归 ``heading`` 且高 / 中置信的段落（各级标题）；判定口径与正文字体 / 字号相同（东亚字体、全部可见字符）。
每项都用构造样本判：合规通过、违规报出且要求值与实际值正确。纯内存拼 XML，不连库、不联网。"""

from __future__ import annotations

import pytest

from backend.services.blind_check_engine.types import FAILED, NOT_APPLICABLE, PASSED
from backend.services.blind_check_engine.types import NEEDS_CONFIRMATION
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

H1 = "第一章 总则"
H2 = "第一节 项目概况"
# 字号按全部可见字符计（空格也算）：「第一章 总则」6 个字、「第一节 项目概况」8 个字；
# 字体只数用东亚字体显示的字符（空格不算）：5 个、7 个
H1_CHARS, H2_CHARS = 6, 8
H1_CJK, H2_CJK = 5, 7


def heading(level: int, text: str, run_props: str = "") -> str:
    return fx.text_run_p(text, run_props, '<w:pStyle w:val="Heading%d"/>' % level)


def sample(*paragraphs: str, **options):
    return sx.sample("".join(paragraphs), **options)


class TestHeadingFont:
    def test_passes_when_every_heading_level_uses_the_required_east_asian_font(self, tmp_path):
        document, results = sx.load(sample(heading(1, H1), heading(1, H1), fx.text_p(sx.LONG)), tmp_path)
        assert results.indices_of("heading") == (1, 2)

        one = sx.judge(document, results, sx.item("heading", "font_names", ["黑体"]))

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert one.outcome.actual_summary == "黑体 100%（{}字）".format(2 * H1_CJK)

    def test_reports_each_heading_level_whose_font_differs(self, tmp_path):
        document, results = sx.load(sample(heading(1, H1), heading(2, H2), fx.text_p(sx.LONG)), tmp_path)

        one = sx.judge(document, results, sx.item("heading", "font_names", ["黑体"], raw="标题采用黑体"))

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        # 第 2 段是二级标题（样式写的是宋体）
        assert violation.paragraph_index == 2 and (violation.char_start, violation.char_end) == (0, H2_CHARS)
        assert violation.location_label == "第 2 段" and violation.excerpt == H2
        assert violation.actual_value == [{"font": "宋体", "chars": H2_CJK, "spans": [[0, H2_CHARS]]}]
        assert violation.actual_display == "宋体 %d 字" % H2_CJK
        assert violation.detail == "要求黑体；本段有 %d 个字不是：宋体 %d 字" % (H2_CJK, H2_CJK)
        # 概况按东亚字符数：宋体 7 个、黑体 5 个，数量多的排前面
        assert outcome.actual_summary == "宋体 58%（7字） / 黑体 42%（5字）"

    def test_several_allowed_fonts_cover_different_heading_levels(self, tmp_path):
        document, results = sx.load(sample(heading(1, H1), heading(2, H2), fx.text_p(sx.LONG)), tmp_path)

        one = sx.judge(document, results, sx.item("heading", "font_names", ["黑体", "宋体"]))

        assert one.outcome.status == PASSED

    def test_run_inside_a_heading_with_another_font_is_reported_with_its_span(self, tmp_path):
        """标题里有一截换了字体：只报那一截（区间落在换字体的 run 上）。"""
        mixed = fx.p([fx.r(H1[:3]), fx.r(H1[3:], sx.FONT_KAI)], '<w:pStyle w:val="Heading1"/>')
        document, results = sx.load(sample(mixed, fx.text_p(sx.LONG)), tmp_path)

        one = sx.judge(document, results, sx.item("heading", "font_names", ["黑体"]))

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        # 「第一章」3 个字是黑体；「 总则」里的「总则」2 个字是楷体（空格不算东亚字符）
        assert (violation.char_start, violation.char_end) == (4, 6)
        assert violation.actual_value == [{"font": "楷体", "chars": 2, "spans": [[4, 6]]}]
        assert violation.detail == "要求黑体；本段有 2 个字不是：楷体 2 字"

    def test_body_paragraphs_are_outside_the_heading_scope(self, tmp_path):
        document, results = sx.load(sample(heading(1, H1), fx.text_run_p(sx.LONG, sx.FONT_HEI)), tmp_path)

        one = sx.judge(document, results, sx.item("heading", "font_names", ["黑体"]))

        assert one.outcome.status == PASSED
        assert one.outcome.actual_summary == "黑体 100%（{}字）".format(H1_CJK)

    def test_heading_style_inside_a_table_cell_is_not_a_document_heading(self, tmp_path):
        cell = fx.tc(fx.text_run_p("表内标题", sx.FONT_SONG, '<w:pStyle w:val="Heading1"/>'))
        table = fx.table([fx.tr(cell)], '<w:tblW w:w="0" w:type="auto"/>', [4000])
        document, results = sx.load(sample(heading(1, H1), fx.text_p(sx.LONG), table), tmp_path)
        assert results.indices_of("heading") == (1,) and results.indices_of("table_text") == (3,)

        one = sx.judge(document, results, sx.item("heading", "font_names", ["黑体"]))

        assert one.outcome.status == PASSED

    def test_heading_font_that_cannot_be_resolved_needs_confirmation(self, tmp_path):
        """标题的东亚字体走主题、文档却没有主题部件：解析不出来——不能判通过。"""
        theme_heading = sx.heading_style(1, run_props='<w:rFonts w:eastAsiaTheme="majorEastAsia"/>')
        document, results = sx.load(sample(heading(1, H1), fx.text_p(sx.LONG), styles=theme_heading, with_theme=False), tmp_path)

        one = sx.judge(document, results, sx.item("heading", "font_names", ["黑体"]))

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
        assert "判不准" in one.outcome.coverage_note

    def test_headings_without_east_asian_text_are_not_applicable(self, tmp_path):
        document, results = sx.load(sample(heading(1, "Introduction"), fx.text_p(sx.LONG)), tmp_path)

        one = sx.judge(document, results, sx.item("heading", "font_names", ["黑体"]))

        assert one.outcome.status == NOT_APPLICABLE and "没有可检查的对象" in one.outcome.coverage_note


class TestHeadingSize:
    def test_passes_when_every_heading_has_the_required_size(self, tmp_path):
        document, results = sx.load(sample(heading(1, H1), heading(1, H1), fx.text_p(sx.LONG)), tmp_path)

        one = sx.judge(document, results, sx.item("heading", "size_half_points", 32, raw="标题为三号", display="三号（16磅）"))

        assert one.outcome.status == PASSED
        assert one.outcome.actual_summary == "三号（16磅） 100%（{}字）".format(2 * H1_CHARS)

    def test_reports_each_heading_whose_size_differs(self, tmp_path):
        """一级标题三号（32 半磅）、二级标题四号（28 半磅）：要求三号时二级标题不合规。"""
        document, results = sx.load(sample(heading(1, H1), heading(2, H2), fx.text_p(sx.LONG)), tmp_path)

        one = sx.judge(document, results, sx.item("heading", "size_half_points", 32, raw="标题为三号", display="三号（16磅）"))

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.paragraph_index == 2 and (violation.char_start, violation.char_end) == (0, H2_CHARS)
        # 要求值（半磅 32 = 三号）与实际值（半磅 28 = 四号）都对得上
        assert violation.actual_value == [{"half_points": 28, "chars": H2_CHARS, "spans": [[0, H2_CHARS]]}]
        assert violation.actual_display == "四号（14磅） %d 字" % H2_CHARS
        assert violation.detail == "要求三号（16磅）；本段有 %d 个字不是：四号（14磅） %d 字" % (H2_CHARS, H2_CHARS)

    def test_requiring_the_smaller_size_reports_the_larger_heading(self, tmp_path):
        document, results = sx.load(sample(heading(1, H1), heading(2, H2), fx.text_p(sx.LONG)), tmp_path)

        one = sx.judge(document, results, sx.item("heading", "size_half_points", 28))

        outcome = one.outcome
        assert outcome.violation_count == 1
        assert outcome.violations[0].paragraph_index == 1
        assert outcome.violations[0].actual_value == [{"half_points": 32, "chars": H1_CHARS, "spans": [[0, H1_CHARS]]}]

    def test_run_inside_a_heading_with_another_size_is_reported_with_its_span(self, tmp_path):
        """同一段标题里两种字号：换过字号的那个 run 报出来，区间只落在它上面。"""
        mixed = fx.p([fx.r(H1[:4]), fx.r(H1[4:], sx.SIZE_21)], '<w:pStyle w:val="Heading1"/>')
        document, results = sx.load(sample(mixed, fx.text_p(sx.LONG)), tmp_path)

        one = sx.judge(document, results, sx.item("heading", "size_half_points", 32))

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert (violation.char_start, violation.char_end) == (4, 6)
        assert violation.actual_value == [{"half_points": 21, "chars": 2, "spans": [[4, 6]]}]

    def test_body_paragraphs_are_outside_the_heading_scope(self, tmp_path):
        document, results = sx.load(sample(heading(1, H1), fx.text_run_p(sx.LONG, sx.SIZE_21)), tmp_path)

        one = sx.judge(document, results, sx.item("heading", "size_half_points", 32))

        assert one.outcome.status == PASSED
        assert one.outcome.actual_summary == "三号（16磅） 100%（{}字）".format(H1_CHARS)
