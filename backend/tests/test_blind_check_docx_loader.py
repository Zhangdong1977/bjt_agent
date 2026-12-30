"""load_docx 入口行为的单元测试。

覆盖：坏文件给可读的中文错误（不是 docx / 旧版 .doc / RTF / PDF / XML、空文件、打不开的 zip、缺内容类型、
缺主文档部件、XML 损坏、Strict OOXML、Excel / PowerPoint、不是 Word 文档、没有正文）；不认识的构造进
warnings 而不崩；只读不写；python-docx 生成的真实包能读。
"""

from __future__ import annotations

import hashlib
import os
import zipfile
from pathlib import Path

import pytest

from backend.services.blind_check_docx import DocxLoadError, RunProps, load_docx
from backend.tests import blind_check_docx_fixtures as fx

pytestmark = pytest.mark.unit


def load(builder: fx.PackageBuilder, tmp_path: Path, name: str = "doc.docx"):
    return load_docx(builder.save(tmp_path / name))


def simple_builder(body: str) -> fx.PackageBuilder:
    builder = fx.PackageBuilder()
    builder.theme().styles("").document(body + fx.SECT_A4)
    return builder


def write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


# ---------------------------------------------------------------------------
# 13. 错误路径
# ---------------------------------------------------------------------------


class TestNotADocx:
    @pytest.mark.parametrize(
        "content, expected_fragment",
        [
            (b"hello world, this is not a zip", "不是有效的 docx"),
            (b"\xff\xd8\xff\xe0\x10JFIF", "不是有效的 docx"),  # JPEG 之类的二进制
            (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64, "旧版 .doc"),
            (b"{\\rtf1\\ansi hello", "RTF"),
            (b"%PDF-1.4\n%binary", "PDF"),
            (b'<?xml version="1.0"?><html/>', "XML / 网页文本"),
            (b"\n   <w:document/>", "XML / 网页文本"),
        ],
    )
    def test_wrong_container_gives_readable_chinese_error(self, tmp_path, content, expected_fragment):
        path = write(tmp_path / "wrong.docx", content)
        with pytest.raises(DocxLoadError) as excinfo:
            load_docx(path)
        message = excinfo.value.message
        assert expected_fragment in message
        assert any(hint in message for hint in ("另存", "只支持 .docx", "请确认上传"))  # 告诉用户怎么办
        assert excinfo.value.path == str(path)
        assert excinfo.value.part is None
        assert issubclass(DocxLoadError, Exception)
        assert "DocxLoadError" in repr(excinfo.value) or str(excinfo.value) == message

    def test_empty_file(self, tmp_path):
        path = write(tmp_path / "empty.docx", b"")
        with pytest.raises(DocxLoadError) as excinfo:
            load_docx(path)
        assert excinfo.value.message == "文件是空的，不是 docx 文档"

    def test_missing_file_and_directory(self, tmp_path):
        with pytest.raises(DocxLoadError) as excinfo:
            load_docx(tmp_path / "nope.docx")
        assert excinfo.value.message == "文件不存在：%s" % (tmp_path / "nope.docx")
        with pytest.raises(DocxLoadError) as excinfo:
            load_docx(tmp_path)
        assert excinfo.value.message.startswith("文件不存在：")

    def test_accepts_path_and_str(self, tmp_path):
        path = simple_builder(fx.text_p("甲")).save(tmp_path / "ok.docx")
        assert load_docx(path).paragraphs[0].text == "甲"
        assert load_docx(str(path)).paragraphs[0].text == "甲"


