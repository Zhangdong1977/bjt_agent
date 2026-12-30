"""检查引擎的段落与页面类检查：行距、页边距（上 / 下 / 左 / 右）、不允许插入页眉页脚。

每项都用构造样本判：合规通过、违规报出且要求值与实际值正确。纯内存拼 XML，不连库、不联网。
行距机器值与取值规范化（``services/blind_check_values.py``）同口径：``{"rule": "single"}`` /
``{"rule": "multiple", "multiple": 1.5}`` / ``{"rule": "exact", "pt": 25.0}``。"""

from __future__ import annotations

import pytest

from backend.services.blind_check_engine.types import FAILED, NEEDS_CONFIRMATION, NOT_SUPPORTED, PASSED, SKIPPED
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

EXACT_25 = {"rule": "exact", "pt": 25.0}
DEFAULT_SPACING = '<w:spacing w:after="0" w:line="500" w:lineRule="exact"/>'
# 文档默认值里不写行距：段落哪一层都没写 → Word 的缺省（单倍）
NO_DEFAULT_SPACING = sx.DEFAULTS.replace(DEFAULT_SPACING, "")


def body(*paragraphs: str) -> str:
    return sx.structured_body(*paragraphs)


def spacing(value, **overrides):
    return sx.item("paragraph", "line_spacing", value, **overrides)


# ---------------------------------------------------------------------------
# 行距
# ---------------------------------------------------------------------------


