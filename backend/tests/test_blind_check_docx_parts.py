"""编号、批注与修订、超链接、图片与图形、文档属性与设置、背景的单元测试。

样本都是手拼的 OOXML 包（见 blind_check_docx_fixtures）；批注与图片另各有一条用 python-docx 生成的文档，
确认真实包结构（关系、内容类型、python-docx 写出的 XML）也能读。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.services.blind_check_docx import (
    COMMENT_REFERENCE_CHAR,
    INLINE_OBJECT_CHAR,
    Background,
    CommentAnchor,
    DeletedText,
    DocumentProtection,
    LevelOverride,
    Numbering,
    ThemeFontLang,
    build_segments,
    load_docx,
)
from backend.services.blind_check_docx.numbering import parse_numbering
from backend.services.blind_check_docx.paragraphs import parse_hyperlink_instr
from backend.services.blind_check_docx.xmlutil import parse_xml
from backend.tests import blind_check_docx_fixtures as fx

pytestmark = pytest.mark.unit


def load(builder: fx.PackageBuilder, tmp_path: Path, name: str = "doc.docx"):
    return load_docx(builder.save(tmp_path / name))


def base_package(styles: str = "") -> fx.PackageBuilder:
    """带主题与样式表的空包；正文、编号等由调用方再填。"""
    builder = fx.PackageBuilder()
    builder.theme().styles(styles)
    return builder


# ---------------------------------------------------------------------------
# 7. 编号定义
# ---------------------------------------------------------------------------

NUMBERING = (
    '<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="hybridMultilevel"/>'
    '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/><w:lvlJc w:val="left"/>'
    '<w:pPr><w:ind w:left="720" w:hanging="360"/></w:pPr>'
    '<w:rPr><w:rFonts w:hint="default"/><w:b/></w:rPr></w:lvl>'
    '<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="lowerLetter"/><w:lvlText w:val="%2)"/><w:lvlRestart w:val="0"/>'
    '<w:pStyle w:val="ListPara"/><w:suff w:val="space"/><w:pPr><w:ind w:left="1080" w:hanging="360"/></w:pPr></w:lvl>'
    '<w:lvl w:ilvl="2"><w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="●"/><w:lvlJc w:val="left"/></w:lvl>'
    "</w:abstractNum>"
    '<w:abstractNum w:abstractNumId="1"><w:multiLevelType w:val="singleLevel"/>'
    '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="■"/></w:lvl>'
    "</w:abstractNum>"
    '<w:num w:numId="1"><w:abstractNumId w:val="0"/>'
    '<w:lvlOverride w:ilvl="0"><w:startOverride w:val="5"/></w:lvlOverride>'
    '<w:lvlOverride w:ilvl="2"><w:lvl w:ilvl="2"><w:start w:val="1"/><w:numFmt w:val="decimal"/>'
    '<w:lvlText w:val="第%3条"/></w:lvl></w:lvlOverride>'
    "</w:num>"
    '<w:num w:numId="2"><w:abstractNumId w:val="1"/></w:num>'
    '<w:num w:numId="3"><w:abstractNumId w:val="7"/></w:num>'
)
NUMBERING_STYLES = (
    '<w:style w:type="paragraph" w:styleId="ListPara"><w:name w:val="List Paragraph"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:numPr><w:numId w:val="1"/><w:ilvl w:val="1"/></w:numPr><w:ind w:left="1000"/></w:pPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="NoLevel"><w:name w:val="No Level"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:numPr><w:numId w:val="1"/></w:numPr></w:pPr></w:style>'
)


def numbering_body() -> str:
    return "".join(
        (
            fx.text_p("直接 numPr", "<w:numPr><w:numId w:val=\"1\"/><w:ilvl w:val=\"0\"/></w:numPr>"),  # 1
            fx.text_p("样式带编号", '<w:pStyle w:val="ListPara"/>'),  # 2
            fx.text_p("整级覆盖", "<w:numPr><w:numId w:val=\"1\"/><w:ilvl w:val=\"2\"/></w:numPr>"),  # 3
            fx.text_p("另一个 numId", "<w:numPr><w:numId w:val=\"2\"/><w:ilvl w:val=\"0\"/></w:numPr>"),  # 4
            fx.text_p("numId=0 表示无编号", "<w:numPr><w:numId w:val=\"0\"/></w:numPr>"),  # 5
            fx.text_p("指向不存在的 abstractNum", "<w:numPr><w:numId w:val=\"3\"/><w:ilvl w:val=\"0\"/></w:numPr>"),  # 6
            fx.text_p("指向不存在的 numId", "<w:numPr><w:numId w:val=\"99\"/><w:ilvl w:val=\"0\"/></w:numPr>"),  # 7
            fx.text_p("直接 numPr 盖过样式", '<w:pStyle w:val="ListPara"/><w:numPr><w:numId w:val="2"/><w:ilvl w:val="0"/></w:numPr>'),  # 8
            fx.text_p(
                "直接缩进盖过级别缩进",
                '<w:numPr><w:numId w:val="1"/><w:ilvl w:val="0"/></w:numPr><w:ind w:left="500"/>',
            ),  # 9
            fx.text_p("样式只给 numId", '<w:pStyle w:val="NoLevel"/>'),  # 10
            fx.SECT_A4,
        )
    )


class TestNumbering:
    def test_definitions_and_overrides(self, tmp_path):
        builder = base_package(NUMBERING_STYLES)
        builder.numbering(NUMBERING).document(numbering_body())
        doc = load(builder, tmp_path)
        numbering = doc.numbering
        assert sorted(numbering.abstract_nums) == [0, 1]
        assert sorted(numbering.nums) == [1, 2, 3]
        assert numbering.parse_warnings == ("numId=3 指向不存在的 abstractNum 7",)

        abstract = numbering.abstract_nums[0]
        assert abstract.id == 0
        assert abstract.multi_level_type == "hybridMultilevel"
        assert len(abstract.levels) == 3
        first = abstract.level(0)
        assert (first.start, first.num_fmt, first.lvl_text, first.lvl_jc) == (1, "decimal", "%1.", "left")
        assert first.referenced_levels() == (1,)
        assert first.is_bullet is False
        assert first.ppr == {"indent_left": 720, "hanging_indent": 360}
        assert first.rpr["bold"] is True and first.rpr["font_hint"] == "default"
        assert first.ppr_element is not None and first.rpr_element is not None
        second = abstract.level(1)
        assert (second.num_fmt, second.lvl_text, second.lvl_restart, second.p_style, second.suff) == (
            "lowerLetter", "%2)", 0, "ListPara", "space")
        assert second.referenced_levels() == (2,)
        assert abstract.level(2).is_bullet is True
        assert abstract.level(7) is None

        num = numbering.num(1)
        assert num.abstract_num_id == 0
        assert num.num_style_link is None
        assert set(num.overrides) == {0, 2}
        assert num.overrides[0] == LevelOverride(start_override=5, level=None)
        assert num.overrides[2].start_override is None
        assert num.overrides[2].level.lvl_text == "第%3条"

        # level_for 套用了覆盖：第 0 级起始值 5；第 2 级整级替换；第 1 级原样
        assert numbering.level_for(1, 0).start == 5
        assert numbering.level_for(1, 0).lvl_text == "%1."
        assert numbering.level_for(1, 2).num_fmt == "decimal"
        assert numbering.level_for(1, 2).lvl_text == "第%3条"
        assert numbering.level_for(1, 1) is abstract.level(1)
        assert numbering.level_for(2, 0).lvl_text == "■"
        assert numbering.level_for(0, 0) is None
        assert numbering.level_for(None, 0) is None
        assert numbering.level_for(1, 7) is None
        assert numbering.num(99) is None
        resolved, _num = numbering.abstract_num(2)
        assert resolved.id == 1
        assert numbering.abstract_num(3) == (None, numbering.num(3))  # 追不到 abstractNum，但 num 还在
        assert numbering.abstract_num(99) == (None, None)
        assert parse_numbering(None) == Numbering()

    def test_paragraph_numbering_resolution(self, tmp_path):
        builder = base_package(NUMBERING_STYLES)
        builder.numbering(NUMBERING).document(numbering_body())
        doc = load(builder, tmp_path)
        # 两条 warning：numId=3 的定义断链、numId=99 根本不存在
        assert [message for message in doc.warnings if "numId=3" in message] == [
            "编号定义：numId=3 指向不存在的 abstractNum 7",
            "编号定义 numId=3 的第 1 级不存在，段落按「有编号但取不到定义」解析",
        ]
        assert any(message.startswith("编号定义 numId=99 的第 1 级不存在") for message in doc.warnings)

        props = doc.paragraph(1).props
        assert (props.num_id, props.ilvl) == (1, 0)
        level = props.numbering_level
        assert level.start == 5  # startOverride
        assert level.lvl_text == "%1."
        assert props.indent_left == 720 and props.hanging_indent == 360  # 级别自带的段落属性
        assert props.first_line_indent is None

        props = doc.paragraph(2).props  # 编号来自样式 ListPara
        assert (props.num_id, props.ilvl) == (1, 1)
        assert props.style_id == "ListPara"
        assert props.numbering_level.p_style == "ListPara"
        assert props.numbering_level.num_fmt == "lowerLetter"
        assert props.indent_left == 1080  # 编号级别的段落属性盖过段落样式里的 1000

        props = doc.paragraph(3).props  # 整级覆盖
        assert (props.ilvl, props.numbering_level.num_fmt, props.numbering_level.lvl_text) == (2, "decimal", "第%3条")

        props = doc.paragraph(4).props
        assert (props.num_id, props.numbering_level.is_bullet, props.numbering_level.lvl_text) == (2, True, "■")

        props = doc.paragraph(5).props  # numId=0：无编号
        assert (props.num_id, props.ilvl, props.numbering_level) == (None, None, None)

        for number in (6, 7):  # 取不到定义：num_id / ilvl 照记，级别为 None
            assert doc.paragraph(number).props.numbering_level is None
        assert doc.paragraph(6).props.num_id == 3
        assert doc.paragraph(7).props.num_id == 99

        props = doc.paragraph(8).props  # 直接 numPr 盖过样式的
        assert (props.num_id, props.ilvl, props.numbering_level.lvl_text) == (2, 0, "■")

        props = doc.paragraph(9).props  # 直接缩进盖过级别缩进，级别的悬挂缩进仍在
        assert (props.indent_left, props.hanging_indent) == (500, 360)

        assert doc.paragraph(10).props.ilvl == 0  # 样式只给 numId：按第 1 级

    def test_without_numbering_part(self, tmp_path):
        builder = base_package("")
        builder.document(fx.text_p("有 numPr 但没有编号部件", "<w:numPr><w:numId w:val=\"1\"/></w:numPr>") + fx.SECT_A4)
        doc = load(builder, tmp_path)
        assert doc.numbering == Numbering()
        assert doc.paragraph(1).props.num_id == 1
        assert doc.paragraph(1).props.ilvl == 0
        assert doc.paragraph(1).props.numbering_level is None
        assert doc.warnings == ["文档没有编号定义（numbering.xml 缺失或为空），段落引用的编号（numId=1 等）都取不到"]

    def test_dangling_numbering_entries_are_reported(self):
        root = parse_xml_fragment(
            '<w:num w:numId="5"/>'  # 既没有 abstractNumId 也没有 numStyleLink
            '<w:num><w:abstractNumId w:val="1"/></w:num>'  # 缺 numId
            '<w:abstractNum><w:lvl><w:start w:val="1"/></w:lvl></w:abstractNum>'  # 缺 abstractNumId
        )
        numbering = parse_numbering(root)
        assert numbering.nums == {5: numbering.num(5)}
        assert numbering.parse_warnings == (
            "num 缺少 numId，已忽略",  # 按文档顺序先报条目自身的问题
            "abstractNum 缺少 abstractNumId，已忽略",
            "numId=5 既没有 abstractNumId 也没有 numStyleLink",  # 最后查断链
        )


def parse_xml_fragment(inner: str):
    """手拼一段 w:numbering 内容并解析成元素（直接测 parse_numbering 用）。"""
    return parse_xml(
        ("<w:numbering xmlns:w=\"%s\">%s</w:numbering>" % (fx.NS_W, inner)).encode("utf-8"), part="word/numbering.xml"
    )


# ---------------------------------------------------------------------------
# 8. 批注与修订
# ---------------------------------------------------------------------------

COMMENTS = (
    '<w:comment w:id="0" w:author="王五" w:date="2026-12-02T00:00:00Z" w:initials="WW">'
    "<w:p>" + fx.r("这里要改") + "</w:p><w:p>" + fx.r("第二段批注") + "</w:p></w:comment>"
    '<w:comment w:id="1" w:author="王五"><w:p>' + fx.r("只有引用点") + "</w:p></w:comment>"
    '<w:comment w:id="3" w:author="马七"><w:p>' + fx.r("跨段的批注") + "</w:p></w:comment>"
)


def revision_paragraphs() -> str:
    p1 = fx.p(
        [
            fx.r("保留"),
            '<w:ins w:id="1" w:author="张三" w:date="2026-12-01T08:00:00Z">' + fx.r("插入文字", "<w:b/>") + "</w:ins>",
            '<w:del w:id="2" w:author="李四" w:date="2026-12-02T09:30:00Z">' + fx.run("<w:delText>删除文字</w:delText>") + "</w:del>",
            fx.r("尾"),
        ]
    )
    p2 = fx.p(
        [
            '<w:commentRangeStart w:id="0"/>',
            fx.r("被批注"),
            '<w:commentRangeEnd w:id="0"/>',
            fx.run('<w:commentReference w:id="0"/>'),
            fx.r("后"),
            '<w:commentRangeStart w:id="1"/>',
            fx.r("再看"),
            '<w:commentRangeEnd w:id="1"/>',
            fx.run('<w:commentReference w:id="1"/>'),
            '<w:commentRangeStart w:id="9"/>',  # 批注部件里没有 id=9
        ]
    )
    p3 = fx.p(fx.r("标记被删的段"), '<w:rPr><w:del w:id="3" w:author="李四" w:date="2026-12-02T10:00:00Z"/></w:rPr>')
    p4 = '<w:ins w:id="4" w:author="张三" w:date="2026-12-03T00:00:00Z">' + fx.text_p("整段插入") + "</w:ins>"
    p5 = '<w:del w:id="5" w:author="张三" w:date="2026-12-03T00:00:00Z">' + fx.text_p("整段删除") + "</w:del>"
    p6 = fx.p(
        [fx.r("属性变更", '<w:b/><w:rPrChange w:id="6" w:author="王五" w:date="2026-12-04T00:00:00Z"><w:rPr/></w:rPrChange>')],
        '<w:jc w:val="center"/><w:pPrChange w:id="7" w:author="王五" w:date="2026-12-04T00:00:00Z"><w:pPr/></w:pPrChange>',
    )
    p7 = fx.p(
        [
            fx.r("前"),
            '<w:moveFrom w:id="8" w:author="赵六">' + fx.run("<w:delText>移走的</w:delText>") + "</w:moveFrom>",
            '<w:moveTo w:id="9" w:author="赵六">' + fx.r("移入的", '<w:u w:val="single"/>') + "</w:moveTo>",
            fx.r("后"),
        ]
    )
    table = fx.table(
        [
            '<w:tr><w:trPr><w:ins w:id="10" w:author="张三"/></w:trPr>' + fx.tc(fx.text_p("新增的行")) + "</w:tr>",
            '<w:tr><w:trPr><w:trPrChange w:id="11" w:author="张三"/></w:trPr>'
            + fx.tc(fx.text_p("属性行"), '<w:tcPrChange w:id="12" w:author="李四"/>') + "</w:tr>",
        ],
        '<w:tblPrChange w:id="13" w:author="李四"/>',
        [4000],
    )
    span_start = fx.p(['<w:commentRangeStart w:id="3"/>', fx.r("甲")])
    span_end = fx.p([fx.r("乙"), '<w:commentRangeEnd w:id="3"/>', fx.run('<w:commentReference w:id="3"/>')])
    return p1 + p2 + p3 + p4 + p5 + p6 + p7 + table + span_start + span_end


def revision_package() -> fx.PackageBuilder:
    builder = base_package("")
    builder.settings("<w:trackRevisions/>").comments(COMMENTS)
    builder.header(
        "header1.xml",
        fx.p(
            [
                '<w:commentRangeStart w:id="0"/>',
                fx.r("页眉批注对象"),
                '<w:commentRangeEnd w:id="0"/>',
                fx.run('<w:commentReference w:id="0"/>'),
            ]
        ),
        "rIdH1",
    )
    builder.document(revision_paragraphs() + fx.sect_pr(headers={"default": "rIdH1"}))
    return builder


class TestCommentsAndRevisions:
    def test_deleted_text_excluded_but_recoverable(self, tmp_path):
        doc = load(revision_package(), tmp_path)
        first = doc.paragraph(1)
        assert first.text == "保留插入文字尾"  # 被删除的文字不进正文文本
        assert first.deleted_text == "删除文字"
        assert first.deleted_runs == (
            DeletedText(text="删除文字", char_offset=6, kind="del", author="李四", date="2026-12-02T09:30:00Z"),
        )
        assert [(run.text, run.char_start, run.char_end, run.revision) for run in first.runs] == [
            ("保留", 0, 2, None),
            ("插入文字", 2, 6, "ins"),
            ("删除文字", 6, 6, None),  # 被删的 run 不占位置，但仍可找回
            ("尾", 6, 7, None),
        ]
        assert first.visible_text == "保留插入文字尾"
        assert first.mark_revision is None and first.block_revision is None

        moved = doc.paragraph(7)
        assert moved.text == "前移入的后"
        assert moved.deleted_text == "移走的"
        assert moved.deleted_runs[0].kind == "moveFrom"
        assert [run.revision for run in moved.runs] == [None, None, "moveTo", None]
        assert moved.runs[2].props.underline == "single"

    def test_paragraph_mark_and_block_revisions(self, tmp_path):
        doc = load(revision_package(), tmp_path)
        third = doc.paragraph(3)
        assert third.mark_revision == "del"
        assert third.text == "标记被删的段"  # 段落标记被删、文字还在
        assert [r.kind for r in third.revisions] == ["del"]
        assert third.revisions[0].where == "mark"

        inserted_block = doc.paragraph(4)
        assert inserted_block.text == "整段插入"
        assert inserted_block.block_revision == "ins"
        assert [(r.kind, r.where, r.text, r.author) for r in inserted_block.revisions] == [("ins", "block", "整段插入", "张三")]
        assert doc.paragraph(5).text == "整段删除"
        assert doc.paragraph(5).block_revision == "del"

        sixth = doc.paragraph(6)
        assert sorted((r.kind, r.where) for r in sixth.revisions) == [("pPrChange", "paragraph"), ("rPrChange", "run")]
        assert sixth.props.alignment == "center"  # 当前值照常生效；变更前的属性在原始元素里
        assert sixth.runs[0].props.bold is True
        assert sixth.runs[0].element.find("{%s}rPr/{%s}rPrChange" % (fx.NS_W, fx.NS_W)) is not None

    def test_revision_summary(self, tmp_path):
        doc = load(revision_package(), tmp_path)
        revisions = doc.revisions
        assert revisions.has_any
        assert revisions.total == 13
        assert revisions.counts == {
            "ins": 3, "del": 3, "rPrChange": 1, "pPrChange": 1, "moveFrom": 1, "moveTo": 1,
            "trPrChange": 1, "tcPrChange": 1, "tblPrChange": 1,
        }
        assert revisions.authors == ("张三", "李四", "王五", "赵六")
        assert revisions.paragraph_indexes["del"] == (1, 3, 5)
        assert revisions.paragraph_indexes["ins"] == (1, 4, 8)
        assert revisions.affected_paragraphs == (1, 3, 4, 5, 6, 7, 8, 9)
        run_revision = next(r for r in revisions.items if r.kind == "ins" and r.where == "run")
        assert (run_revision.story, run_revision.paragraph_index, run_revision.char_start, run_revision.char_end) == ("main", 1, 2, 6)
        assert (run_revision.text, run_revision.author, run_revision.revision_id) == ("插入文字", "张三", "1")
        assert run_revision.date == "2026-12-01T08:00:00Z"
        assert {r.kind for r in revisions.items if r.where == "table"} == {"tblPrChange"}
        assert {r.kind for r in revisions.items if r.where == "row"} == {"ins", "trPrChange"}
        assert {r.kind for r in revisions.items if r.where == "cell"} == {"tcPrChange"}
        assert doc.tables[0].revisions[0].paragraph_index == 8
        assert [r.kind for r in doc.tables[0].rows[1].revisions] == ["trPrChange"]
        assert doc.tables[0].rows[0].cells[0].revisions == ()
        assert [r.kind for r in doc.tables[0].rows[1].cells[0].revisions] == ["tcPrChange"]
        # 没有修订的文档
        clean = load(base_package("").document(fx.text_p("干净") + fx.SECT_A4), tmp_path, "clean.docx")
        assert clean.revisions == type(clean.revisions)()
        assert clean.revisions.has_any is False and clean.revisions.total == 0
        assert clean.revisions.authors == () and clean.revisions.affected_paragraphs == ()
        assert clean.settings.track_revisions is None

    def test_track_revisions_setting(self, tmp_path):
        doc = load(revision_package(), tmp_path)
        assert doc.settings.track_revisions is True
        builder = base_package("")
        builder.settings('<w:trackRevisions w:val="false"/>').document(fx.text_p("关着") + fx.SECT_A4)
        assert load(builder, tmp_path, "off.docx").settings.track_revisions is False

    def test_comments_with_anchors(self, tmp_path):
        doc = load(revision_package(), tmp_path)
        comments = doc.comments
        assert comments.present is True
        assert comments.part == "word/comments.xml"
        assert comments.count == 3
        assert comments.paragraph_indexes == (2, 10, 11)
        first, second, spanning = comments.items
        assert (first.id, first.author, first.initials, first.date) == (0, "王五", "WW", "2026-12-02T00:00:00Z")
        assert first.text == "这里要改\n第二段批注"
        assert len(first.paragraphs) == 2
        assert first.paragraphs[0].text == "这里要改"
        assert (first.paragraphs[0].story, first.paragraphs[0].index, first.paragraphs[0].index_in_story) == ("comment", None, 1)
        assert first.paragraphs[1].index_in_story == 2
        assert first.paragraphs[0].part == "word/comments.xml"

        # 正文里的锚点：范围 [0, 3)、引用点在第 3 个字符
        body_anchor = CommentAnchor(
            comment_id=0, story="main", part=None, paragraph_index=2, char_start=0, char_end=3, reference_offset=3
        )
        assert body_anchor in first.anchors
        assert len(first.anchors) == 2  # 另一个在页眉里
        header_anchor = next(a for a in first.anchors if a.story == "header")
        assert (header_anchor.paragraph_index, header_anchor.part, header_anchor.char_start, header_anchor.char_end) == (
            None, "word/header1.xml", 0, 6)
        assert header_anchor.reference_offset == 6

        assert second.author == "王五" and second.initials is None and second.date is None
        assert second.text == "只有引用点"
        assert second.anchors == (
            CommentAnchor(comment_id=1, story="main", part=None, paragraph_index=2, char_start=5, char_end=7, reference_offset=7),
        )
        paragraph = doc.paragraph(2)
        assert paragraph.text == "被批注" + COMMENT_REFERENCE_CHAR + "后再看" + COMMENT_REFERENCE_CHAR
        assert paragraph.comment_ids == (0, 1, 9)
        assert doc.paragraph(1).comment_ids == ()

        # 跨段的批注范围：起点在上一段开头、终点在下一段末尾
        assert spanning.author == "马七"
        assert [(a.paragraph_index, a.char_start, a.char_end, a.reference_offset) for a in spanning.anchors] == [
            (10, 0, None, None),
            (11, None, 1, 1),
        ]
        assert doc.paragraph(10).comment_ids == (3,) and doc.paragraph(11).comment_ids == (3,)

        # 正文里有锚点、批注部件里没有对应内容 → warning
        assert doc.warnings == ["有 1 条批注只在正文里有锚点、批注部件里没有对应内容（批注 id：9）"]

    def test_comment_reference_without_range(self, tmp_path):
        """只有 commentReference、没有范围的批注：锚点只有一个引用点。"""
        builder = base_package("")
        builder.comments('<w:comment w:id="4" w:author="甲"><w:p>' + fx.r("一句话") + "</w:p></w:comment>")
        builder.document(fx.p([fx.r("文字"), fx.run('<w:commentReference w:id="4"/>')]) + fx.SECT_A4)
        doc = load(builder, tmp_path)
        assert doc.warnings == []
        assert doc.comments.items[0].anchors == (
            CommentAnchor(comment_id=4, story="main", part=None, paragraph_index=1, char_start=None, char_end=None, reference_offset=2),
        )
        assert doc.comments.items[0].paragraphs[0].runs[0].text == "一句话"

    def test_no_comments_part(self, tmp_path):
        doc = load(base_package("").document(fx.text_p("没有批注") + fx.SECT_A4), tmp_path)
        assert doc.comments.present is False
        assert doc.comments.part is None
        assert doc.comments.items == ()
        assert doc.comments.count == 0
        assert doc.comments.paragraph_indexes == ()

    def test_comment_written_by_python_docx(self, tmp_path):
        from docx import Document

        document = Document()
        document.add_paragraph("开头")
        paragraph = document.add_paragraph("hello world comment me")
        extra = paragraph.add_run("XX")
        document.add_comment([paragraph.runs[0], extra], text="批注内容", author="张三", initials="ZS")
        path = tmp_path / "comment.docx"
        document.save(path)

        doc = load_docx(path)
        # python-docx 的默认模板里没有 CommentText / CommentReference 这两个样式的定义 → 如实给出两条 warning
        assert sorted(doc.warnings) == sorted([
            "字符样式「CommentReference」在样式表里没有定义，已忽略",
            "段落样式「CommentText」在样式表里没有定义，已按默认段落样式解析",
        ])
        assert doc.comments.count == 1
        comment = doc.comments.items[0]
        assert (comment.id, comment.author, comment.initials, comment.text) == (0, "张三", "ZS", "批注内容")
        assert comment.date is not None and comment.date.endswith("Z")
        assert comment.anchors == (
            CommentAnchor(comment_id=0, story="main", part=None, paragraph_index=2, char_start=0, char_end=24, reference_offset=24),
        )
        assert doc.paragraph(2).text == "hello world comment meXX" + COMMENT_REFERENCE_CHAR
        assert doc.paragraph(2).comment_ids == (0,)
        assert comment.paragraphs[0].story == "comment"
        assert comment.paragraphs[0].text == "批注内容"  # annotationRef 不算文字


# ---------------------------------------------------------------------------
# 9. 超链接
# ---------------------------------------------------------------------------

EXTERNAL_URL = "https://example.com/a?b=1&c=2"


def hyperlink_package() -> fx.PackageBuilder:
    body = "".join(
        (
            fx.p(
                [
                    fx.r("前"),
                    '<w:hyperlink r:id="rIdLink">' + fx.r("链接", "<w:b/>") + fx.r("文字") + "</w:hyperlink>",
                    fx.r("后"),
                ]
            ),  # 1
            fx.p(['<w:hyperlink w:anchor="_Go">' + fx.r("跳到书签") + "</w:hyperlink>"]),  # 2
            fx.p(
                [
                    '<w:hyperlink r:id="rIdMissing">' + fx.r("坏链接") + "</w:hyperlink>",
                    '<w:hyperlink w:anchor="">' + fx.r("空链接") + "</w:hyperlink>",
                    "<w:hyperlink>" + fx.r("无目标") + "</w:hyperlink>",
                ]
            ),  # 3
            fx.p(
                [
                    fx.r("看 "),
                    fx.field(' HYPERLINK "https://example.org/x" \\o "提示" ', "域链接"),
                    fx.r(" 和 "),
                    fx.field('HYPERLINK \\l "书签一"', "书签链接"),
                ]
            ),  # 4
            fx.p(['<w:bookmarkStart w:id="1" w:name="_Go"/><w:bookmarkEnd w:id="1"/>', fx.r("目标段")]),  # 5
            fx.p(['<w:hyperlink r:id="rIdInner">' + fx.r("内部链接") + "</w:hyperlink>"]),  # 6
            fx.SECT_A4,
        )
    )
    builder = base_package("")
    builder.relate("rIdLink", "hyperlink", EXTERNAL_URL, external=True)
    builder.relate("rIdInner", "hyperlink", "other.xml")  # 包内部的目标，相对 word/document.xml
    builder.header(
        "header1.xml",
        fx.p(['<w:hyperlink r:id="rIdLink2">' + fx.r("页眉里的链接") + "</w:hyperlink>"]),
        "rIdH1",
    )
    builder.rels_for("word/header1.xml", ("rIdLink2", "hyperlink", "https://example.net/h", True))
    builder.document(body.replace(fx.SECT_A4, fx.sect_pr(headers={"default": "rIdH1"})))
    return builder


class TestHyperlinks:
    def test_external_target_via_relationship(self, tmp_path):
        doc = load(hyperlink_package(), tmp_path)
        link = doc.hyperlinks[0]
        assert (link.target, link.anchor) == (EXTERNAL_URL, None)
        assert link.display_text == "链接文字"
        assert (link.paragraph_index, link.story, link.part) == (1, "main", None)
        assert (link.char_start, link.char_end) == (1, 5)
        assert (link.rel_id, link.via_field) == ("rIdLink", False)
        paragraph = doc.paragraph(1)
        assert paragraph.text == "前链接文字后"
        assert paragraph.hyperlinks == (link,)
        assert [run.hyperlink_index for run in paragraph.runs] == [None, 0, 0, None]
        assert paragraph.runs[1].props.bold is True  # 链接里的 run 自己的格式照常
        assert paragraph.runs[2].props.bold is None
        assert paragraph.text[link.char_start:link.char_end] == link.display_text

    def test_bookmark_anchor(self, tmp_path):
        doc = load(hyperlink_package(), tmp_path)
        link = doc.hyperlinks[1]
        assert (link.target, link.anchor, link.display_text) == (None, "_Go", "跳到书签")
        assert link.paragraph_index == 2
        assert doc.paragraph(5).text == "目标段"  # 书签标记不占文字

    def test_broken_links_are_reported(self, tmp_path):
        doc = load(hyperlink_package(), tmp_path)
        broken = doc.hyperlinks[2:5]
        assert [(link.target, link.anchor, link.display_text) for link in broken] == [
            (None, None, "坏链接"),
            (None, None, "空链接"),
            (None, None, "无目标"),
        ]
        assert broken[0].rel_id == "rIdMissing"
        # 关系不存在的那个也算「既没有目标也没有书签」
        assert doc.warnings == [
            "1 个超链接的关系不存在，目标未知",
            "3 个超链接既没有目标也没有书签（文件不完整）",
        ]

    def test_hyperlink_fields(self, tmp_path):
        doc = load(hyperlink_package(), tmp_path)
        field_link, bookmark_link = doc.hyperlinks[5:7]
        assert (field_link.target, field_link.anchor, field_link.via_field) == ("https://example.org/x", None, True)
        assert field_link.display_text == "域链接"
        assert (field_link.paragraph_index, field_link.char_start, field_link.char_end) == (4, 2, 5)
        assert (bookmark_link.target, bookmark_link.anchor, bookmark_link.display_text) == (None, "书签一", "书签链接")
        paragraph = doc.paragraph(4)
        assert paragraph.text == "看 域链接 和 书签链接"
        assert [field.name for field in paragraph.fields] == ["HYPERLINK", "HYPERLINK"]
        assert [run.hyperlink_index for run in paragraph.runs if run.text] == [None, 5, None, 6]

    def test_internal_and_header_links(self, tmp_path):
        doc = load(hyperlink_package(), tmp_path)
        internal = doc.hyperlinks[7]
        assert (internal.target, internal.rel_id, internal.display_text) == ("word/other.xml", "rIdInner", "内部链接")
        header_link = doc.hyperlinks[8]
        assert (header_link.target, header_link.story, header_link.part) == ("https://example.net/h", "header", "word/header1.xml")
        assert header_link.paragraph_index is None
        assert doc.sections[0].header_default.part.paragraphs[0].hyperlinks == (header_link,)

    def test_parse_hyperlink_instr(self):
        assert parse_hyperlink_instr(' HYPERLINK "https://a.b/c" ') == ("https://a.b/c", None)
        assert parse_hyperlink_instr('HYPERLINK "https://a.b/c" \\l "x"') == ("https://a.b/c", "x")  # 目标 + 目标里的位置
        assert parse_hyperlink_instr('HYPERLINK \\l "书签"') == (None, "书签")  # 只有书签
        assert parse_hyperlink_instr("HYPERLINK https://x.y") == ("https://x.y", None)
        assert parse_hyperlink_instr('HYPERLINK \\o "提示" "https://x.y/z"') == ("https://x.y/z", None)  # \o 的参数不是目标
        assert parse_hyperlink_instr('HYPERLINK "https://x.y/z" \\t "_blank"') == ("https://x.y/z", None)
        assert parse_hyperlink_instr('HYPERLINK "a b c"') == ("a b c", None)
        assert parse_hyperlink_instr("HYPERLINK") == (None, None)
        assert parse_hyperlink_instr("HYPERLINK \\o 只有提示") == (None, None)
        assert parse_hyperlink_instr("PAGE 1") == (None, None)
        assert parse_hyperlink_instr("") == (None, None)
        assert parse_hyperlink_instr(None) == (None, None)


# ---------------------------------------------------------------------------
# 10. 图片与图形
# ---------------------------------------------------------------------------


def media_builder() -> fx.PackageBuilder:
    builder = base_package("")
    builder.part("word/media/seal.png", fx.tiny_png(), fx.CT_PNG)
    builder.relate("rIdImg1", "image", "media/seal.png")
    return builder


class TestImagesAndShapes:
    def test_inline_picture(self, tmp_path):
        body = fx.p([fx.r("前"), fx.run(fx.inline_picture("rIdImg1", name="公章图片", descr="公司公章扫描件")), fx.r("后")]) + fx.SECT_A4
        doc = load(media_builder().document(body), tmp_path)
        assert doc.warnings == []
        paragraph = doc.paragraph(1)
        assert paragraph.text == "前" + INLINE_OBJECT_CHAR + "后"  # 行内图片占一个记号字符
        assert paragraph.visible_text == "前后"
        assert paragraph.object_indexes == (0,)
        picture = doc.objects[0]
        assert picture.kind == "inline_picture"
        assert picture.inline is True
        assert (picture.name, picture.descr) == ("公章图片", "公司公章扫描件")  # wp:docPr
        assert picture.width_emu == 1828800 and picture.height_emu == 914400
        assert (picture.wrap_type, picture.story, picture.part, picture.paragraph_index) == ("inline", "main", None, 1)
        assert (picture.char_start, picture.char_end) == (1, 2)
        assert picture.behind_text is False
        assert (picture.image_part, picture.image_rel_id) == ("word/media/seal.png", "rIdImg1")
        assert picture.line is None and picture.fill is None and picture.anchor is None
        assert doc.images == (picture,)
        assert doc.shapes == ()
        assert doc.media_parts[0].part == "word/media/seal.png"
        assert doc.media_parts[0].content_type == "image/png"
        assert doc.media_parts[0].size == len(fx.tiny_png())
        assert doc.media_parts[0].is_image
        # 记号字符所在的 run 跟相邻文字同格式；片段切分时它并在同一个片段里
        segments = build_segments(paragraph)
        assert [(segment.text, segment.char_start, segment.char_end) for segment in segments] == [("前\x01后", 0, 3)]
        assert len(segments[0].runs) == 3

    def test_anchored_picture_wrap_types(self, tmp_path):
        variants = (
            ("wrapNone", True, "behind"),
            ("wrapNone", False, "inFront"),
            ("wrapSquare", False, "square"),
            ("wrapTight", False, "tight"),
            ("wrapThrough", False, "through"),
            ("wrapTopAndBottom", False, "topAndBottom"),
        )
        body = "".join(
            fx.p([fx.run(fx.anchored_picture("rIdImg1", wrap=wrap, behind_doc=behind, docpr_id=10 + number))])
            for number, (wrap, behind, _expected) in enumerate(variants)
        ) + fx.SECT_A4
        doc = load(media_builder().document(body), tmp_path)
        assert doc.warnings == []
        assert [obj.kind for obj in doc.objects] == ["anchored_picture"] * 6
        assert [obj.wrap_type for obj in doc.objects] == [expected for _wrap, _behind, expected in variants]
        assert [obj.behind_text for obj in doc.objects] == [True, False, False, False, False, False]
        for paragraph in doc.paragraphs:
            assert paragraph.text == ""  # 浮动图片不占位
            assert paragraph.contains_page_break is False
        for obj in doc.objects:
            assert obj.inline is False
            assert obj.char_start is None and obj.char_end is None
            assert obj.image_part == "word/media/seal.png"
            assert obj.width_emu == 914400
            assert obj.anchor is not None
            assert obj.anchor.horizontal_relative == "page"
            assert obj.anchor.vertical_relative == "page"
            assert obj.anchor.horizontal_offset == 1000000
            assert obj.anchor.vertical_offset == 2000000
            assert obj.anchor.allow_overlap is True and obj.anchor.layout_in_cell is True
            assert obj.anchor.relative_height == 251658240
        assert len(doc.images) == 6

    def test_picture_with_linked_image_has_no_part(self, tmp_path):
        """r:link（外部链接的图片，文件不在包里）：记下关系 id，媒体部件为 None。"""
        body = fx.p([fx.run(fx.inline_picture("rIdImg1").replace('r:embed="rIdImg1"', 'r:link="rIdImg1"'))]) + fx.SECT_A4
        builder = media_builder()
        builder.relate("rIdLinked", "image", "file:///C:/pics/logo.png", external=True)
        body = body.replace('r:link="rIdImg1"', 'r:link="rIdLinked"')
        doc = load(builder.document(body), tmp_path)
        picture = doc.objects[0]
        assert picture.image_rel_id == "rIdLinked"
        assert picture.image_part is None

    def test_shape_outline_and_fill(self, tmp_path):
        shapes = (
            fx.run(fx.inline_shape(name="矩形甲", sp_pr=fx.shape_sp_pr())),  # 直接 RGB
            fx.run(fx.inline_shape(
                name="矩形乙",
                sp_pr=fx.shape_sp_pr(
                    line='<a:ln w="12700"><a:solidFill><a:schemeClr val="accent1"/></a:solidFill><a:prstDash val="dash"/></a:ln>',
                    fill='<a:solidFill><a:schemeClr val="tx1"/></a:solidFill>',
                ),
            )),  # 主题色
            fx.run(fx.inline_shape(
                name="矩形丙",
                sp_pr=fx.shape_sp_pr(geometry="roundRect", line='<a:ln w="9525"><a:noFill/></a:ln>', fill="<a:noFill/>"),
            )),  # 无轮廓、无填充
            fx.run(fx.anchored_shape(name="浮动形状", wrap="wrapTight", behind_doc=True)),  # 浮动形状
        )
        doc = load(media_builder().document(fx.p(shapes[:3]) + fx.p([shapes[3]]) + fx.SECT_A4), tmp_path)
        assert doc.warnings == []
        first, second, third, floating = doc.objects
        assert [obj.kind for obj in doc.objects] == ["shape", "shape", "shape", "shape"]
        assert first.line.width_emu == 25400 and first.line.width_pt == 2.0
        assert (first.line.color, first.line.theme_color, first.line.none) == ("FF0000", None, False)
        assert (first.fill.color, first.fill.kind, first.fill.none) == ("FFFF00", "solid", False)
        assert first.geometry == "rect"
        assert first.width_emu == 1000000 and first.height_emu == 500000
        assert first.name == "矩形甲"
        # 主题色已按主题配色换成具体颜色
        assert (second.line.color, second.line.width_pt, second.line.dash) == ("4472C4", 1.0, "dash")
        assert second.fill.color == "000000"
        assert third.line.none is True and third.line.width_emu == 9525
        assert third.fill.none is True
        assert third.geometry == "roundRect"
        assert [p.text for p in doc.paragraphs] == ["\x01\x01\x01", ""]
        assert doc.shapes == doc.objects
        # 浮动形状
        assert (floating.inline, floating.wrap_type, floating.behind_text, floating.paragraph_index) == (False, "tight", True, 2)
        assert floating.char_start is None
        assert floating.anchor.horizontal_relative == "column"

    def test_groups(self, tmp_path):
        nested = (
            '<wpg:grpSp><wpg:cNvPr id="30" name="内层组合"/><wpg:cNvGrpSpPr/>'
            '<wpg:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="1" cy="1"/><a:chOff x="0" y="0"/><a:chExt cx="1" cy="1"/></a:xfrm>'
            "</wpg:grpSpPr>" + fx.group_member_shape("内层成员") + "</wpg:grpSp>"
        )
        inline_group = fx.group_drawing(
            name="外层组合", members=fx.group_member_shape("外层成员") + fx.group_member_picture("rIdImg1") + nested, docpr_id=5
        )
        floating_group = fx.group_drawing(name="浮动组合", members=fx.group_member_shape("成员"), wrap="wrapSquare", docpr_id=8)
        doc = load(media_builder().document(fx.p([fx.run(inline_group)]) + fx.p([fx.run(floating_group)]) + fx.SECT_A4), tmp_path)
        assert doc.warnings == []
        outer, member_shape, member_picture, inner, inner_member, floating, floating_member = doc.objects
        assert [obj.kind for obj in doc.objects] == ["group", "shape", "inline_picture", "group", "shape", "group", "shape"]
        assert outer.name == "外层组合" and outer.group_members == (1, 2, 3)
        assert member_shape.parent_group == 0 and member_picture.parent_group == 0 and inner.parent_group == 0
        assert inner.name == "内层组合" and inner.group_members == (4,)
        assert inner_member.parent_group == 3
        assert member_picture.image_part == "word/media/seal.png"
        assert member_shape.line.width_emu == 25400
        assert outer.inline is True and outer.wrap_type == "inline"
        assert doc.paragraphs[0].text == INLINE_OBJECT_CHAR
        assert doc.paragraphs[0].object_indexes == (0, 1, 2, 3, 4)
        assert floating.inline is False and floating.wrap_type == "square" and floating.group_members == (6,)
        assert floating_member.parent_group == 5
        assert doc.paragraphs[1].text == ""
        assert doc.shapes == (outer, member_shape, inner, inner_member, floating, floating_member)
        assert doc.images == (member_picture,)

    def test_vml_objects(self, tmp_path):
        positioned = "position:absolute;mso-position-horizontal-relative:page;mso-position-vertical-relative:page"
        vml = [
            fx.vml_text_box(
                fx.text_p("VML框"), style="width:200pt;height:50pt;" + positioned,
                extra_attrs='strokeweight="1.5pt" strokecolor="red" fillcolor="#00FF00" o:title="框说明"',
            ),  # 浮动文本框
            fx.vml_text_box(fx.text_p("行内VML框"), style="width:100pt;height:20pt"),  # 行内文本框
            fx.vml_shape("矩形2", style="width:100pt;height:50pt", attrs='fillcolor="blue" stroked="f"'),
            fx.vml_shape("图片3", style="width:100pt;height:100pt", attrs='type="#_x0000_t75"',
                         inner='<v:imagedata r:id="rIdImg1" o:title="图片标题"/>'),
            fx.vml_shape("浮图4", style="width:100pt;height:100pt;" + positioned, attrs='type="#_x0000_t75"',
                         inner='<v:imagedata r:id="rIdImg1"/>'),
        ]
        group = (
            '<w:pict><v:group id="组1" style="width:300pt;height:100pt" coordsize="300,100">'
            '<v:rect id="矩形1" style="position:absolute;left:0;top:0;width:100;height:50" fillcolor="red" strokeweight="1pt"/>'
            '<v:shape id="框1" type="#_x0000_t202" style="position:absolute;width:100pt;height:30pt">'
            "<v:textbox><w:txbxContent>" + fx.text_p("组内文本框") + "</w:txbxContent></v:textbox></v:shape>"
            "</v:group></w:pict>"
        )
        paragraphs = [fx.p([fx.run(picture)]) for picture in vml] + [fx.p([fx.run(group)])]
        doc = load(media_builder().document("".join(paragraphs) + fx.SECT_A4), tmp_path)
        assert doc.warnings == []
        box, inline_box, rect, picture, floating_picture = doc.objects[:5]
        assert (box.kind, box.name, box.descr) == ("text_box", "文本框 1", "框说明")
        assert (box.inline, box.wrap_type, box.char_start) == (False, "inFront", None)
        assert box.width_emu == 2540000 and box.height_emu == 635000  # 200pt × 50pt
        assert (box.line.width_emu, box.line.width_pt, box.line.color) == (19050, 1.5, "FF0000")
        assert box.fill.color == "00FF00"
        assert (box.anchor.horizontal_relative, box.anchor.vertical_relative) == ("page", "page")
        assert box.textbox_text == "VML框"
        assert doc.paragraphs[0].text == ""
        assert doc.textboxes[0].anchor_paragraph == 1
        assert (inline_box.inline, inline_box.wrap_type, inline_box.char_start) == (True, "inline", 0)
        assert doc.paragraphs[1].text == INLINE_OBJECT_CHAR
        assert (rect.kind, rect.geometry, rect.fill.color, rect.line.none) == ("shape", "shape", "0000FF", True)  # 没写 type → 元素名
        assert rect.line.width_emu is None
        assert doc.paragraphs[2].text == INLINE_OBJECT_CHAR
        assert (picture.kind, picture.name, picture.descr, picture.image_part, picture.image_rel_id) == (
            "inline_picture", "图片3", "图片标题", "word/media/seal.png", "rIdImg1")
        assert (floating_picture.kind, floating_picture.inline, floating_picture.wrap_type) == ("anchored_picture", False, "inFront")
        assert floating_picture.descr is None

        vml_group, group_rect, group_box = doc.objects[5:8]
        assert [obj.kind for obj in (vml_group, group_rect, group_box)] == ["group", "shape", "text_box"]
        assert vml_group.name == "组1" and vml_group.group_members == (6, 7)
        assert group_rect.parent_group == 5 and group_box.parent_group == 5
        assert group_rect.fill.color == "FF0000" and group_rect.line.width_emu == 12700
        assert group_box.textbox_text == "组内文本框"
        # 组合对象自己不带成员的文本框（否则同一个文本框会被建两遍）
        assert [box.text for box in doc.textboxes] == ["VML框", "行内VML框", "组内文本框"]
        assert vml_group.textbox_text is None
        assert doc.paragraphs[5].text == INLINE_OBJECT_CHAR  # 组合自己没有定位 → 行内组合，占一个记号字符
        assert doc.images == (picture, floating_picture)

    def test_ole_chart_and_unknown(self, tmp_path):
        ole = (
            "<w:object><v:shape id=\"_x0000_i1025\" type=\"#_x0000_t75\" style=\"width:100pt;height:20pt\" o:ole=\"\">"
            '<v:imagedata r:id="rIdImg1" o:title=""/></v:shape>'
            '<o:OLEObject Type="Embed" ProgID="Excel.Sheet.12" ShapeID="_x0000_i1025" DrawAspect="Content" '
            'ObjectID="_123456789" r:id="rIdOle"/></w:object>'
        )
        chart = (
            "<w:drawing><wp:inline><wp:extent cx=\"500000\" cy=\"500000\"/><wp:docPr id=\"7\" name=\"图表 1\"/>"
            '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/chart">'
            "<c:chart xmlns:c=\"http://schemas.openxmlformats.org/drawingml/2006/chart\" r:id=\"rIdChart\"/>"
            "</a:graphicData></a:graphic></wp:inline></w:drawing>"
        )
        other = chart.replace("drawingml/2006/chart", "example/unknown-object").replace("c:chart", "c:thing")
        diagram = chart.replace("drawingml/2006/chart", "drawingml/2006/diagram").replace("图表 1", "图示 1")
        body = fx.p([fx.run(ole)]) + fx.p([fx.run(chart)]) + fx.p([fx.run(other)]) + fx.p([fx.run(diagram)]) + fx.SECT_A4
        doc = load(media_builder().document(body), tmp_path)
        ole_object, chart_object, other_object, diagram_object = doc.objects
        assert (ole_object.kind, ole_object.prog_id) == ("ole_object", "Excel.Sheet.12")
        assert (ole_object.inline, ole_object.image_part) == (True, "word/media/seal.png")
        assert doc.paragraphs[0].text == INLINE_OBJECT_CHAR
        assert (chart_object.kind, chart_object.name) == ("chart", "图表 1")
        assert (other_object.kind, diagram_object.kind) == ("other", "diagram")
        assert [p.text for p in doc.paragraphs] == [INLINE_OBJECT_CHAR] * 4
        assert doc.images == () and doc.shapes == ()

    def test_objects_in_header_and_watermarks(self, tmp_path):
        word_art = fx.vml_shape(
            "WordArt", style="width:400pt;height:100pt;rotation:315;position:absolute", attrs='type="#_x0000_t136" o:allowincell="f"',
            inner='<v:path textpathok="T"/><v:textpath on="t" fitshape="t" string="绝密文件"/>',
        )
        page_number = fx.p([fx.r("第 ") + fx.field(" PAGE ", "1") + fx.r(" 页")])
        header = fx.p([fx.run(fx.anchored_picture("rIdImg1", name="PowerPlusWaterMarkObject357476642", descr="水印"))]) + page_number + fx.p([fx.run(word_art)])
        builder = media_builder()
        builder.rels_for("word/header1.xml", ("rIdImg1", "image", "media/seal.png", False))
        body_picture = fx.p([fx.run(fx.anchored_picture("rIdImg1", name="正文里的浮动图", docpr_id=20))])
        builder.header("header1.xml", header, "rIdH1").document(body_picture + fx.sect_pr(headers={"default": "rIdH1"}))
        doc = load(builder, tmp_path)
        assert doc.warnings == []
        # 对象按装载顺序登记：正文在前、页眉在后；按所在故事取
        assert [(obj.story, obj.kind) for obj in doc.objects] == [
            ("main", "anchored_picture"), ("header", "anchored_picture"), ("header", "word_art"),
        ]
        watermark, body_float, art = doc.objects[1], doc.objects[0], doc.objects[2]
        assert (watermark.kind, watermark.story, watermark.part, watermark.paragraph_index) == ("anchored_picture", "header", "word/header1.xml", None)
        assert watermark.watermark_like is True  # 名称带 Watermark
        assert watermark.image_part == "word/media/seal.png"
        assert (art.kind, art.story, art.textbox_text, art.rotation_deg) == ("word_art", "header", "绝密文件", 315.0)
        assert art.watermark_like is True  # VML 的 WordArt 水印形状（t136）
        assert body_float.watermark_like is False  # 正文里的同类对象不算水印
        assert doc.watermark_like_objects == (watermark, art)
        header_part = doc.sections[0].header_default.part
        assert header_part.object_count == 2
        assert header_part.has_visible_text is True
        assert header_part.text == "\n第 1 页\n"
        assert header_part.has_field("PAGE")

    def test_picture_added_by_python_docx(self, tmp_path):
        from io import BytesIO

        from docx import Document
        from docx.shared import Emu

        document = Document()
        paragraph = document.add_paragraph()
        paragraph.add_run("图前")
        paragraph.add_run().add_picture(BytesIO(fx.tiny_png()), width=Emu(914400))
        paragraph.add_run("图后")
        path = tmp_path / "picture.docx"
        document.save(path)
        doc = load_docx(path)
        assert doc.warnings == []
        assert doc.paragraph(1).text == "图前\x01图后"
        picture = doc.images[0]
        assert (picture.kind, picture.inline, picture.width_emu) == ("inline_picture", True, 914400)
        assert picture.image_part.startswith("word/media/")
        assert picture.name == "Picture 1"  # python-docx 写的 wp:docPr 名称
        assert len(doc.media_parts) == 1 and doc.media_parts[0].is_image
        assert doc.media_parts[0].size > 0


# ---------------------------------------------------------------------------
# 11. 文档属性、设置、背景
# ---------------------------------------------------------------------------


def properties_package() -> fx.PackageBuilder:
    builder = base_package("")
    builder.core(
        "<dc:creator>张三</dc:creator><cp:lastModifiedBy>李四</cp:lastModifiedBy><dc:title>投标文件</dc:title>"
        "<dc:subject>技术标</dc:subject><cp:keywords>投标;技术方案</cp:keywords><dc:description>备注说明</dc:description>"
        "<cp:category>标书</cp:category><cp:contentStatus>草稿</cp:contentStatus><dc:identifier>ABC-1</dc:identifier>"
        "<dc:language>zh-CN</dc:language><cp:version>3</cp:version><cp:revision>12</cp:revision>"
        '<dcterms:created xsi:type="dcterms:W3CDTF">2026-12-01T00:00:00Z</dcterms:created>'
        '<dcterms:modified xsi:type="dcterms:W3CDTF">2026-12-10T08:30:00Z</dcterms:modified>'
    )
    builder.app(
        "<Template>Normal.dotm</Template><TotalTime>88</TotalTime><Pages>12</Pages><Words>3456</Words>"
        "<Characters>4000</Characters><CharactersWithSpaces>4100</CharactersWithSpaces><Lines>300</Lines>"
        "<Paragraphs>120</Paragraphs><AppVersion>16.0000</AppVersion>"
        "<Application>Microsoft Office Word</Application><DocSecurity>0</DocSecurity><ScaleCrop>false</ScaleCrop>"
        "<Company>某某科技有限公司</Company><LinksUpToDate>false</LinksUpToDate><CharactersWithSpaces>4100</CharactersWithSpaces>"
        "<SharedDoc>false</SharedDoc><HyperlinksChanged>false</HyperlinksChanged><HyperlinkBase>https://example.com/</HyperlinkBase>"
        "<AppVersion>16.0000</AppVersion><HeadingPairs><vt:vector size=\"2\" baseType=\"variant\"><vt:variant><vt:lpstr>标题</vt:lpstr></vt:variant></vt:vector></HeadingPairs>"
    )
    builder.custom(
        '<property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="2" name="项目编号"><vt:lpwstr>ABC-123</vt:lpwstr></property>'
        '<property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="3" name="份数"><vt:i4>3</vt:i4></property>'
        '<property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="4" name="定稿"><vt:bool>true</vt:bool></property>'
        '<property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="5" name="定稿日期"><vt:filetime>2026-12-10T00:00:00Z</vt:filetime></property>'
    )
    builder.settings(
        '<w:zoom w:percent="120"/><w:trackRevisions/>'
        '<w:documentProtection w:edit="trackedChanges" w:enforcement="true" w:cryptProviderType="rsaAES" w:hash="abc"/>'
        "<w:evenAndOddHeaders/><w:mirrorMargins/><w:displayBackgroundShape/>"
        '<w:defaultTabStop w:val="420"/><w:characterSpacingControl w:val="doNotCompress"/>'
        '<w:doNotTrackMoves w:val="false"/><w:doNotTrackFormatting/>'
        '<w:attachedTemplate r:id="rIdTmpl" w:val="C:\\Users\\someone\\Normal.dotm"/>'
        "<w:removePersonalInformation/><w:defaultTableStyle w:val=\"TableGrid\"/>"
        '<w:themeFontLang w:val="en-US" w:eastAsia="ja-JP"/>'
        "<w:compat>"
        '<w:compatSetting w:name="compatibilityMode" w:uri="http://schemas.microsoft.com/office/word" w:val="15"/>'
        "<w:doNotExpandShiftReturn/><w:balanceSingleByteDoubleByteWidth/><w:useFELayout/>"
        "</w:compat><w:savePreviewPicture/><w:rsids><w:rsidRoot w:val=\"00A1B2C3\"/></w:rsids>"
    )
    builder.relate("rIdTmpl", "attachedTemplate", "file:///C:/Users/someone/Normal.dotm", external=True)
    builder.document(fx.text_p("正文") + fx.SECT_A4, preamble='<w:background w:color="FFFF00"/>')
    return builder


class TestPropertiesSettingsBackground:
    def test_core_app_custom_properties(self, tmp_path):
        doc = load(properties_package(), tmp_path)
        core = doc.core_properties
        assert (core.creator, core.last_modified_by, core.title, core.subject) == ("张三", "李四", "投标文件", "技术标")
        assert (core.keywords, core.description, core.category, core.content_status) == ("投标;技术方案", "备注说明", "标书", "草稿")
        assert (core.identifier, core.language, core.version, core.revision) == ("ABC-1", "zh-CN", "3", "12")
        assert (core.created, core.modified) == ("2026-12-01T00:00:00Z", "2026-12-10T08:30:00Z")

        app = doc.app_properties
        assert (app.application, app.app_version, app.company, app.template) == ("Microsoft Office Word", "16.0000", "某某科技有限公司", "Normal.dotm")
        assert (app.pages, app.words, app.characters, app.paragraphs, app.total_time, app.doc_security) == ("12", "3456", "4000", "120", "88", "0")
        assert app.hyperlinks_changed is False
        # 没建字段的元素进 other；HeadingPairs / TitlesOfParts 这类嵌套结构不取
        assert app.other["ScaleCrop"] == "false"
        assert app.other["HyperlinkBase"] == "https://example.com/"
        assert "HeadingPairs" not in app.other

        assert [(prop.name, prop.value, prop.value_type, prop.pid) for prop in doc.custom_properties] == [
            ("项目编号", "ABC-123", "lpwstr", "2"),
            ("份数", "3", "i4", "3"),
            ("定稿", "true", "bool", "4"),
            ("定稿日期", "2026-12-10T00:00:00Z", "filetime", "5"),
        ]
        assert doc.custom_properties[0].fmt_id == "{D5CDD505-2E9C-101B-9397-08002B2CF9AE}"

    def test_settings(self, tmp_path):
        settings = load(properties_package(), tmp_path).settings
        assert settings.track_revisions is True
        assert settings.document_protection == DocumentProtection(
            edit="trackedChanges", enforcement=True, cryptography_provider_type="rsaAES", hash="abc")
        assert (settings.even_and_odd_headers, settings.mirror_margins, settings.display_background_shape) == (True, True, True)
        assert settings.theme_font_lang == ThemeFontLang(value="en-US", east_asia="ja-JP", bidi=None)
        assert (settings.default_tab_stop, settings.character_spacing_control) == (420, "doNotCompress")
        assert (settings.do_not_track_moves, settings.do_not_track_formatting) == (False, True)
        assert settings.attached_template == "C:\\Users\\someone\\Normal.dotm"
        assert (settings.remove_personal_information, settings.default_table_style) == (True, "TableGrid")
        assert settings.compat == ("compatibilityMode", "doNotExpandShiftReturn", "balanceSingleByteDoubleByteWidth", "useFELayout")
        assert settings.compat_settings == (("compatibilityMode", "http://schemas.microsoft.com/office/word", "15"),)
        assert settings.flag("zoom") is True
        assert settings.flag("trackRevisions") is True
        assert settings.flag("doNotTrackMoves") is False
        assert settings.flag("savePreviewPicture") is True
        assert settings.flag("noSuchSetting") is None
        assert settings.raw["zoom"] == ({"percent": "120"},)
        # themeFontLang 决定东亚主题字体按哪个文种取
        doc = load(properties_package(), tmp_path)
        assert doc.paragraph(1).runs[0].props.fonts.eastAsia == "ＭＳ 明朝"

    def test_defaults_when_parts_are_missing(self, tmp_path):
        doc = load(base_package("").settings("<w:zoom/>").document(fx.text_p("正文") + fx.SECT_A4), tmp_path)
        assert doc.core_properties == type(doc.core_properties)()
        assert doc.app_properties == type(doc.app_properties)()
        assert doc.custom_properties == ()
        assert doc.background is None
        settings = doc.settings
        assert settings.track_revisions is None
        assert settings.document_protection is None
        assert settings.theme_font_lang is None
        assert settings.compat == () and settings.compat_settings == ()
        assert settings.flag("zoom") is True
        assert settings.raw == {"zoom": ({},)}

    def test_background(self, tmp_path):
        doc = load(properties_package(), tmp_path)
        background = doc.background
        assert isinstance(background, Background)
        assert background.color.rgb == "FFFF00"
        assert background.has_color is True
        assert background.image_part is None
        assert background.display_background_shape is True
        assert doc.warnings == []

        builder = base_package("")
        builder.document(fx.text_p("正文") + fx.SECT_A4, preamble='<w:background w:themeColor="accent1" w:themeShade="80"/>')
        background = load(builder, tmp_path, "theme.docx").background
        assert background.color.rgb == "223962"
        assert background.theme_color == "accent1"

    def test_properties_of_python_docx_document(self, tmp_path):
        from docx import Document

        document = Document()
        document.core_properties.author = "作者甲"
        document.core_properties.title = "标题乙"
        document.core_properties.comments = "摘要丙"
        path = tmp_path / "props.docx"
        document.save(path)
        doc = load_docx(path)
        assert doc.warnings == []
        assert (doc.core_properties.creator, doc.core_properties.title, doc.core_properties.description) == ("作者甲", "标题乙", "摘要丙")
        assert doc.core_properties.created is not None
        assert doc.app_properties.application is not None
        assert doc.app_properties.app_version is not None
        assert doc.custom_properties == ()