class TestBrokenPackage:
    def test_truncated_zip(self, tmp_path):
        whole = simple_builder(fx.text_p("甲")).save(tmp_path / "whole.docx").read_bytes()
        path = write(tmp_path / "truncated.docx", whole[:30])  # 只有本地文件头
        with pytest.raises(DocxLoadError) as excinfo:
            load_docx(path)
        assert "压缩包打不开" in excinfo.value.message
        assert "另存为 .docx" in excinfo.value.message

    def test_zip_without_content_types(self, tmp_path):
        path = write(tmp_path / "no-ct.docx", fx.zip_bytes({"word/document.xml": b"<w:document/>"}))
        with pytest.raises(DocxLoadError) as excinfo:
            load_docx(path)
        assert excinfo.value.message.startswith("不是 OOXML 文档：压缩包里没有 [Content_Types].xml")
        assert ".doc 请先另存为 .docx" in excinfo.value.message

    def test_empty_zip(self, tmp_path):
        path = write(tmp_path / "empty-zip.docx", fx.zip_bytes({}))
        with pytest.raises(DocxLoadError) as excinfo:
            load_docx(path)
        assert "没有 [Content_Types].xml" in excinfo.value.message

    def test_zip_without_main_document_part(self, tmp_path):
        content_types = (fx.XML_HEAD + '<Types xmlns="%s"><Default Extension="xml" ContentType="%s"/></Types>' % (fx.NS_CT, fx.CT_XML)).encode("utf-8")
        path = write(tmp_path / "no-document.docx", fx.zip_bytes({"[Content_Types].xml": content_types}))
        with pytest.raises(DocxLoadError) as excinfo:
            load_docx(path)
        assert excinfo.value.message.startswith("不是 OOXML 文档：压缩包里没有主文档部件（word/document.xml）")

    def test_main_document_referenced_but_missing(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.document(fx.text_p("甲"))
        builder.drop("word/document.xml")  # 关系与内容类型都还在，部件没了
        with pytest.raises(DocxLoadError) as excinfo:
            load(builder, tmp_path)
        assert "主文档部件 word/document.xml 在压缩包里不存在" in excinfo.value.message

    @pytest.mark.parametrize(
        "part_name, builder_setup",
        [
            ("word/document.xml", lambda b: b.part("word/document.xml", "<w:document><w:body><w:p><w:t>oops</w:t></w:body></w:document>", fx.CT_DOCUMENT)),
            ("word/styles.xml", lambda b: b.styles("").part("word/styles.xml", "<w:styles><w:style", fx.CT_STYLES)),
            ("word/numbering.xml", lambda b: b.numbering("<w:num w:numId=")),
            ("word/settings.xml", lambda b: b.settings("<w:zoom")),
            ("word/theme/theme1.xml", lambda b: b.theme(raw="<a:theme")),
            ("word/header1.xml", lambda b: b.header("header1.xml", "", "rIdH1", raw="<w:hdr")),
            ("word/comments.xml", lambda b: b.comments("<w:comment")),
        ],
    )
    def test_malformed_xml_reports_the_part(self, tmp_path, part_name, builder_setup):
        builder = fx.PackageBuilder()
        builder_setup(builder)
        if part_name != "word/document.xml":  # 这个样本的主文档由参数直接写坏，不能再被覆盖
            builder.document(fx.text_p("甲") + fx.sect_pr(headers={"default": "rIdH1"}))
        with pytest.raises(DocxLoadError) as excinfo:
            load(builder, tmp_path)
        assert "XML 已损坏" in excinfo.value.message
        assert part_name in excinfo.value.message
        assert excinfo.value.part == part_name
        assert excinfo.value.path.endswith("doc.docx")

    def test_strict_ooxml_is_rejected(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.document(
            "", root='<w:document xmlns:w="%s"><w:body><w:p/></w:body></w:document>' % fx.NS_STRICT_W
        )
        with pytest.raises(DocxLoadError) as excinfo:
            load(builder, tmp_path)
        assert "暂不支持 Strict OOXML" in excinfo.value.message

    @pytest.mark.parametrize(
        "content_type, fragment",
        [
            ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml", "Excel 工作簿"),
            ("application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml", "PowerPoint"),
        ],
    )
    def test_other_office_formats(self, tmp_path, content_type, fragment):
        builder = fx.PackageBuilder()
        builder.root_rels = [("rId1", fx.NS_OFFICE_REL + "/officeDocument", "x/main.xml")]
        builder.part("x/main.xml", "<x:main/>", content_type)
        with pytest.raises(DocxLoadError) as excinfo:
            load(builder, tmp_path)
        assert fragment in excinfo.value.message
        assert "不是 Word 文档" in excinfo.value.message

    def test_main_part_is_not_a_word_document(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.document("", root='<w:settings xmlns:w="%s"><w:zoom/></w:settings>' % fx.NS_W)
        with pytest.raises(DocxLoadError) as excinfo:
            load(builder, tmp_path)
        assert "不是 Word 文档：主文档部件的根元素是 w:settings" in excinfo.value.message

    def test_document_without_body(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.document("", with_body=False)
        with pytest.raises(DocxLoadError) as excinfo:
            load(builder, tmp_path)
        assert "文档已损坏：主文档部件里没有正文（w:body）" in excinfo.value.message

    def test_corrupt_content_types(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.document(fx.text_p("甲"))
        entries = builder.entries()
        entries["[Content_Types].xml"] = b"<Types"
        path = write(tmp_path / "ct.docx", fx.zip_bytes(entries))
        with pytest.raises(DocxLoadError) as excinfo:
            load_docx(path)
        assert excinfo.value.part == "[Content_Types].xml"


class TestDamagedButLoadable:
    def test_root_relationship_missing_falls_back_to_document_xml(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.root_rels = []
        builder.theme().styles("").document(fx.text_p("甲") + fx.SECT_A4)
        doc = load(builder, tmp_path)
        assert doc.warnings == ["压缩包的根关系里没有主文档关系，按 word/document.xml 读取"]
        assert doc.paragraphs[0].text == "甲"

    def test_main_part_at_a_nonstandard_location(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.root_rels = [("rId1", fx.NS_OFFICE_REL + "/officeDocument", "word/document2.xml")]
        builder.part("word/document2.xml", fx.xml("<w:document %s><w:body>%s</w:body></w:document>" % (fx.NS_DECLS, fx.text_p("乙"))), fx.CT_DOCUMENT)
        doc = load(builder, tmp_path)
        assert doc.paragraphs[0].text == "乙"

    def test_relationship_target_missing(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.relate("rIdStyles", "styles", "styles.xml")  # 关系在、部件不在
        builder.document(fx.text_p("甲") + fx.SECT_A4)
        doc = load(builder, tmp_path)
        assert doc.warnings == [
            "关系指向的部件 word/styles.xml 在压缩包里不存在，相关内容按缺失处理",
        ]
        assert len(doc.styles) == 0
        assert doc.paragraphs[0].style_id is None
        assert doc.paragraphs[0].runs[0].props == RunProps()

    def test_image_relationship_target_missing(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.theme().styles("")
        builder.relate("rIdNope", "image", "media/missing.png")  # 关系在、图片文件不在
        builder.document(fx.p([fx.run(fx.inline_picture("rIdNope"))]) + fx.SECT_A4)
        doc = load(builder, tmp_path)
        assert doc.warnings == ["1 个图形引用的图片在压缩包里不存在（图片已丢失）"]
        assert doc.objects[0].image_part is None
        assert doc.objects[0].image_rel_id == "rIdNope"
        assert doc.media_parts == ()

    def test_no_styles_part_and_no_default_style(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.document(fx.text_p("甲") + fx.SECT_A4)
        doc = load(builder, tmp_path)
        assert doc.warnings == ["文档没有样式部件（styles.xml），格式只能按直接格式与文档默认值解析"]
        assert doc.styles is not None and len(doc.styles) == 0
        assert doc.paragraphs[0].style_id is None
        assert doc.doc_defaults.present is False

    def test_empty_document(self, tmp_path):
        doc = load(simple_builder(""), tmp_path)
        assert doc.paragraphs == ()
        assert len(doc.sections) == 1
        assert doc.tables == () and doc.textboxes == () and doc.objects == ()
        assert doc.iter_paragraphs() == ()
        assert doc.warnings == []

    def test_broken_drawing_is_skipped_with_warning(self, tmp_path, monkeypatch):
        """单个图形对象解析失败只跳过它自己，不影响整份文档（装载器兜住了异常）。"""
        import backend.services.blind_check_docx.loader as loader_module

        def boom(*_args, **_kwargs):
            raise RuntimeError("模拟图形解析失败")

        monkeypatch.setattr(loader_module, "parse_objects", boom)
        builder = fx.PackageBuilder()
        builder.theme().styles("")
        builder.document(
            fx.p([fx.run(fx.inline_picture("rIdImg1")), fx.r("甲")]) + fx.p([fx.run(fx.inline_picture("rIdImg1"))]) + fx.SECT_A4
        )
        doc = load(builder, tmp_path)
        assert [paragraph.text for paragraph in doc.paragraphs] == ["甲", ""]
        assert doc.objects == ()
        assert doc.warnings == ["2 个图形对象解析失败，已跳过"]


# ---------------------------------------------------------------------------
# 未知构造 → warnings，不崩
# ---------------------------------------------------------------------------


class TestUnknownConstructs:
    def test_unknown_elements_are_reported_and_content_is_kept(self, tmp_path):
        body = (
            "<w:unknownBlock>" + fx.text_p("块里的段落") + "</w:unknownBlock>"
            + fx.p(
                [
                    "<w:unknownInline>" + fx.r("行内一") + "</w:unknownInline>",
                    fx.r("行内二", "<w:foo w:val=\"1\"/><w:bar/>"),
                    "<m:oMath><m:r><m:t>x</m:t></m:r></m:oMath>",
                ],
                "<w:baz w:val=\"2\"/>",
            )
            + fx.SECT_A4
        )
        doc = load(simple_builder(body), tmp_path)
        assert [paragraph.text for paragraph in doc.paragraphs] == ["块里的段落", "行内一行内二x"]
        assert [paragraph.index for paragraph in doc.paragraphs] == [1, 2]
        messages = doc.warnings
        assert "未识别或不支持的元素 w:unknownBlock（1 处）已跳过" in messages
        assert "未识别或不支持的元素 w:unknownInline（1 处）已跳过" in messages
        assert "未识别或不支持的元素 w:foo（1 处）已跳过" in messages
        assert "未识别或不支持的元素 w:bar（1 处）已跳过" in messages
        assert "未识别或不支持的元素 w:baz（1 处）已跳过" in messages
        assert len(messages) == 5

    def test_repeated_unknown_elements_are_counted_once(self, tmp_path):
        body = "".join(fx.text_run_p("字%d" % number, "<w:zzz/>") for number in range(50)) + fx.SECT_A4
        doc = load(simple_builder(body), tmp_path)
        assert doc.warnings == ["未识别或不支持的元素 w:zzz（50 处）已跳过"]
        assert len(doc.paragraphs) == 50

    def test_undefined_styles_fall_back_with_warning(self, tmp_path):
        body = (
            fx.text_run_p("甲", '<w:rStyle w:val="NoSuchChar"/>', '<w:pStyle w:val="NoSuchPara"/>')
            + fx.text_p("乙", '<w:pStyle w:val="NoSuchPara"/>')
            + fx.SECT_A4
        )
        doc = load(simple_builder(body), tmp_path)
        assert doc.warnings == [
            "段落样式「NoSuchPara」在样式表里没有定义，已按默认段落样式解析",
            "字符样式「NoSuchChar」在样式表里没有定义，已忽略",
        ]
        first = doc.paragraph(1)
        assert first.style_id == "Normal"
        # 没定义的字符样式：run 上照记引用的样式号（名字为 None），有效格式不受它影响
        assert (first.runs[0].char_style_id, first.runs[0].char_style_name) == ("NoSuchChar", None)
        assert first.runs[0].props.size == 24  # 文档默认值照常

    def test_alt_chunk_and_sub_document(self, tmp_path):
        body = '<w:altChunk r:id="rIdChunk"/>' + fx.text_p("甲") + fx.p(fx.run('<w:subDoc r:id="rIdSd"/>')) + fx.SECT_A4
        builder = fx.PackageBuilder()
        builder.relate("rIdChunk", "aFChunk", "chunk.docx")
        builder.relate("rIdSd", "subDocument", "sub.docx")
        builder.theme().styles("").document(body)
        doc = load(builder, tmp_path)
        assert [message for message in doc.warnings if "altChunk" in message] == [
            "文档含 1 处 altChunk（从外部文件引入、尚未并入正文的内容块），这部分内容未读取"
        ]
        assert [message for message in doc.warnings if "子文档" in message] == [
            "1 处子文档引用（w:subDoc）：子文档的内容不在本文件里，未读取"
        ]
        assert [paragraph.text for paragraph in doc.paragraphs] == ["甲", ""]

    def test_entity_references_are_not_expanded(self, tmp_path):
        """带 DTD 实体的文档（XXE / 实体炸弹的载体）：不展开实体、不读外部文件，提示有文字未读取。"""
        document_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<!DOCTYPE w:document [<!ENTITY xxe SYSTEM "file:///C:/Windows/win.ini"><!ENTITY a "AAAA">]>'
            '<w:document xmlns:w="%s"><w:body><w:p><w:r><w:t>&xxe;</w:t><w:t>&a;</w:t><w:t>&amp;</w:t></w:r></w:p>'
            "%s</w:body></w:document>" % (fx.NS_W, fx.SECT_A4)
        )
        builder = fx.PackageBuilder()
        builder.part("word/document.xml", document_xml, fx.CT_DOCUMENT)
        builder.theme().styles("")
        doc = load(builder, tmp_path)
        assert doc.paragraphs[0].text == "&"  # 实体引用没有展开（也没去读 win.ini）
        assert "2 处文字里有未解析的实体引用（文档自带 DTD 实体时不展开），这部分文字未读取" in doc.warnings

    def test_weird_zip_entry_names_do_not_touch_the_filesystem(self, tmp_path):
        entries = simple_builder(fx.text_p("甲")).entries()
        entries["../../evil.xml"] = b"<x/>"
        path = write(tmp_path / "weird.docx", fx.zip_bytes(entries))
        doc = load_docx(path)  # 只读 zip 条目，不解压到磁盘
        assert doc.paragraphs[0].text == "甲"
        assert not (tmp_path.parent / "evil.xml").exists()

    def test_path_like_entries_with_backslashes_and_case(self, tmp_path):
        entries = simple_builder(fx.text_p("甲")).entries()
        entries["word\\media\\a.png"] = fx.tiny_png()
        entries["word/media/B.PNG"] = fx.tiny_png()
        path = write(tmp_path / "names.docx", fx.zip_bytes(entries))
        with zipfile.ZipFile(path) as archive:
            types = archive.read("[Content_Types].xml").decode("utf-8").replace(
                "</Types>", '<Default Extension="png" ContentType="image/png"/></Types>'
            )
        entries["[Content_Types].xml"] = types.encode("utf-8")
        doc = load_docx(write(tmp_path / "names2.docx", fx.zip_bytes(entries)))
        assert sorted(part.part for part in doc.media_parts) == ["word/media/B.PNG", "word/media/a.png"]
        assert all(part.content_type == "image/png" for part in doc.media_parts)


# ---------------------------------------------------------------------------
# 只读；可重复装载；python-docx 生成的文档
# ---------------------------------------------------------------------------


class TestReadOnlyAndRoundTrip:
    def test_loading_does_not_modify_the_file(self, tmp_path):
        path = simple_builder(fx.text_p("甲") + fx.text_run_p("乙", "<w:b/>")).save(tmp_path / "ro.docx")
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        stat_before = os.stat(path)
        load_docx(path)
        load_docx(path)
        assert hashlib.sha256(path.read_bytes()).hexdigest() == before
        assert os.stat(path).st_mtime_ns == stat_before.st_mtime_ns
        assert sorted(item.name for item in tmp_path.iterdir()) == ["ro.docx"]  # 没有留下临时文件

    def test_loading_twice_gives_independent_documents(self, tmp_path):
        path = simple_builder(fx.text_p("甲")).save(tmp_path / "twice.docx")
        first, second = load_docx(path), load_docx(path)
        assert first is not second
        assert first.paragraphs[0] is not second.paragraphs[0]
        assert first.paragraphs[0].text == second.paragraphs[0].text
        assert first.paragraphs[0].props == second.paragraphs[0].props
        assert first.path == second.path == str(path)

    def test_collections_are_tuples_and_warnings_is_a_list(self, tmp_path):
        doc = load(simple_builder(fx.text_p("甲")), tmp_path)
        assert isinstance(doc.warnings, list)
        for name in ("paragraphs", "sections", "tables", "textboxes", "story_parts", "hyperlinks", "objects", "media_parts",
                     "custom_properties"):
            assert isinstance(getattr(doc, name), tuple), name
        assert isinstance(doc.paragraphs[0].runs, tuple)
        assert repr(doc).startswith("DocxDocument(1 段, 1 节")
        assert repr(doc.paragraphs[0]) == "Paragraph(#1 '甲')"

    def test_python_docx_document_round_trip(self, tmp_path):
        from docx import Document

        document = Document()
        document.add_heading("一级标题", 1)
        paragraph = document.add_paragraph()
        paragraph.add_run("普通").bold = True
        paragraph.add_run("斜体").italic = True
        document.add_paragraph("项目", style="List Bullet")
        table = document.add_table(rows=2, cols=2)
        table.cell(0, 0).text = "格"
        path = tmp_path / "round-trip.docx"
        document.save(path)

        doc = load_docx(path)
        assert doc.warnings == []
        assert [p.text for p in doc.paragraphs] == ["一级标题", "普通斜体", "项目", "格", "", "", ""]
        heading = doc.paragraph(1)
        assert heading.style_id == "Heading1"
        assert heading.props.outline_level == 0
        assert heading.props.keep_next is True
        assert heading.props.space_before == 480 and heading.props.space_after == 0
        assert heading.runs[0].props.size == 28
        assert heading.runs[0].props.bold is True
        assert heading.runs[0].props.color.rgb == "365F91"
        assert heading.runs[0].prop_sources["bold"] == "para-style:Heading1"

        body = doc.paragraph(2)
        assert body.runs[0].props.bold is True and body.runs[0].prop_sources["bold"] == "direct"
        assert body.runs[0].props.italic is None
        assert body.runs[1].props.italic is True and body.runs[1].props.bold is None
        assert body.runs[0].props.size == 22 == doc.doc_defaults.run_props.size
        assert body.runs[0].props.fonts.ascii == "Cambria"
        assert body.props.space_after == 200 == doc.doc_defaults.para_props.space_after
        assert (body.props.line, body.props.line_rule, body.props.line_multiple) == (276, "auto", 1.15)

        bullet = doc.paragraph(3)
        assert bullet.style_id == "ListBullet"
        assert (bullet.props.num_id, bullet.props.ilvl) == (1, 0)
        assert bullet.props.numbering_level.is_bullet is True
        assert (bullet.props.indent_left, bullet.props.hanging_indent) == (360, 360)
        assert bullet.runs[0].prop_sources["font_ascii"] == "docDefaults"

        grid = doc.tables[0]
        assert (len(grid.rows), grid.column_count) == (2, 2)
        assert grid.cell_at(0, 0).paragraphs[0].text == "格"
        assert [p.index for p in doc.paragraphs] == list(range(1, 8))
        assert doc.sections[0].paper == "Letter"
        assert doc.app_properties.application is not None
        assert doc.core_properties.created is not None
        assert doc.numbering is not None and 1 in doc.numbering.nums
