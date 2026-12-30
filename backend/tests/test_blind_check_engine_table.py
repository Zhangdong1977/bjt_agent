"""表格文字与边框类检查（services/blind_check_engine/checks_table.py，任务 17）。纯内存拼 XML，不连库、不联网。"""

from __future__ import annotations

import pytest

from backend.services.blind_check_engine import checks_table as ct
from backend.services.blind_check_engine.types import FAILED, NOT_APPLICABLE, PASSED, finalize
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

TBLPR = '<w:tblW w:w="0" w:type="auto"/>'
TEXT_A = "投标人基本情况表"
TEXT_B = "本项目位于西安市高新区"
TEXT_C = "注册资本金人民币伍佰万元整"


def cell(text: str, tcpr: str = "", run_props: str = "", para_props: str = "") -> str:
    return fx.tc(fx.text_run_p(text, run_props, para_props), tcpr)


def empty_cell(tcpr: str = "") -> str:
    return fx.tc(fx.p(""), tcpr)


def row(*cells: str, trpr: str = "") -> str:
    return fx.tr(list(cells), trpr)


def table(rows, tblpr: str = TBLPR, columns: int = 2) -> str:
    return fx.table(rows, tblpr, [3000] * columns)


def table_style(attr: str = "type") -> str:
    """表格样式 TblRed：表级边框红色 1.5 磅双线、内框线黑色 1 磅单线、段落居中 1.5 倍行距、文字黑体小四；
    首行条件格式：底纹深红、上边线 3 磅、垂直居中；隔行条件格式：底纹浅灰。

    ``attr`` 是 ``w:tblStylePr`` 上写条件类型的属性名：OOXML 规定是 ``w:type``；文档模型目前只认 ``w:val``
    （见 test_conditional_format_written_as_type_is_not_silently_passed）。
    """
    return (
        '<w:style w:type="table" w:styleId="TblRed"><w:name w:val="Sample Red"/>'
        '<w:pPr><w:jc w:val="center"/><w:spacing w:line="360" w:lineRule="auto"/></w:pPr>'
        '<w:rPr><w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="黑体"/><w:sz w:val="24"/><w:szCs w:val="24"/></w:rPr>'
        '<w:tblPr><w:tblBorders>'
        '<w:top w:val="double" w:sz="12" w:color="FF0000"/><w:left w:val="double" w:sz="12" w:color="FF0000"/>'
        '<w:bottom w:val="double" w:sz="12" w:color="FF0000"/><w:right w:val="double" w:sz="12" w:color="FF0000"/>'
        '<w:insideH w:val="single" w:sz="8" w:color="auto"/><w:insideV w:val="single" w:sz="8" w:color="auto"/>'
        '</w:tblBorders></w:tblPr>'
        '<w:tblStylePr w:%s="firstRow"><w:rPr><w:b/></w:rPr><w:tcPr><w:shd w:val="clear" w:color="auto" w:fill="C00000"/>'
        '<w:tcBorders><w:top w:val="single" w:sz="24" w:color="000000"/></w:tcBorders><w:vAlign w:val="center"/></w:tcPr></w:tblStylePr>'
        '<w:tblStylePr w:%s="band1Horz"><w:tcPr><w:shd w:val="clear" w:color="auto" w:fill="D9D9D9"/></w:tcPr></w:tblStylePr>'
        '</w:style>' % (attr, attr)
    )


#: 按 OOXML 规定写的表格样式（真实文档的写法）
TABLE_STYLE = table_style("type")
#: 文档模型目前能解析条件格式的写法（w:val）
TABLE_STYLE_PARSED = table_style("val")

STYLED_TBLPR = '<w:tblStyle w:val="TblRed"/><w:tblW w:w="0" w:type="auto"/><w:tblLook w:val="04A0" w:firstRow="1" w:lastRow="0" w:firstColumn="1" w:lastColumn="0" w:noHBand="0" w:noVBand="1"/>'


def build(body: str, styles: str = sx.HEADING_STYLES + TABLE_STYLE_PARSED, **kwargs):
    return sx.sample(body=body, styles=styles, **kwargs)


def styled(rows, columns: int = 2) -> str:
    """套了表格样式 TblRed 的表格（首行条件格式启用、隔行底纹关闭）；样式按文档模型目前能解析的写法（w:val）。"""
    return table(rows, STYLED_TBLPR, columns)


def build_ooxml(body: str, **kwargs):
    """样式按 OOXML 规定写（w:tblStylePr w:type=…）的文档——真实文档的写法。"""
    return sx.sample(body=body, styles=sx.HEADING_STYLES + TABLE_STYLE, **kwargs)


def two_by_two(a: str = TEXT_A, b: str = TEXT_B, c: str = TEXT_C, d: str = TEXT_B) -> str:
    return table([row(cell(a), cell(b)), row(cell(c), cell(d))])


def judge(document, results, key: str, value):
    return sx.judge(document, results, sx.item("figure", key, value, **{"group_label": "图表"})).outcome


def labels(outcome) -> list[str]:
    return [record.location_label for record in outcome.violations]


# ---------------------------------------------------------------------------
# 图表字体 / 图表字号
# ---------------------------------------------------------------------------


