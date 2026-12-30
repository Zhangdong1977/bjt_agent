"""检查引擎的文字类检查（services/blind_check_engine/checks_text.py）：正文字体 / 正文字号 / 正文颜色、
标题通用字体 / 标题通用字号、行距。每项都用构造样本判：合规文档通过、违规文档报出且要求值与实际值正确。
纯内存拼 XML，不连库、不联网。"""

from __future__ import annotations

import pytest

from backend.services.blind_check_engine.types import FAILED, NEEDS_CONFIRMATION, NOT_APPLICABLE, NOT_SUPPORTED, PASSED
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

HEI_RUN = fx.r("本项目的", sx.FONT_HEI)  # 黑体的 4 个字


def body(*paragraphs: str) -> str:
    return sx.structured_body(*paragraphs)


# ---------------------------------------------------------------------------
# 正文字体
# ---------------------------------------------------------------------------


class TestBodyFont:
    def test_passes_when_every_body_paragraph_uses_the_required_east_asian_font(self, tmp_path):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG), fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, sx.item("body", "font_names", ["宋体"]))

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert one.outcome.actual_summary == "宋体 100%（{}字）".format(2 * len(sx.LONG))

    def test_reports_each_paragraph_with_other_east_asian_fonts(self, tmp_path):
        mixed = fx.p([HEI_RUN, fx.r("工期十二个月。")])
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG), mixed, fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, sx.item("body", "font_names", ["宋体"]))

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1 and outcome.truncated is False
        violation = outcome.violations[0]
        # 混排段是第 3 段（标题 1 段、正文 2 段）：违规文字只有前 4 个字
        assert violation.paragraph_index == 3 and violation.story == "main" and violation.section_index == 0
        assert violation.char_start == 0 and violation.char_end == 4
        assert violation.location_label == "第 3 段" and violation.excerpt == "本项目的工期十二个月。"
        assert violation.actual_value == [{"font": "黑体", "chars": 4, "spans": [[0, 4]]}]
        assert violation.actual_display == "黑体 4 字"
        assert violation.detail == "要求宋体；本段有 4 个字不是：黑体 4 字"
        # 概况按东亚字符数占比
        total = 2 * len(sx.LONG) + 11
        assert outcome.actual_summary == "宋体 {}%（{}字） / 黑体 {}%（4字）".format(
            round((total - 4) * 100 / total), total - 4, round(4 * 100 / total))

    def test_western_text_font_does_not_count(self, tmp_path):
        """西文与数字走西文字体：要求只写中文字体时，西文字体不同不算违规，也不进占比。"""
        latin = fx.text_run_p("工期 12 个月， Budget 100 万元。", '<w:rFonts w:ascii="Arial" w:hAnsi="Arial"/>')
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG), latin)), tmp_path)

        one = sx.judge(document, results, sx.item("body", "font_names", ["宋体"]))

        assert one.outcome.status == PASSED
        # 只数东亚字符：「工期 个月， 万元。」8 个 + LONG 的字数
        assert one.outcome.actual_summary == "宋体 100%（{}字）".format(len(sx.LONG) + 8)

    @pytest.mark.parametrize("required,document_font", [
        (["宋体"], "SimSun"), (["SimSun"], "宋体"), (["仿宋"], "仿宋_GB2312"), (["楷体_GB2312"], "KaiTi"),
    ])
    def test_chinese_and_english_names_of_one_font_are_the_same_font(self, tmp_path, required, document_font):
        run_font = '<w:rFonts w:eastAsia="%s"/>' % document_font
        builder = sx.sample(body(fx.text_run_p(sx.LONG, run_font)), doc_defaults=sx.DEFAULTS.replace('w:eastAsia="宋体"', ""))
        document, results = sx.load(builder, tmp_path)

        one = sx.judge(document, results, sx.item("body", "font_names", required))

        assert one.outcome.status == PASSED, one.outcome

    def test_several_required_fonts_any_of_them_passes(self, tmp_path):
        kai = fx.text_run_p(sx.LONG, sx.FONT_KAI)
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG), kai)), tmp_path)

        one = sx.judge(document, results, sx.item("body", "font_names", ["宋体", "楷体"]))

        assert one.outcome.status == PASSED
        assert one.outcome.actual_summary == "宋体 50%（{}字） / 楷体 50%（{}字）".format(len(sx.LONG), len(sx.LONG))

    def test_requirement_with_only_western_font_names_is_not_supported(self, tmp_path):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, sx.item("body", "font_names", ["Times New Roman"]))

        assert one.outcome.status == NOT_SUPPORTED and one.outcome.violations == ()
        assert "只有西文字体名" in one.outcome.coverage_note

    @pytest.mark.parametrize("value", ["宋体", [], [""], {"font": "宋体"}, 28])
    def test_unexpected_machine_value_shapes_are_not_supported(self, tmp_path, value):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, sx.item("body", "font_names", value))

        assert one.outcome.status == NOT_SUPPORTED and "机器值不是字体名列表" in one.outcome.coverage_note

    def test_unresolvable_theme_font_needs_confirmation_instead_of_passing(self, tmp_path):
        """东亚字体引用主题、文档却没有主题部件：字体解析不出来——不能判通过。"""
        builder = sx.sample(body(fx.text_p(sx.LONG)), doc_defaults=sx.THEME_DEFAULTS, with_theme=False)
        document, results = sx.load(builder, tmp_path)

        one = sx.judge(document, results, sx.item("body", "font_names", ["宋体"]))

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
        assert "判不准" in one.outcome.coverage_note and "需人工确认" in one.outcome.coverage_note

    def test_scope_is_reliable_body_paragraphs_only(self, tmp_path):
        """表格内文字、封面、目录、题注、文本框不进正文字体：它们用了别的字体也不算正文字体违规。"""
        table = fx.table([fx.tr(fx.tc(fx.text_run_p("表格里的黑体文字", sx.FONT_HEI)))], '<w:tblW w:w="0" w:type="auto"/>', [4000])
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG)) + table), tmp_path)
        assert results.indices_of("body") == (2,) and results.indices_of("table_text") == (4,)

        one = sx.judge(document, results, sx.item("body", "font_names", ["宋体"]))

        assert one.outcome.status == PASSED and one.outcome.violations == ()

    def test_body_without_any_east_asian_text_is_not_applicable(self, tmp_path):
        document, results = sx.load(sx.sample(body(fx.text_p("Scope of work and schedule."))), tmp_path)

        one = sx.judge(document, results, sx.item("body", "font_names", ["宋体"]))

        assert one.outcome.status == NOT_APPLICABLE and "没有可检查的对象" in one.outcome.coverage_note