class TestLineSpacing:
    def test_passes_when_every_body_paragraph_has_the_required_fixed_spacing(self, tmp_path):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG), fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, spacing(EXACT_25, raw="行距为固定值25磅", display="固定值25磅"))

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert one.outcome.actual_summary == "固定值25磅 100%（2段）"

    def test_reports_each_paragraph_with_another_spacing(self, tmp_path):
        loose = fx.text_p(sx.LONG, sx.LINE_1_5)
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG), loose, fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, spacing(EXACT_25, raw="行距为固定值25磅", display="固定值25磅"))

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        # 段级记录：位置是段序号，没有字符偏移
        assert violation.paragraph_index == 3 and violation.char_start is None and violation.char_end is None
        assert violation.story == "main" and violation.section_index == 0
        assert violation.location_label == "第 3 段" and violation.excerpt == sx.LONG
        # 要求值（固定值 25 磅）与实际值（1.5 倍行距）都对得上
        assert violation.actual_value == {"rule": "multiple", "multiple": 1.5}
        assert violation.actual_display == "1.5倍行距"
        assert violation.detail == "要求固定值25磅；本段实际是1.5倍行距"
        assert outcome.actual_summary == "固定值25磅 67%（2段） / 1.5倍行距 33%（1段）"

    @pytest.mark.parametrize("paragraph_props,machine_value,display", [
        (sx.LINE_SINGLE, {"rule": "single"}, "单倍行距"),
        (sx.LINE_AT_LEAST_20, {"rule": "atLeast", "pt": 20.0}, "最小值20磅"),
        ('<w:spacing w:before="120" w:after="0" w:line="360" w:lineRule="auto"/>', {"rule": "multiple", "multiple": 1.5}, "1.5倍行距"),
        ('<w:spacing w:after="0" w:line="560" w:lineRule="exact"/>', {"rule": "exact", "pt": 28.0}, "固定值28磅"),
    ], ids=["single", "at-least", "multiple-with-spacing-before", "fixed-28pt"])
    def test_actual_spacing_is_reported_in_machine_form_and_words(self, tmp_path, paragraph_props, machine_value, display):
        other = fx.text_p(sx.LONG, paragraph_props)
        document, results = sx.load(sx.sample(body(other)), tmp_path)

        one = sx.judge(document, results, spacing(EXACT_25))

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED
        assert violation.actual_value == machine_value and violation.actual_display == display
        assert violation.detail == "要求固定值25磅；本段实际是%s" % display

    def test_paragraph_without_any_spacing_is_single_by_word_default(self, tmp_path):
        """文档默认值、样式、段落都没写行距：Word 按单倍排——机器值里带 implicit=True 以便区分。"""
        builder = sx.sample(body(fx.text_p(sx.LONG)), doc_defaults=NO_DEFAULT_SPACING)
        document, results = sx.load(builder, tmp_path)

        one = sx.judge(document, results, spacing(EXACT_25))

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED
        assert violation.actual_value == {"rule": "single", "implicit": True}
        assert violation.actual_display == "单倍行距（未显式设置）"
        assert violation.detail == "要求固定值25磅；本段实际是单倍行距（未显式设置）"

    def test_single_requirement_matches_explicit_and_implicit_single_spacing(self, tmp_path):
        builder = sx.sample(
            body(fx.text_p(sx.LONG), fx.text_p(sx.LONG, sx.LINE_SINGLE)), doc_defaults=NO_DEFAULT_SPACING
        )
        document, results = sx.load(builder, tmp_path)

        one = sx.judge(document, results, spacing({"rule": "single"}, raw="行距为单倍行距", display="单倍行距"))

        assert one.outcome.status == PASSED
        assert one.outcome.actual_summary == "单倍行距（未显式设置） 50%（1段） / 单倍行距 50%（1段）"

    def test_single_requirement_does_not_match_fixed_spacing(self, tmp_path):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, spacing({"rule": "single"}))

        assert one.outcome.status == FAILED and one.outcome.violation_count == 1
        assert one.outcome.violations[0].actual_display == "固定值25磅"

    def test_multiple_requirement_matches_equivalent_stored_value(self, tmp_path):
        loose = fx.text_p(sx.LONG, sx.LINE_1_5)
        document, results = sx.load(sx.sample(body(loose)), tmp_path)

        one = sx.judge(document, results, spacing({"rule": "multiple", "multiple": 1.5}))

        assert one.outcome.status == PASSED

    @pytest.mark.parametrize("required,expected", [
        ({"rule": "multiple", "multiple": 1.249}, PASSED), ({"rule": "multiple", "multiple": 1.24}, FAILED),
    ])
    def test_multiple_comparison_leaves_half_a_unit_of_tolerance(self, tmp_path, required, expected):
        """Word 以 1/240 行存倍数：要求与存储值差不到半个最小单位（1/480 ≈ 0.0021 倍）算相同（存的是 1.25 倍）。"""
        quarter_more = fx.text_p(sx.LONG, '<w:spacing w:after="0" w:line="300" w:lineRule="auto"/>')
        document, results = sx.load(sx.sample(body(quarter_more)), tmp_path)

        one = sx.judge(document, results, spacing(required))

        assert one.outcome.status == expected

    @pytest.mark.parametrize("required,expected", [({"rule": "exact", "pt": 25.02}, PASSED), ({"rule": "exact", "pt": 25.03}, FAILED)])
    def test_fixed_comparison_leaves_half_a_twip_of_tolerance(self, tmp_path, required, expected):
        """Word 以缇存磅值（1 缇 = 0.05 磅）：差不到半个最小单位（0.025 磅）算相同。"""
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, spacing(required))

        assert one.outcome.status == expected

    def test_headings_are_outside_the_scope(self, tmp_path):
        """标题段落自己设了单倍行距：行距只查正文段落，不受影响。"""
        head = fx.text_p("第一章 总则", '<w:pStyle w:val="Heading1"/>' + sx.LINE_SINGLE)
        tail = fx.text_p("第二章 附则", '<w:pStyle w:val="Heading2"/>' + sx.LINE_SINGLE)
        document, results = sx.load(sx.sample(head + fx.text_p(sx.LONG) + tail), tmp_path)

        one = sx.judge(document, results, spacing(EXACT_25))

        assert one.outcome.status == PASSED and one.outcome.actual_summary == "固定值25磅 100%（1段）"

    @pytest.mark.parametrize("value", [
        "固定值25磅", 25, True, {"rule": "atLeast", "pt": 25}, {"rule": "exact"}, {"rule": "exact", "pt": -1},
        {"rule": "multiple"}, {"rule": "multiple", "multiple": 0}, {"rule": "double"},
    ])
    def test_unsupported_requirement_shapes_are_not_supported(self, tmp_path, value):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, spacing(value))

        assert one.outcome.status == NOT_SUPPORTED and one.outcome.violations == ()
        assert "行距要求的机器值" in one.outcome.coverage_note