def test_figure_font_passes_when_table_text_uses_required_font(tmp_path):
    document, results = sx.load(build(two_by_two()), tmp_path)
    outcome = judge(document, results, "font_names", ["宋体"])
    assert outcome.status == PASSED, outcome.coverage_note
    assert outcome.violation_count == 0
    assert "宋体" in outcome.actual_summary


def test_figure_font_reports_each_offending_cell_with_table_location(tmp_path):
    builder = build(table([row(cell(TEXT_A), cell(TEXT_B, run_props=sx.FONT_HEI)), row(cell(TEXT_C), cell(TEXT_B, run_props=sx.FONT_KAI))]))
    document, results = sx.load(builder, tmp_path)
    outcome = judge(document, results, "font_names", ["宋体"])
    assert outcome.status == FAILED and outcome.violation_count == 2
    assert labels(outcome) == ["表 1 第 1 行第 2 列", "表 1 第 2 行第 2 列"]
    first = outcome.violations[0]
    assert first.actual_value == [{"font": "黑体", "chars": len(TEXT_B), "spans": [[0, len(TEXT_B)]]}]
    assert first.actual_display == "黑体 %d 字" % len(TEXT_B)
    assert "要求宋体" in first.detail and first.excerpt == TEXT_B
    assert first.paragraph_index == 2 and first.story == "main"  # 表格是正文最前面的块：第 1 段是第 1 行第 1 列
    assert "黑体" in outcome.actual_summary and "楷体" in outcome.actual_summary


def test_figure_font_accepts_english_alias_of_the_required_font(tmp_path):
    document, results = sx.load(build(two_by_two()), tmp_path)
    outcome = judge(document, results, "font_names", ["SimSun"])
    assert outcome.status == PASSED and outcome.violation_count == 0, outcome.coverage_note


def test_figure_size_skips_cells_shorter_than_min_text_len(tmp_path):
    document, results = sx.load(build(table([row(cell("1", run_props=sx.SIZE_21), cell(TEXT_B))])), tmp_path)
    assert judge(document, results, "size_half_points", 28).status == PASSED
    strict = ct.check_figure_size(document, results, 28, min_text_len=1).violations
    assert [record.location_label for record in strict] == ["表 1 第 1 行第 1 列"]


def test_figure_font_unresolvable_theme_font_needs_confirmation(tmp_path):
    body = table([row(cell(TEXT_A)), row(cell(TEXT_B))])
    document, results = sx.load(build(body, doc_defaults=sx.THEME_DEFAULTS, with_theme=False), tmp_path)
    outcome = judge(document, results, "font_names", ["宋体"])
    assert outcome.status == "needs_confirmation" and outcome.violation_count == 0
    assert "字体解析不出来" in outcome.coverage_note


def test_figure_size_mixed_sizes_in_one_paragraph_are_both_listed(tmp_path):
    paragraph = fx.p(fx.r("小四", '<w:sz w:val="24"/><w:szCs w:val="24"/>') + fx.r(TEXT_B))
    document, results = sx.load(build(table([row(fx.tc(paragraph))])), tmp_path)
    outcome = judge(document, results, "size_half_points", 28)
    assert outcome.status == FAILED and outcome.violation_count == 1
    record = outcome.violations[0]
    assert record.actual_value == [{"half_points": 24, "chars": 2, "spans": [[0, 2]]}]
    assert record.actual_display == "小四（12磅） 2 字" and "要求四号（14磅）" in record.detail


def test_figure_size_no_table_text_is_not_applicable(tmp_path):
    document, results = sx.load(build(table([row(empty_cell())])), tmp_path)
    outcome = judge(document, results, "size_half_points", 28)
    assert outcome.status == NOT_APPLICABLE and "没有可检查的对象" in outcome.coverage_note


def test_figure_font_bad_requirement_shape_is_unsupported(tmp_path):
    document, results = sx.load(build(two_by_two()), tmp_path)
    assert judge(document, results, "font_names", "宋体").status == "not_supported"
    assert judge(document, results, "font_names", ["Arial"]).status == "not_supported"
    assert judge(document, results, "size_half_points", "14").status == "not_supported"


# ---------------------------------------------------------------------------
# 表内字体 / 字号统一（table_font_check / table_size_check）
# ---------------------------------------------------------------------------


def test_table_font_uniform_passes_and_reports_the_minority_font(tmp_path):
    body = table([row(cell(TEXT_A), cell(TEXT_B)), row(cell(TEXT_C), cell(TEXT_A))])
    document, results = sx.load(build(body), tmp_path)
    assert judge(document, results, "table_font_check", True).status == PASSED
    mixed = build(table([row(cell(TEXT_A), cell(TEXT_B)), row(cell(TEXT_C, run_props=sx.FONT_HEI), cell(TEXT_A))]))
    document, results = sx.load(mixed, tmp_path)
    outcome = judge(document, results, "table_font_check", True)
    assert outcome.status == FAILED and labels(outcome) == ["表 1 第 2 行第 1 列"]
    assert outcome.violations[0].actual_value[0]["font"] == "黑体"
    assert "表内字体统一" in outcome.violations[0].detail