# ---------------------------------------------------------------------------
# 正文字号
# ---------------------------------------------------------------------------


class TestBodySize:
    def test_passes_when_every_visible_character_has_the_required_size(self, tmp_path):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG), fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, sx.item("body", "size_half_points", 28))

        # 字号按全部可见字符计（西文与数字也算）
        assert one.outcome.status == PASSED and one.outcome.actual_summary == "四号（14磅） 100%（{}字）".format(2 * len(sx.LONG))

    def test_reports_each_paragraph_whose_characters_have_another_size(self, tmp_path):
        small = fx.text_run_p(sx.LONG, sx.SIZE_21)
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG), small)), tmp_path)

        one = sx.judge(document, results, sx.item("body", "size_half_points", 28, display="四号（14磅）"))

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.paragraph_index == 3 and violation.char_start == 0 and violation.char_end == len(sx.LONG)
        assert violation.location_label == "第 3 段" and violation.excerpt == sx.LONG
        # 要求值（半磅 28 = 四号）与实际值（半磅 21 = 五号）都对得上；spans 是违规文字在本段里的区间
        assert violation.actual_value == [{"half_points": 21, "chars": len(sx.LONG), "spans": [[0, len(sx.LONG)]]}]
        assert violation.actual_display == "五号（10.5磅） %d 字" % len(sx.LONG)
        assert violation.detail == "要求四号（14磅）；本段有 %d 个字不是：五号（10.5磅） %d 字" % (len(sx.LONG), len(sx.LONG))
        assert outcome.actual_summary.startswith("四号（14磅） 50%")

    def test_several_bad_runs_in_one_paragraph_merge_into_one_record(self, tmp_path):
        """一段多处合成一条记录：字符偏移取覆盖全部违规文字的范围，但每一处的区间都留着（spans）。"""
        merged = fx.p([fx.r("甲乙", sx.SIZE_21), fx.r("丙丁戊"), fx.r("己庚", sx.SIZE_21), fx.r("辛")])
        document, results = sx.load(sx.sample(body(merged)), tmp_path)

        one = sx.judge(document, results, sx.item("body", "size_half_points", 28))

        outcome = one.outcome
        assert outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.char_start == 0 and violation.char_end == 7  # 「甲乙」到「己庚」，中间合规的「丙丁戊」一并覆盖
        assert violation.actual_value == [{"half_points": 21, "chars": 4, "spans": [[0, 2], [5, 7]]}]
        assert violation.actual_display == "五号（10.5磅） 4 字"
        assert violation.detail == "要求四号（14磅）；本段有 2 处、共 4 个字不是：五号（10.5磅） 4 字"

    @pytest.mark.parametrize("value", ["28", 28.0, 0, -2, {"min": 1, "max": 2}, True])
    def test_machine_value_must_be_a_positive_half_point_integer(self, tmp_path, value):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, sx.item("body", "size_half_points", value))

        assert one.outcome.status == NOT_SUPPORTED and "机器值不是半磅值" in one.outcome.coverage_note

    def test_characters_without_any_size_are_undetermined(self, tmp_path):
        builder = sx.sample(body(fx.text_p(sx.LONG)), doc_defaults=fx.EMPTY_DOC_DEFAULTS)
        document, results = sx.load(builder, tmp_path)

        one = sx.judge(document, results, sx.item("body", "size_half_points", 28))

        assert one.outcome.status == NEEDS_CONFIRMATION
        assert "判不准" in one.outcome.coverage_note


