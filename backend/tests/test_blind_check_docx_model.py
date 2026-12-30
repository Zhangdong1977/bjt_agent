"""文档模型的单元测试（model.py / segments.py / blocks.py / sections.py）。

覆盖：段落文字口径与 run 偏移（含 CJK、零宽字符、记号字符）、混合格式片段（segments.py）、段序号
（表格单元格里的段落算、文本框里的不算、内容控件算）、表格结构（gridSpan / vMerge / 表格属性 /
浮动表 / 表格样式条件格式）、节与页眉页脚（多节、不同纸张方向与页边距、首页不同、奇偶页不同、
沿用前一节、PAGE / NUMPAGES 域），以及 python-docx 生成的多节文档。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.services.blind_check_docx import (
    INLINE_OBJECT_CHAR,
    MARKER_CHARS,
    PAGE_BREAK_CHAR,
    TAB_CHAR,
    DocGrid,
    Field,
    Fonts,
    TableWidth,
    TextSegment,
    build_segments,
    detect_paper,
    iter_segments,
    load_docx,
)
from backend.services.blind_check_docx.sections import PAPER_SIZES
from backend.tests import blind_check_docx_fixtures as fx

pytestmark = pytest.mark.unit


def load(builder: fx.PackageBuilder, tmp_path: Path, name: str = "doc.docx"):
    return load_docx(builder.save(tmp_path / name))


def simple_package(body: str) -> fx.PackageBuilder:
    builder = fx.PackageBuilder()
    builder.theme().styles("").document(body + fx.SECT_A4)
    return builder


# ---------------------------------------------------------------------------
# 4. 混合格式：段落文字、run 偏移、segments
# ---------------------------------------------------------------------------


def mixed_paragraph() -> str:
    return fx.p(
        [
            fx.r("甲乙", "<w:b/>"),
            fx.r("丙", "<w:i/>"),
            fx.r("丁", "<w:b/>"),
            fx.r("戊\u200b", "<w:b/>"),
            fx.r("\ufeff己", "<w:b/>"),
            fx.r("庚辛"),
        ]
    )


class TestMixedFormattingSegments:
    def test_offsets_are_code_point_based_and_zero_width_chars_kept(self, tmp_path):
        doc = load(simple_package(mixed_paragraph()), tmp_path)
        paragraph = doc.paragraph(1)
        assert paragraph.text == "甲乙丙丁戊\u200b\ufeff己庚辛"
        assert [(run.char_start, run.char_end) for run in paragraph.runs] == [(0, 2), (2, 3), (3, 4), (4, 6), (6, 8), (8, 10)]
        assert "".join(run.text for run in paragraph.runs) == paragraph.text
        for run in paragraph.runs:
            assert paragraph.text[run.char_start:run.char_end] == run.text
        assert paragraph.text[3:8] == "丁戊\u200b\ufeff己"  # 零宽字符各占一个位置
        assert paragraph.visible_text == paragraph.text

    def test_adjacent_equal_runs_merge_into_one_segment(self, tmp_path):
        paragraph = load(simple_package(mixed_paragraph()), tmp_path).paragraph(1)
        segments = build_segments(paragraph)
        assert [(segment.text, segment.char_start, segment.char_end) for segment in segments] == [
            ("甲乙", 0, 2),
            ("丙", 2, 3),
            ("丁戊\u200b\ufeff己", 3, 8),
            ("庚辛", 8, 10),
        ]
        assert [segment.run_props.bold for segment in segments] == [True, None, True, None]
        assert [segment.run_props.italic for segment in segments] == [None, True, None, None]
        assert segments[0].run_props != segments[1].run_props
        assert segments[0].run_props == segments[2].run_props  # 相同格式、不相邻 → 不合并，但格式相等
        assert len(segments[0].runs) == 1
        assert len(segments[2].runs) == 3  # 丁 / 战 / 己 三个 run
        assert segments[2].runs[0] is paragraph.runs[2]
        # 片段首尾相接、拼起来就是整段
        assert "".join(segment.text for segment in segments) == paragraph.text
        assert segments[0].char_start == 0 and segments[-1].char_end == len(paragraph.text)
        for previous, current in zip(segments, segments[1:]):
            assert previous.char_end == current.char_start
        assert list(iter_segments(paragraph)) == list(segments)
        assert segments[3].run_props.size == 24  # 没写直接格式的片段带文档默认值
        assert segments[3].run_props.fonts == Fonts(ascii="Calibri", hAnsi="Calibri", eastAsia="宋体", cs="Calibri")

    def test_single_run_is_one_segment_and_empty_paragraph_has_none(self, tmp_path):
        body = fx.text_p("只有一段") + fx.p("") + fx.p(fx.run(fx.anchored_picture("rIdImg1"))) + fx.SECT_A4
        builder = fx.PackageBuilder()
        builder.theme().styles("").part("word/media/seal.png", fx.tiny_png(), fx.CT_PNG)
        builder.relate("rIdImg1", "image", "media/seal.png").document(body)
        doc = load(builder, tmp_path)
        single = build_segments(doc.paragraph(1))
        assert len(single) == 1
        assert (single[0].text, single[0].char_start, single[0].char_end) == ("只有一段", 0, 4)
        assert single[0].run_props == doc.paragraph(1).runs[0].props
        assert doc.paragraph(2).is_empty
        assert build_segments(doc.paragraph(2)) == ()
        assert not doc.paragraph(1).is_empty
        # 只有浮动图片（不占记号字符）的段落：没有文字片段
        assert doc.paragraph(3).text == ""
        assert build_segments(doc.paragraph(3)) == ()

    def test_textless_runs_attach_to_adjacent_segment(self, tmp_path):
        """域代码、浮动图形这类不占文字的 run 并到相邻片段上，不单独成段，但仍能从 segment.runs 找到。"""
        body = fx.p(
            [
                fx.run('<w:fldChar w:fldCharType="begin"/>', "<w:b/>"),
                fx.run('<w:instrText xml:space="preserve"> PAGE </w:instrText>', "<w:b/>"),
                fx.run('<w:fldChar w:fldCharType="separate"/>', "<w:b/>"),
                fx.r("12", "<w:b/>"),
                fx.run('<w:fldChar w:fldCharType="end"/>', "<w:b/>"),
                fx.r("页"),
                fx.run(fx.anchored_picture("rIdImg1")),
            ]
        ) + fx.SECT_A4
        builder = fx.PackageBuilder()
        builder.theme().styles("").part("word/media/seal.png", fx.tiny_png(), fx.CT_PNG)
        builder.relate("rIdImg1", "image", "media/seal.png").document(body)
        paragraph = load(builder, tmp_path).paragraph(1)
        assert paragraph.text == "12页"
        segments = build_segments(paragraph)
        assert [(segment.text, segment.char_start, segment.char_end) for segment in segments] == [("12", 0, 2), ("页", 2, 3)]
        assert len(segments[0].runs) == 5  # 域的四个无文字 run + "12"
        assert len(segments[1].runs) == 2  # "页" + 挂着浮动图片的 run
        assert segments[1].runs[1].text == ""

    def test_segment_equality_ignores_runs(self, tmp_path):
        paragraph = load(simple_package(mixed_paragraph()), tmp_path).paragraph(1)
        props = paragraph.runs[0].props
        assert TextSegment("甲", 0, 1, props) == TextSegment("甲", 0, 1, props, runs=(paragraph.runs[0],))
        assert TextSegment("甲", 0, 1, props) != TextSegment("甲", 0, 2, props)

    def test_marker_characters_and_astral_chars(self, tmp_path):
        paragraph_xml = fx.p(
            [
                fx.r("A"),
                fx.run("<w:tab/>"),
                fx.r("B"),
                fx.run("<w:br/>"),
                fx.r("C"),
                fx.run('<w:br w:type="page"/>'),
                fx.run('<w:br w:type="column"/>'),
                fx.run('<w:footnoteReference w:id="1"/>'),
                fx.run('<w:commentReference w:id="0"/>'),
                fx.run("<w:noBreakHyphen/>"),
                fx.run("<w:softHyphen/>"),
                fx.r("D\U0001d11e乙"),  # BMP 外的字符（音乐记号）按码点算 1 个
                fx.run('<w:sym w:font="Wingdings" w:char="F0FC"/>'),
            ]
        )
        doc = load(simple_package(paragraph_xml), tmp_path)
        assert "批注 id：0" in " ".join(doc.warnings)  # 批注引用没有对应的批注内容 → warning，不崩
        paragraph = doc.paragraph(1)
        assert paragraph.text == "A\tB\nC\x0c\x0e\x02\x05\u2011\u00adD\U0001d11e乙\uf0fc"
        assert paragraph.visible_text == "ABC\u2011\u00adD\U0001d11e乙\uf0fc"
        assert paragraph.contains_page_break is True
        assert MARKER_CHARS == frozenset("\t\n\x0c\x0e\x01\x02\x05")
        assert INLINE_OBJECT_CHAR == "\x01" and TAB_CHAR == "\t" and PAGE_BREAK_CHAR == "\x0c"
        assert [run.char_end for run in paragraph.runs] == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 14, 15]
        plain = load(simple_package(fx.text_p("普通")), tmp_path).paragraph(1)
        assert plain.contains_page_break is False

    def test_fields_code_excluded_result_included(self, tmp_path):
        body = fx.p(fx.r("第") + fx.field(" PAGE  \\* MERGEFORMAT ", "12") + fx.simple_field(" NUMPAGES ", "3")) + fx.SECT_A4
        paragraph = load(simple_package(body), tmp_path).paragraph(1)
        assert paragraph.text == "第123"
        assert [(field.instr, field.char_start, field.char_end, field.simple) for field in paragraph.fields] == [
            ("PAGE  \\* MERGEFORMAT", 1, 3, False),
            ("NUMPAGES", 3, 4, True),
        ]
        assert [field.name for field in paragraph.fields] == ["PAGE", "NUMPAGES"]
        assert Field().name == ""
        segments = build_segments(paragraph)
        assert len(segments) == 1 and segments[0].text == "第123"  # 全段同一种格式

    def test_whitespace_handling(self, tmp_path):
        body = (
            fx.p(fx.run("<w:t>  两端空白  </w:t>") + fx.run("<w:t>内部  空白</w:t>") + fx.run('<w:t xml:space="preserve">  保留  </w:t>'))
            + fx.SECT_A4
        )
        doc = load(simple_package(body), tmp_path)
        paragraph = doc.paragraph(1)
        assert paragraph.text == "两端空白内部  空白  保留  "
        assert doc.warnings == ['1 处 w:t 没有声明 xml:space="preserve"，首尾空白已按 Word 的做法去掉']

    def test_math_and_ruby(self, tmp_path):
        math = (
            "<m:oMathPara><m:oMath><m:r><m:t>E=mc</m:t></m:r><m:r><m:t>2</m:t></m:r></m:oMath></m:oMathPara>"
        )
        ruby = "<w:ruby><w:rubyBase>" + fx.r("汉") + "</w:rubyBase><w:rt>" + fx.r("hàn") + "</w:rt></w:ruby>"
        doc = load(simple_package(fx.p([math, ruby])), tmp_path)
        paragraph = doc.paragraph(1)
        assert paragraph.text == "E=mc2汉"  # 注音文字不进正文
        assert paragraph.runs[0].text == "E=mc2"
        assert "拼音指南" in doc.warnings[0]
        # 公式独占一段也一样
        doc = load(simple_package(math), tmp_path, "math.docx")
        assert doc.paragraph(1).text == "E=mc2" and doc.warnings == []


# ---------------------------------------------------------------------------
# 5. 段序号：表格单元格里的段落算、文本框里的段落不算
# ---------------------------------------------------------------------------


def auto_table(*cells: str, width: int = 4000) -> str:
    return fx.table(
        [fx.tr("".join(fx.tc(fx.text_p(cell)) for cell in cells))],
        '<w:tblW w:w="0" w:type="auto"/>',
        [width] * len(cells),
    )


def numbering_body() -> str:
    two_by_two = fx.table(
        [
            fx.tr(fx.tc(fx.text_p("A1")) + fx.tc(fx.text_p("A2"))),
            fx.tr(fx.tc(fx.text_p("A3")) + fx.tc(fx.text_p("A4"))),
        ],
        '<w:tblW w:w="0" w:type="auto"/>',
        [4000, 4000],
    )
    text_box = fx.anchored_text_box(fx.text_p("框一") + fx.text_p("框二") + fx.text_p("框三"))
    anchor_paragraph = fx.p([fx.run(text_box), fx.r("锚段")])
    content_control = "<w:sdt><w:sdtPr/><w:sdtContent>" + fx.text_p("控件段") + "</w:sdtContent></w:sdt>"
    nested = fx.table(
        [fx.tr(fx.tc(fx.text_p("外层格") + auto_table("内层格", width=2000) + fx.text_p("格内第二段")))],
        '<w:tblW w:w="0" w:type="auto"/>',
        [4000],
    )
    return fx.text_p("第一段") + two_by_two + anchor_paragraph + content_control + nested + fx.text_p("末段")


EXPECTED_MAIN = ["第一段", "A1", "A2", "A3", "A4", "锚段", "控件段", "外层格", "内层格", "格内第二段", "末段"]


class TestParagraphNumbering:
    def test_main_story_numbering_includes_table_cells_excludes_text_boxes(self, tmp_path):
        doc = load(simple_package(numbering_body()), tmp_path)
        assert doc.warnings == []
        assert [paragraph.text for paragraph in doc.paragraphs] == EXPECTED_MAIN
        assert [paragraph.index for paragraph in doc.paragraphs] == list(range(1, 12))
        assert [paragraph.index_in_story for paragraph in doc.paragraphs] == list(range(1, 12))
        assert all(paragraph.story == "main" for paragraph in doc.paragraphs)
        assert all(paragraph.part is None for paragraph in doc.paragraphs)
        assert all(paragraph.section_index == 0 for paragraph in doc.paragraphs)
        assert len(doc.paragraphs) == 11
        assert doc.paragraph(11).text == "末段"
        assert doc.paragraph(6).text == "锚段"  # 浮动文本框不在锚点段的文字里占位
        with pytest.raises(IndexError):
            doc.paragraph(0)
        with pytest.raises(IndexError):
            doc.paragraph(12)

    def test_text_box_paragraphs_are_a_separate_story(self, tmp_path):
        doc = load(simple_package(numbering_body()), tmp_path)
        assert len(doc.textboxes) == 1
        box = doc.textboxes[0]
        assert box.id == 1
        assert box.story == "main"  # 锚点所在的故事
        assert box.part is None
        assert box.anchor_paragraph == 6
        assert box.parent_textbox is None
        assert [paragraph.text for paragraph in box.paragraphs] == ["框一", "框二", "框三"]
        assert box.text == "框一\n框二\n框三"
        for number, paragraph in enumerate(box.paragraphs, start=1):
            assert paragraph.index is None
            assert paragraph.index_in_story == number
            assert paragraph.story == "textbox"
            assert paragraph.textbox_id == 1
            assert paragraph.table_index is None
        assert doc.paragraph(6).object_indexes == (0,)
        obj = doc.objects[0]
        assert obj.kind == "text_box"
        assert obj.textbox_id == 1
        assert obj.textbox_text == "框一\n框二\n框三"  # 框内各段以换行连接
        assert obj.paragraph_index == 6
        assert obj.wrap_type == "square"
        assert obj.name == "文本框 1"

    def test_iter_paragraphs_across_stories(self, tmp_path):
        doc = load(simple_package(numbering_body()), tmp_path)
        assert len(doc.iter_paragraphs()) == 14
        assert len(doc.iter_paragraphs(("main",))) == 11
        assert len(doc.iter_paragraphs(("textbox",))) == 3
        assert [p.text for p in doc.iter_paragraphs(("textbox", "main"))][:11] == EXPECTED_MAIN
        assert doc.iter_paragraphs(("header",)) == ()

    def test_table_structure_and_paragraph_links(self, tmp_path):
        doc = load(simple_package(numbering_body()), tmp_path)
        assert len(doc.tables) == 3
        first, outer, inner = doc.tables
        assert [table.index for table in doc.tables] == [1, 2, 3]
        assert all(table.story == "main" for table in doc.tables)
        assert first.first_paragraph == 2 and first.last_paragraph == 5
        assert first.column_count == 2
        assert first.grid_widths == (4000, 4000)
        assert len(first.rows) == 2
        assert first.cell_at(0, 1).text == "A2"
        assert first.cell_at(1, 0).paragraphs[0] is doc.paragraph(4)
        assert first.cell_at(2, 0) is None
        assert first.cell_at(0, 5) is None
        assert first.text == "A1\nA2\nA3\nA4"
        assert first.is_floating is False

        cell = doc.paragraph(2).cell
        assert cell.text == "A1"
        assert cell.index == 0 and cell.row_index == 0
        assert cell.grid_col_start == 0 and cell.grid_span == 1
        assert cell.v_merge is None
        assert cell.table is first
        assert cell.shading is None and cell.borders is None and cell.v_align is None
        assert doc.paragraph(2).in_table
        assert doc.paragraph(2).table_index == 1
        assert doc.paragraph(2).row_index == 0
        assert doc.paragraph(5).row_index == 1
        assert doc.paragraph(1).in_table is False and doc.paragraph(1).cell is None

        # 嵌套表：外层表先登记，里层表的 parent_table_index 指向外层表
        assert inner.parent_table_index == outer.index == 2
        assert outer.parent_table_index is None
        assert doc.paragraph(8).cell.nested_tables == (inner,)
        assert [p.text for p in doc.paragraph(8).cell.paragraphs] == ["外层格", "格内第二段"]
        assert doc.paragraph(9).table_index == 3
        assert inner.first_paragraph == 9 and inner.last_paragraph == 9

    def test_alternate_content_reads_only_one_branch(self, tmp_path):
        """mc:AlternateContent 的 DrawingML 版 + VML 回退版只读一枝，文本框里的段落不会被数两遍。"""
        drawingml_box = fx.anchored_text_box(fx.text_p("DML一") + fx.text_p("DML二"))
        vml_box = fx.vml_text_box(
            fx.text_p("VML一") + fx.text_p("VML二"), style="position:absolute;width:200pt;height:50pt"
        )
        known = '<mc:AlternateContent><mc:Choice Requires="wps">%s</mc:Choice><mc:Fallback>%s</mc:Fallback></mc:AlternateContent>' % (
            drawingml_box,
            vml_box,
        )
        unknown = '<mc:AlternateContent><mc:Choice Requires="w16se">%s</mc:Choice><mc:Fallback>%s</mc:Fallback></mc:AlternateContent>' % (
            drawingml_box.replace("DML", "不该被读到"),
            vml_box.replace("VML", "回退"),
        )
        doc = load(simple_package(fx.p(fx.run(known)) + fx.p(fx.run(unknown)) + fx.text_p("正文")), tmp_path)
        assert doc.warnings == []
        assert [paragraph.text for paragraph in doc.paragraphs] == ["", "", "正文"]
        assert len(doc.textboxes) == 2
        assert [p.text for p in doc.textboxes[0].paragraphs] == ["DML一", "DML二"]
        assert [p.text for p in doc.textboxes[1].paragraphs] == ["回退一", "回退二"]
        assert doc.textboxes[0].anchor_paragraph == 1 and doc.textboxes[1].anchor_paragraph == 2
        assert [obj.kind for obj in doc.objects] == ["text_box", "text_box"]

    def test_inline_text_box_occupies_a_marker_and_nested_boxes(self, tmp_path):
        inner = fx.anchored_text_box(fx.text_p("内层"), name="内层框")
        outer = fx.anchored_text_box(fx.text_p("外层") + fx.p(fx.run(inner)), name="外层框")
        inline = fx.inline_shape(text_box_body=fx.text_p("行内框"))
        body = fx.p([fx.r("前"), fx.run(inline), fx.r("后")]) + fx.p(fx.run(outer)) + fx.SECT_A4
        doc = load(simple_package(body), tmp_path)
        assert doc.paragraphs[0].text == "前\x01后"  # 行内文本框占一个记号字符
        assert doc.paragraphs[0].visible_text == "前后"
        assert len(doc.textboxes) == 3
        inline_box, outer_box, inner_box = doc.textboxes
        assert [box.id for box in doc.textboxes] == [1, 2, 3]
        assert [p.text for p in inline_box.paragraphs] == ["行内框"]
        assert inline_box.anchor_paragraph == 1
        assert outer_box.anchor_paragraph == 2 and outer_box.parent_textbox is None
        assert inner_box.parent_textbox == 2  # 框中框
        assert inner_box.story == "textbox" and inner_box.anchor_paragraph is None
        assert doc.paragraphs[1].text == ""  # 浮动的框不占位
        kinds = [obj.kind for obj in doc.objects]
        assert kinds == ["text_box", "text_box", "text_box"]
        assert doc.objects[0].inline is True and doc.objects[0].char_start == 1
        assert doc.shapes == doc.objects

    def test_text_box_in_header(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.theme().styles("").header(
            "header1.xml", fx.p(fx.run(fx.anchored_text_box(fx.text_p("页眉里的框") + auto_table("框内表格")))), "rIdH1"
        ).document(fx.text_p("正文") + fx.sect_pr(headers={"default": "rIdH1"}))
        doc = load(builder, tmp_path)
        assert doc.warnings == []
        box = doc.textboxes[0]
        assert box.story == "header"
        assert box.part == "word/header1.xml"
        assert box.anchor_paragraph is None
        assert [p.text for p in box.paragraphs] == ["页眉里的框", "框内表格"]
        assert box.paragraphs[1].table_index == 1  # 文本框里的表格也登记（故事仍是 textbox）
        assert doc.tables[0].story == "textbox"
        assert doc.tables[0].part == "word/header1.xml"
        assert len(doc.paragraphs) == 1


class TestTables:
    def test_grid_spans_merges_and_properties(self, tmp_path):
        tbl = fx.table(
            [
                fx.tr(
                    fx.tc(fx.text_p("A"), '<w:tcW w:w="2000" w:type="dxa"/><w:gridSpan w:val="2"/><w:vMerge w:val="restart"/>')
                    + fx.tc(fx.text_p("B"), '<w:shd w:val="clear" w:color="auto" w:fill="FFFF00"/><w:vAlign w:val="center"/>'),
                    '<w:trHeight w:val="500" w:hRule="atLeast"/><w:tblHeader/><w:cantSplit/>',
                ),
                fx.tr(
                    fx.tc(fx.text_p("C"), "<w:vMerge/>")
                    + fx.tc(fx.text_p("D"), '<w:tcW w:w="2000" w:type="pct"/>')
                    + fx.tc(fx.text_p("E"))
                ),
            ],
            '<w:tblW w:w="5000" w:type="pct"/><w:jc w:val="center"/><w:tblLayout w:type="fixed"/><w:tblInd w:w="100" w:type="dxa"/>'
            '<w:tblBorders><w:top w:val="single" w:sz="4" w:space="0" w:color="FF0000"/></w:tblBorders>'
            '<w:tblLook w:val="0420" w:firstRow="1" w:lastRow="0" w:firstColumn="0" w:lastColumn="0" w:noHBand="0" w:noVBand="1"/>',
            [2000, 2000, 1000],
        )
        doc = load(simple_package(tbl), tmp_path)
        table = doc.tables[0]
        assert table.column_count == 3
        assert table.width == TableWidth(value=5000, unit="pct")
        assert table.alignment == "center"
        assert table.layout == "fixed"
        assert table.indent == 100
        assert table.borders.top.color == "FF0000" and table.borders.has_visible
        assert table.borders.inside_h is None
        assert (table.look.first_row, table.look.last_row, table.look.first_col, table.look.last_col, table.look.no_h_band, table.look.no_v_band) == (
            True, False, False, False, False, True)
        row0, row1 = table.rows
        assert (row0.height, row0.height_rule, row0.is_header, row0.cant_split) == (500, "atLeast", True, True)
        assert row1.height is None and row1.is_header is None
        a, b = row0.cells
        assert (a.text, a.index, a.row_index, a.grid_col_start, a.grid_span, a.v_merge) == ("A", 0, 0, 0, 2, "restart")
        assert a.width == TableWidth(value=2000, unit="dxa")
        assert (b.text, b.grid_col_start, b.grid_span) == ("B", 2, 1)
        assert b.shading.fill == "FFFF00" and b.v_align == "center"
        c, d, e = row1.cells
        assert c.v_merge == "continue" and c.merge_origin is a  # 纵向合并的下方格指向起始格
        assert d.grid_col_start == 1 and d.width == TableWidth(value=2000, unit="pct")
        assert e.text == "E"
        assert table.cell_at(0, 1) is a  # 横跨两列的格在它占的每一列都能取到
        assert table.cell_at(1, 2) is e
        assert table.text == "A\nB\nC\nD\nE"
        assert [p.text for p in doc.paragraphs] == ["A", "B", "C", "D", "E"]

    def test_floating_table(self, tmp_path):
        tbl = fx.table(
            [fx.tr(fx.tc(fx.text_p("浮动的表")))],
            '<w:tblpPr w:leftFrom="100" w:rightFrom="100" w:topFrom="0" w:bottomFrom="0" w:vertAnchor="paragraph" '
            'w:horzAnchor="margin" w:tblpXSpec="right" w:tblpYSpec="top"/><w:tblOverlap w:val="never"/>',
            [3000],
        )
        table = load(simple_package(tbl + fx.text_p("正文")), tmp_path).tables[0]
        assert table.is_floating is True
        floating = table.floating
        assert (floating.horizontal_anchor, floating.vertical_anchor, floating.left, floating.right) == ("margin", "paragraph", 100, 100)
        assert (floating.x_spec, floating.y_spec, floating.overlap) == ("right", "top", "never")
        assert table.first_paragraph == 1
        assert table.cell_at(0, 0).text == "浮动的表"

    def test_table_style_conditional_formatting(self, tmp_path):
        """表格样式的条件格式：首行加粗（经翻转规则）、首列底纹；单元格直接格式盖过它；w:cnfStyle 可逐项关掉。"""
        rows = []
        for row_no in range(3):
            cells = []
            for col_no in range(3):
                tcpr = '<w:cnfStyle w:firstRow="0"/>' if (row_no, col_no) == (0, 2) else ""
                if (row_no, col_no) == (1, 1):
                    tcpr = '<w:shd w:val="clear" w:color="auto" w:fill="FF0000"/>'
                cells.append(fx.tc(fx.text_run_p("格%d%d" % (row_no, col_no), "", '<w:pStyle w:val="TableCell"/>'), tcpr))
            rows.append(fx.tr("".join(cells)))
        tbl = fx.table(rows, '<w:tblStyle w:val="GridTable"/>', [2000, 2000, 2000])
        builder = fx.PackageBuilder()
        builder.theme().styles(fx.SYNTHETIC_STYLES).document(tbl + fx.SECT_A4)
        doc = load(builder, tmp_path)
        table = doc.tables[0]
        assert table.style_id == "GridTable"
        assert table.look.first_row and table.look.first_col and not table.look.no_h_band
        assert table.borders.has_visible and table.borders.inside_v.color is None  # auto 边框色 → None
        corner = table.cell_at(0, 0)
        assert corner.conditionals == ("firstRow", "firstCol", "nwCell")  # 左上角格同时命中角条件
        assert corner.paragraphs[0].runs[0].props.bold is True  # 表格样式 firstRow 的 <w:b/>
        assert corner.paragraphs[0].runs[0].prop_sources["bold"] == "table-style:GridTable[firstRow]"
        assert corner.shading.fill == "D9E2F3"
        assert corner.paragraphs[0].props.space_after == 0  # 表格样式的段落属性在段落样式之下
        assert corner.paragraphs[0].props.style_id == "TableCell"
        assert table.cell_at(0, 1).conditionals == ("firstRow",)
        assert table.cell_at(0, 1).shading is None
        overridden = table.cell_at(0, 2)
        assert overridden.cnf_flags == {"firstRow": False}
        assert overridden.conditionals == ()  # 段落 / 格上的 cnfStyle 关掉了 firstRow
        assert overridden.paragraphs[0].runs[0].props.bold is None
        assert table.cell_at(1, 1).conditionals == ("band1Horz",)
        assert table.cell_at(1, 1).shading.fill == "FF0000"  # 直接底纹
        assert table.cell_at(1, 0).conditionals == ("firstCol", "band1Horz")
        assert table.cell_at(2, 2).conditionals == ()
        assert table.cell_at(2, 2).shading is None


# ---------------------------------------------------------------------------
# 6. 节 / 页眉页脚
# ---------------------------------------------------------------------------


def sections_builder(*, missing_header_rel: bool = False) -> fx.PackageBuilder:
    sect1 = fx.sect_pr(
        headers={"default": "rIdH1", "even": "rIdH1E"},
        footers={"default": "rIdF1"},
        pg_num='w:start="5" w:fmt="decimal"',
    )
    sect2 = fx.sect_pr(
        width=16838,
        height=11906,
        orient="landscape",
        margins=(1134, 1417, 1134, 1417, 709, 709, 200),
        headers={"default": "rIdH2", "first": "rIdMissing" if missing_header_rel else "rIdH2F"},
        title_pg=True,
        break_type="nextPage",
    )
    footer1 = fx.p(fx.r("第 ") + fx.field(" PAGE ", "1") + fx.r(" 页，共 ") + fx.simple_field(" NUMPAGES ", "3") + fx.r(" 页"))
    body = fx.text_p("一-1") + fx.p(fx.r("一-2"), sect1) + fx.text_p("二-1") + fx.text_p("二-2") + sect2
    builder = fx.PackageBuilder()
    builder.header(
        "header1.xml",
        fx.text_p("页眉一") + fx.p(fx.run(fx.anchored_picture("rIdImg1"))) + auto_table("页眉里的表"),
        "rIdH1",
    )
    builder.header("header1_even.xml", fx.text_p("偶数页页眉"), "rIdH1E")
    builder.footer("footer1.xml", footer1, "rIdF1")
    builder.header("header2.xml", fx.p("") + fx.p(fx.r("   ")), "rIdH2")
    builder.header("header2_first.xml", fx.p(fx.r("首页页眉") + fx.run('<w:br w:type="page"/>')), "rIdH2F")
    builder.header("header9.xml", fx.text_p("不被引用的页眉"), "rIdH9")
    builder.settings("<w:evenAndOddHeaders/>")
    builder.theme().styles("")
    builder.part("word/media/seal.png", fx.tiny_png(), fx.CT_PNG)
    builder.rels_for("word/header1.xml", ("rIdImg1", "image", "media/seal.png", False))
    builder.document(body)
    return builder


class TestSections:
    def test_two_sections_with_different_page_setup(self, tmp_path):
        doc = load(sections_builder(), tmp_path)
        assert len(doc.sections) == 2
        first, second = doc.sections

        assert first.index == 0
        assert (first.start_paragraph, first.end_paragraph) == (1, 2)
        assert (first.page_width, first.page_height) == (11906, 16838)
        assert first.orientation == "portrait"
        assert first.paper == "A4"
        assert first.margin_top_cm == pytest.approx(2.54)
        assert first.margin_bottom_cm == pytest.approx(2.54)
        assert first.margin_left_cm == pytest.approx(3.175)
        assert first.margin_right_cm == pytest.approx(3.175)
        assert first.margin_header_cm == pytest.approx(1.5, abs=0.01)
        assert first.margin_footer_cm == pytest.approx(1.75, abs=0.01)
        assert first.margin_gutter_cm == 0.0
        assert first.title_pg is False
        assert first.break_type is None
        assert (first.page_number_format, first.page_number_start) == ("decimal", 5)
        assert first.doc_grid == DocGrid(type="lines", line_pitch=312, char_space=None)
        assert (first.columns, first.column_space) == (None, 425)
        assert first.vertical_align is None

        assert second.index == 1
        assert (second.start_paragraph, second.end_paragraph) == (3, 4)
        assert (second.page_width, second.page_height) == (16838, 11906)
        assert second.orientation == "landscape"
        assert second.paper == "A4"  # 横向的也认得出
        assert second.margin_top_cm == pytest.approx(1134 / 566.929, abs=1e-3)
        assert second.margin_left_cm == pytest.approx(1417 / 566.929, abs=1e-3)
        assert second.margin_header_cm == pytest.approx(709 / 566.929, abs=1e-3)
        assert second.margin_gutter_cm == pytest.approx(200 / 566.929, abs=1e-3)
        assert second.title_pg is True
        assert second.break_type == "nextPage"
        assert second.page_number_start is None  # 页码起始不跨节沿用

        assert doc.section_of(1) is first and doc.section_of(2) is first
        assert doc.section_of(3) is second and doc.section_of(4) is second
        assert doc.section_of(5) is None
        assert [p.section_index for p in doc.paragraphs] == [0, 0, 1, 1]
        assert [p.ends_section for p in doc.paragraphs] == [False, True, False, False]
        assert all(section.even_and_odd_headers for section in doc.sections)

    def test_headers_and_footers_own_and_inherited(self, tmp_path):
        doc = load(sections_builder(), tmp_path)
        first, second = doc.sections
        # 第一节：自己的缺省页眉 / 页脚 / 偶数页页眉
        assert first.header_default.part.text == "页眉一\n\n页眉里的表"
        assert first.header_default.inherited is False and first.header_default.inherited_from is None
        assert first.footer_default.part.text == "第 1 页，共 3 页"
        assert first.header_even.part.text == "偶数页页眉"
        assert first.header_first is None
        assert first.footers() == {"default": first.footer_default, "first": None, "even": None}
        assert first.headers() == {"default": first.header_default, "first": None, "even": first.header_even}

        # 第二节：自己的缺省页眉（只有空白）和首页页眉；页脚与偶数页页眉沿用第一节
        assert second.header_default.part.text == "\n   "
        assert second.header_default.part.has_visible_text is False
        assert second.header_default.inherited is False
        assert second.header_first.part.text == "首页页眉\x0c"
        assert second.header_first.part.has_visible_text is True
        assert second.footer_default.inherited is True
        assert second.footer_default.inherited_from == 0
        assert second.footer_default.part is first.footer_default.part
        assert second.header_even.inherited is True and second.header_even.part is first.header_even.part
        assert second.footer_first is None  # 首页页脚从来没有定义过 → 不沿用

        parts = {part.part: part for part in doc.story_parts}
        assert set(parts) == {
            "word/header1.xml", "word/header1_even.xml", "word/footer1.xml", "word/header2.xml", "word/header2_first.xml",
        }
        assert all(part.story in ("header", "footer") for part in doc.story_parts)
        assert parts["word/header1.xml"].story == "header"
        assert parts["word/footer1.xml"].story == "footer"
        # 不被任何节引用的页眉部件不计入文档，但给出 warning
        assert "word/header9.xml" not in parts
        assert any("没有被任何节引用" in message and "word/header9.xml" in message for message in doc.warnings)
        assert len(doc.warnings) == 1

    def test_page_and_numpages_fields_in_footer(self, tmp_path):
        footer = load(sections_builder(), tmp_path).sections[0].footer_default.part
        assert footer.has_field("PAGE") and footer.has_field("NUMPAGES")
        assert footer.has_field("page")  # 不区分大小写
        assert not footer.has_field("TOC")
        assert footer.field_instructions == ("PAGE", "NUMPAGES")
        page, numpages = footer.fields
        assert (page.instr, page.char_start, page.char_end, page.simple, page.name) == ("PAGE", 2, 3, False, "PAGE")
        assert (numpages.instr, numpages.char_start, numpages.char_end, numpages.simple) == ("NUMPAGES", 8, 9, True)
        assert footer.text[page.char_start:page.char_end] == "1"
        assert footer.text[numpages.char_start:numpages.char_end] == "3"
        paragraph = footer.paragraphs[0]
        assert (paragraph.story, paragraph.index, paragraph.index_in_story, paragraph.part) == ("footer", None, 1, "word/footer1.xml")
        assert paragraph.section_index is None

    def test_header_objects_and_tables_are_attributed_to_the_part(self, tmp_path):
        doc = load(sections_builder(), tmp_path)
        header = doc.sections[0].header_default.part
        assert header.object_count == 1 and header.table_count == 1
        picture = doc.objects[0]
        assert picture.kind == "anchored_picture"
        assert (picture.story, picture.part, picture.paragraph_index) == ("header", "word/header1.xml", None)
        assert picture.image_part == "word/media/seal.png"
        header_table = doc.tables[0]
        assert (header_table.story, header_table.part) == ("header", "word/header1.xml")
        assert header_table.first_paragraph is None
        cell_paragraph = header_table.cell_at(0, 0).paragraphs[0]
        assert cell_paragraph.text == "页眉里的表" and cell_paragraph.index is None and cell_paragraph.story == "header"
        assert len(doc.paragraphs) == 4  # 正文段数不受页眉内容影响

    def test_missing_header_reference_is_reported(self, tmp_path):
        doc = load(sections_builder(missing_header_rel=True), tmp_path)
        second = doc.sections[1]
        assert second.header_first is None
        assert any("页眉 / 页脚引用指向的部件不存在" in message for message in doc.warnings)
        assert second.header_default.part.text == "\n   "  # 其它引用照常

    def test_section_without_sect_pr_and_orientation_inference(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.theme().styles("").document(fx.text_p("没有节属性"))
        doc = load(builder, tmp_path)
        assert len(doc.sections) == 1
        section = doc.sections[0]
        assert (section.start_paragraph, section.end_paragraph) == (1, 1)
        assert section.page_width is None and section.paper is None
        assert section.orientation == "portrait"
        assert doc.warnings == ["正文末尾没有节属性（w:sectPr），最后一节按缺省页面设置处理"]

        wide = fx.sect_pr(width=16838, height=11906)  # 没写 w:orient
        builder = fx.PackageBuilder()
        builder.theme().styles("").document(fx.text_p("横向") + wide)
        doc = load(builder, tmp_path, "wide.docx")
        assert doc.warnings == []
        assert doc.sections[0].orientation == "landscape"  # 宽 > 高 → 横向
        assert doc.sections[0].margin_top_cm == pytest.approx(2.54)

    def test_detect_paper(self, tmp_path):
        assert detect_paper(11906, 16838) == "A4"
        assert detect_paper(16838, 11906) == "A4"
        assert detect_paper(12240, 15840) == "Letter"
        assert detect_paper(11906, 16830) == "A4"  # 容许取整差
        assert detect_paper(11906, 16880) is None  # 差太多
        assert detect_paper(10000, 10000) is None
        assert detect_paper(None, 16838) is None
        assert detect_paper(16838, 23811) == "A3"
        assert [name for name, _w, _h in PAPER_SIZES][:3] == ["A3", "A4", "A5"]


class TestPythonDocxSections:
    def test_sections_headers_footers_round_trip(self, tmp_path):
        from docx import Document
        from docx.enum.section import WD_ORIENT, WD_SECTION
        from docx.shared import Mm

        document = Document()
        document.add_paragraph("第一节")
        second = document.add_section(WD_SECTION.NEW_PAGE)  # 先分节，再取各个 Section（对象包的是 sectPr 元素）
        first, second = document.sections[0], document.sections[1]
        first.page_width, first.page_height = Mm(210), Mm(297)
        first.left_margin = Mm(25)
        first.header.paragraphs[0].text = "第一节页眉"
        second.orientation = WD_ORIENT.LANDSCAPE
        second.page_width, second.page_height = Mm(297), Mm(210)
        second.left_margin = Mm(20)
        second.different_first_page_header_footer = True
        second.header.is_linked_to_previous = False
        second.header.paragraphs[0].text = "第二节页眉"
        # 不先解除「链接到前一节」的话，python-docx 会把首页页眉定义到第一节头上（继承链的起点）
        second.first_page_header.is_linked_to_previous = False
        second.first_page_header.paragraphs[0].text = "第二节首页页眉"
        document.settings.odd_and_even_pages_header_footer = True
        document.add_paragraph("第二节")
        path = tmp_path / "sections.docx"
        document.save(path)

        doc = load_docx(path)
        assert doc.warnings == []
        # python-docx 的分节是「新建一个空段落、把上一节的 sectPr 挂在它上面」：中间多一个空段
        assert [paragraph.text for paragraph in doc.paragraphs] == ["第一节", "", "第二节"]
        assert doc.paragraph(2).ends_section is True
        assert [paragraph.section_index for paragraph in doc.paragraphs] == [0, 0, 1]
        assert len(doc.sections) == 2
        first, second = doc.sections
        assert (first.paper, first.orientation) == ("A4", "portrait")
        assert first.margin_left_cm == pytest.approx(2.5, abs=0.01)
        assert first.header_default.part.text == "第一节页眉"
        assert first.header_first is None and first.header_even is None
        assert first.footer_default is None
        assert (second.paper, second.orientation) == ("A4", "landscape")
        assert second.page_width > second.page_height
        assert second.margin_left_cm == pytest.approx(2.0, abs=0.01)
        assert second.title_pg is True
        assert second.header_default.part.text == "第二节页眉"
        assert second.header_default.inherited is False
        assert second.header_first.part.text == "第二节首页页眉"
        assert all(section.even_and_odd_headers for section in doc.sections)
        assert (first.start_paragraph, first.end_paragraph, second.start_paragraph, second.end_paragraph) == (1, 2, 3, 3)