def test_table_size_uniform_judges_each_table_separately(tmp_path):
    body = two_by_two() + table([row(cell(TEXT_A, run_props=sx.SIZE_21), cell(TEXT_B, run_props=sx.SIZE_21))])
    document, results = sx.load(build(body), tmp_path)
    assert judge(document, results, "table_size_check", True).status == PASSED
    body = two_by_two() + table([row(cell(TEXT_A, run_props=sx.SIZE_21), cell(TEXT_B))])
    document, results = sx.load(build(body), tmp_path)
    outcome = judge(document, results, "table_size_check", True)
    assert labels(outcome) == ["表 2 第 1 行第 1 列"]  # 字数最多的是四号（11 字），五号的那一格是少数
    assert outcome.violations[0].actual_value == [{"half_points": 21, "chars": len(TEXT_A), "spans": [[0, len(TEXT_A)]]}]


def test_uniform_checks_require_a_true_switch(tmp_path):
    document, results = sx.load(build(two_by_two()), tmp_path)
    assert judge(document, results, "table_font_check", "是").status == "not_supported"
    assert judge(document, results, "table_size_check", 1).status == "not_supported"


# ---------------------------------------------------------------------------
# 表格文字对齐 / 首行缩进 / 行距 / 单元格垂直对齐
# ---------------------------------------------------------------------------

CENTER = '<w:jc w:val="center"/>'
INDENT_2_CHARS = '<w:ind w:firstLineChars="200" w:firstLine="560"/>'
INDENT_1_TWIPS = '<w:ind w:firstLine="280"/>'  # 四号字 14 磅 = 280 缇 = 1 个字符
BOTTOM_CELL = '<w:vAlign w:val="bottom"/>'


def test_table_text_align_implicit_left_passes_and_center_is_reported(tmp_path):
    document, results = sx.load(build(two_by_two()), tmp_path)
    assert judge(document, results, "tbl_text_align", "left").status == PASSED
    outcome = judge(document, results, "tbl_text_align", "center")
    assert outcome.status == FAILED and outcome.violation_count == 4
    record = outcome.violations[0]
    assert record.actual_value == {"align": "left"} and record.actual_display == "左对齐（未显式设置）"
    assert "要求居中；本段实际是左对齐（未显式设置，按左对齐）" in record.detail
    assert record.char_start is None and record.location_label == "表 1 第 1 行第 1 列"


def test_table_text_align_mixed_paragraphs_and_bad_requirement(tmp_path):
    body = table([row(cell(TEXT_A, para_props=CENTER), cell(TEXT_B)), row(cell(TEXT_C, para_props=CENTER), cell(TEXT_B, para_props=CENTER))])
    document, results = sx.load(build(body), tmp_path)
    outcome = judge(document, results, "tbl_text_align", "center")
    assert labels(outcome) == ["表 1 第 1 行第 2 列"] and "居中 75%" in outcome.actual_summary
    assert judge(document, results, "tbl_text_align", "justify").status == "not_supported"
    assert judge(document, results, "tbl_text_align", 1).status == "not_supported"


def test_table_text_align_alignment_from_table_style_counts(tmp_path):
    document, results = sx.load(build(two_by_two(), ), tmp_path)
    assert judge(document, results, "tbl_text_align", "center").status == FAILED
    document, results = sx.load(build(styled([row(cell(TEXT_A), cell(TEXT_B)), row(cell(TEXT_C), cell(TEXT_B))])), tmp_path)
    assert judge(document, results, "tbl_text_align", "center").status == PASSED  # 表格样式的段落格式：居中
    assert judge(document, results, "tbl_text_align", "left").status == FAILED


def test_table_first_indent_zero_by_default_and_two_chars_reported(tmp_path):
    document, results = sx.load(build(two_by_two()), tmp_path)
    assert judge(document, results, "tbl_first_indent", 0).status == PASSED
    body = table([row(cell(TEXT_A, para_props=INDENT_2_CHARS), cell(TEXT_B)), row(cell(TEXT_C, para_props=INDENT_1_TWIPS), cell(TEXT_B))])
    document, results = sx.load(build(body), tmp_path)
    outcome = judge(document, results, "tbl_first_indent", 0)
    assert labels(outcome) == ["表 1 第 1 行第 1 列", "表 1 第 2 行第 1 列"]
    assert [record.actual_value for record in outcome.violations] == [{"chars": 2.0}, {"chars": 1.0}]
    assert outcome.violations[0].actual_display == "2字符"
    assert judge(document, results, "tbl_first_indent", 2).status == FAILED  # 280 缇 = 1 个字符
    ranged = judge(document, results, "tbl_first_indent", {"min": 0.5, "max": 1.5})
    assert labels(ranged) == ["表 1 第 1 行第 1 列", "表 1 第 1 行第 2 列", "表 1 第 2 行第 2 列"]  # 2 字符超上界、未缩进的 0 低于下界
    assert judge(document, results, "tbl_first_indent", {"min": 0, "max": 2}).status == PASSED
    assert judge(document, results, "tbl_first_indent", "2").status == "not_supported"


def test_table_line_spacing_follows_effective_paragraph_format(tmp_path):
    document, results = sx.load(build(two_by_two()), tmp_path)
    assert judge(document, results, "tbl_line_spacing", {"rule": "exact", "pt": 25}).status == PASSED  # 文档默认值：固定值 25 磅
    single = judge(document, results, "tbl_line_spacing", {"rule": "single"})
    assert single.status == FAILED and single.violations[0].actual_value == {"rule": "exact", "pt": 25.0}
    assert single.violations[0].actual_display == "固定值25磅" and single.violations[0].char_start is None
    one_half = judge(document, results, "tbl_line_spacing", {"rule": "multiple", "multiple": 1.5})
    assert one_half.status == FAILED
    assert judge(document, results, "tbl_line_spacing", "25磅").status == "not_supported"