# ---------------------------------------------------------------------------
# 页边距
# ---------------------------------------------------------------------------


# 四个方向各给一个不同的值，要求哪个方向就只能对上哪个方向：上 2 厘米（1134 缇）、右 1.5 厘米（850）、
# 下 3 厘米（1701）、左 3.5 厘米（1985）
DISTINCT = fx.sect_pr(margins=(1134, 850, 1701, 1985, 851, 992, 0))
MARGIN_CASES = [
    ("margin_top_cm", 2.0, "上边距", "2厘米"),
    ("margin_right_cm", 1.5, "右边距", "1.5厘米"),
    ("margin_bottom_cm", 3.0, "下边距", "3厘米"),
    ("margin_left_cm", 3.5, "左边距", "3.5厘米"),
]
# 与 MARGIN_CASES 对应的存储值（缇）
MARGIN_TWIPS = [1134, 850, 1701, 1985]
TWO_FIFTY_FOUR = fx.sect_pr(margins=(1440, 1800, 1440, 1800, 851, 992, 0))  # 上 / 下 2.54、左 / 右 3.17 厘米


def margin(item_key, value, **overrides):
    return sx.item("pagesetup", item_key, value, **overrides)


class TestMargins:
    @pytest.mark.parametrize("item_key,own_value,label,own_display,twips", [
        (case[0], case[1], case[2], case[3], twips) for case, twips in zip(MARGIN_CASES, MARGIN_TWIPS)
    ])
    def test_each_direction_passes_for_its_own_value_and_fails_for_another(self, tmp_path, item_key, own_value, label, own_display, twips):
        """四个方向各不相同：要求哪个方向就只能对上哪个方向（左右 / 上下不会串）。"""
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG)), sect=DISTINCT), tmp_path)

        passed = sx.judge(document, results, margin(item_key, own_value, raw="%s%s" % (label, own_display), display=own_display))
        failed = sx.judge(document, results, margin(item_key, 2.5, raw="页边距2.5厘米", display="2.5厘米"))

        assert passed.outcome.status == PASSED and passed.outcome.violations == ()
        assert passed.outcome.actual_summary == "%s 100%%（1节）" % own_display
        outcome = failed.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        # 节级记录：没有段序号与字符偏移，用节序号与位置标签定位
        assert violation.paragraph_index is None and violation.char_start is None and violation.char_end is None
        assert violation.story == "main" and violation.section_index == 0 and violation.location_label == "第 1 节"
        assert violation.excerpt == ""
        # 要求值（2.5 厘米）与实际值（缇 + 厘米）都对得上
        assert violation.actual_value["twips"] == twips and abs(violation.actual_value["cm"] - own_value) < 0.01
        assert violation.actual_display == own_display
        assert violation.detail == "要求%s2.5厘米；第 1 节实际是%s" % (label, own_display)

    def test_word_storage_rounding_of_the_required_value_is_accepted(self, tmp_path):
        """2.5 厘米在 Word 里存成 1417 缇 = 2.4994 厘米：在容差内判相符，展示按两位小数写「2.5厘米」。"""
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG)), sect=sx.SECT_25), tmp_path)

        one = sx.judge(document, results, margin("margin_top_cm", 2.5, raw="上边距2.5厘米", display="2.5厘米"))

        assert one.outcome.status == PASSED and one.outcome.actual_summary == "2.5厘米 100%（1节）"

    def test_range_requirement_covers_the_actual_value(self, tmp_path):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG)), sect=TWO_FIFTY_FOUR), tmp_path)
        required = {"min": 2.5, "max": 3.0}

        inside = sx.judge(document, results, margin("margin_top_cm", required, display="2.5-3厘米"))
        outside = sx.judge(document, results, margin("margin_right_cm", required, display="2.5-3厘米"))

        assert inside.outcome.status == PASSED
        violation = outside.outcome.violations[0]
        assert outside.outcome.status == FAILED and violation.actual_display == "3.17厘米"
        assert violation.detail == "要求右边距2.5-3厘米；第 1 节实际是3.17厘米"

    def test_gutter_is_not_part_of_the_margin(self, tmp_path):
        sect = fx.sect_pr(margins=(1417, 1417, 1417, 1417, 851, 992, 200))  # 左边距 2.5 厘米 + 装订线 200 缇
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG)), sect=sect), tmp_path)

        one = sx.judge(document, results, margin("margin_left_cm", 2.5))

        assert one.outcome.status == PASSED

    def test_each_section_is_judged_on_its_own(self, tmp_path):
        """两节：第一节上边距 2.5 厘米、第二节 2.54 厘米——只报第二节。"""
        first = fx.sect_pr(margins=(1417, 1417, 1417, 1417, 851, 992, 0))
        second = fx.sect_pr(margins=(1440, 1417, 1417, 1417, 851, 992, 0))
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG)) + fx.p("", first), sect=second), tmp_path)
        assert [section.index for section in document.sections] == [0, 1]

        one = sx.judge(document, results, margin("margin_top_cm", 2.5))

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.section_index == 1 and violation.location_label == "第 2 节"
        assert violation.actual_display == "2.54厘米" and violation.actual_value["twips"] == 1440
        assert violation.detail == "要求上边距2.5厘米；第 2 节实际是2.54厘米"
        assert outcome.actual_summary == "2.5厘米 50%（1节） / 2.54厘米 50%（1节）"

    def test_section_without_page_margins_needs_confirmation(self, tmp_path):
        """节里没写页面设置：判不准——没有查出违规也不判通过。"""
        bare = '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/></w:sectPr>'
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG)), sect=bare), tmp_path)

        one = sx.judge(document, results, margin("margin_top_cm", 2.5))

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
        assert "1 节的页面设置缺失" in one.outcome.coverage_note and "需人工确认" in one.outcome.coverage_note

    def test_document_without_any_section_properties_needs_confirmation(self, tmp_path):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG)), sect=""), tmp_path)

        one = sx.judge(document, results, margin("margin_top_cm", 2.5))

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
        assert "节属性" in one.outcome.coverage_note

    @pytest.mark.parametrize("value", ["2.5厘米", "2.5", True, {"min": 3, "max": 2}, {"min": 2.5}, {"min": "2.5", "max": 3}, [2.5, 3]])
    def test_unsupported_requirement_shapes_are_not_supported(self, tmp_path, value):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, margin("margin_top_cm", value))

        assert one.outcome.status == NOT_SUPPORTED and "页边距要求的机器值" in one.outcome.coverage_note


