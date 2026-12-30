"""检查引擎的通用口径（services/blind_check_engine/runner.py 的 evaluate_item / evaluate_document）：

- 混排文档：同一段里两种字号 / 两种颜色 / 两种字体，每一处都报出来（各自的取值、字数、区间）；
- 降级：空文档、没有样式部件的文档、只有手工编号标题的文档——依赖归类的检查项一律「需人工确认」，不判通过；
- 暂不支持：目录里有、引擎没登记的检测项一律「暂不支持」，不得判通过（见下半部分）。

纯内存拼 XML，不连库、不联网。"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.services.blind_check_catalog import DETERMINISTIC, build_catalog_rows, load_schema
from backend.services.blind_check_docx.classify import heading_checks_available
from backend.services.blind_check_engine.registry import CHECKS, check_spec, implemented_keys
from backend.services.blind_check_engine.types import (
    FAILED,
    NEEDS_CONFIRMATION,
    NOT_SUPPORTED,
    PASSED,
    SKIPPED,
)
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

SIZE_24 = '<w:sz w:val="24"/><w:szCs w:val="24"/>'  # 小四 12 磅
COLOR_OFFICE_BLUE = '<w:color w:val="0070C0"/>'
MARGINS_25 = (1417, 1417, 1417, 1417, 851, 992, 0)

# 依赖段落归类的六项（首批 8 项里的文字类）；页边距与页眉页脚不依赖归类
CLASSIFICATION_ITEMS = [
    ("body", "font_names", ["宋体"]),
    ("body", "size_half_points", 28),
    ("body", "standard_black", True),
    ("heading", "font_names", ["黑体"]),
    ("heading", "size_half_points", 32),
    ("paragraph", "line_spacing", {"rule": "exact", "pt": 25.0}),
]


def body(*paragraphs: str) -> str:
    return sx.structured_body(*paragraphs)


def judge_each(document, results, items=CLASSIFICATION_ITEMS) -> dict:
    """逐项判一遍：{(分组, 检测项): 结论}。"""
    return {
        (group, key): sx.judge(document, results, sx.item(group, key, value, display="要求值")).outcome
        for group, key, value in items
    }


# ---------------------------------------------------------------------------
# 混排：每处都报
# ---------------------------------------------------------------------------


class TestMixedFormatting:
    def test_two_other_sizes_in_one_paragraph_are_both_reported_with_their_spans(self, tmp_path):
        mixed = fx.p([fx.r("甲乙丙", SIZE_24), fx.r("丁戊"), fx.r("己庚辛", sx.SIZE_21)])
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG), mixed, fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, sx.item("body", "size_half_points", 28, raw="正文为四号", display="四号（14磅）"))

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.paragraph_index == 3
        # 记录的范围覆盖两处；两种实际值各列一条，带字数和各自的区间（中间合规的「丁戊」不在任何区间里）
        assert (violation.char_start, violation.char_end) == (0, 8)
        assert violation.actual_value == [
            {"half_points": 24, "chars": 3, "spans": [[0, 3]]},
            {"half_points": 21, "chars": 3, "spans": [[5, 8]]},
        ]
        assert violation.actual_display == "小四（12磅） 3 字、五号（10.5磅） 3 字"
        assert violation.detail == "要求四号（14磅）；本段有 2 处、共 6 个字不是：小四（12磅） 3 字、五号（10.5磅） 3 字"

    def test_two_colors_in_one_paragraph_are_both_reported(self, tmp_path):
        mixed = fx.p([fx.r("甲乙", sx.COLOR_RED), fx.r("丙丁戊", COLOR_OFFICE_BLUE), fx.r("己庚辛")])
        document, results = sx.load(sx.sample(body(mixed)), tmp_path)

        one = sx.judge(document, results, sx.item("body", "standard_black", True, raw="正文须为纯黑"))

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED and one.outcome.violation_count == 1
        assert (violation.char_start, violation.char_end) == (0, 5)
        assert violation.actual_value == [
            {"rgb": "0070C0", "chars": 3, "spans": [[2, 5]]},
            {"rgb": "FF0000", "chars": 2, "spans": [[0, 2]]},
        ]
        assert violation.detail == "要求纯黑（RGB 0,0,0）；本段有 2 处、共 5 个字不是：蓝色（0070C0） 3 字、红色（FF0000） 2 字"

    def test_two_fonts_in_one_paragraph_are_both_reported(self, tmp_path):
        mixed = fx.p([fx.r("甲乙", sx.FONT_HEI), fx.r("丙丁"), fx.r("戊己", sx.FONT_KAI)])
        document, results = sx.load(sx.sample(body(mixed)), tmp_path)

        one = sx.judge(document, results, sx.item("body", "font_names", ["宋体"], raw="正文采用宋体"))

        violation = one.outcome.violations[0]
        assert one.outcome.status == FAILED
        assert (violation.char_start, violation.char_end) == (0, 6)
        assert violation.actual_value == [
            {"font": "黑体", "chars": 2, "spans": [[0, 2]]},
            {"font": "楷体", "chars": 2, "spans": [[4, 6]]},
        ]
        assert violation.detail == "要求宋体；本段有 2 处、共 4 个字不是：黑体 2 字、楷体 2 字"

    def test_adjacent_runs_with_the_same_offending_value_are_one_place(self, tmp_path):
        """相邻两个 run 取值相同、只是别的格式不同（一个加粗）：并成一处。"""
        mixed = fx.p([fx.r("甲", sx.SIZE_21), fx.r("乙", sx.SIZE_21 + "<w:b/>"), fx.r("丙")])
        document, results = sx.load(sx.sample(body(mixed)), tmp_path)

        one = sx.judge(document, results, sx.item("body", "size_half_points", 28))

        violation = one.outcome.violations[0]
        assert violation.actual_value == [{"half_points": 21, "chars": 2, "spans": [[0, 2]]}]
        assert violation.detail == "要求四号（14磅）；本段有 2 个字不是：五号（10.5磅） 2 字"

    def test_every_mixed_paragraph_gets_its_own_record_in_document_order(self, tmp_path):
        first = fx.p([fx.r("甲乙", sx.COLOR_RED), fx.r("丙丁")])
        second = fx.p([fx.r("戊己", COLOR_OFFICE_BLUE), fx.r("庚辛")])
        document, results = sx.load(sx.sample(body(first, fx.text_p(sx.LONG), second)), tmp_path)

        one = sx.judge(document, results, sx.item("body", "standard_black", True))

        outcome = one.outcome
        assert outcome.status == FAILED and outcome.violation_count == 2
        assert [violation.paragraph_index for violation in outcome.violations] == [2, 4]
        assert [violation.actual_value[0]["rgb"] for violation in outcome.violations] == ["FF0000", "0070C0"]
        assert [violation.char_end for violation in outcome.violations] == [2, 2]


# ---------------------------------------------------------------------------
# 降级：归不出类不等于合规
# ---------------------------------------------------------------------------


def no_style_document(*paragraphs: str) -> fx.PackageBuilder:
    """没有样式部件（styles.xml）的文档。"""
    builder = fx.PackageBuilder()
    builder.document("".join(paragraphs) + fx.sect_pr(margins=MARGINS_25))
    return builder


def manual_heading_body() -> str:
    """只有手工编号的标题（「第一章 总则」「1.1 项目概况」），全文没有标题样式 / 大纲级别。"""
    return fx.text_p("第一章 总则") + fx.text_p(sx.LONG) + fx.text_p("1.1 项目概况") + fx.text_p(sx.LONG) + fx.text_p("第二章 范围")


@pytest.mark.parametrize("paragraphs", ["", fx.text_p(""), fx.text_p("") + fx.text_p("   ")], ids=["no-paragraph", "one-blank", "blank-and-spaces"])
def test_empty_documents_need_confirmation_for_every_classification_based_item(tmp_path, paragraphs):
    document, results = sx.load(sx.sample(paragraphs), tmp_path)

    for (group, key), outcome in judge_each(document, results).items():
        assert outcome.status == NEEDS_CONFIRMATION, (group, key, outcome)
        assert outcome.violations == () and outcome.violation_count == 0
        assert outcome.actual_summary == "未检查"
        assert outcome.coverage_note.endswith("「%s·%s」未检查，需人工确认" % (sx.item(group, key, None).group_label, key))


def test_empty_document_still_judges_page_setup_items(tmp_path):
    """页面设置不依赖归类：空文档照样判（有节属性就按节属性判）。"""
    document, results = sx.load(sx.sample(""), tmp_path)

    outcomes = judge_each(document, results, [("pagesetup", "margin_top_cm", 2.5), ("pagesetup", "no_header_footer", True)])

    assert [outcome.status for outcome in outcomes.values()] == [PASSED, PASSED]


def test_document_without_a_style_part_never_passes_a_text_item(tmp_path):
    document, results = sx.load(no_style_document(fx.text_p("第一章 总则"), fx.text_p(sx.LONG), fx.text_p(sx.LONG)), tmp_path)
    assert any("没有样式部件" in warning for warning in document.warnings)

    outcomes = judge_each(document, results)

    for (group, key), outcome in outcomes.items():
        assert outcome.status != PASSED, (group, key, outcome)
    # 字体 / 字号解析不出来（没有文档默认值、没有样式）；颜色与行距能定（Word 的缺省），但文档模型不完整，同样不判通过
    assert outcomes[("body", "font_names")].status == NEEDS_CONFIRMATION
    assert outcomes[("body", "size_half_points")].status == NEEDS_CONFIRMATION
    assert outcomes[("body", "standard_black")].status == NEEDS_CONFIRMATION
    assert "没有样式部件" in outcomes[("body", "standard_black")].coverage_note
    # 行距按单倍（Word 缺省）与固定值 25 磅不符：是真实的违规，照常报
    assert outcomes[("paragraph", "line_spacing")].status == FAILED


def test_document_without_a_style_part_would_be_single_spacing_but_needs_confirmation(tmp_path):
    document, results = sx.load(no_style_document(fx.text_p(sx.LONG), fx.text_p(sx.LONG)), tmp_path)

    one = sx.judge(document, results, sx.item("paragraph", "line_spacing", {"rule": "single"}))

    assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
    assert one.outcome.actual_summary == "单倍行距（未显式设置） 100%（2段）"


def test_real_violations_in_a_document_without_a_style_part_are_still_reported(tmp_path):
    """直接格式写死的红色不依赖样式：该报的照报。"""
    document, results = sx.load(no_style_document(fx.text_run_p(sx.LONG, sx.COLOR_RED)), tmp_path)

    one = sx.judge(document, results, sx.item("body", "standard_black", True))

    assert one.outcome.status == FAILED and one.outcome.violation_count == 1


def test_document_with_only_manually_numbered_headings_needs_confirmation_for_heading_items(tmp_path):
    document, results = sx.load(sx.sample(manual_heading_body(), styles=""), tmp_path)
    # 三段像标题，但都是低置信的手工编号候选；没有一段可靠标题
    assert len(results.indices_of("heading", min_confidence="low")) == 3 and results.indices_of("heading") == ()
    note = heading_checks_available(document, results)
    assert note is not None and note.startswith("全文没有用标题样式或大纲级别标记的段落")

    outcomes = judge_each(document, results)

    for key in ("font_names", "size_half_points"):
        outcome = outcomes[("heading", key)]
        assert outcome.status == NEEDS_CONFIRMATION and outcome.violations == ()
        assert outcome.coverage_note == "%s；「标题·%s」未检查，需人工确认" % (note, key)
    # 正文类检查项不受影响：正文段落归得出来，照常判
    assert outcomes[("body", "font_names")].status == PASSED
    assert outcomes[("body", "size_half_points")].status == PASSED


# ---------------------------------------------------------------------------
# 暂不支持：目录里有、引擎没登记的检测项不得判通过
# ---------------------------------------------------------------------------

FIRST_BATCH_KEYS = {
    ("body", "font_names"), ("body", "size_half_points"), ("body", "standard_black"), ("body", "no_color"),
    ("heading", "font_names"), ("heading", "size_half_points"), ("paragraph", "line_spacing"),
    ("pagesetup", "margin_top_cm"), ("pagesetup", "margin_bottom_cm"), ("pagesetup", "margin_left_cm"),
    ("pagesetup", "margin_right_cm"), ("pagesetup", "no_header_footer"),
}
CATALOG = Path(__file__).resolve().parents[2] / "docs" / "blind_check_rules" / "catalog" / "platform_rule_schema.json"


def catalog_rows():
    """真实目录（仓库里的 platform_rule_schema.json）；不在就跳过。"""
    if not CATALOG.is_file():
        pytest.skip("检测项目录文件不在本工作区")
    return build_catalog_rows(load_schema(CATALOG))


class TestNotSupported:
    def test_registry_contains_the_first_batch(self):
        """首批 8 项都在登记表里（检查项族陆续登记后登记表会更大，所以是包含而不是相等）；
        「不允许正文彩色」与「正文须为纯黑」共用一条判定，页边距按四个方向各一项。"""
        assert FIRST_BATCH_KEYS <= set(implemented_keys())
        assert len(FIRST_BATCH_KEYS) == 12
        assert check_spec("body", "no_color").func is check_spec("body", "standard_black").func

    @pytest.mark.parametrize("group_key,item_key", [("other", "whatever"), ("content", "not_a_real_item")])
    def test_items_without_a_registered_check_are_not_supported(self, tmp_path, group_key, item_key):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)
        check_item = sx.item(group_key, item_key, True, raw="示例要求")

        one = sx.judge(document, results, check_item)

        assert one.outcome.status == NOT_SUPPORTED
        assert one.outcome.violations == () and one.outcome.violation_count == 0 and one.outcome.truncated is False
        assert one.outcome.coverage_note == "检查引擎尚未实现「%s·%s」，未检查" % (check_item.group_label, item_key)
        assert one.item is check_item

    def test_catalog_items_without_a_registered_check_are_not_supported(self, tmp_path):
        """拿真实目录里当前还没登记的检测项（至多 8 项，至少含一项确定性项）逐个判：一律「暂不支持」。
        检查项族全部登记后这一条自然为空，不算失败。"""
        rows = catalog_rows()
        unregistered = [row for row in rows if (row["group_key"], row["item_key"]) not in CHECKS]
        deterministic = [row for row in unregistered if row["support_mode"] == DETERMINISTIC]
        chosen = (deterministic[:4] + [row for row in unregistered if row not in deterministic][:4])[:8]
        if not chosen:
            pytest.skip("检测项目录里的检测项已全部登记")
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)

        for row in chosen:
            check_item = sx.item(row["group_key"], row["item_key"], True, raw="示例要求")
            one = sx.judge(document, results, check_item)

            assert one.outcome.status == NOT_SUPPORTED, (row["group_key"], row["item_key"])
            assert one.outcome.violation_count == 0

    def test_every_catalog_item_the_engine_has_not_registered_is_never_passed(self, tmp_path):
        """拿真实目录逐项过一遍：没登记的（含确定性项）一律「暂不支持」，没有一项被判成通过 / 不通过。"""
        rows = catalog_rows()
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)
        unregistered = [row for row in rows if (row["group_key"], row["item_key"]) not in CHECKS]
        assert len(rows) > 100

        statuses = {}
        for row in unregistered:
            one = sx.judge(document, results, sx.item(row["group_key"], row["item_key"], True, raw="示例要求"))
            statuses[(row["group_key"], row["item_key"])] = one.outcome.status

        assert set(statuses.values()) <= {NOT_SUPPORTED}
        # 首批 8 项都在目录里
        in_catalog = {(row["group_key"], row["item_key"]) for row in rows}
        assert FIRST_BATCH_KEYS <= in_catalog

    def test_registered_checks_are_evaluated_on_a_normal_document(self, tmp_path):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)
        values = {
            "font_names": ["宋体"], "size_half_points": 28, "standard_black": True, "no_color": True,
            "line_spacing": {"rule": "exact", "pt": 25.0}, "margin_top_cm": 2.5, "margin_bottom_cm": 2.5,
            "margin_left_cm": 2.5, "margin_right_cm": 2.5, "no_header_footer": True,
        }
        statuses = {
            key: sx.judge(document, results, sx.item(key[0], key[1], values[key[1]], raw="示例要求")).outcome.status
            for key in sorted(FIRST_BATCH_KEYS)
        }
        # 正文全部合规；标题字号是三号（32 半磅），按「标题通用字号 = 28」判会不合规——总之是判过的，不是暂不支持
        assert statuses[("body", "size_half_points")] == PASSED and statuses[("heading", "size_half_points")] == FAILED
        assert NOT_SUPPORTED not in statuses.values()


class TestSkipped:
    def test_disabled_item_is_skipped_even_if_the_engine_does_not_implement_it(self, tmp_path):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)

        one = sx.judge(document, results, sx.item("body", "align", True, enabled=False))

        assert one.outcome.status == SKIPPED and one.outcome.coverage_note == "检查项已停用，未检查"

    def test_blank_requirement_is_skipped_before_the_registry_is_consulted(self, tmp_path):
        document, results = sx.load(sx.sample(body(fx.text_p(sx.LONG))), tmp_path)

        blank = sx.judge(document, results, sx.item("body", "align", True, raw="   "))
        unset = sx.judge(document, results, sx.item("body", "font_names", None, raw="正文采用宋体"))
        switched_off = sx.judge(document, results, sx.item("pagesetup", "no_header_footer", False, raw="不得插入页眉页脚"))

        assert blank.outcome.status == SKIPPED and blank.outcome.coverage_note == "要求未设置，未检查"
        assert unset.outcome.status == SKIPPED and unset.outcome.coverage_note == "要求未设置（None），未检查"
        assert switched_off.outcome.status == SKIPPED and switched_off.outcome.coverage_note == "开关为「否」，本项不检查"
        for one in (blank, unset, switched_off):
            assert one.outcome.violations == () and one.outcome.violation_count == 0


# ---------------------------------------------------------------------------
# 判不准的文字：没有违规时转需人工确认；有违规时照常不通过，但覆盖说明里写明还有多少没判准
# ---------------------------------------------------------------------------


def test_violations_plus_undetermined_text_is_failed_and_says_how_much_was_not_judged(tmp_path):
    """东亚字体走主题、文档没有主题部件（解析不出来），另有一段直接写死黑体（真违规）。"""
    builder = sx.sample(
        body(fx.text_run_p(sx.LONG, sx.FONT_HEI), fx.text_p(sx.LONG)), doc_defaults=sx.THEME_DEFAULTS, with_theme=False
    )
    document, results = sx.load(builder, tmp_path)

    one = sx.judge(document, results, sx.item("body", "font_names", ["宋体"]))

    outcome = one.outcome
    assert outcome.status == FAILED and outcome.violation_count == 1
    assert outcome.violations[0].actual_display == "黑体 %d 字" % len(sx.LONG)
    assert outcome.coverage_note == "另有 %d 个字的字体解析不出来（判不准），未计入" % len(sx.LONG)


def test_only_undetermined_text_needs_confirmation(tmp_path):
    builder = sx.sample(body(fx.text_p(sx.LONG)), doc_defaults=sx.THEME_DEFAULTS, with_theme=False)
    document, results = sx.load(builder, tmp_path)

    one = sx.judge(document, results, sx.item("body", "font_names", ["宋体"]))

    assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
    assert one.outcome.coverage_note == "有 %d 个字的字体解析不出来（判不准），需人工确认" % len(sx.LONG)
    assert one.outcome.actual_summary == "未识别 100%（{}字）".format(len(sx.LONG))


# ---------------------------------------------------------------------------
# 文字填充（w14:textFill）盖过 w:color：实色填充文档模型能算出颜色，按填充色判；算不出颜色的填充才转需人工确认
# ---------------------------------------------------------------------------

#: Word 2010 起的文字填充：这里 w:color 写的是黑，实际显示由填充色决定（红）
TEXT_FILL_RED = (
    '<w:color w:val="000000"/><w14:textFill><w14:solidFill><w14:srgbClr w14:val="FF0000"/></w14:solidFill></w14:textFill>'
)
#: 渐变填充：算不出「是什么颜色」
TEXT_FILL_GRADIENT = (
    '<w:color w:val="000000"/><w14:textFill><w14:gradFill><w14:gsLst>'
    '<w14:gs w14:pos="0"><w14:srgbClr w14:val="FF0000"/></w14:gs>'
    '<w14:gs w14:pos="100000"><w14:srgbClr w14:val="0000FF"/></w14:gs></w14:gsLst>'
    '<w14:lin w14:ang="0"/></w14:gradFill></w14:textFill>'
)


def test_text_fill_overrides_w_color_for_the_colour_check(tmp_path):
    """w:color 写的是黑、文字填充是红：文字显示的是红色，按填充色判违规（模型解析填充色之前这一项只能转需人工确认）。"""
    paragraph = fx.text_run_p(sx.LONG, TEXT_FILL_RED)
    document, results = sx.load(sx.sample(body(paragraph)), tmp_path)
    assert not any("w14:" in warning for warning in document.warnings)
    run = document.paragraphs[1].runs[0]  # 第 1 段是标题，正文在第 2 段
    assert run.props.color is not None and run.props.color.rgb == "FF0000"
    assert run.props.text_fill == run.props.color

    one = sx.judge(document, results, sx.item("body", "standard_black", True))

    assert one.outcome.status == FAILED and one.outcome.violation_count == 1
    # 同一种填充不影响字体 / 字号（填充不改变字体和字号）
    font = sx.judge(document, results, sx.item("body", "font_names", ["宋体"]))
    assert font.outcome.status == PASSED


def test_text_fill_black_is_a_definite_pass(tmp_path):
    """WPS 常见写法：w:color 黑 + 实色填充主题文字色 tx1（黑）——给出确定结论，不再转需人工确认。"""
    fill = ('<w:color w:val="000000" w:themeColor="text1"/>'
            '<w14:textFill><w14:solidFill><w14:schemeClr w14:val="tx1"/></w14:solidFill></w14:textFill>')
    document, results = sx.load(sx.sample(body(fx.text_run_p(sx.LONG, fill))), tmp_path)

    one = sx.judge(document, results, sx.item("body", "standard_black", True))

    assert one.outcome.status == PASSED and one.outcome.violations == ()
    assert document.paragraphs[1].runs[0].props.color.rgb == "000000"


def test_text_fill_the_model_cannot_read_needs_confirmation_for_the_colour_check(tmp_path):
    """渐变填充算不出颜色：没查出违规时不判通过（同一个 warning 不影响字体 / 字号）。"""
    paragraph = fx.text_run_p(sx.LONG, TEXT_FILL_GRADIENT)
    document, results = sx.load(sx.sample(body(paragraph)), tmp_path)
    assert any("w14:gradFill" in warning for warning in document.warnings)

    one = sx.judge(document, results, sx.item("body", "standard_black", True))

    assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
    assert "w14:gradFill" in one.outcome.coverage_note and "需人工确认" in one.outcome.coverage_note
    font = sx.judge(document, results, sx.item("body", "font_names", ["宋体"]))
    assert font.outcome.status == PASSED


def test_text_fill_does_not_hide_a_real_violation(tmp_path):
    """渐变填充盖着一段 w:color 自己就写成红色的文字：不依赖填充色也是违规，照报。"""
    red = TEXT_FILL_GRADIENT.replace('w:val="000000"', 'w:val="FF0000"', 1)
    document, results = sx.load(sx.sample(body(fx.text_run_p(sx.LONG, red))), tmp_path)

    one = sx.judge(document, results, sx.item("body", "standard_black", True))

    assert one.outcome.status == FAILED and one.outcome.violation_count == 1
    assert "w14:gradFill" in one.outcome.coverage_note  # 覆盖说明里仍写明有算不出来的填充