def test_table_line_spacing_brought_by_table_style(tmp_path):
    document, results = sx.load(build(styled([row(cell(TEXT_A), cell(TEXT_B))])), tmp_path)
    assert judge(document, results, "tbl_line_spacing", {"rule": "multiple", "multiple": 1.5}).status == PASSED
    assert judge(document, results, "tbl_line_spacing", {"rule": "exact", "pt": 25}).status == FAILED


def test_cell_valign_implicit_top_and_style_first_row_center(tmp_path):
    document, results = sx.load(build(two_by_two()), tmp_path)
    assert judge(document, results, "cell_valign", "top").status == PASSED
    top = judge(document, results, "cell_valign", "top")
    assert "顶端对齐（未显式设置） 100%" in top.actual_summary
    assert judge(document, results, "cell_valign", "center").status == FAILED
    document, results = sx.load(build(styled([row(cell(TEXT_A), cell(TEXT_B)), row(cell(TEXT_C), cell(TEXT_B))])), tmp_path)
    centered = judge(document, results, "cell_valign", "center")
    assert labels(centered) == ["表 1 第 2 行第 1 列", "表 1 第 2 行第 2 列"]  # 首行的「居中」来自表格样式的 firstRow 条件格式
    assert centered.violations[0].actual_value == {"valign": None}
    assert judge(document, results, "cell_valign", "top").violations[0].actual_value == {"valign": "center"}
    assert judge(document, results, "cell_valign", "middle").status == "not_supported"


def test_cell_valign_direct_format_overrides_table_style(tmp_path):
    body = table([row(cell(TEXT_A, tcpr=BOTTOM_CELL), cell(TEXT_B)), row(cell(TEXT_C), cell(TEXT_B))])
    document, results = sx.load(build(styled([row(cell(TEXT_A, tcpr=BOTTOM_CELL), cell(TEXT_B)), row(cell(TEXT_C), cell(TEXT_B))])), tmp_path)
    outcome = judge(document, results, "cell_valign", "center")
    assert labels(outcome) == ["表 1 第 1 行第 1 列", "表 1 第 2 行第 1 列", "表 1 第 2 行第 2 列"]
    assert outcome.violations[0].actual_display == "底端对齐"


def test_conditional_format_written_as_type_is_judged_like_the_legacy_spelling(tmp_path):
    """真实文档把条件类型写在 w:tblStylePr/@w:type。文档模型 2026-12-18 起读得出（以前只认 w:val、读不出首行居中，
    只能落需人工确认）：现在首行居中按样式判定——要求「居中」时首行合规、第 2 行的两个格不合规。"""
    body = styled([row(cell(TEXT_A), cell(TEXT_B)), row(cell(TEXT_C), cell(TEXT_B))])
    document, results = sx.load(build_ooxml(body), tmp_path)
    assert document.tables[0].rows[0].cells[0].conditionals and document.tables[0].rows[0].cells[0].v_align == "center"
    outcome = judge(document, results, "cell_valign", "center")
    assert outcome.status == "failed" and outcome.violation_count == 2
    assert [record.location_label for record in outcome.violations] == ["表 1 第 2 行第 1 列", "表 1 第 2 行第 2 列"]
    assert "tblStylePr" not in outcome.coverage_note


# ---------------------------------------------------------------------------
# 单元格底色（no_cell_color）
# ---------------------------------------------------------------------------

YELLOW_CELL = '<w:shd w:val="clear" w:color="auto" w:fill="FFFF00"/>'
WHITE_CELL = '<w:shd w:val="clear" w:color="auto" w:fill="FFFFFF"/>'
THEME_CELL = '<w:shd w:val="clear" w:color="auto" w:themeFill="accent1"/>'


def test_no_cell_color_reports_each_colored_cell(tmp_path):
    body = table([row(cell(TEXT_A, tcpr=YELLOW_CELL), cell(TEXT_B)), row(cell(TEXT_C), cell(TEXT_B, tcpr=RED_FILL))])
    document, results = sx.load(build(body), tmp_path)
    outcome = judge(document, results, "no_cell_color", True)
    assert outcome.status == FAILED and labels(outcome) == ["表 1 第 1 行第 1 列", "表 1 第 2 行第 2 列"]
    first = outcome.violations[0]
    assert first.actual_value == {"fill": "FFFF00", "pattern": "clear"} and first.actual_display == "黄色（FFFF00）"
    assert "不允许单元格涂色；本格填了黄色（FFFF00）" in first.detail and first.excerpt == TEXT_A
    assert first.paragraph_index == 1 and first.char_start is None
    assert outcome.violations[1].actual_display == "红色（FF0000）"
    assert "设了底纹的单元格 2 个，其中涂色 2 个" in outcome.actual_summary