# ---------------------------------------------------------------------------
# 不允许插入页眉页脚
# ---------------------------------------------------------------------------

MARGINS_25 = (1417, 1417, 1417, 1417, 851, 992, 0)
HEADER_TEXT = "某某公司投标文件"


def with_header(*, content=HEADER_TEXT, variant="default", title_pg=False, part="header1.xml", rel="rIdH1", part_body=None):
    """带页眉部件的样本：部件 + 节里的引用。``content=""`` 是一个空部件；``part_body`` 直接给部件内容
    （表格等不能包进段落的片段）。"""
    part_content = part_body if part_body is not None else ("" if content == "" else fx.text_p(content))
    headers = {part: (rel, part_content)}
    return sx.sample(
        body(fx.text_p(sx.LONG)),
        headers=headers,
        sect=fx.sect_pr(margins=MARGINS_25, headers={variant: rel}, title_pg=title_pg),
    )


class TestNoHeaderFooter:
    def test_passes_when_the_document_has_no_header_or_footer(self, tmp_path):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, sx.item("pagesetup", "no_header_footer", True, raw="不得插入页眉页脚"))

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert one.outcome.actual_summary == "全文没有页眉页脚"

    def test_header_with_text_is_one_violation_located_by_story_and_section(self, tmp_path):
        document, results = sx.load(with_header(), tmp_path)

        one = sx.judge(document, results, sx.item("pagesetup", "no_header_footer", True, raw="不得插入页眉页脚"))

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        # 页眉页脚记录：没有段序号与字符偏移，用来源故事 + 节定位，摘录是页眉里的文字
        assert violation.paragraph_index is None and violation.char_start is None
        assert violation.story == "header-1" and violation.section_index == 0
        assert violation.location_label == "页眉（第 1 节）" and violation.excerpt == HEADER_TEXT
        assert violation.actual_display == "「%s」" % HEADER_TEXT
        assert violation.detail == "要求不允许插入页眉页脚；第 1 节的页眉有内容「%s」" % HEADER_TEXT
        assert violation.actual_value == {
            "kind": "header", "variants": ["页眉"], "part": "word/header1.xml", "sections": [0],
            "text": HEADER_TEXT, "objects": 0, "tables": 0,
        }
        assert outcome.actual_summary == "1 个页眉页脚部件有内容"

    def test_footer_with_a_page_number_is_a_violation(self, tmp_path):
        """页脚里只有页码域：域结果是看得见的文字，同样算有内容。"""
        builder = sx.sample(
            body(fx.text_p(sx.LONG)),
            footers={"footer1.xml": ("rIdF1", fx.p(fx.field(" PAGE ", "12")))},
            sect=fx.sect_pr(margins=MARGINS_25, footers={"default": "rIdF1"}),
        )
        document, results = sx.load(builder, tmp_path)

        one = sx.judge(document, results, sx.item("pagesetup", "no_header_footer", True))

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and one.outcome.violation_count == 1
        assert violation.story == "footer-1" and violation.location_label == "页脚（第 1 节）"
        assert violation.excerpt == "12" and violation.actual_value["kind"] == "footer"

    def test_empty_header_part_is_not_a_violation_but_is_noted(self, tmp_path):
        document, results = sx.load(with_header(content=""), tmp_path)

        one = sx.judge(document, results, sx.item("pagesetup", "no_header_footer", True))

        assert one.outcome.status == PASSED and one.outcome.violations == ()
        assert one.outcome.actual_summary == "1 个页眉页脚部件、1 个为空"
        assert one.outcome.coverage_note == "有 1 个页眉 / 页脚部件是空的（没有文字、图形、表格），未计违规"

    def test_same_part_referenced_by_several_sections_counts_once(self, tmp_path):
        """同一个页眉部件被三节引用：算一处（改一次就好），位置写「第 1–3 节」。"""
        first = fx.sect_pr(margins=MARGINS_25, headers={"default": "rIdH1"})
        second = fx.sect_pr(margins=MARGINS_25, headers={"default": "rIdH1"})
        last = fx.sect_pr(margins=MARGINS_25, headers={"default": "rIdH1"})
        builder = sx.sample(
            body(fx.text_p(sx.LONG)) + fx.p("", first) + fx.text_p(sx.LONG) + fx.p("", second),
            headers={"header1.xml": ("rIdH1", fx.text_p(HEADER_TEXT))},
            sect=last,
        )
        document, results = sx.load(builder, tmp_path)
        assert len(document.sections) == 3

        one = sx.judge(document, results, sx.item("pagesetup", "no_header_footer", True))

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        assert outcome.violations[0].location_label == "页眉（第 1–3 节）"
        assert outcome.violations[0].actual_value["sections"] == [0, 1, 2]
        assert outcome.violations[0].detail == "要求不允许插入页眉页脚；第 1–3 节的页眉有内容「%s」" % HEADER_TEXT

    def test_first_page_header_counts_only_when_title_page_is_enabled(self, tmp_path):
        off = sx.load(with_header(variant="first", title_pg=False), tmp_path)
        on = sx.load(with_header(variant="first", title_pg=True), tmp_path)

        disabled = sx.judge(*off, sx.item("pagesetup", "no_header_footer", True))
        enabled = sx.judge(*on, sx.item("pagesetup", "no_header_footer", True))

        # 没开「首页不同」：这个页眉不显示，不计违规，但说明里留话
        assert disabled.outcome.status == PASSED
        assert disabled.outcome.coverage_note == "有 1 处首页 / 偶数页页眉页脚因未开启「首页不同 / 奇偶页不同」而不显示，未计"
        assert enabled.outcome.status == FAILED
        assert enabled.outcome.violations[0].location_label == "首页页眉（第 1 节）"
        assert enabled.outcome.violations[0].actual_value["variants"] == ["首页页眉"]

    def test_header_holding_only_a_picture_is_a_violation(self, tmp_path):
        """页眉里没有文字、只有一张图（如 logo）：同样是「插入了页眉」。"""
        builder = sx.sample(
            body(fx.text_p(sx.LONG)),
            headers={"header1.xml": ("rIdH1", fx.p(fx.run(fx.inline_picture("rIdImg1", name="logo.png"))))},
            sect=fx.sect_pr(margins=MARGINS_25, headers={"default": "rIdH1"}),
        )
        builder.part("word/media/image1.png", fx.tiny_png(), "image/png")
        builder.rels_for(
            "word/header1.xml",
            ("rIdImg1", "image", "media/image1.png", False),
        )
        document, results = sx.load(builder, tmp_path)

        one = sx.judge(document, results, sx.item("pagesetup", "no_header_footer", True))

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and one.outcome.violation_count == 1
        assert violation.excerpt == "" and violation.actual_display == "1 个图形"
        assert violation.detail == "要求不允许插入页眉页脚；第 1 节的页眉有内容、1 个图形"
        assert violation.actual_value["objects"] == 1 and violation.actual_value["text"] == ""

    def test_header_holding_a_table_is_a_violation(self, tmp_path):
        table = fx.table([fx.tr(fx.tc(fx.text_p("页眉表格")))], '<w:tblW w:w="0" w:type="auto"/>', [4000])
        document, results = sx.load(with_header(part_body=table), tmp_path)

        one = sx.judge(document, results, sx.item("pagesetup", "no_header_footer", True))

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and one.outcome.violation_count == 1
        assert violation.actual_display == "「页眉表格」、1 张表格"
        assert violation.detail == "要求不允许插入页眉页脚；第 1 节的页眉有内容「页眉表格」、1 张表格"

    def test_header_reference_whose_part_is_missing_needs_confirmation(self, tmp_path):
        """节里引用了页眉、部件却不在包里：读不到内容——不能判通过。"""
        builder = sx.sample(body(fx.text_p(sx.LONG)), sect=fx.sect_pr(margins=MARGINS_25, headers={"default": "rIdH1"}))
        builder.relate("rIdH1", "header", "header1.xml")  # 只有关系，没有部件
        document, results = sx.load(builder, tmp_path)

        one = sx.judge(document, results, sx.item("pagesetup", "no_header_footer", True))

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
        assert "引用指向的部件不存在" in one.outcome.coverage_note and "需人工确认" in one.outcome.coverage_note

    def test_switch_off_means_not_checked(self, tmp_path):
        document, results = sx.load(with_header(), tmp_path)

        one = sx.judge(document, results, sx.item("pagesetup", "no_header_footer", False, raw="不允许插入页眉页脚"))

        assert one.outcome.status == SKIPPED and one.outcome.violations == ()
        assert one.outcome.coverage_note == "开关为「否」，本项不检查"

    @pytest.mark.parametrize("value", ["是", 1, "true", {"allow": False}])
    def test_machine_value_must_be_a_switch(self, tmp_path, value):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, sx.item("pagesetup", "no_header_footer", value))

        assert one.outcome.status == NOT_SUPPORTED and "开关" in one.outcome.coverage_note