# ---------------------------------------------------------------------------
# 正文颜色（纯黑）
# ---------------------------------------------------------------------------


class TestBodyColor:
    def test_unset_color_is_auto_and_counts_as_black(self, tmp_path):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, sx.item("body", "standard_black", True))

        assert one.outcome.status == PASSED and one.outcome.actual_summary == "自动色（按黑） 100%（{}字）".format(len(sx.LONG))

    def test_explicit_auto_and_explicit_black_both_pass(self, tmp_path):
        paragraph = fx.p([fx.r("本项目的", sx.COLOR_AUTO), fx.r("工期十二个月。", sx.COLOR_BLACK)])
        document, results = sx.load(sx.sample(body(paragraph)), tmp_path)

        one = sx.judge(document, results, sx.item("body", "standard_black", True))

        assert one.outcome.status == PASSED
        # 判定时自动色按黑（通过）；概况按文档里实际写的值分列，数量多的排前面
        assert one.outcome.actual_summary == "黑色（000000） 64%（7字） / 自动色（按黑） 36%（4字）"

    def test_reports_each_paragraph_with_non_black_text(self, tmp_path):
        paragraph = fx.p([fx.r("本项目的", sx.COLOR_RED), fx.r("工期十二个月。")])
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG), paragraph)), tmp_path)

        one = sx.judge(document, results, sx.item("body", "standard_black", True, raw="正文须为纯黑"))

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.paragraph_index == 3 and (violation.char_start, violation.char_end) == (0, 4)
        assert violation.actual_value == [{"rgb": "FF0000", "chars": 4, "spans": [[0, 4]]}]
        assert violation.actual_display == "红色（FF0000） 4 字"
        assert violation.detail == "要求纯黑（RGB 0,0,0）；本段有 4 个字不是：红色（FF0000） 4 字"
        total = len(sx.LONG) + 11
        assert outcome.actual_summary == "自动色（按黑） {}%（{}字） / 红色（FF0000） {}%（4字）".format(
            round((total - 4) * 100 / total), total - 4, round(4 * 100 / total))

    def test_dark_gray_is_not_pure_black(self, tmp_path):
        paragraph = fx.text_run_p(sx.LONG, '<w:color w:val="333333"/>')
        document, results = sx.load(sx.sample(body(paragraph)), tmp_path)

        one = sx.judge(document, results, sx.item("body", "standard_black", True))

        assert one.outcome.status == FAILED
        assert one.outcome.violations[0].actual_display == "#333333 %d 字" % len(sx.LONG)

    def test_no_color_key_shares_the_pure_black_judgement(self, tmp_path):
        """目录里「不允许正文彩色」（no_color）与「正文须为纯黑」是同一条判定：显式非黑色即违规。"""
        paragraph = fx.text_run_p(sx.LONG, sx.COLOR_RED)
        document, results = sx.load(sx.sample(body(paragraph)), tmp_path)

        one = sx.judge(document, results, sx.item("body", "no_color", True))

        assert one.outcome.status == FAILED and one.outcome.violation_count == 1

    def test_theme_color_that_cannot_be_resolved_needs_confirmation(self, tmp_path):
        """主题色算不出 RGB（没有主题部件）：判不准，不能判通过。"""
        paragraph = fx.text_run_p(sx.LONG, '<w:color w:themeColor="accent1"/>')
        document, results = sx.load(sx.sample(body(paragraph), with_theme=False), tmp_path)

        one = sx.judge(document, results, sx.item("body", "standard_black", True))

        assert one.outcome.status == NEEDS_CONFIRMATION and "颜色解析不出来" in one.outcome.coverage_note

    def test_theme_color_resolved_to_black_passes(self, tmp_path):
        """dk1（windowText）解析出来是 000000：按黑计。"""
        paragraph = fx.text_run_p(sx.LONG, '<w:color w:themeColor="dark1"/>')
        document, results = sx.load(sx.sample(body(paragraph)), tmp_path)

        one = sx.judge(document, results, sx.item("body", "standard_black", True))

        assert one.outcome.status == PASSED

    @pytest.mark.parametrize("value", ["是", 1, "true", {"rgb": "000000"}])
    def test_machine_value_must_be_a_switch(self, tmp_path, value):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, sx.item("body", "standard_black", value))

        assert one.outcome.status == NOT_SUPPORTED and "开关" in one.outcome.coverage_note