def test_no_cell_color_without_or_white_shading(tmp_path):
    document, results = sx.load(build(two_by_two()), tmp_path)
    outcome = judge(document, results, "no_cell_color", True)
    assert outcome.status == NOT_APPLICABLE and "没有设置了底纹的单元格" in outcome.coverage_note
    document, results = sx.load(build(table([row(cell(TEXT_A, tcpr=WHITE_CELL), cell(TEXT_B))])), tmp_path)
    outcome = judge(document, results, "no_cell_color", True)
    assert outcome.status == PASSED and "填了纯白" in outcome.coverage_note
    assert judge(document, results, "no_cell_color", False).status == "skipped"  # 开关为否：引擎不调检查函数
    assert judge(document, results, "no_cell_color", "开").status == "not_supported"


def test_no_cell_color_unresolvable_theme_fill_needs_confirmation(tmp_path):
    document, results = sx.load(build(table([row(cell(TEXT_A, tcpr=THEME_CELL), cell(TEXT_B))]), with_theme=False), tmp_path)
    outcome = judge(document, results, "no_cell_color", True)
    assert outcome.status == "needs_confirmation" and "底纹" in outcome.coverage_note


def test_no_cell_color_sees_shading_brought_by_table_style(tmp_path):
    body = styled([row(cell(TEXT_A), cell(TEXT_B)), row(cell(TEXT_C), cell(TEXT_B))])
    document, results = sx.load(build(body), tmp_path)
    outcome = judge(document, results, "no_cell_color", True)
    assert labels(outcome) == ["表 1 第 1 行第 1 列", "表 1 第 1 行第 2 列", "表 1 第 2 行第 1 列", "表 1 第 2 行第 2 列"]
    assert [record.actual_value["fill"] for record in outcome.violations] == ["C00000", "C00000", "D9D9D9", "D9D9D9"]
    document, results = sx.load(build_ooxml(body), tmp_path)  # 规定写法（w:type）：2026-12-18 起文档模型读得出来，结论与上面相同
    outcome = judge(document, results, "no_cell_color", True)
    assert [record.actual_value["fill"] for record in outcome.violations] == ["C00000", "C00000", "D9D9D9", "D9D9D9"]


RED_FILL = '<w:shd w:val="clear" w:color="auto" w:fill="FF0000"/>'


# ---------------------------------------------------------------------------
# 表格线颜色 / 粗细 / 线型
# ---------------------------------------------------------------------------


def line(side: str, val: str = "single", size: int = 8, color: str = "000000") -> str:
    """一条边框线的 XML：``line("top", "double", 12, "FF0000")``。"""
    return '<w:%s w:val="%s" w:sz="%s" w:color="%s"/>' % (side, val, size, color)


def tbl_borders(top: str = "", left: str = "", bottom: str = "", right: str = "", inside_h: str = "", inside_v: str = "") -> str:
    """表级边框：没给的边都是黑色 1 磅单线。"""
    sides = {
        "top": top, "left": left, "bottom": bottom, "right": right, "insideH": inside_h, "insideV": inside_v,
    }
    return "<w:tblBorders>%s</w:tblBorders>" % "".join(value or line(side) for side, value in sides.items())


def black_table(**overrides: str) -> str:
    sides = {side: line(side) for side in ("top", "left", "bottom", "right", "insideH", "insideV")}
    sides.update(overrides)
    return table([row(cell(TEXT_A), cell(TEXT_B)), row(cell(TEXT_C), cell(TEXT_B))], TBLPR + "<w:tblBorders>%s</w:tblBorders>" % "".join(sides.values()))


def test_table_border_color_black_and_auto_pass_red_top_is_reported_per_table(tmp_path):
    document, results = sx.load(build(black_table()), tmp_path)
    outcome = judge(document, results, "tbl_border_color", True)
    assert outcome.status == PASSED, outcome.coverage_note
    document, results = sx.load(build(black_table(top=line("top", color="auto"))), tmp_path)
    assert judge(document, results, "tbl_border_color", True).status == PASSED
    document, results = sx.load(build(black_table(top=line("top", color="FF0000"))), tmp_path)
    outcome = judge(document, results, "tbl_border_color", True)
    assert outcome.status == FAILED and outcome.violation_count == 1
    record = outcome.violations[0]
    assert record.location_label == "表 1" and record.paragraph_index == 1  # 段序号跟第一处所在格的第一段走
    assert record.actual_value == [{"color": "FF0000", "kind": "rgb", "sides": ["表 1 第 1 行第 1 列上边线", "表 1 第 1 行第 2 列上边线"]}]
    assert record.actual_display == "红色（FF0000） 2 处" and "要求表格线须为黑色或自动色" in record.detail
    assert "可见表格线 12 处，不符合 2 处" in outcome.actual_summary


def test_table_border_color_cell_override_theme_color_and_no_lines(tmp_path):
    green = '<w:tcBorders><w:bottom w:val="single" w:sz="8" w:color="00B050"/></w:tcBorders>'
    document, results = sx.load(build(black_table()), tmp_path)
    body = table([row(cell(TEXT_A, tcpr=green), cell(TEXT_B)), row(cell(TEXT_C), cell(TEXT_B))], TBLPR + tbl_borders())
    document, results = sx.load(build(body), tmp_path)
    outcome = judge(document, results, "tbl_border_color", True)
    assert outcome.violations[0].actual_value[0]["sides"] == ["表 1 第 1 行第 1 列下边线"]  # 格子自己的边线优先于内框线
    themed = table([row(cell(TEXT_A), cell(TEXT_B))], TBLPR + "<w:tblBorders>%s</w:tblBorders>" % line("top", color="accent1").replace('w:color="accent1"', 'w:themeColor="accent1"'))
    document, results = sx.load(build(themed, with_theme=False), tmp_path)
    outcome = judge(document, results, "tbl_border_color", True)
    assert outcome.status == "needs_confirmation" and "处表格线" in outcome.coverage_note
    document, results = sx.load(build(two_by_two()), tmp_path)
    assert judge(document, results, "tbl_border_color", True).status == NOT_APPLICABLE
    assert judge(document, results, "tbl_border_color", "否").status == "not_supported"


def test_table_line_width_value_range_zero_and_unwritten_width(tmp_path):
    document, results = sx.load(build(black_table()), tmp_path)
    assert judge(document, results, "tbl_line_width_pt", 1).status == PASSED
    assert judge(document, results, "tbl_line_width_pt", {"min": 0.5, "max": 1.5}).status == PASSED
    document, results = sx.load(build(black_table(top=line("top", size=12))), tmp_path)
    outcome = judge(document, results, "tbl_line_width_pt", 0.5)
    assert outcome.status == FAILED and len(outcome.violations) == 1
    values = {entry["width_pt"]: entry for entry in outcome.violations[0].actual_value}
    assert values[1.5]["sides"] == ["表 1 第 1 行第 1 列上边线", "表 1 第 1 行第 2 列上边线"]
    assert values[1.0]["sides"][:2] == ["表 1 第 1 行第 1 列下边线", "表 1 第 1 行第 1 列左边线"]  # 每种取值只列前 8 处
    assert outcome.violations[0].actual_display == "1磅 10 处、1.5磅 2 处" and "要求表格线粗细为0.5磅" in outcome.violations[0].detail
    assert outcome.actual_summary == "可见表格线 12 处，不符合 12 处"  # 12 条线没有一条是 0.5 磅
    zero = judge(document, results, "tbl_line_width_pt", 0)
    assert zero.status == NOT_APPLICABLE and "不检查" in zero.coverage_note
    assert judge(document, results, "tbl_line_width_pt", "1磅").status == "not_supported"
    no_size = table([row(cell(TEXT_A), cell(TEXT_B))], TBLPR + "<w:tblBorders>%s</w:tblBorders>" % '<w:top w:val="single"/>')
    document, results = sx.load(build(no_size), tmp_path)
    assert judge(document, results, "tbl_line_width_pt", 1).status == "needs_confirmation"


def test_table_border_style_single_passes_double_and_dashed_reported(tmp_path):
    document, results = sx.load(build(black_table()), tmp_path)
    assert judge(document, results, "tbl_border_style", True).status == PASSED
    dashed = '<w:tcBorders><w:right w:val="dashed" w:sz="8" w:color="auto"/></w:tcBorders>'
    body = table([row(cell(TEXT_A, tcpr=dashed), cell(TEXT_B)), row(cell(TEXT_C), cell(TEXT_B))], TBLPR + tbl_borders())
    document, results = sx.load(build(body), tmp_path)
    outcome = judge(document, results, "tbl_border_style", True)
    assert outcome.violation_count == 1 and outcome.violations[0].actual_value == [{"style": "dashed", "sides": ["表 1 第 1 行第 1 列右边线"]}]
    assert outcome.violations[0].actual_display == "虚线 1 处" and "要求表格线为单实线" in outcome.violations[0].detail


def test_table_borders_brought_by_table_style_are_judged(tmp_path):
    """表格样式带来的边框：外框红色 1.5 磅双线、内框黑色自动色 1 磅单线；首行的上边线被条件格式改成 3 磅黑色单线。"""
    body = styled([row(cell(TEXT_A), cell(TEXT_B)), row(cell(TEXT_C), cell(TEXT_B))])
    document, results = sx.load(build(body), tmp_path)
    style = judge(document, results, "tbl_border_style", True)
    assert style.status == FAILED
    assert style.violations[0].actual_value == [{"style": "double", "sides": [
        "表 1 第 1 行第 1 列左边线", "表 1 第 1 行第 2 列右边线", "表 1 第 2 行第 1 列下边线",
        "表 1 第 2 行第 1 列左边线", "表 1 第 2 行第 2 列下边线", "表 1 第 2 行第 2 列右边线"]}]
    assert style.violations[0].actual_display == "双线 6 处" and style.actual_summary == "可见表格线 12 处，不符合 6 处"
    color = judge(document, results, "tbl_border_color", True)
    assert color.violations[0].actual_value[0]["color"] == "FF0000" and color.violations[0].actual_display.endswith("6 处")
    width = judge(document, results, "tbl_line_width_pt", 1)
    assert width.violations[0].actual_display == "1.5磅 6 处、3磅 2 处"  # 外框 1.5 磅；首行上边线被条件格式改成 3 磅
    assert judge(document, results, "tbl_line_width_pt", {"min": 1, "max": 3}).status == PASSED  # 外框 1.5、首行上边线 3、其余 1


# ---------------------------------------------------------------------------
# 表格文字环绕 / 整行空白 / 合并单元格 / 嵌套表格 / 无样式文档
# ---------------------------------------------------------------------------

FLOATING_TBLPR = '<w:tblpPr w:leftFrom="100" w:rightFrom="100" w:vertAnchor="paragraph" w:horzAnchor="margin" w:tblpXSpec="center"/>' + TBLPR


def test_table_no_wrap_flags_floating_tables(tmp_path):
    document, results = sx.load(build(two_by_two()), tmp_path)
    outcome = judge(document, results, "table_no_wrap", True)
    assert outcome.status == PASSED and outcome.actual_summary == "表格 1 张，其中浮动表格 0 张"
    document, results = sx.load(build(table([row(cell(TEXT_A), cell(TEXT_B))], FLOATING_TBLPR)), tmp_path)
    outcome = judge(document, results, "table_no_wrap", True)
    assert outcome.status == FAILED and outcome.violation_count == 1
    record = outcome.violations[0]
    assert record.location_label == "表 1" and record.actual_value == {"floating": True, "horizontal_anchor": "margin", "vertical_anchor": "paragraph"}
    assert record.actual_display == "浮动表格（文字环绕）" and record.paragraph_index == 1
    assert judge(document, results, "table_no_wrap", 1).status == "not_supported"


def test_no_empty_table_row_reports_only_fully_blank_rows(tmp_path):
    body = table([row(cell(TEXT_A), cell(TEXT_B)), row(cell(TEXT_C), empty_cell()), row(empty_cell(), empty_cell())])
    document, results = sx.load(build(body), tmp_path)
    outcome = judge(document, results, "no_empty_table_row", True)
    assert outcome.status == FAILED and outcome.violation_count == 1
    record = outcome.violations[0]
    assert record.location_label == "表 1 第 3 行" and record.actual_value == {"empty_row": 3} and record.paragraph_index is None
    assert "表 1 第 3 行的所有单元格都没有文字、图片或对象" in record.detail
    assert "表格行 3 行，其中整行空白 1 行" in outcome.actual_summary
    document, results = sx.load(build(two_by_two()), tmp_path)
    assert judge(document, results, "no_empty_table_row", True).status == PASSED


def test_no_empty_table_row_ignores_merged_continuation_hidden_and_nested_content(tmp_path):
    merged = table([
        row(cell(TEXT_A, '<w:vMerge w:val="restart"/>'), cell(TEXT_B)),
        row(empty_cell("<w:vMerge/>"), empty_cell()),  # 延续格跟着上面的合并格走：不算空行
        row(empty_cell(), cell("", "", "", "") + fx.tc(fx.p("") + table([row(cell(TEXT_C))], TBLPR, 1))),  # 嵌套表格里有文字
    ])
    document, results = sx.load(build(merged), tmp_path)
    outcome = judge(document, results, "no_empty_table_row", True)
    assert outcome.status == PASSED, outcome.coverage_note
    hidden = table([row(cell(TEXT_A), cell(TEXT_B)), row(empty_cell(), empty_cell(), trpr="<w:hidden/>")])
    document, results = sx.load(build(hidden), tmp_path)
    assert judge(document, results, "no_empty_table_row", True).status == PASSED


def test_merged_and_nested_cells_are_located_precisely(tmp_path):
    span = '<w:gridSpan w:val="2"/>'
    nested = table([row(cell(TEXT_C, run_props=sx.FONT_HEI))], TBLPR, 1)
    body = table([
        row(cell(TEXT_A, tcpr=span + YELLOW_CELL)),
        row(cell(TEXT_B), fx.tc(fx.p("") + nested)),
    ], TBLPR, 3)
    document, results = sx.load(build(body), tmp_path)
    assert judge(document, results, "no_cell_color", True).violations[0].location_label == "表 1 第 1 行第 1–2 列"
    font = judge(document, results, "font_names", ["宋体"])
    assert labels(font) == ["表 2（表 1 内） 第 1 行第 1 列"]
    assert font.violations[0].paragraph_index == 4 and font.violations[0].detail.startswith("要求宋体")


def test_styleless_document_direct_format_still_judged_the_rest_needs_confirmation(tmp_path):
    """没有样式部件的文档：直接写出来的格式照常判；没写的属性解析不出来，没查出违规时落需人工确认。"""
    builder = fx.PackageBuilder()
    builder.document(two_by_two() + sx.SECT_25)
    document, results = sx.load(builder, tmp_path)
    assert any("没有样式部件" in message for message in document.warnings)
    assert judge(document, results, "no_cell_color", True).status == NOT_APPLICABLE  # 结构性判定：不依赖样式层
    assert judge(document, results, "tbl_border_color", True).status == NOT_APPLICABLE
    font = judge(document, results, "font_names", ["宋体"])
    assert font.status == "needs_confirmation" and "没有样式部件" in font.coverage_note
    builder = fx.PackageBuilder()
    builder.document(table([row(cell(TEXT_A, run_props=sx.FONT_HEI), cell(TEXT_B))]) + sx.SECT_25)
    document, results = sx.load(builder, tmp_path)
    assert judge(document, results, "font_names", ["宋体"]).status == FAILED


def test_document_without_tables(tmp_path):
    document, results = sx.load(sx.sample(body=sx.structured_body(fx.text_p(sx.LONG))), tmp_path)
    assert judge(document, results, "tbl_border_color", True).status == "needs_confirmation"  # 登记表依赖 table_text
    assert judge(document, results, "table_no_wrap", True).status == "needs_confirmation"
    assert judge(document, results, "font_names", ["宋体"]).status == NOT_APPLICABLE
    assert judge(document, results, "size_half_points", 28).status == NOT_APPLICABLE


# ---------------------------------------------------------------------------
# 文本框纳入图表范围 / 参数型检测项 / 表格截图
# ---------------------------------------------------------------------------


def with_textbox(paragraphs: str, *, name: str = "文本框 1", descr: str = "") -> str:
    return two_by_two() + fx.p(fx.run(fx.anchored_text_box(paragraphs, name=name, descr=descr)))


def test_figure_font_includes_text_box_text_by_default(tmp_path):
    document, results = sx.load(build(with_textbox(fx.text_run_p(TEXT_B, run_props=sx.FONT_HEI))), tmp_path)
    outcome = judge(document, results, "font_names", ["宋体"])
    assert labels(outcome) == ["文本框 1"] and outcome.violations[0].detail.startswith("要求宋体")
    excluded = finalize(ct.check_figure_font(document, results, ["宋体"], include_textbox=False))
    assert excluded.status == PASSED and excluded.violations == ()
    document, results = sx.load(build(with_textbox(fx.text_run_p(TEXT_B, run_props=sx.SIZE_21))), tmp_path)
    assert labels(judge(document, results, "size_half_points", 28)) == ["文本框 1"]


def test_table_text_in_the_cover_region_is_left_out_like_task_12(tmp_path):
    """封面区里的表格文字不参与图表范围（与任务 12 的图表范围一致）：封面用表格排版时字体常与图表要求不同。"""
    big = sx.FONT_HEI + '<w:sz w:val="72"/><w:szCs w:val="72"/>'
    cover = fx.text_run_p("招 标 文 件", big, '<w:jc w:val="center"/>') + fx.text_run_p("（项目名称）", big, '<w:jc w:val="center"/>')
    body = cover + table([row(cell("投标单位：" + TEXT_A, run_props=sx.FONT_HEI))]) + fx.p(fx.run('<w:br w:type="page"/>'))
    document, results = sx.load(build(body + sx.structured_body(fx.text_p(sx.LONG))), tmp_path)
    table_indexes = [p.index for p in document.paragraphs if p.cell is not None]
    assert table_indexes and all(results.main[index - 1].in_cover for index in table_indexes)
    outcome = judge(document, results, "font_names", ["宋体"])
    assert outcome.status == NOT_APPLICABLE  # 封面区之外没有表格文字


def test_parameter_items_do_not_produce_violations(tmp_path):
    document, results = sx.load(build(two_by_two()), tmp_path)
    for key, value in (("min_text_len", 2), ("legacy_skip_font_size", True), ("textbox_as_figure", True)):
        outcome = judge(document, results, key, value)
        assert outcome.status == NOT_APPLICABLE and outcome.violation_count == 0, (key, outcome.coverage_note)
        assert "本项" in outcome.coverage_note
    assert "2 字" in judge(document, results, "min_text_len", 4).coverage_note
    assert "把这两项停用" in judge(document, results, "legacy_skip_font_size", True).coverage_note
    assert judge(document, results, "min_text_len", "2字").status == "not_supported"
    assert judge(document, results, "legacy_skip_font_size", False).status == "skipped"


def picture_body(*pictures: str) -> str:
    return two_by_two() + "".join(fx.p(fx.run(one)) for one in pictures)


def add_media(builder):
    builder.part("word/media/seal.png", fx.tiny_png(), fx.CT_PNG).relate("rIdPic", "image", "media/seal.png")
    return builder


def test_table_as_image_no_picture_is_not_applicable(tmp_path):
    document, results = sx.load(build(two_by_two()), tmp_path)
    outcome = judge(document, results, "table_as_image", True)
    assert outcome.status == NOT_APPLICABLE and "没有图片" in outcome.coverage_note
    assert judge(document, results, "table_as_image", "否").status == "not_supported"


def test_table_as_image_pictures_need_confirmation_with_hints(tmp_path):
    wide = 12 * 360000  # 12 厘米宽、4 厘米高：像整块表格截图
    body = picture_body(
        fx.inline_picture("rIdPic", name="表格截图", cx=wide, cy=4 * 360000, docpr_id=1),
        fx.inline_picture("rIdPic", name="图片 2", cx=600000, cy=600000, docpr_id=2),
    )
    document, results = sx.load(add_media(build(body)), tmp_path)
    outcome = judge(document, results, "table_as_image", True)
    assert outcome.status == "needs_confirmation" and outcome.violation_count == 0
    assert "疑似表格截图 1 处" in outcome.coverage_note and "名称或替代文字含「表」" in outcome.coverage_note
    assert "像整块表格截图" in outcome.coverage_note and "共 2 张图片" in outcome.coverage_note
    assert outcome.actual_summary == "图片 2 张，其中疑似表格截图 1 张"
    document, results = sx.load(add_media(build(picture_body(fx.inline_picture("rIdPic", name="图片 1")))), tmp_path)
    outcome = judge(document, results, "table_as_image", True)
    assert outcome.status == "needs_confirmation" and "无法从文件判断" in outcome.coverage_note

